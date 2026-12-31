import copy, http.client, tempfile, threading, unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
import app, calsync

NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)


class Call:
    def __init__(self, fn): self.fn = fn
    def execute(self, num_retries=0): return self.fn()


class FakeCalendar:
    """Google と同じく、時刻を UTC 表記に変えて返す模擬カレンダー。"""
    def __init__(self): self.items, self.n, self.writes, self.fail = {}, 0, 0, False
    def events(self): return self
    def add(self, start=9, **extra):
        t = NOW + timedelta(hours=start)
        body = {"summary": "秘密の件名", "description": "秘密", "location": "秘密",
                "start": {"dateTime": t.astimezone(timezone(timedelta(hours=9))).isoformat()},
                "end": {"dateTime": (t + timedelta(hours=1)).isoformat()}, **extra}
        return self.insert(body=body).execute()["id"]
    def insert(self, body, **_):
        def go():
            self.n += 1; self.writes += 1
            e = copy.deepcopy(body); e["id"] = f"e{self.n}"
            e.setdefault("iCalUID", f"{id(self)}-{self.n}")
            for k in ("start", "end"):
                if "dateTime" in e[k]:
                    e[k]["dateTime"] = calsync.when(e[k]).replace("+00:00", "Z")
            self.items[e["id"]] = e
            return e
        return Call(go)
    def update(self, eventId, body, **_):
        def go():
            self.writes += 1
            self.items[eventId] = {**copy.deepcopy(body), "id": eventId, "iCalUID": eventId}
        return Call(go)
    def delete(self, eventId, **_):
        def go(): self.writes += 1; del self.items[eventId]
        return Call(go)
    def list(self, pageToken=None, privateExtendedProperty=None, **_):
        def go():
            if self.fail: raise OSError("network")
            k, _, v = (privateExtendedProperty or "").partition("=")
            es = [e for e in self.items.values() if not k or calsync.props(e).get(k) == v]
            i = pageToken or 0
            page = {"items": copy.deepcopy(es[i:i + 2])}
            if i + 2 < len(es): page["nextPageToken"] = i + 2
            return page
        return Call(go)
    def copies(self): return [e for e in self.items.values() if calsync.is_copy(e)]


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.p, self.w, self.x = FakeCalendar(), FakeCalendar(), FakeCalendar()
    def sync(self, *more, **kw):
        cals = dict(zip("pwx", (self.p, self.w) + more))
        return calsync.sync(cals, now=NOW, **kw)
    def test_both_ways_without_details_and_stable(self):
        for h in range(5): self.p.add(h)
        self.w.add(20)
        self.assertEqual(self.sync(), {"p": (1, 0, 0), "w": (5, 0, 0)})
        self.assertNotIn("秘密", str(self.w.copies() + self.p.copies()))
        writes = self.p.writes + self.w.writes
        self.sync(); self.sync()
        self.assertEqual(writes, self.p.writes + self.w.writes)  # 往復も重複もしない
    def test_move_and_delete(self):
        i = self.p.add(9); own = self.w.add(9); self.sync()
        self.p.items[i]["start"]["dateTime"] = "2027-01-04T09:30:00Z"; self.sync()
        self.assertEqual([calsync.span(e) for e in self.w.copies()], [calsync.span(self.p.items[i])])
        del self.p.items[i]; self.sync()
        self.assertEqual(self.w.copies(), [])
        self.assertIn(own, self.w.items)
    def test_ignored(self):
        self.p.insert(body={"start": {"date": "2027-01-05"}, "end": {"date": "2027-01-06"},
                            "transparency": "transparent"}).execute()
        self.p.add(2, attendees=[{"self": True, "responseStatus": "declined"}])
        self.p.add(3, eventType="workingLocation")
        self.sync()
        self.assertEqual(self.w.copies(), [])
    def test_timed_event_marked_free_is_copied(self):
        self.p.add(1, transparency="transparent"); self.sync()
        self.assertEqual([e["transparency"] for e in self.w.copies()], ["opaque"])
        writes = self.w.writes; self.sync()
        self.assertEqual(writes, self.w.writes)
    def test_same_meeting_in_both(self):
        self.p.add(9, iCalUID="m"); self.w.add(9, iCalUID="m"); self.sync()
        self.assertEqual(self.w.copies() + self.p.copies(), [])
    def test_all_day(self):
        self.p.insert(body={"start": {"date": "2027-01-05"}, "end": {"date": "2027-01-06"}}).execute()
        self.sync()
        self.assertEqual(self.w.copies()[0]["start"], {"date": "2027-01-05"})
    def test_read_failure_and_dry_run_change_nothing(self):
        self.p.add(9); self.sync(dry_run=True)
        self.assertEqual(self.w.writes, 0)
        self.sync(); self.p.fail = True; before = self.w.writes
        with self.assertRaises(OSError): self.sync()
        self.assertEqual(self.w.writes, before)
    def test_three_calendars_then_one_removed(self):
        for c in (self.p, self.w, self.x): c.add(9)
        self.p.add(3, iCalUID="m"); self.w.add(3, iCalUID="m")  # 2つに入っている同じ会議
        self.sync(self.x); writes = self.p.writes + self.w.writes + self.x.writes; self.sync(self.x)
        self.assertEqual(writes, self.p.writes + self.w.writes + self.x.writes)
        self.assertEqual([len(c.copies()) for c in (self.p, self.w, self.x)], [2, 2, 3])
        for c in (self.p, self.w): calsync.clean(c, source="x")  # x から写した分だけ消える
        self.assertEqual([len(c.copies()) for c in (self.p, self.w)], [1, 1])
    def test_two_computers_do_not_undo_each_other(self):
        for c in (self.p, self.w, self.x): c.add(9)
        self.p.add(3, iCalUID="m"); self.x.add(3, iCalUID="m")
        one = lambda: calsync.sync({"p": self.p, "w": self.w}, now=NOW)
        two = lambda: calsync.sync({"p": self.p, "x": self.x}, now=NOW)
        three = lambda: calsync.sync({"p": self.p, "w": self.w, "x": self.x}, now=NOW)
        one(); two(); three(); one()
        for run in (one, two, three, two, one):
            self.assertEqual(set(run().values()), {(0, 0, 0)})
        gone = next(i for i, e in self.w.items.items() if not calsync.is_copy(e)); del self.w.items[gone]
        self.assertEqual(two()["p"], (0, 0, 0))
        self.assertEqual(one()["p"], (0, 0, 1))
    def test_copies_from_older_version_are_kept(self):
        self.p.add(9); self.sync(); c = self.w.copies()[0]
        del c["extendedProperties"]["private"][calsync.SOURCE]
        self.assertEqual(self.sync()["w"], (0, 1, 0))
        self.assertEqual(self.sync()["w"], (0, 0, 0))
    def test_clean_keeps_own_events(self):
        own = [self.p.add(h) for h in range(3)]; self.w.add(9); self.sync()
        self.assertEqual(calsync.clean(self.p), 1)
        self.assertEqual(sorted(self.p.items), sorted(own))


class FakeFlow:
    client_config = {"client_id": "id"}
    def __init__(self, email, scope): self.email, self.scope = email, scope
    def fetch_token(self, code): return {"scope": self.scope}
    @property
    def credentials(self):
        return type("C", (), {"id_token": self.email, "to_json": lambda s: "{}"})()


class ScreenTest(unittest.TestCase):
    """模擬カレンダーをつなぎ、画面のボタンを HTTP 経由で押す。"""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.cals = {"me@example.com": FakeCalendar(), "work@example.com": FakeCalendar()}
        for p in (patch.object(calsync, "SECRETS", Path(tmp.name) / "secrets"),
                  patch.object(calsync, "connect", lambda: {e: self.cals[e] for e in calsync.accounts()}),
                  patch("google.oauth2.id_token.verify_oauth2_token", lambda t, *a, **k: {"email": t})):
            p.start(); self.addCleanup(p.stop)
        calsync.save_private(calsync.SECRETS / "client.json", "{}")
        self.server = app.ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close); self.addCleanup(self.server.shutdown)
    def http(self, method, path, body="", host=app.HOST, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        c.request(method, path, body, {"Host": host, **headers})
        r = c.getresponse(); text = r.read().decode(); c.close()
        return r.status, text
    def press(self, action, **form):
        return self.http("POST", "/" + action, urlencode({"csrf": app.CSRF, **form}))
    def approve(self, email, scope=" ".join(calsync.SCOPES)):
        app.pending["s"] = FakeFlow(email, scope)
        return self.http("GET", "/callback?state=s&code=c")
    def test_connect_preview_start_pause_remove(self):
        me, work = self.cals.values()
        me.add(9); work.add(20)
        self.assertIn("カレンダーをつなぐ", self.http("GET", "/")[1])
        self.assertEqual(self.approve("me@example.com")[0], 303)
        self.assertIn("もう1つ追加", self.http("GET", "/")[1])
        self.approve("work@example.com")
        self.assertIn("1 件追加", self.press("preview")[1])
        self.assertEqual(me.copies() + work.copies(), [])  # 始めるまで何も変わらない
        self.press("start")
        self.assertEqual((len(me.copies()), len(work.copies())), (1, 1))
        self.assertIn("同期しています", self.http("GET", "/")[1])
        self.press("pause"); me.add(3); self.press("sync")
        self.assertEqual(len(work.copies()), 1)
        self.press("start"); self.press("remove", email="work@example.com"); app.run_sync()
        self.assertEqual(list(calsync.accounts()), ["me@example.com"])
        self.assertEqual(me.copies() + work.copies(), [])
        self.assertEqual((len(me.items), len(work.items)), (2, 1))
    def test_client_file_is_loaded_from_screen(self):
        path = calsync.SECRETS / "client.json"; path.unlink()
        self.assertIn("client.json を選んで", self.http("GET", "/")[1])
        def send(data, csrf=app.CSRF):
            body = (f'--b\r\nContent-Disposition: form-data; name="csrf"\r\n\r\n{csrf}\r\n--b\r\n'
                    f'Content-Disposition: form-data; name="file"; filename="c.json"\r\n'
                    f'Content-Type: application/json\r\n\r\n{data}\r\n--b--\r\n')
            return self.http("POST", "/client", body, **{"Content-Type": "multipart/form-data; boundary=b"})
        good = '{"installed":{"client_id":"i","client_secret":"s"}}'
        self.assertEqual(send(good, "wrong")[0], 403)
        self.assertIn("ではないようです", send("[]")[1]); self.assertFalse(path.exists())
        self.assertEqual(send(good)[0], 303)
        self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (good, 0o600))
        self.assertIn("カレンダーを追加", self.http("GET", "/")[1])
    def test_reconnecting_does_not_duplicate_account(self):
        self.approve("me@example.com"); self.approve("me@example.com")
        self.assertEqual(len(calsync.accounts()), 1)
    def test_refused_or_partial_permission_is_explained(self):
        self.assertIn("チェックが外れて", self.approve("me@example.com", "openid")[1])
        app.pending["s"] = None
        self.assertIn("やり直して", self.http("GET", "/callback?state=s&code=c")[1])
        app.pending["s"] = FakeFlow("", "")
        self.assertIn("許可されませんでした", self.http("GET", "/callback?state=s&error=access_denied")[1])
        self.assertEqual(calsync.accounts(), {})
    def test_expired_login_offers_reconnect(self):
        self.approve("me@example.com"); self.approve("work@example.com"); self.press("start")
        def expired(): raise calsync.NeedsLogin("work@example.com")
        with patch.object(calsync, "connect", expired): self.press("sync")
        self.assertIn("つなぎ直す", self.http("GET", "/")[1])
        self.approve("work@example.com")
        self.assertNotIn("つなぎ直す", self.http("GET", "/")[1])
    def test_other_sites_cannot_press_buttons(self):
        self.assertEqual(self.http("POST", "/start", "csrf=wrong")[0], 403)
        self.assertEqual(self.http("GET", "/", host="evil.example")[0], 403)
        self.assertFalse(app.load_state().get("enabled"))
    def test_files_are_private(self):
        self.approve("me@example.com")
        self.assertEqual(calsync.account_path("me@example.com").stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
