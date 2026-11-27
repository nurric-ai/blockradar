import argparse
import asyncio
import json
import statistics
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx
import psutil

from blockradar.cli import EXAMPLE_WEBHOOK, make_client
from blockradar.config import Policy, Settings
from blockradar.intelligence import classify
from blockradar.models import BUYER_INTENTS, Intent, Post, timestamp
from blockradar.storage import Store
from blockradar.worker import Worker

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/held_out.jsonl"


def make_post(key, title, body, community="mcstaff", hours=0.1, parent=None):
    return Post(
        source="mock",
        post_id=key,
        url=f"https://example.invalid/mock/{key}",
        community=community,
        title=title,
        text=body,
        published=timestamp() - hours * 3600,
        parent_id=parent,
    )


def metrics(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0
    r = tp / (tp + fn) if tp + fn else 0
    return dict(
        precision=round(p, 3),
        recall=round(r, 3),
        f1=round(2 * p * r / (p + r), 3) if p + r else 0,
        support=tp + fn,
    )


def classification():
    rows = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line]
    outcomes = Counter()
    alerts = Counter()
    budgets = [0, 0]
    durations = []
    policy = Policy()
    for row in rows:
        post = make_post(row["id"], row["title"], row["text"], row["community"], row["ageHours"])
        start = time.perf_counter_ns()
        result = classify(post, policy, timestamp())
        durations.append((time.perf_counter_ns() - start) / 1e6)
        outcomes[row["intent"], result.intent.value] += 1
        send = result.intent in BUYER_INTENTS and result.score >= 70 and row["ageHours"] < 24
        alerts[row["alert"], send] += 1
        if "budget" in row:
            details = result.details
            budgets[0] += [details.budget_min, details.budget_max, details.currency] == row[
                "budget"
            ]
            budgets[1] += 1
    grouped = {}
    for label in sorted(item.value for item in Intent):
        grouped[label] = metrics(
            outcomes[label, label],
            sum(n for (expected, actual), n in outcomes.items() if actual == label != expected),
            sum(n for (expected, actual), n in outcomes.items() if expected == label != actual),
        )
    alert_result = metrics(alerts[True, True], alerts[False, True], alerts[True, False])
    alert_result["false_positive_rate"] = round(
        alerts[False, True] / (alerts[False, False] + alerts[False, True]),
        4,
    )
    return dict(
        examples=len(rows),
        alerts=alert_result,
        categories=grouped,
        accuracy=round(sum(n for (a, b), n in outcomes.items() if a == b) / len(rows), 3),
        budgets=dict(correct=budgets[0], total=budgets[1]),
        latency_ms=dict(
            median=round(statistics.median(durations), 3),
            p95=round(statistics.quantiles(durations, n=100)[94], 3),
        ),
    )


async def dedup():
    title = "Looking for a Minecraft builder for our harbor spawn"
    body = "We will pay USD 160 for a 120x160 harbor spawn with winding paths, docks, spruce stalls, a small gate and shops."
    cases = [
        ("same ID", "first", title, body, None, True),
        ("exact repost", "second", title, body, None, True),
        ("explicit crosspost", "second", "Minecraft harbor spawn project", body, "first", True),
        (
            "near match",
            "second",
            title.replace("our", "a"),
            body.replace("small", "little"),
            None,
            True,
        ),
        ("different budget", "second", title, body.replace("160 for", "460 for"), None, False),
        (
            "different project",
            "second",
            "Hiring to build a Minecraft castle",
            "My budget is GBP 550 for 400x400 castle and surrounding fields.",
            None,
            False,
        ),
        (
            "loose paraphrase",
            "second",
            "Need help with the Minecraft harbor commission",
            "Budget is $160. Need a Minecraft port spawn with markets and wooden docks, 120x160.",
            None,
            True,
        ),
    ]
    outcomes = {}
    with tempfile.TemporaryDirectory() as directory:
        for label, key, variant, second, parent, expected in cases:
            store = Store(Path(directory) / f"{len(outcomes)}.db")
            await store.initialize()
            for post in (
                make_post("first", title, body),
                make_post(key, variant, second, parent=parent),
            ):
                await store.ingest(
                    post,
                    classify(post, Policy(), timestamp()),
                    notify=False,
                    age_limit=86400,
                    threshold=50,
                    hot_threshold=85,
                )
            count = await store.run(
                lambda db: db.execute("SELECT count(*) FROM leads").fetchone()[0]
            )
            posts = await store.recent_ids("mock")
            if set(posts) != {"first", key}:
                raise RuntimeError(f"Benchmark pair was filtered before deduplication: {label}")
            outcomes[label] = dict(expected=expected, detected=count == 1)
    return dict(
        correct=sum(row["expected"] == row["detected"] for row in outcomes.values()),
        total=len(outcomes),
        cases=outcomes,
    )


async def worker_resources(seconds):
    proc = psutil.Process()
    peak = proc.memory_info().rss
    cpu = sum(proc.cpu_times()[:2])
    start = time.perf_counter()
    messages = 0

    def simulated(request):
        nonlocal messages
        messages += 1
        return httpx.Response(200, json={"id": f"{messages:018d}"})

    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(
            _env_file=None,
            app_env="test",
            database_path=Path(directory) / "workload.db",
            mock_mode=True,
            monitor_enabled=True,
            discord_allow_mock=True,
            discord_notifications_enabled=True,
            discord_webhook_url=EXAMPLE_WEBHOOK,
            scheduler_tick_seconds=1,
            classifier_mode="rules",
        )
        store = Store(settings.database_path)
        await store.initialize()
        async with make_client(settings, transport=httpx.MockTransport(simulated)) as client:
            worker = Worker(settings, store, client)
            await worker.start()
            try:
                while time.perf_counter() - start < seconds:
                    peak = max(peak, proc.memory_info().rss)
                    await asyncio.sleep(0.05)
            finally:
                await worker.stop()
        elapsed = time.perf_counter() - start
        return dict(
            seconds=round(elapsed, 2),
            peak_sampled_rss_mib=round(peak / 1048576, 2),
            cpu_percent_one_core=round(100 * (sum(proc.cpu_times()[:2]) - cpu) / elapsed, 2),
            database_bytes=sum(path.stat().st_size for path in Path(directory).iterdir()),
            simulated_discord_requests=messages,
        )


async def run(seconds):
    import platform

    return dict(
        platform=platform.system(),
        python=platform.python_version(),
        classification=classification(),
        deduplication=await dedup(),
        worker=await worker_resources(seconds),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=24)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    result = json.dumps(asyncio.run(run(args.seconds)), indent=2)
    if args.output:
        args.output.write_text(result + "\n", encoding="utf-8")
    print(result)
