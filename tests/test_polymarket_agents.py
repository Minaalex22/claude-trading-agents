"""Polymarket agents: they place and manage their own paper bets, credit each agent, and respect the limits."""
import tempfile
import unittest

from trading import polymarket_agents as A
from trading import polymarket_live as P
from trading import signal_funnel as sf

BASE = {"outcomes": '["Yes","No"]', "liquidityNum": 200_000, "volume24hr": 500_000, "endDate": "2027-02-01T00:00:00Z",
        "acceptingOrders": True, "events": [{"title": "t", "slug": "s"}]}


def mk(mid, q, yes, change=0.0, spread=0.01):
    return {**BASE, "id": mid, "question": q, "outcomePrices": f'["{yes}","{round(1 - yes, 4)}"]',
            "bestBid": round(yes - spread / 2, 4), "bestAsk": round(yes + spread / 2, 4), "oneDayPriceChange": change}


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def desk(markets, clock=None, funnel=None, env=None, mode_ok=True):
    clock = clock or Clock()
    box = {"m": markets}

    def get(url):
        if not mode_ok:
            raise OSError("blocked")
        if "/markets/" in url:
            return next(m for m in box["m"] if m["id"] == url.rsplit("/", 1)[1])
        return box["m"]
    feed = P.MarketFeed(get=get, now=clock)
    book = P.PaperBook(feed, tempfile.mkdtemp(), now=clock)
    d = A.PolymarketAgents(book, funnel, env or {}, now=clock)
    d.box, d.clock = box, clock
    return d


class Agents(unittest.TestCase):
    def test_places_agent_bets_with_name_and_reason(self):
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92), mk("2", "Will Zed coin hit 1 dollar?", 0.06),
                  mk("3", "Will the senate pass the farm bill?", 0.50)])
        r = d.round(force=True)
        self.assertEqual(r["mode"], "live")
        agents = {p["agent"] for p in r["placed"]}
        self.assertEqual(agents, {"Favourite backer", "Long-shot fader"})  # 50c market: no edge, no bet
        for p in d.book.state["open"]:
            self.assertEqual(p["by"], "agents")
            self.assertTrue(p["why"])
            self.assertLessEqual(p["cost"], 10_000 * A.TOP_PCT)
        snap = d.snapshot()
        self.assertEqual(snap["open"], 2)
        self.assertTrue(snap["paper_only"])
        self.assertTrue(any(n["kind"] == "bet" for n in snap["log"]))

    def test_never_bets_on_sample_prices(self):
        d = desk([], mode_ok=False)
        r = d.round(force=True)
        self.assertEqual(r["mode"], "sample")
        self.assertEqual(d.book.state["open"], [])

    def test_paused_or_switched_off_places_nothing(self):
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)])
        d.set_on(False)
        self.assertEqual(d.round(force=True)["placed"], [])
        off = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)], env={"POLYMARKET_AGENTS": "off"})
        self.assertFalse(off.on)
        self.assertEqual(off.round(force=True)["placed"], [])

    def test_take_profit_and_stop_loss_only_touch_agent_bets(self):
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.30, change=0.20), mk("2", "Will Beta beat Gamma?", 0.40)])
        d.round(force=True)
        mine = d.book.bet("2", "YES", 50)  # your own bet
        self.assertEqual(mine["by"], "you")
        agent_bet = next(p for p in d.book.state["open"] if p.get("by") == "agents")
        self.assertEqual(agent_bet["agent"], "Momentum rider")
        # price jumps: the agent bet is up well over 25%, your bet moves too but is left alone
        d.box["m"] = [mk("1", "Will Team Alpha win the cup final?", 0.60), mk("2", "Will Beta beat Gamma?", 0.70)]
        d.clock.t += 400
        r = d.round(force=True)
        self.assertEqual(len(r["sold"]), 1)
        self.assertIn("take profit", r["sold"][0]["reason"])
        self.assertTrue(any(p["id"] == mine["id"] for p in d.book.state["open"]))
        board = {a["agent"]: a for a in d.snapshot()["agents"]}
        self.assertEqual(board["Momentum rider"]["wins"], 1)

        d2 = desk([mk("1", "Will Team Alpha win the cup final?", 0.30, change=0.20)])
        d2.round(force=True)
        d2.box["m"] = [mk("1", "Will Team Alpha win the cup final?", 0.15)]
        d2.clock.t += 400
        sold = d2.round(force=True)["sold"]
        self.assertIn("stop loss", sold[0]["reason"])
        self.assertEqual({a["agent"]: a for a in d2.snapshot()["agents"]}["Momentum rider"]["losses"], 1)

    def test_limits_open_bets_per_day(self):
        many = [mk(str(i), f"Will team number{i} lift trophy{i}?", 0.92) for i in range(30)]
        d = desk(many)
        d.round(force=True)
        self.assertLessEqual(len(d.book.state["open"]), A.MAX_NEW_PER_DAY)
        self.assertEqual(d.snapshot()["new_today"], len(d.book.state["open"]))

    def test_daily_loss_stop(self):
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)])
        with d.book.lock:
            d._new_day(d.clock())
            d.auto["day_start"] = 10_000 / (1 - A.DAILY_STOP_PCT * 1.5)  # pretend we already lost 4.5% today
        self.assertEqual(d.round(force=True)["placed"], [])
        self.assertTrue(any(n["kind"] == "stop" for n in d.snapshot()["log"]))

    def test_agent_bets_refuse_live_money(self):
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)])
        d.round(force=True)
        with self.assertRaises(P.Refused):
            d.book.bet("1", "NO", 10, live=True, by="agents", agent="Favourite backer")


class News(unittest.TestCase):
    def funnel_with(self, title, sources, published):
        f = sf.SignalFunnel(sf.SignalStore(":memory:"))
        for i, src in enumerate(sources):
            f.ingest(sf.RawSignal(signal_id=f"n{i}", stream_type=sf.StreamType.WORLD_MARKET_NEWS, source_name=src,
                                  source_tier=2, title=title + ("" if i == 0 else " injury"),
                                  published_at_utc=published, ingested_at_utc=published))
        return f

    def test_news_matches_markets_by_key_words(self):
        m = P.parse_market(mk("1", "Will the Fed cut interest rates in December?", 0.5))
        ev = {"title": "Fed signals December interest rate cut", "strength": 0.8, "status": "ACTIVE"}
        self.assertIsNotNone(A.news_for(m, [ev]))
        self.assertIsNone(A.news_for(m, [{"title": "Lakers beat Celtics", "strength": 0.9, "status": "ACTIVE"}]))

    def test_fresh_news_blocks_slow_agents_and_scout_follows_the_move(self):
        clock = Clock()
        now = A._utc(clock())
        f = self.funnel_with("Team Alpha star striker ruled out of cup final", ["reuters.com", "apnews.com"], now)
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)], clock=clock, funnel=f)
        self.assertEqual(d.round(force=True)["placed"], [])  # favourite, but fresh news: Risk keeps the slow agents out

        clock2 = Clock()
        f2 = self.funnel_with("Team Alpha star striker ruled out of cup final", ["reuters.com", "apnews.com"], A._utc(clock2()))
        d2 = desk([mk("1", "Will Team Alpha win the cup final?", 0.40, change=-0.05)], clock=clock2, funnel=f2)
        placed = d2.round(force=True)["placed"]  # price falling the news' way, under 8c since it broke
        self.assertEqual([(p["agent"], p["side"]) for p in placed], [("News scout", "NO")])
        self.assertIn("2 sources", placed[0]["why"])

        clock3 = Clock()  # no price on record from when the news broke: the scout can't tell, so it stays out
        f3 = self.funnel_with("Team Alpha star striker ruled out of cup final", ["reuters.com", "apnews.com"], A._utc(clock3.t - 3600))
        d3 = desk([mk("1", "Will Team Alpha win the cup final?", 0.40, change=-0.05)], clock=clock3, funnel=f3)
        self.assertEqual(d3.round(force=True)["placed"], [])

    def test_priced_in_news_is_not_chased(self):
        clock = Clock()
        f = self.funnel_with("Team Alpha star striker ruled out of cup final", ["reuters.com", "apnews.com"], A._utc(clock()))
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.50)], clock=clock, funnel=f)
        self.assertEqual(d.round(force=True)["placed"], [])  # news, but the price hasn't moved: nobody bets
        clock.t += 400
        d.box["m"] = [mk("1", "Will Team Alpha win the cup final?", 0.38, change=-0.15)]  # moved 12c: priced in
        self.assertEqual(d.round(force=True)["placed"], [])


if __name__ == "__main__":
    unittest.main()


class WalletLink(unittest.TestCase):
    """Bets are paid from the practice wallet and paid back into it."""

    def test_bets_go_out_of_and_back_into_the_wallet(self):
        from trading.wallet import Wallet
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.30, change=0.20)])
        w = Wallet(tempfile.mkdtemp(), env={}, clock=d.clock)
        d.book.wallet = w
        start = w.data["cash"]
        pos = d.round(force=True)["placed"][0]
        self.assertAlmostEqual(w.data["cash"], start - pos["cost"], places=2)
        self.assertEqual(w.data["ledger"][-1]["kind"], "trade_out")
        d.box["m"] = [mk("1", "Will Team Alpha win the cup final?", 0.60)]
        d.clock.t += 400
        sold = d.round(force=True)["sold"][0]
        self.assertEqual(w.data["ledger"][-1]["kind"], "trade_in")
        self.assertAlmostEqual(w.data["cash"], start + sold["pnl"], places=1)
        snap = w.snapshot(polymarket={"total": sold["pnl"], "linked": True, "open_value": 0.0, "open": 0})
        self.assertAlmostEqual(snap["total"], w.data["cash"], places=2)  # profit counted once

    def test_a_bet_the_wallet_cant_pay_for_is_refused(self):
        from trading.wallet import Wallet
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)])
        w = Wallet(tempfile.mkdtemp(), env={})
        w.move("withdraw", w.data["cash"] - 3)
        d.book.wallet = w
        with self.assertRaises(P.Refused):
            d.book.feed.markets()
            d.book.bet("1", "YES", 50)
        self.assertEqual(d.book.state["open"], [])
        self.assertEqual(w.data["cash"], 3)

    def test_reset_returns_open_stakes(self):
        from trading.wallet import Wallet
        d = desk([mk("1", "Will Team Alpha win the cup final?", 0.92)])
        w = Wallet(tempfile.mkdtemp(), env={})
        d.book.wallet = w
        start = w.data["cash"]
        d.round(force=True)
        self.assertLess(w.data["cash"], start)
        d.book.reset()
        self.assertEqual(w.data["cash"], start)
        self.assertIn("auto", d.book.state)
