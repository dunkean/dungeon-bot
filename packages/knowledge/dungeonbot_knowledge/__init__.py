"""System-independent, local knowledge registry and passage retrieval."""
from .catalog import Catalog, QuestionRouter, fingerprint

__all__ = ["Catalog", "QuestionRouter", "fingerprint"]
