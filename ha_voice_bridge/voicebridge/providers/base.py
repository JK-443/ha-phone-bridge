"""Shared realtime-session connection loop."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import websockets


class ProviderError(Exception):
    pass


ALERT_SPEAK_INSTRUCTIONS = (
    "Speak the alert text out loud immediately, in one or two short sentences. "
    "Say the alert directly. Do not call any tools. Do not look anything up first. "
    "Do not greet. Do not ask a question."
)


@dataclass
class ToolCall:
    call_id: str
    name: str
    arguments: dict


@dataclass
class ProviderEvent:
    kind: str
    audio: bytes | None = None
    text: str | None = None
    role: str | None = None
    final: bool = False
    tool_call: ToolCall | None = None
    detail: str | None = None


def parse_tool_arguments(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw}
        if isinstance(parsed, dict):
            return parsed
        return {"_value": parsed}
    return {"_value": raw}


async def connect_websocket(url: str, headers: dict[str, str]):
    return await websockets.connect(
        url,
        additional_headers=headers or None,
        max_size=8 * 1024 * 1024,
        open_timeout=10,
    )


class RealtimeConnection:
    """WebSocket session. Subclasses own the provider message schema."""

    ready_timeout = 10.0

    def __init__(self, connector):
        self._connector = connector
        self._ws = None
        self._events: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._got_ready = False
        self._closed = False
        self._seen_tools: set[str] = set()
        self._tool_names: dict[str, str] = {}

    def opening_message(self) -> dict:
        raise NotImplementedError

    def is_ready_message(self, message: dict) -> bool:
        raise NotImplementedError

    def parse_message(self, message: dict) -> list[ProviderEvent]:
        raise NotImplementedError

    async def send_audio(self, payload: bytes) -> None:
        raise NotImplementedError

    async def commit_tool_result(self, call_id: str, name: str, result: dict) -> None:
        raise NotImplementedError

    async def speak(self, text: str) -> None:
        raise NotImplementedError

    async def announce_alert(self, text: str) -> None:
        await self.speak(text)

    async def greet(self, caller_name: str | None = None) -> None:
        raise NotImplementedError

    async def cancel(self) -> None:
        raise NotImplementedError

    async def start(self) -> None:
        try:
            self._ws = await self._connector()
            self._task = asyncio.create_task(self._reader())
            await self.send_json(self.opening_message())
            await asyncio.wait_for(self._ready.wait(), self.ready_timeout)
        except Exception:
            await self.close()
            raise
        if not self._got_ready:
            await self.close()
            raise ProviderError("realtime session was not ready")

    async def send_json(self, payload: dict) -> None:
        if self._ws is None:
            raise ProviderError("session is not connected")
        await self._ws.send(json.dumps(payload))

    async def close(self) -> None:
        self._closed = True
        socket = self._ws
        self._ws = None
        if socket is not None:
            try:
                await socket.close()
            except Exception:
                pass
        task = self._task
        self._task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def events(self):
        while True:
            event = await self._events.get()
            if event is None:
                return
            yield event

    async def _reader(self) -> None:
        try:
            while not self._closed and self._ws is not None:
                raw = await self._ws.recv()
                if raw is None:
                    break
                if isinstance(raw, bytes):
                    await self._events.put(ProviderEvent(kind="audio", audio=raw))
                    continue
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                if self.is_ready_message(message):
                    self._got_ready = True
                    self._ready.set()
                for event in self.parse_message(message):
                    if event.kind == "tool_call" and event.tool_call is not None:
                        call_id = event.tool_call.call_id
                        self._tool_names[call_id] = event.tool_call.name
                        if call_id in self._seen_tools:
                            continue
                        self._seen_tools.add(call_id)
                    await self._events.put(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._events.put(ProviderEvent(kind="error", detail=type(exc).__name__))
        finally:
            self._ready.set()
            await self._events.put(None)
