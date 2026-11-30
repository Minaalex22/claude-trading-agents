"""Exa web search: fresh market news for the desks, live web search for JARVIS, a research box on /news.

Off until EXA_API_KEY is set on Render (EXA=off switches it off with the key still set). Nothing here can place
an order. Request shapes follow Exa's build-with-exa skill (the canonical guide), taking only what suits us:

- One endpoint: POST https://api.exa.ai/search with the recommended request, the query plus token-efficient
  highlights, and an `objective` because every search here is one step of a larger job (a news round, or a
  JARVIS tool call). No category, domain filters, numResults or date filters: recency goes in the query words.
- NEWS ROUND (web process only, so the three engine shards never triple the bill): every EXA_REFRESH_MINS
  (default 30) a few markets per round are searched for market-moving news. New results are written to
  $EVENTS_DIR/exa_news.jsonl; each live news feed (trading/news_feed.py) follows that file, so Exa headlines go
  through the same story de-duplication, two-source check and reading room as the RSS headlines.
- JARVIS: the Claude brain gets an `exa_search` tool (query + objective, as the skill asks) and the skill's
  "search before answering" line in its system prompt.
- RESEARCH: GET /api/exa/search?q=... runs one search from the News page's research box.
- BUDGET: EXA_DAILY_CALLS (default 100) is a hard cap per UTC day for everything above together.

Env: EXA_API_KEY (required), EXA_DAILY_CALLS, EXA_REFRESH_MINS, EXA=off.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

EXA_URL = "https://api.exa.ai"
DAILY_CALLS = 100
REFRESH_MINS = 30.0
PER_ROUND = 2          # markets searched per round: 2 x 48 rounds a day = 96 calls, under the default cap
NEWS_FILE = "exa_news.jsonl"
HIGHLIGHT_CHARS = 600  # what one highlight may add to a JARVIS tool result (keeps Claude's tokens small)

# The objective text for agent tool calls, verbatim from Exa's skill.
OBJECTIVE_HELP = ("Goal for this search turn; say which documents should rank first, which should be excluded, "
                  "and what specific facts or figures to pull from them.")
# The line the skill says to add to an agent's system prompt so it searches instead of guessing.
SEARCH_RULE = ("Call exa_search before answering unless you're certain the answer can't have changed since your "
               "training cutoff.")
TOOL = {
    "name": "exa_search",
    "description": ("Search the live web and return the most relevant URLs and content. Use for fresh information "
                    "beyond the model's training data: market news, central bank decisions, earnings, prices."),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string"},
                                    "objective": {"type": "string", "description": OBJECTIVE_HELP}},
                     "required": ["query", "objective"]},
}

# Search words per market, as people write them in news.
NAMES = {"BTC": "Bitcoin", "ETH": "Ethereum", "SOL": "Solana", "XAUUSD": "gold", "GOLD": "gold",
         "WTI": "crude oil", "EURUSD": "EUR/USD euro", "GBPUSD": "GBP/USD pound", "USDJPY": "USD/JPY yen",
         "AUDUSD": "Australian dollar AUD/USD", "USDCAD": "Canadian dollar USD/CAD", "SPY": "S&P 500",
         "SPX500": "S&P 500", "QQQ": "Nasdaq 100", "NDX": "Nasdaq 100", "NAS100": "Nasdaq 100", "US30": "Dow Jones",
         "AAPL": "Apple stock", "MSFT": "Microsoft stock", "NVDA": "Nvidia stock", "AMZN": "Amazon stock",
         "GOOG": "Alphabet Google stock", "GOOGL": "Alphabet Google stock", "TSLA": "Tesla stock",
         "META": "Meta Platforms stock", "AMD": "AMD stock"}


def enabled(env=os.environ) -> bool:
    return bool(str(env.get("EXA_API_KEY", "")).strip()) and str(env.get("EXA", "on")).lower() not in (
        "off", "0", "false", "no")


def market_name(symbol: str) -> str:
    return NAMES.get(symbol.upper(), symbol)


def news_query(symbol: str) -> tuple[str, str]:
    """(query, objective) for one market's news round."""
    name = market_name(symbol)
    return (f"latest {name} market news today",
            f"Find the newest market-moving news for traders of {name} ({symbol}). Rank newswires, central banks, "
            "regulators, exchanges and company filings first; leave out price-prediction blogs, sponsored posts "
            "and generic explainers. Pull the event, the numbers (rates, earnings, prices, flows) and when it "
            "happened.")


class ExaLimit(RuntimeError):
    """The daily call cap is used up."""


class ExaClient:
    """Exa's search endpoint over plain urllib, so no new package is needed. Key from the environment only."""

    def __init__(self, api_key: str, base_url: str = EXA_URL, daily_calls: int = DAILY_CALLS, timeout: float = 30.0,
                 opener=None, clock=time.time):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.daily_calls = daily_calls
        self.timeout = timeout
        self._open = opener or urllib.request.urlopen
        self._clock = clock
        self._lock = threading.Lock()
        self.day = ""
        self.calls_today = 0
        self.cost_today = 0.0
        self.errors = 0
        self.last_error = ""

    @classmethod
    def from_env(cls, env=os.environ) -> "ExaClient | None":
        if not enabled(env):
            return None
        return cls(env["EXA_API_KEY"].strip(), env.get("EXA_BASE_URL", EXA_URL),
                   int(env.get("EXA_DAILY_CALLS", DAILY_CALLS)))

    def _spend(self) -> None:
        today = datetime.fromtimestamp(self._clock(), timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if today != self.day:
                self.day, self.calls_today, self.cost_today = today, 0, 0.0
            if self.calls_today >= self.daily_calls:
                raise ExaLimit(f"daily cap of {self.daily_calls} Exa searches reached")
            self.calls_today += 1

    def search(self, query: str, objective: str | None = None) -> list[dict]:
        """The skill's recommended request: query, type auto, highlights (plus objective). Returns plain results."""
        self._spend()
        body = {"query": query, "type": "auto", "contents": {"highlights": True}}
        if objective:
            body["objective"] = objective[:4096]
        req = urllib.request.Request(f"{self.base_url}/search", data=json.dumps(body).encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json", "x-api-key": self.api_key})
        try:
            with self._open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 - network or HTTP error: counted and shown, never crashes the desk
            self.errors += 1
            self.last_error = type(e).__name__ + (f" {e.code}" if hasattr(e, "code") else "")
            raise
        cost = (data.get("costDollars") or {}).get("total")
        if isinstance(cost, (int, float)):
            with self._lock:
                self.cost_today += float(cost)
        out = []
        for r in data.get("results") or []:
            if not r.get("url"):
                continue
            out.append({"title": (r.get("title") or "").strip(), "url": r["url"],
                        "published": r.get("publishedDate") or "",
                        "highlights": [h for h in (r.get("highlights") or []) if isinstance(h, str)]})
        return out

    def status(self) -> dict:
        return {"calls_today": self.calls_today, "daily_cap": self.daily_calls,
                "cost_today_usd": round(self.cost_today, 4), "errors": self.errors, "last_error": self.last_error}


def tool_result(results: list[dict]) -> str:
    """Compact text for a JARVIS tool result: title, date, url and the highlights, trimmed."""
    if not results:
        return "No results."
    lines = []
    for r in results:
        hl = " ".join(r.get("highlights") or [])[:HIGHLIGHT_CHARS]
        lines.append(f"- {r['title']} ({r['published'][:10] or 'undated'}) {r['url']}\n  {hl}")
    return "\n".join(lines)


def _published_ts(text: str) -> float | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() if text else None
    except ValueError:
        return None


class ExaNews:
    """Market news rounds in the web process; results go to $EVENTS_DIR/exa_news.jsonl for every news feed."""

    def __init__(self, client: ExaClient | None, events_dir: str | os.PathLike | None = None,
                 refresh_mins: float = REFRESH_MINS, per_round: int = PER_ROUND):
        self.client = client
        self.path = Path(events_dir) / NEWS_FILE if events_dir else None
        self.refresh_s = refresh_mins * 60
        self.per_round = per_round
        self.last_round: dict[str, float] = {}   # symbol -> when it was last searched
        self.seen: set[str] = set()
        self.latest: deque[dict] = deque(maxlen=40)
        self.rounds = 0
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls, env=os.environ, events_dir=None) -> "ExaNews":
        return cls(ExaClient.from_env(env), events_dir or env.get("EVENTS_DIR"),
                   float(env.get("EXA_REFRESH_MINS", REFRESH_MINS)))

    @property
    def on(self) -> bool:
        return self.client is not None

    def due(self, symbols, now: float) -> list[str]:
        """The markets to search this round: never searched first, then the stalest, only once refresh_s passed."""
        ready = [s for s in symbols if now - self.last_round.get(s, 0.0) >= self.refresh_s]
        ready.sort(key=lambda s: self.last_round.get(s, 0.0))
        return ready[:self.per_round]

    def round(self, symbols, now: float | None = None) -> int:
        """Search the due markets and write new results. Returns how many new headlines were written."""
        if not self.on:
            return 0
        now = time.time() if now is None else now
        added = 0
        for sym in self.due(list(symbols), now):
            self.last_round[sym] = now
            query, objective = news_query(sym)
            try:
                results = self.client.search(query, objective)
            except ExaLimit:
                break
            except Exception:  # noqa: BLE001 - counted in the client; the next market still gets its turn
                continue
            for r in results:
                if r["url"] in self.seen or not r["title"]:
                    continue
                self.seen.add(r["url"])
                row = {"symbol": sym, "title": r["title"], "url": r["url"], "published": r["published"],
                       "when": _published_ts(r["published"]), "highlight": (r["highlights"] or [""])[0][:300],
                       "found": now}
                with self._lock:
                    self.latest.appendleft(row)
                self._write(row)
                added += 1
        self.rounds += 1
        if len(self.seen) > 5000:
            self.seen = set(list(self.seen)[-2500:])
        return added

    def _write(self, row: dict) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
        except OSError:
            pass

    def snapshot(self) -> dict:
        with self._lock:
            latest = list(self.latest)
        return {"on": self.on, "refresh_mins": self.refresh_s / 60, "per_round": self.per_round,
                "rounds": self.rounds, "client": self.client.status() if self.client else None, "latest": latest,
                "note": None if self.on else "Off: add EXA_API_KEY in Render's Environment tab to turn Exa on."}


class FileFollower:
    """Reads new rows from $EVENTS_DIR/exa_news.jsonl (written by the web process) for an engine's news feed."""

    def __init__(self, events_dir: str | os.PathLike | None):
        self.path = Path(events_dir) / NEWS_FILE if events_dir else None
        self.offset = None  # start at the end: old rows were already read before a restart

    def new_rows(self) -> list[dict]:
        if self.path is None or not self.path.exists():
            if self.offset is None:
                self.offset = 0
            return []
        size = self.path.stat().st_size
        if self.offset is None or size < self.offset:
            self.offset = size if self.offset is None else 0
            if size == self.offset:
                return []
        rows = []
        with self.path.open("r", encoding="utf-8") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith("\n"):
                    break  # half-written line: read it next time
                self.offset += len(line.encode("utf-8"))
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows
