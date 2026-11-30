"""Signal Funnel replay: the desk's real news path with and without the funnel, on a practice market.

    python3 tools/funnel_replay.py            # writes trading/data/funnel_replay.json

Why a practice market: the price replays (MARKET=history) have no headlines, and the cloud can't reach the
news sites' archives, so there is no real headline history with exact published / ingested times to replay.
This lab builds one, with mina's two premises written down as parameters instead of hidden:

  1. Syndication: one story is reprinted verbatim by several low-tier sites. Rumours (no real price impact)
     spread mostly by reprints; real stories also get independent rewrites by other wires.
  2. Lateness: some copies reach us long after they were published, when the price has already moved.

Everything after the wire is the real code: trading/news_feed.LiveNewsFeed (RSS parsing, symbol matching,
same-story merge, two-source rule, and the funnel when on), trading/reading_room.ReadingRoom (the reader, the
90-minute fade, 60% chart / 40% news view). The desk opens a paper trade when the room's view is confident
(CONFIDENT) with news under 90 minutes old, holds HOLD_MINS, pays COST_BPS.

The "neutral" world turns both premises off (no rumours, no reprints, no late copies): the funnel should not
cost much there. Five seeds per world; nothing is tuned on the results.
"""

from __future__ import annotations

import json
import math
import random
import sys
from email.utils import format_datetime
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from trading import signal_funnel as sf  # noqa: E402
from trading.news_feed import LiveNewsFeed  # noqa: E402
from trading.reading_room import CONFIDENT, ReadingRoom  # noqa: E402

SYMBOLS = {"NVDA": "Nvidia", "TSLA": "Tesla", "AAPL": "Apple", "AMD": "AMD"}
DAYS = 20
T0 = 1_793_000_000.0  # a Monday in Oct 2026, 00:00 UTC-ish
VOL = 0.0007  # per-minute stdev of the practice prices
STORY_EVERY_MINS = 150  # per symbol, on average
HOLD_MINS, COST_BPS, FRESH = 60, 2.0, 90
POLL = 5  # minutes between feed polls (the live feed: 5 minutes)
GN = "https://news.google.com/rss/search?q=practice"

BULL = ("{n} beats estimates and raises guidance", "{n} gets an analyst upgrade", "{n} wins regulatory approval",
        "{n} shares surge on record demand", "{n} announces record buyback")
BEAR = ("{n} misses estimates", "{n} downgraded by analysts", "{n} faces probe over accounts",
        "{n} hit with lawsuit", "{n} shares plunge after recall")
REWRITE = (" in latest quarter", ", sources say", " as investors react", ", report shows")
WIRES = ("Reuters", "Bloomberg", "BusinessWire")
REWRITERS = ("CNBC", "MarketWatch", "Barron's", "Dow Jones")
SMALL = ("Yahoo Finance", "Benzinga", "InvestorPlace", "Motley Fool", "Zacks", "TipRanks", "Insider Monkey",
         "Seeking Alpha", "Finbold", "Coinspeaker")

WORLDS = {
    # mina's premises on: a fifth of stories are rumours, reprints are common, ~30% of copies arrive late
    "noisy": {"rumour": 0.2, "reprints": (0, 6), "rumour_reprints": (2, 8), "late": 0.3, "rewrite": 0.6},
    # premises off: every story is real, no reprints, everything arrives on time
    "neutral": {"rumour": 0.0, "reprints": (0, 0), "rumour_reprints": (0, 0), "late": 0.0, "rewrite": 0.6},
}


def build(seed: int, world: dict):
    """Prices per minute and the wire: (visible_at, published_at, symbol, title, publisher)."""
    rng = random.Random(f"funnel-replay:{seed}")
    n = DAYS * 1440
    drift = {s: [0.0] * n for s in SYMBOLS}
    wire, stories = [], 0
    for s, name in SYMBOLS.items():
        t = 0
        while True:
            t += int(rng.expovariate(1 / STORY_EVERY_MINS)) + 1
            if t >= n - 300:
                break
            stories += 1
            sign = rng.choice((1, -1))
            # a story number keeps two different stories with the same template apart (real headlines differ)
            title = rng.choice(BULL if sign > 0 else BEAR).format(n=name) + f" ({rng.randint(100, 999)})"
            rumour = rng.random() < world["rumour"]
            if not rumour:  # a real story: informed money moves the price over the next hour
                impact = rng.uniform(0.006, 0.015) * sign
                for k in range(60):
                    drift[s][t + k] += impact / 60
            copies = [(rng.choice(SMALL if rumour else WIRES), title, t)]
            lo, hi = world["rumour_reprints" if rumour else "reprints"]
            copies += [(rng.choice(SMALL), title, t + rng.randint(5, 120)) for _ in range(rng.randint(lo, hi))]
            if not rumour and rng.random() < world["rewrite"]:
                copies.append((rng.choice(REWRITERS), title + rng.choice(REWRITE), t + rng.randint(5, 60)))
            for pub, text, at in copies:
                lag = rng.randint(30, 240) if rng.random() < world["late"] else rng.randint(0, 10)
                wire.append((at + lag, at, s, text, pub))
    prices = {}
    for s in SYMBOLS:
        p, path = 100.0, []
        for i in range(n):
            p *= math.exp(drift[s][i] + rng.gauss(0, VOL))
            path.append(p)
        prices[s] = path
    wire.sort()
    return prices, wire, stories


def rss(items) -> bytes:
    body = "".join(f"<item><title>{t} - {pub}</title><pubDate>{format_datetime(datetime.fromtimestamp(T0 + at * 60, timezone.utc))}"
                   f"</pubDate></item>" for _, at, _, t, pub in items)
    return f"<?xml version='1.0'?><rss><channel>{body}</channel></rss>".encode()


def run(seed: int, world: dict, funnel: bool) -> dict:
    prices, wire, stories = build(seed, world)
    clock = {"t": T0}
    shown = {"items": []}
    fn = sf.SignalFunnel(sf.SignalStore(":memory:")) if funnel else False
    feed = LiveNewsFeed(list(SYMBOLS), get=lambda url: rss(shown["items"]), start_thread=False,
                        clock=lambda: clock["t"], funnel=fn, extras=False)
    feed.sources = lambda: [(GN, None)]
    room = ReadingRoom(list(SYMBOLS))
    n = DAYS * 1440
    w = 0
    open_pos, trades = {}, []
    for i in range(n):
        now = T0 + i * 60
        clock["t"] = now
        px = {s: prices[s][i] for s in SYMBOLS}
        feed.mark_prices(px, now)
        if i % POLL == 0:
            while w < len(wire) and wire[w][0] <= i:
                w += 1
            # the feed lists what was delivered in the last 6 hours (the live feed's own age cut does the rest)
            shown["items"] = [x for x in wire[:w] if x[0] > i - 360]
            feed.poll_once()
        views = room.update(px, feed.tick({}, i), now)
        for s in SYMBOLS:
            pos = open_pos.get(s)
            if pos and i - pos[0] >= HOLD_MINS:
                move = (px[s] / pos[1] - 1) * pos[2] - COST_BPS / 1e4
                trades.append(move)
                del open_pos[s]
            v = views[s]
            if s not in open_pos and abs(v.direction) >= CONFIDENT and v.news and v.news_age_mins is not None \
                    and v.news_age_mins <= FRESH and v.news * v.direction > 0:
                open_pos[s] = (i, px[s], 1 if v.direction > 0 else -1)
    wins = [m for m in trades if m > 0]
    losses = [-m for m in trades if m <= 0]
    st = feed.status()
    return {"trades": len(trades), "wins": len(wins), "win_rate": round(len(wins) / len(trades), 4) if trades else None,
            "avg_bps": round(sum(trades) / len(trades) * 1e4, 2) if trades else None,
            "pf": round(sum(wins) / sum(losses), 3) if losses else None, "stories": stories, "copies": len(wire),
            "priced_in": st.get("priced_in", 0), "syndicated": st.get("syndicated", 0)}


def total(rows: list[dict]) -> dict:
    t = sum(r["trades"] for r in rows)
    w = sum(r["wins"] for r in rows)
    bps = sum((r["avg_bps"] or 0) * r["trades"] for r in rows)
    return {"trades": t, "wins": w, "win_rate": round(w / t, 4) if t else None, "avg_bps": round(bps / t, 2) if t else None,
            "priced_in": sum(r["priced_in"] for r in rows), "syndicated": sum(r["syndicated"] for r in rows)}


def main(seeds=(1, 2, 3, 4, 5)) -> dict:
    out = {"about": __doc__.strip().splitlines()[0], "days_per_seed": DAYS, "seeds": list(seeds),
           "symbols": list(SYMBOLS), "hold_mins": HOLD_MINS, "cost_bps": COST_BPS, "worlds": {}}
    for name, world in WORLDS.items():
        before = [run(s, world, False) for s in seeds]
        after = [run(s, world, True) for s in seeds]
        out["worlds"][name] = {"assumptions": world, "before": total(before), "after": total(after),
                               "per_seed": [{"seed": s, "before": b, "after": a} for s, b, a in zip(seeds, before, after)]}
        print(name, "before", total(before), "\n", name, "after ", total(after), flush=True)
    nb, na = out["worlds"]["noisy"]["before"], out["worlds"]["noisy"]["after"]
    ub, ua = out["worlds"]["neutral"]["before"], out["worlds"]["neutral"]["after"]
    out["summary"] = {"noisy": {"before": nb, "after": na}, "neutral": {"before": ub, "after": ua},
                      "note": "Practice-market replay (no real headline archive with published/ingested times "
                              "exists to replay). Noisy = mina's premises on (rumours, verbatim reprints, late "
                              "copies); neutral = off."}
    path = Path(__file__).resolve().parents[1] / "trading" / "data" / "funnel_replay.json"
    path.write_text(json.dumps(out, indent=1) + "\n")
    return out


if __name__ == "__main__":
    main()
