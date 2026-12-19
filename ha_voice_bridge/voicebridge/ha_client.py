"""Small Home Assistant REST client for the supervisor proxy or a dev URL."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx

AREA_TEMPLATE = (
    "{% set ns = namespace(rows=[]) %}"
    "{% for area_id in areas() %}"
    "{% set name = area_name(area_id) %}"
    "{% for entity in area_entities(area_id) %}"
    "{% set ns.rows = ns.rows + [name ~ '||' ~ entity] %}"
    "{% endfor %}{% endfor %}"
    "{{ ns.rows | join('\\n') }}"
)


class HAError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_area_rows(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "||" not in line:
            continue
        name, entity = line.split("||", 1)
        entity = entity.strip()
        if entity:
            mapping[entity] = name.strip()
    return mapping


class HAClient:
    def __init__(self, api_base: str, token: str, client: httpx.AsyncClient | None = None):
        self.api_base = api_base.rstrip("/")
        self.token = token
        self._client = client

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        headers = self._headers()
        extra = kwargs.pop("headers", None)
        if extra:
            headers.update(extra)
        timeout = kwargs.pop("timeout", 15)
        url = f"{self.api_base}{path}"
        if self._client is not None:
            return await self._client.request(method, url, headers=headers, timeout=timeout, **kwargs)
        async with httpx.AsyncClient() as client:
            return await client.request(method, url, headers=headers, timeout=timeout, **kwargs)

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code >= 400:
            detail = (response.text or response.reason_phrase or "request failed")[:300]
            raise HAError(response.status_code, detail)

    async def get_states(self, *, timeout: float = 15) -> list[dict]:
        response = await self._request("GET", "/states", timeout=timeout)
        self._raise_for_status(response)
        payload = response.json()
        if not isinstance(payload, list):
            raise HAError(502, "unexpected states payload")
        return payload

    async def get_state(self, entity_id: str) -> dict:
        response = await self._request("GET", f"/states/{entity_id}")
        if response.status_code == 404:
            raise HAError(404, f"{entity_id} was not found")
        self._raise_for_status(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise HAError(502, "unexpected state payload")
        return payload

    async def get_history(self, entity_id: str, hours: int) -> list[dict]:
        start = datetime.now(timezone.utc) - timedelta(hours=hours)
        stamp = start.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        response = await self._request(
            "GET",
            f"/history/period/{stamp}",
            params={
                "filter_entity_id": entity_id,
                "minimal_response": "1",
                "no_attributes": "1",
            },
        )
        self._raise_for_status(response)
        payload = response.json()
        if isinstance(payload, list) and payload and isinstance(payload[0], list):
            return [item for item in payload[0] if isinstance(item, dict)]
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    async def render_template(self, template: str, *, timeout: float = 15) -> str:
        response = await self._request("POST", "/template", json={"template": template}, timeout=timeout)
        self._raise_for_status(response)
        content_type = response.headers.get("content-type", "")
        if "json" in content_type:
            body = response.json()
            if isinstance(body, str):
                return body
        return response.text

    async def call_service(self, domain: str, service: str, data: dict) -> list[dict]:
        response = await self._request("POST", f"/services/{domain}/{service}", json=data)
        self._raise_for_status(response)
        if not response.content:
            return []
        payload = response.json()
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        return []

    async def get_services(self, *, timeout: float = 15) -> list[dict]:
        response = await self._request("GET", "/services", timeout=timeout)
        self._raise_for_status(response)
        payload = response.json()
        if not isinstance(payload, list):
            raise HAError(502, "unexpected services payload")
        return [item for item in payload if isinstance(item, dict)]
