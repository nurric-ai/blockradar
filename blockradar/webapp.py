import asyncio
import hashlib
import hmac
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.middleware.sessions import SessionMiddleware

from blockradar.cli import make_client
from blockradar.config import Community, Policy, Settings, Weights
from blockradar.discord import relative_age, show_budget
from blockradar.intelligence import CATEGORY_ORDER
from blockradar.models import LEAD_STATUSES, timestamp
from blockradar.reporting import Filters, analytics, date_label, healthy, leads, status
from blockradar.security import verify_password
from blockradar.storage import Store
from blockradar.worker import Worker

WEB = Path(__file__).with_name("web")
SESSION_AGE = 8 * 3600


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


async def read_form(request):
    if (
        request.headers.get("content-type", "").split(";", 1)[0]
        != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(415, "Expected a URL-encoded form")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 65536:
            raise HTTPException(413, "Form is too large")
    try:
        result = parse_qs(
            body.decode("utf-8"), keep_blank_values=True, max_num_fields=64, errors="strict"
        )
        return {key: values[-1] for key, values in result.items()}
    except ValueError:
        raise HTTPException(400, "Invalid form") from None


def check_csrf(request, form):
    expected = request.session.get("csrf")
    received = form.pop("csrf", "")
    if not expected or not hmac.compare_digest(expected.encode(), received.encode()):
        raise HTTPException(403, "Invalid form token")


def flash(request, message):
    request.session["notice"] = message


def redirect(path):
    return RedirectResponse(path, status_code=303)


def validation_message(error):
    issue = error.errors(include_url=False, include_input=False, include_context=False)[0]
    label = " ".join(str(x).replace("_", " ") for x in issue["loc"])
    return f"{label.capitalize()} — {issue['msg']}" if label else issue["msg"]


async def attempt_login(store, ip):
    now = timestamp()
    window = 900

    def write(db):
        for bucket, limit in ((f"host:{digest(ip)}", 6), ("global", 30)):
            row = db.execute(
                "SELECT starts, attempts FROM login_limits WHERE bucket=?", (bucket,)
            ).fetchone()
            if row and row["starts"] >= now - window and row["attempts"] >= limit:
                return False
        for bucket in (f"host:{digest(ip)}", "global"):
            db.execute(
                """INSERT INTO login_limits VALUES (?, ?, 1) ON CONFLICT(bucket) DO UPDATE SET
                   attempts=CASE WHEN starts<? THEN 1 ELSE attempts+1 END,
                   starts=CASE WHEN starts<? THEN excluded.starts ELSE starts END""",
                (bucket, now, now - window, now - window),
            )
        return True

    return await store.run(write, True)


def create_app(settings=None, *, transport=None):
    settings = settings or Settings()
    settings.validate_web()
    store = Store(settings.database_path)
    kdf_slots = asyncio.Semaphore(2)

    @asynccontextmanager
    async def lifespan(app):
        await store.initialize()
        client_options = {"transport": transport} if transport is not None else {}
        async with make_client(settings, **client_options) as client:
            worker = Worker(settings, store, client)
            app.state.worker = worker
            app.state.store = store
            try:
                await worker.start()
                yield
            finally:
                await worker.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.app_secret_key.get_secret_value(),
        session_cookie="blockradar",
        max_age=SESSION_AGE,
        same_site="strict",
        https_only=settings.secure_cookies,
    )
    app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")
    templates = Jinja2Templates(directory=WEB / "templates")
    templates.env.filters.update(date=date_label, age=relative_age, budget=show_budget)

    @app.middleware("http")
    async def protections(request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        if settings.secure_cookies:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    async def signed_in(request):
        token = request.session.get("auth")
        if not isinstance(token, str):
            return False
        row = await store.run(
            lambda db: db.execute(
                "SELECT 1 FROM web_sessions WHERE session_id=? AND expires>?",
                (digest(token), timestamp()),
            ).fetchone()
        )
        return row is not None

    def worker(request):
        return request.app.state.worker

    def page(request, name, *, code=200, **context):
        if "csrf" not in request.session:
            request.session["csrf"] = secrets.token_urlsafe(32)
        return templates.TemplateResponse(
            request=request,
            name=f"{name}.html",
            status_code=code,
            context={
                "app_name": settings.app_name,
                "mock": settings.mock_mode,
                "csrf": request.session["csrf"],
                "notice": request.session.pop("notice", None),
                **context,
            },
        )

    @app.get("/health")
    async def health():
        available = await healthy(store)
        return JSONResponse(
            {"application": "running", "database": "available" if available else "unavailable"},
            status_code=200 if available else 503,
        )

    @app.get("/ready")
    async def ready(request: Request):
        if not await healthy(store):
            return JSONResponse({"ready": False, "state": "Database unavailable"}, status_code=503)
        state = await status(settings, store, worker(request))
        return JSONResponse(
            {k: state[k] for k in ("ready", "state", "mode")},
            status_code=200 if state["ready"] else 503,
        )

    @app.get("/login")
    async def login_form(request: Request):
        return redirect("/") if await signed_in(request) else page(request, "login")

    @app.post("/login")
    async def login(request: Request):
        form = await read_form(request)
        check_csrf(request, form)
        ip = request.client.host if request.client else "unknown"
        if not await attempt_login(store, ip):
            return page(
                request, "login", code=429, error="Too many attempts. Try again in 15 minutes."
            )
        async with kdf_slots:
            valid = await asyncio.to_thread(
                verify_password,
                form.get("password", ""),
                settings.admin_password_hash.get_secret_value(),
            )
        if not valid:
            return page(request, "login", code=401, error="Invalid password.")
        token = secrets.token_urlsafe(48)
        now = timestamp()

        def create_session(db):
            db.execute("DELETE FROM web_sessions WHERE expires<=?", (now,))
            db.execute("DELETE FROM login_limits WHERE bucket=?", (f"host:{digest(ip)}",))
            db.execute("INSERT INTO web_sessions VALUES (?, ?)", (digest(token), now + SESSION_AGE))

        await store.run(create_session, True)
        request.session.clear()
        request.session.update(auth=token, csrf=secrets.token_urlsafe(32))
        return redirect("/")

    @app.post("/logout")
    async def logout(request: Request):
        form = await read_form(request)
        check_csrf(request, form)
        if token := request.session.get("auth"):
            await store.run(
                lambda db: db.execute(
                    "DELETE FROM web_sessions WHERE session_id=?", (digest(token),)
                ),
                True,
            )
        request.session.clear()
        return redirect("/login")

    @app.get("/api/status")
    async def api_status(request: Request):
        if not await signed_in(request):
            raise HTTPException(401)
        return await status(settings, store, worker(request))

    @app.get("/api/metrics")
    async def api_metrics(request: Request):
        if not await signed_in(request):
            raise HTTPException(401)
        policy = await worker(request).policy()
        return {
            "monitor": await status(settings, store, worker(request)),
            "metrics": await analytics(store, settings.mock_mode, policy),
        }

    @app.get("/")
    async def overview(request: Request):
        if not await signed_in(request):
            return redirect("/login")
        service = worker(request)
        policy = await service.policy()
        return page(
            request,
            "overview",
            section="overview",
            state=await status(settings, store, service),
            metrics=await analytics(store, settings.mock_mode, policy),
        )

    @app.get("/leads")
    async def browse_leads(request: Request):
        if not await signed_in(request):
            return redirect("/login")
        values = {key: value for key, value in request.query_params.items() if value != ""}
        try:
            filters = Filters.model_validate(values)
        except ValidationError as error:
            flash(request, validation_message(error))
            return redirect("/leads")
        results = await leads(store, filters, settings.mock_mode)
        query = {
            key: val
            for key, val in filters.model_dump().items()
            if val is not None and val != "" and key != "page"
        }
        return page(
            request,
            "leads",
            section="leads",
            filters=filters,
            results=results,
            categories=[*CATEGORY_ORDER, "Other"],
            statuses=LEAD_STATUSES,
            previous=urlencode(query | {"page": results["page"] - 1}),
            following=urlencode(query | {"page": results["page"] + 1}),
        )

    async def scoped_lead(lead_id):
        lead = await store.lead(lead_id)
        if lead is None or (lead["source"] == "mock") != settings.mock_mode:
            raise HTTPException(404)
        return lead

    @app.get("/leads/{lead_id}")
    async def details(request: Request, lead_id: int):
        if not await signed_in(request):
            return redirect("/login")
        return page(
            request,
            "detail",
            section="leads",
            lead=await scoped_lead(lead_id),
            statuses=LEAD_STATUSES,
        )

    @app.post("/leads/{lead_id}")
    async def set_status(request: Request, lead_id: int):
        if not await signed_in(request):
            raise HTTPException(401)
        await scoped_lead(lead_id)
        form = await read_form(request)
        check_csrf(request, form)
        if form.get("status") not in LEAD_STATUSES:
            raise HTTPException(422, "Unknown lead status")
        if not await store.change_status(lead_id, form["status"]):
            raise HTTPException(404)
        flash(request, "Lead status saved.")
        return redirect(f"/leads/{lead_id}")

    @app.get("/communities")
    async def communities(request: Request):
        if not await signed_in(request):
            return redirect("/login")
        source_clause = "source='mock'" if settings.mock_mode else "source!='mock'"
        stats = await store.run(
            lambda db: {
                row["community"].lower(): row["total"]
                for row in db.execute(
                    f"SELECT community,count(DISTINCT lead_id) AS total FROM source_posts WHERE {source_clause} GROUP BY community"
                )
            }
        )
        return page(
            request,
            "communities",
            section="communities",
            rows=await store.communities(),
            stats=stats,
            schedules=await store.schedules(),
        )

    @app.post("/communities")
    async def update_community(request: Request):
        if not await signed_in(request):
            raise HTTPException(401)
        form = await read_form(request)
        check_csrf(request, form)
        try:
            item = Community(
                name=form.get("name", ""),
                enabled="enabled" in form,
                live_approved="live_approved" in form,
                priority=form.get("priority", "medium"),
                interval_seconds=form.get("interval_seconds") or None,
                minimum_score=form.get("minimum_score") or None,
                keywords=[
                    line.strip() for line in form.get("keywords", "").splitlines() if line.strip()
                ],
            )
        except ValidationError as error:
            flash(request, validation_message(error))
            return redirect("/communities")
        if form.get("action") == "remove":
            await store.remove_community(item.name)
            flash(request, f"Removed r/{item.name} from monitoring.")
        else:
            await store.save_community(item)
            flash(request, f"Saved r/{item.name}.")
        return redirect("/communities")

    @app.get("/settings")
    async def configuration(request: Request):
        if not await signed_in(request):
            return redirect("/login")
        return page(
            request,
            "settings",
            section="settings",
            policy=await worker(request).policy(),
            default=settings.policy(),
            webhook_enabled=settings.discord_notifications_enabled,
        )

    @app.post("/settings")
    async def edit_configuration(request: Request):
        if not await signed_in(request):
            raise HTTPException(401)
        form = await read_form(request)
        check_csrf(request, form)
        if form.get("action") == "test":
            if not settings.discord_notifications_enabled or not settings.monitor_enabled:
                flash(request, "Enable the worker and configure Discord delivery before testing.")
            elif await store.enqueue(f"test:{int(timestamp() // 60)}", "test"):
                flash(
                    request,
                    "Test queued. Check the outbox on the overview for the delivery result.",
                )
            else:
                flash(request, "A test is already queued for this minute.")
        else:
            data = {name: form.get(name) for name in Policy.model_fields}
            data.update({flag: flag in form for flag in ("digest_enabled", "health_notifications")})
            data.update(
                {
                    name: [line.strip() for line in form.get(name, "").splitlines() if line.strip()]
                    for name in ("search_queries", "discovery_keywords", "negative_keywords")
                }
            )
            data["weights"] = {key: form.get(f"weight_{key}") for key in Weights.model_fields}
            try:
                policy = Policy.model_validate(data)
            except ValidationError as error:
                flash(request, validation_message(error))
            else:
                await store.save_policy(policy)
                flash(request, "Monitoring settings saved.")
        return redirect("/settings")

    @app.get("/analytics")
    async def view_analytics(request: Request):
        if not await signed_in(request):
            return redirect("/login")
        return page(
            request,
            "analytics",
            section="analytics",
            metrics=await analytics(store, settings.mock_mode, await worker(request).policy()),
        )

    return app
