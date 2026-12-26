"""Version 1 scene specification and strict validation."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any


class SpecError(ValueError):
    """Raised when a scene specification is malformed or unsafe."""


_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_TOP_KEYS = {
    "schema_version", "title", "width", "height", "fps", "duration",
    "background", "transition", "scenes",
}
_SCENE_KEYS = {"id", "start", "end", "background", "elements"}
_NARRATION_KEYS = {"path", "leading_pause", "trailing_pause"}
_ELEMENT_COMMON = {
    "id", "type", "start", "end", "x", "y", "color", "fade_in",
    "fade_out", "motion",
}


def _object(value: Any, *, where: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, dict):
        raise SpecError(f"{where} must be an object")
    missing = required - value.keys()
    extra = value.keys() - allowed
    if missing:
        raise SpecError(f"{where} is missing: {', '.join(sorted(missing))}")
    if extra:
        raise SpecError(f"{where} has unsupported fields: {', '.join(sorted(extra))}")
    return value


def _number(value: Any, *, where: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SpecError(f"{where} must be a number")
    result = float(value)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise SpecError(f"{where} must be between {minimum:g} and {maximum:g}")
    return result


def _color(value: Any, *, where: str) -> str:
    if not isinstance(value, str) or not _COLOR.fullmatch(value):
        raise SpecError(f"{where} must be a #RRGGBB color")
    return value.upper()


def _identifier(value: Any, *, where: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise SpecError(f"{where} must use 1-48 letters, digits, '_' or '-'")
    return value


def validate_spec(spec: Any) -> dict:
    """Validate and return a JSON-compatible scene spec with fixed bounds."""
    spec = _object(spec, where="spec", allowed=_TOP_KEYS, required=_TOP_KEYS)
    if isinstance(spec["schema_version"], bool) or not isinstance(spec["schema_version"], int) or spec["schema_version"] != 1:
        raise SpecError("schema_version must be 1")
    if not isinstance(spec["title"], str) or not spec["title"].strip() or len(spec["title"]) > 100:
        raise SpecError("title must contain 1-100 characters")

    width = spec["width"]
    height = spec["height"]
    if isinstance(width, bool) or not isinstance(width, int) or width < 64 or width > 1920 or width % 2:
        raise SpecError("width must be an even integer from 64 to 1920")
    if isinstance(height, bool) or not isinstance(height, int) or height < 64 or height > 1920 or height % 2:
        raise SpecError("height must be an even integer from 64 to 1920")
    if abs(width / height - 9 / 16) > 0.005:
        raise SpecError("canvas must use the 9:16 portrait aspect ratio")

    fps = spec["fps"]
    if isinstance(fps, bool) or not isinstance(fps, int) or not 1 <= fps <= 60:
        raise SpecError("fps must be an integer from 1 to 60")
    duration = _number(spec["duration"], where="duration", minimum=1, maximum=60)
    if abs(duration * fps - round(duration * fps)) > 1e-7:
        raise SpecError("duration multiplied by fps must be a whole frame count")
    _color(spec["background"], where="background")

    transition = _object(
        spec["transition"], where="transition",
        allowed={"type", "boundaries", "duration"},
        required={"type", "boundaries", "duration"},
    )
    if transition["type"] not in {"fade_to_black", "none"}:
        raise SpecError("transition.type must be 'fade_to_black' or 'none'")
    transition_duration = _number(
        transition["duration"], where="transition.duration", minimum=0.1, maximum=1.0
    )
    if abs(transition_duration * fps / 2 - round(transition_duration * fps / 2)) > 1e-7:
        raise SpecError("each half of transition.duration must align to whole frames")
    boundaries = transition["boundaries"]
    if not isinstance(boundaries, list):
        raise SpecError("transition.boundaries must be an array")
    boundaries = [
        _number(x, where=f"transition.boundaries[{i}]", minimum=0, maximum=duration)
        for i, x in enumerate(boundaries)
    ]

    scenes = spec["scenes"]
    if not isinstance(scenes, list) or not 1 <= len(scenes) <= 12:
        raise SpecError("scenes must contain between 1 and 12 entries")
    seen_scene_ids: set[str] = set()
    seen_element_ids: set[str] = set()
    expected_start = 0.0
    scene_boundaries: list[float] = []
    for scene_index, scene_value in enumerate(scenes):
        where = f"scenes[{scene_index}]"
        scene = _object(
            scene_value, where=where, allowed=_SCENE_KEYS | {"narration"},
            required=_SCENE_KEYS,
        )
        scene_id = _identifier(scene["id"], where=f"{where}.id")
        if scene_id in seen_scene_ids:
            raise SpecError(f"duplicate scene id: {scene_id}")
        seen_scene_ids.add(scene_id)
        start = _number(scene["start"], where=f"{where}.start", minimum=0, maximum=duration)
        end = _number(scene["end"], where=f"{where}.end", minimum=0, maximum=duration)
        if abs(start - expected_start) > 1e-7 or end <= start:
            raise SpecError(f"{where} must continue the timeline without gaps or overlaps")
        if scene_index:
            scene_boundaries.append(start)
        if end - start <= transition_duration:
            raise SpecError(f"{where} is too short for the configured transition")
        _color(scene["background"], where=f"{where}.background")
        if "narration" in scene:
            narration = _object(
                scene["narration"], where=f"{where}.narration",
                allowed=_NARRATION_KEYS, required={"path"},
            )
            path = narration["path"]
            if (not isinstance(path, str) or not path or "\\" in path or ":" in path
                    or path.startswith("/") or not re.fullmatch(r"[A-Za-z0-9_./-]+", path)
                    or ".." in Path(path).parts or Path(path).is_absolute()):
                raise SpecError(f"{where}.narration.path must be a safe project-relative WAV path")
            if Path(path).suffix.lower() != ".wav":
                raise SpecError(f"{where}.narration.path must reference a WAV file")
            narration["leading_pause"] = _number(
                narration.get("leading_pause", 0),
                where=f"{where}.narration.leading_pause", minimum=0, maximum=3,
            )
            narration["trailing_pause"] = _number(
                narration.get("trailing_pause", 0),
                where=f"{where}.narration.trailing_pause", minimum=0, maximum=3,
            )
        elements = scene["elements"]
        if not isinstance(elements, list) or not 1 <= len(elements) <= 48:
            raise SpecError(f"{where}.elements must contain between 1 and 48 entries")
        for element_index, element_value in enumerate(elements):
            ewhere = f"{where}.elements[{element_index}]"
            if not isinstance(element_value, dict):
                raise SpecError(f"{ewhere} must be an object")
            element_type = element_value.get("type")
            if element_type == "text":
                allowed = _ELEMENT_COMMON | {"text", "font_size"}
                required = _ELEMENT_COMMON | {"text", "font_size"}
            elif element_type == "shape":
                allowed = _ELEMENT_COMMON | {"shape", "size"}
                required = _ELEMENT_COMMON | {"shape", "size"}
            else:
                raise SpecError(f"{ewhere}.type must be 'text' or 'shape'")
            element = _object(element_value, where=ewhere, allowed=allowed, required=required)
            element_id = _identifier(element["id"], where=f"{ewhere}.id")
            if element_id in seen_element_ids:
                raise SpecError(f"duplicate element id: {element_id}")
            seen_element_ids.add(element_id)
            start_e = _number(element["start"], where=f"{ewhere}.start", minimum=start, maximum=end)
            end_e = _number(element["end"], where=f"{ewhere}.end", minimum=start, maximum=end)
            if end_e <= start_e:
                raise SpecError(f"{ewhere} end must be after start")
            _number(element["x"], where=f"{ewhere}.x", minimum=0, maximum=width)
            _number(element["y"], where=f"{ewhere}.y", minimum=0, maximum=height)
            _color(element["color"], where=f"{ewhere}.color")
            fade_in = _number(element["fade_in"], where=f"{ewhere}.fade_in", minimum=0, maximum=2)
            fade_out = _number(element["fade_out"], where=f"{ewhere}.fade_out", minimum=0, maximum=2)
            if fade_in + fade_out > end_e - start_e:
                raise SpecError(f"{ewhere} fade durations exceed its visible duration")
            motion = element["motion"]
            if motion is not None:
                motion = _object(
                    motion, where=f"{ewhere}.motion", allowed={"to", "easing"}, required={"to"}
                )
                target = motion["to"]
                if not isinstance(target, list) or len(target) != 2:
                    raise SpecError(f"{ewhere}.motion.to must be [x, y]")
                _number(target[0], where=f"{ewhere}.motion.to[0]", minimum=0, maximum=width)
                _number(target[1], where=f"{ewhere}.motion.to[1]", minimum=0, maximum=height)
                if motion.get("easing", "linear") not in {"linear", "smoothstep"}:
                    raise SpecError(f"{ewhere}.motion.easing must be 'linear' or 'smoothstep'")
                if (element_type == "shape" and element["shape"] == "rule"
                        and target[0] + element["size"] > width):
                    raise SpecError(f"{ewhere} horizontal rule motion exceeds the canvas width")
            if element_type == "text":
                text_value = element["text"]
                if (not isinstance(text_value, str) or not text_value.strip() or len(text_value) > 140
                        or any(ord(ch) < 32 and ch not in "\n\t" for ch in text_value)):
                    raise SpecError(f"{ewhere}.text must be 1-140 printable characters")
                font_size = element["font_size"]
                if isinstance(font_size, bool) or not isinstance(font_size, int) or not 12 <= font_size <= 120:
                    raise SpecError(f"{ewhere}.font_size must be an integer from 12 to 120")
            else:
                if element["shape"] not in {"circle", "square", "rule"}:
                    raise SpecError(f"{ewhere}.shape must be 'circle', 'square', or 'rule'")
                size = element["size"]
                maximum_size = width if element["shape"] == "rule" else 100
                if isinstance(size, bool) or not isinstance(size, int) or not 16 <= size <= maximum_size:
                    raise SpecError(f"{ewhere}.size must be an integer from 16 to {maximum_size}")
                if element["shape"] == "rule" and element["x"] + size > width:
                    raise SpecError(f"{ewhere} horizontal rule exceeds the canvas width")
        expected_start = end
    if abs(expected_start - duration) > 1e-7:
        raise SpecError("the final scene must end at duration")
    if len(boundaries) != len(scene_boundaries) or any(
        abs(a - b) > 1e-7 for a, b in zip(boundaries, scene_boundaries)
    ):
        raise SpecError("transition.boundaries must match each scene boundary after the first")
    if any(abs(b * fps - round(b * fps)) > 1e-7 for b in boundaries):
        raise SpecError("transition boundaries must align to whole frames")
    for boundary in boundaries:
        half = transition_duration / 2
        if boundary - half <= 0 or boundary + half >= duration:
            raise SpecError("transitions must fit inside the timeline")
    return spec


def load_spec(path: str | Path) -> dict:
    """Read a UTF-8 JSON spec and apply strict validation."""
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            value = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise SpecError(f"could not read JSON scene spec: {exc}") from exc
    return validate_spec(value)
