import asyncio
import hashlib
import logging
import random
import sqlite3
from datetime import UTC, datetime

from blockradar.discord import DiscordDelivery
from blockradar.intelligence import LocalClassifier, classify
from blockradar.models import BUYER_INTENTS, Scan, timestamp
from blockradar.providers import (
    AuthorizedSearchProvider,
    ProviderError,
    RedditProvider,
    ReplayProvider,
)

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, settings, store, client):
        self.settings = settings
        self.store = store
        self.discord = DiscordDelivery(settings, store, client)
        self.providers = {}
        self.reddit_blocker = settings.reddit_blocker()
        self.search_blocker = None
        self.local_model = None
        self.stopping = asyncio.Event()
        self.tasks = []
        self.started = timestamp()
        self.collection_beat = 0.0
        if settings.mock_mode:
            self.providers["mock"] = ReplayProvider(settings.mock_fixture)
        elif not self.reddit_blocker:
            self.providers["reddit"] = RedditProvider(settings, client)
        if settings.search_provider_enabled:
            if "reddit" not in self.providers:
                self.search_blocker = (
                    "Authorized Reddit origin lookup is required for indexed search"
                )
            elif (
                not settings.search_provider_authorized
                or not settings.search_provider_api_key.get_secret_value()
            ):
                self.search_blocker = "Set API credentials and confirm licensed search use"
            else:
                self.providers["search"] = AuthorizedSearchProvider(
                    settings, client, self.providers["reddit"]
                )

    async def start(self):
        await self.cleanup()
        if not self.settings.monitor_enabled:
            self.tasks = [
                asyncio.create_task(
                    self.supervise("retention", self.retention_only),
                    name="blockradar-retention",
                ),
            ]
            return
        if self.settings.classifier_mode == "local":
            try:
                self.local_model = LocalClassifier(self.settings.classifier_model_path)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                logger.warning(
                    "Local classifier could not be loaded. Falling back to deterministic rules."
                )
                await self.store.runtime("classifier_fallback", True)
            else:
                await self.store.runtime("classifier_fallback", False)
        else:
            await self.store.runtime("classifier_fallback", False)
        for provider in self.providers.values():
            await provider.initialize()
        self.tasks = [
            asyncio.create_task(
                self.supervise("heartbeat", self.heartbeat), name="blockradar-heartbeat"
            ),
            asyncio.create_task(
                self.supervise("collection", self.collection), name="blockradar-collection"
            ),
            asyncio.create_task(
                self.supervise("maintenance", self.maintenance), name="blockradar-maintenance"
            ),
            asyncio.create_task(
                self.supervise("notifications", self.deliver), name="blockradar-notifications"
            ),
        ]

    async def stop(self):
        self.stopping.set()
        if self.tasks:
            _, pending = await asyncio.wait(self.tasks, timeout=8)
            for task in pending:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
        for provider in self.providers.values():
            await provider.close()

    async def sleep(self, delay):
        try:
            await asyncio.wait_for(self.stopping.wait(), max(0.01, delay))
        except TimeoutError:
            pass

    async def supervise(self, name, action):
        while not self.stopping.is_set():
            try:
                await action()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                logger.error("Worker loop failed loop=%s type=%s", name, type(error).__name__)
                try:
                    await self.store.runtime(f"worker_error_{name}", timestamp())
                except sqlite3.Error:
                    logger.warning("Worker status could not be persisted loop=%s", name)
                await self.sleep(3)

    async def heartbeat(self):
        while not self.stopping.is_set():
            await self.store.runtime("heartbeat", timestamp())
            await self.sleep(5)

    async def policy(self):
        return await self.store.policy(self.settings.policy())

    async def plan(self, policy):
        if "mock" in self.providers:
            return [("mock", Scan(key="mock:replay", interval=3, rapid_replay=True))]
        if "reddit" not in self.providers:
            return []
        communities = [
            item for item in await self.store.communities() if item.enabled and item.live_approved
        ]
        reddit = self.providers["reddit"]
        reddit.approved_communities = {item.name.lower() for item in communities}
        scans = [
            (
                "reddit",
                Scan(
                    key=f"reddit:r/{item.name.lower()}",
                    community=item.name,
                    interval=item.interval_seconds or getattr(policy, f"{item.priority}_interval"),
                    minimum_score=item.minimum_score,
                    keywords=item.keywords,
                ),
            )
            for item in communities
        ]
        global_queries = list(
            dict.fromkeys(
                [
                    *policy.search_queries,
                    *(
                        f'Minecraft "{item.replace(chr(34), "")}"'
                        for item in policy.discovery_keywords
                    ),
                ]
            )
        )
        for name, enabled in (
            ("reddit", self.settings.reddit_broad_search),
            ("search", "search" in self.providers),
        ):
            if enabled and communities:
                for query in global_queries:
                    key = hashlib.sha256(query.casefold().encode()).hexdigest()[:20]
                    scans.append(
                        (
                            name,
                            Scan(
                                key=f"{name}:search:{key}",
                                query=query,
                                interval=policy.search_interval,
                            ),
                        )
                    )
        return scans

    async def collection(self):
        while not self.stopping.is_set():
            await self.scan_tick()
            await self.sleep(self.settings.scheduler_tick_seconds)

    async def scan_tick(self):
        await self.mark_collection()
        policy = await self.policy()
        plan = await self.plan(policy)
        schedules = await self.store.schedules()
        providers = await self.store.providers()
        now = timestamp()
        ready = [
            (name, scan, schedules.get(scan.key, {}), providers.get(name, {}))
            for name, scan in plan
            if schedules.get(scan.key, {}).get("due", 0) <= now
            and providers.get(name, {}).get("blocked_until", 0) <= now
        ]
        ready.sort(key=lambda row: (row[2].get("due", 0), row[1].interval))

        async def execute(name, scan, schedule, state):
            return await self.scan(self.providers[name], scan, schedule, state, policy)

        batch = ready[: self.settings.max_concurrent_requests]
        if batch:
            async with asyncio.TaskGroup() as group:
                for row in batch:
                    group.create_task(execute(*row))
        await self.mark_collection()
        return len(batch)

    async def mark_collection(self):
        now = timestamp()
        if now - self.collection_beat >= 10:
            await self.store.runtime("collection_heartbeat", now)
            self.collection_beat = now

    async def scan(self, provider, scan, schedule, state, policy):
        now = timestamp()
        window = schedule.get("window_start")
        if window is None:
            last_success = schedule.get("success")
            overlap = self.settings.overlap_minutes * 60
            if provider.name == "search":
                overlap = max(overlap, policy.max_post_age_hours * 3600)
            window = max(
                now - policy.max_post_age_hours * 3600,
                last_success - overlap
                if last_success
                else now - self.settings.initial_scan_hours * 3600,
            )
        cursor, checkpoint = schedule.get("resume_cursor"), schedule.get("checkpoint")
        cold = not schedule.get("initialized") and not self.settings.bootstrap_alerts
        scanned = qualified = hot = malformed = 0
        try:
            used_cursors = set()
            for _ in range(self.settings.max_pages):
                await self.mark_collection()
                used_cursors.add(cursor)
                page = await provider.fetch(scan, window, cursor, checkpoint)
                malformed += page.malformed
                scanned += len(page.posts)
                if page.deleted:
                    await self.store.delete(page.deleted, policy.max_post_age_hours * 3600)
                for post in page.posts:
                    if post.published < window or post.published > now + 300:
                        continue
                    if post.source == "reddit" and scan.query:
                        reddit = self.providers["reddit"]
                        if post.community.lower() not in reddit.approved_communities:
                            continue
                        if post.community.lower() not in reddit.verified_communities:
                            await reddit.verify_community(post.community)
                    assessment = classify(post, policy, now, scan.keywords, self.local_model)
                    threshold = max(policy.alert_threshold, scan.minimum_score or 0)
                    can_notify = (
                        not cold
                        and assessment.intent in BUYER_INTENTS
                        and assessment.score >= threshold
                        and self.discord.allowed(post.source)
                    )
                    inserted, is_hot = await self.store.ingest(
                        post,
                        assessment,
                        notify=can_notify,
                        age_limit=policy.max_post_age_hours * 3600,
                        threshold=policy.potential_threshold,
                        hot_threshold=policy.hot_threshold,
                        provider=provider.name,
                    )
                    qualified += int(inserted)
                    hot += int(is_hot)
                cursor = page.next_cursor
                if not cursor or (
                    provider.name == "reddit"
                    and page.posts
                    and all(post.published < window for post in page.posts)
                ):
                    cursor = None
                    break
                if cursor in used_cursors:
                    raise ProviderError("pagination_loop")
            if not cursor and isinstance(provider, ReplayProvider):
                checkpoint = provider.advance(checkpoint)
        except ProviderError as error:
            count = state.get("consecutive", 0) + 1
            delay = max(error.retry_after, min(900, 2 ** min(count, 10)) + random.uniform(0, 1))
            global_error = error.code not in {
                "endpoint_unavailable",
                "community_access_unverified",
                "invalid_community",
            }
            await self.store.record_scan(
                provider.name,
                scan,
                scanned=scanned,
                qualified=qualified,
                hot=hot,
                malformed=malformed,
                error=error.code,
                delay=delay,
                block_provider=global_error,
            )
            logger.warning(
                "Provider scan deferred provider=%s reason=%s", provider.name, error.code
            )
            return
        await self.store.record_scan(
            provider.name,
            scan,
            scanned=scanned,
            qualified=qualified,
            hot=hot,
            malformed=malformed,
            delay=0 if cursor else scan.interval,
            checkpoint=checkpoint,
            resume_cursor=cursor,
            window=window if cursor else None,
        )
        if scanned or malformed:
            logger.info(
                "Scan complete provider=%s posts=%d qualified=%d malformed=%d",
                provider.name,
                scanned,
                qualified,
                malformed,
            )

    async def deliver(self):
        while not self.stopping.is_set():
            worked = await self.discord.tick(await self.policy())
            if not worked:
                await self.sleep(self.settings.scheduler_tick_seconds)

    async def cleanup(self):
        policy = await self.policy()
        allowed_to_retain = (
            self.settings.reddit_commercial_authorized and self.settings.reddit_enabled
        )
        await self.store.cleanup(
            policy.retention_hours,
            self.settings.reddit_retention_cap_hours,
            allowed_to_retain,
            self.settings.reddit_aggregates_authorized,
        )

    async def retention_only(self):
        while not self.stopping.is_set():
            await self.sleep(self.settings.deletion_interval_seconds)
            if not self.stopping.is_set():
                await self.cleanup()

    async def maintenance(self):
        while not self.stopping.is_set():
            policy = await self.policy()
            reddit = self.providers.get("reddit")
            if reddit:
                try:
                    ids = await self.store.recent_ids("reddit")
                    for offset in range(0, len(ids), 50):
                        removed = await reddit.check_deleted(ids[offset : offset + 50])
                        await self.store.delete(removed, max(policy.max_post_age_hours, 48) * 3600)
                    await self.store.runtime("deletion_sync", {"time": timestamp(), "error": None})
                except ProviderError as error:
                    await self.store.runtime(
                        "deletion_sync", {"time": timestamp(), "error": error.code}
                    )
                    logger.warning("Reddit deletion sync unavailable reason=%s", error.code)
            await self.cleanup()
            await self.notification_summary(policy)
            await self.sleep(self.settings.deletion_interval_seconds)

    async def notification_summary(self, policy):
        if not self.settings.discord_notifications_enabled:
            return
        source = "mock" if self.settings.mock_mode else "reddit"
        if policy.digest_enabled and self.discord.allowed(source):
            today = datetime.now(UTC).date()
            start = int(timestamp() // 86400) * 86400 - 86400
            totals = await self.store.run(
                lambda db: db.execute(
                    """SELECT coalesce(sum(qualified),0), coalesce(sum(hot),0) FROM scans
                   WHERE completed>=? AND completed<? AND (provider=? OR (?='reddit' AND provider='search'))""",
                    (start, start + 86400, source, source),
                ).fetchone()
            )
            summary = f"Previous UTC day: {totals[0]} qualified commissions, including {totals[1]} hot leads."
            await self.store.runtime("digest_summary", summary)
            if totals[0]:
                await self.store.enqueue(f"digest:{source}:{today}", "digest", source)
        if policy.health_notifications:
            state = await self.store.providers()
            problems = sorted(
                f"{key}: {row['error']}" for key, row in state.items() if row.get("error")
            )
            summary = "\n".join(problems)
            previous = await self.store.runtime("last_health_summary")
            if summary != previous and (summary or previous):
                await self.store.runtime(
                    "health_summary", summary or "Provider errors have cleared."
                )
                await self.store.runtime("last_health_summary", summary)
                await self.store.enqueue(f"health:{int(timestamp())}", "health", source)
