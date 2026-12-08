from __future__ import annotations

from dataclasses import dataclass

from bridge.rts.contracts import Role


SLOW_ROLES = (Role.COMMANDER, Role.LAND, Role.BUILD, Role.AIR, Role.NAVY)


@dataclass(frozen=True, slots=True)
class SeatReply:
    """Provider-neutral response returned by any model seat."""

    session_id: str
    text: str
    stop_reason: str
    written_files: tuple[str, ...] = ()
