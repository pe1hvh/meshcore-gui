"""Tests for the BBS reset with a new epoch and a JSON export (v1.28.0).

Structure:

1. Fixtures: an isolated BBS directory with messages and deletions.
2. Reset: tables emptied, numbering restarts, epoch always higher,
   ``bbs_config.json`` untouched, a second service sees the new epoch.
3. Export: every row with every column, file name, never overwritten,
   a failing export leaves the database unchanged.
4. Sync after a reset: new epoch, no records, no ``-`` lines.

All data is invented test data.
"""

import json
import sqlite3
from pathlib import Path
from typing import Iterator, Tuple

import pytest

from meshcore_gui.config import VERSION
from meshcore_gui.services import bbs_config_store, bbs_service
from meshcore_gui.services.bbs_config_store import BbsConfigStore
from meshcore_gui.services.bbs_service import BbsCommandHandler, BbsMessage, BbsService
from meshcore_gui.services.bbs_sync import X3SessionStore

KEY_A: str = "AA" * 32
"""Invented public key of the whitelisted test sender."""


# ===========================================================================
# 1. Fixtures
# ===========================================================================

@pytest.fixture(name="env")
def fixture_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Tuple[Path, BbsConfigStore, BbsService]]:
    """Create a board with 4 messages, one of them deleted.

    Args:
        tmp_path:    Per-test temporary directory.
        monkeypatch: Used to point both BBS modules at *tmp_path*.

    Yields:
        Tuple of (BBS directory, config store, service).
    """
    monkeypatch.setattr(bbs_service, "BBS_DIR", tmp_path)
    monkeypatch.setattr(bbs_config_store, "BBS_DIR", tmp_path)
    store = BbsConfigStore(tmp_path / "bbs_config.json")
    store.configure_board(
        channel_indices=[1], channel_names={1: "Test"},
        categories=["URGENT"], allowed_keys=[KEY_A],
    )
    service = BbsService(tmp_path / "bbs_messages.db")
    ids = [_post(service, f"bericht {i} — één") for i in range(4)]
    service.delete_message(ids[1])
    yield tmp_path, store, service


def _post(service: BbsService, text: str) -> int:
    """Insert a message on channel 1 and return its id."""
    return service.post_message(BbsMessage(
        channel=1, region="nl-ov", category="URGENT", sender="Tester",
        sender_key=KEY_A, text=text,
    ))


def _rows(db: Path, query: str) -> list:
    """Return all rows of *query* on the database file *db*."""
    with sqlite3.connect(str(db)) as conn:
        return conn.execute(query).fetchall()


# ===========================================================================
# 2. Reset
# ===========================================================================

def test_reset_empties_tables_and_restarts_numbering(env) -> None:
    """After a reset both tables are empty and ids and seqs start at 1."""
    base, _, service = env
    removed, _ = service.reset(base / "reset")
    assert removed == 3
    db = base / "bbs_messages.db"
    assert _rows(db, "SELECT COUNT(*) FROM bbs_messages") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM bbs_deleted") == [(0,)]
    new_id = _post(service, "eerste")
    assert new_id == 1
    service.delete_message(new_id)
    assert _rows(db, "SELECT seq FROM bbs_deleted") == [(1,)]


def test_epoch_is_higher_also_twice_in_one_second(env) -> None:
    """Every reset sets a higher epoch, also two resets within one second."""
    base, _, service = env
    before = int(service.get_epoch())
    service.reset(base / "reset")
    first = int(service.get_epoch())
    service.reset(base / "reset")
    second = int(service.get_epoch())
    assert before < first < second


def test_config_untouched(env) -> None:
    """``bbs_config.json`` is not changed by a reset."""
    base, _, service = env
    before = (base / "bbs_config.json").read_bytes()
    service.reset(base / "reset")
    assert (base / "bbs_config.json").read_bytes() == before


def test_second_service_sees_new_epoch(env) -> None:
    """Another service on the same file (other instance) sees the new epoch."""
    base, _, service = env
    other = BbsService(base / "bbs_messages.db")
    old = other.get_epoch()
    service.reset(base / "reset")
    assert other.get_epoch() == service.get_epoch() != old
    assert other.count_messages() == 0


# ===========================================================================
# 3. Export
# ===========================================================================

def test_export_holds_every_row_and_column(env) -> None:
    """The export holds all messages and deletions with all columns as stored."""
    base, _, service = env
    db = base / "bbs_messages.db"
    old_epoch = service.get_epoch()
    messages = _rows(db, "SELECT * FROM bbs_messages ORDER BY id")
    deleted = _rows(db, "SELECT * FROM bbs_deleted ORDER BY seq")
    _, path = service.reset(base / "reset")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["format"] == "meshcore-gui-bbs-reset"
    assert data["format_version"] == 1
    assert data["meshcore_gui_version"] == VERSION
    assert data["old_epoch"] == old_epoch
    assert data["new_epoch"] == service.get_epoch()
    assert (data["message_count"], data["deleted_count"]) == (3, 1)
    assert [tuple(m.values()) for m in data["messages"]] == messages
    assert list(data["messages"][0]) == [
        "id", "channel", "region", "category", "sender", "sender_key", "text", "timestamp",
    ]
    assert [tuple(d.values()) for d in data["deleted"]] == deleted
    assert list(data["deleted"][0]) == ["seq", "msg_id", "deleted_at"]
    assert "één" in path.read_text(encoding="utf-8")


def test_export_name_and_no_temp_files(env) -> None:
    """The export is ``bbs_reset_<old_epoch>_<UTC time>.json``; no temp file stays."""
    base, _, service = env
    old_epoch = service.get_epoch()
    _, path = service.reset(base / "reset")
    assert path.parent == base / "reset"
    assert path.name.startswith(f"bbs_reset_{old_epoch}_") and path.suffix == ".json"
    assert [p.name for p in (base / "reset").iterdir()] == [path.name]


def test_failing_export_leaves_database_unchanged(env) -> None:
    """When the export cannot be written, nothing is reset."""
    base, _, service = env
    db = base / "bbs_messages.db"
    epoch = service.get_epoch()
    blocker = base / "reset"
    blocker.write_text("not a directory")
    with pytest.raises(OSError):
        service.reset(blocker)
    assert service.get_epoch() == epoch
    assert _rows(db, "SELECT COUNT(*) FROM bbs_messages") == [(3,)]
    assert _rows(db, "SELECT COUNT(*) FROM bbs_deleted") == [(1,)]


def test_existing_export_is_not_overwritten(env, monkeypatch) -> None:
    """An export with the same name is never overwritten; the reset is refused."""
    base, _, service = env
    target = base / "reset"
    target.mkdir()

    class _FixedTime:  # pylint: disable=too-few-public-methods
        @staticmethod
        def now(tz=None):
            from datetime import datetime  # pylint: disable=import-outside-toplevel
            return datetime(2026, 12, 2, 12, 0, 0, tzinfo=tz)

    monkeypatch.setattr(bbs_service, "datetime", _FixedTime)
    existing = target / f"bbs_reset_{service.get_epoch()}_20261202-120000.json"
    existing.write_text("keep")
    with pytest.raises(FileExistsError):
        service.reset(target)
    assert existing.read_text() == "keep"
    assert service.count_messages() == 3


# ===========================================================================
# 4. Sync after a reset
# ===========================================================================

def test_sync_after_reset_has_new_epoch_and_nothing_else(env) -> None:
    """The next sync of a client: new epoch, ``n = 0``, no ``-`` lines."""
    base, store, service = env
    handler = BbsCommandHandler(service, store, X3SessionStore())
    service.reset(base / "reset")
    header = handler.handle_dm("Tester", KEY_A[:12], "!xs 4 1 0").split("|")
    assert header[2] == service.get_epoch()
    assert header[4] == "0" and header[6] == "0" and header[7] == "0"
    x1 = handler.handle_dm("Tester", KEY_A[:12], "!x 4 1").splitlines()
    assert x1[0].split("|")[1] == service.get_epoch()
    assert not any(line.startswith("-") for line in x1)
