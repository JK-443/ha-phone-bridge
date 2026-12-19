from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient


@pytest.mark.asyncio
async def test_voice_page_is_mobile_ready_and_ingress_aware(application):
    transport = ASGITransport(app=application)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        page = await client.get("/")
        assert page.status_code == 200
        assert "Tap to talk" in page.text
        assert "<title>HA Phone Bridge</title>" in page.text
        assert "<h1>Phone Bridge</h1>" in page.text
        assert 'base href="/"' in page.text
        assert "manifest.webmanifest" in page.text
        manifest = await client.get("/static/manifest.webmanifest")
        assert manifest.status_code == 200
        assert manifest.json()["name"] == "HA Phone Bridge"
        assert manifest.json()["short_name"] == "Phone Bridge"
        health = await client.get("/api/health")
        assert health.json()["provider"] == "openai"
        assert health.json()["model"] == "gpt-realtime-2.1-mini"
        status = await client.get("/api/status")
        assert status.status_code == 200
        assert status.json()["daily_minutes_limit"] == 30
        style = await client.get("/static/styles.css")
        assert style.status_code == 200

        ingress = await client.get("/", headers={"X-Ingress-Path": "/api/hassio_ingress/abc"})
        assert 'base href="/api/hassio_ingress/abc/"' in ingress.text


@pytest.mark.asyncio
async def test_voice_page_requires_the_optional_key(settings):
    from voicebridge.main import create_app

    app = create_app(settings.model_copy(update={"web_shared_secret": "panel-key"}))
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        locked = await client.get("/")
        assert locked.status_code == 401
        denied = await client.get("/api/status")
        assert denied.status_code == 401
        opened = await client.get("/?key=panel-key")
        assert opened.status_code == 200
        assert "voice_key" in opened.headers["set-cookie"]
        allowed = await client.get("/api/status")
        assert allowed.status_code == 200
