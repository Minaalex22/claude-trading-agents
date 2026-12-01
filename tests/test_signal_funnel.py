"""Signal Funnel (mina, 27 Nov 2026): dedup, independence, credibility x decay, PRICED_IN, point-in-time replay."""

import json
import tempfile
import unittest
from pathlib import Path

from trading import signal_funnel as sf
from trading.news_feed import LiveNewsFeed
from trading.signal_funnel import DirectionBias, EventStatus, RawSignal, StreamType

T = "2026-11-27T12:00:00Z"


def sig(i, title, source="reuters.com", tier=2, pub=T, ing="2026-11-27T12:01:00Z", markets=("sym:NVDA",),
        direction=DirectionBias.BULLISH, stream=StreamType.WORLD_MARKET_NEWS):
    return RawSignal(signal_id=str(i), stream_type=stream, source_name=source, source_tier=tier, title=title,
                     published_at_utc=pub, ingested_at_utc=ing, market_ids=list(markets), direction_hint=direction)


class FunnelTests(unittest.TestCase):
    def setUp(self):
        self.store = sf.SignalStore(":memory:")
        self.f = sf.SignalFunnel(self.store)
        self.reader = sf.ReplaySignalReader(self.store)

    def test_minas_self_test_passes(self):
        sf._run_self_tests()

    def test_forty_reprints_are_one_independent_source(self):
        title = "Nvidia beats estimates as AI demand surges"
        e = self.f.ingest(sig(0, title))
        for k in range(1, 40):
            e = self.f.ingest(sig(k, title, source=f"site{k}.com", tier=3, ing=f"2026-11-27T12:{k + 1:02d}:00Z"))
        self.assertEqual(e.source_count, 40)
        self.assertEqual(e.independent_sources, 1)
        self.assertEqual(e.metadata["syndicated"], 39)
        self.assertEqual(sf.room_strength(e, "2026-11-27T12:41:00Z") < 0.43, True)  # still half strength

    def test_a_rewrite_by_another_wire_confirms(self):
        self.f.ingest(sig(1, "Nvidia beats estimates as AI demand surges"))
        e = self.f.ingest(sig(2, "Nvidia beats estimates as AI demand surges, sources say", source="www.cnbc.com"))
        self.assertEqual(e.independent_sources, 2)

    def test_same_domain_twice_is_one_source(self):
        self.f.ingest(sig(1, "Nvidia beats estimates as AI demand surges", source="www.reuters.com"))
        e = self.f.ingest(sig(2, "Nvidia beats estimates as AI demand surges again", source="reuters.com"))
        self.assertEqual((e.source_count, e.independent_sources), (2, 1))

    def test_a_late_weak_copy_does_not_lower_the_score(self):
        e1 = self.f.ingest(sig(1, "Nvidia beats estimates as AI demand surges", source="sec.gov", tier=1))
        e2 = self.f.ingest(sig(2, "Nvidia beats estimates as AI demand surges", source="blog.example", tier=3,
                               ing="2026-11-27T12:02:00Z"))
        self.assertEqual(e2.credibility_score, 1.0)
        self.assertGreaterEqual(e2.composite_score, e1.composite_score - 0.01)

    def test_old_news_decays_and_a_day_later_is_a_new_event(self):
        late = self.f.ingest(sig(1, "Nvidia beats estimates as AI demand surges", ing="2026-11-27T18:00:00Z"))
        self.assertLess(sf.room_strength(late, "2026-11-27T18:00:00Z"), 0.25)  # 6 hours late: half of half
        fresh = self.f.ingest(sig(2, "Nvidia beats estimates as AI demand surges", pub="2026-11-28T12:00:00Z",
                                  ing="2026-11-28T12:01:00Z"))
        self.assertNotEqual(fresh.event_id, late.event_id)

    def test_priced_in_on_our_symbols_is_directional(self):
        for k in range(30):  # a quiet tape, then a 2% jump before the headline reached us
            self.store.record_price_snapshot("sym:NVDA", 100 + (k % 2) * 0.01, f"2026-11-27T11:{k + 20:02d}:00Z")
        self.store.record_price_snapshot("sym:NVDA", 100.0, "2026-11-27T11:59:30Z")
        self.store.record_price_snapshot("sym:NVDA", 102.0, "2026-11-27T12:05:00Z")
        up = self.f.ingest(sig(1, "Nvidia wins regulatory approval", ing="2026-11-27T12:06:00Z"))
        self.assertEqual(up.status, EventStatus.PRICED_IN)
        self.assertEqual(sf.room_strength(up, "2026-11-27T12:06:00Z"), 0.0)
        down = self.f.ingest(sig(2, "Nvidia hit with lawsuit over chips", direction=DirectionBias.BEARISH,
                                 ing="2026-11-27T12:06:00Z"))
        self.assertEqual(down.status, EventStatus.ACTIVE)  # the move went the other way: not priced in

    def test_polymarket_eight_cents(self):
        self.store.record_price_snapshot("tok", 0.40, "2026-11-27T11:59:00Z")
        self.store.record_price_snapshot("tok", 0.47, "2026-11-27T12:00:30Z")
        e = self.f.ingest(sig(1, "Fed holds rates", markets=("tok",), ing="2026-11-27T12:01:00Z"))
        self.assertEqual(e.status, EventStatus.ACTIVE)  # 7 cents
        self.store.record_price_snapshot("tok", 0.49, "2026-11-27T12:01:30Z")
        e = self.f.ingest(sig(2, "Senate passes the budget bill", markets=("tok",), ing="2026-11-27T12:02:00Z"))
        self.assertEqual(e.status, EventStatus.PRICED_IN)

    def test_replay_never_sees_a_later_confirmation(self):
        self.f.ingest(sig(1, "Nvidia beats estimates as AI demand surges", ing="2026-11-27T12:01:00Z"))
        self.f.ingest(sig(2, "Nvidia beats estimates as AI demand surges, sources say", source="cnbc.com",
                          ing="2026-11-27T12:30:00Z"))
        at = self.reader.get_analyst_briefs("2026-11-27T12:10:00Z", "event_analyst", min_strength=0)
        self.assertEqual([b.independent_sources for b in at], [1])
        later = self.reader.get_analyst_briefs("2026-11-27T12:31:00Z", "event_analyst", min_strength=0)
        self.assertEqual([b.independent_sources for b in later], [2])
        self.assertEqual(self.reader.get_analyst_briefs("2026-11-27T12:00:59Z", "event_analyst", min_strength=0), [])

    def test_streams_route_to_their_analyst(self):
        self.f.ingest(sig(1, "CPI above forecast", stream=StreamType.TOP500_MACRO, markets=()))
        self.f.ingest(sig(2, "SPX call buy to open $4.0M 0DTE", stream=StreamType.WHALE_FLOW, markets=("sym:SPX",)))
        self.f.ingest(sig(3, "Nvidia wins regulatory approval"))
        snap = self.f.snapshot("2026-11-27T13:00:00Z")
        self.assertEqual(snap["by_analyst"], {"macro_analyst": 1, "flow_analyst": 1, "event_analyst": 1})
        macro = self.reader.get_analyst_briefs("2026-11-27T13:00:00Z", "macro_analyst", min_strength=0)
        self.assertEqual(macro[0].market_id, "GLOBAL_MACRO")

    def test_expire_and_prune(self):
        self.f.ingest(sig(1, "Nvidia wins regulatory approval"))
        self.assertEqual(self.f.expire("2026-11-29T12:00:00Z"), 1)
        self.store.prune("2026-12-05T00:00:00Z")
        self.assertEqual(self.store.execute("SELECT COUNT(*) n FROM canonical_events")[0]["n"], 0)

    def test_wal_file_shared_between_processes(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = sf.open_store({"EVENTS_DIR": tmp})
            sf.SignalFunnel(a).ingest(sig(1, "Nvidia wins regulatory approval"))
            b = sf.open_store({"EVENTS_DIR": tmp})
            self.assertEqual(len(sf.SignalFunnel(b).snapshot("2026-11-27T13:00:00Z")["events"]), 1)
            self.assertTrue((Path(tmp) / "signal_funnel.db").exists())
            a.close(), b.close()


class CollectorTests(unittest.TestCase):
    def test_gdelt_items_get_their_domain_tier(self):
        data = {"articles": [{"url": "https://www.reuters.com/a", "title": "Nvidia wins approval", "domain": "reuters.com",
                              "seendate": "20261127T120000Z"},
                             {"url": "https://blog.example/b", "title": "Nvidia wins approval", "domain": "blog.example",
                              "seendate": "20261127T121500Z"}]}
        items = sf.parse_gdelt(data, "2026-11-27T12:20:00Z")
        self.assertEqual([i.source_tier for i in items], [2, 3])
        self.assertEqual(items[0].published_at_utc, "2026-11-27T12:00:00Z")

    def test_fred_without_a_key_is_quiet(self):
        self.assertEqual(sf.fetch_fred_series("CPIAUCSL", api_key=""), [])

    def test_fred_uses_the_release_day(self):
        body = json.dumps({"observations": [{"date": "2026-10-01", "value": "320.1", "realtime_start": "2026-11-13"}]})
        out = sf.fetch_fred_series("CPIAUCSL", api_key="k", get=lambda url: body.encode())
        self.assertEqual(out[0].published_at_utc, "2026-11-13T13:30:00Z")

    def test_fred_series_never_fold_together_and_repeat_polls_are_no_ops(self):
        f = sf.SignalFunnel(sf.SignalStore())
        for k, series in enumerate(("CPIAUCSL", "UNRATE", "PAYEMS")):
            body = json.dumps({"observations": [{"date": "2026-10-01", "value": "3.1", "realtime_start": "2026-11-07"}]})
            for _ in range(2):
                for item in sf.fetch_fred_series(series, api_key="k", get=lambda url: body.encode()):
                    f.ingest(item, cluster=False)
        snap = f.snapshot()  # now: the items were ingested now, so a fixed past clock can't see them
        self.assertEqual((snap["by_analyst"]["macro_analyst"], snap["raw_items"]), (3, 3))

    def test_tiers_and_domains(self):
        self.assertEqual(sf.source_tier("www.federalreserve.gov"), 1)
        self.assertEqual(sf.source_tier("reuters"), 2)
        self.assertEqual(sf.source_tier("benzinga.com"), 3)
        self.assertEqual(sf.root_domain("https://amp.cnbc.com/x"), "cnbc.com")
        self.assertEqual(sf.root_domain("www.bbc.co.uk"), "bbc.co.uk")


RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Nvidia beats estimates as AI demand surges - Reuters</title><pubDate>Mon, 16 Nov 2026 11:50:00 GMT</pubDate></item>
<item><title>Nvidia beats estimates as AI demand surges - Yahoo Finance</title><pubDate>Mon, 16 Nov 2026 11:55:00 GMT</pubDate></item>
<item><title>Nvidia beats estimates as AI demand surges - Benzinga</title><pubDate>Mon, 16 Nov 2026 11:56:00 GMT</pubDate></item>
</channel></rss>"""
NOW = 1_794_830_400.0  # 16 Nov 2026 12:00 UTC


class LiveFeedTests(unittest.TestCase):
    def feed(self, rss=RSS):
        f = LiveNewsFeed(["NVDA"], get=lambda url: rss, start_thread=False, clock=lambda: NOW,
                         funnel=sf.SignalFunnel(sf.SignalStore(":memory:")), extras=False)
        f.sources = lambda: [("https://news.google.com/rss/search?q=nvidia", None)]
        return f

    def test_reprints_do_not_confirm(self):
        f = self.feed()
        f.poll_once()
        out = f.tick({}, 1)
        self.assertEqual(len(out), 1)  # Reuters at 0.85 x half; the two verbatim reprints add nothing
        self.assertAlmostEqual(out[0]["weight"], 0.5 * 0.85 * sf.compute_decay(10 / 60, 6), places=3)
        self.assertFalse(out[0]["confirmed"])
        self.assertEqual(out[0]["source_count"], 1)
        self.assertGreaterEqual(f.status()["syndicated"], 2)
        f.poll_once()
        self.assertEqual(f.tick({}, 2), [])  # the same items next poll: nothing new

    def test_priced_in_headline_is_not_passed_on(self):
        f = self.feed()
        for k in range(40):  # quiet tape up to 11:50, then +3% before we read it at 12:00
            f.mark_prices({"NVDA": 100 + (k % 2) * 0.01}, NOW - 3600 + k * 60)
        f.mark_prices({"NVDA": 103.0}, NOW - 60)
        f.poll_once()
        self.assertEqual(f.tick({}, 1), [])
        self.assertEqual(f.status()["priced_in"], 1)

    def test_feeds_own_same_story_merge_joins_the_event(self):
        rss = RSS.replace(b"Nvidia beats estimates as AI demand surges - Benzinga",
                          b"Nvidia tops forecasts as AI demand jumps, raises full-year outlook - CNBC")
        f = self.feed(rss)
        f.poll_once()
        out = f.tick({}, 1)
        self.assertEqual(len({h["funnel_event"] for h in out}), 1)  # beats/tops folded: one story
        self.assertTrue(out[-1]["confirmed"])  # CNBC's own wording is an independent confirmation

    def test_switch_off_keeps_the_old_path(self):
        f = LiveNewsFeed(["NVDA"], get=lambda url: RSS, start_thread=False, clock=lambda: NOW, funnel=False)
        self.assertIsNone(f.funnel)
        self.assertEqual(f.status()["funnel"], "off")


class ReplayFileTests(unittest.TestCase):
    def test_replay_result_is_shipped(self):
        data = json.loads((Path(__file__).resolve().parents[1] / "trading/data/funnel_replay.json").read_text())
        s = data["summary"]
        self.assertGreater(s["noisy"]["after"]["win_rate"], s["noisy"]["before"]["win_rate"])
        self.assertIn("neutral", s)


if __name__ == "__main__":
    unittest.main()
