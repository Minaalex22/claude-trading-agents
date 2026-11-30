-- Matrix Signal Funnel & Point-in-Time Replay Schema (WAL-mode SQLite)
-- Lives at $EVENTS_DIR/signal_funnel.db (DESK_DATA_DIR on Render), shared by the engine and web processes.
-- Guarantees zero lookahead bias in replays via ingested_at_utc / as_of_utc filtering.

-- journal_mode = WAL is set by SignalStore for file databases.
PRAGMA synchronous = NORMAL;
-- foreign keys are documentation only (pruning deletes old rows in any order).
PRAGMA busy_timeout = 5000;

-- 1. Raw ingested items from all 3 streams before deduplication
CREATE TABLE IF NOT EXISTS raw_signals (
    signal_id          TEXT PRIMARY KEY,
    stream_type        TEXT NOT NULL CHECK (stream_type IN ('top500_macro', 'whale_flow', 'world_market_news')),
    source_name        TEXT NOT NULL,          -- e.g. 'gdelt', 'finnhub', 'unusual_whales', 'fred', 'polymarket_clob'
    source_tier        INTEGER NOT NULL CHECK (source_tier IN (1, 2, 3)), -- 1=primary/filing/CLOB, 2=wire/institutional, 3=secondary
    external_id        TEXT,                   -- provider ID or URL hash
    title              TEXT NOT NULL,
    body               TEXT,
    url                TEXT,
    entities_json      TEXT NOT NULL DEFAULT '[]', -- JSON array of tickers, wallets, politicians, countries
    market_ids_json    TEXT NOT NULL DEFAULT '[]', -- JSON array of Polymarket condition_id / token_id
    published_at_utc   TEXT NOT NULL,          -- ISO-8601 UTC from source
    ingested_at_utc    TEXT NOT NULL,          -- ISO-8601 UTC when Matrix actually received it (replay gate)
    raw_payload_json   TEXT NOT NULL DEFAULT '{}',
    canonical_event_id TEXT,
    FOREIGN KEY (canonical_event_id) REFERENCES canonical_events(event_id)
);

CREATE INDEX IF NOT EXISTS idx_raw_signals_ingested
    ON raw_signals (ingested_at_utc, stream_type);

CREATE INDEX IF NOT EXISTS idx_raw_signals_external
    ON raw_signals (source_name, external_id);

-- 2. Deduplicated & clustered canonical events
CREATE TABLE IF NOT EXISTS canonical_events (
    event_id            TEXT PRIMARY KEY,
    stream_type         TEXT NOT NULL CHECK (stream_type IN ('top500_macro', 'whale_flow', 'world_market_news')),
    title               TEXT NOT NULL,
    summary             TEXT NOT NULL,
    shingle_signature   TEXT NOT NULL,         -- normalized token signature for fast dedup
    first_seen_utc      TEXT NOT NULL,         -- earliest ingested_at_utc across cluster
    last_seen_utc       TEXT NOT NULL,         -- latest ingested_at_utc across cluster
    source_count        INTEGER NOT NULL DEFAULT 1,
    independent_sources INTEGER NOT NULL DEFAULT 1,
    credibility_score   REAL NOT NULL,         -- [0.0, 1.0]
    novelty_score       REAL NOT NULL,         -- [0.0, 1.0]
    composite_score     REAL NOT NULL,         -- combined priority score
    status              TEXT NOT NULL CHECK (status IN ('ACTIVE', 'PRICED_IN', 'EXPIRED', 'SUPPRESSED')),
    target_analyst      TEXT NOT NULL CHECK (target_analyst IN ('macro_analyst', 'flow_analyst', 'event_analyst')),
    market_ids_json     TEXT NOT NULL DEFAULT '[]',
    entities_json       TEXT NOT NULL DEFAULT '[]',
    metadata_json       TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_canonical_events_replay
    ON canonical_events (first_seen_utc, status, target_analyst);

-- 3. Polymarket CLOB mid-price snapshots used for novelty / priced-in gating
CREATE TABLE IF NOT EXISTS polymarket_price_snapshots (
    snapshot_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    token_id         TEXT NOT NULL,
    condition_id     TEXT,
    mid_price        REAL NOT NULL,
    best_bid         REAL,
    best_ask         REAL,
    bid_depth_usd    REAL,
    ask_depth_usd    REAL,
    captured_at_utc  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_poly_snapshots_token_time
    ON polymarket_price_snapshots (token_id, captured_at_utc);

-- 4. Isolated Cluster 1 analyst briefs (Point-in-time snapshot handed to Cluster 2 debate)
CREATE TABLE IF NOT EXISTS cluster1_briefs (
    brief_id           TEXT PRIMARY KEY,
    event_id           TEXT NOT NULL,
    target_analyst     TEXT NOT NULL CHECK (target_analyst IN ('macro_analyst', 'flow_analyst', 'event_analyst')),
    market_id          TEXT NOT NULL,
    as_of_utc          TEXT NOT NULL,          -- exact simulation / live decision timestamp
    direction_bias     TEXT NOT NULL CHECK (direction_bias IN ('BULLISH', 'BEARISH', 'NEUTRAL')),
    signal_strength    REAL NOT NULL,
    priced_in_flag     INTEGER NOT NULL DEFAULT 0, -- 0 or 1
    brief_payload_json TEXT NOT NULL,          -- serialized Cluster1Brief Pydantic model
    created_at_utc     TEXT NOT NULL,
    FOREIGN KEY (event_id) REFERENCES canonical_events(event_id)
);

CREATE INDEX IF NOT EXISTS idx_cluster1_briefs_replay
    ON cluster1_briefs (as_of_utc, market_id, target_analyst);
-- Briefs are versioned (one row per copy that reached us); the replay reader takes the newest as_of_utc <= sim time.
CREATE INDEX IF NOT EXISTS idx_cluster1_briefs_versions
    ON cluster1_briefs (event_id, market_id, as_of_utc);
