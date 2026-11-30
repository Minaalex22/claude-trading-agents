"""Signal Funnel: every news item, macro release and whale print is de-duplicated, scored and time-stamped
before any analyst sees it (mina's design, 27 Nov 2026: matrix_signal_funnel.py + matrix_replay_schema.sql).

  [top500_macro]  official RSS (Fed, BLS, SEC) + FRED (free key) ──┐
  [whale_flow]    Unusual Whales 0DTE prints (whale_bridge.py) ────┼─> SignalFunnel ─> Cluster 1, kept apart:
  [world news]    our 17 RSS feeds + Google News + GDELT ──────────┘     macro_analyst  (macro / top-500)
                                                                        flow_analyst   (whale prints)
                                                                        event_analyst  (breaking wires)

In our desk the three Cluster 1 analysts are: the reading room (event + macro headlines, trading/reading_room.py)
and the whale ledger (flow, trading/option_flows.py). Cluster 2 (bull / bear / judge) is the decision desk's heads
(trading/decision_desk.py); Cluster 3 is the deterministic risk layer and money rules. The funnel only feeds
Cluster 1; nothing here can place an order.

What the funnel does to each item (mina's code, with the review fixes listed below):
1. Clustering: token shingles + Jaccard >= 0.65 collapse reprints of one story into one CanonicalEvent with
   a source_count.
2. Independence: independent_sources counts distinct root domains, and a near-verbatim copy (shingles >= 0.95
   alike) of a copy another site already ran is syndication, not a second confirmation. 40 outlets reprinting
   one Reuters story is 40 copies, 1 independent source.
3. Credibility x decay: tier 1 (official releases, filings, FRED, Polymarket CLOB) 1.00, tier 2 (wires,
   Unusual Whales, Quiver) 0.85, tier 3 (everything else) 0.55; exponential decay from published_at with a
   half-life per stream, so a headline that reaches us hours late counts for little.
4. PRICED_IN: if the market already moved in the news direction between published_at and ingested_at
   (Polymarket token: 8 cents; one of our trading symbols: 2 sigma of its own recent moves, at least 0.3%),
   the event is PRICED_IN and nothing downstream chases it.
5. Point-in-time replay: every brief carries as_of_utc = when the Matrix actually had it (ingested_at); the
   reader only returns the newest version of each brief with as_of_utc <= the replay clock. Never published_at.

Review fixes to mina's draft (his self-test still passes, plus tests/test_signal_funnel.py):
- Standard library only: dataclasses in place of pydantic (the app's Docker image has no pydantic).
- Briefs are versioned. The draft overwrote one brief row per event with later confirmations while keeping the
  first as_of time, so a replay at 12:01 could see a confirmation that arrived at 12:30 (lookahead).
- A late tier-3 copy no longer lowers an event's score: credibility is the best source's, decay runs from the
  event's first published time.
- Reprints from other domains no longer count as independent (see 2); www./amp. hosts fold to one domain.
- Events only absorb items within MATCH_WINDOW_HOURS of their last copy, and old events expire.
- PRICED_IN is directional when the item has a direction: a move against the news isn't "priced in".
- The brief keeps the first source's direction instead of flipping to whatever the latest copy said.
- One lock around the SQLite connection (the news thread writes while the desk reads); old rows are pruned.
- GDELT items get their domain's tier instead of all being tier 2; FRED with no FRED_API_KEY returns nothing
  instead of raising, and uses the date the value was published, not the month it describes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any

SCHEMA = Path(__file__).with_name("signal_funnel_schema.sql")
USER_AGENT = "Mozilla/5.0 (paper-trading signal funnel)"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _hours(a: str, b: str) -> float:
    return (parse_utc(b) - parse_utc(a)).total_seconds() / 3600.0


# ---------------------------------------------------------------------------- schemas


class StreamType(str, Enum):
    TOP500_MACRO = "top500_macro"
    WHALE_FLOW = "whale_flow"
    WORLD_MARKET_NEWS = "world_market_news"


class TargetAnalyst(str, Enum):
    MACRO = "macro_analyst"
    FLOW = "flow_analyst"
    EVENT = "event_analyst"


class EventStatus(str, Enum):
    ACTIVE = "ACTIVE"
    PRICED_IN = "PRICED_IN"
    EXPIRED = "EXPIRED"
    SUPPRESSED = "SUPPRESSED"


class DirectionBias(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"


def _enum_dict(obj) -> dict:
    return {k: (v.value if isinstance(v, Enum) else v) for k, v in asdict(obj).items()}


@dataclass
class RawSignal:
    signal_id: str
    stream_type: StreamType
    source_name: str
    source_tier: int  # 1 = primary / filing / CLOB / FRED, 2 = wire / UW / Quiver, 3 = secondary
    title: str
    published_at_utc: str
    ingested_at_utc: str = field(default_factory=utc_now_iso)
    external_id: str | None = None
    body: str = ""
    url: str | None = None
    entities: list[str] = field(default_factory=list)
    market_ids: list[str] = field(default_factory=list)
    direction_hint: DirectionBias = DirectionBias.NEUTRAL
    raw_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        self.stream_type = StreamType(self.stream_type)
        self.direction_hint = DirectionBias(self.direction_hint)
        if int(self.source_tier) not in (1, 2, 3):
            raise ValueError("source_tier must be 1, 2 or 3")
        self.source_tier = int(self.source_tier)


@dataclass
class CanonicalEvent:
    event_id: str
    stream_type: StreamType
    title: str
    summary: str
    shingle_signature: str
    first_seen_utc: str
    last_seen_utc: str
    credibility_score: float
    novelty_score: float
    composite_score: float
    status: EventStatus
    target_analyst: TargetAnalyst
    source_count: int = 1
    independent_sources: int = 1
    market_ids: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def priced_in(self) -> bool:
        return self.status == EventStatus.PRICED_IN


@dataclass
class Cluster1Brief:
    brief_id: str
    event_id: str
    target_analyst: TargetAnalyst
    market_id: str
    as_of_utc: str
    direction_bias: DirectionBias
    signal_strength: float
    priced_in_flag: bool
    title: str
    summary: str
    independent_sources: int
    source_count: int = 1
    credibility: float = 0.0
    published_at_utc: str = ""
    entities: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.target_analyst = TargetAnalyst(self.target_analyst)
        self.direction_bias = DirectionBias(self.direction_bias)


# ---------------------------------------------------------------------------- dedup and scoring

_STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "to", "of", "in", "on", "at", "by",
    "with", "as", "is", "are", "was", "were", "be", "after", "amid", "says",
    "report", "reports", "update", "breaking", "news", "market",
}
TIER_WEIGHTS = {1: 1.00, 2: 0.85, 3: 0.55}
STREAM_HALF_LIFE_HOURS = {
    StreamType.TOP500_MACRO: 24.0,
    StreamType.WHALE_FLOW: 4.0,
    StreamType.WORLD_MARKET_NEWS: 6.0,
}
STREAM_TO_ANALYST = {
    StreamType.TOP500_MACRO: TargetAnalyst.MACRO,
    StreamType.WHALE_FLOW: TargetAnalyst.FLOW,
    StreamType.WORLD_MARKET_NEWS: TargetAnalyst.EVENT,
}
DEDUP_THRESHOLD = 0.65
SYNDICATION_THRESHOLD = 0.95  # this alike to a copy another domain already ran = a reprint, not a confirmation
PRICED_IN_CENTS = 0.08  # Polymarket token: mid moved 8 cents the news' way before we had it
ASSET_SIGMA, ASSET_FLOOR = 2.0, 0.003  # our trading symbols: 2 sigma of recent moves, at least 0.3%
MATCH_WINDOW_HOURS = 6.0
EXPIRE_STRENGTH = 0.05
KEEP_DAYS = 3.0
SYMBOL_PREFIX = "sym:"  # snapshots of our own symbols' prices (relative moves); bare ids are Polymarket tokens

# Tier 1: official releases, filings, the Polymarket book, FRED. Tier 2: wires and institutional desks.
TIER1 = ("sec.gov", "federalreserve.gov", "bls.gov", "bea.gov", "treasury.gov", "ecb.europa.eu", "rba.gov.au",
         "bankofcanada.ca", "bankofengland.co.uk", "house.gov", "senate.gov", "whitehouse.gov", "fred",
         "stlouisfed.org", "polymarket_clob", "businesswire", "prnewswire", "globenewswire")
TIER2 = ("reuters", "apnews", "associated press", "bloomberg", "dow jones", "dowjones", "wsj", "wall street journal",
         "ft.com", "financial times", "cnbc", "marketwatch", "barron", "nikkei", "unusual_whales", "unusualwhales",
         "quiver", "nasdaq.com", "economist")


def normalize_tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]{2,}", text.lower())
    return [w for w in words if w not in _STOPWORDS]


def shingle_signature(text: str) -> str:
    tokens = sorted(set(normalize_tokens(text)))
    return " ".join(tokens[:24])


def jaccard_similarity(sig_a: str, sig_b: str) -> float:
    set_a, set_b = set(sig_a.split()), set(sig_b.split())
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def compute_decay(age_hours: float, half_life_hours: float) -> float:
    if age_hours <= 0:
        return 1.0
    return math.exp(-math.log(2.0) * (age_hours / max(half_life_hours, 0.25)))


def root_domain(source: str) -> str:
    """'www.reuters.com' and 'reuters.com' and 'Reuters' are one source."""
    s = (source or "").strip().lower()
    if "://" in s:
        s = urllib.parse.urlsplit(s).netloc
    s = re.sub(r"^(www|amp|m|feeds|news|finance)\.", "", s)
    parts = s.split(".")
    if len(parts) > 2 and parts[-2] in ("co", "com", "gov", "org", "net") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else s


def source_tier(source: str) -> int:
    s = (source or "").lower()
    if any(k in s for k in TIER1):
        return 1
    if any(k in s for k in TIER2):
        return 2
    return 3


def direction_of(score: float | None) -> DirectionBias:
    if score is None or abs(score) < 0.05:
        return DirectionBias.NEUTRAL
    return DirectionBias.BULLISH if score > 0 else DirectionBias.BEARISH


def room_strength(event: CanonicalEvent, now_utc: str) -> float:
    """How hard this event may push the reading room: best source's credibility x decay since first published,
    half until a second independent source confirms it (the two-source rule), zero once priced in or expired."""
    if event.status in (EventStatus.PRICED_IN, EventStatus.EXPIRED, EventStatus.SUPPRESSED):
        return 0.0
    published = event.metadata.get("published_at_utc") or event.first_seen_utc
    decay = compute_decay(max(0.0, _hours(published, now_utc)), STREAM_HALF_LIFE_HOURS[event.stream_type])
    return round(event.credibility_score * decay * (1.0 if event.independent_sources >= 2 else 0.5), 4)


# ---------------------------------------------------------------------------- the WAL-mode store


class SignalStore:
    def __init__(self, db_path: str | Path = ":memory:", schema_path: str | Path | None = SCHEMA) -> None:
        self.db_path = str(db_path)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5.0)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            if self.db_path != ":memory:":
                self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
            self.conn.execute("PRAGMA busy_timeout = 5000;")
            sql = Path(schema_path).read_text(encoding="utf-8") if schema_path and Path(schema_path).exists() else ""
            self.conn.executescript(sql or SCHEMA.read_text(encoding="utf-8"))
            self.conn.commit()

    def execute(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
            self.conn.commit()
            return rows

    def record_price_snapshot(self, token_id: str, mid_price: float, captured_at_utc: str,
                              condition_id: str | None = None, best_bid: float | None = None,
                              best_ask: float | None = None, bid_depth_usd: float | None = None,
                              ask_depth_usd: float | None = None) -> None:
        self.execute(
            "INSERT INTO polymarket_price_snapshots (token_id, condition_id, mid_price, best_bid, best_ask,"
            " bid_depth_usd, ask_depth_usd, captured_at_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (token_id, condition_id, mid_price, best_bid, best_ask, bid_depth_usd, ask_depth_usd, captured_at_utc))

    def _mid_at(self, token_id: str, at_utc: str) -> float | None:
        rows = self.execute("SELECT mid_price FROM polymarket_price_snapshots WHERE token_id = ? AND captured_at_utc <= ?"
                            " ORDER BY captured_at_utc DESC LIMIT 1", (token_id, at_utc))
        return float(rows[0]["mid_price"]) if rows else None

    def get_price_move(self, token_id: str, start_utc: str, end_utc: str) -> float | None:
        """Signed mid move between two times (end - start); None if there is no snapshot at or before the start."""
        a, b = self._mid_at(token_id, start_utc), self._mid_at(token_id, end_utc)
        return None if a is None or b is None else b - a

    def asset_sigma(self, token_id: str, end_utc: str, hours: float = 24.0) -> tuple[float, float] | None:
        """(stdev of log returns between snapshots, mean gap in minutes) over the last `hours`; None if too few."""
        start = iso(parse_utc(end_utc).timestamp() - hours * 3600)
        rows = self.execute("SELECT mid_price, captured_at_utc FROM polymarket_price_snapshots WHERE token_id = ?"
                            " AND captured_at_utc > ? AND captured_at_utc <= ? ORDER BY captured_at_utc",
                            (token_id, start, end_utc))
        px = [(float(r["mid_price"]), parse_utc(r["captured_at_utc"]).timestamp()) for r in rows if r["mid_price"] > 0]
        if len(px) < 20:
            return None
        rets = [math.log(b[0] / a[0]) for a, b in zip(px, px[1:])]
        mean = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1))
        gap = (px[-1][1] - px[0][1]) / 60 / (len(px) - 1)
        return sd, max(gap, 1e-6)

    def prune(self, now_utc: str | None = None, keep_days: float = KEEP_DAYS) -> None:
        cut = iso(parse_utc(now_utc or utc_now_iso()).timestamp() - keep_days * 86400)
        with self.lock:
            self.conn.execute("DELETE FROM polymarket_price_snapshots WHERE captured_at_utc < ?", (cut,))
            self.conn.execute("DELETE FROM cluster1_briefs WHERE as_of_utc < ?", (cut,))
            self.conn.execute("DELETE FROM raw_signals WHERE ingested_at_utc < ?", (cut,))
            self.conn.execute("DELETE FROM canonical_events WHERE last_seen_utc < ? AND event_id NOT IN"
                              " (SELECT event_id FROM cluster1_briefs) AND event_id NOT IN"
                              " (SELECT canonical_event_id FROM raw_signals WHERE canonical_event_id IS NOT NULL)", (cut,))
            self.conn.commit()

    def close(self) -> None:
        with self.lock:
            self.conn.close()


# ---------------------------------------------------------------------------- the funnel


class SignalFunnel:
    def __init__(self, store: SignalStore, dedup_threshold: float = DEDUP_THRESHOLD,
                 priced_in_move_threshold: float = PRICED_IN_CENTS) -> None:
        self.store = store
        self.dedup_threshold = dedup_threshold
        self.priced_in_move_threshold = priced_in_move_threshold
        self.counts = {"raw": 0, "events": 0, "merged": 0, "syndicated": 0, "priced_in": 0}

    def ingest(self, signal: RawSignal, same_as: str | None = None, cluster: bool = True) -> CanonicalEvent:
        """`same_as`: an event id the caller already knows this item belongs to (the news feed's own
        same-story merge, which folds synonyms like beats/tops/smashes that shingles miss). `cluster=False` for
        data releases (FRED series), which must never fold into each other. The same signal_id twice is a no-op."""
        sig = shingle_signature(f"{signal.title} {' '.join(signal.entities)}")
        with self.store.lock:
            again = self.store.conn.execute("SELECT canonical_event_id FROM raw_signals WHERE signal_id = ?",
                                            (signal.signal_id,)).fetchone()
            if again and again[0]:
                row = self.store.conn.execute("SELECT * FROM canonical_events WHERE event_id = ?", (again[0],)).fetchone()
                if row:
                    return self._row_event(row)
            existing = None
            if same_as:
                existing = self.store.conn.execute(
                    "SELECT * FROM canonical_events WHERE event_id = ? AND status IN ('ACTIVE', 'PRICED_IN')"
                    " AND last_seen_utc >= ?",
                    (same_as, iso(parse_utc(signal.ingested_at_utc).timestamp() - MATCH_WINDOW_HOURS * 3600))).fetchone()
            if existing is None and cluster:
                existing = self._find_matching_event(signal.stream_type, sig, signal.ingested_at_utc)
            event = self._merge_into_event(existing, signal, sig) if existing else self._create_new_event(signal, sig)
            self._persist_raw_signal(signal, event.event_id)
            self._persist_briefs(event, signal)
            self.store.conn.commit()
        self.counts["raw"] += 1
        return event

    def _find_matching_event(self, stream_type: StreamType, sig: str, as_of_utc: str) -> sqlite3.Row | None:
        since = iso(parse_utc(as_of_utc).timestamp() - MATCH_WINDOW_HOURS * 3600)
        rows = self.store.conn.execute(
            "SELECT * FROM canonical_events WHERE stream_type = ? AND status IN ('ACTIVE', 'PRICED_IN')"
            " AND first_seen_utc <= ? AND last_seen_utc >= ? ORDER BY last_seen_utc DESC LIMIT 200",
            (stream_type.value, as_of_utc, since)).fetchall()
        best, best_sim = None, 0.0
        for row in rows:
            sim = jaccard_similarity(sig, row["shingle_signature"])
            if sim >= self.dedup_threshold and sim > best_sim:
                best, best_sim = row, sim
        return best

    def _priced_in(self, signal: RawSignal) -> tuple[bool, float]:
        """Did a market this signal is about already move the signal's way before we had it?"""
        sign = {DirectionBias.BULLISH: 1.0, DirectionBias.BEARISH: -1.0}.get(signal.direction_hint)
        worst = 0.0
        for token_id in signal.market_ids:
            move = self.store.get_price_move(token_id, signal.published_at_utc, signal.ingested_at_utc)
            if move is None:
                continue
            if token_id.startswith(SYMBOL_PREFIX):
                start = self.store._mid_at(token_id, signal.published_at_utc) or 0.0
                if start <= 0:
                    continue
                rel = move / start
                stats = self.store.asset_sigma(token_id, signal.published_at_utc)
                mins = max(1.0, _hours(signal.published_at_utc, signal.ingested_at_utc) * 60)
                bar = ASSET_FLOOR if stats is None else max(ASSET_FLOOR, ASSET_SIGMA * stats[0] * math.sqrt(mins / stats[1]))
                along = rel * sign if sign else abs(rel)
                if along >= bar:
                    return True, round(rel, 5)
                worst = max(worst, abs(rel))
            else:
                along = move * sign if sign else abs(move)
                if along >= self.priced_in_move_threshold - 1e-9:
                    return True, round(move, 4)
                worst = max(worst, abs(move))
        return False, round(worst, 5)

    def _score(self, cred: float, published_utc: str, now_utc: str, stream: StreamType, independent: int,
               priced_in: bool) -> tuple[float, float]:
        decay = compute_decay(max(0.0, _hours(published_utc, now_utc)), STREAM_HALF_LIFE_HOURS[stream])
        novelty = 0.15 if priced_in else round(decay, 4)
        # Log-scaled confirmation bonus, capped so an echo chamber can't dominate
        bonus = min(0.25, 0.10 * math.log1p(max(0, independent - 1)))
        return novelty, round(min(1.0, cred * 0.6 + novelty * 0.4 + bonus), 4)

    def _create_new_event(self, signal: RawSignal, sig: str) -> CanonicalEvent:
        priced_in, max_move = self._priced_in(signal)
        cred = TIER_WEIGHTS[signal.source_tier]
        novelty, composite = self._score(cred, signal.published_at_utc, signal.ingested_at_utc, signal.stream_type, 1,
                                         priced_in)
        event_id = hashlib.sha256(f"{signal.stream_type.value}:{sig}:{signal.ingested_at_utc}:{signal.signal_id}"
                                  .encode()).hexdigest()[:16]
        root = root_domain(signal.source_name)
        event = CanonicalEvent(
            event_id=event_id, stream_type=signal.stream_type, title=signal.title,
            summary=(signal.body[:280] if signal.body else signal.title).strip(), shingle_signature=sig,
            first_seen_utc=signal.ingested_at_utc, last_seen_utc=signal.ingested_at_utc, credibility_score=cred,
            novelty_score=novelty, composite_score=composite,
            status=EventStatus.PRICED_IN if priced_in else EventStatus.ACTIVE,
            target_analyst=STREAM_TO_ANALYST[signal.stream_type], market_ids=list(signal.market_ids),
            entities=list(signal.entities),
            metadata={"sources": [root], "independent": [root], "copies": [[root, sig]],
                      "published_at_utc": signal.published_at_utc, "direction": signal.direction_hint.value,
                      "max_move": max_move, "syndicated": 0})
        self.store.conn.execute(
            "INSERT INTO canonical_events (event_id, stream_type, title, summary, shingle_signature, first_seen_utc,"
            " last_seen_utc, source_count, independent_sources, credibility_score, novelty_score, composite_score,"
            " status, target_analyst, market_ids_json, entities_json, metadata_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (event.event_id, event.stream_type.value, event.title, event.summary, sig, event.first_seen_utc,
             event.last_seen_utc, 1, 1, cred, novelty, composite, event.status.value, event.target_analyst.value,
             json.dumps(event.market_ids), json.dumps(event.entities), json.dumps(event.metadata)))
        self.counts["events"] += 1
        self.counts["priced_in"] += priced_in
        return event

    def _merge_into_event(self, row: sqlite3.Row, signal: RawSignal, sig: str) -> CanonicalEvent:
        meta = json.loads(row["metadata_json"])
        root = root_domain(signal.source_name)
        sources, independent = list(meta.get("sources", [])), list(meta.get("independent", []))
        copies = list(meta.get("copies", []))
        reprint = any(r != root and jaccard_similarity(sig, s) >= SYNDICATION_THRESHOLD for r, s in copies)
        if root not in sources:
            sources.append(root)
        if root not in independent and not reprint:
            independent.append(root)
        if reprint:
            meta["syndicated"] = int(meta.get("syndicated", 0)) + 1
            self.counts["syndicated"] += 1
        if len(copies) < 50:
            copies.append([root, sig])
        meta.update(sources=sources, independent=independent, copies=copies)
        status = EventStatus(row["status"])
        cred = max(float(row["credibility_score"]), TIER_WEIGHTS[signal.source_tier])
        published = meta.get("published_at_utc") or row["first_seen_utc"]
        novelty, composite = self._score(cred, published, signal.ingested_at_utc, StreamType(row["stream_type"]),
                                         len(independent), status == EventStatus.PRICED_IN)
        source_count = int(row["source_count"]) + 1
        markets = sorted(set(json.loads(row["market_ids_json"])) | set(signal.market_ids))
        entities = sorted(set(json.loads(row["entities_json"])) | set(signal.entities))
        self.store.conn.execute(
            "UPDATE canonical_events SET last_seen_utc = ?, source_count = ?, independent_sources = ?,"
            " credibility_score = ?, novelty_score = ?, composite_score = ?, market_ids_json = ?, entities_json = ?,"
            " metadata_json = ? WHERE event_id = ?",
            (signal.ingested_at_utc, source_count, len(independent), cred, novelty, composite, json.dumps(markets),
             json.dumps(entities), json.dumps(meta), row["event_id"]))
        self.counts["merged"] += 1
        return CanonicalEvent(
            event_id=row["event_id"], stream_type=StreamType(row["stream_type"]), title=row["title"],
            summary=row["summary"], shingle_signature=row["shingle_signature"], first_seen_utc=row["first_seen_utc"],
            last_seen_utc=signal.ingested_at_utc, credibility_score=cred, novelty_score=novelty,
            composite_score=composite, status=status, target_analyst=TargetAnalyst(row["target_analyst"]),
            source_count=source_count, independent_sources=len(independent), market_ids=markets, entities=entities,
            metadata=meta)

    def _persist_raw_signal(self, signal: RawSignal, event_id: str) -> None:
        self.store.conn.execute(
            "INSERT OR REPLACE INTO raw_signals (signal_id, stream_type, source_name, source_tier, external_id, title,"
            " body, url, entities_json, market_ids_json, published_at_utc, ingested_at_utc, raw_payload_json,"
            " canonical_event_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (signal.signal_id, signal.stream_type.value, signal.source_name, signal.source_tier, signal.external_id,
             signal.title, signal.body, signal.url, json.dumps(signal.entities), json.dumps(signal.market_ids),
             signal.published_at_utc, signal.ingested_at_utc, json.dumps(signal.raw_payload, default=str), event_id))

    def _persist_briefs(self, event: CanonicalEvent, signal: RawSignal) -> None:
        """One new brief version per market, as of the moment this copy reached us (never earlier)."""
        for m_id in event.market_ids or ["GLOBAL_MACRO"]:
            brief = Cluster1Brief(
                brief_id=hashlib.sha256(f"{event.event_id}:{m_id}:{signal.ingested_at_utc}:{signal.signal_id}"
                                        .encode()).hexdigest()[:16],
                event_id=event.event_id, target_analyst=event.target_analyst, market_id=m_id,
                as_of_utc=signal.ingested_at_utc,
                direction_bias=DirectionBias(event.metadata.get("direction", signal.direction_hint.value)),
                signal_strength=event.composite_score, priced_in_flag=event.priced_in, title=event.title,
                summary=event.summary, independent_sources=event.independent_sources,
                source_count=event.source_count, credibility=event.credibility_score,
                published_at_utc=event.metadata.get("published_at_utc", ""), entities=event.entities)
            self.store.conn.execute(
                "INSERT OR REPLACE INTO cluster1_briefs (brief_id, event_id, target_analyst, market_id, as_of_utc,"
                " direction_bias, signal_strength, priced_in_flag, brief_payload_json, created_at_utc)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (brief.brief_id, brief.event_id, brief.target_analyst.value, brief.market_id, brief.as_of_utc,
                 brief.direction_bias.value, brief.signal_strength, int(brief.priced_in_flag),
                 json.dumps(_enum_dict(brief)), utc_now_iso()))

    @staticmethod
    def _row_event(r: sqlite3.Row) -> CanonicalEvent:
        return CanonicalEvent(
            event_id=r["event_id"], stream_type=StreamType(r["stream_type"]), title=r["title"], summary=r["summary"],
            shingle_signature=r["shingle_signature"], first_seen_utc=r["first_seen_utc"],
            last_seen_utc=r["last_seen_utc"], credibility_score=r["credibility_score"],
            novelty_score=r["novelty_score"], composite_score=r["composite_score"], status=EventStatus(r["status"]),
            target_analyst=TargetAnalyst(r["target_analyst"]), source_count=r["source_count"],
            independent_sources=r["independent_sources"], market_ids=json.loads(r["market_ids_json"]),
            entities=json.loads(r["entities_json"]), metadata=json.loads(r["metadata_json"]))

    def expire(self, now_utc: str) -> int:
        """Mark events whose decayed strength fell under EXPIRE_STRENGTH as EXPIRED."""
        n = 0
        with self.store.lock:
            for row in self.store.conn.execute("SELECT * FROM canonical_events WHERE status = 'ACTIVE'").fetchall():
                meta = json.loads(row["metadata_json"])
                published = meta.get("published_at_utc") or row["first_seen_utc"]
                decay = compute_decay(max(0.0, _hours(published, now_utc)),
                                      STREAM_HALF_LIFE_HOURS[StreamType(row["stream_type"])])
                if float(row["credibility_score"]) * decay < EXPIRE_STRENGTH:
                    self.store.conn.execute("UPDATE canonical_events SET status = 'EXPIRED' WHERE event_id = ?",
                                            (row["event_id"],))
                    n += 1
            self.store.conn.commit()
        return n

    def snapshot(self, now_utc: str | None = None, limit: int = 40) -> dict:
        """The funnel page: newest canonical events per analyst, with source counts and PRICED_IN flags."""
        now_utc = now_utc or utc_now_iso()
        rows = self.store.execute("SELECT * FROM canonical_events WHERE first_seen_utc <= ?"
                                  " ORDER BY last_seen_utc DESC LIMIT ?", (now_utc, limit))
        events = []
        for r in rows:
            ev = self._row_event(r)
            meta = ev.metadata
            events.append({"title": ev.title, "analyst": ev.target_analyst.value, "stream": ev.stream_type.value,
                           "status": ev.status.value, "source_count": ev.source_count,
                           "independent_sources": ev.independent_sources, "syndicated": meta.get("syndicated", 0),
                           "credibility": ev.credibility_score, "strength": room_strength(ev, now_utc),
                           "direction": meta.get("direction"), "markets": ev.market_ids,
                           "sources": meta.get("sources", [])[:6], "published_at": meta.get("published_at_utc"),
                           "first_seen": ev.first_seen_utc, "last_seen": ev.last_seen_utc,
                           "max_move": meta.get("max_move")})
        totals = {r["s"]: r["n"] for r in self.store.execute("SELECT status s, COUNT(*) n FROM canonical_events GROUP BY status")}
        raw = self.store.execute("SELECT COUNT(*) n FROM raw_signals")[0]["n"]
        synd = sum(int(json.loads(r["m"]).get("syndicated", 0))  # from the shared file, so every process agrees
                   for r in self.store.execute("SELECT metadata_json m FROM canonical_events"))
        by = {a.value: sum(1 for e in events if e["analyst"] == a.value) for a in TargetAnalyst}
        return {"events": events, "by_analyst": by, "status": totals, "raw_items": raw,
                "canonical_events": sum(totals.values()), "syndicated": synd, "counts": dict(self.counts),
                "as_of": now_utc}


# ---------------------------------------------------------------------------- point-in-time replay reader


class ReplaySignalReader:
    def __init__(self, store: SignalStore) -> None:
        self.store = store

    def get_analyst_briefs(self, as_of_utc: str, target_analyst: str, market_id: str | None = None,
                           exclude_priced_in: bool = True, min_strength: float = 0.45,
                           limit: int = 25) -> list[Cluster1Brief]:
        """The newest version of each brief that had reached the Matrix by as_of_utc. Never by published_at."""
        clauses = ["b.as_of_utc <= ?", "b.target_analyst = ?"]
        params: list[Any] = [as_of_utc, TargetAnalyst(target_analyst).value]
        if market_id:
            clauses.append("b.market_id = ?")
            params.append(market_id)
        sql = (f"SELECT b.brief_payload_json, b.signal_strength, b.priced_in_flag FROM cluster1_briefs b"
               f" WHERE {' AND '.join(clauses)} AND b.as_of_utc = (SELECT MAX(c.as_of_utc) FROM cluster1_briefs c"
               f" WHERE c.event_id = b.event_id AND c.market_id = b.market_id AND c.as_of_utc <= ?)"
               f" ORDER BY b.signal_strength DESC, b.as_of_utc DESC")
        rows = self.store.execute(sql, [*params, as_of_utc])
        out, seen = [], set()
        for r in rows:
            b = Cluster1Brief(**json.loads(r["brief_payload_json"]))
            if (b.event_id, b.market_id) in seen:  # two copies in the same second: keep one
                continue
            seen.add((b.event_id, b.market_id))
            if (exclude_priced_in and b.priced_in_flag) or b.signal_strength < min_strength:
                continue
            out.append(b)
            if len(out) >= limit:
                break
        return out


# ---------------------------------------------------------------------------- free collectors (no keys)

OFFICIAL_FEEDS = (  # tier-1 macro releases, keyless
    ("https://www.federalreserve.gov/feeds/press_all.xml", "federalreserve.gov"),
    ("https://www.bls.gov/feed/bls_latest.rss", "bls.gov"),
    ("https://www.sec.gov/news/pressreleases.rss", "sec.gov"),
)
FRED_SERIES = ("CPIAUCSL", "UNRATE", "PAYEMS", "FEDFUNDS", "DGS10")


def _get(url: str, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed https URLs only)
        return resp.read(2_000_000)


def gdelt_url(query: str, max_records: int = 75) -> str:
    return ("https://api.gdeltproject.org/api/v2/doc/doc?query=" + urllib.parse.quote(query)
            + f"&mode=ArtList&maxrecords={max_records}&format=json&timespan=6h&sort=DateDesc")


def parse_gdelt(data: dict, now_utc: str | None = None) -> list[RawSignal]:
    """GDELT DOC 2.0 ArtList JSON -> world-news signals, each with its domain's tier."""
    now = now_utc or utc_now_iso()
    out = []
    for art in (data or {}).get("articles", []) or []:
        art_url, title = art.get("url", ""), (art.get("title") or "").strip()
        if not title or not art_url:
            continue
        seen = art.get("seendate", "")
        pub = now
        if len(seen) >= 15 and "T" in seen:
            pub = f"{seen[0:4]}-{seen[4:6]}-{seen[6:8]}T{seen[9:11]}:{seen[11:13]}:{seen[13:15]}Z"
        domain = art.get("domain") or root_domain(art_url)
        out.append(RawSignal(signal_id="gdelt_" + hashlib.sha256(art_url.encode()).hexdigest()[:16],
                             stream_type=StreamType.WORLD_MARKET_NEWS, source_name=domain,
                             source_tier=source_tier(domain), external_id=art_url, title=title, url=art_url,
                             published_at_utc=pub, ingested_at_utc=now, raw_payload={"lang": art.get("language")}))
    return out


def fetch_gdelt_news(query: str, max_records: int = 75, get=_get) -> list[RawSignal]:
    """Stream C: free, keyless GDELT DOC 2.0 (please keep to one query every few minutes)."""
    return parse_gdelt(json.loads(get(gdelt_url(query, max_records)).decode("utf-8")))


def fetch_fred_series(series_id: str, api_key: str | None = None, get=_get) -> list[RawSignal]:
    """Stream A: FRED's latest observation. FRED_API_KEY is free; with no key this returns nothing."""
    key = api_key if api_key is not None else os.environ.get("FRED_API_KEY", "")
    if not key:
        return []
    url = ("https://api.stlouisfed.org/fred/series/observations?series_id=" + urllib.parse.quote(series_id)
           + f"&api_key={urllib.parse.quote(key)}&file_type=json&sort_order=desc&limit=1")
    data = json.loads(get(url).decode("utf-8"))
    now = utc_now_iso()
    out = []
    for obs in data.get("observations", []):
        ref, val = obs.get("date", "1970-01-01"), obs.get("value", ".")
        released = obs.get("realtime_start") or ref  # the day the value was published, not the month it describes
        out.append(RawSignal(signal_id=f"fred_{series_id}_{ref}", stream_type=StreamType.TOP500_MACRO,
                             source_name="fred", source_tier=1, external_id=f"{series_id}:{ref}",
                             title=f"FRED {series_id} for {ref}: {val}", entities=[series_id],
                             published_at_utc=f"{released}T13:30:00Z", ingested_at_utc=now, raw_payload=obs))
    return out


def open_store(env=os.environ) -> SignalStore:
    """$SIGNAL_FUNNEL_DB, else signal_funnel.db in the shared events folder (DESK_DATA_DIR / EVENTS_DIR), else memory."""
    path = env.get("SIGNAL_FUNNEL_DB", "").strip()
    folder = env.get("EVENTS_DIR", "").strip()
    if not path and folder:
        path = str(Path(folder) / "signal_funnel.db")
    try:
        return SignalStore(path or ":memory:")
    except (sqlite3.Error, OSError):
        return SignalStore(":memory:")


def enabled(env=os.environ) -> bool:
    return env.get("SIGNAL_FUNNEL", "on").strip().lower() not in ("off", "0", "false", "no")


# ---------------------------------------------------------------------------- mina's self-test


def _run_self_tests() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        store = SignalStore(Path(tmp) / "test_signal_funnel.db")
        funnel, reader = SignalFunnel(store), ReplaySignalReader(store)
        mode = store.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert mode.lower() == "wal", f"Expected WAL mode, got {mode}"

        store.record_price_snapshot("token_fed", 0.45, "2026-11-27T12:00:00Z")
        store.record_price_snapshot("token_fed", 0.57, "2026-11-27T12:04:00Z")

        s1 = RawSignal(signal_id="n1", stream_type=StreamType.WORLD_MARKET_NEWS, source_name="reuters.com",
                       source_tier=2, title="Fed signals pause on rate cuts after strong payrolls",
                       entities=["FOMC", "USD"], market_ids=["token_macro_1"],
                       published_at_utc="2026-11-27T12:00:00Z", ingested_at_utc="2026-11-27T12:01:00Z",
                       direction_hint=DirectionBias.BEARISH)
        s2 = RawSignal(signal_id="n2", stream_type=StreamType.WORLD_MARKET_NEWS, source_name="yahoo.com",
                       source_tier=3, title="Fed signals pause on rate cuts following strong payrolls report",
                       entities=["FOMC", "USD"], market_ids=["token_macro_1"],
                       published_at_utc="2026-11-27T12:02:00Z", ingested_at_utc="2026-11-27T12:03:00Z",
                       direction_hint=DirectionBias.BEARISH)
        e1, e2 = funnel.ingest(s1), funnel.ingest(s2)
        assert e1.event_id == e2.event_id, "Syndicated headlines should cluster into 1 event"
        assert e2.source_count == 2 and e2.independent_sources == 2

        s3 = RawSignal(signal_id="w1", stream_type=StreamType.WHALE_FLOW, source_name="polymarket_clob",
                       source_tier=1, title="Whale sweeps $250k YES on Fed hold", entities=["FOMC"],
                       market_ids=["token_fed"], published_at_utc="2026-11-27T12:00:00Z",
                       ingested_at_utc="2026-11-27T12:05:00Z", direction_hint=DirectionBias.BULLISH)
        e3 = funnel.ingest(s3)
        assert e3.status == EventStatus.PRICED_IN, f"Expected PRICED_IN, got {e3.status}"

        assert len(reader.get_analyst_briefs("2026-11-27T12:00:30Z", "event_analyst")) == 0, "Lookahead leak!"
        active = reader.get_analyst_briefs("2026-11-27T12:06:00Z", "event_analyst")
        assert len(active) == 1 and active[0].event_id == e1.event_id
        assert len(reader.get_analyst_briefs("2026-11-27T12:06:00Z", "flow_analyst", exclude_priced_in=True)) == 0
        # The fix: at 12:02 the replay sees the 12:01 version (1 source), not the 12:03 confirmation.
        early = reader.get_analyst_briefs("2026-11-27T12:02:00Z", "event_analyst")
        assert len(early) == 1 and early[0].independent_sources == 1, "Later confirmation leaked into the past"
        store.close()
    print("ALL_TESTS_PASSED")


if __name__ == "__main__":
    _run_self_tests()
