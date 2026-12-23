"""AI routines: schedules, feeds, email parsing, briefing material and a full run against a fake model."""
import datetime as dt
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

from hdlinux import routines as rt
from tests.test_ai import FakeModel
from tests.test_areas import Server

TZ = dt.timezone(dt.timedelta(hours=8))


class CoreTest(unittest.TestCase):
    def test_schedule(self):
        s = rt.schedule_from({"type": "weekdays", "time": "7:05"})
        fri = dt.datetime(2026, 12, 25, 8, 0, tzinfo=TZ)  # a Friday, after 7:05
        self.assertEqual(rt.next_run(s, fri), dt.datetime(2026, 12, 28, 7, 5, tzinfo=TZ))
        d = rt.schedule_from({"type": "daily", "time": "07:00"})
        self.assertEqual(rt.next_run(d, dt.datetime(2026, 12, 23, 6, 0, tzinfo=TZ)), dt.datetime(2026, 12, 23, 7, 0, tzinfo=TZ))
        i = rt.schedule_from({"type": "interval", "hours": 3})
        self.assertEqual(rt.next_run(i, dt.datetime(2026, 12, 23, 6, 0, 30, tzinfo=TZ)), dt.datetime(2026, 12, 23, 9, 0, tzinfo=TZ))
        for bad in ({"type": "x"}, {"time": "25:00"}, {"type": "interval", "hours": 30}):
            with self.assertRaises(ValueError):
                rt.schedule_from(bad)

    def test_feeds(self):
        rss = b'<?xml version="1.0"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item><title>A &amp; B</title>' \
              b'<link>https://x/1</link><description>&lt;p&gt;Short&lt;/p&gt;</description><content:encoded>&lt;p&gt;Much longer text here&lt;/p&gt;' \
              b'</content:encoded></item></channel></rss>'
        items = rt.feed(rss)
        self.assertEqual((items[0]["title"], items[0]["summary"]), ("A & B", "Short"))
        self.assertEqual(rt.feed(rss, summary_chars=500)[0]["summary"], "Much longer text here")
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>T</title><link href="https://x/2"/><summary>S</summary></entry></feed>'
        self.assertEqual(rt.feed(atom)[0]["link"], "https://x/2")
        self.assertEqual(rt.feed(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>'), [])
        self.assertEqual(rt.feed(b"not xml"), [])

    def test_html_and_mail(self):
        self.assertEqual(rt.html_text("<nav>menu</nav><main><p>Hi&nbsp;there</p><script>x</script></main>"), "Hi there")
        self.assertEqual(rt.header("=?UTF-8?B?Q2Fmw6k=?= news"), "Café news")
        raw = (b"--b\r\nContent-Type: text/html\r\n\r\n<p>html</p>\r\n--b\r\nContent-Type: text/plain; charset=utf-8\r\n"
               b"Content-Transfer-Encoding: quoted-printable\r\n\r\nCaf=C3=A9 =\r\nok\r\n--b--")
        self.assertEqual(rt.body(raw, 'multipart/alternative; boundary="b"', ""), "Café ok")
        import io
        f = io.BytesIO(b"* 1 FETCH (BODY[TEXT] {5}\r\nhello)\r\nh1 OK done\r\n")
        self.assertEqual(rt.imap_response(f), ("* 1 FETCH (BODY[TEXT] {5})", [b"hello"]))
        with self.assertRaises(ValueError):
            rt.imap_quote("a\r\nb")

    def test_material(self):
        o = rt.options_from({"maxChars": 1000})
        plan = rt.plan_of(o, 2000)
        self.assertTrue(plan["fair"])
        m = rt.material([("A", "a" * 5000), ("B", "b" * 10)], plan)
        self.assertLessEqual(len(m), plan["total"])
        self.assertIn("## B\n" + "b" * 10, m)
        self.assertEqual(rt.fit(["aaaa", "bb"], 4), ["aa", "bb"])


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.s.req("POST", "/api/ai/providers", {"type": "compatible", "name": "Box", "apiKey": "sk-good",
                                                 "baseUrl": f"http://127.0.0.1:{self.fake.server_address[1]}/v1"})

    def tearDown(self):
        self.s.app.ai.stop()
        self.fake.shutdown()
        self.s.close()

    def test_save_and_run(self):
        s = self.s
        self.assertEqual(s.req("POST", "/api/ai/routines", {"name": "x", "model": "box/model-a", "sources": []})[0], 400)
        self.assertEqual(s.req("POST", "/api/ai/routines", {"name": "x", "model": "nope/m", "sources": [{"type": "phone"}]})[0], 400)
        st, _, body = s.req("POST", "/api/ai/routines", {"name": "Morning", "model": "box/model-a", "sources": [{"type": "phone"}],
                                                         "schedule": {"type": "daily", "time": "07:00"}, "ntfy": True})
        self.assertEqual(st, 200, body)
        rid = json.loads(body)["id"]
        brief = s.app.routines.run_one(rid)
        self.assertEqual(brief["text"], "hi")
        self.assertEqual(brief["delivery"], {"ntfy": "failed: set up ntfy first"})
        self.assertIn("This phone", FakeModel.seen[-1]["messages"][1]["content"])
        st, _, body = s.req("GET", "/api/ai/briefs")
        self.assertEqual(json.loads(body)[0]["routine"], rid)
        st, _, body = s.req("POST", "/api/ai/routines/settings", {"telegram": {"chat": "123", "token": "bad"}})
        self.assertEqual(st, 400)
        self.assertEqual(s.req("POST", "/api/ai/routines/settings", {"ntfy": {"topic": "my-topic", "token": "tk"}})[0], 200)
        got = json.loads(s.req("GET", "/api/ai/routines")[2])["settings"]["ntfy"]
        self.assertEqual((got["topic"], got["hasToken"]), ("my-topic", True))
        self.assertNotIn("tk", json.dumps(got))


if __name__ == "__main__":
    unittest.main()
