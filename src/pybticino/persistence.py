"""Optional storage hook that lets signaling sessions outlive the client.

The bridge allocates a peer slot per WebRTC session and releases it only
when the client terminates the session, or when its own expiry reaps it.
Session state lives in memory (``SignalingClient._sessions``) and is cleared
on disconnect, so a process that stops without terminating — a Home Assistant
crash, a kill, a reload, a dropped signaling socket — loses the ids it would
need to end a session the server still holds open.

A caller that can store the open sessions across restarts plugs in a
:class:`SessionPersistence`: the client persists every session it opens or answers,
and on each connect terminates the persisted ones it no longer holds, so the
peer slot left behind by an unclean stop is freed as soon as the process is
back, instead of waiting for the bridge's own expiry. A terminate that
arrives after the bridge has already expired the session is absorbed as a
harmless ``"Nil session"`` ack.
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
