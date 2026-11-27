import json
import re
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from blockradar.cli import EXAMPLE_WEBHOOK
from blockradar.config import Settings
from blockradar.security import password_hash
from blockradar.webapp import create_app

PASSWORD = "synthetic test password only"


def token(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def test_authenticated_replay_end_to_end(tmp_path):
    fixture = tmp_path / "dashboard.json"
    fixture.write_text(
        json.dumps(
            {
                "events": [
                    {"posts": []},
                    {
                        "posts": [
                            {
                                "id": "e2e",
                                "community": "mcstaff",
                                "title": "Hiring a Minecraft builder for the 150x150 medieval spawn",
                                "text": 'I will pay GBP 150. We need a market and map rooms. <script>alert("x")</script> @everyone',
                            }
                        ]
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    delivered = []

    def simulated_discord(request):
        assert request.url.host == "discord.com"
        delivered.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "123456789012345678"})

    cfg = Settings(
        _env_file=None,
        app_env="test",
        mock_mode=True,
        scheduler_tick_seconds=0.1,
        app_secret_key="x" * 48,
        admin_password_hash=password_hash(PASSWORD),
        discord_notifications_enabled=True,
        discord_allow_mock=True,
        discord_webhook_url=EXAMPLE_WEBHOOK,
        database_path=tmp_path / "dashboard.db",
        mock_fixture=fixture,
    )
    with TestClient(
        create_app(cfg, transport=httpx.MockTransport(simulated_discord)),
        base_url="https://testserver",
    ) as client:
        assert client.get("/health").json()["application"] == "running"
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/metrics").status_code == 401
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        assert client.post("/login", data={"password": PASSWORD}).status_code == 403
        response = client.get("/login")
        assert "httponly" in response.headers["set-cookie"].lower()
        assert "secure" in response.headers["set-cookie"].lower()
        assert "samesite=strict" in response.headers["set-cookie"].lower()
        login = client.post(
            "/login", data={"csrf": token(response), "password": PASSWORD}, follow_redirects=False
        )
        assert login.status_code == 303
        overview = client.get("/")
        assert overview.status_code == 200 and "Synthetic replay" in overview.text
        assert "frame-ancestors 'none'" in overview.headers["content-security-policy"]
        for path in ("/communities", "/analytics", "/settings"):
            assert client.get(path).status_code == 200
        end = time.monotonic() + 9
        while time.monotonic() < end and (
            not delivered or client.get("/api/status").json()["outbox"].get("sent") != 1
        ):
            time.sleep(0.1)
        assert len(delivered) == 1
        assert delivered[0]["allowed_mentions"]["parse"] == []
        assert delivered[0]["embeds"][0]["title"].startswith("[MOCK] HOT COMMISSION")
        assert client.get("/ready").status_code == 200
        result = client.get("/leads?currency=GBP&budget=140&category=Server+spawn&provider=mock")
        assert "Hiring a Minecraft builder" in result.text
        path = re.search(r'href="(/leads/\d+)"', result.text)[1]
        view = client.get(path)
        assert "150 GBP" in view.text
        assert "&lt;script&gt;" in view.text and "<script>" not in view.text
        assert "@everyone" not in view.text
        assert client.post(path, data={"status": "Interested"}).status_code == 403
        update = client.post(path, data={"csrf": token(view), "status": "Interested"})
        assert "New → Interested" in update.text
        assert "Hiring a Minecraft builder" not in client.get("/leads?provider=search").text
        assert client.get("/api/metrics").json()["metrics"]["today"]["qualified"] == 1
        communities = client.get("/communities")
        changed = client.post(
            "/communities",
            data={
                "csrf": token(communities),
                "name": "sandboxbuilders",
                "priority": "low",
                "enabled": "on",
                "action": "save",
                "minimum_score": "83",
            },
        )
        assert "r/sandboxbuilders" in changed.text
        removed = client.post(
            "/communities",
            data={
                "csrf": token(changed),
                "name": "sandboxbuilders",
                "action": "remove",
            },
        )
        assert "Removed r/sandboxbuilders" in removed.text
        cookie = client.cookies.get("blockradar")
        assert client.post("/logout", data={"csrf": token(update)}).url.path == "/login"
        client.cookies.clear()
        client.cookies.set("blockradar", cookie)
        assert client.get("/api/status").status_code == 401


def test_rate_limited_login_and_dashboard_only(tmp_path):
    cfg = Settings(
        _env_file=None,
        app_env="test",
        app_secret_key="x" * 48,
        admin_password_hash=password_hash(PASSWORD),
        database_path=Path(tmp_path) / "login.db",
        monitor_enabled=False,
        secure_cookies=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.get("/ready").json()["state"] == "Dashboard only"
        csrf = token(client.get("/login"))
        for _ in range(6):
            failed = client.post("/login", data={"csrf": csrf, "password": "incorrect"})
            assert failed.status_code == 401
        assert client.post("/login", data={"csrf": csrf, "password": PASSWORD}).status_code == 429
