"""
BBS sync protocol X3 (v1.28.0): part building and session store.

The protocol itself is described in the module docstring of
:mod:`meshcore_gui.services.bbs_service` (section *Sync protocol X3*).
This module holds the parts of it that do not touch the database or the
radio:

- :func:`build_parts` -- packs sync lines into independent plain data
  parts (``P``) of at most :data:`X3_PART_MAX_BYTES`.  This version uses
  no compression: per-part deflate without a preset dictionary saved 2 of
  27 parts on the test board, and a dictionary is not maintained.
- :func:`parse_missing` -- parses the part list of ``!xr``.
- :func:`header_tag` -- tells the event handler which reply is an X3
  header, so its ``send_dm`` command can start the session once the
  header is acknowledged.
- :class:`X3Session` / :class:`X3SessionStore` -- the running sessions,
  one per client, in memory.

Threading
~~~~~~~~~
The store is used only in the worker thread: ``BbsCommandHandler.handle_dm``
runs from ``EventHandler.on_contact_msg`` (MeshCore event callback) and
:class:`~meshcore_gui.ble.sync_sender.SyncSender` runs in the worker main
loop, both on the worker's asyncio event loop.  It therefore has no lock.
"""

import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

X3_HEADER_TAG: str = "X3"
"""First field of the X3 header and of the ``gone`` reply."""

X3_GONE: str = "gone"
"""Third field of the reply to ``!xr`` for an unknown or expired session,
or a session of another epoch."""

X3_PART_MAX_BYTES: int = 160
"""Maximum UTF-8 bytes of one data part, prefix included: the firmware DM
text limit ``MAX_TEXT_LEN``."""

X3_MAX_PART_INDEX: int = 9999
"""Highest part index :func:`build_parts` assumes when it reserves room
for the part prefix.  A session holds at most ``SYNC_X3_LIMIT`` records
(default 50), far below this."""

X3_LINE_MAX_BYTES: int = (
    X3_PART_MAX_BYTES - len(f"xx|{X3_MAX_PART_INDEX}|P".encode("utf-8")) - 1
)
"""Maximum UTF-8 bytes of one sync line in an X3 session: one line with its
line feed always fits a plain part with the longest prefix (150)."""

X3_FLAG_PLAIN: str = "P"
"""Payload flag: plain text lines (the only flag sent by this version;
``Z`` is reserved for compressed parts in a later version)."""

X3_TAG_ALPHABET: str = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
)
"""Characters of a session tag (base64 alphabet; never ``|``)."""

X3_TAG_LEN: int = 2
"""Characters of a session tag."""


def decode_part(part: str) -> List[str]:
    """Decode one plain data part into its lines (used by tests).

    Args:
        part: Complete data part ``<tag>|<index>|P<lines>``.

    Returns:
        The lines of the part without their line feeds.

    Raises:
        ValueError: When the part is malformed or not plain.
    """
    fields = part.split("|", 2)
    if len(fields) != 3 or not fields[2]:
        raise ValueError(f"not an X3 data part: {part[:20]!r}")
    flag, text = fields[2][0], fields[2][1:]
    if flag != X3_FLAG_PLAIN:
        raise ValueError(f"unknown payload flag {flag!r}")
    if not text.endswith("\n"):
        raise ValueError("payload does not end with a line feed")
    return text[:-1].split("\n")


def _encode_part(prefix: str, lines: List[str]) -> str:
    """Return the plain data part for *lines*.

    Args:
        prefix: ``<tag>|<index>|``.
        lines:  Whole sync lines of the part.

    Returns:
        Complete data part, every line followed by a line feed.
    """
    return prefix + X3_FLAG_PLAIN + "".join(line + "\n" for line in lines)


def build_parts(tag: str, lines: List[str]) -> List[str]:
    """Pack whole sync lines into independent plain data parts.

    Lines are added to the current part as long as it stays within
    :data:`X3_PART_MAX_BYTES`; each part holds whole lines only and is
    readable on its own.

    Args:
        tag:   Session tag.
        lines: Sync lines in send order, each at most
               :data:`X3_LINE_MAX_BYTES` UTF-8 bytes.

    Returns:
        Data parts ``<tag>|<index>|<f><payload>``, index from 1.

    Raises:
        ValueError: When a line is longer than :data:`X3_LINE_MAX_BYTES`.
    """
    parts: List[str] = []
    current: List[str] = []
    for line in lines:
        if len(line.encode("utf-8")) > X3_LINE_MAX_BYTES:
            raise ValueError(f"sync line too long for X3: {line[:30]!r}")
        prefix = f"{tag}|{len(parts) + 1}|"
        candidate = _encode_part(prefix, current + [line])
        if len(candidate.encode("utf-8")) <= X3_PART_MAX_BYTES:
            current.append(line)
            continue
        parts.append(_encode_part(prefix, current))
        current = [line]
    if current:
        parts.append(_encode_part(f"{tag}|{len(parts) + 1}|", current))
    return parts


def parse_missing(text: str) -> Optional[List[int]]:
    """Parse the part list of ``!xr``: indexes and ranges, e.g. ``3,7,12-14``.

    Args:
        text: Comma-separated whole numbers and ranges ``a-b`` (``a <= b``),
              ASCII digits only.

    Returns:
        Sorted unique part indexes (``>= 1``), or ``None`` when *text* is
        not valid.  A range is limited to :data:`X3_MAX_PART_INDEX`.
    """
    indexes = set()
    for item in text.split(","):
        bounds = item.split("-")
        if len(bounds) > 2 or not all(
            b.isascii() and b.isdigit() and len(b) <= 5 for b in bounds
        ):
            return None
        low, high = int(bounds[0]), int(bounds[-1])
        if low < 1 or high < low or high > X3_MAX_PART_INDEX:
            return None
        indexes.update(range(low, high + 1))
    return sorted(indexes)


def header_tag(reply: str) -> str:
    """Return the session tag when *reply* is an X3 header.

    Args:
        reply: Reply text from ``BbsCommandHandler.handle_dm``.

    Returns:
        The tag of an ``X3|<tag>|<epoch>|...`` header (12 fields), or an
        empty string for any other reply, ``gone`` included.
    """
    fields = (reply or "").split("|")
    if len(fields) == 12 and fields[0] == X3_HEADER_TAG:
        return fields[1]
    return ""


@dataclass
class X3Session:
    """One X3 sync session of one client.

    Attributes:
        pubkey:        Client key as received (``pubkey_prefix``, hex).
        tag:           Session tag.
        epoch:         BBS epoch the parts were built for; the sender
                       stops the session when the database epoch differs
                       (BBS reset, also by another instance).
        parts:         Data parts, index ``i`` at ``parts[i - 1]``.
        pending:       Part indexes still to send, in send order.
        started:       True once the header is acknowledged.
        last_activity: ``time.monotonic()`` of creation, of the last part
                       sent or of the last ``!xr``; the session expires
                       ``SYNC_SESSION_TTL`` seconds later.
        sent:          Parts sent for the first time.
        resent:        Parts sent again after ``!xr``.
        sent_once:     Indexes sent at least once.
        waiting_logged: True once the airtime wait is logged.
    """

    pubkey: str
    tag: str
    epoch: str
    parts: List[str]
    pending: Deque[int] = field(default_factory=deque)
    started: bool = False
    last_activity: float = field(default_factory=time.monotonic)
    sent: int = 0
    resent: int = 0
    sent_once: set = field(default_factory=set)
    waiting_logged: bool = False


class X3SessionStore:
    """Running X3 sessions, at most one per client (key: lower-case pubkey)."""

    def __init__(self) -> None:
        self._sessions: Dict[str, X3Session] = {}

    @staticmethod
    def _key(pubkey: str) -> str:
        """Return the store key of *pubkey*.

        Args:
            pubkey: Client key (prefix), any case.

        Returns:
            *pubkey* in lower case.
        """
        return (pubkey or "").lower()

    def create(self, pubkey: str, epoch: str, parts_for_tag) -> X3Session:
        """Create a session for *pubkey*, replacing its running session.

        Args:
            pubkey:        Client key.
            epoch:         Current BBS epoch.
            parts_for_tag: Callable ``tag -> List[str]`` that builds the
                           data parts for the new tag.

        Returns:
            The new session, not yet started, with every part pending.
        """
        old = self._sessions.get(self._key(pubkey))
        tag = self._new_tag(old.tag if old else "")
        parts = parts_for_tag(tag)
        session = X3Session(
            pubkey=pubkey, tag=tag, epoch=epoch, parts=parts,
            pending=deque(range(1, len(parts) + 1)),
        )
        self._sessions[self._key(pubkey)] = session
        return session

    @staticmethod
    def _new_tag(previous: str) -> str:
        """Return a random tag that differs from *previous*.

        Args:
            previous: Tag of the session being replaced, or empty.

        Returns:
            :data:`X3_TAG_LEN` characters from :data:`X3_TAG_ALPHABET`.
        """
        while True:
            tag = "".join(secrets.choice(X3_TAG_ALPHABET) for _ in range(X3_TAG_LEN))
            if tag != previous:
                return tag

    def get(self, pubkey: str, tag: str) -> Optional[X3Session]:
        """Return the running session of *pubkey* when its tag is *tag*.

        Args:
            pubkey: Client key.
            tag:    Session tag.

        Returns:
            The session, or ``None`` when there is none with that tag.
        """
        session = self._sessions.get(self._key(pubkey))
        return session if session is not None and session.tag == tag else None

    def remove(self, pubkey: str, tag: str) -> Optional[X3Session]:
        """Remove the session of *pubkey* when its tag is *tag*.

        Args:
            pubkey: Client key.
            tag:    Session tag.

        Returns:
            The removed session, or ``None`` when it was not running.
        """
        session = self.get(pubkey, tag)
        if session is not None:
            del self._sessions[self._key(pubkey)]
        return session

    def sessions(self) -> List[X3Session]:
        """Return all running sessions.

        Returns:
            A new list; changing it does not change the store.
        """
        return list(self._sessions.values())

    def expire(self, now: float, ttl: float) -> List[X3Session]:
        """Remove sessions without activity for more than *ttl* seconds.

        Args:
            now: ``time.monotonic()`` value.
            ttl: ``SYNC_SESSION_TTL``.

        Returns:
            The removed sessions.
        """
        gone = [s for s in self._sessions.values() if now - s.last_activity > ttl]
        for session in gone:
            del self._sessions[self._key(session.pubkey)]
        return gone

    def clear(self) -> None:
        """Remove every session."""
        self._sessions.clear()
