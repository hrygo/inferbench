"""Standalone read-only collector and HTML5 report package for InferBench (inferbench.mirror.v2)."""

FACTS_SCHEMA_VERSION = "inferbench.weekly_facts.v2"
MIRROR_SCHEMA_VERSION = "inferbench.mirror.v2"
PUBLICATION_CONTRACT_VERSION = "tuning-evidence-publication/v2"
PUBLICATION_MAX_BYTES = 16_384

__all__ = [
    "FACTS_SCHEMA_VERSION",
    "MIRROR_SCHEMA_VERSION",
    "PUBLICATION_CONTRACT_VERSION",
    "PUBLICATION_MAX_BYTES",
]
