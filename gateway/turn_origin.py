"""Origin marker for turns Hermes starts itself (async-delegation notices, background-process
notifies, cron / heartbeat / worker wakes).

A client that mirrors a session's replies (the Kynver bridge) cannot tell a reply to a person's
message from a reply to a machine notice. Without this marker both land in the person's main chat.
The marker only classifies the turn for presentation routing; it grants nothing.
"""

from __future__ import annotations

from typing import Any, Optional

TURN_ORIGIN_SYSTEM_NOTICE = "system_notice"
TURN_ORIGIN_HEADER = "X-Hermes-Turn-Origin"
# Request-body field of the wake self-post; honoured only on an explicit authenticated session.
TURN_ORIGIN_BODY_FIELD = "hermes_turn_origin"
_KNOWN_ORIGINS = frozenset({TURN_ORIGIN_SYSTEM_NOTICE})


def parse_turn_origin(raw: Any) -> Optional[str]:
    """A request's declared origin, or None for anything but a known value (a person's turn)."""
    return raw if isinstance(raw, str) and raw in _KNOWN_ORIGINS else None


def turn_origin_metadata(event: Any) -> dict:
    """``{"turn_origin": "system_notice"}`` for a turn Hermes started itself, else ``{}``.

    ``internal`` is stamped only by the gateway's own producers (never inferred from inbound text),
    and a scheduled heartbeat is self-injected without being internal.
    """
    if getattr(event, "internal", False) or getattr(event, "_heartbeat_session_id", None):
        return {"turn_origin": TURN_ORIGIN_SYSTEM_NOTICE}
    return {}


def stamp_turn_origin(outcome: tuple, turn_origin: Optional[str]) -> tuple:
    """Carry a machine-started turn's origin on its ``(result, usage)`` so the HTTP layer can echo it."""
    result, usage = outcome
    if turn_origin and isinstance(result, dict):
        result = {**result, "turn_origin": turn_origin}
    return result, usage


def declared_turn_origin(body: dict, explicit_session: bool) -> dict:
    """``{"turn_origin": ...}`` run kwargs for a request that declares itself machine-started.

    Same trust edge as ``hermes_notification_category``: only a caller that passed the authenticated
    explicit-session gate (Hermes' own wake self-post) can classify a turn; otherwise the claim is ignored.
    """
    origin = parse_turn_origin(body.get(TURN_ORIGIN_BODY_FIELD)) if explicit_session else None
    return {"turn_origin": origin} if origin else {}


def turn_origin_headers(result: dict) -> dict:
    return {TURN_ORIGIN_HEADER: result["turn_origin"]} if result.get("turn_origin") else {}


def turn_origin_body(result: dict) -> dict:
    return {"hermes": {"turn_origin": result["turn_origin"]}} if result.get("turn_origin") else {}
