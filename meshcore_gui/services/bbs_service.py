"""
Offline Bulletin Board System (BBS) service for MeshCore GUI.

Stores BBS messages in a local SQLite database.  Messages are keyed by
their originating MeshCore channel index.  A **board** (see
:class:`~meshcore_gui.services.bbs_config_store.BbsBoard`) maps one or
more channel indices to a single bulletin board, so queries are always
issued as ``WHERE channel IN (...)``.

Architecture
~~~~~~~~~~~~
- ``BbsService``        -- persistence layer (SQLite, retention, queries).
- ``BbsCommandHandler`` -- parses incoming ``!bbs`` text commands and
                           delegates to ``BbsService``.  Returns reply text.

Thread safety
~~~~~~~~~~~~~
SQLite WAL-mode + busy_timeout=3 s: safe for concurrent access by
multiple application instances (e.g. 800 MHz + 433 MHz on one Pi).

Storage
~~~~~~~
``~/.meshcore-gui/bbs/bbs_messages.db``
``~/.meshcore-gui/bbs/bbs_config.json``  (via BbsConfigStore)

Tables in ``bbs_messages.db``:

1. ``bbs_messages``: the messages (unchanged since v1.14.0).
2. ``bbs_meta`` (v1.26.0): key/value pairs; ``epoch`` identifies this
   database instance for the ``!x`` sync.
3. ``bbs_deleted`` (v1.26.0): one row per message removed by the
   operator (``delete_message``), so a syncing client can remove it too.
   Rows are never purged.  Messages removed by the retention purge are
   not recorded: a client applies the same retention itself.

Epoch and reset (v1.28.0)
~~~~~~~~~~~~~~~~~~~~~~~~~
The ``epoch`` in ``bbs_meta`` tells a syncing client that message ids it
holds still belong to this database; a client that sees another epoch
discards its copy and syncs from ``0``.  ``_init_db`` sets it once (Unix
seconds); only :meth:`BbsService.reset` changes it.

``reset()`` is the emergency action of the operator (BBS Settings page,
GUI only; no mesh command reaches it).  In one SQLite transaction
(``BEGIN IMMEDIATE``, so other instances on the same file wait via their
busy timeout) it:

1. reads every row of ``bbs_messages`` and ``bbs_deleted`` and writes them
   to a JSON export (``~/.meshcore-gui/bbs/reset/bbs_reset_<old_epoch>_
   <UTC yyyymmdd-HHMMSS>.json``, written atomically, never overwritten);
   when that fails the transaction is rolled back: no reset without an
   export;
2. empties both tables and removes their ``sqlite_sequence`` rows, so the
   next message is ``#1`` and the next deletion seq ``1``;
3. sets the epoch to ``max(now, old_epoch + 1)``, so it always differs.

The database file stays in place: other running instances keep their
connection and see the new epoch on their next ``get_epoch``.  After a
reset the next sync of a client gets the new epoch, no records and no
``-`` lines, instead of the full list of deleted ids that deleting every
message one by one would send to every client.

Sync protocol ``!x`` (v1.26.0)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Request (DM; same whitelist check as the other DM commands, so any
sender when ``allowed_keys`` is empty): ``!x [since_id] [since_del]``.
Both arguments are optional whole numbers from ``0`` to :data:`SYNC_MAX_ID`
written with ASCII digits (default ``0``):
``since_id`` is the highest message id the client has, ``since_del``
the highest deletion sequence number it has processed.  Reply lines, each
at most :data:`SYNC_LINE_MAX_BYTES` UTF-8 bytes:

    X1|<epoch>|<n>|<more>|<del_seq>|<n_del>|<lines>
    R|*:<days>,<abbr>:<days>,...
    <id>|<unix_ts>|<abbr>|<region>|<sender>|<text>
    +<id>|<continuation>
    -<id>,<id>,...

- ``X1``: header, protocol version 1.  ``n`` = records in this reply,
  ``more`` = ``1`` when records with a higher id remain, ``del_seq`` =
  highest deletion sequence number on the server, ``n_del`` = number of
  ids in the ``-`` lines of this reply, ``lines`` = number of lines after
  the header.  The DM sender may spread a reply over several DMs; a
  client knows the reply is complete when it has ``lines`` lines.
- ``R``: retention in days per category abbreviation (as in ``!h``),
  ``*`` = categories not listed in the ``R`` lines (no longer
  configured); ``0`` = keep forever.  More ``R``
  lines follow when one line would exceed the byte limit.
- record: ascending id (= order of arrival), at most
  the board's ``sync_limit`` per reply (v1.27.0; default
  ``BbsCommandHandler.SYNC_LIMIT``).  ``abbr`` is the upper-case
  full category name when the category is no longer configured.  ``|``
  in sender and region is replaced by ``/``; sender, region and text are
  split into lines (``str.splitlines``) and joined with single spaces, so
  a trailing line break disappears.  ``text`` may contain ``|``: a client
  splits a record only on its first five ``|``, after appending its ``+``
  lines.
- ``+``: continuation of the record with that id, appended without
  separator, when the record is longer than the byte limit.  Whitespace
  at a cut starts the next ``+`` line, so the DM sender's per-line strip
  does not lose it (exceptions: see ``_record_lines``).
- ``-``: ids of all messages deleted by the operator since
  ``since_del``, on any channel and without a limit per reply
  (the board's ``sync_limit`` does not apply), so this part can take
  several DMs.

Compressed sync reply (v1.26.4)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Request: ``!x <since_id> <since_del> z`` (both numbers given, then the
flag :data:`SYNC_COMPRESS_FLAG`).  The reply holds the same lines as
above, with header ``X2`` instead of ``X1``; ``X2`` adds the cursors of
the request, so a client can tell which request a reply answers:

    X2|<epoch>|<n>|<more>|<del_seq>|<n_del>|<lines>|<since_id>|<since_del>

That text (UTF-8), with a line feed after every line including the last,
is compressed as one raw deflate stream (zlib level
:data:`SYNC_DEFLATE_LEVEL`, no header or checksum), encoded as base64 and
sent as lines of exactly one DM part each:

    Z1|<first 156 base64 characters>
    <next 160 base64 characters>
    ...
    <last base64 characters>

Every line except the last holds a multiple of 4 base64 characters, so a
client can decode and inflate any first *k* parts on their own; the text
it gets is the start of the reply, and a line is complete once its line
feed is in it.  The client keeps the records whose lines are complete and resumes after a broken-off reply as with ``X1``.  A server
before v1.26.4 answers the flagged request with the usage line; a client
then repeats it without the flag.

Delivery settings in the help reply (v1.27.0)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
``!h x`` (or ``!help x``) returns the help text with one extra third
line, ``X|a=<attempts>,f=<flood after>,w=<flood min wait s>,
k=<wait factor>``: the board's DM delivery settings for BBS replies (see
``BbsBoard``).  An app uses them to compute how long the BBS may spend on
one reply part.  A server before v1.27.0 ignores the ``x`` and answers
with the plain help text; an app then uses its own defaults.  Plain
``!h`` is unchanged; the ``x`` is matched case-insensitively.

Sync protocol X3 (v1.28.0)
~~~~~~~~~~~~~~~~~~~~~~~~~~
Bulk sync over several hops with selective repeat, newest first.  ``!x``
(X1/X2) is unchanged for older clients.  Part building and the session
store are in :mod:`meshcore_gui.services.bbs_sync`, sending the data
parts in :mod:`meshcore_gui.ble.sync_sender`.  The protocol section below
is the same in meshcore-open.

Commands (client to BBS, ``TXT_TYPE_PLAIN`` DM, normal ACK; same
whitelist check as the other DM commands)::

    !xs <since_id> <since_del> <upto> [z]
    !xr <tag> <missing>

- ``since_id``: every record with ``id <= since_id`` is complete in the
  client copy.  ``since_del``: highest deletion sequence number processed
  (as in X1).  ``upto``: ``0`` = no upper bound; otherwise only records
  with ``since_id < id < upto``.  ``z``: reserved for compressed parts;
  this version accepts it and still sends plain parts only.
- ``missing``: comma-separated part indexes and ranges, e.g.
  ``3,7,12-14``.
- An invalid ``!xs`` gets ``Usage: !xs <since_id> <since_del> <upto> [z]``,
  an invalid ``!xr`` ``Usage: !xr <tag> <missing>``.  A server before
  v1.28.0 does not answer ``!xs`` at all.

Header (part 0, ``TXT_TYPE_PLAIN`` DM via the ACK'd DM queue, region of
the request)::

    X3|<tag>|<epoch>|<parts>|<n>|<more>|<del_seq>|<top_id>|<since_id>|<since_del>|<upto>|<dict>

- ``tag``: 2 base64 characters, new for every ``!xs``.  ``parts``: data
  parts, indexes ``1..parts``.  ``n``: records in this session, at most
  ``SYNC_X3_LIMIT`` (``config.py``).  ``more = 1``: older records below
  the lowest id of this session remain.  ``top_id``: highest record id in
  this session (``0`` when ``n = 0``).  ``dict``: always ``0`` (no
  compression; reserved).  The cursors of the request are echoed.

Data parts (indexes ``1..parts``, ``TXT_TYPE_CLI_DATA`` DMs, no ACK)::

    <tag>|<index>|<f><payload>

- ``f = P``: plain text lines; the only flag this version sends (``Z``
  is reserved for compressed parts; a client ignores a part with another
  flag).  Per-part deflate without a preset dictionary saved 2 of 27
  parts on the test board, so no compression is used.  A whole part is
  at most 160 UTF-8 bytes.
- The lines use the X1 formats (``R|``, ``-``, records, ``+``) and every
  line ends with a line feed.  Order: ``R|`` lines, ``-`` lines, then
  records in **descending** id.  A part holds whole lines only; only a
  record longer than one part is split, its ``+`` lines follow in the
  next part(s).  In X3 a line is at most 150 bytes, so it fits a part
  with its prefix.

Session gone: ``X3|<tag>|gone`` (PLAIN, region of the request) when an
``!xr`` refers to an unknown or expired session, or to a session of
another epoch.

Sending rules (BBS):

- The header goes first, via the DM queue (ACK, retries, region).  Data
  parts start only after the header is acknowledged.  No header ACK
  after the board's ``dm_max_attempts``: the session is dropped.
- Before each data part the contact is read from the device
  (``CMD_GET_CONTACT_BY_KEY``): without a known direct ``out_path`` the
  session stops.  Data parts are never flooded; when the device still
  reports a flood send, the session stops.
- One data part per ``SYNC_PART_INTERVAL`` seconds for the whole node,
  also with several sessions; the sender waits while other commands are
  queued.  meshcore-open assumes 3.0 s.
- ``!xr`` queues only the listed parts again (unknown indexes are
  ignored), same interval, same rules; it gets no PLAIN reply.
- A new ``!xs`` from the same client replaces its running session; its
  header replaces a queued older sync reply (``replace`` key).
- A session expires ``SYNC_SESSION_TTL`` seconds after its last part (or
  its creation, or its last ``!xr``).
- Airtime: the estimated airtime of the data parts sent in the last hour
  is capped by ``SYNC_AIRTIME_BUDGET_S``; above it the parts wait.
- A session stops when the database epoch is no longer the epoch it was
  built for (reset, also by another instance).
"""

# The service and its command handler share this module since v1.14.0;
# the v1.26.0 sync documentation pushed it past 1000 lines.  Splitting
# the module is a refactor outside the scope of the sync feature.
# pylint: disable=too-many-lines

import base64
import json
import os
import sqlite3
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from meshcore_gui.config import SYNC_X3_LIMIT, VERSION, debug_print
from meshcore_gui.services.bbs_config_store import DEFAULT_SYNC_LIMIT, BbsBoard
from meshcore_gui.services.bbs_sync import (
    X3_GONE,
    X3_HEADER_TAG,
    X3_LINE_MAX_BYTES,
    X3SessionStore,
    build_parts,
    parse_missing,
)

BBS_DIR = Path.home() / ".meshcore-gui" / "bbs"
BBS_DB_PATH = BBS_DIR / "bbs_messages.db"
BBS_RESET_DIR = BBS_DIR / "reset"
"""Directory of the JSON exports written by :meth:`BbsService.reset`
(v1.28.0)."""

RESET_EXPORT_FORMAT: str = "meshcore-gui-bbs-reset"
"""``format`` field of a reset export."""

RESET_EXPORT_FORMAT_VERSION: int = 1
"""``format_version`` field of a reset export."""

SYNC_LINE_MAX_BYTES: int = 160
"""Maximum UTF-8 bytes of one ``!x`` reply line: the firmware DM text
limit ``MAX_TEXT_LEN`` (same value as ``CommandHandler.MAX_DM_TEXT_BYTES``).
The DM sender splits replies on line boundaries, so a line within this
limit is never cut."""

SYNC_MAX_ID: int = 2 ** 63 - 1
"""Largest ``!x`` argument accepted: the SQLite INTEGER maximum.  Larger
values would raise ``OverflowError`` in the query."""

SYNC_HEADER_TAG: str = "X1"
"""First field of the ``!x`` reply header: sync protocol version 1."""

SYNC_HEADER_TAG_ECHO: str = "X2"
"""First field of the header inside a compressed reply (v1.26.4): ``X1``
plus the two cursors of the request."""

SYNC_COMPRESS_FLAG: str = "z"
"""Last argument of ``!x`` that asks for a compressed reply (v1.26.4)."""

SYNC_COMPRESSED_TAG: str = "Z1|"
"""Start of the first DM part of a compressed reply (v1.26.4)."""

HELP_SETTINGS_TAG: str = "X|"
"""Start of the delivery settings line in the reply to ``!h x`` (v1.27.0).
The line is ``X|a=<attempts>,f=<flood after>,w=<flood min wait s>,
k=<wait factor>``; an app ignores keys it does not know."""

SYNC_DEFLATE_LEVEL: int = 9
"""zlib level for the compressed reply: 9 = smallest output."""

SYNC_BASE64_PER_PART: int = SYNC_LINE_MAX_BYTES // 4 * 4
"""Base64 characters per DM part of a compressed reply: 160, a multiple
of 4 so every part ends on a base64 group.  The first part carries
:data:`SYNC_COMPRESSED_TAG` and therefore 156."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class BbsMessage:
    """A single BBS message.

    Attributes:
        id:           Database row id (``None`` before insert).
        channel:      MeshCore channel index the message arrived on.
        region:       Region tag (empty string when board has no regions).
        category:     Category tag.
        sender:       Display name of the sender.
        sender_key:   Public key of the sender (hex string).
        text:         Message body.
        timestamp:    UTC ISO-8601 timestamp string.
    """

    channel: int
    region: str
    category: str
    sender: str
    sender_key: str
    text: str
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    id: Optional[int] = None


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class BbsService:
    """SQLite-backed BBS storage service.

    Args:
        db_path: Path to the SQLite database file.
    """

    def __init__(self, db_path: Path = BBS_DB_PATH) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        """Create the database directory and schema if not present.

        Also stores the sync ``epoch`` (Unix seconds of the first start
        with v1.26.0 or later) in ``bbs_meta`` when it is not there yet;
        an existing epoch is never changed.
        """
        BBS_DIR.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=3000")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bbs_messages (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel     INTEGER NOT NULL,
                    region      TEXT    NOT NULL DEFAULT '',
                    category    TEXT    NOT NULL,
                    sender      TEXT    NOT NULL,
                    sender_key  TEXT    NOT NULL DEFAULT '',
                    text        TEXT    NOT NULL,
                    timestamp   TEXT    NOT NULL
                )
            """)
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_channel ON bbs_messages(channel)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_timestamp ON bbs_messages(timestamp)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS bbs_meta ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO bbs_meta (key, value) VALUES ('epoch', ?)",
                (str(int(time.time())),),
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS bbs_deleted ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "msg_id INTEGER NOT NULL, deleted_at TEXT NOT NULL)"
            )
            conn.commit()
        debug_print(f"BBS: database ready at {self._db_path}")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self._db_path), check_same_thread=False)

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def post_message(self, msg: BbsMessage) -> int:
        """Insert a BBS message and return its row id.

        Args:
            msg: ``BbsMessage`` dataclass to persist.

        Returns:
            Assigned ``rowid`` (also set on ``msg.id``).
        """
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    """INSERT INTO bbs_messages
                       (channel, region, category, sender, sender_key, text, timestamp)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (msg.channel, msg.region, msg.category,
                     msg.sender, msg.sender_key, msg.text, msg.timestamp),
                )
                conn.commit()
                msg.id = cur.lastrowid
                debug_print(
                    f"BBS: posted id={msg.id} ch={msg.channel} "
                    f"cat={msg.category} sender={msg.sender}"
                )
                return msg.id

    def delete_message(self, msg_id: int) -> bool:
        """Delete a single BBS message by row id.

        Only called from the GUI (``BbsPanel``).  There is deliberately
        no mesh command (``!``-DM or channel text) that reaches this
        method, so messages can only be removed by the operator of this
        meshcore-gui instance.

        A deleted message is recorded in ``bbs_deleted`` in the same
        transaction (v1.26.0), so ``!x`` can report it to clients.

        Args:
            msg_id: Database row id.

        Returns:
            ``True`` if a row was deleted, ``False`` if not found.
        """
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM bbs_messages WHERE id = ?", (msg_id,)
                )
                deleted = cur.rowcount > 0
                if deleted:
                    conn.execute(
                        "INSERT INTO bbs_deleted (msg_id, deleted_at) VALUES (?, ?)",
                        (msg_id, datetime.now(timezone.utc).isoformat()),
                    )
                conn.commit()
        debug_print(f"BBS: delete id={msg_id} → {'deleted' if deleted else 'not found'}")
        return deleted

    # ------------------------------------------------------------------
    # Read  (channels is a list to support multi-channel boards)
    # ------------------------------------------------------------------

    def get_messages(
        self,
        channels: List[int],
        region: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 5,
        offset: int = 0,
    ) -> List[BbsMessage]:
        """Return messages for a set of channels, newest first.

        Args:
            channels: MeshCore channel indices to query (board's channel list).
            region:   Optional region filter (case-insensitive).
            category: Optional category filter (case-insensitive).
            limit:    Maximum number of messages to return.
            offset:   Number of messages to skip (for pagination).

        Returns:
            List of ``BbsMessage`` objects, newest first.
        """
        if not channels:
            return []
        placeholders = ",".join("?" * len(channels))
        query = (
            f"SELECT id, channel, region, category, sender, sender_key, text, timestamp "
            f"FROM bbs_messages WHERE channel IN ({placeholders})"
        )
        params: list = list(channels)
        if region:
            query += " AND region = ? COLLATE NOCASE"
            params.append(region)
        if category:
            query += " AND category = ? COLLATE NOCASE"
            params.append(category)
        query += " ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(query, params).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def search_messages(
        self,
        channels: List[int],
        text_query: str,
        region: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[BbsMessage]:
        """Full-text search across message bodies (case-insensitive substring).

        Args:
            channels:   MeshCore channel indices to query.
            text_query: Substring to search for (case-insensitive).
            region:     Optional region filter.
            category:   Optional category filter.

        Returns:
            All matching ``BbsMessage`` objects, newest first.
        """
        if not channels or not text_query:
            return []
        placeholders = ",".join("?" * len(channels))
        query = (
            f"SELECT id, channel, region, category, sender, sender_key, text, timestamp "
            f"FROM bbs_messages WHERE channel IN ({placeholders})"
            f" AND text LIKE ? COLLATE NOCASE"
        )
        params: list = list(channels) + [f"%{text_query}%"]
        if region:
            query += " AND region = ? COLLATE NOCASE"
            params.append(region)
        if category:
            query += " AND category = ? COLLATE NOCASE"
            params.append(category)
        query += " ORDER BY timestamp DESC"

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(query, params).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def get_all_messages(
        self,
        channels: List[int],
        region: Optional[str] = None,
        category: Optional[str] = None,
    ) -> List[BbsMessage]:
        """Return all messages for a set of channels (oldest first).

        Args:
            channels: MeshCore channel indices to query.
            region:   Optional region filter.
            category: Optional category filter.

        Returns:
            List of ``BbsMessage`` objects, oldest first.
        """
        if not channels:
            return []
        placeholders = ",".join("?" * len(channels))
        query = (
            f"SELECT id, channel, region, category, sender, sender_key, text, timestamp "
            f"FROM bbs_messages WHERE channel IN ({placeholders})"
        )
        params: list = list(channels)
        if region:
            query += " AND region = ?"
            params.append(region)
        if category:
            query += " AND category = ?"
            params.append(category)
        query += " ORDER BY timestamp ASC"

        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(query, params).fetchall()
        return [self._row_to_msg(r) for r in rows]

    # ------------------------------------------------------------------
    # Sync (v1.26.0)
    # ------------------------------------------------------------------

    def get_epoch(self) -> str:
        """Return the sync epoch of this database.

        Returns:
            Unix seconds as decimal string, stored in ``bbs_meta`` on the
            first start with v1.26.0 or later.  A new database (file
            removed) gets a new epoch, which tells clients that ids
            start again.  The resolution is one second, so a database
            re-created within the same second gets the same epoch.
            ``"0"`` when no epoch row exists.
        """
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT value FROM bbs_meta WHERE key = 'epoch'"
                ).fetchone()
        return row[0] if row else "0"

    def get_messages_since(
        self, channels: List[int], since_id: int, limit: int,
    ) -> List[BbsMessage]:
        """Return messages with an id above *since_id*, lowest id first.

        Args:
            channels: MeshCore channel indices of the board.
            since_id: Highest id the client already has; ``0`` = all.
            limit:    Maximum number of messages returned.

        Returns:
            Up to *limit* ``BbsMessage`` objects ordered by id ascending;
            empty when *channels* is empty.
        """
        if not channels:
            return []
        placeholders = ",".join("?" * len(channels))
        query = (
            f"SELECT id, channel, region, category, sender, sender_key, text, timestamp "
            f"FROM bbs_messages WHERE channel IN ({placeholders}) AND id > ? "
            f"ORDER BY id ASC LIMIT ?"
        )
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    query, list(channels) + [since_id, limit]
                ).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def get_messages_window(
        self, channels: List[int], since_id: int, upto: int, limit: int,
    ) -> List[BbsMessage]:
        """Return messages with ``since_id < id < upto``, highest id first (v1.28.0).

        Args:
            channels: MeshCore channel indices of the board.
            since_id: Highest id the client has complete; ``0`` = all.
            upto:     Upper bound (exclusive); ``0`` = no upper bound.
            limit:    Maximum number of messages returned.

        Returns:
            Up to *limit* ``BbsMessage`` objects ordered by id descending;
            empty when *channels* is empty.
        """
        if not channels:
            return []
        placeholders = ",".join("?" * len(channels))
        query = (
            f"SELECT id, channel, region, category, sender, sender_key, text, timestamp "
            f"FROM bbs_messages WHERE channel IN ({placeholders}) AND id > ? "
            f"AND (? = 0 OR id < ?) ORDER BY id DESC LIMIT ?"
        )
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    query, list(channels) + [since_id, upto, upto, limit]
                ).fetchall()
        return [self._row_to_msg(r) for r in rows]

    def count_messages(self) -> int:
        """Return the number of messages in the database, all channels (v1.28.0).

        Returns:
            Row count of ``bbs_messages``: what :meth:`reset` removes.
        """
        with self._lock:
            with self._connect() as conn:
                return int(conn.execute("SELECT COUNT(*) FROM bbs_messages").fetchone()[0])

    def reset(self, export_dir: Optional[Path] = None) -> Tuple[int, Path]:
        """Export and remove every message, restart numbering, set a new epoch (v1.28.0).

        Runs in one SQLite transaction started with ``BEGIN IMMEDIATE``:
        other instances on the same file wait via their busy timeout.  The
        JSON export (:meth:`_write_export`) is written inside the
        transaction, before the deletes; when it fails the transaction is
        rolled back and the database is unchanged.  The database file is
        not replaced, so other running instances keep a valid connection.

        Args:
            export_dir: Directory of the export; default
                :data:`BBS_RESET_DIR`.  Created when missing.

        Returns:
            Tuple of (number of messages removed, path of the export).

        Raises:
            OSError: When the export cannot be written (nothing changed).
            sqlite3.Error: When the database cannot be changed.  When the
                commit fails after the export was written, the export file
                is kept.
        """
        export_dir = BBS_RESET_DIR if export_dir is None else export_dir
        with self._lock:
            conn = sqlite3.connect(
                str(self._db_path), isolation_level=None, check_same_thread=False,
            )
            try:
                conn.execute("PRAGMA busy_timeout=3000")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    messages = self._all_rows(conn, "SELECT * FROM bbs_messages ORDER BY id")
                    deleted = self._all_rows(conn, "SELECT * FROM bbs_deleted ORDER BY seq")
                    row = conn.execute(
                        "SELECT value FROM bbs_meta WHERE key = 'epoch'"
                    ).fetchone()
                    old_epoch = row[0] if row else "0"
                    try:
                        old_number = int(old_epoch)
                    except ValueError:
                        old_number = 0
                    new_epoch = str(max(int(time.time()), old_number + 1))
                    path = self._write_export(
                        export_dir, old_epoch, new_epoch, messages, deleted,
                    )
                    conn.execute("DELETE FROM bbs_messages")
                    conn.execute("DELETE FROM bbs_deleted")
                    conn.execute(
                        "DELETE FROM sqlite_sequence "
                        "WHERE name IN ('bbs_messages', 'bbs_deleted')"
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO bbs_meta (key, value) VALUES ('epoch', ?)",
                        (new_epoch,),
                    )
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                try:
                    conn.execute("COMMIT")
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    debug_print(f"BBS: reset failed at commit; export kept at {path}")
                    raise
            finally:
                conn.close()
        debug_print(
            f"BBS: reset — {len(messages)} message(s) and {len(deleted)} "
            f"deletion(s) removed, epoch {old_epoch} -> {new_epoch}, export {path}"
        )
        return len(messages), path

    @staticmethod
    def _all_rows(conn: sqlite3.Connection, query: str) -> List[Dict[str, object]]:
        """Return every row of *query* as a dict with all columns as stored.

        Args:
            conn:  Open connection.
            query: ``SELECT *`` query.

        Returns:
            One dict per row, keys = column names, values unconverted.
        """
        cursor = conn.execute(query)
        names = [col[0] for col in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    @staticmethod
    def _write_export(
        export_dir: Path,
        old_epoch: str,
        new_epoch: str,
        messages: List[Dict[str, object]],
        deleted: List[Dict[str, object]],
    ) -> Path:
        """Write the reset export atomically and return its path (v1.28.0).

        The file is written to a temporary file in *export_dir*, flushed
        with ``fsync`` and then renamed.  An existing file is never
        overwritten.

        Args:
            export_dir: Target directory, created when missing.
            old_epoch:  Epoch before the reset.
            new_epoch:  Epoch after the reset.
            messages:   All rows of ``bbs_messages``, ascending id.
            deleted:    All rows of ``bbs_deleted``, ascending seq.

        Returns:
            Path of ``bbs_reset_<old_epoch>_<UTC yyyymmdd-HHMMSS>.json``.

        Raises:
            OSError: When the directory or file cannot be written, or the
                file already exists.
        """
        now = datetime.now(timezone.utc)
        export_dir.mkdir(parents=True, exist_ok=True)
        path = export_dir / f"bbs_reset_{old_epoch}_{now.strftime('%Y%m%d-%H%M%S')}.json"
        if path.exists():
            raise FileExistsError(f"reset export already exists: {path}")
        content = {
            "format": RESET_EXPORT_FORMAT,
            "format_version": RESET_EXPORT_FORMAT_VERSION,
            "meshcore_gui_version": VERSION,
            "reset_at": now.isoformat(),
            "old_epoch": old_epoch,
            "new_epoch": new_epoch,
            "message_count": len(messages),
            "deleted_count": len(deleted),
            "messages": messages,
            "deleted": deleted,
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=".bbs_reset_", suffix=".tmp", dir=str(export_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(content, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return path

    def get_deletions_since(self, since_seq: int) -> Tuple[List[int], int]:
        """Return operator deletions after *since_seq*.

        Args:
            since_seq: Highest deletion sequence number the client has
                       processed; ``0`` = all.

        Returns:
            Tuple of (message ids deleted after *since_seq*, in deletion
            order; highest sequence number in ``bbs_deleted``, ``0`` when
            nothing was ever deleted).
        """
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT msg_id FROM bbs_deleted WHERE seq > ? ORDER BY seq",
                    (since_seq,),
                ).fetchall()
                last = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM bbs_deleted"
                ).fetchone()[0]
        return [r[0] for r in rows], int(last)

    @staticmethod
    def _row_to_msg(row: tuple) -> BbsMessage:
        return BbsMessage(
            id=row[0], channel=row[1], region=row[2], category=row[3],
            sender=row[4], sender_key=row[5], text=row[6], timestamp=row[7],
        )

    # ------------------------------------------------------------------
    # Retention
    # ------------------------------------------------------------------

    def purge_expired(self, channels: List[int], retention_hours: int) -> int:
        """Delete messages older than *retention_hours* for a set of channels.

        Args:
            channels:        MeshCore channel indices to purge.
            retention_hours: Messages older than this are deleted.

        Returns:
            Number of rows deleted.
        """
        if not channels:
            return 0
        cutoff = (
            datetime.now(timezone.utc) - timedelta(hours=retention_hours)
        ).isoformat()
        placeholders = ",".join("?" * len(channels))
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    f"DELETE FROM bbs_messages WHERE channel IN ({placeholders}) AND timestamp < ?",
                    list(channels) + [cutoff],
                )
                conn.commit()
                deleted = cur.rowcount
                if deleted:
                    debug_print(
                        f"BBS: purged {deleted} expired messages from ch={channels}"
                    )
                return deleted

    def purge_board(self, board: BbsBoard) -> int:
        """Delete expired messages of *board*, per category (v1.26.0).

        Each configured category uses ``board.retention_days_for()``;
        messages in a category that is no longer configured use
        ``board.default_retention_days``.  A period of ``0`` days keeps
        the messages forever.  Category names are compared
        case-insensitively; ages are measured from the stored
        ``timestamp``.  Deletions are not recorded in ``bbs_deleted``.

        Args:
            board: ``BbsBoard`` whose channels and retention apply.

        Returns:
            Number of rows deleted.
        """
        if not board.channels:
            return 0
        now = datetime.now(timezone.utc)
        ch_marks = ",".join("?" * len(board.channels))
        configured = [c.upper() for c in board.categories]
        deleted = 0
        with self._lock:
            with self._connect() as conn:
                for cat in configured:
                    days = board.retention_days_for(cat)
                    if days == 0:
                        continue
                    cutoff = (now - timedelta(days=days)).isoformat()
                    deleted += conn.execute(
                        f"DELETE FROM bbs_messages WHERE channel IN ({ch_marks}) "
                        f"AND UPPER(category) = ? AND timestamp < ?",
                        list(board.channels) + [cat, cutoff],
                    ).rowcount
                if board.default_retention_days > 0:
                    cutoff = (
                        now - timedelta(days=board.default_retention_days)
                    ).isoformat()
                    query = (
                        f"DELETE FROM bbs_messages WHERE channel IN ({ch_marks}) "
                        f"AND timestamp < ?"
                    )
                    params = list(board.channels) + [cutoff]
                    if configured:
                        cat_marks = ",".join("?" * len(configured))
                        query += f" AND UPPER(category) NOT IN ({cat_marks})"
                        params += configured
                    deleted += conn.execute(query, params).rowcount
                conn.commit()
        if deleted:
            debug_print(
                f"BBS: purged {deleted} expired messages from ch={board.channels}"
            )
        return deleted

    def purge_all_expired(self, boards) -> None:
        """Run retention cleanup for all boards.

        Since v1.26.0 retention is per category (:meth:`purge_board`);
        :meth:`purge_expired` is kept for callers with a single period.

        Args:
            boards: Iterable of ``BbsBoard`` instances.
        """
        for board in boards:
            self.purge_board(board)


# ---------------------------------------------------------------------------
# Command handler
# ---------------------------------------------------------------------------

class BbsCommandHandler:
    """Parses BBS commands arriving as DMs and delegates to :class:`BbsService`.

    Entry point
    ~~~~~~~~~~~
    All BBS commands arrive as **Direct Messages** addressed to the node's
    own public key.  :meth:`handle_dm` is the sole public entry point and is
    called directly from
    :class:`~meshcore_gui.ble.events.EventHandler.on_contact_msg`.
    It is completely independent of :class:`~meshcore_gui.services.bot.MeshBot`.

    Command syntax
    ~~~~~~~~~~~~~~
    Both styles are accepted:

    Short syntax::

        !p [region] <abbrev> <text>   — post a message
        !r [region] [abbrev]          — read (5 most recent)

    Full syntax::

        !bbs post [region] <category> <text>
        !bbs read [region] [category]
        !bbs help

    Machine syntax (v1.26.0), see the module docstring::

        !x [since_id] [since_del]     — sync: messages, retention, deletions
        !x <since_id> <since_del> z   — same, compressed (v1.26.4)
        !xs <since_id> <since_del> <upto> [z] — sync X3 (v1.28.0)
        !xr <tag> <missing>           — resend X3 data parts (v1.28.0)

    Category abbreviations are computed automatically as the shortest unique
    prefix per category within the configured list.  ``!r`` and ``!bbs help``
    always include the abbreviation table in the reply.

    Args:
        service:      Shared ``BbsService`` instance.
        config_store: ``BbsConfigStore`` instance for live board config.
        sync_sessions: X3 session store shared with the sync sender
                      (v1.28.0).  ``None``: ``!xs`` and ``!xr`` are not
                      handled (no reply), as on a server before v1.28.0.
    """

    READ_LIMIT: int = 5

    SYNC_LIMIT: int = DEFAULT_SYNC_LIMIT
    """Default maximum number of message records in one ``!x`` reply.

    Since v1.27.0 the board's ``sync_limit`` applies (BBS settings, 1-50,
    default this value); history of the default: 10 in v1.26.0-v1.26.2, 50
    in v1.26.3-v1.26.4, 10 since v1.26.5.  Every ``!x`` round costs a
    request DM from the client plus the header and ``R`` lines (up to one
    extra DM part) on top of the records; each reply part is sent only after
    the ACK of the previous one.  Fewer rounds mean fewer packets, but the
    whole NNO board (34 records) took 9 compressed DM parts in one reply,
    and on a lossy path (logs of 18-11-2026) no such reply delivered more
    than 2 parts in 13 requests; the client then started again from the same
    cursor.  With 10 records a compressed reply takes about 4 parts, and
    every complete reply moves the client's cursor, also for a client that
    does not resume from a broken-off reply.  When the DM sender drops the
    rest of a reply after the board's ``dm_max_attempts`` (default
    ``DM_MAX_ATTEMPTS``), the client asks again from the highest complete
    record it received; the meshcore-open BBS client also keeps its
    ``since_del`` until a reply has all ``lines`` lines, so deletions at the
    end are not skipped.
    """

    def __init__(
        self,
        service: BbsService,
        config_store,
        sync_sessions: Optional[X3SessionStore] = None,
    ) -> None:
        self._service = service
        self._config_store = config_store
        self._sync_sessions = sync_sessions

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def handle_channel_msg(
        self,
        channel_idx: int,
        sender: str,
        sender_key: str,
        text: str,
    ) -> Optional[str]:
        """Handle a channel message on a configured BBS channel.

        Called from ``EventHandler.on_channel_msg`` **after** the message
        has been stored.

        Design rule:
        - only ``!bbs`` is handled on the linked BBS channel;
        - it whitelists the sender public key for later DM-BBS use;
        - help/read/post/search commands are DM-only.

        Args:
            channel_idx: MeshCore channel index the message arrived on.
            sender:      Display name of the sender.
            sender_key:  Public key of the sender (hex string).
            text:        Raw message text.

        Returns:
            Reply string to post on the channel, or ``None``.
        """
        board = self._config_store.get_single_board()
        if board is None:
            return None
        if channel_idx not in board.channels:
            return None

        text = (text or "").strip()
        if text.lower() != "!bbs":
            return None
        if not sender_key:
            debug_print("BBS: !bbs ignored on channel because sender key is empty")
            # The sender is not in this node's contact list: a channel
            # message carries no public key, only an advert does.
            return "BBS: unknown sender. Send a flood advert first, then !bbs again."
        added = self._config_store.add_allowed_key(sender_key)
        if added:
            return "Add to BBS OK. Use !h in DM-BBS for help."
        return "Already on BBS whitelist. Use !h in DM-BBS for help."

    # ------------------------------------------------------------------

    def handle_dm(
        self,
        sender: str,
        sender_key: str,
        text: str,
    ) -> Optional[str]:
        """Parse a DM addressed to this node and return a reply (or ``None``).

        This is the **only** entry point for BBS commands.  It is called
        directly by ``EventHandler.on_contact_msg`` when a DM arrives whose
        text starts with ``!``.  The bot is never involved.

        The board is looked up from the single configured board via
        ``BbsConfigStore.get_single_board()``.

        Args:
            sender:     Display name of the DM sender.
            sender_key: Public key of the sender (hex string).
            text:       Raw DM text.

        Returns:
            Reply string to send back as DM, or ``None`` for silent drop.
        """
        text = (text or "").strip()
        first = text.split()[0].lower() if text else ""
        if not first.startswith("!"):
            return None

        board = self._config_store.get_single_board()
        if board is None:
            debug_print("BBS: no board configured, ignoring DM")
            return None

        # Whitelist check (accept full-key/prefix matches in both directions)
        if board.allowed_keys:
            sender_key_up = (sender_key or "").upper()
            allowed = False
            for key in board.allowed_keys:
                key_up = (key or "").upper()
                if sender_key_up and key_up and (
                    sender_key_up == key_up
                    or sender_key_up.startswith(key_up)
                    or key_up.startswith(sender_key_up)
                ):
                    allowed = True
                    break
            if not allowed:
                debug_print(
                    f"BBS: silently dropping DM from {sender} "
                    f"(key not in whitelist for board '{board.id}')"
                )
                return None

        # Channel for storing posted messages
        channel_idx = board.channels[0] if board.channels else 0

        # Route by command prefix
        if first in ("!p",):
            rest = text[len(first):].strip()
            return self._handle_post_short(board, channel_idx, sender, sender_key, rest)

        if first in ("!r",):
            rest = text[len(first):].strip()
            return self._handle_read_short(board, rest)

        if first in ("!s",):
            rest = text[len(first):].strip()
            return self._handle_search(board, rest)

        if first in ("!help", "!h"):
            rest = text[len(first):].split()
            return self._handle_help(
                board, settings=[w.lower() for w in rest[:1]] == ["x"],
            )

        if first == "!x":
            rest = text[len(first):].strip()
            return self._handle_sync(board, rest)

        if first == "!xs" and self._sync_sessions is not None:
            rest = text[len(first):].strip()
            return self._handle_sync_x3(board, sender_key, rest)

        if first == "!xr" and self._sync_sessions is not None:
            rest = text[len(first):].strip()
            return self._handle_resend_x3(sender_key, rest)

        if first == "!bbs":
            parts = text.split(None, 2)
            sub = parts[1].lower() if len(parts) > 1 else ""
            rest = parts[2] if len(parts) > 2 else ""
            if sub == "post":
                return self._handle_post(board, channel_idx, sender, sender_key, rest)
            if sub == "read":
                return self._handle_read(board, rest)
            if sub == "help":
                return self._handle_help(board)
            return "Use !bbs on the linked channel for whitelist bootstrap."

        # Unknown !-command
        return None

    # ------------------------------------------------------------------
    # Abbreviation helpers
    # ------------------------------------------------------------------

    @staticmethod
    def compute_abbreviations(categories: List[str]) -> Dict[str, str]:
        """Compute shortest unique prefix for each category.

        Returns a dict mapping ``abbrev.upper()`` → ``category``.

        Examples::

            ["URGENT", "MEDICAL", "LOGISTICS", "STATUS", "GENERAL"]
            → {"U": "URGENT", "M": "MEDICAL", "L": "LOGISTICS",
               "S": "STATUS", "G": "GENERAL"}

            ["MEDICAL", "MISSING"]
            → {"ME": "MEDICAL", "MI": "MISSING"}
        """
        abbrevs: Dict[str, str] = {}
        cats_upper = [c.upper() for c in categories]
        for cat in cats_upper:
            for length in range(1, len(cat) + 1):
                prefix = cat[:length]
                # Unique if no other category starts with this prefix
                if sum(1 for c in cats_upper if c.startswith(prefix)) == 1:
                    abbrevs[prefix] = cat
                    break
        return abbrevs

    def _abbrev_table(self, categories: List[str]) -> str:
        """Return a compact abbreviation table string, e.g. ``U=URGENT M=MEDICAL``."""
        abbrevs = self.compute_abbreviations(categories)
        # abbrevs maps prefix → full name; invert for display
        inv = {v: k for k, v in abbrevs.items()}
        cats_upper = [c.upper() for c in categories]
        return " ".join(f"{inv[c]}={c}" for c in cats_upper if c in inv)

    def _resolve_category(self, token: str, categories: List[str]) -> Optional[str]:
        """Resolve *token* to a category via exact match or abbreviation.

        Returns the matching category string (original case from board
        config), or ``None`` if unresolvable.
        """
        token_up = token.upper()
        cats_upper = [c.upper() for c in categories]

        # Exact match first
        if token_up in cats_upper:
            return categories[cats_upper.index(token_up)]

        # Abbreviation match
        abbrevs = self.compute_abbreviations(categories)
        if token_up in abbrevs:
            matched = abbrevs[token_up]
            return categories[cats_upper.index(matched)]

        return None

    def _resolve_region(self, token: str, regions: List[str]) -> Optional[str]:
        """Resolve *token* to a region via exact (case-insensitive) match."""
        token_up = token.upper()
        regs_upper = [r.upper() for r in regions]
        if token_up in regs_upper:
            return regions[regs_upper.index(token_up)]
        return None

    # ------------------------------------------------------------------
    # Short syntax — !p and !r
    # ------------------------------------------------------------------

    def _handle_post_short(self, board, channel_idx, sender, sender_key, args):
        """Handle ``!p [region] <abbrev> <text>``."""
        regions = board.regions
        categories = board.categories

        # First token may be a region; split loosely to detect it
        first_tokens = args.split(None, 1) if args else []

        region = ""
        remainder = args  # everything after optional region

        if regions and first_tokens:
            resolved_r = self._resolve_region(first_tokens[0], regions)
            if resolved_r:
                region = resolved_r
                remainder = first_tokens[1] if len(first_tokens) > 1 else ""

        # Split remainder into exactly [category/abbrev, full_text]
        cat_and_text = remainder.split(None, 1) if remainder else []

        if len(cat_and_text) < 2:
            abbr = self._abbrev_table(categories)
            return f"Usage: !p [region] <cat> <text> | {abbr}"

        cat_token, text = cat_and_text[0], cat_and_text[1]

        category = self._resolve_category(cat_token, categories)
        if category is None:
            abbr = self._abbrev_table(categories)
            return f"Unknown category '{cat_token}'. Valid: {abbr}"

        msg = BbsMessage(
            channel=channel_idx,
            region=region, category=category,
            sender=sender, sender_key=sender_key, text=text,
        )
        self._service.post_message(msg)
        region_label = f" [{region}]" if region else ""
        return f"Posted #{msg.id} [{category}]{region_label}: {text[:60]}"

    def _handle_read_short(self, board, args):
        """Handle ``!r [region] [abbrev] [from-to]``.

        Range syntax: ``!r U 6-10`` returns messages 6 to 10 (1-indexed,
        newest first).  Without a range the default is 1-5 (five most recent).
        Bare ``!r`` returns the most recent messages across all categories.
        """
        regions = board.regions
        categories = board.categories
        tokens = args.split() if args else []

        region = None
        category = None
        offset = 0
        limit = self.READ_LIMIT

        # Optional region (only if board has regions configured)
        if tokens and regions:
            resolved_r = self._resolve_region(tokens[0], regions)
            if resolved_r:
                region = resolved_r
                tokens = tokens[1:]

        # Optional category / abbreviation
        if tokens:
            # Check if token is a range (e.g. "6-10") rather than a category
            if not self._is_range(tokens[0]):
                category = self._resolve_category(tokens[0], categories)
                if category is None:
                    abbr = self._abbrev_table(categories)
                    return f"Unknown category '{tokens[0]}'. Valid: {abbr}"
                tokens = tokens[1:]

        # Optional range
        if tokens and self._is_range(tokens[0]):
            offset, limit = self._parse_range(tokens[0])
            if offset is None:
                return f"Invalid range '{tokens[0]}'. Use e.g. 6-10 or 1-20."

        return self._format_messages(
            board, region, category,
            offset=offset, limit=limit,
            include_abbrevs=False,
        )

    def _handle_search(self, board, args):
        """Handle ``!s [region] <abbrev> <query>`` — full-text search.

        Searches all messages in the given category for the query string
        (case-insensitive substring match) and returns all matches.

        Usage: ``!s U zoektekst``  or  ``!s Zwolle U zoektekst``
        """
        regions = board.regions
        categories = board.categories

        first_tokens = args.split(None, 1) if args else []

        region = None
        remainder = args

        # Optional region
        if regions and first_tokens:
            resolved_r = self._resolve_region(first_tokens[0], regions)
            if resolved_r:
                region = resolved_r
                remainder = first_tokens[1] if len(first_tokens) > 1 else ""

        # Category + query
        cat_and_query = remainder.split(None, 1) if remainder else []
        if len(cat_and_query) < 2:
            abbr = self._abbrev_table(categories)
            return f"Usage: !s [region] <cat> <query> | {abbr}"

        cat_token, query = cat_and_query[0], cat_and_query[1].strip()
        category = self._resolve_category(cat_token, categories)
        if category is None:
            abbr = self._abbrev_table(categories)
            return f"Unknown category '{cat_token}'. Valid: {abbr}"

        messages = self._service.search_messages(
            board.channels,
            text_query=query,
            region=region,
            category=category,
        )
        if not messages:
            return f"BBS: no results for '{query}' in [{category}]."
        lines = [f"Search [{category}] '{query}': {len(messages)} result(s)"]
        for m in messages:
            ts = m.timestamp[:16].replace("T", " ")
            region_label = f"[{m.region}] " if m.region else ""
            lines.append(f"{ts} {m.sender} {region_label}{m.text}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Range helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_range(token: str) -> bool:
        """Return True if *token* looks like a range (e.g. ``6-10``)."""
        parts = token.split("-")
        if len(parts) != 2:
            return False
        return parts[0].isdigit() and parts[1].isdigit()

    @staticmethod
    def _parse_range(token: str):
        """Parse ``'from-to'`` into ``(offset, limit)``.

        ``'1-5'`` → offset=0, limit=5 (messages 1 to 5, 1-indexed newest first).
        ``'6-10'`` → offset=5, limit=5.

        Returns ``(None, None)`` on invalid input.
        """
        try:
            parts = token.split("-")
            start = int(parts[0])
            end = int(parts[1])
            if start < 1 or end < start:
                return None, None
            return start - 1, end - start + 1
        except (ValueError, IndexError):
            return None, None

    # ------------------------------------------------------------------
    # Full syntax — !bbs post / read
    # ------------------------------------------------------------------

    def _handle_post(self, board, channel_idx, sender, sender_key, args):
        """Handle ``!bbs post [region] <category> <text>``."""
        regions = board.regions
        categories = board.categories

        # First token may be a region; split loosely to detect it
        first_tokens = args.split(None, 1) if args else []

        region = ""
        remainder = args  # everything after optional region

        if regions and first_tokens:
            resolved_r = self._resolve_region(first_tokens[0], regions)
            if resolved_r:
                region = resolved_r
                remainder = first_tokens[1] if len(first_tokens) > 1 else ""

        # Split remainder into exactly [category, full_text]
        cat_and_text = remainder.split(None, 1) if remainder else []

        if len(cat_and_text) < 2:
            abbr = self._abbrev_table(categories)
            region_hint = " [region]" if regions else ""
            return f"Usage: !bbs post{region_hint} <cat> <text> | {abbr}"

        cat_token, text = cat_and_text[0], cat_and_text[1]
        category = self._resolve_category(cat_token, categories)
        if category is None:
            abbr = self._abbrev_table(categories)
            return f"Unknown category '{cat_token}'. Valid: {abbr}"

        msg = BbsMessage(
            channel=channel_idx,
            region=region, category=category,
            sender=sender, sender_key=sender_key, text=text,
        )
        self._service.post_message(msg)
        region_label = f" [{region}]" if region else ""
        return f"Posted #{msg.id} [{category}]{region_label}: {text[:60]}"

    def _handle_read(self, board, args):
        """Handle ``!bbs read [region] [category] [from-to]``."""
        regions = board.regions
        categories = board.categories
        tokens = args.split() if args else []

        region = None
        category = None
        offset = 0
        limit = self.READ_LIMIT

        if tokens and regions:
            resolved_r = self._resolve_region(tokens[0], regions)
            if resolved_r:
                region = resolved_r
                tokens = tokens[1:]

        if tokens and not self._is_range(tokens[0]):
            category = self._resolve_category(tokens[0], categories)
            if category is None:
                abbr = self._abbrev_table(categories)
                return f"Unknown category '{tokens[0]}'. Valid: {abbr}"
            tokens = tokens[1:]

        if tokens and self._is_range(tokens[0]):
            offset, limit = self._parse_range(tokens[0])
            if offset is None:
                return f"Invalid range '{tokens[0]}'. Use e.g. 6-10."

        return self._format_messages(
            board, region, category,
            offset=offset, limit=limit,
            include_abbrevs=False,
        )

    # ------------------------------------------------------------------
    # Sync — !x (v1.26.0)
    # ------------------------------------------------------------------

    def _handle_sync(self, board: BbsBoard, args: str) -> str:
        """Handle ``!x [since_id] [since_del] [z]`` and build the sync reply.

        The reply format is described in the module docstring.  Every
        line is at most :data:`SYNC_LINE_MAX_BYTES` UTF-8 bytes.  With the
        flag :data:`SYNC_COMPRESS_FLAG` after both numbers the reply is
        compressed (v1.26.4, see :meth:`_compress_reply`).

        Args:
            board: Active ``BbsBoard``.
            args:  Text after ``!x``: up to two whole numbers from ``0``
                   to :data:`SYNC_MAX_ID`, ASCII digits only, optionally
                   followed by :data:`SYNC_COMPRESS_FLAG` when both
                   numbers are given.

        Returns:
            Multi-line sync reply, or the usage line
            ``Usage: !x <since_id> <since_del>`` when *args* is not valid
            (unchanged in v1.26.4, so clients that test for it keep
            working).
        """
        tokens = args.split() if args else []
        compressed = len(tokens) == 3 and tokens[2] == SYNC_COMPRESS_FLAG
        numbers = tokens[:2] if compressed else tokens
        if len(numbers) > 2 or not all(
            t.isascii() and t.isdigit() and int(t) <= SYNC_MAX_ID for t in numbers
        ):
            return "Usage: !x <since_id> <since_del>"
        since_id = int(numbers[0]) if numbers else 0
        since_del = int(numbers[1]) if len(numbers) > 1 else 0

        header, lines = self._sync_body(board, since_id, since_del)
        if not compressed:
            return "\n".join([f"{SYNC_HEADER_TAG}|{header}"] + lines)
        # Every line, the last one too, ends with a line feed, so a
        # client that inflates part of the reply sees which lines are whole.
        return self._compress_reply("\n".join(
            [f"{SYNC_HEADER_TAG_ECHO}|{header}|{since_id}|{since_del}"] + lines
        ) + "\n")

    def _sync_body(
        self, board: BbsBoard, since_id: int, since_del: int,
    ) -> Tuple[str, List[str]]:
        """Build the header fields and the lines of a sync reply.

        Args:
            board:     Active ``BbsBoard``.
            since_id:  Highest message id the client has.
            since_del: Highest deletion sequence number the client has.

        Returns:
            Tuple of (header without its tag:
            ``<epoch>|<n>|<more>|<del_seq>|<n_del>|<lines>``, the lines
            after the header: ``R`` lines, records with their ``+``
            lines, ``-`` lines).
        """
        batch = self._service.get_messages_since(
            board.channels, since_id, board.sync_limit + 1,
        )
        more = len(batch) > board.sync_limit
        records = batch[:board.sync_limit]
        deleted_ids, del_seq = self._service.get_deletions_since(since_del)

        abbrev_of = self._abbrev_of(board)
        lines = self._pack_items("R|", self._retention_items(board, abbrev_of))
        for msg in records:
            lines += self._record_lines(msg, abbrev_of)
        lines += self._pack_items("-", [str(i) for i in deleted_ids])
        header = (
            f"{self._service.get_epoch()}|{len(records)}|"
            f"{int(more)}|{del_seq}|{len(deleted_ids)}|{len(lines)}"
        )
        return header, lines

    def _abbrev_of(self, board: BbsBoard) -> Dict[str, str]:
        """Return the mapping upper-case category name → abbreviation.

        Args:
            board: Active ``BbsBoard``.

        Returns:
            Abbreviation per configured category.
        """
        return {
            cat: abbr
            for abbr, cat in self.compute_abbreviations(board.categories).items()
        }

    @staticmethod
    def _retention_items(board: BbsBoard, abbrev_of: Dict[str, str]) -> List[str]:
        """Return the items of the ``R`` lines: ``*:<days>`` and ``<abbr>:<days>``.

        Args:
            board:     Active ``BbsBoard``.
            abbrev_of: Result of :meth:`_abbrev_of`.

        Returns:
            Retention items in board category order, ``*`` first.
        """
        return [f"*:{board.default_retention_days}"] + [
            f"{abbrev_of.get(cat.upper(), cat.upper())}:{board.retention_days_for(cat)}"
            for cat in board.categories
        ]

    # ------------------------------------------------------------------
    # Sync X3 — !xs / !xr (v1.28.0)
    # ------------------------------------------------------------------

    def _handle_sync_x3(self, board: BbsBoard, sender_key: str, args: str) -> str:
        """Handle ``!xs <since_id> <since_del> <upto> [z]``: start an X3 session.

        Builds the plain data parts, stores the session (replacing a
        running session of the same client) and returns the header.  The
        flag ``z`` is accepted and ignored: this version sends no
        compressed parts (header ``dict = 0``).  The session
        starts sending once the header is acknowledged (see
        ``CommandHandler`` and ``SyncSender``).

        Args:
            board:      Active ``BbsBoard``.
            sender_key: Public key (prefix) of the client.
            args:       Text after ``!xs``.

        Returns:
            The X3 header, or the usage line when *args* is not valid.
        """
        usage = "Usage: !xs <since_id> <since_del> <upto> [z]"
        tokens = args.split() if args else []
        compressed = len(tokens) == 4 and tokens[3] == SYNC_COMPRESS_FLAG
        numbers = tokens[:3] if compressed else tokens
        if len(numbers) != 3 or not all(
            t.isascii() and t.isdigit() and int(t) <= SYNC_MAX_ID for t in numbers
        ):
            return usage
        since_id, since_del, upto = (int(t) for t in numbers)

        batch = self._service.get_messages_window(
            board.channels, since_id, upto, SYNC_X3_LIMIT + 1,
        )
        more = len(batch) > SYNC_X3_LIMIT
        records = batch[:SYNC_X3_LIMIT]
        deleted_ids, del_seq = self._service.get_deletions_since(since_del)
        abbrev_of = self._abbrev_of(board)
        lines = self._pack_items(
            "R|", self._retention_items(board, abbrev_of), X3_LINE_MAX_BYTES,
        )
        lines += self._pack_items("-", [str(i) for i in deleted_ids], X3_LINE_MAX_BYTES)
        for msg in records:
            lines += self._record_lines(msg, abbrev_of, X3_LINE_MAX_BYTES)

        epoch = self._service.get_epoch()
        session = self._sync_sessions.create(
            sender_key, epoch, lambda tag: build_parts(tag, lines),
        )
        top_id = records[0].id if records else 0
        debug_print(
            f"BBS X3 {session.tag} for {sender_key[:8]}: {len(session.parts)} part(s), "
            f"{len(records)} record(s), more={int(more)}"
        )
        # dict = 0: this version sends plain parts only, also when the
        # client offers ``z`` (accepted and ignored).
        return (
            f"{X3_HEADER_TAG}|{session.tag}|{epoch}|{len(session.parts)}|"
            f"{len(records)}|{int(more)}|{del_seq}|{top_id}|{since_id}|"
            f"{since_del}|{upto}|0"
        )

    def _handle_resend_x3(self, sender_key: str, args: str) -> Optional[str]:
        """Handle ``!xr <tag> <missing>``: queue the listed parts again.

        Args:
            sender_key: Public key (prefix) of the client.
            args:       Text after ``!xr``.

        Returns:
            ``None`` when the parts are queued (no PLAIN reply),
            ``X3|<tag>|gone`` when the session is unknown, expired or of
            another epoch, or the usage line when *args* is not valid.
        """
        tokens = args.split() if args else []
        missing = parse_missing(tokens[1]) if len(tokens) == 2 else None
        if missing is None:
            return "Usage: !xr <tag> <missing>"
        tag = tokens[0]
        session = self._sync_sessions.get(sender_key, tag)
        if session is None or session.epoch != self._service.get_epoch():
            if session is not None:
                self._sync_sessions.remove(sender_key, tag)
            debug_print(f"BBS X3 {tag} for {sender_key[:8]}: !xr for unknown session")
            return f"{X3_HEADER_TAG}|{tag}|{X3_GONE}"
        queued = [i for i in missing if i <= len(session.parts) and i not in session.pending]
        session.pending.extend(queued)
        session.last_activity = time.monotonic()
        debug_print(
            f"BBS X3 {tag} for {sender_key[:8]}: !xr queued {len(queued)} part(s)"
        )
        return None

    @staticmethod
    def _compress_reply(text: str) -> str:
        """Compress a sync reply into DM-sized base64 lines (v1.26.4).

        *text* is compressed as one raw deflate stream and encoded as
        base64.  The first line is :data:`SYNC_COMPRESSED_TAG` plus the
        first 156 characters (the largest multiple of 4 that fits next to
        the tag in :data:`SYNC_LINE_MAX_BYTES`), every next line
        :data:`SYNC_BASE64_PER_PART` characters, the last line the rest.
        Each line fits one DM part exactly, so the DM splitter
        (``CommandHandler._split_reply``) keeps one line per part, and
        each line except the last ends on a 4-character base64 group.

        Args:
            text: Complete reply with ``X2`` header.

        Returns:
            Base64 lines joined with a line feed; never empty.
        """
        comp = zlib.compressobj(SYNC_DEFLATE_LEVEL, zlib.DEFLATED, -15)
        data = comp.compress(text.encode("utf-8")) + comp.flush()
        encoded = base64.b64encode(data).decode("ascii")
        # Largest multiple of 4 that fits next to the tag: 156.
        first = (SYNC_LINE_MAX_BYTES - len(SYNC_COMPRESSED_TAG)) // 4 * 4
        lines = [SYNC_COMPRESSED_TAG + encoded[:first]]
        lines += [
            encoded[i:i + SYNC_BASE64_PER_PART]
            for i in range(first, len(encoded), SYNC_BASE64_PER_PART)
        ]
        return "\n".join(lines)

    @staticmethod
    def _sync_field(value: str) -> str:
        """Make *value* safe for a non-final ``|``-separated sync field.

        Args:
            value: Raw sender or region text.

        Returns:
            *value* with ``|`` replaced by ``/`` and line breaks by spaces.
        """
        return " ".join((value or "").replace("|", "/").splitlines())

    @staticmethod
    def _cut_utf8(text: str, max_bytes: int) -> Tuple[str, str]:
        """Split *text* after at most *max_bytes* UTF-8 bytes.

        Never splits a multi-byte character.

        Args:
            text:      Text to split.
            max_bytes: Byte budget for the first part, ``>= 4``.

        Returns:
            Tuple of (leading part within *max_bytes*, rest).  The
            leading part is at least one character when *text* is not
            empty.
        """
        head = text.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
        if not head and text:
            head = text[:1]
        return head, text[len(head):]

    def _record_lines(
        self,
        msg: BbsMessage,
        abbrev_of: Dict[str, str],
        max_bytes: int = SYNC_LINE_MAX_BYTES,
    ) -> List[str]:
        """Return the sync lines for one message record.

        Args:
            msg:       Message to encode.
            abbrev_of: Mapping upper-case category name → abbreviation,
                       for the configured categories.
            max_bytes: Maximum UTF-8 bytes per line; default
                       :data:`SYNC_LINE_MAX_BYTES` (``!x``), X3 passes
                       ``X3_LINE_MAX_BYTES`` (v1.28.0).

        Returns:
            One record line, followed by ``+<id>|`` continuation lines
            when the record exceeds *max_bytes*.
            ``CommandHandler._split_reply`` strips trailing whitespace per
            line, so whitespace at a cut is moved to the start of the next
            line, unless that part would then be only whitespace.

        Warning:
            A continuation part of only whitespace keeps it and loses it to
            the DM sender: an inner run of whitespace loses
            ``160 - len("+<id>|")`` bytes (157 for ids 1-9) per full part.
            Trailing whitespace of the text is lost entirely.
        """
        cat = abbrev_of.get(msg.category.upper(), msg.category.upper())
        text = " ".join((msg.text or "").splitlines())
        line = (
            f"{msg.id}|{self._to_unix(msg.timestamp)}|{cat}|"
            f"{self._sync_field(msg.region)}|{self._sync_field(msg.sender)}|{text}"
        )
        first, rest = self._keep_whitespace(*self._cut_utf8(line, max_bytes))
        lines = [first]
        prefix = f"+{msg.id}|"
        budget = max_bytes - len(prefix.encode("utf-8"))
        while rest:
            part, rest = self._keep_whitespace(*self._cut_utf8(rest, budget))
            lines.append(prefix + part)
        return lines

    @staticmethod
    def _keep_whitespace(head: str, rest: str) -> Tuple[str, str]:
        """Move whitespace at the end of *head* to the start of *rest*.

        Args:
            head: Leading part of a cut, as returned by :meth:`_cut_utf8`.
            rest: Remainder of the cut.

        Returns:
            Tuple of (*head* without trailing whitespace, that whitespace
            followed by *rest*).  Unchanged when *rest* is empty (nothing
            follows) or when *head* is only whitespace (the cut must make
            progress).
        """
        kept = head.rstrip()
        if not rest or not kept:
            return head, rest
        return kept, head[len(kept):] + rest

    @staticmethod
    def _pack_items(
        prefix: str, items: List[str], max_bytes: int = SYNC_LINE_MAX_BYTES,
    ) -> List[str]:
        """Pack comma-separated *items* into lines of at most the byte limit.

        Args:
            prefix:    Line prefix, e.g. ``"R|"`` or ``"-"``.
            items:     Short ASCII items (each far below the limit).
            max_bytes: Maximum UTF-8 bytes per line; default
                       :data:`SYNC_LINE_MAX_BYTES` (``!x``), X3 passes
                       ``X3_LINE_MAX_BYTES`` (v1.28.0).

        Returns:
            Lines ``<prefix><item>,<item>,...``, each at most *max_bytes*
            bytes; empty when *items* is empty.
        """
        lines: List[str] = []
        current = ""
        for item in items:
            candidate = f"{current},{item}" if current else item
            if current and len((prefix + candidate).encode("utf-8")) > max_bytes:
                lines.append(prefix + current)
                candidate = item
            current = candidate
        if current:
            lines.append(prefix + current)
        return lines

    @staticmethod
    def _to_unix(timestamp: str) -> int:
        """Convert a stored ISO-8601 timestamp to Unix seconds.

        Args:
            timestamp: ISO-8601 string; without UTC offset it is taken
                       as UTC.

        Returns:
            Whole seconds since 1970-01-01T00:00:00Z; ``0`` when the
            string cannot be parsed.
        """
        try:
            moment = datetime.fromisoformat(timestamp)
        except (TypeError, ValueError):
            return 0
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return int(moment.timestamp())

    # ------------------------------------------------------------------
    # Shared message formatter
    # ------------------------------------------------------------------

    def _format_messages(
        self,
        board,
        region,
        category,
        offset: int = 0,
        limit: int = None,
        include_abbrevs: bool = False,
    ) -> str:
        if limit is None:
            limit = self.READ_LIMIT
        messages = self._service.get_messages(
            board.channels,
            region=region,
            category=category,
            limit=limit,
            offset=offset,
        )
        lines = []
        if include_abbrevs:
            lines.append(self._handle_help(board))
        if not messages:
            lines.append("BBS: no messages found.")
            return "\n".join(lines)
        for m in messages:
            ts = m.timestamp[:16].replace("T", " ")
            region_label = f"[{m.region}] " if m.region else ""
            lines.append(f"{ts} {m.sender} [{m.category}] {region_label}{m.text}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Help
    # ------------------------------------------------------------------

    def delivery_settings(self) -> Dict[str, float]:
        """Return the DM delivery settings for BBS replies (v1.27.0).

        Read from the configured board on every call, so a change in the
        BBS settings applies to the next reply without a restart.

        Returns:
            ``send_dm`` command keys ``max_attempts``, ``flood_after``,
            ``flood_min_wait`` (s) and ``wait_factor`` with the board's
            values, or the ``config.py`` defaults when no board exists.
        """
        board = self._config_store.get_single_board() or BbsBoard(id="", name="")
        return {
            "max_attempts": board.dm_max_attempts,
            "flood_after": board.dm_flood_after,
            "flood_min_wait": board.dm_flood_min_wait,
            "wait_factor": board.dm_wait_factor,
        }

    @staticmethod
    def _settings_line(board: BbsBoard) -> str:
        """Return the delivery settings line of ``!h x`` (v1.27.0).

        Args:
            board: Board whose sync settings are announced.

        Returns:
            :data:`HELP_SETTINGS_TAG` followed by ``a=<max attempts>,
            f=<flood after>,w=<flood min wait s>,k=<wait factor>``, numbers
            without trailing zeros, e.g. ``X|a=3,f=2,w=30,k=1.2``.
        """
        return (
            f"{HELP_SETTINGS_TAG}a={board.dm_max_attempts:g},"
            f"f={board.dm_flood_after:g},w={board.dm_flood_min_wait:g},"
            f"k={board.dm_wait_factor:g}"
        )

    def _handle_help(self, board, settings: bool = False) -> str:
        """Return the help text for *board*, one part per line.

        The parts are separated by newlines so the DM sender can split a
        help text longer than one DM (160 UTF-8 bytes, firmware
        ``MAX_TEXT_LEN``) on line boundaries into several DMs, just like
        a ``!r`` reply.  As one line the text was refused by the device
        once regions and categories made it longer than that limit.

        The board name (the linked whitelist channels) is not shown: the
        BBS is used by DM, so a channel name in the help was confusing.

        With *settings* (``!h x``, v1.27.0) the third line is the
        delivery settings line (:meth:`_settings_line`), so an app can
        compute how long the BBS may spend on one reply part.  The first
        and the last line stay as before: a client that parses the plain
        help reads only those.

        Args:
            board: Board whose regions and categories are shown.
            settings: True to add the delivery settings line.

        Returns:
            Multi-line help text.
        """
        abbr = self._abbrev_table(board.categories)
        lines = [
            "BBS",
            "!p [cat] [text] | !r [cat] [1-5] | !s [cat] [query]",
        ]
        if settings:
            lines.append(self._settings_line(board))
        if board.regions:
            lines.append(f"Regions: {', '.join(board.regions)}")
        if abbr:
            lines.append(abbr)
        return "\n".join(lines)
