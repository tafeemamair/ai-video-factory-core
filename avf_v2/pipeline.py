"""Backend-independent orchestration for validated scene specifications."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from .schema import validate_spec


class RenderBackend(Protocol):
    """Small contract implemented by each rendering backend."""

    def render(self, spec: dict, run_dir: Path) -> tuple[Path, float]: ...

    def validate(self, media_path: Path, spec: dict) -> dict: ...

    def decode(self, media_path: Path) -> None: ...


def execute_project(spec: dict, *, run_dir: str | Path, backend: RenderBackend) -> tuple[Path, float, dict]:
    """Run one backend while keeping the validated spec and orchestration stable."""
    validated = validate_spec(spec)
    run_dir = Path(run_dir).resolve()
    media_path, elapsed = backend.render(validated, run_dir)
    media_path = Path(media_path).resolve()
    validation = backend.validate(media_path, validated)
    backend.decode(media_path)
    return media_path, elapsed, validation
