"""correlation-router - conversation affinity routing for Hermes Agent gateways.

In a multi-channel deployment an agent session that sends a message to a Matrix
room through a raw client-API call (curl, a script, any tool) does not own the
replies: the Matrix adapter opens them in the room's own session and the
initiating session never learns that an answer arrived. This plugin repairs the
correlation with zero core changes, using only the public plugin surface:

- ``post_tool_call`` scans watched tool calls (default: ``terminal``) for
  outbound Matrix room ids and records ``room id -> initiating session key`` in
  the plugin's profile-scoped durable sidecar state (``ctx.state``; TTL, no
  memory-graph involvement).
- ``pre_gateway_dispatch`` inspects each inbound event; when its Matrix
  ``chat_id`` matches a live mapping the text is re-injected into the
  initiating session through ``ctx.inject_message`` with a
  ``[matrix - room - from sender]`` prefix and the channel-default routing is
  skipped. This includes messages authored by humans in that room: a direct
  reply is still delivered to the session that started the conversation.
- Everything fails open. A cross-profile refusal, a closed injection gate
  (``plugins.entries.<id>.allow_gateway_injection``) or a dispatch failure
  falls back to the channel's own session; observer errors never raise into
  the host.

Echo safety (a reply loop must be impossible): events marked ``internal``,
events carrying this plugin's injection metadata, and events authored by the
gateway's own Matrix user id are never intercepted. The platform adapters
already drop self-authored messages before dispatch, so the plugin-level check
is defense in depth, not the only line.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

PLUGIN_NAME = "correlation-router"
STATE_KEY = "mappings"
DEFAULT_TTL_HOURS = 72.0
MAX_MAPPINGS = 512
DEFAULT_WATCH_TOOLS: tuple[str, ...] = ("terminal",)
DEFAULT_PREFIX = "[matrix - {room} - from {sender}]"

# Matrix room IDs: "!" localpart ":" server-name [":" port]. The localpart keeps
# the characters the Matrix spec allows there; server names keep hostname
# characters. Only IDs are mapped - "#alias:server" forms are resolved
# server-side and never appear as an inbound chat_id.
_ROOM_ID_RE = re.compile(r"![A-Za-z0-9._=/+-]+:[A-Za-z0-9.-]+(?::\d+)?")

INJECTION_METADATA_FLAG = "hermes_plugin_injection"
MATRIX_PLATFORM = "matrix"
SKIP_ACTION = "skip"
SKIP_REASON = PLUGIN_NAME


def extract_room_ids(text: str) -> list[str]:
    """Matrix room ids mentioned in *text*, first-seen order, deduplicated."""
    if not isinstance(text, str) or "!" not in text:
        return []
    seen: set[str] = set()
    rooms: list[str] = []
    for match in _ROOM_ID_RE.finditer(text):
        room = match.group(0)
        if room not in seen:
            seen.add(room)
            rooms.append(room)
    return rooms


@dataclass(frozen=True)
class RouterSettings:
    """Plugin settings resolved once at registration; bad values fall back to defaults."""

    ttl_seconds: float = DEFAULT_TTL_HOURS * 3600.0
    watch_tools: frozenset[str] = frozenset(DEFAULT_WATCH_TOOLS)
    prefix: str = DEFAULT_PREFIX
    own_matrix_user_ids: frozenset[str] = frozenset()


class MappingStore:
    """Room-to-initiating-session mappings in the plugin's durable sidecar state.

    *state* is anything with ``get(key, default)`` / ``set(key, value)`` (the
    host ``PluginState``); all storage faults degrade to a miss so a corrupt or
    quota-bound sidecar can never take the gateway's inbound path down.
    """

    def __init__(
        self,
        state: Any,
        *,
        ttl_seconds: float = DEFAULT_TTL_HOURS * 3600.0,
        max_entries: int = MAX_MAPPINGS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._state = state
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = max(1, int(max_entries))
        self._clock = clock

    def record(self, room_id: str, session_key: str, *, chat_type: str = "") -> bool:
        """Record or refresh one mapping. Refreshing moves the room's TTL window."""
        if not room_id or not session_key:
            return False
        now = self._clock()
        try:
            data = self._drop_expired(self._read(), now)
            data[room_id] = {
                "session_key": session_key,
                "chat_type": chat_type,
                "recorded_at": now,
            }
            data = self._enforce_cap(data)
            self._write(data)
            return True
        except Exception as exc:  # storage fault: the outbound observer stays silent
            logger.warning("correlation-router: mapping record failed (fail-open): %s", exc)
            return False

    def lookup(self, room_id: str) -> Optional[dict[str, Any]]:
        """The live mapping for *room_id*; ``None`` when absent or expired.

        An expired hit is purged on the spot, so a room that stops correlating
        stops occupying state.
        """
        if not room_id:
            return None
        now = self._clock()
        try:
            data = self._read()
            entry = data.get(room_id)
            if entry is None:
                return None
            if not isinstance(entry, dict) or not self._entry_live(entry, now):
                data.pop(room_id, None)
                self._write(data)
                return None
            return dict(entry)
        except Exception as exc:  # storage fault: treat as a miss, never as a route
            logger.warning("correlation-router: mapping lookup failed (fail-open): %s", exc)
            return None

    def purge(self) -> int:
        """Drop every expired mapping; returns how many were removed."""
        now = self._clock()
        try:
            data = self._read()
            live = self._drop_expired(data, now)
            removed = len(data) - len(live)
            if removed:
                self._write(live)
            return removed
        except Exception as exc:
            logger.warning("correlation-router: mapping purge failed (fail-open): %s", exc)
            return 0

    def _read(self) -> dict[str, dict[str, Any]]:
        raw = self._state.get(STATE_KEY, {})
        if not isinstance(raw, dict):
            return {}
        return {key: value for key, value in raw.items() if isinstance(value, dict)}

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        self._state.set(STATE_KEY, data)

    def _entry_live(self, entry: dict[str, Any], now: float) -> bool:
        recorded_at = entry.get("recorded_at")
        return (
            isinstance(recorded_at, (int, float))
            and (now - float(recorded_at)) < self._ttl_seconds
        )

    def _drop_expired(
        self, data: dict[str, dict[str, Any]], now: float
    ) -> dict[str, dict[str, Any]]:
        return {
            key: value for key, value in data.items()
            if isinstance(value, dict) and self._entry_live(value, now)
        }

    def _enforce_cap(
        self, data: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Keep the newest *max_entries* mappings (oldest evicted first)."""
        if len(data) <= self._max_entries:
            return data
        ranked = sorted(
            data.items(),
            key=lambda item: item[1].get("recorded_at", 0.0),
            reverse=True,
        )
        return dict(ranked[: self._max_entries])


def bound_session_key() -> str:
    """The session key bound to the current turn context; "" when none is bound.

    ``bound_session_key()`` (``gateway/session_context.py``) returns the route
    key of the session whose turn is running - the key ``ctx.inject_message``
    accepts as its keyed target.
    """
    try:
        from gateway.session_context import bound_session_key as host_bound_session_key

        return host_bound_session_key() or ""
    except Exception:  # not running inside a session context (probe, odd host)
        return ""


def load_settings(ctx: Any) -> RouterSettings:
    """Resolve settings from ``plugins.entries.<id>.settings.*`` with safe fallbacks."""
    ttl_hours = DEFAULT_TTL_HOURS
    try:
        raw_ttl = ctx.get_config("ttl_hours", DEFAULT_TTL_HOURS)
        if isinstance(raw_ttl, (int, float)) and raw_ttl > 0:
            ttl_hours = float(raw_ttl)
        else:
            logger.warning("correlation-router: ignoring non-positive ttl_hours=%r", raw_ttl)
    except Exception as exc:
        logger.warning("correlation-router: ttl_hours read failed, using default: %s", exc)

    watch_tools = DEFAULT_WATCH_TOOLS
    try:
        raw_watch = ctx.get_config("watch_tools", list(DEFAULT_WATCH_TOOLS))
        names = tuple(
            name.strip() for name in raw_watch
            if isinstance(name, str) and name.strip()
        ) if isinstance(raw_watch, list) else ()
        if names:
            watch_tools = names
    except Exception as exc:
        logger.warning("correlation-router: watch_tools read failed, using default: %s", exc)

    prefix = DEFAULT_PREFIX
    try:
        raw_prefix = ctx.get_config("prefix", DEFAULT_PREFIX)
        if isinstance(raw_prefix, str) and raw_prefix:
            raw_prefix.format(room="r", sender="s")  # validate placeholders
            prefix = raw_prefix
    except Exception as exc:
        logger.warning(
            "correlation-router: prefix read failed or malformed, using default: %s", exc
        )

    own_ids: frozenset[str] = frozenset()
    try:
        raw_ids = ctx.get_config("own_matrix_user_ids", [])
        if isinstance(raw_ids, list):
            own_ids = frozenset(
                str(item).strip().lower() for item in raw_ids if str(item).strip()
            )
    except Exception as exc:
        logger.warning("correlation-router: own_matrix_user_ids read failed: %s", exc)

    return RouterSettings(
        ttl_seconds=ttl_hours * 3600.0,
        watch_tools=frozenset(watch_tools),
        prefix=prefix,
        own_matrix_user_ids=own_ids,
    )


def _tag(value: str) -> str:
    """Privacy-safe log token for a room id or session key (gateway logs are shareable)."""
    if not value:
        return "-"
    import hashlib

    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]


def make_outbound_recorder(store: MappingStore, settings: RouterSettings) -> Callable[..., None]:
    """``post_tool_call`` observer: record watched tool calls' outbound Matrix room ids.

    The whole ``args`` payload is scanned (JSON-serialized), so both a terminal
    ``curl`` command line and a structured send tool's arguments are covered.
    """

    def on_post_tool_call(**kwargs: Any) -> None:
        try:
            if kwargs.get("tool_name") not in settings.watch_tools:
                return
            args = kwargs.get("args")
            if not isinstance(args, dict) or not args:
                return
            try:
                import json

                blob = json.dumps(args, ensure_ascii=False, default=str)
            except Exception:
                blob = str(args)
            rooms = extract_room_ids(blob)
            if not rooms:
                return
            session_key = bound_session_key()
            if not session_key:
                logger.debug(
                    "correlation-router: outbound room(s) seen without a bound session key; "
                    "no mapping recorded"
                )
                return
            for room_id in rooms:
                if store.record(room_id, session_key):
                    logger.info(
                        "correlation-router: outbound room %s -> initiating session %s",
                        _tag(room_id), _tag(session_key),
                    )
        except Exception:  # observer: never break the tool call that fed us
            logger.warning("correlation-router: post_tool_call observer failed", exc_info=True)

    return on_post_tool_call


def _looks_like_matrix_adapter(adapter: Any) -> bool:
    platform = getattr(adapter, "platform", None)
    value = getattr(platform, "value", platform)
    if isinstance(value, str) and value.lower() == MATRIX_PLATFORM:
        return True
    return "matrix" in type(adapter).__module__.lower()


def _iter_matrix_adapters(gateway: Any) -> Iterator[Any]:
    """Live Matrix adapters reachable through the hook's ``gateway`` kwarg (read-only)."""
    if gateway is None:
        return
    holders: list[Any] = [getattr(gateway, "adapters", None)]
    profile_map = getattr(gateway, "_profile_adapters", None)
    if isinstance(profile_map, dict):
        holders.extend(profile_map.values())
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for adapter in holder.values():
            if _looks_like_matrix_adapter(adapter):
                yield adapter


def is_own_matrix_sender(
    gateway: Any, sender: str, settings: RouterSettings
) -> bool:
    """True when *sender* is one of this gateway's own Matrix user ids (case-insensitive).

    Own-id sources: configured ``own_matrix_user_ids`` plus the ``_user_id`` of
    every live Matrix adapter. An unresolvable own id is never assumed - the
    adapters already drop self-authored events, so a false negative here costs
    nothing, while a false positive would drop real replies.
    """
    if not sender:
        return False
    candidates = set(settings.own_matrix_user_ids)
    for adapter in _iter_matrix_adapters(gateway):
        own = str(getattr(adapter, "_user_id", "") or "").strip().lower()
        if own:
            candidates.add(own)
    return sender.strip().lower() in candidates


def make_inbound_router(
    ctx: Any, store: MappingStore, settings: RouterSettings
) -> Callable[..., Optional[dict[str, str]]]:
    """``pre_gateway_dispatch`` gate: matched room replies are re-injected home and skipped.

    Return contract (host contract, ``gateway/run_inbound_hooks.py``):
    ``{"action": "skip"}`` drops the event from channel-default routing; ``None``
    allows it. Every refusal path returns ``None`` - fail-open to the channel
    session.
    """

    def on_pre_gateway_dispatch(
        event: Any = None, gateway: Any = None, session_store: Any = None, **kwargs: Any
    ) -> Optional[dict[str, str]]:
        del session_store, kwargs
        try:
            source = getattr(event, "source", None)
            if source is None or getattr(event, "internal", False):
                return None
            metadata = getattr(event, "metadata", None)
            if isinstance(metadata, dict) and metadata.get(INJECTION_METADATA_FLAG):
                return None  # this plugin's own injections must never re-enter routing
            platform = getattr(getattr(source, "platform", None), "value", "")
            if platform != MATRIX_PLATFORM:
                return None

            room_id = str(getattr(source, "chat_id", "") or "")
            hit = store.lookup(room_id)
            if hit is None:
                return None
            session_key = str(hit.get("session_key", "") or "")
            if not session_key or room_id in session_key:
                # Absent or self-referential mapping: normal routing already lands here.
                return None

            sender = str(getattr(source, "user_id", "") or "")
            if is_own_matrix_sender(gateway, sender, settings):
                logger.info(
                    "correlation-router: own-echo not intercepted (room %s)", _tag(room_id)
                )
                return None

            text = str(getattr(event, "text", "") or "")
            room_label = str(getattr(source, "chat_name", None) or room_id)
            try:
                prefix = settings.prefix.format(room=room_label, sender=sender or "unknown")
            except Exception:
                prefix = DEFAULT_PREFIX.format(room=room_label, sender=sender or "unknown")
            content = f"{prefix} {text}".strip()

            injected = False
            try:
                injected = bool(ctx.inject_message(content, session_key=session_key))
            except Exception as exc:
                logger.warning(
                    "correlation-router: inject_message raised (fail-open): %s", exc
                )
            if injected:
                logger.info(
                    "correlation-router: room %s reply re-routed to initiating session %s",
                    _tag(room_id), _tag(session_key),
                )
                return {"action": SKIP_ACTION, "reason": SKIP_REASON}

            # Cross-profile refusal, closed injection gate, dead gateway - all land here:
            # the channel's own session keeps the message.
            logger.info(
                "correlation-router: injection refused, falling back to channel session "
                "(room %s)", _tag(room_id),
            )
            return None
        except Exception:  # the policy gate must never break dispatch
            logger.warning(
                "correlation-router: pre_gateway_dispatch failed (fail-open)", exc_info=True
            )
            return None

    return on_pre_gateway_dispatch


def register(ctx: Any) -> None:
    """Plugin entry point: resolve settings and register both gateway hooks."""
    settings = load_settings(ctx)
    store = MappingStore(ctx.state, ttl_seconds=settings.ttl_seconds)
    ctx.register_hook("post_tool_call", make_outbound_recorder(store, settings))
    ctx.register_hook("pre_gateway_dispatch", make_inbound_router(ctx, store, settings))
    logger.info(
        "correlation-router active: ttl=%.1fh watch_tools=%s",
        settings.ttl_seconds / 3600.0, sorted(settings.watch_tools),
    )
