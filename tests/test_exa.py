"""Exa web search (trading/exa.py): request shape, cap, news rounds into the live feeds, JARVIS tool loop."""

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from trading import exa
from trading import jarvis as J
from trading.news_feed import LiveNewsFeed

RESULTS = {"results": [
    {"title": "Fed holds rates, gold climbs", "url": "https://www.reuters.com/a", "publishedDate": "2026-11-30T10:00:00Z",
     "highlights": ["Gold rose 1.2% after the Fed held rates at 4%."]},
    {"title": "No url here"},
], "costDollars": {"total": 0.007}}


class FakeOpen:
    def __init__(self, payload=RESULTS):
        self.payload = payload
        self.requests = []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        return io.BytesIO(json.dumps(self.payload).encode())


class ClientTests(unittest.TestCase):
    def test_off_without_key(self):
        self.assertIsNone(exa.ExaClient.from_env({}))
        self.assertIsNone(exa.ExaClient.from_env({"EXA_API_KEY": "k", "EXA": "off"}))
        self.assertFalse(exa.ExaNews.from_env({}).on)
        self.assertIn("EXA_API_KEY", exa.ExaNews.from_env({}).snapshot()["note"])

    def test_recommended_request_and_key_header(self):
        op = FakeOpen()
        c = exa.ExaClient("secret-key", opener=op)
        out = c.search("latest gold news", "find market-moving facts")
        req = op.requests[0]
        self.assertEqual(req.full_url, "https://api.exa.ai/search")
        self.assertEqual(req.get_header("X-api-key"), "secret-key")
        body = json.loads(req.data)
        # Exactly the skill's recommended request plus objective: nothing decorated.
        self.assertEqual(body, {"query": "latest gold news", "type": "auto", "contents": {"highlights": True},
                                "objective": "find market-moving facts"})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["highlights"], ["Gold rose 1.2% after the Fed held rates at 4%."])
        self.assertAlmostEqual(c.status()["cost_today_usd"], 0.007)

    def test_daily_cap(self):
        c = exa.ExaClient("k", daily_calls=1, opener=FakeOpen(), clock=lambda: 1_800_000_000)
        c.search("a")
        with self.assertRaises(exa.ExaLimit):
            c.search("b")


class NewsRoundTests(unittest.TestCase):
    def test_round_writes_file_and_feed_reads_it_as_a_source(self):
        with tempfile.TemporaryDirectory() as d:
            follower = exa.FileFollower(d)
            feed = LiveNewsFeed(["GOLD"], get=lambda url: b"<rss/>", start_thread=False,
                                clock=lambda: 1_795_000_000.0, exa_follow=follower)
            feed.poll_once()  # nothing yet
            news = exa.ExaNews(exa.ExaClient("k", opener=FakeOpen()), d, refresh_mins=30, per_round=2)
            self.assertEqual(news.round(["GOLD", "BTC", "ETH"], now=1_795_000_000.0), 1)  # same url once only
            self.assertEqual(news.due(["GOLD", "BTC", "ETH"], 1_795_000_060.0), ["ETH"])  # stalest first
            self.assertTrue(Path(d, exa.NEWS_FILE).exists())
            feed.poll_once()
            out = feed.tick({}, 1)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["symbol"], "GOLD")
            self.assertEqual(out[0]["source"], "www.reuters.com")
            self.assertEqual(feed.status()["exa_headlines"], 1)
            feed.poll_once()  # rows are read once
            self.assertEqual(feed.tick({}, 2), [])

    def test_follower_starts_at_end_of_existing_file(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, exa.NEWS_FILE).write_text(json.dumps({"title": "old"}) + "\n")
            f = exa.FileFollower(d)
            self.assertEqual(f.new_rows(), [])
            with Path(d, exa.NEWS_FILE).open("a") as fh:
                fh.write(json.dumps({"title": "new"}) + "\n")
            self.assertEqual([r["title"] for r in f.new_rows()], ["new"])


class JarvisToolTests(unittest.TestCase):
    def test_claude_jarvis_searches_with_query_and_objective(self):
        calls, searched = [], []
        tool = SimpleNamespace(type="tool_use", id="tu_1", input={"query": "gold news", "objective": "why gold moved"})
        replies = [SimpleNamespace(stop_reason="tool_use", content=[tool]),
                   SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Gold is up.")])]

        def create(**kw):
            calls.append(kw)
            return replies[len(calls) - 1]
        brain = J.ClaudeBrain(SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create))))
        brain.search = lambda q, o: searched.append((q, o)) or exa.ExaClient("k", opener=FakeOpen()).search(q, o)
        self.assertEqual(brain.answer("why is gold up?", {}), "Gold is up.")
        self.assertEqual(searched, [("gold news", "why gold moved")])
        self.assertEqual(calls[0]["tools"][0]["input_schema"]["required"], ["query", "objective"])
        self.assertIn("Call exa_search before answering", calls[0]["system"][-1]["text"])
        result = calls[1]["messages"][-1]["content"][0]
        self.assertEqual(result["tool_use_id"], "tu_1")
        self.assertIn("reuters.com", result["content"])

    def test_no_tool_without_exa(self):
        calls = []
        resp = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="ok")])
        brain = J.ClaudeBrain(SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
            create=lambda **kw: calls.append(kw) or resp))))
        brain.answer("hi", {})
        self.assertNotIn("tools", calls[0])


if __name__ == "__main__":
    unittest.main()
