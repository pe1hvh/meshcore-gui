"""
Sender of BBS sync X3 data parts (v1.28.0).

Sends the data parts of the X3 sessions in
:class:`~meshcore_gui.services.bbs_sync.X3SessionStore` as DMs with
``txt_type`` ``TXT_TYPE_CLI_DATA`` (1).  The firmware sends no ACK for
these, so parts go out back-to-back at ``SYNC_PART_INTERVAL``; the client
asks for missing parts with ``!xr``.  The protocol is described in
:mod:`meshcore_gui.services.bbs_service` (section *Sync protocol X3*).

Separate from the ACK'd DM queues in :mod:`meshcore_gui.ble.commands`:
:meth:`SyncSender.step` is called once per worker main-loop iteration,
sends at most one part and never waits for anything but the device's
reply to that one command.

Firmware facts (MeshCore companion_radio, ``CMD_SEND_TXT_MSG``):

- For ``CLI_DATA`` the companion uses its own unique RTC timestamp, so a
  resent part has a new packet hash and is not dropped by repeaters.
- It sends direct when the contact's ``out_path`` is known and floods
  otherwise; ``RESP_CODE_SENT`` byte 1 is ``1`` for a flood.
- The ``meshcore`` lib's ``send_cmd()`` sends ``TXT_TYPE_CLI_COMMAND`` (3)
  to a chat contact, which the receiving companion runs as a CLI command;
  the frame is therefore built here with ``txt_type = 1``.
"""

import math
import time
from collections import deque
from typing import Deque, Optional, Tuple

from meshcore import EventType

from meshcore_gui.config import (
    SYNC_AIRTIME_BUDGET_S,
    SYNC_PART_INTERVAL,
    SYNC_SESSION_TTL,
    debug_print,
)
from meshcore_gui.services.bbs_sync import X3Session, X3SessionStore

CMD_SEND_TXT_MSG: int = 2
"""Companion command code: send a text DM."""

CMD_GET_CONTACT_BY_KEY: int = 30
"""Companion command code: read one contact (with its ``out_path``)."""

TXT_TYPE_CLI_DATA: int = 1
"""``txt_type`` of a data part: no ACK from the receiving firmware."""

MSG_SENT_FLOOD: int = 1
"""``type`` in the ``MSG_SENT`` payload when the device flooded the DM."""

OUT_PATH_UNKNOWN: int = -1
"""``out_path_len`` the ``meshcore`` lib reports when no path is known."""

AIRTIME_WINDOW_S: float = 3600.0
"""Window of the airtime budget (``SYNC_AIRTIME_BUDGET_S`` per hour)."""

# LoRa preset of the mesh (SF7 / 62.5 kHz / CR 4/5) and the firmware
# preamble for SF <= 8 (RadioLibWrapper::preambleLengthForSF: 32 symbols).
LORA_SF: int = 7
LORA_BW_HZ: float = 62500.0
LORA_CR: int = 1
LORA_PREAMBLE_SYMBOLS: int = 32

CIPHER_BLOCK_SIZE: int = 16
"""Block size of the DM encryption (MeshCore ``CIPHER_BLOCK_SIZE``)."""


def estimate_airtime_s(text_bytes: int, path_bytes: int) -> float:
    """Estimate the airtime of one direct ``TXT_MSG`` packet sent by this node.

    Packet: header (1) + path length (1) + path + destination hash (1) +
    source hash (1) + MAC (2) + encrypted ``timestamp(4) + flags(1) +
    text``, padded to the cipher block size.  Airtime per the Semtech
    LoRa formula with explicit header and CRC.

    Args:
        text_bytes: UTF-8 bytes of the part.
        path_bytes: Bytes of the stored ``out_path``.

    Returns:
        Estimated time on air in seconds.
    """
    encrypted = math.ceil((5 + text_bytes) / CIPHER_BLOCK_SIZE) * CIPHER_BLOCK_SIZE
    payload = 1 + 1 + path_bytes + 1 + 1 + 2 + encrypted
    symbol_ms = (2 ** LORA_SF) / LORA_BW_HZ * 1000
    low_rate = 1 if symbol_ms > 16 else 0
    symbols = 8 + max(
        math.ceil((8 * payload - 4 * LORA_SF + 28 + 16) / (4 * (LORA_SF - 2 * low_rate)))
        * (LORA_CR + 4),
        0,
    )
    return ((LORA_PREAMBLE_SYMBOLS + 4.25) + symbols) * symbol_ms / 1000


class SyncSender:
    """Sends X3 data parts, one per ``SYNC_PART_INTERVAL`` for the whole node.

    Args:
        mc:            Connected MeshCore instance.
        shared:        SharedData: ``has_pending_commands`` and
                       ``get_contact_by_prefix`` (full public key).
        sessions:      X3 session store shared with ``BbsCommandHandler``.
        epoch_reader:  Returns the current BBS epoch
                       (``BbsService.get_epoch``); a session of another
                       epoch is stopped (reset, also by another instance).
    """

    def __init__(self, mc, shared, sessions: X3SessionStore, epoch_reader) -> None:
        self._mc = mc
        self._shared = shared
        self._sessions = sessions
        self._epoch_reader = epoch_reader
        self._next_send_at = 0.0
        self._airtime: Deque[Tuple[float, float]] = deque()

    # ------------------------------------------------------------------
    # Header outcome (called by CommandHandler)
    # ------------------------------------------------------------------

    def on_header_delivered(self, pubkey: str, tag: str) -> None:
        """Start sending the data parts once the header is acknowledged.

        Args:
            pubkey: Recipient key of the header DM.
            tag:    Session tag from the header.
        """
        session = self._sessions.get(pubkey, tag)
        if session is None:
            debug_print(f"BBS X3 {tag} to {pubkey[:8]}: header confirmed, session gone")
            return
        session.started = True
        session.last_activity = time.monotonic()
        debug_print(
            f"BBS X3 {tag} to {pubkey[:8]}: header confirmed, "
            f"sending {len(session.parts)} part(s)"
        )

    def on_header_failed(self, pubkey: str, tag: str) -> None:
        """Drop the session when its header was not acknowledged.

        Args:
            pubkey: Recipient key of the header DM.
            tag:    Session tag from the header.
        """
        if self._sessions.remove(pubkey, tag) is not None:
            debug_print(f"BBS X3 {tag} to {pubkey[:8]}: aborted, header not confirmed")

    def is_active(self) -> bool:
        """Return True while a started session still has parts to send.

        Returns:
            True when at least one part is waiting.
        """
        return any(s.started and s.pending for s in self._sessions.sessions())

    # ------------------------------------------------------------------
    # Main-loop step
    # ------------------------------------------------------------------

    async def step(self) -> None:
        """Send at most one data part.

        Expires idle sessions, then waits for the interval and for an
        empty command queue.  The session whose last part is longest ago
        sends next.
        """
        now = time.monotonic()
        for session in self._sessions.expire(now, SYNC_SESSION_TTL):
            debug_print(
                f"BBS X3 {session.tag} to {session.pubkey[:8]}: expired "
                f"({session.sent} sent, {session.resent} resent)"
            )
        if now < self._next_send_at or self._shared.has_pending_commands():
            return
        ready = [s for s in self._sessions.sessions() if s.started and s.pending]
        if not ready:
            return
        session = min(ready, key=lambda s: s.last_activity)
        if session.epoch != self._epoch_reader():
            self._abort(session, "BBS epoch changed (reset)")
            return

        index = session.pending[0]
        part = session.parts[index - 1]
        part_bytes = len(part.encode("utf-8"))
        while self._airtime and now - self._airtime[0][0] > AIRTIME_WINDOW_S:
            self._airtime.popleft()
        used = sum(seconds for _, seconds in self._airtime)
        if used + estimate_airtime_s(part_bytes, 0) > SYNC_AIRTIME_BUDGET_S:
            if not session.waiting_logged:
                debug_print(
                    f"BBS X3 {session.tag} to {session.pubkey[:8]}: airtime budget "
                    f"reached ({used:.1f} s of {SYNC_AIRTIME_BUDGET_S:.0f} s), waiting"
                )
                session.waiting_logged = True
            self._next_send_at = now + SYNC_PART_INTERVAL
            return
        session.waiting_logged = False

        contact = await self._read_contact(session)
        if contact is None:
            return
        path_len = int(contact.get("out_path_len", OUT_PATH_UNKNOWN))
        if path_len == OUT_PATH_UNKNOWN or path_len < 0:
            self._abort(session, "out_path unknown")
            return
        path_bytes = len(str(contact.get("out_path", "") or "")) // 2

        result = await self._mc.commands.send(
            self._frame(contact["public_key"], part),
            [EventType.MSG_SENT, EventType.ERROR],
        )
        self._next_send_at = time.monotonic() + SYNC_PART_INTERVAL
        if result is None or result.type == EventType.ERROR:
            self._abort(
                session,
                f"part {index} refused by device: "
                f"{result.payload if result else 'no response'}",
            )
            return
        seconds = estimate_airtime_s(part_bytes, path_bytes)
        self._airtime.append((now, seconds))
        session.pending.popleft()
        session.last_activity = time.monotonic()
        resend = index in session.sent_once
        if resend:
            session.resent += 1
        else:
            session.sent += 1
            session.sent_once.add(index)
        debug_print(
            f"BBS X3 {session.tag} to {session.pubkey[:8]}: part {index}/"
            f"{len(session.parts)} {'resent' if resend else 'sent'} "
            f"({part_bytes} B, {path_len} hop(s), ~{seconds:.2f} s airtime)"
        )
        if result.payload.get("type") == MSG_SENT_FLOOD:
            self._abort(session, f"part {index} went out as flood")
            return
        if not session.pending:
            debug_print(
                f"BBS X3 {session.tag} to {session.pubkey[:8]}: all parts sent "
                f"({session.sent} sent, {session.resent} resent)"
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _read_contact(self, session: X3Session) -> Optional[dict]:
        """Read the client's contact from the device, ``out_path`` included.

        The contact list in SharedData is refreshed only every
        ``CONTACT_REFRESH_SECONDS`` and does not follow path updates, so
        the device is asked directly (serial only, no airtime).

        Args:
            session: Session whose client is read.

        Returns:
            Contact dict as parsed by the ``meshcore`` lib, or ``None``
            when the session was stopped.
        """
        known = self._shared.get_contact_by_prefix(session.pubkey) or {}
        full_key = str(known.get("public_key", "") or "")
        if len(full_key) != 64:
            self._abort(session, "full public key of the client unknown")
            return None
        result = await self._mc.commands.send(
            bytes([CMD_GET_CONTACT_BY_KEY]) + bytes.fromhex(full_key),
            [EventType.NEXT_CONTACT, EventType.ERROR],
        )
        if result is None or result.type == EventType.ERROR:
            self._abort(session, "contact not found on device")
            return None
        contact = result.payload if isinstance(result.payload, dict) else {}
        if str(contact.get("public_key", "")).lower() != full_key.lower():
            self._abort(session, "device answered with another contact")
            return None
        return contact

    @staticmethod
    def _frame(public_key: str, part: str) -> bytes:
        """Build the ``CMD_SEND_TXT_MSG`` frame of a data part.

        Layout: command, ``txt_type`` 1, attempt 0, timestamp (4 bytes,
        little endian; the firmware replaces it for ``CLI_DATA``), the
        first 6 bytes of the public key, the text.

        Args:
            public_key: Full public key of the client (hex).
            part:       Data part text.

        Returns:
            Frame bytes.
        """
        return (
            bytes([CMD_SEND_TXT_MSG, TXT_TYPE_CLI_DATA, 0])
            + int(time.time()).to_bytes(4, "little")
            + bytes.fromhex(public_key)[:6]
            + part.encode("utf-8")
        )

    def _abort(self, session: X3Session, reason: str) -> None:
        """Stop *session* and log why.

        Args:
            session: Session to stop.
            reason:  Reason for the log line.
        """
        self._sessions.remove(session.pubkey, session.tag)
        debug_print(
            f"BBS X3 {session.tag} to {session.pubkey[:8]}: aborted, {reason} "
            f"({session.sent} sent, {session.resent} resent)"
        )
