import asyncio
import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from blockradar.config import CANDIDATES, Community, Policy
from blockradar.intelligence import clean_excerpt, fingerprint, similar
from blockradar.models import Intent, timestamp

LEAD_SELECT = """
    SELECT p.*, l.status FROM leads l JOIN source_posts p ON p.id = (
        SELECT r.id FROM source_posts r WHERE r.lead_id = l.id
        ORDER BY r.score DESC, r.discovered, r.id LIMIT 1
    )
"""


class Store:
    def __init__(self, path):
        self.path = Path(path)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        return db

    def _run(self, action, write):
        with closing(self.connect()) as db, db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            return action(db)

    async def run(self, action, write=False):
        return await asyncio.to_thread(self._run, action, write)

    async def initialize(self):
        def migrate():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self.connect()) as db:
                db.execute("PRAGMA journal_mode=WAL")
                migrations = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
                current = db.execute("PRAGMA user_version").fetchone()[0]
                if not migrations or current > len(migrations):
                    raise RuntimeError(
                        "Database schema is newer than this application or migrations are missing"
                    )
                for migration in migrations:
                    version = int(migration.name.split("_", 1)[0])
                    if version > current:
                        sql = migration.read_text(encoding="utf-8")
                        db.executescript(
                            f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version={version};\nCOMMIT;"
                        )

            def seed(db):
                if db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone():
                    return
                for name, priority in CANDIDATES:
                    community = Community(name=name, priority=priority)
                    db.execute(
                        "INSERT INTO communities VALUES (?, ?)", (name, community.model_dump_json())
                    )
                db.execute("INSERT INTO settings VALUES ('seeded', '1')")

            self._run(seed, True)

        await asyncio.to_thread(migrate)

    async def ping(self):
        return await self.run(
            lambda db: bool(db.execute("SELECT 1 FROM settings WHERE key='seeded'").fetchone())
        )

    async def policy(self, default):
        value = await self.run(
            lambda db: db.execute("SELECT value FROM settings WHERE key='policy'").fetchone()
        )
        return Policy.model_validate_json(value[0]) if value else default

    async def save_policy(self, policy):
        await self.run(
            lambda db: db.execute(
                "INSERT INTO settings VALUES ('policy', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (policy.model_dump_json(),),
            ),
            True,
        )

    async def communities(self):
        rows = await self.run(
            lambda db: db.execute("SELECT options FROM communities ORDER BY name").fetchall()
        )
        return [Community.model_validate_json(row[0]) for row in rows]

    async def save_community(self, community):
        def write(db):
            db.execute(
                "INSERT INTO communities VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET options=excluded.options",
                (community.name, community.model_dump_json()),
            )
            db.execute(
                "UPDATE cursors SET due=0 WHERE key=?", (f"reddit:r/{community.name.lower()}",)
            )

        await self.run(write, True)

    async def remove_community(self, name):
        await self.run(lambda db: db.execute("DELETE FROM communities WHERE name=?", (name,)), True)

    async def schedules(self):
        return await self.run(
            lambda db: {row["key"]: dict(row) for row in db.execute("SELECT * FROM cursors")}
        )

    async def providers(self):
        return await self.run(
            lambda db: {
                row["name"]: dict(row) for row in db.execute("SELECT * FROM provider_state")
            }
        )

    async def record_scan(
        self,
        provider,
        scan,
        *,
        scanned=0,
        qualified=0,
        hot=0,
        malformed=0,
        error=None,
        delay=0,
        checkpoint=None,
        resume_cursor=None,
        window=None,
        block_provider=True,
    ):
        now = timestamp()

        def write(db):
            db.execute(
                """INSERT INTO scans(provider, stream, completed, scanned, qualified, hot, malformed, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (provider, scan.key, now, scanned, qualified, hot, malformed, error),
            )
            if error:
                db.execute(
                    """INSERT INTO provider_state(name, blocked_until, errors, consecutive, error)
                       VALUES (?, ?, 1, 1, ?) ON CONFLICT(name) DO UPDATE SET
                       blocked_until=max(provider_state.blocked_until, excluded.blocked_until),
                       errors=errors+1, consecutive=consecutive+1, error=excluded.error""",
                    (provider, now + delay if block_provider else 0, error),
                )
                db.execute(
                    """INSERT INTO cursors(key, due) VALUES (?, ?)
                       ON CONFLICT(key) DO UPDATE SET due=excluded.due""",
                    (scan.key, now + delay),
                )
                return
            db.execute(
                """INSERT INTO provider_state(name, success) VALUES (?, ?)
                   ON CONFLICT(name) DO UPDATE SET success=excluded.success, consecutive=0,
                   error=CASE WHEN blocked_until > excluded.success THEN error ELSE NULL END,
                   blocked_until=CASE WHEN blocked_until > excluded.success THEN blocked_until ELSE 0 END""",
                (provider, now),
            )
            db.execute(
                """INSERT INTO cursors(key, due, success, checkpoint, resume_cursor, window_start, initialized)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET due=excluded.due,
                   success=coalesce(excluded.success, cursors.success), checkpoint=excluded.checkpoint,
                   resume_cursor=excluded.resume_cursor, window_start=excluded.window_start,
                   initialized=max(cursors.initialized, excluded.initialized)""",
                (
                    scan.key,
                    now + delay,
                    None if resume_cursor else now,
                    checkpoint,
                    resume_cursor,
                    window,
                    int(not resume_cursor),
                ),
            )

        await self.run(write, True)

    @staticmethod
    def key(source, external_id):
        return hashlib.sha256(f"{source}:{external_id}".encode()).hexdigest()

    async def ingest(
        self, post, assessment, *, notify, age_limit, threshold, hot_threshold, provider=None
    ):
        now = timestamp()
        if post.published > now + 300 or now - post.published > age_limit:
            return False, False

        def write(db):
            tombstone = db.execute(
                "SELECT 1 FROM tombstones WHERE item=? AND expires>?",
                (self.key(post.source, post.post_id), now),
            ).fetchone()
            if tombstone:
                return False, False
            if db.execute(
                "SELECT 1 FROM source_posts WHERE (source=? AND external_id=?) OR url=?",
                (post.source, post.post_id, post.url),
            ).fetchone():
                return False, False
            if assessment.intent == Intent.IRRELEVANT:
                return False, False
            title = clean_excerpt(post.title, 300)
            excerpt = clean_excerpt(post.text)
            title_hash, content_hash, title_key, body_key = fingerprint(
                title, clean_excerpt(post.text, 1800)
            )
            lead = None
            if post.parent_id:
                lead = db.execute(
                    """SELECT lead_id FROM source_posts WHERE source=? AND (external_id=? OR parent_id=?)
                       ORDER BY id LIMIT 1""",
                    (post.source, post.parent_id, post.parent_id),
                ).fetchone()
            if lead is None:
                lead = db.execute(
                    """SELECT lead_id FROM source_posts WHERE source=? AND parent_id=? ORDER BY id LIMIT 1""",
                    (post.source, post.post_id),
                ).fetchone()
            if lead is None and len(body_key) >= 65:
                lead = db.execute(
                    """SELECT lead_id FROM source_posts WHERE source=? AND fingerprint=?
                       ORDER BY id LIMIT 1""",
                    (post.source, content_hash),
                ).fetchone()
            if lead is None and len(body_key) >= 80:
                candidates = db.execute(
                    """SELECT lead_id, title_key, body_key FROM source_posts
                       WHERE source=? AND discovered>? AND abs(length(body_key)-?)<=?
                       ORDER BY (title_hash=?) DESC, discovered DESC LIMIT 100""",
                    (
                        post.source,
                        now - 72 * 3600,
                        len(body_key),
                        max(20, len(body_key) // 6),
                        title_hash,
                    ),
                )
                lead = next(
                    (
                        item
                        for item in candidates
                        if similar(title_key, body_key, item["title_key"], item["body_key"])
                    ),
                    None,
                )
            is_new = lead is None
            lead_id = (
                db.execute("INSERT INTO leads(created) VALUES (?)", (now,)).lastrowid
                if is_new
                else lead[0]
            )
            row_id = db.execute(
                """INSERT INTO source_posts(source, external_id, url, parent_id, lead_id, community,
                   title, excerpt, published, discovered, title_hash, fingerprint, title_key, body_key,
                   score, intent, explanation, details, discovered_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    post.source,
                    post.post_id,
                    post.url,
                    post.parent_id,
                    lead_id,
                    post.community,
                    title,
                    excerpt,
                    post.published,
                    now,
                    title_hash,
                    content_hash,
                    title_key,
                    body_key,
                    assessment.score,
                    assessment.intent.value,
                    assessment.explanation,
                    assessment.details.model_dump_json(),
                    provider or post.source,
                ),
            ).lastrowid
            if notify:
                # The lead ID and event key remain stable for every cross-post in this group.
                created = db.execute("SELECT created FROM leads WHERE id=?", (lead_id,)).fetchone()[
                    0
                ]
                event_key = f"lead:{lead_id}:{int(created * 1000000)}"
                db.execute(
                    """INSERT OR IGNORE INTO outbox(event_key, kind, source_post, source, due, created)
                       VALUES (?, 'lead', ?, ?, ?, ?)""",
                    (event_key, row_id, post.source, now, now),
                )
            return (
                is_new and assessment.score >= threshold,
                is_new and assessment.score >= hot_threshold,
            )

        return await self.run(write, True)

    async def recent_ids(self, source):
        return await self.run(
            lambda db: [
                r[0]
                for r in db.execute(
                    "SELECT external_id FROM source_posts WHERE source=? ORDER BY id", (source,)
                )
            ]
        )

    @staticmethod
    def _purge(db, row_ids, now):
        if not row_ids:
            return
        for row_id in row_ids:
            db.execute(
                """UPDATE outbox SET retract=1, due=?,
                   state=CASE WHEN state='sent' AND message_id IS NOT NULL THEN 'retract'
                              WHEN state IN ('pending','uncertain') THEN 'cancelled' ELSE state END
                   WHERE source_post=?""",
                (now, row_id),
            )
            db.execute("DELETE FROM source_posts WHERE id=?", (row_id,))
        db.execute(
            "DELETE FROM leads WHERE NOT EXISTS (SELECT 1 FROM source_posts p WHERE p.lead_id=leads.id)"
        )

    async def delete(self, deletions, retention_seconds):
        now = timestamp()

        def write(db):
            rows = []
            for item in deletions:
                db.execute(
                    "INSERT OR REPLACE INTO tombstones VALUES (?, ?)",
                    (self.key(item.source, item.post_id), now + retention_seconds),
                )
                rows.extend(
                    r[0]
                    for r in db.execute(
                        "SELECT id FROM source_posts WHERE source=? AND (external_id=? OR parent_id=?)",
                        (item.source, item.post_id, item.post_id),
                    )
                )
            self._purge(db, rows, now)

        await self.run(write, True)

    async def cleanup(
        self, retention_hours, reddit_cap, allow_reddit, allow_reddit_aggregates=False
    ):
        now = timestamp()

        def write(db):
            ids = [
                r[0]
                for r in db.execute(
                    """SELECT id FROM source_posts WHERE discovered < ? OR
                   (source='reddit' AND (discovered < ? OR ?=0))""",
                    (now - retention_hours * 3600, now - reddit_cap * 3600, int(allow_reddit)),
                )
            ]
            self._purge(db, ids, now)
            db.execute("DELETE FROM tombstones WHERE expires<?", (now,))
            db.execute("DELETE FROM scans WHERE completed<?", (now - 35 * 86400,))
            if not allow_reddit_aggregates or not allow_reddit:
                db.execute(
                    "DELETE FROM scans WHERE provider!='mock' AND (completed<? OR ?=0)",
                    (now - min(retention_hours, reddit_cap) * 3600, int(allow_reddit)),
                )
            db.execute("DELETE FROM login_limits WHERE starts<?", (now - 86400,))
            db.execute("DELETE FROM web_sessions WHERE expires<?", (now,))
            db.execute(
                """DELETE FROM outbox WHERE source_post IS NULL AND created<?
                   AND state NOT IN ('pending','sending','retract','deleting')""",
                (now - 35 * 86400,),
            )

        await self.run(write, True)
        await self.run(lambda db: db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())

    async def enqueue(self, key, kind, source=None):
        now = timestamp()
        return await self.run(
            lambda db: (
                db.execute(
                    """INSERT OR IGNORE INTO outbox(event_key, kind, source, due, created)
               VALUES (?, ?, ?, ?, ?)""",
                    (key, kind, source, now, now),
                ).rowcount
                > 0
            ),
            True,
        )

    async def recover_outbox(self):
        now = timestamp()

        def write(db):
            db.execute(
                """UPDATE outbox SET state=CASE WHEN state='sending' THEN 'uncertain' ELSE 'retract' END,
                   error='interrupted_delivery', due=?, lease=NULL
                   WHERE state IN ('sending','deleting') AND due<=?""",
                (now, now),
            )

        await self.run(write, True)

    async def claim(self, cooldown):
        now = timestamp()
        lease = uuid.uuid4().hex

        def write(db):
            row = db.execute(
                """SELECT * FROM outbox WHERE due<=? AND (state='retract' OR
                   (state='pending' AND (kind!='lead' OR
                    NOT EXISTS(SELECT 1 FROM outbox AS sent WHERE sent.kind='lead' AND
                    (sent.state='sending' OR (sent.state='sent' AND sent.due>?)))))) ORDER BY
                   CASE WHEN state='retract' THEN 0 ELSE 1 END, due, id LIMIT 1""",
                (now, now - cooldown),
            ).fetchone()
            if not row:
                return None
            state = "deleting" if row["state"] == "retract" else "sending"
            db.execute(
                "UPDATE outbox SET state=?, lease=?, due=?, attempts=attempts+1 WHERE id=?",
                (state, lease, now + 120, row["id"]),
            )
            return {**dict(row), "state": state, "lease": lease, "attempts": row["attempts"] + 1}

        return await self.run(write, True)

    async def finish(self, job, state, *, delay=0, error=None, message_id=None, webhook_id=None):
        now = timestamp()

        def write(db):
            db.execute(
                """UPDATE outbox SET state=CASE
                   WHEN retract=1 AND ?='sent' AND ? IS NOT NULL THEN 'retract'
                   WHEN retract=1 AND ?='pending' THEN 'cancelled' ELSE ? END,
                   due=?, error=?, message_id=coalesce(?, message_id),
                   webhook_id=coalesce(?, webhook_id), attempts=CASE WHEN ?='sent' THEN 0 ELSE attempts END,
                   lease=NULL WHERE id=? AND lease=?""",
                (
                    state,
                    message_id,
                    state,
                    state,
                    now + delay,
                    error,
                    message_id,
                    webhook_id,
                    state,
                    job["id"],
                    job["lease"],
                ),
            )

        await self.run(write, True)

    async def outbox_counts(self):
        return await self.run(
            lambda db: {
                row[0]: row[1]
                for row in db.execute("SELECT state, count(*) FROM outbox GROUP BY state")
            }
        )

    async def post(self, internal_id):
        row = await self.run(
            lambda db: db.execute(
                "SELECT * FROM source_posts WHERE id=?",
                (internal_id,),
            ).fetchone()
        )
        return self.decode(row) if row else None

    @staticmethod
    def decode(row):
        value = dict(row)
        value["details"] = json.loads(value["details"])
        return value

    async def lead(self, lead_id):
        def read(db):
            item = db.execute(LEAD_SELECT + " WHERE l.id=?", (lead_id,)).fetchone()
            if item is None:
                return None
            data = self.decode(item)
            data["crossposts"] = [
                dict(row)
                for row in db.execute(
                    """SELECT url, community, external_id FROM source_posts WHERE lead_id=? AND id!=?
                   ORDER BY discovered""",
                    (lead_id, item["id"]),
                )
            ]
            data["history"] = [
                dict(row)
                for row in db.execute(
                    "SELECT previous, status, changed FROM status_history WHERE lead_id=? ORDER BY changed DESC",
                    (lead_id,),
                )
            ]
            return data

        return await self.run(read)

    async def change_status(self, lead_id, status):
        def write(db):
            row = db.execute("SELECT status FROM leads WHERE id=?", (lead_id,)).fetchone()
            if row is None:
                return False
            if row["status"] != status:
                db.execute("UPDATE leads SET status=? WHERE id=?", (status, lead_id))
                db.execute(
                    "INSERT INTO status_history(lead_id, previous, status, changed) VALUES (?, ?, ?, ?)",
                    (lead_id, row["status"], status, timestamp()),
                )
            return True

        return await self.run(write, True)

    async def runtime(self, key, value=None):
        if value is not None:
            await self.run(
                lambda db: db.execute(
                    """INSERT INTO runtime VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                    (key, json.dumps(value)),
                ),
                True,
            )
            return value
        row = await self.run(
            lambda db: db.execute("SELECT value FROM runtime WHERE key=?", (key,)).fetchone()
        )
        return json.loads(row[0]) if row else None
