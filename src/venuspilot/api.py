"""Module 5b & 6: FastAPI server for EV webhook, status, override, and /schedule widget."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from venuspilot.scheduler import VenusPilotEngine

_STATIC_DIR = Path(__file__).parent / "static"


class EvWebhookPayload(BaseModel):
    charging: bool
    power_w: float | None = None


class OverridePayload(BaseModel):
    mode: str = Field(..., description="AUTO | LADEN | NEUTRAAL | ONTLADEN")
    duration_minutes: int = Field(default=60, ge=1, le=1440)
    charge_power_w: int | None = Field(default=None, ge=0, le=2500)
    target_soc_pct: int | None = Field(default=None, ge=10, le=100)


def create_app(
    engine: VenusPilotEngine,
    *,
    manage_lifecycle: bool = True,
) -> FastAPI:
    """Build the VenusPilot FastAPI application bound to `engine`."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if manage_lifecycle:
            await engine.start()
        try:
            yield
        finally:
            if manage_lifecycle:
                await engine.stop()

    app = FastAPI(title="VenusPilot", version="0.1.0", lifespan=lifespan)

    async def verify_secret(
        x_api_key: str | None = Header(default=None),
        token: str | None = Query(default=None),
    ) -> None:
        secret = engine.settings.api.webhook_secret
        if not secret:
            if not engine.settings.modbus.dry_run:
                raise HTTPException(
                    status_code=503,
                    detail="WEBHOOK_SECRET must be configured in live mode (DRY_RUN=false)",
                )
            return
        supplied = x_api_key or token
        if supplied != secret:
            raise HTTPException(status_code=401, detail="Invalid or missing webhook secret")

    @app.get("/health")
    async def health() -> JSONResponse:
        healthy, payload = engine.health_check()
        return JSONResponse(status_code=200 if healthy else 503, content=payload)

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        return engine.status_dict()

    @app.get("/api/schedule")
    async def api_schedule() -> dict[str, Any]:
        plan_dict = (
            engine.latest_plan.to_dict()
            if engine.latest_plan is not None
            else (engine.storage.load_last_plan() or {"slots": []})
        )
        return {
            "dry_run": engine.settings.modbus.dry_run,
            "active_mode": engine.active_mode.value,
            "timezone": engine.settings.location.timezone,
            **plan_dict,
        }

    @app.post("/api/ev", dependencies=[Depends(verify_secret)])
    async def api_ev(payload: EvWebhookPayload) -> dict[str, Any]:
        return await engine.handle_ev_event(
            charging=payload.charging,
            power_w=payload.power_w,
        )

    @app.post("/api/override", dependencies=[Depends(verify_secret)])
    async def api_override(payload: OverridePayload) -> dict[str, Any]:
        try:
            return await engine.set_override(
                mode=payload.mode,
                duration_minutes=payload.duration_minutes,
                charge_power_w=payload.charge_power_w,
                target_soc_pct=payload.target_soc_pct,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/schedule", response_class=HTMLResponse)
    async def schedule_widget() -> HTMLResponse:
        html_path = _STATIC_DIR / "schedule.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    return app
