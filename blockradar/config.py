from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Score = Annotated[int, Field(ge=0, le=100)]
Interval = Annotated[int, Field(ge=1, le=86400)]
CommunityName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{2,21}$")]
Keywords = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=100)]], Field(max_length=60)
]

CANDIDATES = (
    ("MCbuildersforhire", "high"),
    ("mcstaff", "high"),
    ("MinecraftServer", "high"),
    ("Minecraftbuilds", "medium"),
    ("Minecraft", "low"),
    ("forhire", "medium"),
    ("hireanartist", "low"),
    ("gamedev", "low"),
    ("MinecraftBuddies", "low"),
    ("admincraft", "medium"),
)
QUERY_FAMILIES = [
    'Minecraft ("looking for a builder" OR "builder wanted" OR "hire a builder" OR "build team")',
    'Minecraft ("custom spawn" OR "server hub" OR "custom lobby" OR "schematic")',
    'Minecraft ("build commission" OR "paid builder" OR "commission a map")',
    'Minecraft ("BedWars map" OR "custom PvP arena" OR "terrain builder" OR "adventure map")',
    'Minecraft ("need a spawn" OR "need someone to build" OR "where can I buy")',
]


class Weights(BaseModel):
    relevance: Score = 25
    buyer: Score = 30
    payment: Score = 20
    requirements: Score = 10
    freshness: Score = 10
    urgency: Score = 5

    @model_validator(mode="after")
    def total(self):
        if sum(self.model_dump().values()) != 100:
            raise ValueError("Scoring weights must add up to 100")
        return self


class Policy(BaseModel):
    hot_threshold: Score = 85
    alert_threshold: Score = 70
    potential_threshold: Score = 50
    max_post_age_hours: int = Field(24, ge=1, le=168)
    retention_hours: int = Field(24, ge=1, le=720)
    high_interval: Interval = 120
    medium_interval: Interval = 300
    low_interval: Interval = 900
    search_interval: Interval = 900
    cooldown_seconds: int = Field(0, ge=0, le=3600)
    digest_enabled: bool = False
    health_notifications: bool = False
    discovery_keywords: Keywords = []
    negative_keywords: Keywords = []
    search_queries: Keywords | Annotated[list[str], Field(max_length=24)] = QUERY_FAMILIES
    weights: Weights = Field(default_factory=Weights)

    @field_validator("search_queries")
    @classmethod
    def clean_queries(cls, values):
        unique = {}
        for value in values:
            query = " ".join(value.split())
            if not query or len(query) > 240:
                raise ValueError("Search queries must contain 1 to 240 characters")
            unique.setdefault(query.casefold(), query)
        return list(unique.values())

    @model_validator(mode="after")
    def ordered(self):
        if not self.potential_threshold <= self.alert_threshold <= self.hot_threshold:
            raise ValueError("Thresholds must be ordered potential, alert, hot")
        return self


class Community(BaseModel):
    name: CommunityName
    enabled: bool = True
    live_approved: bool = False
    priority: Literal["high", "medium", "low"] = "medium"
    interval_seconds: Interval | None = None
    minimum_score: Score | None = None
    keywords: Keywords = []


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    app_name: str = "BlockRadar"
    app_env: Literal["development", "production", "test"] = "production"
    app_host: str = "127.0.0.1"
    app_port: int = Field(7860, ge=1, le=65535)
    app_secret_key: SecretStr = SecretStr("")
    admin_password_hash: SecretStr = SecretStr("")
    secure_cookies: bool = True
    database_path: Path = Path("data/blockradar.db")
    monitor_enabled: bool = True
    mock_mode: bool = True
    mock_fixture: Path = Path(__file__).parent / "fixtures" / "replay.json"
    reddit_enabled: bool = False
    reddit_commercial_authorized: bool = False
    reddit_client_id: SecretStr = SecretStr("")
    reddit_client_secret: SecretStr = SecretStr("")
    reddit_refresh_token: SecretStr = SecretStr("")
    reddit_user_agent: str = ""
    reddit_broad_search: bool = False
    reddit_discord_authorized: bool = False
    reddit_backup_authorized: bool = False
    reddit_aggregates_authorized: bool = False
    reddit_requests_per_minute: int = Field(30, ge=1, le=100)
    reddit_retention_cap_hours: int = Field(24, ge=1, le=48)
    search_provider_enabled: bool = False
    search_provider_authorized: bool = False
    search_provider_api_key: SecretStr = SecretStr("")
    search_requests_per_minute: int = Field(2, ge=1, le=60)
    discord_webhook_url: SecretStr = SecretStr("")
    discord_notifications_enabled: bool = False
    discord_allow_mock: bool = False
    hot_lead_threshold: Score = 85
    alert_threshold: Score = 70
    potential_threshold: Score = 50
    max_post_age_hours: int = Field(24, ge=1, le=168)
    data_retention_hours: int = Field(24, ge=1, le=720)
    high_priority_interval_seconds: Interval = 120
    medium_priority_interval_seconds: Interval = 300
    low_priority_interval_seconds: Interval = 900
    search_interval_seconds: Interval = 900
    classifier_mode: Literal["rules", "local"] = "rules"
    classifier_model_path: Path | None = None
    bootstrap_alerts: bool = False
    scheduler_tick_seconds: float = Field(1, gt=0, le=10)
    max_concurrent_requests: int = Field(3, ge=1, le=12)
    http_timeout_seconds: float = Field(15, gt=0, le=60)
    initial_scan_hours: int = Field(24, ge=1, le=168)
    overlap_minutes: int = Field(15, ge=1, le=1440)
    max_pages: int = Field(5, ge=1, le=20)
    deletion_interval_seconds: int = Field(900, ge=60, le=3600)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_path: Path | None = None

    @model_validator(mode="after")
    def validate_notification_url(self):
        url = self.discord_webhook_url.get_secret_value()
        if self.discord_notifications_enabled and not url:
            raise ValueError("Set DISCORD_WEBHOOK_URL to enable Discord notifications")
        if url:
            from blockradar.models import valid_webhook

            if not valid_webhook(url):
                raise ValueError("DISCORD_WEBHOOK_URL must be an HTTPS discord.com webhook")
        if self.classifier_mode == "local" and not self.classifier_model_path:
            raise ValueError("Set CLASSIFIER_MODEL_PATH for the local classifier")
        self.policy()
        return self

    def policy(self):
        return Policy(
            hot_threshold=self.hot_lead_threshold,
            alert_threshold=self.alert_threshold,
            potential_threshold=self.potential_threshold,
            max_post_age_hours=self.max_post_age_hours,
            retention_hours=self.data_retention_hours,
            high_interval=self.high_priority_interval_seconds,
            medium_interval=self.medium_priority_interval_seconds,
            low_interval=self.low_priority_interval_seconds,
            search_interval=self.search_interval_seconds,
        )

    def reddit_blocker(self):
        if self.mock_mode or not self.reddit_enabled:
            return "Reddit collection is disabled"
        if not self.reddit_commercial_authorized:
            return "Written Reddit commercial authorization is required"
        if not all(
            (
                self.reddit_client_id.get_secret_value(),
                self.reddit_client_secret.get_secret_value(),
                self.reddit_user_agent.strip(),
            )
        ):
            return "Set approved OAuth client credentials and a descriptive Reddit User-Agent"
        return None

    def validate_web(self):
        from blockradar.security import valid_password_hash

        if len(self.app_secret_key.get_secret_value()) < 32:
            raise ValueError("Set APP_SECRET_KEY to a random value of at least 32 characters")
        if not valid_password_hash(self.admin_password_hash.get_secret_value()):
            raise ValueError("Set ADMIN_PASSWORD_HASH with python -m blockradar credentials")
        if not self.secure_cookies and self.app_env == "production":
            raise ValueError("Production dashboard requires SECURE_COOKIES=true and HTTPS")
