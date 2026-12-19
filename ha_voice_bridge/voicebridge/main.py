"""HTTP and WebSocket entrypoints for the voice bridge add-on."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from voicebridge.amd import (
    ACTION_HANGUP,
    PHASE_HUNG_UP,
    PHASE_HUMAN,
    PHASE_LEFT_MESSAGE,
    PHASE_SUPPRESSED,
    AmdTracker,
    amd_action_label,
    classify_answered_by,
    normalize_answered_by,
    safe_call_sid,
    voicemail_speech,
)
from voicebridge.audio import SurfaceCodec
from voicebridge.callers import (
    name_from_ha_headers,
    resolve_phone_caller_name,
    session_instructions,
)
from voicebridge.config import Settings, load_settings, resolve_ha_api
from voicebridge.ha_client import HAClient
from voicebridge.net import is_direct_internal
from voicebridge.providers import build_provider
from voicebridge.session import SessionRunner, detail_logging_enabled
from voicebridge.sinks import BrowserSink, TwilioMediaSink
from voicebridge.tools import execute_tool, instructions_with_entities
from voicebridge.twilio_api import complete_call, place_outbound_call, update_call_twiml
from voicebridge.twilio_security import (
    AlertStore,
    IssuedTokens,
    alert_speech,
    caller_allowed,
    connect_stream_twiml,
    hangup_twiml,
    issue_stream_token,
    media_ws_url,
    normalize_e164,
    pause_twiml,
    reject_twiml,
    say_hangup_twiml,
    signed_webhook_url,
    validate_twilio_signature,
    verify_stream_token,
)
from voicebridge.usage import CallRecord, UsageLedger

logger = logging.getLogger(__name__)

# Twilio sends "connected" then "start" immediately after the upgrade.
# Bound the wait so a socket with no token cannot stay open.
TWILIO_MEDIA_START_TIMEOUT = 5.0

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
INDEX_HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
_DAILY_LIMIT_MESSAGE = "The household voice line has reached its daily time limit."


class AlertRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    to: str
    title: str = "Alert"
    message: str
    context: dict = Field(default_factory=dict)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str) -> str:
        return str(value or "").strip()[:200]

    @field_validator("message")
    @classmethod
    def _message(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("message is required")
        if len(text) > 2000:
            raise ValueError("message is too long")
        return text


class BridgeState:
    def __init__(self, settings: Settings, twilio_http: httpx.AsyncClient | None, ha_client, provider_factory):
        self.settings = settings
        data_dir = settings.resolved_data_dir()
        data_dir.mkdir(parents=True, exist_ok=True)
        audit = data_dir / "call_audit.jsonl" if settings.log_calls else None
        self.ledger = UsageLedger(
            data_dir / "usage.json",
            per_call_seconds=settings.max_call_minutes * 60,
            daily_seconds=settings.daily_max_minutes * 60,
            timezone_name=settings.usage_timezone,
            audit_path=audit,
        )
        self.tokens = IssuedTokens()
        self.alerts = AlertStore()
        self.amd = AmdTracker()
        self.http = twilio_http or httpx.AsyncClient(timeout=20)
        if ha_client is not None:
            self.ha = ha_client
        else:
            api_base, token = resolve_ha_api(settings)
            self.ha = HAClient(api_base, token)
        self.provider_factory = provider_factory or build_provider
        self.live: dict[int, dict] = {}
        self.twilio_sessions: dict[str, dict] = {}
        self._live_seq = 0

    def register_twilio_session(self, call_sid: str, runner: SessionRunner, sink) -> None:
        sid = safe_call_sid(call_sid)
        if sid is None:
            return
        self.twilio_sessions[sid] = {"runner": runner, "sink": sink}

    def unregister_twilio_session(self, call_sid: str) -> None:
        sid = safe_call_sid(call_sid)
        if sid is not None:
            self.twilio_sessions.pop(sid, None)

    def twilio_session(self, call_sid: str | None) -> dict | None:
        sid = safe_call_sid(call_sid)
        if sid is None:
            return None
        return self.twilio_sessions.get(sid)


def create_app(
    settings: Settings | None = None,
    *,
    twilio_http: httpx.AsyncClient | None = None,
    ha_client=None,
    provider_factory=None,
) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(title="HA Phone Bridge", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.bridge = BridgeState(settings, twilio_http, ha_client, provider_factory)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    _register_routes(app)
    return app


def _state(app: FastAPI) -> BridgeState:
    return app.state.bridge


def _session_instructions(settings: Settings, direction: str, caller_name: str | None = None) -> str:
    return session_instructions(settings.resolved_prompt(), direction, caller_name)


def safe_base(request: Request) -> str:
    raw = request.headers.get("x-ingress-path", "") or ""
    if _safe_path(raw):
        path = raw
    else:
        path = "/"
    if not path.endswith("/"):
        path += "/"
    return path


def _safe_path(value: str) -> bool:
    if not value.startswith("/") or value.startswith("//"):
        return False
    if "\\" in value or "://" in value or ".." in value:
        return False
    return not any(character.isspace() for character in value)


def _web_key_ok(settings: Settings, provided: str | None) -> bool:
    expected = settings.web_shared_secret
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(expected, provided)


def _provided_web_key(request: Request) -> str:
    return request.query_params.get("key", "") or request.cookies.get("voice_key", "")


async def _conduct(
    state: BridgeState,
    *,
    surface: str,
    direction: str,
    peer: str,
    alert,
    sink,
    inbound,
    reservation,
    caller_name: str | None = None,
    call_sid: str | None = None,
) -> str:
    settings = state.settings
    resolved_name = caller_name if caller_name is not None else resolve_phone_caller_name(peer, settings)
    instructions = await instructions_with_entities(
        _session_instructions(settings, direction, resolved_name),
        state.ha,
        settings,
    )
    provider = state.provider_factory(settings, surface, instructions)
    runner = SessionRunner(
        provider=provider,
        codec=SurfaceCodec(settings.provider, surface),
        sink=sink,
        tools=lambda name, arguments: execute_tool(name, arguments, state.ha, settings),
        budget_seconds=reservation.seconds,
        alert_text=alert_speech(alert) if alert is not None else None,
        greet_on_start=alert is None and direction in {"inbound", "browser"},
        caller_name=resolved_name,
        detail_logging=detail_logging_enabled(
            log_transcripts=settings.log_transcripts,
            log_level=settings.log_level,
        ),
    )
    state._live_seq += 1
    live_id = state._live_seq
    started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    state.live[live_id] = {
        "direction": direction,
        "peer": peer,
        "provider": settings.provider,
        "started_at": started_at,
    }
    if call_sid:
        state.register_twilio_session(call_sid, runner, sink)
        phase = state.amd.phase(call_sid)
        if phase in {PHASE_SUPPRESSED, PHASE_LEFT_MESSAGE, PHASE_HUNG_UP}:
            if hasattr(sink, "complete_on_close"):
                sink.complete_on_close = False
            await runner.suppress_for_voicemail()
            runner.request_stop("voicemail")
    started = time.monotonic()
    outcome = "error"
    try:
        await runner.run(inbound)
        outcome = runner.stop_reason
    except Exception:
        logger.warning("voice session failed")
        outcome = "error"
    finally:
        elapsed = time.monotonic() - started
        try:
            await sink.hangup()
        except Exception:
            logger.warning("hangup failed")
        if call_sid:
            state.unregister_twilio_session(call_sid)
        state.live.pop(live_id, None)
        state.ledger.commit(
            reservation,
            elapsed,
            CallRecord(
                direction=direction,
                peer=peer,
                started_at=started_at,
                seconds=elapsed,
                outcome=outcome,
                provider=settings.provider,
            ),
        )
    return outcome


def _register_routes(app: FastAPI) -> None:
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        state = _state(app)
        if not _web_key_ok(state.settings, _provided_web_key(request)):
            return PlainTextResponse("voice key required", status_code=401)
        base = safe_base(request)
        body = INDEX_HTML.replace("__BASE__", base)
        response = HTMLResponse(body)
        if state.settings.web_shared_secret and request.query_params.get("key"):
            response.set_cookie(
                "voice_key",
                state.settings.web_shared_secret,
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                path=base,
            )
        return response

    @app.get("/api/health")
    async def health():
        state = _state(app)
        return {
            "ok": True,
            "provider": state.settings.provider,
            "model": state.settings.active_model(),
        }

    @app.get("/api/status")
    async def status(request: Request):
        state = _state(app)
        if not _web_key_ok(state.settings, _provided_web_key(request)):
            raise HTTPException(status_code=401, detail="unauthorized")
        usage = state.ledger.snapshot()
        return {
            "provider": state.settings.provider,
            "model": state.settings.active_model(),
            "active_calls": len(state.live),
            "daily_minutes_used": round(usage["used_seconds"] / 60, 2),
            "daily_minutes_limit": state.settings.daily_max_minutes,
            "max_call_minutes": state.settings.max_call_minutes,
            "last_call": usage["last_call"],
        }

    @app.post("/api/alert")
    async def alert(request: Request):
        state = _state(app)
        settings = state.settings
        if not is_direct_internal(request):
            raise HTTPException(status_code=403, detail="alerts are only accepted from the internal network")
        if settings.alert_shared_secret:
            provided = request.headers.get("x-alert-secret", "")
            if not provided or not hmac.compare_digest(settings.alert_shared_secret, provided):
                raise HTTPException(status_code=401, detail="unauthorized")
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="invalid JSON") from exc
        try:
            body = AlertRequest.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail="invalid alert") from exc
        destination = normalize_e164(body.to)
        allowlist = settings.alert_allowlist or settings.allowed_callers
        if destination is None or not caller_allowed(destination, allowlist):
            raise HTTPException(status_code=403, detail="destination is not allowlisted")
        if not settings.public_base_url:
            raise HTTPException(status_code=400, detail="public_base_url is not configured")
        if not (settings.twilio_account_sid and settings.twilio_auth_token and settings.twilio_from_number):
            raise HTTPException(status_code=400, detail="Twilio is not configured")
        if not state.ledger.has_budget():
            raise HTTPException(status_code=429, detail="daily call minute cap reached")
        pending = state.alerts.put(destination, body.title or "Alert", body.message, body.context)
        voice_url = f"{settings.public_base_url.rstrip('/')}/twilio/voice?alert_id={pending.id}"
        time_limit = max(1, int(min(settings.max_call_minutes * 60, state.ledger.remaining_seconds())))
        try:
            call = await place_outbound_call(
                settings,
                state.http,
                to=destination,
                voice_url=voice_url,
                time_limit=time_limit,
                alert_id=pending.id,
            )
        except Exception:
            state.alerts.discard(pending.id)
            logger.warning("outbound alert call failed")
            raise HTTPException(status_code=502, detail="outbound call failed")
        state.amd.remember_outbound(str(call.get("sid") or ""), pending.id)
        return JSONResponse(
            {
                "ok": True,
                "alert_id": pending.id,
                "call_sid": call.get("sid"),
                "to": destination[-4:],
            }
        )

    @app.post("/twilio/voice")
    async def twilio_voice(request: Request):
        state = _state(app)
        settings = state.settings
        if not settings.public_base_url or not settings.twilio_auth_token:
            return PlainTextResponse("telephony is not configured", status_code=403)
        form = await request.form()
        params = {str(key): str(value) for key, value in form.multi_items()}
        url = signed_webhook_url(settings.public_base_url, request.url.path, request.url.query)
        signature = request.headers.get("x-twilio-signature")
        if not validate_twilio_signature(settings.twilio_auth_token, url, params, signature):
            return PlainTextResponse("invalid signature", status_code=403)

        alert_id = request.query_params.get("alert_id", "")
        direction_hint = params.get("Direction", "")
        alert = state.alerts.peek(alert_id) if alert_id else None
        if alert_id or direction_hint.startswith("outbound"):
            destination = normalize_e164(params.get("To"))
            if alert is None or destination is None or destination != normalize_e164(alert.to):
                return Response(reject_twiml(), media_type="text/xml")
            peer = destination
            direction = "outbound"
            token_alert = alert.id
        else:
            peer = normalize_e164(params.get("From"))
            if peer is None or not caller_allowed(peer, settings.allowed_callers):
                return Response(reject_twiml(), media_type="text/xml")
            direction = "inbound"
            token_alert = None

        if not state.ledger.has_budget():
            return Response(say_hangup_twiml(_DAILY_LIMIT_MESSAGE), media_type="text/xml")

        call_sid = safe_call_sid(params.get("CallSid"))
        if call_sid and alert is not None:
            state.amd.remember_outbound(call_sid, alert.id)
        answered_by = params.get("AnsweredBy", "")
        if (
            alert is not None
            and settings.outbound_voicemail_detection
            and classify_answered_by(answered_by)
        ):
            xml = await _handle_amd(
                state,
                call_sid=call_sid or "",
                answered_by=answered_by,
                alert_id=alert.id,
                sync_voice=True,
            )
            if xml is not None:
                return Response(xml, media_type="text/xml")
        if call_sid:
            held = _amd_voice_twiml(state, call_sid, alert)
            if held is not None:
                return Response(held, media_type="text/xml")

        token = issue_stream_token(
            settings.twilio_auth_token,
            subject=peer,
            direction=direction,
            alert_id=token_alert,
        )
        claims = verify_stream_token(settings.twilio_auth_token, token)
        state.tokens.remember(token, float(claims["exp"]) if claims else time.time() + 120)
        ws_url = media_ws_url(settings.public_base_url)
        xml = connect_stream_twiml(ws_url, token, token_alert)
        return Response(xml, media_type="text/xml")

    @app.post("/twilio/amd")
    async def twilio_amd(request: Request):
        state = _state(app)
        settings = state.settings
        if not settings.public_base_url or not settings.twilio_auth_token:
            return PlainTextResponse("telephony is not configured", status_code=403)
        form = await request.form()
        params = {str(key): str(value) for key, value in form.multi_items()}
        url = signed_webhook_url(settings.public_base_url, request.url.path, request.url.query)
        signature = request.headers.get("x-twilio-signature")
        if not validate_twilio_signature(settings.twilio_auth_token, url, params, signature):
            return PlainTextResponse("invalid signature", status_code=403)
        if not settings.outbound_voicemail_detection:
            return PlainTextResponse("ok")
        account_sid = str(params.get("AccountSid") or "")
        if settings.twilio_account_sid and account_sid and account_sid != settings.twilio_account_sid:
            return PlainTextResponse("invalid account", status_code=403)
        call_sid = safe_call_sid(params.get("CallSid"))
        if call_sid is None:
            return PlainTextResponse("missing call", status_code=400)
        alert_id = request.query_params.get("alert_id", "") or state.amd.alert_id_for(call_sid)
        await _handle_amd(
            state,
            call_sid=call_sid,
            answered_by=params.get("AnsweredBy", ""),
            alert_id=alert_id,
            sync_voice=False,
        )
        return PlainTextResponse("ok")

    @app.websocket("/twilio/media")
    async def twilio_media(websocket: WebSocket):
        state = _state(app)
        settings = state.settings
        query_token = websocket.query_params.get("token", "")
        # Twilio removes query strings from <Stream url> and delivers
        # <Parameter> values on the start event. Accept first so the
        # handshake returns 101. A close before accept is an HTTP 403,
        # which Twilio reports as error 31920 and then hangs up.
        await websocket.accept()
        token = ""
        try:
            query_claims = _stream_claims(settings, state.tokens, query_token) if query_token else None
            if query_token and query_claims is None:
                logger.warning("twilio media stream authentication failed")
                await _close_media(websocket, 1008)
                return
            try:
                start = await _read_twilio_start(websocket)
            except (TimeoutError, ConnectionError, WebSocketDisconnect):
                logger.warning("twilio media stream closed before authentication")
                await _close_media(websocket, 1008)
                return
            custom = start.get("customParameters")
            if not isinstance(custom, dict):
                custom = {}
            raw_custom = custom.get("token")
            custom_token = "" if raw_custom is None else str(raw_custom)
            if query_token and custom_token and not _tokens_match(query_token, custom_token):
                logger.warning("twilio media stream authentication failed")
                await _close_media(websocket, 1008)
                return
            if query_claims is not None:
                token = query_token
                claims = query_claims
            else:
                token = custom_token
                claims = _stream_claims(settings, state.tokens, token)
                if claims is None:
                    logger.warning("twilio media stream authentication failed")
                    await _close_media(websocket, 1008)
                    return
            alert = None
            if claims.get("aid"):
                alert = state.alerts.peek(str(claims.get("aid")))
                subject = normalize_e164(str(claims.get("sub") or ""))
                if alert is None or subject is None or normalize_e164(alert.to) != subject:
                    logger.warning("twilio media stream authentication failed")
                    await _close_media(websocket, 1008)
                    return
            config_error = settings.provider_config_error()
            if config_error:
                logger.warning("provider is not configured")
                await _close_media(websocket, 1011)
                return
            reservation = state.ledger.reserve_call()
            if reservation is None:
                call_sid = str(start.get("callSid") or "")
                try:
                    await complete_call(settings, state.http, call_sid)
                except Exception:
                    logger.warning("unable to complete call after cap")
                await _close_media(websocket, 1008)
                return
            call_sid = str(start.get("callSid") or "")
            sink = TwilioMediaSink(
                websocket,
                stream_sid=str(start.get("streamSid") or ""),
                call_sid=call_sid,
                hangup=lambda sid: complete_call(settings, state.http, sid),
            )
            try:
                await _conduct(
                    state,
                    surface="twilio",
                    direction=str(claims.get("dir") or "inbound"),
                    peer=str(claims.get("sub") or ""),
                    alert=alert,
                    sink=sink,
                    inbound=_twilio_frames(websocket),
                    reservation=reservation,
                    call_sid=call_sid,
                )
            finally:
                state.tokens.revoke(token)
                if alert is not None:
                    state.alerts.discard(alert.id)
        except Exception:
            logger.warning("twilio media stream ended")
            await _close_media(websocket, 1011)

    @app.websocket("/voice/stream")
    async def voice_stream(websocket: WebSocket):
        state = _state(app)
        settings = state.settings
        provided = websocket.query_params.get("key", "") or websocket.cookies.get("voice_key", "")
        if not _web_key_ok(settings, provided):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        config_error = settings.provider_config_error()
        if config_error:
            await websocket.send_json({"type": "error", "message": config_error})
            await websocket.close(code=1011)
            return
        reservation = state.ledger.reserve_call()
        if reservation is None:
            await websocket.send_json({"type": "error", "message": _DAILY_LIMIT_MESSAGE})
            await websocket.send_json({"type": "ended", "reason": "duration_cap"})
            await websocket.close(code=1008)
            return
        sink = BrowserSink(websocket, settings.provider, settings.active_model())
        runner_holder: dict[str, SessionRunner | None] = {"runner": None}
        caller_name = name_from_ha_headers(websocket.headers)

        async def inbound():
            async for chunk in _browser_frames(websocket, runner_holder):
                yield chunk

        # The runner is created inside _conduct, so mute frames need a handle.
        # Wrap the factory to capture it via the sink side-channel below.
        original_factory = state.provider_factory

        async def run():
            instructions = await instructions_with_entities(
                _session_instructions(settings, "browser", caller_name),
                state.ha,
                settings,
            )
            provider = original_factory(settings, "browser", instructions)
            runner = SessionRunner(
                provider=provider,
                codec=SurfaceCodec(settings.provider, "browser"),
                sink=sink,
                tools=lambda name, arguments: execute_tool(name, arguments, state.ha, settings),
                budget_seconds=reservation.seconds,
                greet_on_start=True,
                caller_name=caller_name,
                detail_logging=detail_logging_enabled(
                    log_transcripts=settings.log_transcripts,
                    log_level=settings.log_level,
                ),
            )
            runner_holder["runner"] = runner
            state._live_seq += 1
            live_id = state._live_seq
            started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            state.live[live_id] = {
                "direction": "browser",
                "peer": "browser",
                "provider": settings.provider,
                "started_at": started_at,
            }
            started = time.monotonic()
            outcome = "error"
            try:
                await runner.run(inbound())
                outcome = runner.stop_reason
            except Exception:
                logger.warning("browser session failed")
                outcome = "error"
            finally:
                elapsed = time.monotonic() - started
                try:
                    await sink.hangup()
                except Exception:
                    pass
                state.live.pop(live_id, None)
                state.ledger.commit(
                    reservation,
                    elapsed,
                    CallRecord(
                        direction="browser",
                        peer="browser",
                        started_at=started_at,
                        seconds=elapsed,
                        outcome=outcome,
                        provider=settings.provider,
                    ),
                )

        await run()


def _alert_for_amd(state: BridgeState, alert_id: str, call_sid: str):
    alert = state.alerts.peek(alert_id) if alert_id else None
    if alert is not None:
        return alert
    mapped = state.amd.alert_id_for(call_sid)
    if mapped:
        return state.alerts.peek(mapped)
    return None


def _amd_voice_twiml(state: BridgeState, call_sid: str, alert) -> str | None:
    phase = state.amd.phase(call_sid)
    if phase == PHASE_LEFT_MESSAGE:
        message = voicemail_speech(alert) if alert is not None else ""
        if message:
            return say_hangup_twiml(message)
        return hangup_twiml()
    if phase == PHASE_HUNG_UP:
        return hangup_twiml()
    if phase == PHASE_SUPPRESSED:
        return pause_twiml()
    return None


async def _close_twilio_session(state: BridgeState, call_sid: str, *, complete_call_on_close: bool) -> None:
    live = state.twilio_session(call_sid)
    if live is None:
        return
    sink = live.get("sink")
    runner = live.get("runner")
    if sink is not None and hasattr(sink, "complete_on_close"):
        sink.complete_on_close = complete_call_on_close
    if runner is not None:
        try:
            await runner.suppress_for_voicemail()
        except Exception:
            logger.warning("unable to suppress voicemail session")
        runner.request_stop("voicemail")


async def _handle_amd(
    state: BridgeState,
    *,
    call_sid: str,
    answered_by: str,
    alert_id: str,
    sync_voice: bool,
) -> str | None:
    """Apply an AMD verdict.

    When sync_voice is true, return TwiML for /twilio/voice instead of
    updating a live call. Async callbacks return None and use the REST API.
    """
    settings = state.settings
    answered = normalize_answered_by(answered_by)
    kind = classify_answered_by(answered)
    action = settings.outbound_voicemail_action
    label = amd_action_label(answered, action)
    logger.info("amd result=%s action=%s", answered or "missing", label)

    sid = safe_call_sid(call_sid)
    alert = _alert_for_amd(state, alert_id, sid or "")
    known = alert is not None or (sid is not None and bool(state.amd.alert_id_for(sid)))
    if not known:
        logger.info("amd result=%s action=ignored", answered or "missing")
        return None
    if sid is None:
        if not sync_voice:
            return None
        if kind in {"", "human"}:
            return None
        if kind == "fax" or action == ACTION_HANGUP or kind == "machine_start":
            if kind == "machine_start" and action != ACTION_HANGUP:
                return pause_twiml()
            return hangup_twiml()
        message = voicemail_speech(alert) if alert is not None else ""
        return say_hangup_twiml(message) if message else hangup_twiml()
    if alert_id:
        state.amd.remember_outbound(sid, alert_id)
    elif alert is not None:
        state.amd.remember_outbound(sid, alert.id)

    if kind in {"", "human"}:
        await state.amd.claim(sid, PHASE_HUMAN, alert_id=alert_id)
        return None

    if state.amd.already_finished(sid):
        if sync_voice:
            return _amd_voice_twiml(state, sid, alert)
        return None

    if kind == "machine_start":
        if action == ACTION_HANGUP:
            claimed = await state.amd.claim(sid, PHASE_HUNG_UP, alert_id=alert_id)
            if not claimed:
                return hangup_twiml() if sync_voice else None
            await _close_twilio_session(state, sid, complete_call_on_close=False)
            if sync_voice:
                return hangup_twiml()
            try:
                await complete_call(settings, state.http, sid)
            except Exception:
                logger.warning("amd hangup failed")
            return None
        claimed = await state.amd.claim(sid, PHASE_SUPPRESSED, alert_id=alert_id)
        if not claimed:
            return pause_twiml() if sync_voice else None
        live = state.twilio_session(sid)
        if live is not None:
            runner = live.get("runner")
            sink = live.get("sink")
            if sink is not None and hasattr(sink, "complete_on_close"):
                # Keep the call up until machine_end unless we pause below.
                sink.complete_on_close = False
            if runner is not None:
                await runner.suppress_for_voicemail()
        if sync_voice:
            return pause_twiml()
        if live is None:
            try:
                await update_call_twiml(settings, state.http, sid, pause_twiml())
            except Exception:
                logger.warning("amd pause failed")
        return None

    # machine_end_* or fax
    if kind == "fax" or action == ACTION_HANGUP:
        claimed = await state.amd.claim(sid, PHASE_HUNG_UP, alert_id=alert_id)
        if not claimed:
            return hangup_twiml() if sync_voice else None
        await _close_twilio_session(state, sid, complete_call_on_close=False)
        if sync_voice:
            return hangup_twiml()
        try:
            await complete_call(settings, state.http, sid)
        except Exception:
            logger.warning("amd hangup failed")
        return None

    claimed = await state.amd.claim(sid, PHASE_LEFT_MESSAGE, alert_id=alert_id)
    if not claimed:
        if sync_voice:
            return _amd_voice_twiml(state, sid, alert)
        return None
    message = voicemail_speech(alert) if alert is not None else ""
    twiml = say_hangup_twiml(message) if message else hangup_twiml()
    await _close_twilio_session(state, sid, complete_call_on_close=False)
    if sync_voice:
        return twiml
    try:
        await update_call_twiml(settings, state.http, sid, twiml)
    except Exception:
        logger.warning("amd voicemail update failed")
        try:
            await complete_call(settings, state.http, sid)
        except Exception:
            logger.warning("amd hangup after voicemail failure failed")
    return None


def _stream_claims(settings: Settings, issued: IssuedTokens, token: str) -> dict | None:
    if not token:
        return None
    claims = verify_stream_token(settings.twilio_auth_token, token)
    if claims is None or not issued.contains(token):
        return None
    return claims


def _tokens_match(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


async def _close_media(websocket: WebSocket, code: int) -> None:
    try:
        await websocket.close(code=code)
    except Exception:
        pass


async def _read_twilio_start(websocket: WebSocket, *, timeout: float | None = None) -> dict:
    budget = TWILIO_MEDIA_START_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=remaining)
        except TimeoutError as exc:
            raise TimeoutError("timed out waiting for the Twilio start event") from exc
        except WebSocketDisconnect as exc:
            raise ConnectionError("disconnected before start") from exc
        if message["type"] == "websocket.disconnect":
            raise ConnectionError("disconnected before start")
        text = message.get("text")
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        event = payload.get("event")
        if event == "start":
            start = payload.get("start") or {}
            if not isinstance(start, dict):
                raise ConnectionError("invalid start")
            return start
        if event in {"connected", "media"}:
            continue
    raise TimeoutError("timed out waiting for the Twilio start event")


async def _twilio_frames(websocket: WebSocket):
    while True:
        try:
            message = await websocket.receive()
        except WebSocketDisconnect:
            return
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        event = payload.get("event")
        if event == "stop":
            return
        if event != "media":
            continue
        encoded = (payload.get("media") or {}).get("payload")
        if not encoded:
            continue
        try:
            chunk = base64.b64decode(encoded)
        except Exception:
            continue
        if 0 < len(chunk) <= 65536:
            yield chunk


async def _browser_frames(websocket: WebSocket, runner_holder: dict):
    while True:
        try:
            message = await websocket.receive()
        except WebSocketDisconnect:
            return
        if message["type"] == "websocket.disconnect":
            return
        data = message.get("bytes")
        if data:
            if len(data) <= 65536:
                yield data
            continue
        text = message.get("text")
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        kind = payload.get("type")
        runner = runner_holder.get("runner")
        if kind == "stop":
            return
        if kind == "mute" and runner is not None:
            runner.muted = bool(payload.get("muted"))
