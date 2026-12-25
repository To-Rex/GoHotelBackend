"""MCP serveri — tashqi AI ilova (Claude, ChatGPT, ...) uchun asboblar.

Ichki yordamchi bilan bir xil qatlam ustida ishlaydi (services/ai):
har o'qish va har amal — xodimning O'Z huquqi bilan bajarilgan oddiy API
so'rovi (`executor.call_api`), ya'ni ruxsatlar, filial chegarasi, ish
vaqti va smena talabi API'ning o'zida tekshiriladi. O'qish yo'llari va
yozish registri ham o'sha (`catalog`): o'chirish, sozlamalar, xodimlar va
ruxsatlar bu yerdan umuman mavjud emas.

Yordamchidan farqi: amalni xodim saytda emas, AI ilovaning o'zida
tasdiqlaydi (asbob "yozuvchi" deb belgilangan), shuning uchun yozish
alohida ruxsat — filial sozlamasi VA xodimning roziligi bilan ochiladi.
Shaxsiy hujjat ma'lumotlari (pasport, PINFL, ...) har doim yashiriladi.

Transport: Streamable HTTP, holatsiz — har so'rovga bitta JSON javob.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.application.services.ai import catalog, results
from app.application.services.ai.actions_service import (
    ActionRejected,
    AiActionService,
    _error_text,
    compact_result,
    prepare_body,
)
from app.application.services.ai.executor import call_api
from app.application.services.mcp_oauth import Access
from app.core.config import settings

logger = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "gohotel", "title": "GoHotel", "version": "1.0.0"}
#: Bitta javobdagi matn chegarasi (AI ilovalar katta javobni kesadi)
MAX_CHARS = 40_000

INSTRUCTIONS = (
    "GoHotel is a hotel management system (bookings, rooms, guests, payments, expenses, shop, "
    "shifts, housekeeping, reports). You act as the signed-in employee and can only do what "
    "their role allows. Start with `whoami`. To read data: `find_api` -> `describe_api` -> "
    "`api_get`. To change something: `find_api` with kind=action -> `describe_api` -> "
    "`api_action`. Never invent ids: look them up first. Dates are YYYY-MM-DD in the hotel's "
    "local time, money is in UZS.\n\n"
    "A 403 means the employee's role does not allow it: say so, do not look for workarounds. "
    "Deleting data, settings, employees and permissions are not available here. Passport and "
    "other identity-document fields are always masked (***). Before `api_action`, tell the user "
    "exactly what will change and with which values. Answer in the user's language (Uzbek, "
    "Russian or English)."
)

_PATH = {"type": "string", "description": 'API path from find_api, e.g. "/reservations" or "/rooms/{id}"'}

TOOLS: tuple[dict, ...] = (
    {
        "name": "whoami",
        "title": "Who am I",
        "description": "The signed-in employee: name, role, hotel, branch, permissions, whether changes "
                       "are allowed, and the hotel's current local date and time. Call this first.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "find_api",
        "title": "Find an endpoint",
        "description": "Search GoHotel API endpoints by words (English path words work best; Uzbek and "
                       "Russian words such as bron, xona, to'lov, xarajat, смена also work). Returns "
                       "method, path, a short description and query parameters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What you are looking for, e.g. \"available rooms\""},
                "kind": {"type": "string", "enum": ["any", "read", "action"],
                         "description": "read = GET only, action = changes only (default any)"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "describe_api",
        "title": "Describe an endpoint",
        "description": "Query parameters, path parameters and body fields (name, type, required) of one "
                       "endpoint. Call it before api_get with filters and always before api_action.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH"], "description": "Default GET"},
                "path": _PATH,
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "api_get",
        "title": "Read data",
        "description": "Read data with a GET request as the signed-in employee. Large lists are cut: "
                       "use the endpoint's filters and paging parameters (see describe_api) to narrow.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _PATH,
                "params": {"type": "object", "description": "Query parameters", "additionalProperties": True},
            },
            "required": ["path"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "api_action",
        "title": "Make a change",
        "description": "Perform one allowed action (create or edit a booking, check-in/out, take a payment, "
                       "record an expense, shop sale, housekeeping task, room status, message, ...) as the "
                       "signed-in employee. Only actions returned by find_api kind=action are accepted; "
                       "nothing can be deleted. The change is real and immediate — confirm the details "
                       "with the user first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                "path": _PATH,
                "body": {"type": "object", "description": "JSON body (fields from describe_api)",
                         "additionalProperties": True},
                "params": {"type": "object", "description": "Query parameters", "additionalProperties": True},
            },
            "required": ["method", "path"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
                        "openWorldHint": False},
    },
)

WRITE_TOOLS = ("api_action",)


def tools_for(access: Access) -> list[dict]:
    return [t for t in TOOLS if access.write or t["name"] not in WRITE_TOOLS]


def _j(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def format_result(data: Any, total: str | None = None) -> str:
    """API javobi AI uchun: maxfiy va shaxsiy maydonlar yashiriladi, katta
    ro'yxat sig'adigan qatorlargacha kesiladi (nechta qolgani aytiladi)."""
    data = results.mask(data, True)
    rows, meta = results.extract_rows(data)
    if rows is None:
        text = _j({"data": data})
        if len(text) > MAX_CHARS:
            text = _j({"truncated": True, "note": "Response too large; narrow the request.",
                       "data_start": text[:MAX_CHARS]})
        return text
    kept, size = [], 0
    for row in rows:
        size += len(_j(row)) + 1
        if size > MAX_CHARS and kept:
            break
        kept.append(row)
    payload: dict = {"returned_rows": len(kept), "rows": kept}
    if total and total.isdigit():
        payload["total_count"] = int(total)
    if len(kept) < len(rows):
        payload["truncated"] = True
        payload["note"] = (
            f"Only the first {len(kept)} of {len(rows)} rows are shown. Narrow with filters or "
            "paging parameters (describe_api)."
        )
    if meta:
        payload["meta"] = meta
    return _j(payload)


def _local_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(minutes=settings.APP_TZ_OFFSET_MINUTES)


async def _whoami(access: Access, args: dict) -> tuple[str, bool]:
    now = _local_now()
    return _j({
        "user": access.user_name,
        "role": "administrator" if access.user_type == "ADMIN" else "employee",
        "permissions": "all (administrator)" if access.user_type == "ADMIN" else access.permissions,
        "hotel": access.hotel_name,
        "branch": access.branch_name,
        "access": "read and change" if access.write else "read only",
        "local_date": now.date().isoformat(),
        "local_time": now.strftime("%H:%M"),
        "currency": "UZS",
    }), False


async def _find_api(access: Access, args: dict) -> tuple[str, bool]:
    kind = args.get("kind") or "any"
    found = catalog.search(str(args.get("query") or ""), limit=12, include_writes=access.write and kind != "read")
    if kind == "action":
        found = [ep for ep in found if ep.method != "GET"]
    note = None
    if not found:
        note = "Nothing found; try other words (English path words work best)."
        if kind == "action" and not access.write:
            note = "This connection is read-only: changes are not available."
    return _j({"endpoints": [catalog.endpoint_line(ep) for ep in found], **({"note": note} if note else {})}), False


async def _describe_api(access: Access, args: dict) -> tuple[str, bool]:
    ep = catalog.describe(str(args.get("method") or "GET"), str(args.get("path") or ""))
    if ep is None or (ep.method != "GET" and not access.write):
        return _j({"error": "Endpoint not found or not available. Use find_api."}), True
    line = catalog.endpoint_line(ep, with_body=True)
    line["path_params"] = [p["name"] for p in ep.params if p["in"] == "path"]
    return _j(line), False


def _params(args: dict) -> dict:
    raw = args.get("params")
    return {k: v for k, v in raw.items() if k != "hotel_id"} if isinstance(raw, dict) else {}


async def _api_get(access: Access, args: dict) -> tuple[str, bool]:
    path = catalog.normalize_path(str(args.get("path") or ""))
    if not catalog.is_readable(path) or catalog.describe("GET", path) is None:
        return _j({"error": f"GET {path} is not available. Use find_api to find an allowed endpoint."}), True
    if not catalog.read_allowed(path, access.ctx):
        return _j({"error": "HTTP 403 — outside this employee's role; do not look for workarounds"}), True
    res = await call_api("GET", catalog.canonical_path("GET", path), access.auth, params=_params(args))
    if not res.ok:
        return _j({"error": f"HTTP {res.status}", "detail": res.detail[:400]}), True
    return format_result(res.data, res.headers.get("x-total-count")), False


async def _api_action(access: Access, args: dict) -> tuple[str, bool]:
    if not access.write:
        return _j({"error": "This connection is read-only. Changes need the hotel to allow them and the "
                            "employee to reconnect with changes allowed."}), True
    body = args.get("body")
    if body is not None and not isinstance(body, dict):
        return _j({"error": "body must be a JSON object"}), True
    try:
        spec, groups, canonical = AiActionService(None).validate_proposal(
            str(args.get("method") or ""), str(args.get("path") or "")
        )
    except ActionRejected as exc:
        return _j({"error": str(exc)}), True
    clean = prepare_body(spec, canonical, groups, body, access.branch_id)
    res = await call_api(spec.method, canonical, access.auth, params=_params(args), body=clean or None)
    await _audit(access, spec, canonical, res.status)
    if not res.ok:
        return _j({"error": _error_text(res.status, res.detail)[:600], "status": res.status}), True
    return _j({"ok": True, "action": spec.title, "result": compact_result(results.mask(res.data, True))}), False


async def _audit(access: Access, spec: catalog.ActionSpec, path: str, status: int) -> None:
    """AI ilova bajargan har amal audit jurnalida (kim, qaysi ilova, nima)."""
    try:
        from app.application.services.audit_service import AuditService
        from app.core.database import _get_session_factory

        async with _get_session_factory()() as session:
            await AuditService(session).log_action(
                hotel_id=access.hotel_id,
                user_id=access.user_id,
                action="MCP_ACTION",
                entity_type="mcp",
                entity_id=access.grant_id,
                new_values={"client": access.client_name, "action": spec.key, "title": spec.title,
                            "method": spec.method, "path": path, "status": status},
                user_agent=f"MCP: {access.client_name}"[:200],
            )
            await session.commit()
    except Exception:  # noqa: BLE001
        logger.warning("MCP amalini audit jurnaliga yozib bo'lmadi", exc_info=True)


_HANDLERS = {
    "whoami": _whoami,
    "find_api": _find_api,
    "describe_api": _describe_api,
    "api_get": _api_get,
    "api_action": _api_action,
}


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


async def handle(message: Any, access: Access) -> dict | None:
    """Bitta JSON-RPC xabari. Javob kerak bo'lmasa (bildirishnoma) — None."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method, msg_id = message.get("method"), message.get("id")
    if not isinstance(method, str) or "id" not in message:
        return None  # bildirishnoma yoki mijozning javobi
    params = message.get("params") if isinstance(message.get("params"), dict) else {}

    if method == "initialize":
        wanted = params.get("protocolVersion")
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools_for(access)}}
    if method == "tools/call":
        handler = _HANDLERS.get(params.get("name"))
        args = params.get("arguments")
        if handler is None:
            return _error(msg_id, -32602, f"Unknown tool: {params.get('name')}")
        if args is not None and not isinstance(args, dict):
            return _error(msg_id, -32602, "arguments must be an object")
        try:
            text, is_error = await handler(access, args or {})
        except Exception as exc:  # noqa: BLE001
            logger.exception("MCP asbobi xatosi (%s)", params.get("name"))
            text, is_error = _j({"error": f"Internal error: {type(exc).__name__}"}), True
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "content": [{"type": "text", "text": text}], "isError": is_error,
        }}
    return _error(msg_id, -32601, f"Method not found: {method}")
