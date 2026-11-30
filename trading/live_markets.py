"""Which markets real money may trade (mina, 27 Nov 2026): only the ones that made money on real prices.

Paper and demo keep trading everything. This list only narrows the LIVE path: the One account order ticket when the
switch is on Live (MT5, eToro, IBKR) and the real-money proposal queue (trading/live_orders.py, moomoo bridge).

Numbers: tools/orbit_backtest.py daily real-price replay (trading/data/orbit_backtest.json), with the settings tuned
on 2020-2022 and 2023-2026 kept as the unseen test. A market is in only if it made money in BOTH periods.
It never switches real money on: that still needs broker keys, LIVE_MONEY=on and GO LIVE on /account.
"""
from __future__ import annotations

import os

# symbol -> replay numbers (2020-22 / 2023-26 unseen); aliases trade the same thing on other brokers
PROVEN = {
    "SPX": {"name": "S&P 500", "trades": 17, "win_rate": 76, "pf": 8.13, "net": 2560, "unseen_pf": 5.10, "unseen_net": 475},
    "MSFT": {"name": "Microsoft", "trades": 15, "win_rate": 67, "pf": 4.23, "net": 2199, "unseen_pf": 4.56, "unseen_net": 798},
    "AAPL": {"name": "Apple", "trades": 12, "win_rate": 42, "pf": 2.45, "net": 1170, "unseen_pf": 4.50, "unseen_net": 535},
    "BTC": {"name": "Bitcoin", "trades": 44, "win_rate": 50, "pf": 3.10, "net": 4702, "unseen_pf": 2.64, "unseen_net": 1697},
}
ALIASES = {"SPY": "SPX", "US500": "SPX", "SPX500": "SPX", "US500CASH": "SPX", "BTCUSD": "BTC", "BTCUSDT": "BTC",
           "XBTUSD": "BTC", "AAPL.US": "AAPL", "MSFT.US": "MSFT"}

# symbol -> why it stays on paper
EXCLUDED = {
    "GOLD": "lost 2020-22 (-$2,034, 1 win in 21) and the intraday gold noise band lost in 2025-26 (PF 0.73); "
            "only +$149 over 7 years",
    "ETH": "lost on unseen 2023-26 prices (-$221, PF 0.84)",
    "USDJPY": "lost (-$154, PF 0.01, 1 win in 5), benched",
    "EURUSD": "lost (-$68, 0 wins), forex majors benched",
    "GBPUSD": "forex majors benched (only 6 small trades)",
    "AUDUSD": "forex majors benched (only 2 trades)",
    "NVDA": "no trades in the replay yet, not proven",
    "TSLA": "no trades in the replay yet, not proven",
    "AMZN": "no trades in the replay yet, not proven",
    "PELOSI": "Congress buys: PF 2.31 but only 20 trades, mostly the 2020-26 bull run; stays on paper",
}


def norm(symbol) -> str:
    s = str(symbol or "").upper().strip().replace("/", "").replace("-", "").replace("_", "")
    if s in ALIASES:
        return ALIASES[s]
    if s.startswith("XAU") or s in ("PAXG", "XAUUSD"):
        return "GOLD"
    for tail in ("USDT", "USD"):
        if s.endswith(tail) and s[:-len(tail)] in ("BTC", "ETH"):
            return s[:-len(tail)]
    return s


def allowed(symbol) -> bool:
    return norm(symbol) in PROVEN


def why_not(symbol) -> str:
    key = norm(symbol)
    reason = EXCLUDED.get(key, "not in the proven list")
    return (f"Live trades only the markets that made money on real prices ({', '.join(PROVEN)}). "
            f"{key or symbol}: {reason}. It keeps trading on demo.")


def default_symbols() -> list[str]:
    """What the real-money queue uses when LIVE_SYMBOLS is not set (SPY is the S&P 500 a share broker can buy)."""
    return ["AAPL", "MSFT", "SPY", "BTC"]


def filter_symbols(symbols) -> set[str]:
    """LIVE_SYMBOLS narrowed to proven markets (a gold or ETH entry there is dropped)."""
    return {s for s in symbols if allowed(s)}


def view(env=os.environ) -> dict:
    return {"allowed": [{"symbol": k, **v} for k, v in PROVEN.items()],
            "excluded": [{"symbol": k, "why": v} for k, v in EXCLUDED.items()],
            "source": "tools/orbit_backtest.py real-price daily replay 2020-2026 (2023-26 unseen)",
            "note": "Demo and paper still trade every market. Live is limited to these."}
