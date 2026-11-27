---
title: BlockRadar
emoji: 🟩
colorFrom: gray
colorTo: green
sdk: docker
app_port: 7860
short_description: Minecraft commission discovery and operator review
---

# BlockRadar

BlockRadar monitors approved sources for Minecraft building commissions, scores buying intent, and sends new qualified leads to an operator-owned Discord webhook. The dashboard supports lead review and status tracking. Replies to prospects are handled manually.

The default mode replays synthetic posts. It requires no API keys, model downloads, or external network access after dependencies are installed. Mock alerts are opt-in and labeled in Discord and the dashboard.

## Run locally on Windows

From a PowerShell terminal in this folder, with [uv](https://docs.astral.sh/uv/getting-started/installation/) installed:

```powershell
uv sync --python 3.12 --extra dev
uv run python -m blockradar demo
uv run python -m blockradar credentials --init --local-http --generate
uv run python -m blockradar serve
```

Open [the local dashboard](http://127.0.0.1:7860/) and use the generated password shown in the terminal. The demo uses a temporary database and a simulated Discord HTTP server. The dashboard uses its own database and starts a fresh replay. To replay again while keeping previous records, use a different `DATABASE_PATH`.

`credentials --init` creates `.env` only when the file is absent. If you copied `.env.example` first, run `credentials --generate` and enter the two generated values there. Development HTTP is intended for loopback and SSH tunnels. Use HTTPS and secure cookies for internet-facing installations.

## Run with Docker

Set `APP_SECRET_KEY` and `ADMIN_PASSWORD_HASH` in `.env` with the credentials command. For a local-only installation, `credentials --init --local-http --generate` sets both and configures HTTP.

```sh
docker compose up --build -d
docker compose ps
docker compose logs -f blockradar
```

The default published address is `127.0.0.1:7860`. Compose retains SQLite data in the `radar-data` volume. Run `docker compose exec blockradar python -m blockradar demo` to exercise the pipeline inside the container with simulated Discord. See the [Oracle and generic Ubuntu guide](deploy/oracle/README.md) and [Hugging Face Docker Spaces guide](deploy/huggingface/README.md).

## Enable authorized live collection

There is a documented path for external Reddit commercial Data API access. Obtain written approval for the intended collection, scoring, retention, and use. An approved application also needs OAuth credentials. The project flag records the operator’s authorization status. BlockRadar cannot verify a written agreement from that flag or from OAuth success. [Reddit developer FAQ](https://developers.reddit.com/docs/guides/faq) · [Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy) · [Data API Terms](https://redditinc.com/policies/data-api-terms)

1. Set `MOCK_MODE=false`, `REDDIT_ENABLED=true`, and `REDDIT_COMMERCIAL_AUTHORIZED=true` in the environment. Set `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, and a descriptive `REDDIT_USER_AGENT`. Supply `REDDIT_REFRESH_TOKEN` if your approved OAuth grant requires it. Use the grant, endpoints, and request limits Reddit authorized for your deployment.
2. Run `uv run python -m blockradar preflight-reddit MCbuildersforhire` or `docker compose run --rm blockradar python -m blockradar preflight-reddit MCbuildersforhire`. Preflight verifies the OAuth grant, reads the community metadata and rules endpoint, and checks the recent listing. When a visible post is available it also checks the lookup endpoint. It prints counts and stores no source text.
3. Review the community rules and confirm each community is within the approved scope. In **Communities**, check approval for the vetted communities or run `uv run python -m blockradar community save MCbuildersforhire --approve`. The equivalent Compose command is `docker compose exec blockradar python -m blockradar community save MCbuildersforhire --approve`. The worker checks the official metadata and rules endpoint before reading a community. Schedule intervals and alert thresholds can be set per community.
4. Set `DISCORD_WEBHOOK_URL` and `DISCORD_NOTIFICATIONS_ENABLED=true` to enable Discord. When the Reddit agreement permits this destination and content, set `REDDIT_DISCORD_AUTHORIZED=true`. Restart the service after environment changes. Use **Settings → Queue webhook test** and confirm **Sent** on the overview. For synthetic alerts to a real Discord webhook, use a private test channel and set `DISCORD_ALLOW_MOCK=true`.

The integration is covered by controlled HTTP tests. A successful customer-specific live preflight and Discord webhook delivery remain unverified. [Reddit Data API guidance](https://support.reddithelp.com/hc/en-us/articles/16160319875092-Reddit-Data-API-Wiki) · [Discord webhook reference](https://docs.discord.com/developers/resources/webhook)

### Candidate communities

All ten public community landing pages were reachable during the documentation review. Page visibility establishes a candidate list. The live verification step checks listing and rules access with the operator’s own grant. All candidates start with live approval off. Priorities reflect topic fit and are configurable.

| Candidate | Initial priority | Reason to review |
|---|---|---|
| [r/MCbuildersforhire](https://www.reddit.com/r/MCbuildersforhire/) | High | Direct building requests and seller advertisements |
| [r/mcstaff](https://www.reddit.com/r/mcstaff/) | High | Server hiring mixed with unpaid recruitment |
| [r/MinecraftServer](https://www.reddit.com/r/MinecraftServer/) | High | Server launches, building requirements, and general server posts |
| [r/Minecraftbuilds](https://www.reddit.com/r/Minecraftbuilds/) | Medium | Building-focused, with substantial showcase traffic |
| [r/Minecraft](https://www.reddit.com/r/Minecraft/) | Low | General Minecraft discussion |
| [r/forhire](https://www.reddit.com/r/forhire/) | Medium | General hiring. Review the community’s hiring and compensation rules |
| [r/hireanartist](https://www.reddit.com/r/hireanartist/) | Low | General creative commissions |
| [r/gamedev](https://www.reddit.com/r/gamedev/) | Low | General development discussion. Verify current hiring rules |
| [r/MinecraftBuddies](https://www.reddit.com/r/MinecraftBuddies/) | Low | Mostly player and collaborator discovery |
| [r/admincraft](https://www.reddit.com/r/admincraft/) | Medium | Server administration and occasional project requirements |

### Search

`REDDIT_BROAD_SEARCH=true` adds global Reddit queries. Results are accepted only from approved communities. Edit the query families under **Settings**.

The optional Brave Web Search adapter uses search results as transient thread locators. Reddit OAuth supplies the text, origin timestamp, community, and deletion check. The index can lag by hours and page dates may reflect changes. The worker uses the source publication timestamp and rescans the full eligible window for indexed search. Enable only if your Brave license and Reddit agreement permit this specific use. The standard Brave terms limit storage and downstream use, so review your agreement before setting `SEARCH_PROVIDER_AUTHORIZED=true`, `SEARCH_PROVIDER_ENABLED=true`, and `SEARCH_PROVIDER_API_KEY`. Brave credentials alone cannot run this collection path. [Brave Web Search API](https://api-dashboard.search.brave.com/api-reference/web/search/get) · [Brave terms](https://api-dashboard.search.brave.com/documentation/resources/terms-of-service)

## Operating behavior

- The default alert window is 24 hours from publication. The initial scan of each stream backfills eligible leads with no alert. Set `BOOTSTRAP_ALERTS=true` only when you want initial alerts. Persistent cursors, overlap, and capped paginated catch-up handle transient failures and restarts. Recovery still depends on upstream visibility and limits.
- The classifier uses context, buyer and seller patterns, payment evidence, project details, and bounded typo matching. The default thresholds are 85 hot, 70 strong, and 50 potential. Scores are weighted evidence. The lead detail shows component contributions and caps. Dollar sign alone is stored as an unspecified dollar currency.
- The SQLite outbox atomically records alert eligibility with the lead. Confirmed Discord deliveries stay deduplicated across process restarts. Connection setup failures and 429s retry. Read or write failures after a request may have reached Discord, and 5xx replies without receipts, move to **Uncertain** for operator review to avoid duplicate sends. Check Discord before acting on an uncertain outcome.
- SQLite stores redacted excerpts and normalized fingerprints for deduplication. It omits Reddit usernames and does not profile people. Reddit records have a 24-hour retention cap by default. Deduplication across different post IDs is limited to retained fingerprints. Live scan history follows the same cap unless `REDDIT_AGGREGATES_AUTHORIZED=true` is permitted by the agreement. The worker checks deleted or removed posts and queues retraction of confirmed Discord messages. If a webhook rotates, Discord refuses deletion, or a send has no receipt, the operator must review and remove that message manually when required. Keep the worker running to enforce expiry and provider deletion checks. Restrict backups to their approved scope.
- `GET /health` reports process/database availability. `GET /ready` reports worker and provider readiness or dashboard-only mode. Sign in for `/api/status` and `/api/metrics`. A healthy web process can have an unavailable monitoring worker.
- `MONITOR_ENABLED=false` runs the dashboard alone. Use a local worker or a point-in-time snapshot when compatible with your data agreement. Work from different hosts requires a deliberate transport or snapshot workflow. SQLite WAL expects a local filesystem.
- The optional local scorer accepts a licensed sparse model JSON with numeric `bias` and a `weights` dictionary from lowercased tokens to numeric coefficients. Set `CLASSIFIER_MODE=local` and `CLASSIFIER_MODEL_PATH`. It can promote uncertain classification to manual review and falls back to deterministic rules if the file is missing or invalid. The evaluated default uses no model. No external inference is configured.

## Development and verification

```sh
uv sync --python 3.12 --extra dev
uv run ruff check blockradar tests scripts
uv run ruff format --check blockradar tests scripts
uv run pytest -q
uv run python -m blockradar demo
uv run python scripts/benchmark.py --output benchmark.json
```

See the [engineering report](ENGINEERING.md) for measurements and deployment verification limits.
