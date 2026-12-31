#!/usr/bin/env python3
"""カレンダーをつなぐ画面と、5分ごとの自動同期。この Mac の中だけで動く。"""
import json
import os
import secrets
import sys
import threading
from datetime import datetime
from email.parser import BytesParser
from email.policy import HTTP
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import calsync

PORT = 8765
HOST = f"127.0.0.1:{PORT}"
INTERVAL = 300
CALENDAR_SCOPE = calsync.SCOPES[-1]
CSRF = secrets.token_urlsafe(32)
pending = {}  # 認可の途中のもの {state: flow}
wake = threading.Event()


# ---- 状態 ----

def load_state():
    path = calsync.SECRETS / "state.json"
    return json.loads(path.read_text()) if path.exists() else {}


def update_state(**changes):
    calsync.save_private(calsync.SECRETS / "state.json", json.dumps({**load_state(), **changes}))


# ---- 操作 ----

def start_login(hint=None):
    from google_auth_oauthlib.flow import Flow
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"  # 許可された範囲は finish_login で確かめる
    flow = Flow.from_client_secrets_file(str(calsync.SECRETS / "client.json"), calsync.SCOPES,
                                         redirect_uri=f"http://{HOST}/callback",
                                         autogenerate_code_verifier=True)
    extra = {"login_hint": hint} if hint else {}
    url, state = flow.authorization_url(access_type="offline", prompt="consent select_account", **extra)
    pending.clear()
    pending[state] = flow
    return url


def finish_login(query):
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token
    flow = pending.pop(query.get("state"), None)
    if not flow:
        return "もう一度「カレンダーを追加」からやり直してください。"
    if "error" in query:
        if query["error"] == "access_denied":
            return "許可されませんでした。つなぐには、もう一度追加してください。"
        return f"Google で止まりました（{query['error']}）。会社の管理者の制限かもしれません。"
    granted = flow.fetch_token(code=query["code"]).get("scope", "")
    granted = granted.split() if isinstance(granted, str) else granted
    if CALENDAR_SCOPE not in granted:
        return "カレンダーへのチェックが外れていました。もう一度追加し、チェックを入れて許可してください。"
    creds = flow.credentials
    info = id_token.verify_oauth2_token(creds.id_token, Request(), flow.client_config["client_id"],
                                        clock_skew_in_seconds=10)
    with calsync.lock():
        calsync.save_account(info["email"], json.loads(creds.to_json()))
        update_state(error=None, needs_login=None)
    return None


def save_client(data):
    """別の PC から持ってきた client.json を取り込む。"""
    try:
        client = json.loads(data)["installed"]
        if not (client["client_id"] and client["client_secret"]):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return "client.json ではないようです。もう一度選んでください。"
    calsync.save_private(calsync.SECRETS / "client.json", data.decode())
    return None


def remove_account(email):
    """そのカレンダーに作ったコピーと、そこからほかへ写したコピーを消してから外す。"""
    if email not in calsync.accounts():
        return
    with calsync.lock():
        services = calsync.connect()
        calsync.clean(services.pop(email))
        for service in services.values():
            calsync.clean(service, source=email)
        calsync.account_path(email).unlink()
    wake.set()


def run_sync(dry_run=False):
    with calsync.lock():
        if not dry_run and not load_state().get("enabled"):
            return None
        try:
            result = calsync.sync(calsync.connect(), dry_run)
            update_state(error=None, needs_login=None,
                         **({} if dry_run else {"last": datetime.now().isoformat()}))
            return result
        except calsync.NeedsLogin as e:
            update_state(error=str(e), needs_login=e.email)
        except Exception as e:  # 次の回でやり直す
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            update_state(error="Google カレンダーに接続できませんでした。5分後にやり直します。")
    return None


def sync_forever():
    while True:
        wake.clear()
        if load_state().get("enabled"):
            run_sync()
        wake.wait(INTERVAL)


# ---- 画面 ----

STYLE = """
:root{color-scheme:light dark;--bg:#f6f5f2;--card:#fff;--text:#1d1c1a;--sub:#6c6962;--line:#e3e0d9;--main:#1f5f4a;--on:#fff;--warn:#9a4a12}
@media(prefers-color-scheme:dark){:root{--bg:#191a19;--card:#232524;--text:#eceae5;--sub:#a5a29a;--line:#383a38;--main:#8fd0b5;--on:#10251d;--warn:#f0a872}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.7 -apple-system,"Hiragino Sans",sans-serif}
main{max-width:560px;margin:0 auto;padding:64px 24px}h1{font-size:26px;line-height:1.4;margin:0 0 8px}p{margin:0 0 16px}.sub{color:var(--sub);font-size:14px}
ul{list-style:none;margin:32px 0 16px;padding:0;background:var(--card);border:1px solid var(--line);border-radius:12px}
li{display:flex;gap:12px;align-items:center;padding:14px 18px}li+li{border-top:1px solid var(--line)}li span{flex:1;min-width:0;overflow-wrap:anywhere}
form{margin:0}button{font:inherit;cursor:pointer;border-radius:8px;padding:10px 20px;border:1px solid var(--line);background:var(--card);color:var(--text)}
button.main{background:var(--main);border-color:var(--main);color:var(--on);font-weight:600}button.link{border:0;background:none;padding:4px;color:var(--sub);font-size:14px;text-decoration:underline}
button:focus-visible{outline:3px solid var(--main);outline-offset:2px}.row{display:flex;gap:12px;flex-wrap:wrap;margin-top:24px}.warn{color:var(--warn)}
"""


def button(action, label, cls="", **fields):
    hidden = "".join(f'<input type="hidden" name="{k}" value="{escape(v)}">'
                     for k, v in {"csrf": CSRF, **fields}.items())
    return f'<form method="post" action="/{action}">{hidden}<button class="{cls}">{label}</button></form>'


def render(message=None, preview=None, confirm=None):
    emails, state = list(calsync.accounts()), load_state()
    ready = (calsync.SECRETS / "client.json").exists()
    enabled = state.get("enabled")
    rows, actions = "", ""
    if confirm in emails:
        title = "このカレンダーを外しますか？"
        lead = f"{escape(confirm)} に作った「予定あり」を消してから外します。ご自身の予定は消えません。"
        actions = button("remove", "外す", "main", email=confirm) + '<form action="/"><button>やめる</button></form>'
    else:
        if not emails:
            title, lead = "カレンダーをつなぐ", "つないだカレンダーどうしで、予定の時間だけを「予定あり」と表示します。件名や場所は伝わりません。"
        elif len(emails) == 1:
            title, lead = "もう1つ追加してください", "2つ以上つなぐと、同期を始められます。"
        elif enabled:
            title, lead = "同期しています", "5分ごとに自動で反映します。この画面は閉じて大丈夫です。"
        else:
            title, lead = "同期を始められます", "始めるまで、カレンダーは変わりません。"
        if state.get("last") and len(emails) > 1:
            last = datetime.fromisoformat(state["last"])
            lead += f'<br>最後の同期: {last.month}月{last.day}日 {last:%H:%M}'
        for email in emails:
            relogin = button("add", "つなぎ直す", "link", hint=email) if state.get("needs_login") == email else ""
            rows += f"<li><span>{escape(email)}</span>{relogin}{button('ask-remove', '外す', 'link', email=email)}</li>"
        rows = f"<ul>{rows}</ul>" if rows else ""
        if preview:
            rows += "".join(f"<p>{escape(e)} に「予定あり」を {a} 件追加、{c} 件更新、{d} 件削除します。</p>"
                            for e, (a, c, d) in preview.items())
        if len(emails) > 1 and not enabled:
            actions += (button("start", "同期を始める", "main") if preview
                        else button("preview", "追加される件数を見る", "main"))
        if enabled:
            actions += button("sync", "今すぐ同期") + button("pause", "一時停止")
        if ready:
            actions += button("add", "カレンダーを追加", "" if len(emails) > 1 else "main")
        else:
            title = "client.json を選んでください"
            lead = "Google に登録したアプリの情報です。すでに calsync を使っている PC の calsync/secrets/ からコピーしてください。"
            actions = (f'<form method="post" action="/client" enctype="multipart/form-data">'
                       f'<input type="hidden" name="csrf" value="{CSRF}">'
                       f'<input type="file" name="file" accept=".json" required aria-label="client.json"> '
                       f'<button class="main">読み込む</button></form>')
    note = message or state.get("error")
    note = f'<p class="warn" role="status">{escape(note)}</p>' if note else ""
    return (f'<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>calsync</title><style>{STYLE}</style><main><h1>{title}</h1><p class="sub">{lead}</p>'
            f'{note}{rows}<div class="row">{actions}</div></main></html>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):  # 認可コードを含む URL をログに残さない
        pass

    def reply(self, status, html="", location=None):
        body = html.encode()
        self.send_response(status)
        for k, v in {"Content-Type": "text/html; charset=utf-8", "Content-Length": len(body),
                     "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                     "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
                     **({"Location": location} if location else {})}.items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def handle_safely(self, action):
        if self.headers.get("Host") != HOST:  # ほかのサイトからの誘導を断る
            return self.reply(403)
        try:
            action()
        except calsync.NeedsLogin as e:
            update_state(needs_login=e.email)
            self.reply(200, render(str(e)))
        except Exception as e:
            print(f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            self.reply(500, render("うまくいきませんでした。もう一度お試しください。"))

    def do_GET(self):
        self.handle_safely(self.get)

    def do_POST(self):
        self.handle_safely(self.post)

    def get(self):
        url = urlsplit(self.path)
        if url.path == "/":
            return self.reply(200, render())
        if url.path == "/callback":
            error = finish_login({k: v[0] for k, v in parse_qs(url.query).items()})
            return self.reply(200, render(error)) if error else self.reply(303, location="/")
        self.reply(404)

    def post(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(min(length, 100000))
        kind = self.headers.get("Content-Type", "")
        if kind.startswith("multipart/form-data"):
            parts = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + body)
            files = {p.get_param("name", header="Content-Disposition"): p.get_payload(decode=True)
                     for p in parts.iter_parts()}
            form = {"csrf": files.get("csrf", b"").decode()}
        else:
            files, form = {}, {k: v[0] for k, v in parse_qs(body.decode()).items()}
        if not secrets.compare_digest(form.get("csrf", "").encode(), CSRF.encode()):
            return self.reply(403, render("画面を開き直してから、もう一度押してください。"))
        action = self.path.strip("/")
        if action == "client":
            error = save_client(files.get("file", b""))
            return self.reply(200, render(error)) if error else self.reply(303, location="/")
        if action == "add":
            return self.reply(303, location=start_login(form.get("hint")))
        if action == "ask-remove":
            return self.reply(200, render(confirm=form.get("email")))
        if action == "preview":
            return self.reply(200, render(preview=run_sync(dry_run=True)))
        if action == "remove":
            remove_account(form.get("email"))
        elif action == "start":
            update_state(enabled=True)
            run_sync()
        elif action == "pause":
            with calsync.lock():
                update_state(enabled=False)
        elif action == "sync":
            run_sync()
        else:
            return self.reply(404)
        self.reply(303, location="/")


def main():
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=sync_forever, daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
