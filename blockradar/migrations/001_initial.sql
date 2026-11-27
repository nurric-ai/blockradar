CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS communities (
    name TEXT PRIMARY KEY COLLATE NOCASE,
    options TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_state (
    name TEXT PRIMARY KEY,
    success REAL,
    blocked_until REAL NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    consecutive INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS cursors (
    key TEXT PRIMARY KEY,
    due REAL NOT NULL,
    success REAL,
    checkpoint TEXT,
    resume_cursor TEXT,
    window_start REAL,
    initialized INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    stream TEXT NOT NULL,
    completed REAL NOT NULL,
    scanned INTEGER NOT NULL,
    qualified INTEGER NOT NULL,
    hot INTEGER NOT NULL,
    malformed INTEGER NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS scans_time ON scans(completed);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'New',
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS source_posts (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL UNIQUE,
    parent_id TEXT,
    lead_id INTEGER NOT NULL REFERENCES leads(id),
    community TEXT NOT NULL COLLATE NOCASE,
    title TEXT NOT NULL,
    excerpt TEXT NOT NULL,
    published REAL NOT NULL,
    discovered REAL NOT NULL,
    title_hash TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title_key TEXT NOT NULL,
    body_key TEXT NOT NULL,
    score INTEGER NOT NULL,
    intent TEXT NOT NULL,
    explanation TEXT NOT NULL,
    details TEXT NOT NULL,
    UNIQUE(source, external_id)
);
CREATE INDEX IF NOT EXISTS posts_lead ON source_posts(lead_id, score DESC, discovered);
CREATE INDEX IF NOT EXISTS posts_recent ON source_posts(discovered DESC);
CREATE INDEX IF NOT EXISTS posts_published ON source_posts(published DESC);
CREATE INDEX IF NOT EXISTS posts_exact ON source_posts(source, fingerprint);
CREATE INDEX IF NOT EXISTS posts_title ON source_posts(source, title_hash);
CREATE INDEX IF NOT EXISTS posts_parent ON source_posts(source, parent_id);
CREATE TABLE IF NOT EXISTS status_history (
    id INTEGER PRIMARY KEY,
    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
    previous TEXT NOT NULL,
    status TEXT NOT NULL,
    changed REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    source_post INTEGER REFERENCES source_posts(id) ON DELETE SET NULL,
    source TEXT,
    state TEXT NOT NULL DEFAULT 'pending',
    due REAL NOT NULL,
    created REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    lease TEXT,
    message_id TEXT,
    webhook_id TEXT,
    retract INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox(state, due);
CREATE TABLE IF NOT EXISTS tombstones (
    item TEXT PRIMARY KEY,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS login_limits (
    bucket TEXT PRIMARY KEY,
    starts REAL NOT NULL,
    attempts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS runtime (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
