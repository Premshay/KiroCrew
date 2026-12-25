"""``GET /api/usage/limits``: how much of each subscription login's week is left.

One row per login, whatever its vendor. The edition's provider registry supplies the
logins it runs (``ProviderRegistry.account_limits``); Codex's row comes from the
rollout logs this gateway already reads. A login with no reading keeps its row with an
empty ``limits``, so an unread login never looks like an unused one.
"""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import web

from kiro_crew import sel as _sel_mod
from kiro_crew import vendor_limits
from kiro_crew.dashboard.handlers.codex_usage import read_codex_rate_limits
from kiro_crew.platform.context import current_context


def _codex_rows() -> list[dict[str, Any]]:
    """Codex's login as spawn routing reads it; a week that has reset leaves no limit."""
    reading = read_codex_rate_limits()
    if not reading or not reading.get("weekly"):
        return []
    accounts = vendor_limits.codex_quota(reading).get("accounts") or {}
    windows = (accounts.get(vendor_limits.DEFAULT_ACCOUNT) or {}).get("windows") or {}
    weekly = windows.get("weekly")
    if weekly is None:
        return [{"vendor": "codex", "account": "", "as_of": None, "limits": []}]
    limit = {
        "scope": "",
        "used_percent": weekly["used_pct"],
        "resets_at": weekly.get("resets_at"),
    }
    return [{"vendor": "codex", "account": "", "as_of": weekly.get("as_of"), "limits": [limit]}]


def _read() -> dict[str, Any]:
    edition = current_context().providers.account_limits() or {}
    return {
        "rows": [*edition.get("rows", ()), *_codex_rows()],
        "refreshing": edition.get("refreshing") is True,
    }


async def api_usage_limits(request: web.Request) -> web.Response:
    """Every login's weekly limits. Dashboard-only, like ``/api/usage/series``."""
    request_app = str(request.get("app", "") or "")
    if request_app:

        def _audit_denied() -> None:
            _sel_mod.sel().log_api_access(
                caller=request_app,
                operation="usage_limits",
                outcome="denied",
                source="app_isolation",
                error="dashboard-only endpoint",
            )

        await asyncio.to_thread(_audit_denied)
        return web.json_response({"error": "not found", "code": "not_found"}, status=404)
    return web.json_response(await asyncio.to_thread(_read))
