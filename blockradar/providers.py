import asyncio
import json
import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from pydantic import ValidationError

from blockradar.models import Deletion, Page, Post, Scan, canonical_url, timestamp


class ProviderError(Exception):
    def __init__(self, code: str, retry_after: float = 0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(code)


def retry_seconds(response: httpx.Response, default: float = 60) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return max(1, float(value))
    except ValueError:
        try:
            return max(1, parsedate_to_datetime(value).timestamp() - timestamp())
        except (ValueError, TypeError, OverflowError):
            return default


class Budget:
    def __init__(self, per_minute):
        self.spacing = 60 / per_minute
        self.next_request = 0.0
        self.used_until = 0.0
        self.recent = []
        self.lock = asyncio.Lock()

    async def request(self, client, method, url, **kwargs):
        async with self.lock:
            now = timestamp()
            if now < self.used_until:
                raise ProviderError("rate_limited", self.used_until - now)
            await asyncio.sleep(max(0, self.next_request - now))
            if timestamp() < self.used_until:
                raise ProviderError("rate_limited", self.used_until - timestamp())
            self.next_request = timestamp() + self.spacing
            self.recent = [item for item in self.recent if item > timestamp() - 60]
            self.recent.append(timestamp())
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.RequestError:
            raise ProviderError("network_error") from None
        if response.status_code == 429:
            self.used_until = max(self.used_until, timestamp() + retry_seconds(response))
            raise ProviderError("rate_limited", self.used_until - timestamp())
        try:
            remaining = float(response.headers.get("X-Ratelimit-Remaining", "1"))
            reset = float(response.headers.get("X-Ratelimit-Reset", "0"))
            if remaining < 1 and 0 < reset < 86400:
                self.used_until = max(self.used_until, timestamp() + reset)
        except ValueError:
            pass
        return response

    def utilization(self):
        return round(100 * self.spacing * sum(t > timestamp() - 60 for t in self.recent) / 60, 1)


class Provider(ABC):
    name: str
    capabilities: frozenset[str] = frozenset()

    async def initialize(self):
        return None

    async def authenticate(self):
        return None

    @abstractmethod
    async def fetch(self, scan: Scan, since: float, cursor: str | None, checkpoint: str | None):
        raise NotImplementedError

    async def check_deleted(self, post_ids: list[str]):
        if post_ids:
            raise ProviderError("deletion_lookup_unavailable")
        return []

    def health(self):
        budget = getattr(self, "budget", None)
        return {
            "capabilities": sorted(self.capabilities),
            "request_budget_utilization": budget.utilization() if budget else None,
        }

    async def close(self):
        return None


class ReplayProvider(Provider):
    name = "mock"
    capabilities = frozenset({"recent", "search", "pagination", "deletions", "replay"})

    def __init__(self, fixture):
        self.fixture = fixture

    async def initialize(self):
        try:
            self.events = json.loads(self.fixture.read_text(encoding="utf-8"))["events"]
            if not isinstance(self.events, list) or not self.events:
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise ValueError("MOCK_FIXTURE must contain a nonempty events array") from None

    async def fetch(self, scan, since, cursor, checkpoint):
        index = int(checkpoint or 0)
        if index >= len(self.events):
            return Page()
        event = self.events[index]
        # Scenario failures are simulated once per process and retried by the same scheduler.
        failed = getattr(self, "failed", set())
        if event.get("error") and index not in failed:
            self.failed = failed | {index}
            raise ProviderError(event["error"], event.get("retry_after", 0))
        pages = event.get("pages", [event])
        position = int(cursor or 0)
        payload = pages[position]
        posts = []
        malformed = 0
        for row in payload.get("posts", []):
            try:
                posts.append(
                    Post(
                        source=self.name,
                        post_id=row["id"],
                        community=row["community"],
                        title=row["title"],
                        text=row.get("text", ""),
                        published=timestamp() - row.get("age_seconds", 30),
                        url=f"https://example.invalid/mock/{row['id']}",
                        parent_id=row.get("parent_id"),
                    )
                )
            except (KeyError, TypeError, ValidationError):
                malformed += 1
        deleted = [Deletion(source=self.name, post_id=key) for key in payload.get("deleted", [])]
        return Page(
            posts=posts,
            deleted=deleted,
            malformed=malformed,
            next_cursor=str(position + 1) if position + 1 < len(pages) else None,
        )

    def advance(self, checkpoint):
        return str(min(int(checkpoint or 0) + 1, len(self.events)))


def json_response(response):
    if response.status_code >= 500:
        raise ProviderError("upstream_unavailable")
    if response.status_code in (401, 403):
        raise ProviderError("credentials_rejected", 300)
    if response.status_code in (404, 410):
        raise ProviderError("endpoint_unavailable", 900)
    if response.status_code != 200:
        raise ProviderError(f"http_{response.status_code}")
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        return data
    except ValueError:
        raise ProviderError("malformed_response") from None


class RedditProvider(Provider):
    name = "reddit"
    capabilities = frozenset({"oauth", "recent", "search", "pagination", "deletions"})
    api = "https://oauth.reddit.com"

    def __init__(self, settings, client):
        self.settings = settings
        self.client = client
        self.budget = Budget(settings.reddit_requests_per_minute)
        self.headers = {"User-Agent": settings.reddit_user_agent}
        self.token = ""
        self.expires = 0.0
        self.token_lock = asyncio.Lock()
        self.approved_communities = set()
        self.verified_communities = set()

    async def authenticate(self):
        async with self.token_lock:
            if self.token and self.expires > timestamp():
                return self.token
            refresh = self.settings.reddit_refresh_token.get_secret_value()
            data = (
                {"grant_type": "refresh_token", "refresh_token": refresh}
                if refresh
                else {"grant_type": "client_credentials"}
            )
            response = await self.budget.request(
                self.client,
                "POST",
                "https://www.reddit.com/api/v1/access_token",
                auth=(
                    self.settings.reddit_client_id.get_secret_value(),
                    self.settings.reddit_client_secret.get_secret_value(),
                ),
                data=data,
                headers=self.headers,
            )
            payload = json_response(response)
            token = payload.get("access_token")
            expires = payload.get("expires_in")
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.~-]+", token):
                raise ProviderError("oauth_grant_rejected", 300)
            if not isinstance(expires, (float, int)) or not 0 < expires <= 86400 * 7:
                raise ProviderError("malformed_oauth_response")
            self.token, self.expires = token, timestamp() + max(1, expires - 30)
            return token

    async def get(self, path, params=None):
        token = await self.authenticate()
        response = await self._get(path, token, params)
        if response.status_code == 401:
            if self.token == token:
                self.expires = 0
            response = await self._get(path, await self.authenticate(), params)
        return json_response(response)

    async def _get(self, path, token, params):
        return await self.budget.request(
            self.client,
            "GET",
            self.api + path,
            params=params,
            headers={**self.headers, "Authorization": f"Bearer {token}"},
        )

    async def verify_community(self, name):
        about = await self.get(f"/r/{name}/about", {"raw_json": 1})
        rules = await self.get(f"/r/{name}/about/rules", {"raw_json": 1})
        data = about.get("data")
        if (
            not isinstance(data, dict)
            or str(data.get("display_name", "")).lower() != name.lower()
            or data.get("subreddit_type") not in {"public", "restricted"}
            or not isinstance(rules.get("rules"), list)
        ):
            raise ProviderError("community_access_unverified", 900)
        self.verified_communities.add(name.lower())

    async def fetch(self, scan, since, cursor, checkpoint):
        params = {"limit": 50, "raw_json": 1}
        if cursor:
            params["after"] = cursor
        if scan.query:
            params.update(
                q=scan.query,
                sort="new",
                t="day" if since > timestamp() - 86400 else "week",
                type="link",
            )
            path = "/search"
        else:
            name = scan.community
            if name is None or not re.fullmatch(r"[A-Za-z0-9_]{2,21}", name):
                raise ProviderError("invalid_community")
            if name.lower() not in self.verified_communities:
                await self.verify_community(name)
            path = f"/r/{name}/new"
        page = self.parse_listing(await self.get(path, params))
        if scan.query:
            page.posts = [
                post for post in page.posts if post.community.lower() in self.approved_communities
            ]
        return page

    def parse_listing(self, payload):
        data = payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("children"), list):
            raise ProviderError("malformed_listing")
        cursor = data.get("after")
        if cursor is not None and (
            not isinstance(cursor, str) or not re.fullmatch(r"t3_[A-Za-z0-9]+", cursor)
        ):
            raise ProviderError("malformed_listing_cursor")
        page = Page(next_cursor=cursor)
        for child in data["children"]:
            if not isinstance(child, dict) or child.get("kind") != "t3":
                page.malformed += 1
                continue
            row = child.get("data")
            if not isinstance(row, dict):
                page.malformed += 1
                continue
            try:
                item_id = row["id"]
                if not isinstance(item_id, str) or not re.fullmatch(r"[A-Za-z0-9]+", item_id):
                    raise ValueError
                if (
                    row.get("removed_by_category")
                    or row.get("removed")
                    or row.get("author") == "[deleted]"
                    or row.get("selftext") in ("[removed]", "[deleted]")
                ):
                    page.deleted.append(Deletion(source=self.name, post_id=item_id))
                    continue
                if row.get("over_18") or row.get("quarantine"):
                    continue
                parent = row.get("crosspost_parent")
                page.posts.append(
                    Post(
                        source=self.name,
                        post_id=item_id,
                        community=row["subreddit"],
                        title=row["title"],
                        text=row.get("selftext", "")[:12000],
                        url=f"https://www.reddit.com/comments/{item_id}/",
                        published=row["created_utc"],
                        parent_id=parent.removeprefix("t3_") if isinstance(parent, str) else None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                page.malformed += 1
        if data["children"] and page.malformed == len(data["children"]):
            raise ProviderError("malformed_listing_rows")
        return page

    async def lookup(self, post_ids):
        if not post_ids:
            return Page()
        if len(post_ids) > 50 or any(not re.fullmatch(r"[a-zA-Z0-9]+", k) for k in post_ids):
            raise ProviderError("invalid_post_lookup")
        page = self.parse_listing(
            await self.get(
                "/api/info",
                {"id": ",".join(f"t3_{key}" for key in post_ids), "raw_json": 1},
            )
        )
        if page.malformed or page.next_cursor:
            raise ProviderError("incomplete_post_lookup")
        return page

    async def check_deleted(self, post_ids):
        page = await self.lookup(post_ids)
        visible = {post.post_id for post in page.posts}
        return [Deletion(source=self.name, post_id=key) for key in post_ids if key not in visible]


class AuthorizedSearchProvider(Provider):
    """Search-index locator. Post text and timestamps come exclusively from approved Reddit OAuth."""

    name = "search"
    capabilities = frozenset({"search", "pagination", "index-delayed", "origin-deletions"})

    def __init__(self, settings, client, reddit):
        self.key = settings.search_provider_api_key.get_secret_value()
        self.budget = Budget(settings.search_requests_per_minute)
        self.client = client
        self.reddit = reddit

    async def fetch(self, scan, since, cursor, checkpoint):
        if not scan.query:
            raise ProviderError("search_query_required")
        start = datetime.fromtimestamp(since, UTC).date()
        end = datetime.now(UTC).date()
        offset = int(cursor or 0)
        payload = json_response(
            await self.budget.request(
                self.client,
                "GET",
                "https://api.search.brave.com/res/v1/web/search",
                params={
                    "q": f"site:reddit.com {scan.query}",
                    "count": 20,
                    "offset": offset,
                    "freshness": f"{start}to{end}",
                    "result_filter": "web",
                },
                headers={"X-Subscription-Token": self.key, "Accept": "application/json"},
            )
        )
        web = payload.get("web") or {}
        if not isinstance(web, dict) or not isinstance(web.get("results", []), list):
            raise ProviderError("malformed_search_results")
        ids = set()
        for result in web.get("results", []):
            value = result.get("url") if isinstance(result, dict) else None
            if not isinstance(value, str):
                continue
            try:
                url = canonical_url(value)
            except ValueError:
                continue
            if url.startswith("https://www.reddit.com/comments/"):
                ids.add(url.rstrip("/").rsplit("/", 1)[-1])
        page = await self.reddit.lookup(sorted(ids))
        page.posts = [
            post
            for post in page.posts
            if post.community.lower() in self.reddit.approved_communities
        ]
        query = payload.get("query")
        if isinstance(query, dict) and query.get("more_results_available") and offset < 9:
            page.next_cursor = str(offset + 1)
        return page
