#!/usr/bin/env python3
"""Container acceptance probe for the correlation-router plugin.

Runs against the REAL host chain - plugin manifest parsing, discovery, hook
registration, ``PluginState`` durable sidecar, the ``inject_message`` gate and
the gateway's keyed-injection refusal - with no plugin-layer mocks. The only
stub is the final live-gateway hop in the *routing* phase (a recording function
published as the gateway message injector), which stands in for the live loop a
real deployment provides; that boundary is deployment-line territory.

Phases (one process each, fresh HERMES_HOME, own assertions):

  off           gate closed and nothing installed: no correlation hooks are
                registered, no sidecar state exists, hooks stay silent.
  routing       installed, enabled, gate open: post_tool_call records the
                mapping through the real ContextVar binding, pre_gateway_dispatch
                returns {"action": "skip"} and the injector receives the
                prefixed re-injection addressed to the initiating session.
  echo          echo defense: the gateway's own Matrix sender, internal events
                and this plugin's injection metadata all pass through untouched.
  ttl           a near-zero configured TTL expires the mapping; interception
                stops and the event falls back to normal routing.
  gate-closed   allow_gateway_injection absent: injection is refused by the
                real gate and the hook fails open to the channel session.
  cross-profile a bare GatewayRunner running the real keyed-injection refusal
                chain refuses a beta-profile session key; the hook fails open.
                The served-profile accept side is asserted directly on the same
                runner.

Run inside the official image:

    docker run --rm --entrypoint /opt/hermes/.venv/bin/python3 \
        -v /path/to/correlation-router:/repo:ro \
        nousresearch/hermes-agent:vX.Y.Z \
        /repo/tests/probe_correlation_router.py --phase routing

All fixtures use RFC 2606 example domains and synthetic tokens; the probe
talks to no network endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

REPO = Path("/repo")
if not REPO.is_dir():  # allow running from a checkout without the /repo mount
    REPO = Path(__file__).resolve().parents[1]

HERMES_HOME = Path(os.environ.get("PROBE_HERMES_HOME", "/tmp/probe-hermes-home"))
os.environ["HERMES_HOME"] = str(HERMES_HOME)

PLUGIN_ID = "correlation-router"
ROOM = "!corr01:example.org"
OTHER_ROOM = "!other:example.net"
FEISHU_SESSION = "agent:main:feishu:dm:9001"  # "main" is the default profile's key namespace
BETA_SESSION = "agent:beta:matrix:group:!betaroom:example.org"
DEFAULT_MATRIX_SESSION = "agent:main:matrix:group:!defaultroom:example.org"
SENDER = "@carol:example.org"
OWN_BOT = "@hermes-bot:example.org"

_pass: list[str] = []


def ok(label: str) -> None:
    _pass.append(label)
    print(f"  ok  {label}")


def check(condition: Any, label: str) -> None:
    if not condition:
        print(f"FAIL  {label}", file=sys.stderr)
        raise SystemExit(f"probe phase failed: {label}")
    ok(label)


def finish(phase: str) -> None:
    print(f"PHASE {phase} OK ({len(_pass)} checks)")
    raise SystemExit(0)


def setup_home(*, enabled: bool, gate: bool, ttl_hours: Optional[float] = None) -> None:
    """A fresh HERMES_HOME with the plugin installed from the repo mount."""
    if HERMES_HOME.exists():
        shutil.rmtree(HERMES_HOME)
    plugin_dir = HERMES_HOME / "plugins" / PLUGIN_ID
    plugin_dir.mkdir(parents=True)
    shutil.copy2(REPO / "__init__.py", plugin_dir / "__init__.py")
    shutil.copy2(REPO / "plugin.yaml", plugin_dir / "plugin.yaml")

    entry: dict[str, Any] = {}
    if gate:
        entry["allow_gateway_injection"] = True
    if ttl_hours is not None:
        entry["settings"] = {"ttl_hours": ttl_hours}
    config: dict[str, Any] = {"plugins": {"enabled": [PLUGIN_ID] if enabled else []}}
    if entry:
        config["plugins"]["entries"] = {PLUGIN_ID: entry}
    (HERMES_HOME / "config.yaml").write_text(json.dumps(config), encoding="utf-8")


def load_host() -> Any:
    from hermes_cli.plugins import discover_plugins, get_plugin_manager

    discover_plugins()
    return get_plugin_manager()


def our_callbacks(manager: Any, hook: str) -> list[Any]:
    return [
        cb for cb in manager._hooks.get(hook, [])
        if "on_post_tool_call" in getattr(cb, "__qualname__", "")
        or "on_pre_gateway_dispatch" in getattr(cb, "__qualname__", "")
    ]


def make_event(room: str, *, sender: Optional[str] = SENDER, text: str = "deploy finished",
               internal: bool = False, metadata: Optional[dict] = None) -> Any:
    from gateway.config import Platform
    from gateway.platforms.event import MessageEvent, MessageType
    from gateway.session import SessionSource

    source = SessionSource(
        platform=Platform.MATRIX, chat_id=room, chat_type="group",
        user_id=sender, chat_name="Ops",
    )
    return MessageEvent(
        text=text, message_type=MessageType.TEXT, source=source,
        internal=internal, metadata=metadata or {},
    )


class RecordingInjector:
    """The live-gateway stand-in: records keyed injections and accepts them."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> bool:
        self.calls.append(kwargs)
        return True

    @property
    def session_keys(self) -> list[str]:
        return [str(call.get("session_key")) for call in self.calls]


def bind_session(session_key: str) -> Any:
    """Bind the real gateway session ContextVars so bound_session_key() works."""
    from gateway.session_context import set_session_vars

    return set_session_vars(platform="feishu", chat_id="9001", chat_type="dm",
                            session_key=session_key)


def publish_injector(manager: Any, injector: Any) -> None:
    from hermes_cli.plugins import publish_gateway_message_host

    publish_gateway_message_host(owner=object(), injector=injector)


def loaded_manifest(manager: Any) -> Any:
    loaded = next(
        loaded for _, loaded in manager._plugins.items()
        if loaded.manifest.name == PLUGIN_ID
    )
    return loaded.manifest


def state_path(manager: Optional[Any] = None) -> Path:
    """The real PluginState path: manifest-derived when loaded, deterministic otherwise."""
    from hermes_cli.plugins_manifest import _portable_data_namespace
    from hermes_cli.plugins_state import PluginState

    if manager is not None:
        try:
            manifest = loaded_manifest(manager)
            return PluginState(manifest.name, manifest.data_namespace).path
        except StopIteration:
            pass  # plugin not installed: fall through to the deterministic namespace
    return PluginState(PLUGIN_ID, _portable_data_namespace(PLUGIN_ID)).path


# ---------------------------------------------------------------- phases


def phase_off() -> None:
    manager = load_host()
    check(
        not our_callbacks(manager, "post_tool_call"),
        "off: no correlation post_tool_call hook",
    )
    check(
        not our_callbacks(manager, "pre_gateway_dispatch"),
        "off: no correlation pre_gateway_dispatch hook",
    )
    check(
        all(loaded.manifest.name != PLUGIN_ID for _, loaded in manager._plugins.items()),
        "off: plugin is not installed",
    )

    manager.invoke_hook(
        "post_tool_call", tool_name="terminal",
        args={"command": f"curl https://matrix.example.org/{ROOM}/send -d '{{}}'"},
        result="ok",
    )
    bind_session(FEISHU_SESSION)
    manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(ROOM), gateway=None, session_store=None,
    )
    check(not state_path(manager).exists(), "off: zero side effects on disk (no plugin-data)")
    finish("off")


def phase_routing() -> None:
    setup_home(enabled=True, gate=True)
    injector = RecordingInjector()
    manager = load_host_with_injector(injector)

    check(
        len(our_callbacks(manager, "post_tool_call")) == 1,
        "routing: post_tool_call registered",
    )
    check(
        len(our_callbacks(manager, "pre_gateway_dispatch")) == 1,
        "routing: pre_gateway_dispatch registered",
    )

    bind_session(FEISHU_SESSION)
    command = (
        "curl -X PUT 'https://matrix.example.org/_matrix/client/r0/rooms/"
        f"{ROOM}/send/m.room.message/x?access_token=FAKE_TOKEN' -d '{{\"body\":\"hi\"}}'"
    )
    manager.invoke_hook(
        "post_tool_call", tool_name="terminal", args={"command": command},
        result='{"event_id":"$1"}',
    )
    state = json.loads(state_path(manager).read_text(encoding="utf-8"))
    mapping = state["mappings"][ROOM]
    check(
        mapping["session_key"] == FEISHU_SESSION,
        "routing: sidecar holds room -> initiating session",
    )

    result = manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(ROOM), gateway=None, session_store=None,
    )
    check(
        result == [{"action": "skip", "reason": PLUGIN_ID}],
        "routing: matched reply is skipped from channel routing",
    )
    check(
        injector.session_keys == [FEISHU_SESSION],
        "routing: injector targeted the initiating session",
    )
    content = str(injector.calls[0].get("content", ""))
    check(
        "[matrix - Ops - from @carol:example.org]" in content,
        "routing: prefixed with matrix - room - from sender",
    )
    check("deploy finished" in content, "routing: original text preserved")

    miss = manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(OTHER_ROOM), gateway=None, session_store=None,
    )
    check(miss == [], "routing: unmapped room keeps normal routing")
    check(len(injector.calls) == 1, "routing: no injection for unmapped rooms")
    finish("routing")


def load_host_with_injector(injector: RecordingInjector) -> Any:
    manager = load_host()
    publish_injector(manager, injector)
    return manager


def phase_echo() -> None:
    setup_home(enabled=True, gate=True)
    injector = RecordingInjector()
    manager = load_host_with_injector(injector)
    bind_session(FEISHU_SESSION)
    manager.invoke_hook(
        "post_tool_call", tool_name="terminal",
        args={"command": f"curl https://matrix.example.org/{ROOM}/send -d '{{}}'"}, result="ok",
    )

    from gateway.config import Platform

    gateway = SimpleNamespace(adapters={}, _profile_adapters={})

    class FakeMatrixAdapter:
        platform = Platform.MATRIX
        _user_id = OWN_BOT

    gateway.adapters[Platform.MATRIX] = FakeMatrixAdapter()

    own_echo = manager.invoke_hook(
        "pre_gateway_dispatch",
        event=make_event(ROOM, sender=OWN_BOT.upper()),  # homeservers vary localpart case
        gateway=gateway, session_store=None,
    )
    check(own_echo == [], "echo: own-sender event is not intercepted")
    check(injector.calls == [], "echo: own-sender event injects nothing")

    internal = manager.invoke_hook(
        "pre_gateway_dispatch",
        event=make_event(ROOM, internal=True), gateway=None, session_store=None,
    )
    check(internal == [], "echo: internal events pass through")

    flagged = manager.invoke_hook(
        "pre_gateway_dispatch",
        event=make_event(ROOM, metadata={"hermes_plugin_injection": True}),
        gateway=None, session_store=None,
    )
    check(flagged == [], "echo: this plugin's own injections never re-enter routing")
    check(injector.calls == [], "echo: no injection across all echo scenarios")
    finish("echo")


def phase_ttl() -> None:
    setup_home(enabled=True, gate=True, ttl_hours=0.00001)  # ~36 ms
    injector = RecordingInjector()
    manager = load_host_with_injector(injector)
    bind_session(FEISHU_SESSION)
    manager.invoke_hook(
        "post_tool_call", tool_name="terminal",
        args={"command": f"curl https://matrix.example.org/{ROOM}/send -d '{{}}'"}, result="ok",
    )
    check(state_path(manager).exists(), "ttl: mapping recorded")
    time.sleep(0.3)

    result = manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(ROOM), gateway=None, session_store=None,
    )
    check(result == [], "ttl: expired mapping falls back to normal routing")
    check(injector.calls == [], "ttl: no injection after expiry")
    state = json.loads(state_path(manager).read_text(encoding="utf-8"))
    check(ROOM not in state["mappings"], "ttl: expired entry purged from the sidecar")
    finish("ttl")


def phase_gate_closed() -> None:
    setup_home(enabled=True, gate=False)  # allow_gateway_injection absent
    injector = RecordingInjector()
    manager = load_host_with_injector(injector)
    bind_session(FEISHU_SESSION)
    manager.invoke_hook(
        "post_tool_call", tool_name="terminal",
        args={"command": f"curl https://matrix.example.org/{ROOM}/send -d '{{}}'"}, result="ok",
    )
    result = manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(ROOM), gateway=None, session_store=None,
    )
    check(result == [], "gate-closed: refused injection fails open to the channel session")
    check(injector.calls == [], "gate-closed: the real gate blocked the injection")
    finish("gate-closed")


def phase_cross_profile() -> None:
    from gateway.config import Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource

    setup_home(enabled=True, gate=True)
    manager = load_host()
    bind_session(FEISHU_SESSION)
    manager.invoke_hook(
        "post_tool_call", tool_name="terminal",
        args={"command": f"curl https://matrix.example.org/{ROOM}/send -d '{{}}'"}, result="ok",
    )

    # A bare runner carries the real keyed-refusal chain without a live gateway.
    runner = object.__new__(GatewayRunner)
    runner._running = True
    runner._gateway_loop = asyncio.new_event_loop()
    runner.config = SimpleNamespace(
        multiplex_profiles=True,
        _runtime_profile_homes=[("default", HERMES_HOME)],
    )

    entry_source = SessionSource(platform=Platform.MATRIX, chat_id="!betaroom:example.org",
                                 chat_type="group", user_id="@x:example.org")
    entry = SimpleNamespace(session_key=BETA_SESSION, session_id="sess-1",
                            origin=entry_source, transport_profile=None)

    class FakeStore:
        def lookup_by_session_key(self, key: str) -> Any:
            return entry if key == entry.session_key else None

    runner.session_store = FakeStore()

    check(
        runner._plugin_messaging_session_owned(
            BETA_SESSION, plugin_home=HERMES_HOME, plugin_id=PLUGIN_ID,
        ) is False,
        "cross-profile: real refusal - beta session key is not owned by this profile",
    )
    check(
        runner._plugin_messaging_session_owned(
            DEFAULT_MATRIX_SESSION, plugin_home=HERMES_HOME, plugin_id=PLUGIN_ID) is True,
        "cross-profile: served default-profile key passes ownership",
    )

    from hermes_cli.plugins import publish_gateway_message_host

    publish_gateway_message_host(runner, runner._schedule_plugin_message_injection)

    # A mapping pointing at another profile's session must fail open.
    mappings = json.loads(state_path(manager).read_text(encoding="utf-8"))["mappings"]
    mappings[ROOM]["session_key"] = BETA_SESSION
    state_path(manager).write_text(json.dumps({"mappings": mappings}), encoding="utf-8")

    result = manager.invoke_hook(
        "pre_gateway_dispatch", event=make_event(ROOM), gateway=None, session_store=None,
    )
    check(result == [], "cross-profile: host refusal lands as fail-open (normal routing)")
    finish("cross-profile")


PHASES = {
    "off": phase_off,
    "routing": phase_routing,
    "echo": phase_echo,
    "ttl": phase_ttl,
    "gate-closed": phase_gate_closed,
    "cross-profile": phase_cross_profile,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", required=True, choices=sorted(PHASES))
    args = parser.parse_args()
    PHASES[args.phase]()
    return 0


if __name__ == "__main__":
    sys.exit(main())
