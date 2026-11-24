"""Isolated, deterministic rendering path for AI Video Factory 2.0."""

from .schema import SpecError, load_spec, validate_spec

__all__ = ["SpecError", "load_spec", "validate_spec"]
