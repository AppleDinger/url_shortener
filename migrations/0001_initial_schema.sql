-- 0001_initial_schema.sql
-- Initial durable PostgreSQL schema for the URL shortener.

-- Custom alias IDs occupy [1, 62^6 - 1] = [1, 56800235583], keeping them
-- strictly disjoint from Redis Hi/Lo auto-generated IDs (>= 56800235584).
CREATE SEQUENCE custom_url_id_seq
    AS BIGINT
    START WITH 1
    INCREMENT BY 1
    MAXVALUE 56800235583
    NO CYCLE;

-- High-water-mark floor for Redis Hi/Lo allocator cold-start/restart recovery.
CREATE TABLE id_allocator_state (
    name TEXT PRIMARY KEY,
    last_allocated_id BIGINT NOT NULL CHECK (last_allocated_id >= 56800235583),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO id_allocator_state (name, last_allocated_id)
VALUES ('url_id', 56800235583)
ON CONFLICT (name) DO NOTHING;

-- Core URL mapping table.
-- - COLLATE "C" enforces fast, case-sensitive byte-order comparison for Base62 codes.
-- - fillfactor = 85 leaves 15% per-page headroom so background telemetry updates on
--   unindexed columns (click_count, cache_hits, cache_misses, last_accessed_at)
--   stay Heap-Only Tuple (HOT) updates without index write amplification.
CREATE TABLE urls (
    id BIGINT PRIMARY KEY,
    short_code VARCHAR(32) COLLATE "C" NOT NULL,
    long_url TEXT NOT NULL CHECK (char_length(long_url) BETWEEN 1 AND 2048),
    is_custom_alias BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NULL,
    click_count BIGINT NOT NULL DEFAULT 0 CHECK (click_count >= 0),
    cache_hits BIGINT NOT NULL DEFAULT 0 CHECK (cache_hits >= 0),
    cache_misses BIGINT NOT NULL DEFAULT 0 CHECK (cache_misses >= 0),
    last_accessed_at TIMESTAMPTZ NULL,
    CONSTRAINT uq_urls_short_code UNIQUE (short_code),
    CONSTRAINT chk_urls_id_namespace CHECK (
        (is_custom_alias = FALSE AND id >= 56800235584)
        OR (is_custom_alias = TRUE AND id BETWEEN 1 AND 56800235583)
    )
) WITH (fillfactor = 85);

-- Partial index keeps expiry cleanup scans small by indexing only rows with a TTL.
CREATE INDEX ix_urls_expires_at ON urls (expires_at) WHERE expires_at IS NOT NULL;
