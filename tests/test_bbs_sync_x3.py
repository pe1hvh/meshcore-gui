"""Tests for the BBS sync protocol X3 (v1.28.0).

Structure:

1. Fixtures and helpers: an isolated BBS, a handler with an X3 session
   store, fake MeshCore commands and SharedData for the sync sender.
2. Part building: size limit, whole lines, plain parts only, order,
   ``+`` lines, independent decoding.
3. ``!xr`` part lists.
4. Command handler: ``!xs`` header, ``!xr`` resend and ``gone``, session
   replace and expiry; ``!x`` is unchanged.
5. DM queue and event handler: header outcome reaches the sync sender.
6. Sync sender: ``CLI_DATA`` frames, interval, ``out_path`` and flood
   checks, epoch change (BBS reset), airtime budget.

All data is invented test data.
"""

import asyncio
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Iterator, List, Optional, Tuple

import pytest

from meshcore import EventType

from meshcore_gui.ble import sync_sender
from meshcore_gui.ble.commands import CommandHandler, _DmDelivery
from meshcore_gui.ble.events import EventHandler
from meshcore_gui.ble.sync_sender import SyncSender, estimate_airtime_s
from meshcore_gui.services import bbs_config_store, bbs_service
from meshcore_gui.services.bbs_config_store import BbsConfigStore
from meshcore_gui.services.bbs_service import BbsCommandHandler, BbsMessage, BbsService
from meshcore_gui.services.bbs_sync import (
    X3_LINE_MAX_BYTES,
    X3_PART_MAX_BYTES,
    X3SessionStore,
    build_parts,
    decode_part,
    header_tag,
    parse_missing,
)

KEY_A: str = "AA" * 32
"""Invented full public key of the whitelisted client."""

PREFIX_A: str = KEY_A[:12].lower()
"""``pubkey_prefix`` of ``KEY_A`` as the BBS receives it."""


# ===========================================================================
# 1. Fixtures and helpers
# ===========================================================================

@pytest.fixture(name="env")
def fixture_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Tuple[BbsService, BbsCommandHandler, X3SessionStore]]:
    """Create a board (channel 1, categories URGENT, STATUS) with X3 enabled.

    Args:
        tmp_path:    Per-test temporary directory.
        monkeypatch: Used to point both BBS modules at *tmp_path*.

    Yields:
        Tuple of (service, command handler, session store).
    """
    monkeypatch.setattr(bbs_service, "BBS_DIR", tmp_path)
    monkeypatch.setattr(bbs_config_store, "BBS_DIR", tmp_path)
    store = BbsConfigStore(tmp_path / "bbs_config.json")
    store.configure_board(
        channel_indices=[1], channel_names={1: "Test"},
        categories=["URGENT", "STATUS"], allowed_keys=[KEY_A],
    )
    service = BbsService(tmp_path / "bbs_messages.db")
    sessions = X3SessionStore()
    yield service, BbsCommandHandler(service, store, sessions), sessions


def _post(service: BbsService, text: str, category: str = "URGENT") -> int:
    """Insert a message on channel 1.

    Args:
        service:  Service to write to.
        text:     Message body.
        category: Category name.

    Returns:
        Row id of the new message.
    """
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    return service.post_message(BbsMessage(
        channel=1, region="", category=category, sender="Tester",
        sender_key=KEY_A, text=text, timestamp=stamp,
    ))


def _lines_of(parts: List[str]) -> List[str]:
    """Decode all parts and return their lines in part order.

    Args:
        parts: Data parts.

    Returns:
        All lines.
    """
    lines: List[str] = []
    for part in parts:
        lines += decode_part(part)
    return lines


class _FakeCommands:  # pylint: disable=too-few-public-methods
    """Stand-in for ``MeshCore.commands``: answers contact reads and sends."""

    def __init__(self, path_len: int = 2, flood: bool = False) -> None:
        """Set the device state.

        Args:
            path_len: ``out_path_len`` of the client (``-1`` = unknown).
            flood:    True to report every send as flood.
        """
        self.path_len = path_len
        self.flood = flood
        self.frames: List[bytes] = []
        """Every ``CMD_SEND_TXT_MSG`` frame sent."""

    async def send(self, data: bytes, expected) -> SimpleNamespace:
        """Answer one raw command.

        Args:
            data:     Frame bytes.
            expected: Expected event types (unused).

        Returns:
            ``NEXT_CONTACT`` for a contact read, ``MSG_SENT`` for a send.
        """
        del expected
        if data[0] == sync_sender.CMD_GET_CONTACT_BY_KEY:
            return SimpleNamespace(type=EventType.NEXT_CONTACT, payload={
                "public_key": data[1:].hex(), "out_path_len": self.path_len,
                "out_path": "ab" * max(self.path_len, 0),
            })
        self.frames.append(data)
        return SimpleNamespace(type=EventType.MSG_SENT, payload={
            "type": 1 if self.flood else 0, "expected_ack": b"\0" * 4,
            "suggested_timeout": 1000,
        })


class _FakeShared:  # pylint: disable=too-few-public-methods
    """Stand-in for SharedData: command queue state and the contact list."""

    def __init__(self) -> None:
        self.pending = False

    def has_pending_commands(self) -> bool:
        """Return the configured queue state."""
        return self.pending

    @staticmethod
    def get_contact_by_prefix(prefix: str) -> Optional[Dict]:
        """Return the contact of ``KEY_A`` for its prefix."""
        return {"public_key": KEY_A.lower()} if KEY_A.lower().startswith(prefix.lower()) else None


def _sender(sessions: X3SessionStore, commands: _FakeCommands,
            epoch: str = "100") -> Tuple[SyncSender, _FakeShared]:
    """Create a sync sender with fakes.

    Args:
        sessions: Session store.
        commands: Fake device commands.
        epoch:    Epoch the epoch reader returns.

    Returns:
        Tuple of (sender, fake shared data).
    """
    shared = _FakeShared()
    sender = SyncSender(
        mc=SimpleNamespace(commands=commands), shared=shared,
        sessions=sessions, epoch_reader=lambda: epoch,
    )
    return sender, shared


def _session(sessions: X3SessionStore, parts: int = 3, epoch: str = "100"):
    """Create a started session with *parts* small plain parts.

    Args:
        sessions: Session store.
        parts:    Number of parts.
        epoch:    Epoch of the session.

    Returns:
        The session.
    """
    session = sessions.create(
        PREFIX_A, epoch,
        lambda tag: [f"{tag}|{i}|Px{i}\n" for i in range(1, parts + 1)],
    )
    session.started = True
    return session


def _step(sender: SyncSender) -> None:
    """Run one sender step with the interval already passed.

    Args:
        sender: Sender under test.
    """
    sender._next_send_at = 0.0  # pylint: disable=protected-access
    asyncio.run(sender.step())


# ===========================================================================
# 2. Part building
# ===========================================================================

def _sample_lines() -> List[str]:
    """Return invented sync lines: R, -, 30 records descending, one long record."""
    lines = ["R|*:90,U:90,S:30", "-3,7"]
    for i in range(40, 10, -1):
        lines.append(f"{i}|1796000000|U||Tester|bericht {i} over de dijk bij Zwolle")
    return lines


def test_parts_fit_and_hold_whole_lines() -> None:
    """Every part is plain, at most 160 bytes, decodes alone and keeps line order."""
    lines = _sample_lines()
    parts = build_parts("Ab", lines)
    assert all(len(p.encode("utf-8")) <= X3_PART_MAX_BYTES for p in parts)
    assert all(p.split("|", 2)[2].startswith("P") for p in parts)
    assert [p.split("|")[1] for p in parts] == [str(i) for i in range(1, len(parts) + 1)]
    assert _lines_of(parts) == lines


def test_parts_are_filled() -> None:
    """A part closes only when the next line would not fit."""
    parts = build_parts("Ab", _sample_lines())
    for part, following in zip(parts, parts[1:]):
        next_line = decode_part(following)[0]
        assert len((part + next_line + "\n").encode("utf-8")) > X3_PART_MAX_BYTES


def test_line_too_long_is_refused() -> None:
    """A line longer than the X3 line limit is a programming error."""
    with pytest.raises(ValueError):
        build_parts("Ab", ["x" * (X3_LINE_MAX_BYTES + 1)])


# ===========================================================================
# 3. !xr part lists
# ===========================================================================

@pytest.mark.parametrize(("text", "expected"), [
    ("3", [3]), ("3,7,12-14", [3, 7, 12, 13, 14]), ("5-5,1", [1, 5]),
    ("2,2,1-2", [1, 2]),
])
def test_parse_missing(text: str, expected: List[int]) -> None:
    """Indexes and ranges are expanded, sorted and unique.

    Args:
        text:     ``missing`` argument.
        expected: Parsed indexes.
    """
    assert parse_missing(text) == expected


@pytest.mark.parametrize("text", ["", "0", "3-1", "a", "1,,2", "1-2-3", "-1", "١"])
def test_parse_missing_rejects(text: str) -> None:
    """Invalid lists give ``None``.

    Args:
        text: Invalid ``missing`` argument.
    """
    assert parse_missing(text) is None


# ===========================================================================
# 4. Command handler
# ===========================================================================

def _xs(handler: BbsCommandHandler, args: str) -> str:
    """Send ``!xs`` as the client and return the reply."""
    reply = handler.handle_dm("Tester", PREFIX_A, f"!xs {args}")
    assert reply is not None
    return reply


def test_header_and_descending_records(env) -> None:
    """``!xs 0 0 0 z``: header fields (``dict`` 0), R and - lines first, newest first."""
    service, handler, sessions = env
    ids = [_post(service, f"bericht {i}") for i in range(5)]
    service.delete_message(ids[0])
    header = _xs(handler, "0 0 0 z").split("|")
    session = sessions.sessions()[0]
    assert header[0] == "X3" and header[1] == session.tag
    assert header[2] == service.get_epoch()
    assert header[3] == str(len(session.parts))
    assert header[4:8] == ["4", "0", "1", str(ids[-1])]
    assert header[8:] == ["0", "0", "0", "0"]
    assert all(p.split("|", 2)[2].startswith("P") for p in session.parts)
    lines = _lines_of(session.parts)
    assert lines[0].startswith("R|") and lines[1] == f"-{ids[0]}"
    assert [int(line.split("|")[0]) for line in lines[2:]] == ids[:0:-1]
    assert not session.started


def test_window_limit_and_more(env, monkeypatch) -> None:
    """``upto`` bounds the window; above the limit ``more`` is 1."""
    service, handler, sessions = env
    monkeypatch.setattr(bbs_service, "SYNC_X3_LIMIT", 3)
    ids = [_post(service, f"b{i}") for i in range(6)]
    header = _xs(handler, f"0 0 {ids[5]}").split("|")
    assert header[4:6] == ["3", "1"] and header[7] == str(ids[4])
    assert header[11] == "0"
    lines = _lines_of(sessions.sessions()[0].parts)
    assert [int(line.split("|")[0]) for line in lines[1:]] == ids[4:1:-1]


def test_long_record_continues_in_next_part(env) -> None:
    """A record longer than one part continues with + lines in the next part."""
    service, handler, sessions = env
    msg_id = _post(service, "woord " * 80)
    _xs(handler, "0 0 0")
    parts = sessions.sessions()[0].parts
    assert len(parts) >= 3
    flat = _lines_of(parts)
    assert flat[1].startswith(f"{msg_id}|")
    assert all(line.startswith(f"+{msg_id}|") for line in flat[2:])
    assert all(len(p.encode("utf-8")) <= X3_PART_MAX_BYTES for p in parts)


def test_usage_and_no_store(env, tmp_path) -> None:
    """Invalid ``!xs`` gives the usage line; without a store ``!xs`` is ignored."""
    service, handler, _ = env
    assert _xs(handler, "0 0").startswith("Usage: !xs")
    assert _xs(handler, "0 0 0 y").startswith("Usage: !xs")
    plain = BbsCommandHandler(service, BbsConfigStore(tmp_path / "bbs_config.json"))
    assert plain.handle_dm("Tester", PREFIX_A, "!xs 0 0 0") is None
    assert plain.handle_dm("Tester", PREFIX_A, "!xr Ab 1") is None


def test_x_reply_unchanged(env) -> None:
    """``!x`` still answers with X1, oldest first."""
    service, handler, _ = env
    ids = [_post(service, f"b{i}") for i in range(3)]
    reply = handler.handle_dm("Tester", PREFIX_A, "!x 0 0").splitlines()
    assert reply[0].startswith("X1|")
    assert [int(line.split("|")[0]) for line in reply if line[:1].isdigit()] == ids


def test_resend_queues_exactly_the_listed_parts(env) -> None:
    """``!xr`` queues only the listed parts that exist; no PLAIN reply."""
    service, handler, sessions = env
    for i in range(30):
        _post(service, f"bericht nummer {i} " * 3)
    _xs(handler, "0 0 0")
    session = sessions.sessions()[0]
    session.pending.clear()
    assert handler.handle_dm("Tester", PREFIX_A, f"!xr {session.tag} 2,4-5,999") is None
    assert list(session.pending) == [2, 4, 5]


def test_resend_unknown_session_is_gone(env) -> None:
    """``!xr`` with an unknown tag or after an epoch change gives ``gone``."""
    service, handler, sessions = env
    _post(service, "b")
    assert handler.handle_dm("Tester", PREFIX_A, "!xr Zz 1") == "X3|Zz|gone"
    _xs(handler, "0 0 0")
    tag = sessions.sessions()[0].tag
    service.reset(service._db_path.parent / "reset")  # pylint: disable=protected-access
    assert handler.handle_dm("Tester", PREFIX_A, f"!xr {tag} 1") == f"X3|{tag}|gone"
    assert not sessions.sessions()


def test_new_xs_replaces_session(env) -> None:
    """A new ``!xs`` from the same client replaces its session with a new tag."""
    service, handler, sessions = env
    _post(service, "b")
    first = _xs(handler, "0 0 0").split("|")[1]
    second = _xs(handler, "0 0 0").split("|")[1]
    assert first != second
    assert [s.tag for s in sessions.sessions()] == [second]


def test_sessions_expire() -> None:
    """A session without activity for longer than the TTL is removed."""
    sessions = X3SessionStore()
    session = _session(sessions)
    assert sessions.expire(session.last_activity + 10, 600) == []
    assert sessions.expire(session.last_activity + 601, 600) == [session]
    assert not sessions.sessions()


# ===========================================================================
# 5. DM queue and event handler
# ===========================================================================

class _Recorder:
    """Records the header outcome calls of CommandHandler."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str, str]] = []

    def on_header_delivered(self, pubkey: str, tag: str) -> None:
        """Record a confirmed header."""
        self.calls.append(("delivered", pubkey, tag))

    def on_header_failed(self, pubkey: str, tag: str) -> None:
        """Record a failed header."""
        self.calls.append(("failed", pubkey, tag))


def _handler_with(delivery: _DmDelivery) -> Tuple[CommandHandler, _Recorder]:
    """Create a CommandHandler with one queued delivery and a recorder."""
    handler = CommandHandler(mc=None, shared=SimpleNamespace(add_message=lambda m: None))
    recorder = _Recorder()
    handler.set_sync_sender(recorder)
    handler._dm_queues[delivery.pubkey] = deque([delivery])  # pylint: disable=protected-access
    return handler, recorder


def test_header_confirmed_starts_session() -> None:
    """A delivered header DM with a sync tag tells the sync sender."""
    delivery = _DmDelivery(pubkey=PREFIX_A, contact_name="c", chunks=["X3|..."],
                           index=1, sync_tag="Ab")
    handler, recorder = _handler_with(delivery)
    asyncio.run(handler.process_dm_deliveries())
    assert recorder.calls == [("delivered", PREFIX_A, "Ab")]


def test_header_failed_drops_session() -> None:
    """A header DM that runs out of attempts tells the sync sender."""
    delivery = _DmDelivery(pubkey=PREFIX_A, contact_name="c", chunks=["X3|..."],
                           attempt=3, max_attempts=3, sync_tag="Ab")
    handler, recorder = _handler_with(delivery)
    asyncio.run(handler.process_dm_deliveries())
    assert recorder.calls == [("failed", PREFIX_A, "Ab")]


def test_replaced_header_drops_session() -> None:
    """A header dropped by a newer sync reply tells the sync sender."""
    delivery = _DmDelivery(pubkey=PREFIX_A, contact_name="c", chunks=["X3|..."],
                           replace="bbs_sync", sync_tag="Ab")
    handler, recorder = _handler_with(delivery)
    asyncio.run(handler._cmd_send_dm({  # pylint: disable=protected-access
        "pubkey": PREFIX_A, "text": "X3|Cd|1|1|0|0|0|0|0|0|0|0",
        "replace": "bbs_sync", "sync_tag": "Cd",
    }))
    assert recorder.calls == [("failed", PREFIX_A, "Ab")]
    assert handler._dm_queues[PREFIX_A][0].sync_tag == "Cd"  # pylint: disable=protected-access


def test_event_handler_tags_x3_header_only() -> None:
    """The send_dm command of an X3 header carries its tag and the replace key."""
    header = "X3|Ab|100|2|1|0|0|5|0|0|0|1"
    cmd = EventHandler._bbs_dm_reply(PREFIX_A, header, "!xs 0 0 0 z")  # pylint: disable=protected-access
    assert cmd["sync_tag"] == "Ab" and cmd["replace"] == "bbs_sync"
    gone = EventHandler._bbs_dm_reply(PREFIX_A, "X3|Ab|gone", "!xr Ab 1")  # pylint: disable=protected-access
    assert "sync_tag" not in gone and "replace" not in gone
    assert header_tag("X1|100|0|0|0|0|1") == ""


# ===========================================================================
# 6. Sync sender
# ===========================================================================

def test_parts_go_out_as_cli_data_one_per_interval() -> None:
    """A started session sends one CLI_DATA frame per step and interval."""
    sessions = X3SessionStore()
    session = _session(sessions)
    commands = _FakeCommands()
    sender, _ = _sender(sessions, commands)
    _step(sender)
    asyncio.run(sender.step())  # interval not passed: nothing sent
    assert len(commands.frames) == 1
    frame = commands.frames[0]
    assert frame[:3] == bytes([2, 1, 0])
    assert frame[7:13] == bytes.fromhex(KEY_A)[:6]
    assert frame[13:].decode() == session.parts[0]
    _step(sender)
    _step(sender)
    assert [f[13:].decode() for f in commands.frames] == session.parts
    assert session.sent == 3 and not session.pending


def test_not_started_session_waits() -> None:
    """No part is sent before the header is confirmed."""
    sessions = X3SessionStore()
    session = _session(sessions)
    session.started = False
    commands = _FakeCommands()
    sender, _ = _sender(sessions, commands)
    _step(sender)
    assert not commands.frames
    sender.on_header_delivered(PREFIX_A, session.tag)
    _step(sender)
    assert len(commands.frames) == 1


def test_pending_commands_have_priority() -> None:
    """The sender waits while other commands are queued."""
    sessions = X3SessionStore()
    _session(sessions)
    commands = _FakeCommands()
    sender, shared = _sender(sessions, commands)
    shared.pending = True
    _step(sender)
    assert not commands.frames


def test_unknown_out_path_stops_session() -> None:
    """Without a known direct path the session stops; nothing is flooded."""
    sessions = X3SessionStore()
    _session(sessions)
    commands = _FakeCommands(path_len=-1)
    sender, _ = _sender(sessions, commands)
    _step(sender)
    assert not commands.frames and not sessions.sessions()


def test_flood_send_stops_session() -> None:
    """When the device reports a flood send, the session stops."""
    sessions = X3SessionStore()
    _session(sessions)
    commands = _FakeCommands(flood=True)
    sender, _ = _sender(sessions, commands)
    _step(sender)
    _step(sender)
    assert len(commands.frames) == 1 and not sessions.sessions()


def test_epoch_change_stops_session() -> None:
    """After a BBS reset (new epoch) no part of the old session is sent."""
    sessions = X3SessionStore()
    _session(sessions, epoch="100")
    commands = _FakeCommands()
    sender, _ = _sender(sessions, commands, epoch="101")
    _step(sender)
    assert not commands.frames and not sessions.sessions()


def test_resent_parts_are_counted() -> None:
    """A part queued again by ``!xr`` is sent again and counted as resent."""
    sessions = X3SessionStore()
    session = _session(sessions, parts=2)
    commands = _FakeCommands()
    sender, _ = _sender(sessions, commands)
    _step(sender)
    _step(sender)
    session.pending.append(1)
    _step(sender)
    assert commands.frames[-1][13:].decode() == session.parts[0]
    assert (session.sent, session.resent) == (2, 1)


def test_airtime_budget_delays_parts(monkeypatch) -> None:
    """Above the airtime budget a part waits; the session stays."""
    sessions = X3SessionStore()
    _session(sessions)
    commands = _FakeCommands()
    sender, _ = _sender(sessions, commands)
    monkeypatch.setattr(sync_sender, "SYNC_AIRTIME_BUDGET_S", 0.01)
    _step(sender)
    assert not commands.frames and sessions.sessions()


def test_airtime_estimate() -> None:
    """A 150-byte part over 4 hops takes about 0.6 s at SF7 / 62.5 kHz."""
    assert 0.55 < estimate_airtime_s(150, 4) < 0.65
    assert estimate_airtime_s(40, 0) < estimate_airtime_s(150, 0)


def test_sessions_round_robin() -> None:
    """With two clients the session whose last part is oldest sends next."""
    sessions = X3SessionStore()
    first = _session(sessions)
    other_key = "BB" * 32
    second = sessions.create(other_key[:12], "100", lambda tag: [f"{tag}|1|Py\n"])
    second.started = True
    first.last_activity = time.monotonic()
    second.last_activity = first.last_activity - 5
    commands = _FakeCommands()
    sender, shared = _sender(sessions, commands)
    shared.get_contact_by_prefix = lambda p: {"public_key": (
        KEY_A if KEY_A.lower().startswith(p.lower()) else other_key).lower()}
    _step(sender)
    assert commands.frames[0][13:].decode() == second.parts[0]
