"""Module 5b & 6: FastAPI server for EV webhook, status, override, and /schedule widget."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import math
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from venuspilot.scheduler import OverrideConflictError, VenusPilotEngine

_STATIC_DIR = Path(__file__).parent / "static"
_ALLOWED_OVERRIDE_MODES = frozenset({"AUTO", "LADEN", "NEUTRAAL", "ONTLADEN"})


class EvWebhookPayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    charging: bool
    power_w: float | None = Field(default=None, allow_inf_nan=False)


class OverridePayload(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    mode: str = Field(..., description="AUTO | LADEN | NEUTRAAL | ONTLADEN")
    duration_minutes: int = Field(default=60, ge=1, le=1440)
    charge_power_w: int | None = Field(default=None, ge=0, le=2500)
    target_soc_pct: int | None = Field(default=None, ge=10, le=100)
    force: bool = False

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, val: str) -> str:
        norm = val.strip().upper()
        if norm not in _ALLOWED_OVERRIDE_MODES:
            raise ValueError(
                f"Unsupported override mode {val!r}; allowed: AUTO, LADEN, NEUTRAAL, ONTLADEN"
            )
        return norm

    @model_validator(mode="after")
    def _validate_charge_power(self) -> OverridePayload:
        if self.mode == "LADEN" and self.charge_power_w == 0:
            raise ValueError("charge_power_w cannot be 0 when mode is LADEN; use NEUTRAAL instead")
        return self


def _sanitize_json_value(obj: Any) -> Any:
    """Replace non-finite floats (NaN/Inf) and exceptions so 422 JSON serialization never crashes."""
    if isinstance(obj, float):
        return str(obj) if not math.isfinite(obj) else obj
    if isinstance(obj, BaseException):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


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

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"detail": _sanitize_json_value(exc.errors())})

    async def verify_secret(
        x_api_key: str | None = Header(default=None),
    ) -> None:
        secret = engine.settings.api.webhook_secret
        if not secret:
            if not engine.settings.modbus.dry_run:
                raise HTTPException(
                    status_code=503,
                    detail="WEBHOOK_SECRET must be configured in live mode (DRY_RUN=false)",
                )
            return
        if not x_api_key or not hmac.compare_digest(x_api_key, secret):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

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
                force=payload.force,
            )
        except OverrideConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/schedule", response_class=HTMLResponse)
    async def schedule_widget() -> HTMLResponse:
        html_path = _STATIC_DIR / "schedule.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    return app
