"""Hook-behaviour unit tests for correlation-router.

Covers the adjudicated contract with fakes only (no host imports): routing hit,
fail-open on every refusal, echo defense layers, and the outbound recorder.
All identities are RFC 2606 example domains and synthetic ids.
"""

from __future__ import annotations

import sys
import unittest
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _plugin_loader import load_plugin  # noqa: E402  (path-bootstrap import)

cr = load_plugin()


class Platform(Enum):
    MATRIX = "matrix"
    FEISHU = "feishu"
    LOCAL = "local"


@dataclass
class FakeSource:
    platform: Platform
    chat_id: str
    chat_type: str = "group"
    user_id: Optional[str] = None
    chat_name: Optional[str] = None


@dataclass
class FakeEvent:
    source: Any
    text: str = "the counterpart replied"
    internal: bool = False
    metadata: dict = field(default_factory=dict)


class FakeCtx:
    """PluginContext stand-in recording inject_message calls."""

    def __init__(self, result: Any = True) -> None:
        self.result = result
        self.calls: list[dict[str, Any]] = []

    def inject_message(self, content: str, role: str = "user", **kwargs: Any) -> bool:
        self.calls.append({"content": content, "role": role, **kwargs})
        if isinstance(self.result, Exception):
            raise self.result
        return bool(self.result)


class MemoryState:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    def get(self, key: str, default: object = None) -> object:
        return self.data.get(key, default)

    def set(self, key: str, value: object) -> None:
        self.data[key] = value


ROOM = "!corr01:example.org"
SESSION = "agent:main:feishu:dm:9001"
DEFAULT_SETTINGS = cr.RouterSettings()
ROUTE_SETTINGS = cr.RouterSettings(prefix="[matrix - {room} - from {sender}]")


def routed_store(room: str = ROOM, session_key: str = SESSION) -> cr.MappingStore:
    store = cr.MappingStore(MemoryState())
    store.record(room, session_key)
    return store


def dispatch(router: Any, event: Any, gateway: Any = None) -> Any:
    return router(event=event, gateway=gateway, session_store=None)


class InboundRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ctx = FakeCtx(result=True)
        self.router = cr.make_inbound_router(self.ctx, routed_store(), ROUTE_SETTINGS)

    def test_hit_skips_and_reinjects_with_prefix(self) -> None:
        event = FakeEvent(
            source=FakeSource(Platform.MATRIX, ROOM, user_id="@carol:example.org", chat_name="Ops"),
            text="deploy finished",
        )
        result = dispatch(self.router, event)
        self.assertEqual(result, {"action": "skip", "reason": "correlation-router"})
        self.assertEqual(len(self.ctx.calls), 1)
        call = self.ctx.calls[0]
        self.assertEqual(call["session_key"], SESSION)
        self.assertIn("[matrix - Ops - from @carol:example.org]", call["content"])
        self.assertIn("deploy finished", call["content"])

    def test_room_label_falls_back_to_room_id(self) -> None:
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM, user_id="@carol:example.org"))
        dispatch(self.router, event)
        expected_prefix = f"[matrix - {ROOM} - from @carol:example.org]"
        self.assertIn(expected_prefix, self.ctx.calls[0]["content"])

    def test_hook_never_raises_on_hostile_source(self) -> None:
        class ExplodingSource:
            @property
            def platform(self) -> Any:
                raise AssertionError("source access exploded")

        event = FakeEvent(source=ExplodingSource())
        self.assertIsNone(dispatch(self.router, event))
        self.assertEqual(self.ctx.calls, [])

    def test_miss_allows_without_injection(self) -> None:
        event = FakeEvent(source=FakeSource(Platform.MATRIX, "!unknown:example.net"))
        self.assertIsNone(dispatch(self.router, event))
        self.assertEqual(self.ctx.calls, [])

    def test_non_matrix_allows(self) -> None:
        event = FakeEvent(source=FakeSource(Platform.FEISHU, "oc_chat"))
        self.assertIsNone(dispatch(self.router, event))
        self.assertEqual(self.ctx.calls, [])

    def test_internal_events_pass_through(self) -> None:
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM), internal=True)
        self.assertIsNone(dispatch(self.router, event))
        self.assertEqual(self.ctx.calls, [])

    def test_own_injection_metadata_passes_through(self) -> None:
        event = FakeEvent(
            source=FakeSource(Platform.MATRIX, ROOM),
            metadata={cr.INJECTION_METADATA_FLAG: True},
        )
        self.assertIsNone(dispatch(self.router, event))
        self.assertEqual(self.ctx.calls, [])

    def test_sourceless_event_passes_through(self) -> None:
        self.assertIsNone(dispatch(self.router, FakeEvent(source=None)))
        self.assertEqual(self.ctx.calls, [])

    def test_own_sender_is_not_intercepted(self) -> None:
        class FakeMatrixAdapter:
            platform = Platform.MATRIX
            _user_id = "@hermes-bot:example.org"

        gateway = type("GW", (), {})()
        gateway.adapters = {Platform.MATRIX: FakeMatrixAdapter()}
        event = FakeEvent(
            source=FakeSource(Platform.MATRIX, ROOM, user_id="@HERMES-bot:example.org")
        )
        self.assertIsNone(dispatch(self.router, event, gateway=gateway))
        self.assertEqual(self.ctx.calls, [])

    def test_configured_own_user_ids_are_honoured(self) -> None:
        settings = cr.RouterSettings(
            own_matrix_user_ids=frozenset({"@relay:example.org"})
        )
        ctx = FakeCtx(result=True)
        router = cr.make_inbound_router(ctx, routed_store(), settings)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM, user_id="@relay:example.org"))
        self.assertIsNone(dispatch(router, event))
        self.assertEqual(ctx.calls, [])

    def test_self_referential_mapping_allows_normal_routing(self) -> None:
        store = routed_store(session_key=f"agent:main:matrix:group:{ROOM}")
        ctx = FakeCtx(result=True)
        router = cr.make_inbound_router(ctx, store, ROUTE_SETTINGS)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM))
        self.assertIsNone(dispatch(router, event))
        self.assertEqual(ctx.calls, [])

    def test_inject_refusal_fails_open_to_channel_session(self) -> None:
        ctx = FakeCtx(result=False)  # closed gate / cross-profile refusal shape
        router = cr.make_inbound_router(ctx, routed_store(), ROUTE_SETTINGS)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM))
        self.assertIsNone(dispatch(router, event))  # None = normal routing
        self.assertEqual(len(ctx.calls), 1)  # injection was attempted exactly once

    def test_inject_exception_fails_open(self) -> None:
        ctx = FakeCtx(result=RuntimeError("host gone"))
        router = cr.make_inbound_router(ctx, routed_store(), ROUTE_SETTINGS)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM))
        self.assertIsNone(dispatch(router, event))

    def test_store_fault_fails_open(self) -> None:
        class BrokenState(MemoryState):
            def get(self, key: str, default: object = None) -> object:
                raise RuntimeError("corrupt")

        ctx = FakeCtx(result=True)
        router = cr.make_inbound_router(ctx, cr.MappingStore(BrokenState()), ROUTE_SETTINGS)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM))
        self.assertIsNone(dispatch(router, event))
        self.assertEqual(ctx.calls, [])

    def test_expired_mapping_stops_interception(self) -> None:
        clock_stop = {"now": 1_000.0}
        store = cr.MappingStore(MemoryState(), ttl_seconds=50.0, clock=lambda: clock_stop["now"])
        store.record(ROOM, SESSION)
        clock_stop["now"] += 51.0
        ctx = FakeCtx(result=True)
        router = cr.make_inbound_router(ctx, store, ROUTE_SETTINGS)
        event = FakeEvent(source=FakeSource(Platform.MATRIX, ROOM))
        self.assertIsNone(dispatch(router, event))
        self.assertEqual(ctx.calls, [])


class OutboundRecorderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = MemoryState()
        self.store = cr.MappingStore(self.state)
        self.settings = DEFAULT_SETTINGS

    def recorder(self, settings: Optional[cr.RouterSettings] = None) -> Any:
        return cr.make_outbound_recorder(self.store, settings or self.settings)

    def test_terminal_curl_is_recorded_with_bound_session(self) -> None:
        original = cr.bound_session_key
        cr.bound_session_key = lambda: SESSION
        try:
            self.recorder()(
                tool_name="terminal",
                args={"command": (
                    "curl -X PUT 'https://matrix.example.com/"
                    "!send01:example.org/send/m.tx?access_token=FAKE' -d '{}'"
                )},
                result='{"event_id": "$x"}',
            )
        finally:
            cr.bound_session_key = original
        hit = self.store.lookup("!send01:example.org")
        self.assertEqual(hit["session_key"], SESSION)

    def test_non_watched_tool_is_ignored(self) -> None:
        original = cr.bound_session_key
        cr.bound_session_key = lambda: SESSION
        try:
            self.recorder()(tool_name="read_file", args={"path": "!x:example.org"}, result="ok")
        finally:
            cr.bound_session_key = original
        self.assertIsNone(self.store.lookup("!x:example.org"))

    def test_custom_watch_tools_config(self) -> None:
        settings = cr.RouterSettings(watch_tools=frozenset({"matrix_send"}))
        original = cr.bound_session_key
        cr.bound_session_key = lambda: SESSION
        try:
            self.recorder(settings)(
                tool_name="matrix_send", args={"room": "!via-tool:example.org"}, result="ok"
            )
        finally:
            cr.bound_session_key = original
        self.assertIsNotNone(self.store.lookup("!via-tool:example.org"))

    def test_no_bound_session_records_nothing(self) -> None:
        original = cr.bound_session_key
        cr.bound_session_key = lambda: ""
        try:
            self.recorder()(
                tool_name="terminal", args={"command": "curl !lonely:example.org"}, result="ok"
            )
        finally:
            cr.bound_session_key = original
        self.assertIsNone(self.store.lookup("!lonely:example.org"))

    def test_observer_never_raises(self) -> None:
        self.assertIsNone(self.recorder()(tool_name="terminal", args="not-a-dict", result=None))
        self.assertIsNone(self.recorder()(tool_name="terminal", args=None, result=None))
        self.assertIsNone(self.recorder()())


class LoadSettingsTests(unittest.TestCase):
    class Ctx:
        def __init__(self, config: dict) -> None:
            self._config = config

        def get_config(self, key: str, default: Any = None) -> Any:
            return self._config.get(key, default)

    def test_defaults_when_unconfigured(self) -> None:
        settings = cr.load_settings(self.Ctx({}))
        self.assertEqual(settings.ttl_seconds, cr.DEFAULT_TTL_HOURS * 3600.0)
        self.assertEqual(settings.watch_tools, frozenset({"terminal"}))
        self.assertEqual(settings.prefix, cr.DEFAULT_PREFIX)

    def test_overrides_and_fallbacks(self) -> None:
        settings = cr.load_settings(self.Ctx({
            "ttl_hours": 1.5,
            "watch_tools": ["terminal", "send_matrix"],
            "prefix": "[{room} <- {sender}]",
            "own_matrix_user_ids": ["@me:example.org", " "],
        }))
        self.assertEqual(settings.ttl_seconds, 5400.0)
        self.assertEqual(settings.watch_tools, frozenset({"terminal", "send_matrix"}))
        self.assertEqual(settings.prefix, "[{room} <- {sender}]")
        self.assertEqual(settings.own_matrix_user_ids, frozenset({"@me:example.org"}))

    def test_bad_values_fall_back(self) -> None:
        settings = cr.load_settings(self.Ctx({
            "ttl_hours": -3,
            "watch_tools": ["", "   "],
            "prefix": "[broken {nope}]",
        }))
        self.assertEqual(settings.ttl_seconds, cr.DEFAULT_TTL_HOURS * 3600.0)
        self.assertEqual(settings.watch_tools, frozenset({"terminal"}))
        self.assertEqual(settings.prefix, cr.DEFAULT_PREFIX)


if __name__ == "__main__":
    unittest.main()
