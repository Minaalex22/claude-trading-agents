"""Real money trades only the markets that made money on real prices (trading/live_markets.py)."""
import unittest

from trading import live_markets, live_orders, one_account


def acct():
    return {"risk": {"stopped": False, "breaches": [], "max_open": 2, "gross_limit": 1e9, "live_max_order": 500},
            "totals": {"open_positions": 0, "equity": 100_000, "gross_exposure": 0}, "by_symbol": []}


class LiveMarketsTest(unittest.TestCase):
    def test_proven_set(self):
        self.assertEqual(set(live_markets.PROVEN), {"SPX", "MSFT", "AAPL", "BTC"})
        for s in ("SPY", "US500", "BTCUSD", "BTC/USDT", "aapl", "MSFT"):
            self.assertTrue(live_markets.allowed(s), s)
        for s in ("XAUUSD", "GOLD", "PAXG", "ETH", "ETHUSD", "USDJPY", "EURUSD", "NVDA", "TSLA"):
            self.assertFalse(live_markets.allowed(s), s)

    def test_every_proven_market_won_both_periods(self):
        for m in live_markets.PROVEN.values():
            self.assertGreater(m["pf"], 1.35)
            self.assertGreater(m["unseen_pf"], 1.35)
            self.assertGreater(m["unseen_net"], 0)

    def test_live_ticket_refuses_gold_and_eth(self):
        for s in ("XAUUSD", "ETHUSD", "EURUSD"):
            with self.assertRaises(one_account.Refused) as e:
                one_account.check_order(acct(), "mt5", s, 100, "live", stop_loss=1, entry=2)
            self.assertIn("demo", str(e.exception))
        one_account.check_order(acct(), "mt5", "US500", 100, "live", stop_loss=99, entry=100)  # allowed

    def test_demo_still_trades_everything(self):
        one_account.check_order(acct(), "mt5", "XAUUSD", 100, "demo")
        one_account.check_order(acct(), "mt5", "ETHUSD", 100, "demo")

    def test_queue_drops_unproven_symbols(self):
        lim = live_orders.Limits({"LIVE_MAX_ORDER_USD": "500", "LIVE_MAX_DAY_USD": "800", "LIVE_SYMBOLS": "AAPL,GOLD,ETH,NVDA"})
        self.assertEqual(lim.symbols, {"AAPL"})
        lim = live_orders.Limits({"LIVE_MAX_ORDER_USD": "500", "LIVE_MAX_DAY_USD": "800"})
        self.assertEqual(lim.symbols, {"AAPL", "MSFT", "SPY", "BTC"})

    def test_queue_stays_off_without_money_limits(self):
        self.assertFalse(live_orders.Limits({}).on)

    def test_account_view_lists_them(self):
        v = one_account.combine([], "demo", {})
        self.assertEqual([m["symbol"] for m in v["live_markets"]["allowed"]], ["SPX", "MSFT", "AAPL", "BTC"])
        self.assertIn("GOLD", [m["symbol"] for m in v["live_markets"]["excluded"]])


if __name__ == "__main__":
    unittest.main()
