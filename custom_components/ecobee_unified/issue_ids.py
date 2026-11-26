"""Stable, opaque identifiers for mapping-specific Repairs."""

from hashlib import sha256


def mapping_issue_id(mapping_id: str) -> str:
    return (
        "source_v2_"
        + sha256(("ecobee_unified:source:" + mapping_id).encode()).hexdigest()
    )


def silent_temperature_issue_id(mapping_id: str) -> str:
    return (
        "silent_v2_"
        + sha256(("ecobee_unified:silence:" + mapping_id).encode()).hexdigest()
    )
