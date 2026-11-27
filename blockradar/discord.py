import logging
import re
from datetime import UTC, datetime

import httpx

from blockradar.models import timestamp
from blockradar.providers import retry_seconds

logger = logging.getLogger(__name__)
NO_MENTIONS = {"parse": [], "users": [], "roles": [], "replied_user": False}


def markdown(value):
    return re.sub(r"([\\\[\]_*~\x60|<>])", r"\\\1", str(value))


def relative_age(published, now=None):
    seconds = max(0, int((now or timestamp()) - published))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def show_budget(details):
    low, high, currency = (details.get(key) for key in ("budget_min", "budget_max", "currency"))
    if not currency or (low is None and high is None):
        return "Negotiable" if details.get("negotiable") else "Not specified"
    if low == high:
        amount = f"{low:,.2f}".rstrip("0").rstrip(".") if low % 1 else f"{low:,.0f}"
    elif low is None:
        amount = f"Up to {high:,g}"
    elif high is None:
        amount = f"From {low:,g}"
    else:
        amount = f"{low:,g}–{high:,g}"
    label = f"{amount} {currency}" if currency != "$" else f"{amount} $ (currency unspecified)"
    return label + (" · negotiable" if details.get("negotiable") else "")


def build_embed(post, policy):
    details = post["details"]
    mock = post["source"] == "mock"
    hot = post["score"] >= policy.hot_threshold
    tier = "HOT" if hot else "STRONG"
    prefix = "[MOCK] " if mock else ""
    fields = {
        "Source": f"{'Synthetic replay' if mock else 'Reddit'} / r/{post['community']}",
        "Published": f"<t:{int(post['published'])}:f> · {relative_age(post['published'])}",
        "Budget": show_budget(details),
        "Category": details.get("category"),
        "Dimensions": details.get("dimensions"),
        "Payment": details.get("payment"),
        "Urgency": details.get("urgency"),
        "Requirements": details.get("requirements") or post["excerpt"],
        "Reason": post["explanation"],
    }
    embed = {
        "title": f"{prefix}{tier} COMMISSION · {post['score']}/100",
        "description": markdown(post["title"])[:600],
        "color": 0xE28164 if hot else 0x70B7A3,
        "fields": [
            {
                "name": name,
                "value": (value if name == "Published" else markdown(value or "Not specified"))[
                    :1000
                ],
                "inline": name not in {"Requirements", "Reason"},
            }
            for name, value in fields.items()
        ],
        "footer": {
            "text": "BlockRadar · Synthetic data" if mock else "BlockRadar · Operator review"
        },
        "timestamp": datetime.fromtimestamp(post["published"], UTC).isoformat(),
    }
    if not mock:
        embed["url"] = post["url"]
    return {"allowed_mentions": NO_MENTIONS, "embeds": [embed]}


class DiscordDelivery:
    def __init__(self, settings, store, client):
        self.settings = settings
        self.store = store
        self.client = client
        self.url = settings.discord_webhook_url.get_secret_value()
        self.webhook_id = self.url.split("/")[-2] if self.url else None

    def allowed(self, source):
        if not self.settings.discord_notifications_enabled:
            return False
        if source == "mock":
            return self.settings.discord_allow_mock
        return self.settings.reddit_discord_authorized

    async def content(self, job, policy):
        if job["kind"] == "lead":
            post = await self.store.post(job["source_post"])
            if not post or not self.allowed(post["source"]):
                return None
            if timestamp() - post["published"] > policy.max_post_age_hours * 3600:
                return None
            return build_embed(post, policy)
        if job["kind"] == "test":
            return {
                "allowed_mentions": NO_MENTIONS,
                "embeds": [
                    {
                        "title": ("[MOCK] " if self.settings.mock_mode else "")
                        + "BlockRadar webhook test",
                        "description": "Delivery from the configured BlockRadar instance is working.",
                        "color": 0x70B7A3,
                    }
                ],
            }
        if job["kind"] == "digest":
            if not self.allowed(job["source"]):
                return None
            summary = await self.store.runtime("digest_summary")
            if not summary:
                return None
            return {
                "allowed_mentions": NO_MENTIONS,
                "embeds": [
                    {
                        "title": ("[MOCK] " if job["source"] == "mock" else "")
                        + "BlockRadar daily digest",
                        "description": summary,
                        "color": 0x70B7A3,
                    }
                ],
            }
        if job["kind"] == "health":
            summary = await self.store.runtime("health_summary")
            if not summary or (self.settings.mock_mode and not self.settings.discord_allow_mock):
                return None
            return {
                "allowed_mentions": NO_MENTIONS,
                "embeds": [
                    {
                        "title": ("[MOCK] " if self.settings.mock_mode else "")
                        + "BlockRadar monitoring status",
                        "description": summary,
                        "color": 0xE28164,
                    }
                ],
            }
        return None

    async def tick(self, policy):
        if not self.url:
            return False
        await self.store.recover_outbox()
        if (await self.store.runtime("discord_blocked_until") or 0) > timestamp():
            return False
        job = await self.store.claim(policy.cooldown_seconds)
        if not job:
            return False
        deleting = job["state"] == "deleting"
        if deleting:
            if job["webhook_id"] != self.webhook_id or not job["message_id"]:
                await self.store.finish(job, "retract_failed", error="webhook_changed")
                return True
            method, url, options = "DELETE", f"{self.url}/messages/{job['message_id']}", {}
        else:
            payload = await self.content(job, policy)
            if not payload or not self.settings.discord_notifications_enabled:
                await self.store.finish(job, "cancelled")
                return True
            method, url, options = "POST", self.url, {"json": payload, "params": {"wait": "true"}}
        try:
            response = await self.client.request(method, url, **options)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            await self.retry(job, "connection_failed")
            return True
        except httpx.RequestError:
            if deleting:
                await self.retry(job, "delete_network_error")
            else:
                await self.store.finish(job, "uncertain", error="delivery_confirmation_lost")
                logger.warning("Discord delivery unconfirmed event=%d", job["id"])
            return True
        code = response.status_code
        if code == 429:
            try:
                delay = max(1, float(response.json()["retry_after"]))
            except (ValueError, KeyError, TypeError):
                delay = retry_seconds(response)
            await self.store.runtime("discord_blocked_until", timestamp() + delay)
            await self.retry(job, "rate_limited", delay)
        elif deleting and code in (200, 204, 404):
            await self.store.finish(job, "retracted")
        elif code >= 500:
            if deleting:
                await self.retry(job, "upstream_unavailable")
            else:
                await self.store.finish(job, "uncertain", error=f"upstream_http_{code}")
        elif 200 <= code < 300:
            try:
                message_id = response.json()["id"]
                if not isinstance(message_id, str) or not re.fullmatch(r"\d{15,24}", message_id):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                await self.store.finish(job, "uncertain", error="invalid_delivery_receipt")
            else:
                await self.store.finish(
                    job, "sent", message_id=message_id, webhook_id=self.webhook_id
                )
        else:
            await self.store.finish(
                job, "retract_failed" if deleting else "failed", error=f"http_{code}"
            )
            logger.warning("Discord request rejected event=%d code=%d", job["id"], code)
        return True

    async def retry(self, job, error, delay=None):
        deleting = job["state"] == "deleting"
        if job["attempts"] >= 12 and error != "rate_limited":
            await self.store.finish(job, "retract_failed" if deleting else "failed", error=error)
        else:
            if delay is None:
                delay = min(1800, 2 ** job["attempts"])
            await self.store.finish(
                job, "retract" if deleting else "pending", delay=delay, error=error
            )
