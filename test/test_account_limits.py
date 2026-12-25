"""``GET /api/usage/limits``: the edition's logins plus Codex's, for the dashboard only."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import kiro_crew.dashboard.handlers.account_limits as limits_mod
import kiro_crew.sel as sel_mod
from kiro_crew.platform.defaults import DefaultProviderRegistry

CLAUDE = {
    "vendor": "claude",
    "account": "Personal",
    "as_of": 1.0,
    "limits": [{"scope": "", "used_percent": 28.0, "resets_at": 2.0}],
}
CODEX = {
    "captured_at": "1970-01-01T00:00:05Z",
    "source_mtime": 9.0,
    "weekly": {"used_percent": 100.0, "resets_at": 7},
}


async def _get(app_name: str = "") -> tuple[int, dict]:
    app = web.Application()

    @web.middleware
    async def stamp_app(request, handler):
        request["app"] = app_name
        return await handler(request)

    app.middlewares.append(stamp_app)
    app.router.add_get("/api/usage/limits", limits_mod.api_usage_limits)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/usage/limits")
        return resp.status, await resp.json()


def _serve(monkeypatch, providers, codex) -> None:
    monkeypatch.setattr(limits_mod, "current_context", lambda: SimpleNamespace(providers=providers))
    monkeypatch.setattr(limits_mod, "read_codex_rate_limits", lambda: codex)


@pytest.mark.asyncio
async def test_edition_logins_and_codex_share_one_list(monkeypatch):
    edition = SimpleNamespace(account_limits=lambda: {"rows": [CLAUDE], "refreshing": True})
    _serve(monkeypatch, edition, CODEX)

    status, body = await _get()

    assert status == 200
    assert body["refreshing"] is True
    assert body["rows"] == [
        CLAUDE,
        {
            "vendor": "codex",
            "account": "",
            "as_of": 5.0,
            "limits": [{"scope": "", "used_percent": 100.0, "resets_at": 7}],
        },
    ]


@pytest.mark.asyncio
async def test_codex_week_that_has_reset_keeps_its_row_without_a_share(monkeypatch):
    stale = {**CODEX, "weekly": {**CODEX["weekly"], "stale": True}}
    _serve(monkeypatch, DefaultProviderRegistry(), stale)

    _, body = await _get()

    assert body["rows"] == [{"vendor": "codex", "account": "", "as_of": None, "limits": []}]


@pytest.mark.asyncio
@pytest.mark.parametrize("codex", [None, {"five_hour": {"used_percent": 3.0}, "weekly": None}])
async def test_public_edition_without_a_codex_week_has_no_rows(monkeypatch, codex):
    _serve(monkeypatch, DefaultProviderRegistry(), codex)

    assert await _get() == (200, {"rows": [], "refreshing": False})


@pytest.mark.asyncio
async def test_app_token_is_refused_as_not_found_and_audited(monkeypatch):
    audits: list[dict] = []
    monkeypatch.setattr(
        sel_mod, "sel", lambda: SimpleNamespace(log_api_access=lambda **kw: audits.append(kw))
    )

    status, body = await _get(app_name="some-app")

    assert (status, body["code"]) == (404, "not_found")
    assert [(a["caller"], a["operation"], a["outcome"]) for a in audits] == [
        ("some-app", "usage_limits", "denied")
    ]
