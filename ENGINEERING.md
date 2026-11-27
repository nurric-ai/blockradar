# BlockRadar engineering report

## Delivery status

The synthetic collection → classification → persisted lead → Discord receipt path is working. The CLI demo emitted exactly one confirmed **[MOCK] HOT COMMISSION · 95/100** alert for a BedWars map with a 120–180 EUR budget and 200 × 200 dimensions. The automated dashboard test observed a replayed commission, recorded its simulated Discord receipt, filtered it in the inbox, and changed its review status.

- Collection uses bounded asyncio tasks, a persistent scan schedule, provider-specific request budgets, OAuth renewal, paginated catch-up, overlapping windows, and outage backoff. The replay fixture exercises new and delayed content, duplicates, cross-posts, rate limiting, bad rows, outages, and deletions.
- Classification produces 13 intent labels and scoring reasons. The dashboard shows extracted requirements, editable lead status, provider health, communities, settings, and analytics. Sign-in uses scrypt password hashes, expiring and revocable sessions, CSRF protection, login throttling, and restrictive browser headers.
- SQLite uses WAL, schema migrations, transactional collection and outbox writes, backup and restore commands, and retention cleanup. The Discord outbox handles confirmed delivery, safe retries, rate limits, ambiguous receipts, and deletion requests.

## Verification

| Check | Result |
|---|---:|
| Python | 3.12.13 on Windows |
| Pytest | 23 passed |
| Ruff lint and format | Passed |
| Native Uvicorn smoke test | Localhost readiness and sign-in passed |
| Demo | One confirmed simulated Discord alert |
| Docker Compose YAML and Space metadata | Parsed successfully |
| Python 3.12 Linux ARM64 wheels | All 24 pinned runtime dependencies downloaded |

The test suite covers restart persistence, duplicate alert suppression, concurrent ingestion, OAuth credential expiry, upstream failure, HTTP 429, retry and ambiguous webhook delivery, canonical URL and authorization gating, provider deletions, backup recovery, password protection, CSRF, and graceful worker shutdown. The installed Starlette version emitted one test-client compatibility deprecation warning.

A Docker daemon was unavailable on the verification host. Container builds, container restarts, and deployments on Oracle and Hugging Face remain unverified. The restart test reopens the database in a new application instance.

## Measured performance

The [raw benchmark](reports/benchmark.json) reports per-category precision, recall and F1 over 260 labeled synthetic examples, seven persistence-backed deduplication scenarios, and a 24-second worker replay. It ran with the default rule-based classifier and an in-process Discord HTTP transport.

| Metric | Measured result |
|---|---:|
| Intent classification accuracy | 97.7% |
| Immediate alert precision | 100% (36 of 36 emitted) |
| Immediate alert recall | 94.7% (36 of 38 expected) |
| Immediate alert F1 | 97.3% |
| Immediate alert false positives | 0 of 222 negative examples |
| Exact currency and budget bounds | 30 of 30 labeled examples |
| Deduplication | 6 of 7 scenarios |
| Classification latency | 0.659 ms median, 1.256 ms p95 |
| Worker sampled peak RSS | 49.58 MiB |
| Worker CPU, averaged over the replay | 5.99% of one logical core |
| SQLite file size after the replay | 159,744 bytes |

The labeled benchmark uses 26 wording patterns with ten project variations per pattern and is separate from the automated examples. The first run measured 97.3% immediate-alert precision, 94.7% recall, and 20 of 30 budget matches. After reviewing benchmark errors, the rules were adjusted for other-game requests and phrasing such as “our cap is,” and the same fixture was rerun. Final figures describe that synthetic fixture. Live accuracy and long-duration Linux resource consumption still need measurement. One loosely paraphrased duplicate was missed.

## Source layout

| Path | Responsibility |
|---|---|
| `blockradar/providers.py` | Provider contract, replay, Reddit OAuth, indexed search |
| `blockradar/worker.py` | Supervision, scheduling, catch-up, retention and deletion checks |
| `blockradar/intelligence.py` | Relevance, intent, extraction, scoring and duplicate comparison |
| `blockradar/storage.py`, `blockradar/migrations/` | SQLite and atomic outbox persistence |
| `blockradar/discord.py` | Embeds, delivery, retries, and retraction |
| `blockradar/webapp.py`, `blockradar/web/` | Authenticated operations dashboard |
| `tests/`, `scripts/benchmark.py` | Integration tests and synthetic evaluation |
| `Dockerfile`, `docker-compose.yml`, `deploy/` | Single-container deployment |

## Start commands

```powershell
uv sync --python 3.12 --extra dev
uv run python -m blockradar demo
uv run python -m blockradar credentials --init --local-http --generate
uv run python -m blockradar serve
```

The credentials command creates a loopback development `.env` if the file is absent. With `.env` configured, the container entry point is `docker compose up --build -d`. See the [README](README.md) and [Ubuntu deployment guide](deploy/oracle/README.md) for HTTPS, SSH tunnels, backups, and updates.

## External requirements and limitations

- Reddit documents an external commercial Data API approval route. Public pages were available for all ten candidate communities. The operator needs written approval for this use, OAuth credentials, and community-specific verification before the deployment can collect live leads. Use `uv run python -m blockradar preflight-reddit MCbuildersforhire`. The local preflight failed closed with live collection disabled. [Reddit developer FAQ](https://developers.reddit.com/docs/guides/faq)
- Discord delivery with a real private webhook still needs verification. Live content requires permission to send it to that destination. A send whose receipt is lost may have been accepted. The outbox reports it as uncertain and leaves reconciliation to the operator.
- The optional Brave adapter requires license review and authorized Reddit origin lookup. It cannot serve as an independent source if Reddit access is unavailable. Search indexes can lag publication, and global search results are restricted to the approved community list.
- The default classifier uses no model or paid inference API. The optional local model loader requires an operator-supplied licensed asset. Cross-post deduplication becomes less effective after the permitted retention window or when wording changes substantially.
- Always-on monitoring depends on actual host uptime. A sleeping Hugging Face Space cannot meet a continuous monitoring or deletion schedule. A separate dashboard needs a local database or an approved snapshot workflow.
