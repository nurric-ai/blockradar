import re
import time
from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field, field_validator

REDDIT_HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com", "np.reddit.com"}
REDDIT_PATH = re.compile(r"/(?:r/[A-Za-z0-9_]{2,21}/)?comments/([a-z0-9]+)(?:/.*)?/?$", re.I)
WEBHOOK_PATH = re.compile(r"/api(?:/v10)?/webhooks/[0-9]{15,24}/[A-Za-z0-9_.-]{20,200}")


def timestamp():
    return time.time()


def canonical_url(value: str) -> str:
    if re.search(r"[\x00-\x20\x7f\\]", value):
        raise ValueError("Unsafe post URL")
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.netloc.lower() not in REDDIT_HOSTS | {"example.invalid"}:
        raise ValueError("Unsupported post URL")
    if parts.hostname in REDDIT_HOSTS:
        match = REDDIT_PATH.fullmatch(parts.path)
        if not match:
            raise ValueError("Expected a Reddit thread URL")
        return f"https://www.reddit.com/comments/{match[1].lower()}/"
    if not parts.path.startswith("/mock/"):
        raise ValueError("Expected a fixture URL")
    return urlunsplit(("https", "example.invalid", parts.path.rstrip("/"), "", ""))


def valid_webhook(value: str) -> bool:
    try:
        parts = urlsplit(value)
        return (
            parts.scheme == "https"
            and parts.netloc == "discord.com"
            and WEBHOOK_PATH.fullmatch(parts.path) is not None
            and not parts.query
            and not parts.fragment
            and not re.search(r"[\x00-\x20\x7f\\]", value)
        )
    except ValueError:
        return False


class Intent(StrEnum):
    EXPLICIT = "EXPLICIT_PAID_COMMISSION"
    LIKELY = "LIKELY_PAID_COMMISSION"
    POSSIBLE = "POSSIBLE_CUSTOMER"
    TEAM = "BUILD_TEAM_RECRUITMENT"
    UNPAID = "UNPAID_RECRUITMENT"
    SELLER = "SELLER_ADVERTISEMENT"
    PORTFOLIO = "PORTFOLIO_SHOWCASE"
    DISCUSSION = "GENERAL_DISCUSSION"
    TUTORIAL = "TUTORIAL_REQUEST"
    DOWNLOAD = "DOWNLOAD_REQUEST"
    FULFILLED = "EXISTING_COMMISSION_FULFILLED"
    IRRELEVANT = "IRRELEVANT"
    UNCERTAIN = "UNCERTAIN"


BUYER_INTENTS = {Intent.EXPLICIT, Intent.LIKELY, Intent.POSSIBLE}
LEAD_STATUSES = (
    "New",
    "Reviewed",
    "Interested",
    "Contacted",
    "Negotiating",
    "Won",
    "Lost",
    "Ignored",
)


class Post(BaseModel):
    source: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,23}$")
    post_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    url: str = Field(max_length=800)
    community: str = Field(pattern=r"^[A-Za-z0-9_]{2,21}$")
    title: str = Field(min_length=1, max_length=300)
    text: str = Field("", max_length=12000)
    published: float = Field(gt=0, allow_inf_nan=False)
    parent_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,80}$")

    @field_validator("url")
    @classmethod
    def normalize_url(cls, value):
        return canonical_url(value)


class Deletion(BaseModel):
    source: str
    post_id: str


class Page(BaseModel):
    posts: list[Post] = []
    deleted: list[Deletion] = []
    next_cursor: str | None = None
    malformed: int = 0


class Scan(BaseModel):
    key: str
    community: str | None = None
    query: str | None = None
    interval: int = 120
    minimum_score: int | None = None
    keywords: list[str] = []
    rapid_replay: bool = False


class Details(BaseModel):
    category: str = "Other"
    payment: str = "Not specified"
    budget_min: float | None = None
    budget_max: float | None = None
    currency: str | None = None
    negotiable: bool = False
    edition: str | None = None
    version: str | None = None
    dimensions: str | None = None
    theme: str | None = None
    biome: str | None = None
    quantity: int | None = None
    deadline: str | None = None
    urgency: str | None = None
    deliverable: str | None = None
    requirements: str | None = None
    inferred: list[str] = []
    score_points: dict[str, float] = {}
    score_capped: bool = False


class Assessment(BaseModel):
    intent: Intent
    score: int
    explanation: str
    details: Details
