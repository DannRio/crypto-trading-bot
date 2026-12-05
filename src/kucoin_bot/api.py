"""Local operator API. No real-order submission routes are exposed."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import asdict
import hmac
from pathlib import Path
import secrets
import threading
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from kucoin_bot.config import Settings, save_settings
from kucoin_bot.domain import now_ms, primitive
from kucoin_bot.service import Runtime, error_text, parse_date


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(max_length=40)
    reason: str = Field(default="", max_length=1000)


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,40}$")
    start: str = Field(max_length=40)
    end: str = Field(max_length=40)
    download: bool = True


class JobRunner:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        self._lock = threading.Lock()
        self._job = {"state": "IDLE"}
        self._thread = None

    def status(self):
        with self._lock:
            return primitive(self._job)

    def start(self, request: ResearchRequest):
        start, end = parse_date(request.start), parse_date(request.end)
        if not start < end <= now_ms():
            raise ValueError("Use a past UTC range with start before end")
        if end - start > 8 * 366 * 86400000:
            raise ValueError("Maximum request span is eight years")
        live = self.runtime.status()
        account = live.get("account", {})
        if (
            live.get("admissions_enabled")
            or account.get("positions")
            or account.get("pending")
            or live.get("scanning")
        ):
            raise ValueError("Research requires a paused, flat paper account and no active scan")
        with self._lock:
            if self._job["state"] == "RUNNING":
                raise ValueError("A research job is already running")
            self.runtime.reserve_research()
            job_id = secrets.token_hex(8)
            self._job = {
                "id": job_id,
                "state": "RUNNING",
                "started_ms": now_ms(),
                "request": request.model_dump(),
                "progress": "Preparing matching futures histories; this can take several minutes",
            }
        self._thread = threading.Thread(
            target=self._work, args=(request, start, end), name="kucoin-research", daemon=True
        )
        self._thread.start()
        return self.status()

    def _work(self, request, start, end):
        try:
            from kucoin_bot.history import HistoryStore, prepare_history
            from kucoin_bot.kucoin import KucoinClient
            from kucoin_bot.research import run_research

            settings = self.runtime.settings
            with KucoinClient() as client:
                contracts = client.contracts()
                if request.symbol not in contracts:
                    raise ValueError("Contract is not an active supported KuCoin futures market")
                instrument = contracts[request.symbol]
                store = HistoryStore(Path(settings.data_dir) / "history")
                if request.download:
                    prepare_history(client, store, instrument, settings, start, end)
                datasets = store.load_for_settings(request.symbol, settings)
                result = run_research(
                    instrument, datasets, settings, start, end, Path(settings.data_dir) / "research"
                )
            with self._lock:
                self._job.update(
                    state="COMPLETED",
                    finished_ms=now_ms(),
                    result=primitive(result),
                    progress="Reports saved",
                )
        except Exception as exc:
            with self._lock:
                self._job.update(state="FAILED", finished_ms=now_ms(), error=error_text(exc))
        finally:
            self.runtime.release_research()


def create_app(
    settings: Settings | None = None, *, runtime: Runtime | None = None, config_path: str | Path | None = None
) -> FastAPI:
    settings = settings or Settings().validate()
    worker = runtime or Runtime(settings)
    token = secrets.token_urlsafe(32)
    config_path = Path(config_path) if config_path else Path(settings.data_dir) / "settings.json"

    @asynccontextmanager
    async def lifespan(app):
        app.state.runtime.start()
        try:
            yield
        finally:
            app.state.runtime.stop()

    app = FastAPI(
        title="KuCoin Futures Workstation", version="3.0.0", lifespan=lifespan, docs_url=None, redoc_url=None
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"])
    app.state.runtime = worker
    app.state.jobs = JobRunner(worker)

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("x-csrf-token", "")
            origin = request.headers.get("origin")
            if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("ascii")):
                return JSONResponse({"detail": "Missing or invalid local session token"}, status_code=403)
            try:
                parsed = urlparse(origin) if origin else None
                invalid_origin = parsed and (
                    parsed.netloc != request.headers.get("host") or parsed.scheme not in {"http", "https"}
                )
            except ValueError:
                invalid_origin = True
            if invalid_origin:
                return JSONResponse({"detail": "Cross-origin command rejected"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/api/session")
    def session():
        return {"csrf_token": token, "mode": "paper", "live_routes": False}

    @app.get("/healthz")
    def health():
        status = app.state.runtime.status()
        okay = status.get("worker_online", False)
        return JSONResponse(
            {"ok": okay, "worker_status": status.get("status"), "version": "3.0.0"},
            status_code=200 if okay else 503,
        )

    @app.get("/api/status")
    def status():
        return app.state.runtime.status()

    @app.get("/api/research")
    def research_status():
        return app.state.jobs.status()

    @app.post("/api/research")
    def research(body: ResearchRequest):
        try:
            return app.state.jobs.start(body)
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/command")
    def command(body: Command):
        if body.action in {"start", "scan"} and app.state.jobs.status()["state"] == "RUNNING":
            raise HTTPException(
                409, "Wait for historical research to finish before starting new live-data work"
            )
        try:
            return app.state.runtime.command(body.action, body.reason)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/config")
    def config():
        return primitive(app.state.runtime.settings)

    @app.post("/api/config")
    async def update_config(request: Request):
        current = app.state.runtime
        reserved = False
        stopped = False
        state = current.status()
        account = state.get("account", {})
        if (
            state.get("admissions_enabled")
            or state.get("scanning")
            or account.get("positions")
            or account.get("pending")
            or app.state.jobs.status()["state"] == "RUNNING"
        ):
            raise HTTPException(
                409, "Pause entries and wait for a flat account and finished jobs before changing policy"
            )
        try:
            body = await request.json()
            allowed = {"symbols", "auto_universe", "max_markets"}
            if not isinstance(body, dict) or set(body) - allowed:
                raise ValueError(
                    "Only the universe can be edited here; changing strategy or risk requires a fresh account directory"
                )
            payload = asdict(current.settings)
            for key in ("symbols", "auto_universe", "max_markets"):
                if key in body:
                    payload[key] = body[key]
            # Validate before changing any worker or persisted configuration.
            from kucoin_bot.config import _strict, RiskConfig, StrategyConfig

            payload["symbols"] = tuple(payload["symbols"])
            payload["strategy"] = _strict(StrategyConfig, payload["strategy"])
            payload["risk"] = _strict(RiskConfig, payload["risk"])
            candidate = _strict(Settings, payload).validate()
            current.reserve_research()
            reserved = True
            current.stop()
            stopped = True
            if current._thread and current._thread.is_alive():
                raise RuntimeError("Worker has not stopped; configuration was not changed")
            save_settings(candidate, config_path)
            replacement = Runtime(candidate, client_factory=current.client_factory)
            app.state.runtime = replacement
            app.state.jobs = JobRunner(replacement)
            replacement.start()
            return {"saved": True, "config_hash": candidate.config_hash}
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            if stopped and app.state.runtime is current:
                current.start()
            raise HTTPException(500, "Could not persist configuration; previous worker restarted") from exc
        finally:
            if reserved:
                current.release_research()

    web = Path(__file__).parent / "web"
    app.mount("/assets", StaticFiles(directory=web), name="assets")

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(web / "index.html")

    return app
