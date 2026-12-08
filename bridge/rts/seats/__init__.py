"""Model-seat interfaces.

The runtime path is provider-neutral and uses OpenAI-compatible Chat Completions.
The older Kimi ACP implementation remains available through lazy compatibility
exports, but importing the active runtime no longer loads or selects it.
"""
from __future__ import annotations

from .protocol import SLOW_ROLES, SeatReply

__all__ = [
    "ACPClient",
    "ACPConfigurationError",
    "ACPError",
    "ACPProtocolError",
    "ACPResponseError",
    "ACPSeat",
    "ACPTimeoutError",
    "ACPTransport",
    "COMMANDER_MODEL_ID",
    "MIDDLE_MODEL_ID",
    "SEAT_CONFIGS",
    "SLOW_ROLES",
    "SeatConfig",
    "SeatPool",
    "SeatReply",
    "SeatResult",
    "SubprocessACPTransport",
]

_ACP_EXPORTS = {
    "ACPClient", "ACPConfigurationError", "ACPError", "ACPProtocolError",
    "ACPResponseError", "ACPSeat", "ACPTimeoutError", "ACPTransport",
    "SubprocessACPTransport",
}
_CONFIG_EXPORTS = {"COMMANDER_MODEL_ID", "MIDDLE_MODEL_ID", "SEAT_CONFIGS", "SeatConfig"}
_POOL_EXPORTS = {"SeatPool", "SeatResult"}


def __getattr__(name: str):
    if name in _ACP_EXPORTS:
        from . import acp
        return getattr(acp, name)
    if name in _CONFIG_EXPORTS:
        from . import config
        return getattr(config, name)
    if name in _POOL_EXPORTS:
        from . import pool
        return getattr(pool, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
