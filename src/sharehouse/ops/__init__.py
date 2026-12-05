"""Peer household operations, governance, calendar/.ics, assets & outbound digests."""

from __future__ import annotations

from sharehouse.config import RuntimeOptions
from sharehouse.contracts import ServiceRegistry

__all__ = ["register_services"]


def register_services(registry: ServiceRegistry, options: RuntimeOptions) -> None:
    """Register ops domain helpers onto ServiceRegistry."""
    registry.extra["ops_initialized"] = True
