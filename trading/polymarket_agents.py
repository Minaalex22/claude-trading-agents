"""Polymarket agents: the desk places and manages its own PAPER bets on real Polymarket prices.

Every round (5 minutes by default, in the background) the desk:
1. Reads the real markets (trading/polymarket_live.py MarketFeed). On the built-in sample markets it does nothing:
   no pretend bets on pretend prices.
2. Saves each market's mid price into the Signal Funnel's price table, so the funnel can tell when news on a
   market is already priced in (the funnel's own 8-cent rule).
3. Matches the funnel's live news events to markets by shared words. A market with fresh, strong news that the
   price hasn't caught up with is risky for the slow agents, so Risk blocks them there; the News scout follows
   the move only when the price is already moving the news' way but by less than 8 cents.
4. Four agents each put forward a bet from the lean's rules (lean() in polymarket_live.py):
     Favourite backer  - heavy favourites are a bit underpriced on prediction markets
     Long-shot fader   - cheap long shots are usually overpriced, so buy NO
     Momentum rider    - a big 1-day move often keeps going a little
     News scout        - funnel news, 2+ independent sources, price moving its way and not priced in
   Risk then sizes it (about 1% of paper money, more with confidence, never over 2.5%) and checks the limits:
   open agent bets, new bets a day, cash kept back, and a daily loss stop.
5. Manages its own open bets: take profit, stop loss, sell when the agents change their mind, and holds the rest
   to the market's result (the paper book pays $1 a share on a win).

Each bet records the agent that made it and why, so the page shows every agent's wins, losses and profit.
Your own bets from the ticket are never touched by the agents.

Paper only. Nothing here can send an order to Polymarket: bets go through PaperBook.bet, which refuses live
money, and Polymarket is blocked in Australia. POLYMARKET_AGENTS=off turns the desk off.
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timezone

from .polymarket_live import MAX_BET_PCT, PaperBook, Refused

AGENTS = ("Favourite backer", "Long-shot fader", "Momentum rider", "News scout")
EVERY_SECONDS = 300
BASE_PCT = 0.01  # a normal agent bet is 1% of paper money
TOP_PCT = 0.025  # never more than 2.5% on one agent bet (the book's own cap is 5%)
MIN_STAKE = 5.0
MAX_AGENT_OPEN = 12
MAX_NEW_PER_DAY = 10
CASH_RESERVE = 0.40  # keep at least 40% of paper money as cash
DAILY_STOP_PCT = 0.03  # agents stop opening bets after losing 3% of paper money in a day
MIN_CONFIDENCE = 8  # lean() confidence 0-100; 8 = at least 0.8c of edge after spread and fees
TAKE_PROFIT = 0.25  # sell when an agent bet is up 25%
STOP_LOSS = 0.30  # sell when it is down 30%
NEWS_MIN_STRENGTH = 0.45
NEWS_MIN_SOURCES = 2
NEWS_MOVE = 0.03  # the price has moved at least 3c the news' way today...
PRICED_IN = 0.08  # ...but under 8c since the news came out (the funnel's rule)
MATCH_WORDS = 2  # a news event matches a market when they share 2+ key words
LOG_LIMIT = 80

_STOP = {"will", "the", "a", "an", "and", "or", "of", "in", "on", "at", "by", "to", "for", "be", "is", "are", "with",
         "before", "after", "end", "than", "over", "under", "yes", "no", "who", "what", "which", "when", "win", "wins",
         "next", "this", "that", "new", "says", "say", "his", "her", "its", "their", "from", "as", "up", "down",
         "2025", "2026", "2027", "december", "january", "november", "price", "market", "above", "below", "reach"}


def key_words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9]{2,}", (text or "").lower()) if w not in _STOP}


def _utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def news_for(market: dict, events: list[dict]) -> dict | None:
    """The strongest live funnel event that shares MATCH_WORDS+ key words with the market, or None."""
    words = key_words(f"{market.get('question', '')} {market.get('group', '')}")
    best = None
    for ev in events:
        shared = words & key_words(ev.get("title", ""))
        if len(shared) >= MATCH_WORDS and (best is None or ev.get("strength", 0) > best.get("strength", 0)):
            best = {**ev, "shared": sorted(shared)[:6]}
    return best


def propose(m: dict, news: dict | None, news_move: float | None) -> tuple[str, str, str] | None:
    """(agent, side, why) for the one agent that wants this market, or None. Risk is checked after."""
    lv = m.get("lean") or {}
    fresh = bool(news and news.get("status") == "ACTIVE" and news.get("strength", 0) >= NEWS_MIN_STRENGTH)
    if news and news.get("status") == "ACTIVE" and (news.get("independent_sources") or 0) >= NEWS_MIN_SOURCES \
            and abs(m.get("change_1d") or 0) >= NEWS_MOVE and news_move is not None and abs(news_move) < PRICED_IN \
            and 0.05 < m["yes"] < 0.95 and m["liquidity"] >= 5_000 and m["spread"] <= 0.05:
        side = "YES" if (m.get("change_1d") or 0) > 0 else "NO"
        return ("News scout", side, f"news from {news['independent_sources']} sources ({news['title'][:80]}); "
                f"price moving {m['change_1d'] * 100:+.0f}c today, not priced in yet")
    if not lv.get("side") or lv.get("confidence", 0) < MIN_CONFIDENCE:
        return None
    if fresh:  # Risk: fresh news the price hasn't settled on; the slow agents stay out
        return None
    reasons = " ".join(lv.get("reasons") or [])
    if "moved" in reasons and not (news and news.get("status") == "PRICED_IN"):  # priced-in news: don't chase
        if abs(m.get("change_1d") or 0) >= 0.05:
            side = "YES" if m["change_1d"] > 0 else "NO"
            if side == lv["side"]:
                return ("Momentum rider", side, f"moved {m['change_1d'] * 100:+.0f}c today; agents' odds {lv['fair'] * 100:.0f}c "
                        f"vs price {m['yes'] * 100:.0f}c")
    if "favourite" in reasons:
        return ("Favourite backer", lv["side"], f"strong favourite at {m['yes'] * 100:.0f}c; fair {lv['fair'] * 100:.0f}c")
    if "long shot" in reasons:
        return ("Long-shot fader", lv["side"], f"long shot at {m['yes'] * 100:.0f}c is usually overpriced; fair {lv['fair'] * 100:.0f}c")
    return None


class PolymarketAgents:
    """The agents' paper desk on top of one PaperBook. Its settings and log live in the book's file."""

    def __init__(self, book: PaperBook, funnel=None, env=os.environ, now=time.time):
        self.book, self.funnel, self.now = book, funnel, now
        self.lock = threading.Lock()
        self.every = max(60.0, float(env.get("POLYMARKET_AGENTS_EVERY") or EVERY_SECONDS))
        self.env_on = env.get("POLYMARKET_AGENTS", "on").strip().lower() not in ("off", "0", "false", "no")
        self.last_round = 0.0
        self.last_error: str | None = None
        with book.lock:
            a = book.state.setdefault("auto", {})
            a.setdefault("on", True)
            a.setdefault("day", "")
            a.setdefault("new_today", 0)
            a.setdefault("day_start", None)
            a.setdefault("rounds", 0)
            a.setdefault("log", [])

    # ------------------------------------------------------------- state

    @property
    def auto(self) -> dict:
        return self.book.state.setdefault("auto", {"on": True, "day": "", "new_today": 0, "day_start": None,
                                                   "rounds": 0, "log": []})

    @property
    def on(self) -> bool:
        return self.env_on and bool(self.auto.get("on", True))

    def set_on(self, on: bool) -> dict:
        with self.book.lock:
            self.auto["on"] = bool(on)
            self._note("on" if on else "off", "agents switched " + ("on" if on else "off"))
            self.book._save()
        return self.snapshot()

    def _note(self, kind: str, text: str) -> None:  # caller holds book.lock
        log = self.auto.setdefault("log", [])
        log.append({"at": round(self.now()), "kind": kind, "text": text[:220]})
        del log[:-LOG_LIMIT]

    def _agent_open(self) -> list[dict]:
        return [p for p in self.book.state["open"] if p.get("by") == "agents"]

    # ------------------------------------------------------------- one round

    def _funnel_events(self, now_utc: str) -> list[dict]:
        if self.funnel is None:
            return []
        try:
            return [e for e in self.funnel.snapshot(now_utc, limit=120)["events"] if e["status"] in ("ACTIVE", "PRICED_IN")]
        except Exception as e:  # noqa: BLE001 - no news is not a reason to stop
            self.last_error = f"funnel: {type(e).__name__}"
            return []

    def _snap_prices(self, markets: list[dict], now_utc: str) -> None:
        if self.funnel is None:
            return
        try:
            for m in markets:
                self.funnel.store.record_price_snapshot("pm:" + m["id"], round((m["bid"] + m["ask"]) / 2, 4), now_utc,
                                                        best_bid=m["bid"], best_ask=m["ask"])
        except Exception as e:  # noqa: BLE001
            self.last_error = f"price snapshots: {type(e).__name__}"

    def _move_since(self, m: dict, news: dict | None, now_utc: str) -> float | None:
        """How far the YES price moved since the news first reached us (None if we have no price from then)."""
        if not news or self.funnel is None:
            return None
        try:
            return self.funnel.store.get_price_move("pm:" + m["id"], news.get("first_seen") or now_utc, now_utc)
        except Exception:  # noqa: BLE001
            return None

    def _new_day(self, now: float) -> None:  # caller holds book.lock
        a = self.auto
        if a.get("day") != _day(now):
            a["day"], a["new_today"], a["day_start"] = _day(now), 0, round(self.book.equity(), 2)

    def manage(self) -> list[dict]:
        """Take profit, stop loss, or sell when the agents changed their mind. Only the agents' own bets."""
        out = []
        for pos in list(self._agent_open()):
            m = self.book.feed.by_id.get(pos["market_id"])
            if not m or m.get("closed") or not m.get("accepting", True):
                continue  # resolving: the book pays it out
            exit_px = PaperBook.exit_price(m, pos["side"])
            value = pos["shares"] * exit_px
            ret = value / pos["cost"] - 1 if pos["cost"] else 0.0
            lv = m.get("lean") or {}
            reason = None
            if ret >= TAKE_PROFIT:
                reason = f"take profit (+{ret * 100:.0f}%)"
            elif ret <= -STOP_LOSS:
                reason = f"stop loss ({ret * 100:.0f}%)"
            elif lv.get("side") and lv["side"] != pos["side"] and lv.get("confidence", 0) >= MIN_CONFIDENCE:
                reason = "agents changed their mind"
            if not reason:
                continue
            try:
                done = self.book.sell(pos["id"], reason)
            except Refused:
                continue
            out.append(done)
            with self.book.lock:
                self._note("sell", f"{pos.get('agent', 'agents')} sold #{pos['id']} {pos['side']} "
                                   f"\"{pos['question'][:70]}\": {reason}, {done['pnl']:+.2f}")
                self.book._save()
        return out

    def open_new(self, markets: list[dict], events: list[dict], now_utc: str) -> list[dict]:
        placed = []
        with self.book.lock:
            self._new_day(self.now())
            a = dict(self.auto)
        equity = self.book.equity()
        day_pnl = equity - (a.get("day_start") or equity)
        if day_pnl <= -DAILY_STOP_PCT * (a.get("day_start") or equity):
            with self.book.lock:
                if not any(n["kind"] == "stop" and n["at"] > self.now() - 86_400 for n in self.auto["log"]):
                    self._note("stop", f"daily loss stop: {day_pnl:+.2f} today, no new agent bets until tomorrow (UTC)")
                    self.book._save()
            return placed
        held = {p["market_id"] for p in self.book.state["open"]}
        ideas = []
        for m in markets:
            if m["id"] in held or m.get("closed") or not m.get("accepting", True):
                continue
            news = news_for(m, events)
            idea = propose(m, news, self._move_since(m, news, now_utc))
            if idea:
                conf = (m.get("lean") or {}).get("confidence", 0)
                ideas.append((conf + (25 if idea[0] == "News scout" else 0), m, idea))
        ideas.sort(key=lambda t: -t[0])
        for score, m, (agent, side, why) in ideas:
            if len(self._agent_open()) >= MAX_AGENT_OPEN or self.auto.get("new_today", 0) >= MAX_NEW_PER_DAY:
                break
            equity = self.book.equity()
            conf = min(100, score)
            usd = round(min(TOP_PCT, BASE_PCT * (0.6 + conf / 50)) * equity, 2)
            usd = min(usd, round(equity * MAX_BET_PCT, 2))
            if usd < MIN_STAKE or self.book.state["cash"] - usd < CASH_RESERVE * equity:
                break
            try:
                pos = self.book.bet(m["id"], side, usd, by="agents", agent=agent, why=why)
            except Refused as e:
                with self.book.lock:
                    self._note("skip", f"{agent} skipped \"{m['question'][:70]}\": {e}")
                continue
            placed.append(pos)
            with self.book.lock:
                self.auto["new_today"] = self.auto.get("new_today", 0) + 1
                self._note("bet", f"{agent} bet ${usd:,.2f} {side} @ {pos['price'] * 100:.0f}c on \"{m['question'][:70]}\": {why}")
                self.book._save()
        return placed

    def round(self, force: bool = False) -> dict:
        """One pass: settle, read markets, manage open agent bets, open new ones. Safe to call often."""
        with self.lock:
            now = self.now()
            if not force and now - self.last_round < self.every:
                return {"ran": False}
            self.last_round = now
            feed = self.book.feed.markets()
            self.book.settle()
            result = {"ran": True, "mode": feed["mode"], "sold": [], "placed": []}
            if feed["mode"] != "live":
                result["why"] = "Polymarket not reachable: agents don't bet on sample prices"
                self.last_error = feed.get("error")
                return result
            markets = feed["markets"]
            now_utc = _utc(now)
            self._snap_prices(markets, now_utc)
            self.book.record_leans(markets)
            result["sold"] = self.manage()
            if self.on:
                result["placed"] = self.open_new(markets, self._funnel_events(now_utc), now_utc)
            with self.book.lock:
                self.auto["rounds"] = self.auto.get("rounds", 0) + 1
                self.auto["last_round"] = round(now)
                self.book._save()
            self.last_error = None
            return result

    def loop(self) -> None:  # background thread
        while True:
            try:
                self.round()
            except Exception as e:  # noqa: BLE001 - one bad round never stops the desk
                self.last_error = f"{type(e).__name__}: {e}"[:200]
            time.sleep(30)

    # ------------------------------------------------------------- the page

    def snapshot(self) -> dict:
        st = self.book.state
        board = {name: {"agent": name, "bets": 0, "open": 0, "wins": 0, "losses": 0, "pnl": 0.0} for name in AGENTS}
        for c in st["closed"]:
            if c.get("by") == "agents" and c.get("agent") in board:
                b = board[c["agent"]]
                b["bets"] += 1
                b["pnl"] += c["pnl"]
                b["wins" if c["pnl"] > 0 else "losses"] += 1
        unreal = 0.0
        for p in st["open"]:
            if p.get("by") == "agents" and p.get("agent") in board:
                m = self.book.feed.by_id.get(p["market_id"])
                val = p["shares"] * (PaperBook.exit_price(m, p["side"]) if m else p["price"])
                board[p["agent"]]["open"] += 1
                board[p["agent"]]["pnl"] += val - p["cost"]
                unreal += val - p["cost"]
        rows = []
        for b in board.values():
            done = b["wins"] + b["losses"]
            rows.append({**b, "pnl": round(b["pnl"], 2), "win_rate": round(b["wins"] / done * 100, 1) if done else None})
        agent_closed = [c for c in st["closed"] if c.get("by") == "agents"]
        wins = sum(1 for c in agent_closed if c["pnl"] > 0)
        realised = sum(c["pnl"] for c in agent_closed)
        a = self.auto
        return {"on": self.on, "env_on": self.env_on, "every_s": round(self.every), "rounds": a.get("rounds", 0),
                "last_round": a.get("last_round"), "new_today": a.get("new_today", 0), "max_new_per_day": MAX_NEW_PER_DAY,
                "open": len(self._agent_open()), "max_open": MAX_AGENT_OPEN, "bets": len(agent_closed), "wins": wins,
                "win_rate": round(wins / len(agent_closed) * 100, 1) if agent_closed else None,
                "realised": round(realised, 2), "unrealised": round(unreal, 2), "pnl": round(realised + unreal, 2),
                "agents": rows, "log": a.get("log", [])[::-1][:40], "error": self.last_error,
                "rules": {"stake": f"about {BASE_PCT * 100:.0f}% of paper money, up to {TOP_PCT * 100:.1f}%",
                          "take_profit": f"+{TAKE_PROFIT * 100:.0f}%", "stop_loss": f"-{STOP_LOSS * 100:.0f}%",
                          "cash_kept": f"{CASH_RESERVE * 100:.0f}%", "daily_stop": f"-{DAILY_STOP_PCT * 100:.0f}% a day"},
                "paper_only": True}
