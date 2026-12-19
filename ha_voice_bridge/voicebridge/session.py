"""Full-duplex session loop shared by the browser and Twilio surfaces."""

from __future__ import annotations

import asyncio
import json
import logging
import re

from voicebridge.audio import SurfaceCodec
from voicebridge.callers import pickup_greeting_instruction
from voicebridge.twilio_security import GOODBYE_TEXT

logger = logging.getLogger(__name__)

_SECRET_KEY = re.compile(
    r"(token|api[_-]?key|secret|password|passwd|authorization|credential|access[_-]?token|refresh[_-]?token|pin|code)$",
    re.IGNORECASE,
)
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|token|secret|password|authorization)\b(\s*[:=]\s*)(\S+)"
)
_SECRET_LEAVES = frozenset(
    {"token", "secret", "password", "pin", "code", "api_key", "apikey", "authorization"}
)


def detail_logging_enabled(*, log_transcripts: bool, log_level: str) -> bool:
    return bool(log_transcripts) or str(log_level or "").strip().lower() == "debug"


def sanitize_text(text: str, limit: int = 500) -> str:
    cleaned = _SK_RE.sub("sk-[redacted]", str(text or ""))
    cleaned = _BEARER_RE.sub("Bearer [redacted]", cleaned)
    cleaned = _ASSIGN_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        return cleaned[: limit - 1].rstrip() + "…"
    return cleaned


def _secret_key(key: str) -> bool:
    folded = str(key or "").strip().replace("-", "_")
    if _SECRET_KEY.search(folded):
        return True
    leaf = folded.split(".")[-1].casefold()
    return leaf in _SECRET_LEAVES


def sanitize_for_log(value, depth: int = 0):
    """Copy tool arguments for the log with secret-shaped fields removed."""
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        cleaned = {}
        for key, item in list(value.items())[:40]:
            if _secret_key(str(key)):
                cleaned[str(key)] = "[redacted]"
            else:
                cleaned[str(key)] = sanitize_for_log(item, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_for_log(item, depth + 1) for item in list(value)[:20]]
    if isinstance(value, str):
        return sanitize_text(value, limit=300)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize_text(str(value), limit=200)


def compact_tool_outcome(result: dict | None) -> str:
    if not isinstance(result, dict):
        return "ok=false"
    parts = [f"ok={str(bool(result.get('ok'))).lower()}"]
    if result.get("blocked"):
        parts.append(f"blocked={result.get('code') or 'true'}")
    elif "count" in result:
        parts.append(f"count={result.get('count')}")
    elif result.get("error"):
        parts.append("error=" + sanitize_text(str(result.get("error")), limit=160))
    elif result.get("action"):
        parts.append(f"action={result.get('action')}")
    return " ".join(parts)


class SessionRunner:
    def __init__(
        self,
        *,
        provider,
        codec: SurfaceCodec,
        sink,
        tools,
        budget_seconds: float,
        alert_text: str | None = None,
        greet_on_start: bool = False,
        caller_name: str | None = None,
        sleeper=None,
        goodbye_grace: float = 3.0,
        detail_logging: bool = False,
        alert_audio_timeout: float = 8.0,
    ):
        self.provider = provider
        self.codec = codec
        self.sink = sink
        self.tools = tools
        self.budget_seconds = max(0.0, float(budget_seconds))
        self.alert_text = alert_text
        self.greet_on_start = bool(greet_on_start)
        self.caller_name = caller_name
        self._sleep = sleeper or asyncio.sleep
        self.goodbye_grace = max(0.0, float(goodbye_grace))
        self.detail_logging = bool(detail_logging)
        self.alert_audio_timeout = max(0.0, float(alert_audio_timeout))
        self.stop_reason = "completed"
        self.response_active = False
        self.muted = False
        self._drop_audio = False
        self._stop = asyncio.Event()
        self._cancelled_tools: set[str] = set()
        self._tool_lock = asyncio.Lock()
        self._tool_tasks: set[asyncio.Task] = set()
        self._protect_alert = bool(alert_text)
        self._hold_inbound = bool(alert_text)
        self._alert_audio_sent = False
        self._alert_reinjected = False
        self._first_audio_logged = False
        self.suppressed = False

    def request_stop(self, reason: str) -> None:
        if self.stop_reason == "completed":
            self.stop_reason = reason
        self._stop.set()

    async def suppress_for_voicemail(self) -> None:
        """Stop Jarvis talking to a greeting without ending the Twilio call."""
        self.suppressed = True
        self.muted = True
        self._drop_audio = True
        self.response_active = False
        try:
            await self.sink.barge_in()
        except Exception:
            logger.warning("voicemail barge-in clear failed")
        try:
            await self.provider.cancel()
        except Exception:
            logger.warning("voicemail response cancel failed")

    async def run(self, inbound) -> None:
        try:
            await self.provider.start()
        except Exception as exc:
            logger.warning("provider start failed: %s", type(exc).__name__)
            self.stop_reason = "provider_error"
            await self._safe_status("The voice provider could not start.")
            await self._safe_ended()
            return
        await self._safe_started()
        tasks = [
            asyncio.create_task(self._pump_in(inbound), name="voice-in"),
            asyncio.create_task(self._pump_events(), name="voice-events"),
            asyncio.create_task(self._watchdog(), name="voice-cap"),
        ]
        if self.alert_text:
            tasks.append(asyncio.create_task(self._watch_alert_audio(), name="voice-alert"))
        try:
            if self.alert_text:
                try:
                    await self._inject_alert()
                except Exception:
                    logger.warning("alert injection failed")
                    self._release_alert_hold()
            elif self.greet_on_start:
                try:
                    await self._inject_greeting()
                except Exception:
                    logger.warning("initial greeting failed")
            await self._stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.warning("session task ended with an error")
            pending = list(self._tool_tasks)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await self._safe_ended()
            try:
                await self.provider.close()
            except Exception:
                logger.warning("provider close failed")

    async def handle_event(self, event) -> None:
        if event.kind == "tool_cancelled" and event.detail:
            self._cancelled_tools.add(event.detail)
            return
        if event.kind in {"speech_started", "interrupted"}:
            if self.suppressed:
                return
            await self._barge_in()
            return
        if event.kind == "response_started":
            self.response_active = True
            await self._resume_output()
            return
        if event.kind == "audio" and event.audio:
            if self._drop_audio or self.suppressed:
                return
            self.response_active = True
            outbound = self.codec.outbound(event.audio)
            if outbound:
                await self.sink.audio(outbound)
                if not self._first_audio_logged:
                    logger.info("call lifecycle first tts audio sent")
                    self._first_audio_logged = True
                if self._protect_alert:
                    self._alert_audio_sent = True
            return
        if event.kind == "transcript" and event.text:
            await self.sink.transcript(event.role or "assistant", event.text, bool(event.final))
            if self.detail_logging and event.final:
                logger.info(
                    "transcript role=%s text=%s",
                    event.role or "assistant",
                    sanitize_text(event.text),
                )
            return
        if event.kind == "response_done":
            self.response_active = False
            logger.info("call lifecycle response done")
            await self._resume_output()
            if self._protect_alert and self._alert_audio_sent:
                self._release_alert_hold()
            return
        if event.kind == "tool_call" and event.tool_call is not None:
            if self._protect_alert and not self._alert_audio_sent:
                logger.info("call lifecycle ignored tool call until alert spoken")
                task = asyncio.create_task(
                    self._refuse_early_alert_tool(event.tool_call),
                    name="voice-alert-tool",
                )
                self._tool_tasks.add(task)
                task.add_done_callback(self._tool_tasks.discard)
                return
            task = asyncio.create_task(self._run_tool(event.tool_call), name="voice-tool")
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)
            return
        if event.kind == "error":
            detail = (event.detail or "").lower()
            if "cancel" in detail or "no active response" in detail:
                return
            await self._safe_status(event.detail or "The voice provider reported an error.")
            self.request_stop("provider_error")

    async def _barge_in(self) -> None:
        if self._protect_alert:
            logger.info("call lifecycle barge-in ignored until alert spoken")
            return
        was_playing = self.response_active
        logger.info("call lifecycle barge-in triggered")
        if was_playing:
            self._drop_audio = True
            self.response_active = False
        try:
            await self.sink.barge_in()
        except Exception:
            logger.warning("barge-in clear failed")
        if was_playing:
            try:
                await self.provider.cancel()
            except Exception:
                logger.warning("response cancel failed")
        elif not self._drop_audio:
            # The caller spoke while nothing was playing. Clear any leftover
            # phone buffer, then let the next reply through.
            await self._resume_output()

    async def _resume_output(self) -> None:
        if self.suppressed:
            return
        self._drop_audio = False
        resume = getattr(self.sink, "resume_audio", None)
        if resume is None:
            return
        try:
            await resume()
        except Exception:
            logger.warning("resume playback failed")

    async def _run_tool(self, tool_call) -> None:
        if tool_call.call_id in self._cancelled_tools:
            return
        async with self._tool_lock:
            if tool_call.call_id in self._cancelled_tools:
                return
            try:
                result = await self.tools(tool_call.name, tool_call.arguments)
            except Exception as exc:
                result = {"ok": False, "error": type(exc).__name__}
            if self.detail_logging:
                logger.info(
                    "tool name=%s args=%s outcome=%s",
                    tool_call.name,
                    json.dumps(
                        sanitize_for_log(tool_call.arguments),
                        ensure_ascii=True,
                        default=str,
                        separators=(",", ":"),
                    ),
                    compact_tool_outcome(result),
                )
            try:
                await self.provider.commit_tool_result(tool_call.call_id, tool_call.name, result)
            except Exception:
                logger.warning("tool result delivery failed")

    async def _pump_in(self, inbound) -> None:
        try:
            async for chunk in inbound:
                if self._stop.is_set():
                    return
                if self.muted or not chunk or self._hold_inbound:
                    continue
                payload = self.codec.inbound(chunk)
                if payload:
                    await self.provider.send_audio(payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("inbound audio failed")
            self.request_stop("audio_error")
            return
        if self.stop_reason == "completed":
            self.stop_reason = "remote_hangup"
        self._stop.set()

    async def _pump_events(self) -> None:
        try:
            async for event in self.provider.events():
                if self._stop.is_set():
                    return
                await self.handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("provider event pump failed")
            self.request_stop("provider_error")

    async def _inject_alert(self) -> None:
        logger.info("call lifecycle outbound alert injected")
        announce = getattr(self.provider, "announce_alert", None)
        if callable(announce):
            await announce(self.alert_text)
        else:
            await self.provider.speak(self.alert_text)

    async def _inject_greeting(self) -> None:
        greet = getattr(self.provider, "greet", None)
        if greet is not None:
            try:
                await greet(self.caller_name)
            except TypeError:
                await greet()
            return
        await self.provider.speak(pickup_greeting_instruction(self.caller_name))

    def _release_alert_hold(self) -> None:
        self._protect_alert = False
        self._hold_inbound = False

    async def _reinject_alert_if_needed(self) -> None:
        if not self._protect_alert or self._alert_audio_sent or self._alert_reinjected:
            if self._protect_alert and not self._alert_audio_sent and self._alert_reinjected:
                self._release_alert_hold()
            return
        self._alert_reinjected = True
        logger.info("call lifecycle alert audio missing, reinjecting")
        try:
            await self._inject_alert()
        except Exception:
            logger.warning("alert reinjection failed")
            self._release_alert_hold()

    async def _refuse_early_alert_tool(self, tool_call) -> None:
        try:
            await self.provider.commit_tool_result(
                tool_call.call_id,
                tool_call.name,
                {
                    "ok": False,
                    "error": "Speak the alert out loud first. Do not call tools yet.",
                },
            )
        except Exception:
            logger.warning("tool result delivery failed")

    async def _watch_alert_audio(self) -> None:
        try:
            await asyncio.sleep(self.alert_audio_timeout)
            if self._stop.is_set() or not self._protect_alert or self._alert_audio_sent:
                return
            await self._reinject_alert_if_needed()
            await asyncio.sleep(self.alert_audio_timeout)
            if self._stop.is_set() or self._alert_audio_sent:
                return
            if self._protect_alert:
                logger.info("call lifecycle alert audio still missing, releasing inbound")
                self._release_alert_hold()
        except asyncio.CancelledError:
            raise

    async def _watchdog(self) -> None:
        try:
            await self._sleep(self.budget_seconds)
            if self._stop.is_set():
                return
            if self.goodbye_grace > 0:
                try:
                    await self.provider.speak(GOODBYE_TEXT)
                except Exception:
                    logger.warning("goodbye prompt failed")
                await self._sleep(self.goodbye_grace)
        except asyncio.CancelledError:
            raise
        if not self._stop.is_set():
            self.request_stop("duration_cap")

    async def _safe_started(self) -> None:
        try:
            await self.sink.started(
                {
                    "output_rate": self.codec.output_rate,
                    "output_encoding": self.codec.output_encoding,
                }
            )
        except Exception:
            logger.warning("sink start failed")

    async def _safe_ended(self) -> None:
        try:
            await self.sink.ended(self.stop_reason)
        except Exception:
            logger.warning("sink end failed")

    async def _safe_status(self, message: str) -> None:
        try:
            await self.sink.status_message(message)
        except Exception:
            pass
