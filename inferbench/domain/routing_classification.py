"""Static routing-sensitivity views derived from the domain atom registry SSOT."""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from inferbench.domain.atom_registry import (
    derive_atom_routing_sensitivity,
    derive_profile_to_atom_id,
)

ATOM_ROUTING_SENSITIVITY: Mapping[str, str] = MappingProxyType(derive_atom_routing_sensitivity())

PROFILE_TO_ATOM_ID: Mapping[str, str] = MappingProxyType(derive_profile_to_atom_id())

__all__ = ["ATOM_ROUTING_SENSITIVITY", "PROFILE_TO_ATOM_ID"]
