#!/usr/bin/env python3
"""つないだ Google カレンダーの間で「予定あり」だけを同期する。

ふだんは app.py の画面から使います。ターミナルからは次も使えます。
  calsync.py sync --dry-run   変更内容を表示するだけ
  calsync.py sync             同期する
  calsync.py clean            このプログラムが作った「予定あり」をすべて削除する
"""
import argparse
import fcntl
import hashlib
import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    # 自分が所有するカレンダーの予定だけを読み書きする権限
    "https://www.googleapis.com/auth/calendar.events.owned",
]
SECRETS = Path(__file__).resolve().parent / "secrets"
DAYS = 60
TITLE = "予定あり"
MARK = "calsync"  # このプログラムが作った予定の目印
KEY = "calsyncKey"
SOURCE = "calsyncSource"  # どのカレンダーから写したか（メールアドレスのハッシュ）
SKIP_TYPES = {"workingLocation", "birthday"}


class NeedsLogin(Exception):
    """認可が切れていて、画面からつなぎ直す必要がある。"""
    def __init__(self, email):
        super().__init__(f"{email} の許可が切れています。「つなぎ直す」を押してください。")
        self.email = email


# ---- 同期の判断（Google に接続しない部分） ----

def props(event):
    return event.get("extendedProperties", {}).get("private", {})


def is_copy(event):
    return props(event).get(MARK) == "1"


def is_busy(event):
    """相手側に「予定あり」と出すべき、本人の予定か。"""
    if is_copy(event) or event.get("status") == "cancelled":
        return False
    if event.get("eventType") in SKIP_TYPES:
        return False
    # 「予定なし」の設定に従うのは終日の予定だけ。時刻付きの予定はすべて写す。
    if event.get("transparency") == "transparent" and "date" in event["start"]:
        return False
    return not any(a.get("self") and a.get("responseStatus") == "declined"
                   for a in event.get("attendees", []))


def when(point):
    """日時の表記ゆれ（タイムゾーンや Z）をそろえて比較できるようにする。"""
    if "date" in point:
        return point["date"]
    value = datetime.fromisoformat(point["dateTime"].replace("Z", "+00:00"))
    return value.astimezone(timezone.utc).isoformat()


def span(event):
    return when(event["start"]), when(event["end"])


def meeting(event):
    """複数のアカウントが招待された同じ会議を見分ける。"""
    return event.get("iCalUID"), when(event.get("originalStartTime") or event["start"])


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def make_copy(event, source):
    def point(p):
        return {k: p[k] for k in ("date", "dateTime", "timeZone") if k in p}
    return {
        "summary": TITLE,
        "start": point(event["start"]),
        "end": point(event["end"]),
        "transparency": "opaque",
        "reminders": {"useDefault": False, "overrides": []},
        "extendedProperties": {"private": {
            MARK: "1", KEY: digest(f"{source}:{event['id']}"), SOURCE: digest(source)}},
    }


def plan(target, events):
    """target を、ほかの全カレンダーに合わせるための (追加, 更新, 削除) を返す。

    別の PC の calsync が、ここにつないでいないカレンダーから写したコピーには触らない。
    """
    own = {meeting(e) for e in events[target] if is_busy(e)}
    sources = sorted(set(events) - {target})
    wanted = {}
    for source in sources:
        for e in events[source]:
            if is_busy(e) and meeting(e) not in own:
                body = make_copy(e, source)
                wanted[props(body)[KEY]] = (meeting(e), body)

    known = {digest(source) for source in sources}
    updates, deletes, seen, covered = [], [], set(), set()
    for copy in (e for e in events[target] if is_copy(e)):
        key, source = props(copy).get(KEY), props(copy).get(SOURCE)
        if key not in wanted or key in seen:
            if source is None or source in known:
                deletes.append(copy)
            continue
        seen.add(key)
        what, body = wanted[key]
        covered.add(what)
        if (span(copy) != span(body) or copy.get("summary") != TITLE
                or copy.get("transparency") == "transparent" or source is None):
            updates.append((copy, body))
    inserts = []
    for key, (what, body) in wanted.items():
        if key not in seen and what not in covered:
            covered.add(what)  # 同じ会議を2つのカレンダーから二重に写さない
            inserts.append(body)
    return inserts, updates, deletes


# ---- Google カレンダーとのやり取り ----

def list_events(service, **query):
    events, token = [], None
    while True:
        page = service.events().list(
            calendarId="primary", singleEvents=True, maxResults=2500,
            pageToken=token, **query).execute(num_retries=4)
        events += page.get("items", [])
        token = page.get("nextPageToken")
        if not token:
            return events


def delete_copy(service, event):
    from googleapiclient.errors import HttpError
    if not is_copy(event):
        raise RuntimeError("自分で作っていない予定は削除しません")
    try:
        service.events().delete(calendarId="primary", eventId=event["id"],
                                sendUpdates="none").execute(num_retries=4)
    except HttpError as e:
        if e.resp.status not in (404, 410):  # すでに削除済みなら問題ない
            raise


def sync(services, dry_run=False, now=None):
    """同期して、カレンダーごとの (追加, 更新, 削除) の件数を返す。"""
    now = now or datetime.now(timezone.utc)
    window = {"timeMin": now.isoformat(timespec="seconds"),
              "timeMax": (now + timedelta(days=DAYS)).isoformat(timespec="seconds")}
    # すべて読み終えてから変更する。1つでも読み取りに失敗したら何も変更しない。
    events = {name: list_events(service, **window) for name, service in services.items()}
    plans = {name: plan(name, events) for name in services}
    if not dry_run:
        for name, (inserts, updates, deletes) in plans.items():
            api = services[name].events()
            for body in inserts:
                api.insert(calendarId="primary", body=body, sendUpdates="none").execute()
            for copy, body in updates:
                api.update(calendarId="primary", eventId=copy["id"], body=body,
                           sendUpdates="none").execute(num_retries=4)
            for copy in deletes:
                delete_copy(services[name], copy)
    return {name: tuple(map(len, p)) for name, p in plans.items()}


def clean(service, source=None):
    """作ったコピーを消す。source があれば、そのカレンダーから写した分だけ。"""
    query = f"{SOURCE}={digest(source)}" if source else f"{MARK}=1"
    copies = list_events(service, privateExtendedProperty=query)
    for copy in copies:
        delete_copy(service, copy)
    return len(copies)


# ---- つないだアカウント ----

def save_private(path, text):
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.replace(path)


def account_path(email):
    return SECRETS / f"account-{digest(email)[:16]}.json"


def accounts():
    """つないだ順の {メールアドレス: 認証情報}。"""
    found = [json.loads(p.read_text()) for p in SECRETS.glob("account-*.json")]
    return {a["email"]: a["credentials"] for a in sorted(found, key=lambda a: a["added"])}


def save_account(email, credentials):
    path = account_path(email)
    added = (json.loads(path.read_text())["added"] if path.exists()
             else datetime.now(timezone.utc).isoformat())
    save_private(path, json.dumps({"email": email, "added": added, "credentials": credentials}))


def connect():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    services = {}
    for email, data in accounts().items():
        creds = Credentials.from_authorized_user_info(data, SCOPES)
        if not creds.valid:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                if e.retryable:  # 通信などの一時的な失敗
                    raise
                raise NeedsLogin(email) from e
        services[email] = build("calendar", "v3", credentials=creds, cache_discovery=False)
    return services


@contextmanager
def lock():
    """画面・自動同期・ターミナルから同時に書き込まないようにする。"""
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    with open(SECRETS / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sync").add_argument("--dry-run", action="store_true")
    sub.add_parser("clean")
    args = parser.parse_args()
    with lock():
        try:
            services = connect()
        except NeedsLogin as e:
            sys.exit(str(e))
        if not services:
            sys.exit("カレンダーがまだつながっていません。画面から追加してください。")
        if args.command == "clean":
            for email, service in services.items():
                print(f"{email}: {clean(service)} 件削除しました")
            return
        for email, (add, change, remove) in sync(services, args.dry_run).items():
            print(f"{email}: 追加 {add} / 更新 {change} / 削除 {remove}"
                  + ("（確認のみ）" if args.dry_run else ""))


if __name__ == "__main__":
    main()
