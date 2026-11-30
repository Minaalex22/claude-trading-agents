"""Real news for paper trading on live prices: free RSS headlines, read by the reading room.

MARKET=live turns this on in place of the simulated wire (LIVE_NEWS=off turns it off). A background
thread polls public RSS feeds every POLL_SECONDS (no keys, no accounts):
- per symbol: Yahoo Finance's headline feed and a Google News search for the company name;
- general: 17 feeds from CNBC, MarketWatch, Yahoo Finance, Seeking Alpha, Nasdaq, CoinDesk, Cointelegraph, Decrypt
  Bitcoin Magazine and BTCC, matched to symbols by ticker or company name;
- Exa web search (when EXA_API_KEY is set): the web process writes fresh market news to $EVENTS_DIR/exa_news.jsonl
  (trading/exa.py) and every feed reads the new rows as one more source, named by the publisher's site.

Each headline is matched to one symbol, de-duplicated (the same story from ten sites counts once), and
dropped if it is older than MAX_AGE_SECONDS.

**Same story, different words** (mina's cost fix): exact wording isn't enough. "Nvidia beats Q3 earnings
estimates" and "NVDA smashes Q3 profit forecast" are one story. Each headline is boiled down to its keywords
(synonyms folded: smashes/tops/beats -> beat, profit/EPS -> earnings, forecast/estimates -> estimate; the
company's own name and filler words dropped). Two headlines on the same symbol within STORY_WINDOW (2 hours)
whose keywords overlap at least STORY_OVERLAP are the same story: the second one only counts as a second
source, and never costs a second read. `story_key()` gives the (symbol, 2-hour bucket, top 3 keywords) key.

**Two-source check** (as in the JARVIS validation department): a story counts at half strength when the first
source reports it, and the other half arrives once a second, different source carries the same story. A
rumour from one site can't move the view on its own. `tick()` hands the desk only headlines it
hasn't seen yet, in the same shape as the simulated wire, so the reading room reads their text: Claude when
ANTHROPIC_API_KEY is set, otherwise the built-in finance lexicon. The academy's analysts don't read them:
their courses use the simulator's event codes, which real headlines don't have.

**Signal Funnel** (mina, 27 Nov 2026; trading/signal_funnel.py, SIGNAL_FUNNEL=off turns it off): every headline
that survives the checks above also goes through the funnel before the reading room sees it. Its weight is no
longer a flat half-then-half: it is the best source's credibility (tier 1 official 1.00, tier 2 wires 0.85, others
0.55) x decay since it was *published* (not since we fetched it), half until a second *independent* source
confirms it. A verbatim reprint on another site is syndication and confirms nothing. If the symbol's price already
moved the headline's way between published_at and ingested_at, the story is PRICED_IN and isn't passed on. Free
extra sources (no keys): one GDELT query every GDELT_EVERY seconds, and tier-1 official releases (Fed, BLS, SEC)
for the macro analyst's lane.

This module only reads headlines. It cannot place an order.
"""

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree

POLL_SECONDS = 300.0
STORY_WINDOW = 2 * 3600  # headlines further apart than this are separate stories
STORY_OVERLAP = 0.5  # keyword overlap (shared / all) that makes two headlines one story
MAX_AGE_SECONDS = 6 * 3600
SEEN_MAX = 5000
LATEST = 8
USER_AGENT = "Mozilla/5.0 (paper-trading news reader)"
GDELT_EVERY = 900.0  # seconds between GDELT queries (it asks for gentle use)
OFFICIAL_EVERY = 900.0
SNAPSHOT_EVERY = 60.0  # seconds between price snapshots per symbol (for the PRICED_IN check)
MIN_PUSH = 0.02  # a funnel update smaller than this isn't passed to the reading room
INVERT = {"USDCAD"}  # headlines about the Canadian dollar move USDCAD the other way

NAMES = {
    "AAPL": ["Apple"], "MSFT": ["Microsoft"], "NVDA": ["Nvidia"], "AMZN": ["Amazon"],
    "GOOG": ["Alphabet", "Google"], "GOOGL": ["Alphabet", "Google"], "TSLA": ["Tesla"],
    "META": ["Meta Platforms", "Facebook"], "AMD": ["AMD", "Advanced Micro Devices"],
    "BTC": ["Bitcoin"], "ETH": ["Ethereum", "Ether"], "SOL": ["Solana"],
    # the Whole Matrix desk's assets
    "GOLD": ["gold price", "gold"], "WTI": ["oil price", "crude oil", "crude", "OPEC"], "NDX": ["Nasdaq"],
    "AUDUSD": ["Australian dollar", "Aussie dollar", "RBA"], "USDCAD": ["Canadian dollar", "loonie", "Bank of Canada"],
}
# Yahoo's headline feed for symbols whose ticker isn't the symbol itself
YAHOO_RSS = {"GOLD": "GC=F", "WTI": "CL=F", "NDX": "^NDX", "AUDUSD": "AUDUSD=X", "USDCAD": "CAD=X"}
CRYPTO = {"BTC", "ETH", "SOL"}
GENERAL_FEEDS = [
    # CNBC: top news, markets, investing, economy, technology, finance
    "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "https://www.cnbc.com/id/20409666/device/rss/rss.html",
    "https://www.cnbc.com/id/15839069/device/rss/rss.html",
    "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    "https://www.cnbc.com/id/19854910/device/rss/rss.html",
    "https://www.cnbc.com/id/10000664/device/rss/rss.html",
    # MarketWatch: top stories, market pulse, real-time headlines
    "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    "https://feeds.content.dowjones.io/public/rss/mw_marketpulse",
    "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines",
    # Yahoo Finance top stories, Seeking Alpha market currents, Nasdaq markets
    "https://finance.yahoo.com/news/rssindex",
    "https://seekingalpha.com/market_currents.xml",
    "https://www.nasdaq.com/feed/rssoutbound?category=Markets",
    # Crypto: CoinDesk, Cointelegraph, Decrypt, Bitcoin Magazine
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
    "https://decrypt.co/feed",
    "https://bitcoinmagazine.com/.rss/full/",
    # BTCC exchange news (listings, announcements), via Google News
    "https://news.google.com/rss/search?q=%22BTCC%22+exchange&hl=en-US&gl=US&ceid=US:en",
]


def symbol_feeds(symbol: str) -> list[str]:
    name = NAMES.get(symbol, [symbol])[0]
    kind = "crypto" if symbol in CRYPTO else "" if symbol in YAHOO_RSS else "stock"
    query = urllib.parse.quote(f'"{name}" {kind}'.strip())
    feeds = [f"https://news.google.com/rss/search?q={query}&hl=en-US&gl=US&ceid=US:en"]
    yahoo = YAHOO_RSS.get(symbol) or (f"{symbol}-USD" if symbol in CRYPTO else symbol)
    feeds.append(f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(yahoo)}&region=US&lang=en-US")
    return feeds


def _get(url: str, timeout: float = 10.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https URLs only)
        return resp.read(2_000_000)


def parse_rss(xml: bytes) -> list[tuple[str, float | None]]:
    """(title, published unix time or None) for each item of an RSS feed."""
    items = []
    for item in ElementTree.fromstring(xml).iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        when = None
        try:
            when = parsedate_to_datetime(item.findtext("pubDate") or "").timestamp()
        except (TypeError, ValueError):
            pass
        items.append((title, when))
    return items


def _key(title: str) -> str:
    # Google News appends " - Publisher"; the same story then dedupes across sites.
    return re.sub(r"[^a-z0-9 ]", "", title.rsplit(" - ", 1)[0].lower()).strip()


# Words that say the same thing in a headline, folded to one keyword.
SYNONYMS = {
    "beat": "beat", "beats": "beat", "top": "beat", "tops": "beat", "topped": "beat", "smash": "beat",
    "smashes": "beat", "smashed": "beat", "crush": "beat", "crushes": "beat", "exceed": "beat", "exceeds": "beat",
    "surpass": "beat", "surpasses": "beat", "outpace": "beat", "outpaces": "beat",
    "miss": "miss", "misses": "miss", "missed": "miss", "short": "miss", "disappoint": "miss", "disappoints": "miss",
    "earnings": "earnings", "earning": "earnings", "profit": "earnings", "profits": "earnings", "eps": "earnings",
    "income": "earnings", "results": "earnings", "quarterly": "earnings",
    "estimate": "estimate", "estimates": "estimate", "forecast": "estimate", "forecasts": "estimate",
    "expectations": "estimate", "expected": "estimate", "consensus": "estimate", "views": "estimate",
    "revenue": "revenue", "revenues": "revenue", "sales": "revenue",
    "raise": "raise", "raises": "raise", "raised": "raise", "hike": "raise", "hikes": "raise", "lifts": "raise",
    "cut": "cut", "cuts": "cut", "lowers": "cut", "slashes": "cut", "trims": "cut",
    "surge": "up", "surges": "up", "soar": "up", "soars": "up", "jump": "up", "jumps": "up", "rally": "up",
    "rallies": "up", "climbs": "up", "gains": "up", "rises": "up", "spikes": "up",
    "plunge": "down", "plunges": "down", "tumble": "down", "tumbles": "down", "slump": "down", "slumps": "down",
    "sink": "down", "sinks": "down", "drop": "down", "drops": "down", "falls": "down", "slides": "down",
    "shares": "stock", "stock": "stock", "stocks": "stock",
}
FILLER = set("a an the and or of to in on for at by with as its it is are was be from after over amid than "
             "this that new says said report reports reported per vs while into up down out about more just "
             "inc corp co ltd plc company stock".split()) - {"up", "down"}
EVENT_WORDS = ("beat", "miss", "raise", "cut", "up", "down", "earnings", "revenue", "estimate")


def keywords(title: str, symbol: str | None = None) -> frozenset[str]:
    """The words that carry a headline's story, synonyms folded, filler and the company's own name dropped."""
    text = title.rsplit(" - ", 1)[0].lower()
    own = {w.lower() for name in ([symbol] + NAMES.get(symbol, []) if symbol else []) for w in name.split()}
    out = set()
    for w in re.findall(r"[a-z0-9$%.]+", text):
        w = w.strip(".$")
        if not w or w in own or w in FILLER:
            continue
        w = SYNONYMS.get(w, w)
        if w not in FILLER:
            out.add(w)
    return frozenset(out)


def same_story(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    return len(a & b) / len(a | b) >= STORY_OVERLAP


def story_key(symbol: str, when: float, title: str) -> str:
    """(symbol, 2-hour bucket, top 3 keywords): the cheap hash of a story. Event words rank first."""
    words = sorted(keywords(title, symbol), key=lambda w: (EVENT_WORDS.index(w) if w in EVENT_WORDS else 99, w))
    return f"{symbol}|{int(when // STORY_WINDOW)}|{'-'.join(words[:3])}"


def _source(title: str, url: str) -> str:
    """Who reported it: the publisher Google News names after the dash, otherwise the feed's site."""
    host = urllib.parse.urlsplit(url).netloc
    if "news.google." in host and " - " in title:
        return title.rsplit(" - ", 1)[1].strip().lower()
    return host


def match_symbol(title: str, symbols: list[str]) -> str | None:
    """The one symbol a general headline is about, by ticker ($NVDA, NVDA) or company name; None if not one."""
    found = set()
    for s in symbols:
        words = [s] + NAMES.get(s, [])
        # Names written all lowercase (gold, crude) match in any case; company names match exactly (Apple, not apple).
        if any(re.search(rf"(?<![A-Za-z]){re.escape(w)}(?![A-Za-z])", title, re.I if w.islower() else 0) for w in words):
            found.add(s)
    return found.pop() if len(found) == 1 else None


class LiveNewsFeed:
    """Drop-in for the simulated NewsWire: tick() returns new headline dicts, `latest` the newest few."""

    def __init__(self, symbols: list[str], poll_seconds: float = POLL_SECONDS, get=_get,
                 start_thread: bool = True, clock=time.time, funnel=None, extras: bool = True, exa_follow=None):
        self.symbols = list(symbols)
        # Exa web-search headlines written by the web process (trading/exa.py); off when EVENTS_DIR isn't set.
        if exa_follow is None:
            import os
            from .exa import FileFollower
            exa_follow = FileFollower(os.environ.get("EVENTS_DIR") or None)
        self.exa_follow = exa_follow
        self.exa_added = 0
        self.poll_seconds = poll_seconds
        self.get = get
        self.clock = clock
        self.extras = extras  # GDELT + official releases (tests turn them off)
        self.latest: list[dict] = []
        self.seen: dict[str, set] = {}  # headline key -> sources that carried it, insertion-ordered, bounded
        self.stories: dict[str, deque] = {}  # symbol -> recent (time, keywords, key) to catch reworded repeats
        self.merged = 0  # reworded repeats folded into a story already seen (reads saved)
        self.queue: deque[dict] = deque(maxlen=500)
        self.polls = 0
        self.feeds_ok = 0
        self.feeds_failed = 0
        self.last_error = ""
        self._lock = threading.Lock()
        self.funnel = None
        self.story_events: dict[str, str] = {}  # the feed's story key -> funnel event id
        self.emitted: dict[str, float] = {}  # funnel event id -> weight already handed to the reading room
        self.priced_in = 0
        self.syndicated = 0
        self._snap_at: dict[str, float] = {}
        self._gdelt_at = self._official_at = self._prune_at = self._fred_at = 0.0
        self.extra = {"gdelt": "off", "official": "off", "fred": "no key (optional)"}
        if funnel is None:
            from . import signal_funnel
            funnel = signal_funnel.SignalFunnel(signal_funnel.open_store()) if signal_funnel.enabled() else False
        self.funnel = funnel or None
        if start_thread:
            threading.Thread(target=self._run, name="live-news", daemon=True).start()

    def sources(self) -> list[tuple[str, str | None]]:
        """(feed url, its symbol or None for a general feed)."""
        return [(url, s) for s in self.symbols for url in symbol_feeds(s)] + [(u, None) for u in GENERAL_FEEDS]

    def poll_once(self) -> int:
        ok = failed = added = 0
        now = self.clock()
        for url, symbol in self.sources():
            try:
                items = parse_rss(self.get(url))
                ok += 1
            except Exception as e:  # one dead feed never stops the others
                failed += 1
                self.last_error = f"{urllib.parse.urlsplit(url).netloc}: {type(e).__name__}: {e}"[:200]
                continue
            for title, when in items:
                added += self._take(title, when, symbol, _source(title, url), now, url)
        # Exa: each row names its market and its publisher's site, so it is one more source like any RSS site.
        for row in (self.exa_follow.new_rows() if self.exa_follow is not None else []):
            title, url = str(row.get("title") or ""), str(row.get("url") or "")
            sym = row.get("symbol") if row.get("symbol") in self.symbols else None
            n = self._take(title, row.get("when"), sym, urllib.parse.urlsplit(url).netloc or "exa", now, url)
            self.exa_added += n
            added += n
        if self.funnel is not None and self.extras:
            added += self._extras(now)
        self.polls += 1
        self.feeds_ok, self.feeds_failed = ok, failed
        return added

    def _take(self, title: str, when: float | None, symbol: str | None, source: str, now: float,
              url: str = "") -> int:
        """One headline through age, symbol match, story de-duplication and the two-source check. 1 if queued."""
        if when is not None and now - when > MAX_AGE_SECONDS:
            return 0
        s = symbol or match_symbol(title, self.symbols)
        key = _key(title)
        if s is None or not key:
            return 0
        key = self._story(s, key, title, when if when is not None else now)
        if self.funnel is not None:
            return self._through_funnel(s, key, title, source, url, when, now)
        sources = self.seen.get(key)
        if sources is None:
            self.seen[key] = {source}
            if len(self.seen) > SEEN_MAX:
                del self.seen[next(iter(self.seen))]
            weight, confirmed = 0.5, False  # one source so far: half strength
        elif source not in sources and len(sources) == 1:
            sources.add(source)
            weight, confirmed = 0.5, True  # a second source: the other half
        else:
            return 0
        with self._lock:
            self.queue.append({"symbol": s, "kind": "live", "event": None, "value": None,
                               "text": f"{s}: {title}", "source": source, "weight": weight,
                               "confirmed": confirmed})
        return 1

    # ------------------------------------------------------------------ the Signal Funnel

    def _through_funnel(self, symbol: str, key: str, title: str, source: str, url: str, when: float | None,
                        now: float) -> int:
        """Send one copy through the funnel; queue whatever extra push it earns. Returns 1 if queued."""
        from . import signal_funnel as sf
        from .reading_room import is_macro, read_headline
        sources = self.seen.setdefault(key, set())
        if source in sources:
            return 0  # the same feed showing the same item again on the next poll
        sources.add(source)
        if len(self.seen) > SEEN_MAX:
            del self.seen[next(iter(self.seen))]
        text = title.rsplit(" - ", 1)[0] if " - " in title else title
        read = read_headline(f"{symbol}: {text}")
        if read is not None and symbol in INVERT:
            read = -read
        ingested = sf.iso(now)
        sig = sf.RawSignal(
            signal_id="rss_" + hashlib.sha256(f"{source}|{text}".encode()).hexdigest()[:16],
            stream_type=sf.StreamType.TOP500_MACRO if is_macro(text) else sf.StreamType.WORLD_MARKET_NEWS,
            source_name=source, source_tier=sf.source_tier(source), title=text, url=url,
            entities=[symbol], market_ids=[sf.SYMBOL_PREFIX + symbol], direction_hint=sf.direction_of(read),
            published_at_utc=sf.iso(min(when, now)) if when is not None else ingested, ingested_at_utc=ingested)
        try:
            event = self.funnel.ingest(sig, same_as=self.story_events.get(key))
            self.story_events[key] = event.event_id
            if len(self.story_events) > SEEN_MAX:
                del self.story_events[next(iter(self.story_events))]
        except Exception as e:  # noqa: BLE001 (a database hiccup never stops the news)
            self.last_error = f"funnel: {type(e).__name__}: {e}"[:200]
            return 0
        target = sf.room_strength(event, ingested)
        if event.priced_in and event.event_id not in self.emitted:
            self.priced_in += 1
            self.emitted[event.event_id] = 0.0  # count each priced-in story once
        if event.metadata.get("syndicated") and source not in event.metadata.get("independent", []):
            self.syndicated += 1
        push = target - self.emitted.get(event.event_id, 0.0)
        if push < MIN_PUSH:
            return 0
        self.emitted[event.event_id] = target
        if len(self.emitted) > SEEN_MAX:
            del self.emitted[next(iter(self.emitted))]
        with self._lock:
            self.queue.append({"symbol": symbol, "kind": "live", "event": None, "value": None,
                               "text": f"{symbol}: {title}", "source": source, "weight": round(push, 4),
                               "confirmed": event.independent_sources >= 2, "funnel_event": event.event_id,
                               "source_count": event.source_count, "independent": event.independent_sources,
                               "analyst": event.target_analyst.value,
                               "published_at": sig.published_at_utc, "ingested_at": ingested})
        return 1

    def _extras(self, now: float) -> int:
        """Free sources on their own clocks: GDELT for more independent copies, official releases for macro."""
        from . import signal_funnel as sf
        added = 0
        if now - self._gdelt_at >= GDELT_EVERY:
            self._gdelt_at = now
            names = sorted({NAMES.get(s, [s])[0] for s in self.symbols})
            query = "(" + " OR ".join(f'"{n}"' for n in names) + ") sourcelang:english" if len(names) > 1 else \
                f'"{names[0]}" sourcelang:english'
            try:
                items = sf.parse_gdelt(json.loads(self.get(sf.gdelt_url(query)).decode("utf-8")), sf.iso(now))
                self.extra["gdelt"] = f"ok ({len(items)})"
            except Exception as e:  # noqa: BLE001
                items = []
                self.extra["gdelt"] = f"failed: {type(e).__name__}"
            for it in items:
                s = match_symbol(it.title, self.symbols)
                key = _key(it.title)
                when = sf.parse_utc(it.published_at_utc).timestamp()
                if s is None or not key or now - when > MAX_AGE_SECONDS:
                    continue
                key = self._story(s, key, it.title, when)
                added += self._through_funnel(s, key, it.title, it.source_name, it.url or "", when, now)
        if now - self._official_at >= OFFICIAL_EVERY:
            self._official_at = now
            ok = 0
            for url, source in sf.OFFICIAL_FEEDS:
                try:
                    items = parse_rss(self.get(url))
                    ok += 1
                except Exception:  # noqa: BLE001
                    continue
                for title, when in items[:20]:
                    if when is not None and now - when > 24 * 3600:
                        continue
                    try:  # the macro analyst's lane: on the funnel page, not pushed into a symbol's news
                        self.funnel.ingest(sf.RawSignal(
                            signal_id="gov_" + hashlib.sha256(f"{source}|{title}".encode()).hexdigest()[:16],
                            stream_type=sf.StreamType.TOP500_MACRO, source_name=source, source_tier=1, title=title,
                            url=url, published_at_utc=sf.iso(min(when, now)) if when else sf.iso(now),
                            ingested_at_utc=sf.iso(now)))
                    except Exception:  # noqa: BLE001
                        continue
            self.extra["official"] = f"{ok}/{len(sf.OFFICIAL_FEEDS)} feeds"
        if now - self._fred_at >= 6 * 3600 and os.environ.get("FRED_API_KEY", "").strip():
            self._fred_at = now  # FRED (free key, optional): the macro analyst's latest CPI, jobs, rates, yields
            got = 0
            for series in sf.FRED_SERIES:
                try:
                    for item in sf.fetch_fred_series(series, get=self.get):
                        self.funnel.ingest(item, cluster=False)
                        got += 1
                except Exception:  # noqa: BLE001
                    continue
            self.extra["fred"] = f"ok ({got})"
        if now - self._prune_at >= 3600:
            self._prune_at = now
            try:
                self.funnel.expire(sf.iso(now))
                self.funnel.store.prune(sf.iso(now))
            except Exception:  # noqa: BLE001
                pass
        return added

    def mark_prices(self, prices: dict[str, float], now: float | None) -> None:
        """Price snapshots for the PRICED_IN check (one per symbol per SNAPSHOT_EVERY seconds)."""
        if self.funnel is None or now is None:
            return
        from . import signal_funnel as sf
        for s, px in prices.items():
            if s in self.symbols and px and now - self._snap_at.get(s, 0.0) >= SNAPSHOT_EVERY:
                self._snap_at[s] = now
                try:
                    self.funnel.store.record_price_snapshot(sf.SYMBOL_PREFIX + s, float(px), sf.iso(now))
                except Exception:  # noqa: BLE001
                    return

    def _story(self, symbol: str, key: str, title: str, when: float) -> str:
        """The key of the story this headline belongs to: its own, or an earlier one told in other words."""
        if key in self.seen:
            return key
        words = keywords(title, symbol)
        recent = self.stories.setdefault(symbol, deque(maxlen=200))
        for t, w, k in recent:
            if abs(when - t) <= STORY_WINDOW and k in self.seen and same_story(words, w):
                self.merged += 1
                return k
        recent.append((when, words, key))
        return key

    def _run(self) -> None:
        while True:
            try:
                self.poll_once()
            except Exception as e:  # keep the thread alive whatever a feed sends
                self.last_error = f"{type(e).__name__}: {e}"[:200]
            time.sleep(self.poll_seconds)

    def tick(self, drift: dict[str, float], tick: int) -> list[dict]:
        with self._lock:
            out = [dict(h, tick=tick) for h in self.queue]
            self.queue.clear()
        self.latest = (out[::-1] + self.latest)[:LATEST]
        return out

    def status(self) -> dict:
        return {"news": "live", "sources": len(self.sources()), "feeds_ok": self.feeds_ok,
                "feeds_failed": self.feeds_failed, "headlines_seen": len(self.seen),
                "confirmed": sum(1 for v in self.seen.values() if len(v) > 1), "polls": self.polls,
                "reworded_merged": self.merged, "exa_headlines": self.exa_added,
                "funnel": "on" if self.funnel is not None else "off",
                "funnel_events": self.funnel.counts["events"] if self.funnel is not None else 0,
                "funnel_raw": self.funnel.counts["raw"] if self.funnel is not None else 0,
                "priced_in": self.priced_in, "syndicated": self.syndicated, **self.extra,
                "last_error": self.last_error}
