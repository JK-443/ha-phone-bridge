"""Full-duplex session loop shared by the browser and Twilio surfaces."""

from __future__ import annotations

import asyncio
import logging

from voicebridge.audio import SurfaceCodec
from voicebridge.twilio_security import GOODBYE_TEXT

logger = logging.getLogger(__name__)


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
        sleeper=None,
        goodbye_grace: float = 3.0,
    ):
        self.provider = provider
        self.codec = codec
        self.sink = sink
        self.tools = tools
        self.budget_seconds = max(0.0, float(budget_seconds))
        self.alert_text = alert_text
        self._sleep = sleeper or asyncio.sleep
        self.goodbye_grace = max(0.0, float(goodbye_grace))
        self.stop_reason = "completed"
        self.response_active = False
        self.muted = False
        self._stop = asyncio.Event()
        self._cancelled_tools: set[str] = set()
        self._tool_lock = asyncio.Lock()

    def request_stop(self, reason: str) -> None:
        if self.stop_reason == "completed":
            self.stop_reason = reason
        self._stop.set()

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
        if self.alert_text:
            try:
                await self.provider.speak(self.alert_text)
            except Exception:
                logger.warning("alert injection failed")
        tasks = [
            asyncio.create_task(self._pump_in(inbound), name="voice-in"),
            asyncio.create_task(self._pump_events(), name="voice-events"),
            asyncio.create_task(self._watchdog(), name="voice-cap"),
        ]
        try:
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
            await self._safe_ended()
            try:
                await self.provider.close()
            except Exception:
                logger.warning("provider close failed")

    async def handle_event(self, event) -> None:
        if event.kind == "tool_cancelled" and event.detail:
            self._cancelled_tools.add(event.detail)
            return
        if event.kind in {"response_started", "audio"}:
            self.response_active = True
        if event.kind == "audio" and event.audio:
            outbound = self.codec.outbound(event.audio)
            if outbound:
                await self.sink.audio(outbound)
        elif event.kind == "transcript" and event.text:
            await self.sink.transcript(event.role or "assistant", event.text, bool(event.final))
        elif event.kind in {"speech_started", "interrupted"}:
            await self._barge_in()
        elif event.kind == "response_done":
            self.response_active = False
        elif event.kind == "tool_call" and event.tool_call is not None:
            await self._run_tool(event.tool_call)
        elif event.kind == "error":
            detail = (event.detail or "").lower()
            if "cancel" in detail or "no active response" in detail:
                return
            await self._safe_status(event.detail or "The voice provider reported an error.")
            self.request_stop("provider_error")

    async def _barge_in(self) -> None:
        try:
            await self.sink.barge_in()
        except Exception:
            logger.warning("barge-in clear failed")
        if self.response_active:
            self.response_active = False
            try:
                await self.provider.cancel()
            except Exception:
                logger.warning("response cancel failed")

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
            try:
                await self.provider.commit_tool_result(tool_call.call_id, tool_call.name, result)
            except Exception:
                logger.warning("tool result delivery failed")

    async def _pump_in(self, inbound) -> None:
        try:
            async for chunk in inbound:
                if self._stop.is_set():
                    return
                if self.muted or not chunk:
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
