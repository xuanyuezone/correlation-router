"""Mapping-store lifecycle unit tests for correlation-router.

Every fixture uses RFC 2606 reserved example domains and synthetic room ids -
no real homeservers, tokens or endpoints.
"""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _plugin_loader import load_plugin  # noqa: E402  (path-bootstrap import)

cr = load_plugin()


class FakeState:
    """Minimal PluginState stand-in with the same get/set surface and failure knobs."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.fail_get = False
        self.fail_set = False

    def get(self, key: str, default: object = None) -> object:
        if self.fail_get:
            raise RuntimeError("corrupt sidecar (fixture)")
        return self.data.get(key, default)

    def set(self, key: str, value: object) -> None:
        if self.fail_set:
            raise RuntimeError("quota exceeded (fixture)")
        self.data[key] = value


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_store(
    state: FakeState | None = None,
    clock: FakeClock | None = None,
    ttl_seconds: float = cr.DEFAULT_TTL_HOURS * 3600.0,
    max_entries: int = cr.MAX_MAPPINGS,
) -> tuple[cr.MappingStore, FakeState, FakeClock]:
    state = state or FakeState()
    clock = clock or FakeClock()
    store = cr.MappingStore(
        state, ttl_seconds=ttl_seconds, max_entries=max_entries, clock=clock
    )
    return store, state, clock


class ExtractRoomIdsTests(unittest.TestCase):
    def test_plain_room_id(self) -> None:
        self.assertEqual(
            cr.extract_room_ids("curl https://matrix.example.com/!abc123:example.org/send"),
            ["!abc123:example.org"],
        )

    def test_room_id_in_json_body(self) -> None:
        body = '{"room_id":"!xYz_9=:example.com","text":"hi"}'
        self.assertEqual(cr.extract_room_ids(body), ["!xYz_9=:example.com"])

    def test_shell_escaped_bang(self) -> None:
        self.assertEqual(
            cr.extract_room_ids(r"curl .../\!abc:example.org/send -d '{}"),
            ["!abc:example.org"],
        )

    def test_server_with_port(self) -> None:
        self.assertEqual(
            cr.extract_room_ids("!room:test.example.org:8448"),
            ["!room:test.example.org:8448"],
        )

    def test_deduplicates_first_seen_order(self) -> None:
        text = "!b:example.org then !a:example.com again !b:example.org"
        self.assertEqual(cr.extract_room_ids(text), ["!b:example.org", "!a:example.com"])

    def test_non_room_bang_is_ignored(self) -> None:
        self.assertEqual(cr.extract_room_ids("echo !important; history -d !53"), [])

    def test_alias_form_is_not_mapped(self) -> None:
        self.assertEqual(cr.extract_room_ids("#alias:example.com"), [])

    def test_empty_or_non_string(self) -> None:
        self.assertEqual(cr.extract_room_ids(""), [])
        self.assertEqual(cr.extract_room_ids("no bang here"), [])


class MappingStoreLifecycleTests(unittest.TestCase):
    def test_record_then_lookup_hit(self) -> None:
        store, _, _ = make_store()
        self.assertTrue(store.record("!r1:example.org", "agent:main:feishu:dm:10001"))
        hit = store.lookup("!r1:example.org")
        self.assertIsNotNone(hit)
        self.assertEqual(hit["session_key"], "agent:main:feishu:dm:10001")
        self.assertEqual(hit["chat_type"], "")

    def test_record_requires_both_halves(self) -> None:
        store, state, _ = make_store()
        self.assertFalse(store.record("", "agent:main:feishu:dm:10001"))
        self.assertFalse(store.record("!r:example.org", ""))
        self.assertEqual(state.data, {})

    def test_refresh_moves_ttl_window_and_wins(self) -> None:
        store, _, clock = make_store()
        store.record("!r:example.org", "agent:main:feishu:dm:old")
        clock.advance(3600.0)
        store.record("!r:example.org", "agent:main:feishu:dm:new")
        self.assertEqual(store.lookup("!r:example.org")["session_key"], "agent:main:feishu:dm:new")

    def test_ttl_expiry_miss_and_lazy_purge(self) -> None:
        ttl = 3600.0
        store, state, clock = make_store(ttl_seconds=ttl)
        store.record("!r:example.org", "agent:main:feishu:dm:10001")
        clock.advance(ttl - 1.0)
        self.assertIsNotNone(store.lookup("!r:example.org"))
        clock.advance(2.0)  # now past the window recorded at t=1000
        self.assertIsNone(store.lookup("!r:example.org"))
        self.assertNotIn("!r:example.org", state.data[cr.STATE_KEY])

    def test_corrupt_entry_shape_is_expired_not_fatal(self) -> None:
        state = FakeState()
        state.data[cr.STATE_KEY] = {"!bad:example.org": "not-a-dict"}
        store, _, _ = make_store(state=state)
        self.assertIsNone(store.lookup("!bad:example.org"))

    def test_purge_removes_only_expired(self) -> None:
        ttl = 100.0
        store, state, clock = make_store(ttl_seconds=ttl)
        store.record("!old:example.org", "agent:main:feishu:dm:1")
        clock.advance(60.0)
        store.record("!fresh:example.com", "agent:main:feishu:dm:2")
        clock.advance(60.0)  # old expired, fresh half-life
        self.assertEqual(store.purge(), 1)
        self.assertNotIn("!old:example.org", state.data[cr.STATE_KEY])
        self.assertIsNotNone(store.lookup("!fresh:example.com"))

    def test_cap_evicts_oldest(self) -> None:
        store, _, clock = make_store(max_entries=2)
        store.record("!a:example.org", "agent:main:feishu:dm:1")
        clock.advance(10.0)
        store.record("!b:example.com", "agent:main:feishu:dm:2")
        clock.advance(10.0)
        store.record("!c:example.net", "agent:main:feishu:dm:3")
        data = store._read()
        self.assertNotIn("!a:example.org", data)
        self.assertEqual(set(data), {"!b:example.com", "!c:example.net"})

    def test_storage_faults_fail_open(self) -> None:
        broken_get = FakeState()
        broken_get.fail_get = True
        store, _, _ = make_store(state=broken_get)
        self.assertIsNone(store.lookup("!r:example.org"))
        self.assertEqual(store.purge(), 0)

        broken_set = FakeState()
        broken_set.fail_set = True
        store, _, _ = make_store(state=broken_set)
        self.assertFalse(store.record("!r:example.org", "agent:main:feishu:dm:1"))


if __name__ == "__main__":
    unittest.main()
