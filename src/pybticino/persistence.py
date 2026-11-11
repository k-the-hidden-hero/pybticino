"""Optional storage hook that lets signaling sessions outlive the client.

The bridge allocates a peer slot per WebRTC session and releases it only
when the client terminates the session, or when its own expiry reaps it.
Session state lives in memory (``SignalingClient._sessions``) and is cleared
on disconnect, so a process that stops without terminating — a Home Assistant
restart, a reload, a dropped signaling socket — can no longer free the slot
its previous self had opened, and later offers are refused with
``{"code": 1, "message": "Max number of peers reached"}``.

A caller that can store the open sessions across restarts plugs in a
:class:`SessionPersistence`: the client persists every session it learns,
and on each connect terminates the persisted ones it no longer holds, so no
peer slot is left behind by an unclean stop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class PersistedSession:
    """A signaling session worth remembering across restarts.

    Attributes:
        session_id: The RTC session id the server assigned.
        tag_id: The tag under which the device knows the session, if known.
        device_id: The bridge the session was opened with, if known.
        timestamp: When this process last saw the session, epoch seconds.

    """

    session_id: str
    tag_id: str | None
    device_id: str | None
    timestamp: float


class SessionPersistence(Protocol):
    """Storage for signaling sessions, provided by the caller.

    Implementations must make ``save_session`` and ``clear_session`` safe
    under concurrent tasks: the client may persist one session while
    clearing another.
    """

    async def save_session(self, record: PersistedSession) -> None:
        """Store record, replacing any record with the same session_id."""
        ...

    async def clear_session(self, session_id: str) -> None:
        """Forget the record for session_id; a missing one is not an error."""
        ...

    async def load_sessions(self) -> list[PersistedSession]:
        """Return every stored record."""
        ...
