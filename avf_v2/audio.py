"""Small, provider-independent WAV narration planning helpers."""

from __future__ import annotations

import copy
import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .schema import validate_spec


def loudness_measurement(stderr: str) -> dict | None:
    """Parse finite EBU R128 measurements emitted by FFmpeg loudnorm."""
    matches = re.findall(r"\{\s*\"input_i\"\s*:.*?\}", stderr, re.DOTALL)
    for raw in reversed(matches):
        try:
            data = json.loads(raw)
            values = {key: float(data[key]) for key in (
                "input_i", "input_tp", "input_lra", "input_thresh", "target_offset"
            )}
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            continue
        if all(math.isfinite(value) for value in values.values()) and values["input_i"] > -70:
            return values
    return None


def verify_encoded_loudness(
    media_path: str | Path, *, ffmpeg: str = "ffmpeg", timeout: float = 60,
    target_lufs: float = -16, true_peak_dbtp: float = -1, tolerance_lu: float = 1,
) -> dict:
    """Measure encoded output audio and enforce the requested integrated target."""
    path = Path(media_path).resolve()
    command = [str(ffmpeg), "-hide_banner", "-nostdin", "-i", str(path), "-vn",
               "-af", f"loudnorm=I={target_lufs}:TP={true_peak_dbtp}:LRA=7:print_format=json",
               "-f", "null", "-"]
    result = subprocess.run(command, shell=False, cwd=str(path.parent), capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout,
                            check=False)
    if result.returncode:
        raise NarrationError(f"encoded loudness verification failed: {(result.stderr or '')[-1000:]}")
    measured = loudness_measurement(result.stderr or "")
    if measured is None:
        raise NarrationError("encoded narration loudness measurement is silent or invalid")
    if not target_lufs - tolerance_lu <= measured["input_i"] <= target_lufs + tolerance_lu:
        raise NarrationError(f"encoded narration is outside target LUFS ±{tolerance_lu:g} LU ({measured['input_i']:.2f} LUFS)")
    if measured["input_tp"] > true_peak_dbtp:
        raise NarrationError(f"encoded narration true peak exceeds {true_peak_dbtp:g} dBTP ({measured['input_tp']:.2f} dBTP)")
    return measured


class NarrationError(RuntimeError):
    """Raised when a narration asset cannot be safely used."""


@dataclass(frozen=True)
class NarrationTrack:
    scene_id: str
    path: Path | None
    duration: float
    delay_seconds: float
    trailing_seconds: float


def resolve_audio_path(asset_path: str, *, asset_root: str | Path) -> Path:
    """Resolve a schema-approved relative reference and enforce root containment."""
    root = Path(asset_root).resolve()
    candidate = (root / asset_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise NarrationError("narration path resolves outside the project root") from exc
    if not candidate.is_file():
        raise NarrationError(f"narration WAV does not exist: {asset_path}")
    return candidate


def measure_wav_duration(
    wav_path: str | Path, *, ffprobe: str = "ffprobe", timeout: float = 15,
) -> tuple[float, dict]:
    """Probe and validate one local WAV without loading its samples into Python."""
    path = Path(wav_path).resolve()
    if path.suffix.lower() != ".wav" or not path.is_file():
        raise NarrationError("narration asset must be an existing WAV file")
    command = [
        str(ffprobe), "-v", "error", "-show_entries",
        "format=format_name,duration:stream=codec_type,codec_name,sample_rate,channels",
        "-of", "json", str(path),
    ]
    try:
        result = subprocess.run(
            command, shell=False, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NarrationError(f"FFprobe timed out after {timeout:g}s for narration WAV") from exc
    if result.returncode:
        raise NarrationError(f"FFprobe failed for narration WAV: {result.stderr.strip()}")
    try:
        info = json.loads(result.stdout)
        streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
        if len(streams) != 1 or "wav" not in info.get("format", {}).get("format_name", ""):
            raise ValueError("expected one audio stream in a WAV container")
        stream = streams[0]
        if not stream.get("codec_name") or int(stream.get("sample_rate", 0)) <= 0 or int(stream.get("channels", 0)) <= 0:
            raise ValueError("audio stream metadata is incomplete")
        duration = float(info["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("audio duration must be positive and finite")
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise NarrationError(f"invalid narration WAV metadata: {exc}") from exc
    return duration, info


def prepare_narration(
    spec: dict, *, asset_root: str | Path, ffprobe: str = "ffprobe", timeout: float = 15,
) -> tuple[dict, list[NarrationTrack]]:
    """Measure referenced WAVs, expand scenes, and retime animation proportionally."""
    validated = validate_spec(spec)
    if not any("narration" in scene for scene in validated["scenes"]):
        return validated, []

    updated = copy.deepcopy(validated)
    fps = updated["fps"]
    measured: dict[str, tuple[Path, float, float, float]] = {}
    for scene in updated["scenes"]:
        narration = scene.get("narration")
        if narration is None:
            continue
        path = resolve_audio_path(narration["path"], asset_root=asset_root)
        duration, _ = measure_wav_duration(path, ffprobe=ffprobe, timeout=timeout)
        requested_lead = float(narration["leading_pause"])
        lead_frames = math.ceil(requested_lead * fps - 1e-9)
        delay = lead_frames / fps
        trail = float(narration["trailing_pause"])
        original_frames = round((scene["end"] - scene["start"]) * fps)
        needed_frames = math.ceil((delay + duration + trail) * fps - 1e-9)
        new_frames = max(original_frames, needed_frames)
        measured[scene["id"]] = (path, duration, delay, new_frames / fps)

    cursor_frame = 0
    tracks: list[NarrationTrack] = []
    new_boundaries: list[float] = []
    for scene_index, scene in enumerate(updated["scenes"]):
        old_start = float(scene["start"])
        old_end = float(scene["end"])
        old_frames = round((old_end - old_start) * fps)
        path, audio_duration, delay, planned_duration = measured.get(
            scene["id"], (None, 0.0, 0.0, old_frames / fps)
        )
        new_frames = round(planned_duration * fps)
        new_start_frame = cursor_frame
        new_end_frame = new_start_frame + new_frames
        new_start = new_start_frame / fps
        new_end = new_end_frame / fps
        scale = new_frames / old_frames
        for element in scene["elements"]:
            element["start"] = max(new_start, new_start + round((float(element["start"]) - old_start) * fps * scale) / fps)
            element["end"] = min(new_end, new_start + round((float(element["end"]) - old_start) * fps * scale) / fps)
        scene["start"], scene["end"] = new_start, new_end
        trailing = max(0.0, new_frames / fps - delay - audio_duration) if path else new_frames / fps
        tracks.append(NarrationTrack(scene["id"], path, audio_duration, delay, trailing))
        cursor_frame = new_end_frame
        if scene_index:
            new_boundaries.append(new_start)

    updated["duration"] = cursor_frame / fps
    updated["transition"]["boundaries"] = new_boundaries
    updated = validate_spec(updated)
    return updated, tracks


def build_audio_filtergraph(spec: dict, tracks: list[NarrationTrack]) -> str:
    """Build a fixed-template, scene-concatenated audio graph."""
    spec = validate_spec(spec)
    if len(tracks) != len(spec["scenes"]):
        raise NarrationError("audio plan must contain one entry per scene")
    pieces: list[str] = []
    labels: list[str] = []
    input_index = 1
    for index, (scene, track) in enumerate(zip(spec["scenes"], tracks)):
        if scene["id"] != track.scene_id:
            raise NarrationError("audio plan scene order does not match the specification")
        label = f"a{index}"
        duration = scene["end"] - scene["start"]
        if track.path is None:
            pieces.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={duration:.9f}[{label}]")
        else:
            if not track.path.is_absolute() or track.path.suffix.lower() != ".wav":
                raise NarrationError("audio plan contains an invalid WAV path")
            delay_ms = round(track.delay_seconds * 1000)
            pieces.append(
                f"[{input_index}:a:0]aresample=48000,"
                "aformat=sample_fmts=fltp:channel_layouts=stereo,"
                f"adelay={delay_ms}:all=1,apad=pad_dur={track.trailing_seconds:.9f},"
                f"atrim=duration={duration:.9f}[{label}]"
            )
            input_index += 1
        labels.append(f"[{label}]")
    pieces.append(f"{''.join(labels)}concat=n={len(labels)}:v=0:a=1[aout]")
    return ";".join(pieces)


def measure_audio_filtergraph(
    spec: dict, tracks: list[NarrationTrack], *, ffmpeg: str = "ffmpeg", timeout: float = 60,
) -> dict:
    """Measure the canonical scene-concatenated PCM before AAC encoding."""
    spec = validate_spec(spec)
    # Leave AAC encoder headroom; encoded verification still enforces -1 dBTP.
    graph = build_audio_filtergraph(spec, tracks) + ";[aout]loudnorm=I=-16:TP=-1.5:LRA=7:print_format=json[measured]"
    command = [str(ffmpeg), "-hide_banner", "-nostdin", "-v", "info",
               "-filter_complex_threads", "1", "-f", "lavfi", "-i",
               f"anullsrc=r=48000:cl=stereo:d={spec['duration']:.9f}"]
    for track in tracks:
        if track.path is not None:
            command.extend(["-i", str(track.path)])
    command.extend(["-filter_complex", graph, "-map", "[measured]", "-f", "null", "-"])
    result = subprocess.run(command, shell=False, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout, check=False)
    if result.returncode:
        raise NarrationError(f"narration loudness analysis failed: {(result.stderr or '')[-1000:]}")
    values = loudness_measurement(result.stderr or "")
    if values is None:
        raise NarrationError("silent or invalid narration cannot meet the requested loudness target")
    return values
