import sqlite3
from datetime import UTC, datetime
from typing import Literal

import psutil
from pydantic import BaseModel, Field

from blockradar.models import timestamp
from blockradar.storage import LEAD_SELECT

SORTS = {
    "newest": "p.published DESC, p.id DESC",
    "score": "p.score DESC, p.published DESC, p.id DESC",
    "discovered": "p.discovered DESC, p.id DESC",
}


class Filters(BaseModel):
    q: str = Field("", max_length=120)
    score: int | None = Field(None, ge=0, le=100)
    age: int | None = Field(None, ge=1, le=720)
    community: str = Field("", max_length=21)
    budget: float | None = Field(None, ge=0, le=100000000)
    currency: str = Field("", max_length=3)
    category: str = Field("", max_length=50)
    payment: str = Field("", max_length=40)
    status: str = Field("", max_length=15)
    provider: Literal["", "mock", "reddit", "search"] = ""
    sort: Literal["newest", "score", "discovered"] = "score"
    page: int = Field(1, ge=1, le=10000)


def snapshot_query(mock):
    # Each installation shows either synthetic or live records in its operational totals.
    return (
        ("provider='mock'", "p.source='mock'") if mock else ("provider!='mock'", "p.source!='mock'")
    )


async def leads(store, filters, mock):
    _, scope = snapshot_query(mock)
    where, params = [scope], []
    columns = (
        ("p.score>=?", filters.score),
        ("p.published>=?", timestamp() - filters.age * 3600 if filters.age else None),
        ("p.community=? COLLATE NOCASE", filters.community or None),
        (
            "coalesce(json_extract(p.details,'$.budget_max'), json_extract(p.details,'$.budget_min'))>=?",
            filters.budget,
        ),
        ("json_extract(p.details,'$.currency')=? COLLATE NOCASE", filters.currency or None),
        ("json_extract(p.details,'$.category')=?", filters.category or None),
        ("json_extract(p.details,'$.payment')=?", filters.payment or None),
        ("l.status=?", filters.status or None),
        ("p.discovered_by=?", filters.provider or None),
    )
    for clause, value in columns:
        if value is not None:
            where.append(clause)
            params.append(value)
    if filters.q:
        where.append("(instr(lower(p.title),lower(?))>0 OR instr(lower(p.excerpt),lower(?))>0)")
        params.extend([filters.q, filters.q])
    statement = LEAD_SELECT + " WHERE " + " AND ".join(where)

    def read(db):
        limit = 25
        total = db.execute(f"SELECT count(*) FROM ({statement})", params).fetchone()[0]
        pages = max(1, (total + limit - 1) // limit)
        page = min(filters.page, pages)
        rows = db.execute(
            statement + f" ORDER BY {SORTS[filters.sort]} LIMIT ? OFFSET ?",
            [*params, limit, (page - 1) * limit],
        ).fetchall()
        return {
            "rows": [store.decode(row) for row in rows],
            "page": page,
            "pages": pages,
            "total": total,
        }

    return await store.run(read)


async def analytics(store, mock, policy):
    scan_scope, post_scope = snapshot_query(mock)
    now = timestamp()
    today = int(now // 86400) * 86400
    lead_table = f"({LEAD_SELECT} WHERE {post_scope}) as lead_set"

    def read(db):
        def query(sql, params=()):
            return [dict(row) for row in db.execute(sql, params)]

        daily = query(
            f"""SELECT date(completed, 'unixepoch') AS day, sum(qualified) AS leads,
                sum(scanned) AS posts FROM scans WHERE {scan_scope} AND completed>=?
                GROUP BY day ORDER BY day""",
            (today - 29 * 86400,),
        )
        counts = query(
            f"""SELECT coalesce(sum(scanned),0) AS scanned,coalesce(sum(qualified),0) AS qualified,
                coalesce(sum(hot),0) AS hot, coalesce(sum(malformed),0) AS malformed
                FROM scans WHERE {scan_scope} AND completed>=?""",
            (today,),
        )[0]
        hourly = query(
            f"""SELECT coalesce(sum(scanned),0) AS scanned,coalesce(sum(qualified),0) AS qualified,
                count(error) AS errors FROM scans WHERE {scan_scope} AND completed>=?""",
            (now - 3600,),
        )[0]
        grouped = {}
        for label, expression in {
            "communities": "community",
            "categories": "json_extract(details,'$.category')",
            "payment": "json_extract(details,'$.payment')",
            "status": "status",
            "hours": "strftime('%H:00',published,'unixepoch')",
        }.items():
            grouped[label] = query(
                f"""SELECT {expression} AS name,count(*) AS total FROM {lead_table} WHERE score>=?
                    GROUP BY name ORDER BY {"name" if label == "hours" else "total DESC,name"} LIMIT 24""",
                (0 if label == "payment" else policy.potential_threshold,),
            )
        budgets = query(
            f"""SELECT json_extract(details,'$.currency') AS currency,count(*) AS total,
                min(coalesce(json_extract(details,'$.budget_min'),json_extract(details,'$.budget_max'))) AS low,
                max(coalesce(json_extract(details,'$.budget_max'),json_extract(details,'$.budget_min'))) AS high
                FROM {lead_table} WHERE json_extract(details,'$.currency') IS NOT NULL AND score>=?
                AND json_extract(details,'$.payment')='Explicitly paid' GROUP BY currency ORDER BY total DESC""",
            (policy.potential_threshold,),
        )
        latency = query(
            f"""SELECT date(discovered,'unixepoch') AS day,
                avg(max(0,discovered-published)) AS seconds,count(*) AS total
                FROM {lead_table} WHERE score>=? GROUP BY day ORDER BY day DESC""",
            (policy.potential_threshold,),
        )
        avg_latency = query(
            f"SELECT avg(max(0,discovered-published)) AS seconds FROM {lead_table} WHERE score>=?",
            (policy.potential_threshold,),
        )[0]["seconds"]
        count_by_state = {row["name"]: row["total"] for row in grouped["status"]}
        won, lost = count_by_state.get("Won", 0), count_by_state.get("Lost", 0)
        conversion = won / (won + lost) if won + lost else None
        return {
            "daily": daily,
            "today": counts,
            "last_hour": hourly,
            "grouped": grouped,
            "budgets": budgets,
            "latency": latency,
            "average_latency": avg_latency,
            "conversion": conversion,
            "closed": won + lost,
        }

    return await store.run(read)


async def status(settings, store, worker):
    now = timestamp()
    policy = await worker.policy()
    plan = await worker.plan(policy)
    persisted = await store.providers()
    schedules = await store.schedules()
    beat = await store.runtime("heartbeat")
    collection = await store.runtime("collection_heartbeat")
    worker_is_fresh = bool(beat and beat >= now - 20)
    collection_is_fresh = bool(collection and collection >= now - 150)
    if settings.monitor_enabled:
        worker_is_fresh = (
            worker_is_fresh and bool(worker.tasks) and all(not t.done() for t in worker.tasks)
        )
    providers = {}
    for name, provider in worker.providers.items():
        row = persisted.get(name, {})
        provider_scans = [scan for provider_name, scan in plan if provider_name == name]
        allowance = max((scan.interval for scan in provider_scans), default=0) * 2 + 120
        state = "waiting"
        if not provider_scans:
            state = "no_approved_communities"
        elif row.get("blocked_until", 0) > now:
            state = "rate_limited" if row.get("error") == "rate_limited" else "unavailable"
        elif not row.get("success") and row.get("error"):
            state = "unavailable"
        elif row.get("success") and now - row["success"] <= allowance:
            state = "active"
        elif row.get("success"):
            state = "stale"
        providers[name] = {
            **provider.health(),
            "state": state,
            "last_success": row.get("success"),
            "errors": row.get("errors", 0),
            "last_error": row.get("error"),
        }
    active = any(row["state"] == "active" for row in providers.values())
    if not settings.monitor_enabled:
        mode_state = "Dashboard only"
    elif not plan:
        mode_state = (
            "No authorized source configured" if not worker.providers else "No approved communities"
        )
    elif not worker_is_fresh or not collection_is_fresh:
        mode_state = "Worker unavailable"
    elif active:
        mode_state = "Monitoring active"
    elif any(row["state"] in ("waiting",) for row in providers.values()):
        mode_state = "Waiting for first scan"
    else:
        mode_state = "All configured providers unavailable"
    process = psutil.Process()
    scan_times = [
        row["success"]
        for key, row in schedules.items()
        if row.get("success") and key.startswith("mock:") == settings.mock_mode
    ]
    return {
        "state": mode_state,
        "monitor_enabled": settings.monitor_enabled,
        "mode": "mock" if settings.mock_mode else "live",
        "worker_fresh": worker_is_fresh,
        "collection_fresh": collection_is_fresh,
        "ready": not settings.monitor_enabled
        or (worker_is_fresh and collection_is_fresh and active),
        "providers": providers,
        "reddit_blocker": worker.reddit_blocker,
        "search_blocker": worker.search_blocker,
        "live_authorization_configured": "reddit" in worker.providers,
        "live_access_verified_in_process": bool(
            providers.get("reddit", {}).get("last_success")
            and providers["reddit"]["last_success"] >= worker.started
        ),
        "last_scan": max(scan_times, default=None),
        "uptime_seconds": max(0, int(now - worker.started)),
        "rss_mib": round(process.memory_info().rss / 1048576, 2),
        "cpu_seconds": round(sum(process.cpu_times()[:2]), 2),
        "discord_enabled": settings.discord_notifications_enabled,
        "discord_allowed_for_source": worker.discord.allowed(
            "mock" if settings.mock_mode else "reddit"
        ),
        "outbox": await store.outbox_counts(),
        "deletion_sync": await store.runtime("deletion_sync"),
        "classifier_fallback": await store.runtime("classifier_fallback"),
    }


async def healthy(store):
    try:
        return await store.ping()
    except sqlite3.Error:
        return False


def date_label(value):
    return datetime.fromtimestamp(value, UTC).strftime("%d %b %Y, %H:%M UTC") if value else "—"
