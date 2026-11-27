import argparse
import asyncio
import getpass
import json
import logging
import os
import secrets
import signal
import sqlite3
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx
from pydantic import ValidationError

from blockradar.backup import copy_database
from blockradar.config import Community, Settings
from blockradar.models import Scan, timestamp
from blockradar.providers import ProviderError, RedditProvider
from blockradar.security import password_hash
from blockradar.storage import Store
from blockradar.worker import Worker

EXAMPLE_WEBHOOK = "https://discord.com/api/webhooks/123456789012345678/mock-demo-0000000000000000"


def configure_log(settings):
    handlers = [logging.StreamHandler()]
    if settings.log_path:
        settings.log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(settings.log_path, maxBytes=2_000_000, backupCount=3))
    logging.basicConfig(
        level=settings.log_level,
        handlers=handlers,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # HTTPX's INFO logging includes full URLs, which can contain Discord credentials.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def make_client(settings, **kwargs):
    return httpx.AsyncClient(
        timeout=settings.http_timeout_seconds,
        follow_redirects=False,
        trust_env=False,
        limits=httpx.Limits(
            max_connections=settings.max_concurrent_requests + 3,
            max_keepalive_connections=4,
        ),
        **kwargs,
    )


def write_credentials(args):
    password = (
        secrets.token_urlsafe(20) if args.generate else getpass.getpass("New dashboard password: ")
    )
    if len(password) < 12 or len(password) > 512:
        raise ValueError("Password must contain 12 to 512 characters")
    if not args.generate and password != getpass.getpass("Repeat password: "):
        raise ValueError("Passwords did not match")
    secret = secrets.token_urlsafe(48)
    values = {"APP_SECRET_KEY": secret, "ADMIN_PASSWORD_HASH": password_hash(password)}
    if args.init:
        lines = "\n".join(f"{key}={value}" for key, value in values.items())
        if args.local_http:
            lines = "APP_ENV=development\nSECURE_COOKIES=false\n" + lines
        try:
            fd = os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise ValueError(".env already exists. Omit --init to generate new values.") from None
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(lines + "\n")
        print("Created .env")
    else:
        for key, value in values.items():
            print(f"{key}={value}")
    if args.generate:
        print(f"Dashboard password (record it now): {password}")


async def run_demo():
    deliveries = []

    def fake_discord(request):
        assert request.url.host == "discord.com"
        if request.method == "DELETE":
            return httpx.Response(204)
        deliveries.append(json.loads(request.content))
        return httpx.Response(200, json={"id": f"{len(deliveries):018d}"})

    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(
            _env_file=None,
            database_path=Path(directory) / "demo.db",
            mock_mode=True,
            monitor_enabled=True,
            discord_allow_mock=True,
            discord_notifications_enabled=True,
            discord_webhook_url=EXAMPLE_WEBHOOK,
            bootstrap_alerts=False,
            scheduler_tick_seconds=0.1,
            reddit_enabled=False,
            search_provider_enabled=False,
            classifier_mode="rules",
        )
        store = Store(settings.database_path)
        await store.initialize()
        async with make_client(settings, transport=httpx.MockTransport(fake_discord)) as client:
            worker = Worker(settings, store, client)
            await worker.start()
            try:
                async with asyncio.timeout(15):
                    while not deliveries:
                        await asyncio.sleep(0.1)
            finally:
                await worker.stop()
        result = deliveries[0]["embeds"][0]
        print(
            json.dumps(
                {
                    "transport": "synthetic replay and simulated Discord HTTP receipt",
                    "alerts": len(deliveries),
                    "delivery_state": await store.outbox_counts(),
                    "embed": result,
                },
                indent=2,
                ensure_ascii=True,
            )
        )
        if len(deliveries) != 1 or (await store.outbox_counts()).get("sent") != 1:
            raise RuntimeError("The demo did not produce one confirmed alert")


async def preflight(settings, community):
    if blocker := settings.reddit_blocker():
        raise ValueError(blocker)
    name = Community(name=community).name
    async with make_client(settings) as client:
        provider = RedditProvider(settings, client)
        await provider.authenticate()
        await provider.verify_community(name)
        page = await provider.fetch(
            Scan(key="preflight", community=name), timestamp() - 86400, None, None
        )
        if page.posts:
            await provider.lookup([page.posts[0].post_id])
    print(f"Confirmed OAuth, community access, rules endpoint and recent listing for r/{name}.")
    print(f"First response: {len(page.posts)} visible posts, {page.malformed} malformed rows.")
    print("Preflight did not store or send any source content.")


async def configure_community(settings, args):
    store = Store(settings.database_path)
    await store.initialize()
    if args.action == "list":
        for item in await store.communities():
            print(item.model_dump_json())
    elif args.action == "remove":
        await store.remove_community(Community(name=args.name).name)
    else:
        existing = next(
            (item for item in await store.communities() if item.name.lower() == args.name.lower()),
            None,
        )
        options = existing.model_dump() if existing else {"name": args.name}
        if args.priority:
            options["priority"] = args.priority
        if args.approve:
            options.update(enabled=True, live_approved=True)
        if args.disable:
            options.update(enabled=False, live_approved=False)
        await store.save_community(Community(**options))


async def run_worker(settings):
    store = Store(settings.database_path)
    await store.initialize()
    async with make_client(settings) as client:
        worker = Worker(settings, store, client)
        await worker.start()
        if not settings.monitor_enabled:
            raise ValueError("Set MONITOR_ENABLED=true to run the standalone worker")
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(signum, worker.stopping.set)
            except NotImplementedError:
                pass
        try:
            await worker.stopping.wait()
        finally:
            await worker.stop()


def main():
    parser = argparse.ArgumentParser(prog="blockradar")
    sub = parser.add_subparsers(dest="command", required=True)
    credentials = sub.add_parser("credentials", help="Generate dashboard credentials")
    credentials.add_argument(
        "--init", action="store_true", help="Create .env without overwriting a file"
    )
    credentials.add_argument("--generate", action="store_true", help="Generate a random password")
    credentials.add_argument(
        "--local-http", action="store_true", help="Use development settings for loopback HTTP"
    )
    check = sub.add_parser(
        "preflight-reddit", help="Test approved OAuth and read access without storing posts"
    )
    check.add_argument("community")
    community = sub.add_parser("community", help="Manage the live community allowlist")
    community.add_argument("action", choices=["list", "save", "remove"])
    community.add_argument("name", nargs="?")
    community.add_argument("--priority", choices=["high", "medium", "low"])
    flags = community.add_mutually_exclusive_group()
    flags.add_argument(
        "--approve", action="store_true", help="Confirm approved scope and manual rules review"
    )
    flags.add_argument("--disable", action="store_true")
    sub.add_parser("worker", help="Run the collection worker without a dashboard")
    sub.add_parser("serve", help="Run the dashboard and optional collection worker")
    sub.add_parser(
        "demo", help="Run a full synthetic Discord delivery with no credentials or external traffic"
    )
    backup = sub.add_parser("backup", help="Create an integrity-checked SQLite snapshot")
    backup.add_argument("path", type=Path)
    restore = sub.add_parser("restore", help="Restore a snapshot into a fresh database path")
    restore.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "credentials":
            write_credentials(args)
            return
        if args.command == "demo":
            asyncio.run(run_demo())
            return
        settings = Settings()
        configure_log(settings)
        if args.command == "preflight-reddit":
            asyncio.run(preflight(settings, args.community))
        elif args.command == "community":
            if args.action != "list" and not args.name:
                parser.error("a community name is required")
            asyncio.run(configure_community(settings, args))
        elif args.command == "worker":
            asyncio.run(run_worker(settings))
        elif args.command in {"backup", "restore"}:
            restoring = args.command == "restore"
            source, target = (
                (args.path, settings.database_path)
                if restoring
                else (settings.database_path, args.path)
            )
            output = copy_database(
                source,
                target,
                restore=restoring,
                allow_live=settings.reddit_backup_authorized
                and settings.reddit_commercial_authorized,
            )
            print(f"SQLite {'restored' if restoring else 'snapshot saved'} at {output}")
        elif args.command == "serve":
            import uvicorn

            from blockradar.webapp import create_app

            settings.validate_web()
            uvicorn.run(
                create_app(settings),
                host=settings.app_host,
                port=settings.app_port,
                access_log=False,
                proxy_headers=False,
            )
    except KeyboardInterrupt:
        return
    except (ValidationError, ValueError, ProviderError, OSError, sqlite3.Error) as error:
        print(f"BlockRadar configuration or provider check failed: {error}", file=sys.stderr)
        raise SystemExit(1) from None
