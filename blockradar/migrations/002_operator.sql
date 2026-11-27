ALTER TABLE source_posts ADD COLUMN discovered_by TEXT NOT NULL DEFAULT 'unknown';
UPDATE source_posts SET discovered_by=source;
CREATE INDEX IF NOT EXISTS posts_provider ON source_posts(discovered_by, discovered DESC);
CREATE TABLE IF NOT EXISTS web_sessions (
    session_id TEXT PRIMARY KEY,
    expires REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON web_sessions(expires);
