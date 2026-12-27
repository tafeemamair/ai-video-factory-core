"""Fixed-template FFmpeg renderer. JSON values never become shell commands."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .audio import (NarrationTrack, build_audio_filtergraph, measure_audio_filtergraph,
                    verify_encoded_loudness)
from .schema import SpecError, validate_spec


MIN_AVAILABLE_RAM_GIB = 1.5
DEFAULT_TIMEOUT_SECONDS = 300
_SHAPE_GLYPHS = {"circle": "●", "square": "■", "rule": ""}


def _filter_asset_path(path: str | Path) -> str:
    """Accept only generated relative asset names, avoiding Windows drive parsing."""
    value = Path(path).as_posix()
    if Path(value).is_absolute() or ":" in value or "\\" in value:
        raise RenderError("FFmpeg assets must use relative paths without drive letters")
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", value) or ".." in Path(value).parts:
        raise RenderError("unsafe FFmpeg asset path")
    return value


class RenderError(RuntimeError):
    """Raised when rendering, decoding, or output validation fails."""


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def available_ram_gib() -> float:
    """Return current available physical RAM without third-party packages."""
    if os.name == "nt":
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise OSError("GlobalMemoryStatusEx could not read available RAM")
        return status.ullAvailPhys / (1024 ** 3)
    if sys.platform == "linux":
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024 / (1024 ** 3)
        raise OSError("/proc/meminfo did not report available RAM")
    raise RuntimeError("RAM preflight currently supports Windows and Linux")


def check_render_memory(minimum_gib: float = MIN_AVAILABLE_RAM_GIB) -> float:
    available = available_ram_gib()
    if available < minimum_gib:
        raise RenderError(
            f"render blocked: {available:.2f} GiB RAM available; "
            f"at least {minimum_gib:.2f} GiB is required. Close unnecessary apps and retry."
        )
    return available


def frame_count(spec: dict) -> int:
    spec = validate_spec(spec)
    return round(spec["duration"] * spec["fps"])


def scene_frame_ranges(spec: dict) -> list[tuple[str, int, int]]:
    spec = validate_spec(spec)
    fps = spec["fps"]
    return [(scene["id"], round(scene["start"] * fps), round(scene["end"] * fps))
            for scene in spec["scenes"]]


def _n(value: float | int) -> str:
    return format(float(value), ".9g")


def escape_drawtext_text(value: str) -> str:
    """Escape literal text for the quoted FFmpeg drawtext filter option."""
    value = value.replace("\r\n", "\n").replace("\r", "\n").replace("\n", r"\n").replace("\t", " ")
    escaped = value.replace("\\", "\\\\")
    for char in ("'", ":", ",", ";", "[", "]"):
        escaped = escaped.replace(char, "\\" + char)
    return escaped


def _alpha_expression(start: float, end: float, fade_in: float, fade_out: float) -> str:
    expression = "1"
    if fade_out > 0:
        expression = (
            f"if(gt(t\\,{_n(end - fade_out)})\\,"
            f"clip(({_n(end)}-t)/{_n(fade_out)}\\,0\\,1)\\,{expression})"
        )
    if fade_in > 0:
        expression = (
            f"if(lt(t\\,{_n(start + fade_in)})\\,"
            f"clip((t-{_n(start)})/{_n(fade_in)}\\,0\\,1)\\,{expression})"
        )
    return expression


def _position_expression(
    start_position: float, target: float | None, start: float, end: float,
    easing: str = "linear",
) -> str:
    if target is None:
        return _n(start_position)
    delta = float(target) - float(start_position)
    progress = f"(t-{_n(start)})/{_n(end - start)}"
    if easing == "smoothstep":
        progress = f"({progress})*({progress})*(3-2*({progress}))"
    return f"({_n(start_position)}+({_n(delta)})*{progress})"


def prepare_filter_assets(
    spec: dict, *, work_dir: str | Path, font_path: str | Path
) -> tuple[str, list[list[str]]]:
    """Copy a local font and write literal UTF-8 text lines into a temporary workdir."""
    spec = validate_spec(spec)
    work_dir = Path(work_dir).resolve()
    source_font = Path(font_path).resolve()
    if not source_font.is_file():
        raise RenderError(f"font file not found: {source_font}")
    font_name = "avf_font.ttf"
    shutil.copyfile(source_font, work_dir / font_name)
    text_names: list[list[str]] = []
    index = 0
    for scene in spec["scenes"]:
        for element in scene["elements"]:
            value = element["text"] if element["type"] == "text" else _SHAPE_GLYPHS[element["shape"]]
            lines = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            element_names: list[str] = []
            for line_index, line in enumerate(lines):
                name = f"text_{index:03d}_{line_index:03d}.txt"
                (work_dir / name).write_text(line, encoding="utf-8", newline="")
                element_names.append(name)
            text_names.append(element_names)
            index += 1
    return font_name, text_names


def build_filter_parts(
    spec: dict, font_path: str | Path, textfile_paths: list[list[str]] | None = None,
    *, visual_style: str = "classic",
) -> tuple[list[list[str]], list[str]]:
    """Return complete per-scene filter fragments plus transition fragments."""
    spec = validate_spec(spec)
    if visual_style not in {"classic", "studio"}:
        raise ValueError("visual_style must be 'classic' or 'studio'")
    font = _filter_asset_path(font_path)
    if textfile_paths is None:
        textfile_paths = []
        for i, element in enumerate(e for scene in spec["scenes"] for e in scene["elements"]):
            value = element["text"] if element["type"] == "text" else _SHAPE_GLYPHS[element["shape"]]
            line_count = len(value.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
            textfile_paths.append([f"text_{i:03d}_{line:03d}.txt" for line in range(line_count)])
    if len(textfile_paths) != sum(len(scene["elements"]) for scene in spec["scenes"]):
        raise RenderError("one text file is required for every scene element")
    scenes: list[list[str]] = []
    element_index = 0
    scene_count = len(spec["scenes"])
    margin = round(spec["width"] * 0.075)
    rail_width = spec["width"] - margin * 2
    panel_y = round(spec["height"] * 0.36)
    panel_height = round(spec["height"] * 0.39)

    for scene_index, scene in enumerate(spec["scenes"]):
        filters = [
            "drawbox=x=0:y=0:w={w}:h={h}:c={color}:t=fill:enable='between(t\\,{start}\\,{end})'".format(
                w=spec["width"], h=spec["height"],
                color=("0x0A1422" if visual_style == "studio"
                       else scene["background"].replace("#", "0x")),
                start=_n(scene["start"]), end=_n(scene["end"]),
            )
        ]
        if visual_style == "studio":
            enable = f"between(t\\,{_n(scene['start'])}\\,{_n(scene['end'])})"
            segment_width = rail_width / scene_count
            active_x = margin + round(scene_index * segment_width)
            active_end = margin + round((scene_index + 1) * segment_width)
            filters.extend([
                f"drawbox=x={margin - 4}:y={panel_y - 18}:w={rail_width + 8}:h={panel_height + 36}:c=0x102033:t=fill:enable='{enable}'",
                f"drawbox=x={margin}:y=46:w={rail_width}:h=4:c=0x29394D:t=fill:enable='{enable}'",
                f"drawbox=x={active_x}:y=46:w={active_end - active_x}:h=4:c=0x55D6C2:t=fill:enable='{enable}'",
                f"drawtext=fontfile={font}:text='{scene_index + 1:02d} / {scene_count:02d}':fontcolor=0x9FB1C7:fontsize=18:x={margin}:y=72:enable='{enable}'",
                f"drawbox=x={margin}:y={spec['height'] - 92}:w={rail_width}:h=2:c=0x29394D:t=fill:enable='{enable}'",
                f"drawtext=fontfile={font}:text='VISUAL EXPLAINER':fontcolor=0x8194AA:fontsize=16:x={margin}:y={spec['height'] - 70}:enable='{enable}'",
            ])
        for element in scene["elements"]:
            start = float(element["start"])
            end = float(element["end"])
            motion = element["motion"]
            target_x = motion["to"][0] if motion else None
            target_y = motion["to"][1] if motion else None
            easing = motion.get("easing", "linear") if motion else "linear"
            x_expr = _position_expression(element["x"], target_x, start, end, easing)
            y_expr = _position_expression(element["y"], target_y, start, end, easing)
            alpha = _alpha_expression(start, end, element["fade_in"], element["fade_out"])
            if element["type"] == "text":
                fontsize = element["font_size"]
            else:
                fontsize = element["size"]
            line_paths = textfile_paths[element_index]
            element_index += 1
            if not line_paths:
                raise RenderError("each scene element requires at least one UTF-8 text file")
            if element["type"] == "shape" and element["shape"] == "rule":
                filters.append(
                    "drawbox=x='{x}':y='{y}':w={width}:h=3:c={color}:t=fill:"
                    "enable='between(t\\,{start}\\,{end})'".format(
                        x=x_expr, y=y_expr, width=element["size"],
                        color=element["color"].replace("#", "0x"),
                        start=_n(start), end=_n(end),
                    )
                )
                continue
            for line_index, raw_textfile in enumerate(line_paths):
                textfile = _filter_asset_path(raw_textfile)
                line_y = y_expr if line_index == 0 else f"({y_expr})+{line_index}*line_h*1.35"
                filters.append(
                    "drawtext=fontfile={font}:textfile={textfile}:expansion=none:"
                    "fontcolor={color}:fontsize={size}:x='{x}':y='{y}':alpha='{alpha}':"
                    "enable='between(t\\,{start}\\,{end})'".format(
                        font=font, textfile=textfile, color=element["color"].replace("#", "0x"),
                        size=fontsize, x=x_expr, y=line_y, alpha=alpha,
                        start=_n(start), end=_n(end),
                    )
                )
        scenes.append(filters)

    half = float(spec["transition"]["duration"]) / 2
    transitions: list[str] = []
    for boundary in (spec["transition"]["boundaries"] if spec["transition"]["type"] == "fade_to_black" else []):
        out_start, in_start, in_end = boundary - half, boundary, boundary + half
        transitions.append(
            f"fade=t=out:st={_n(out_start)}:d={_n(half)}:color=black:"
            f"enable='between(t\\,{_n(out_start)}\\,{_n(boundary)})'"
        )
        transitions.append(
            f"fade=t=in:st={_n(in_start)}:d={_n(half)}:color=black:"
            f"enable='between(t\\,{_n(in_start)}\\,{_n(in_end)})'"
        )
    return scenes, transitions


def build_filtergraph(
    spec: dict, font_path: str | Path, textfile_paths: list[str] | None = None,
    *, visual_style: str = "classic",
) -> str:
    """Build a deterministic production filtergraph using relative textfile assets."""
    scenes, transitions = build_filter_parts(
        spec, font_path, textfile_paths, visual_style=visual_style
    )
    filters = [fragment for scene in scenes for fragment in scene]
    filters.extend(transitions)
    filters.append("format=yuv420p")
    return ",".join(filters) + "[vout]"


def make_run_directory(output_root: str | Path, project_root: str | Path) -> Path:
    """Create a unique output folder on the project drive (normally E:)."""
    root = Path(project_root).resolve()
    output = Path(output_root)
    if not output.is_absolute():
        output = root / output
    output = output.resolve()
    if output.drive.lower() != root.drive.lower():
        raise RenderError("output root must be on the same drive as the project")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    run_dir = output / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def scale_spec(spec: dict, width: int, height: int) -> dict:
    """Scale positions and typography for a lower-resolution preview."""
    import copy

    spec = copy.deepcopy(validate_spec(spec))
    if width % 2 or height % 2 or abs(width / height - 9 / 16) > 0.005:
        raise SpecError("preview dimensions must be even and use a 9:16 aspect ratio")
    sx, sy = width / spec["width"], height / spec["height"]
    font_scale = min(sx, sy)
    spec["width"], spec["height"] = width, height
    for scene in spec["scenes"]:
        for element in scene["elements"]:
            element["x"] *= sx
            element["y"] *= sy
            if element["type"] == "text":
                element["font_size"] = max(12, round(element["font_size"] * font_scale))
            else:
                element["size"] = max(16, round(element["size"] * font_scale))
            if element["motion"]:
                element["motion"]["to"][0] *= sx
                element["motion"]["to"][1] *= sy
    return validate_spec(spec)


def ffmpeg_command(
    spec: dict,
    *,
    font_path: str | Path,
    output_path: str | Path,
    textfile_paths: list[str] | None = None,
    narration_tracks: list[NarrationTrack] | None = None,
    ffmpeg: str = "ffmpeg",
    normalize_narration: bool = False,
    loudness_measurements: dict | None = None,
    visual_style: str = "classic",
    artwork_frames: Path | None = None,
) -> list[str]:
    spec = validate_spec(spec)
    graph = build_filtergraph(spec, font_path, textfile_paths, visual_style=visual_style)
    audio_enabled = bool(narration_tracks)
    if audio_enabled:
        graph = graph + ";" + build_audio_filtergraph(spec, narration_tracks)
        if normalize_narration:
            if loudness_measurements is None:
                graph += ";[aout]loudnorm=I=-16:TP=-1.5:LRA=7:print_format=json[norm]"
            else:
                m = loudness_measurements
                graph += (
                    ";[aout]loudnorm=I=-16:TP=-1.5:LRA=7:linear=true:print_format=summary"
                    f":measured_I={m['input_i']:.6f}:measured_TP={m['input_tp']:.6f}"
                    f":measured_LRA={m['input_lra']:.6f}:measured_thresh={m['input_thresh']:.6f}"
                    f":offset={m['target_offset']:.6f}[norm]"
                )
    video_label = "[vout]"
    if artwork_frames is not None:
        artwork_input = 1 + sum(track.path is not None for track in (narration_tracks or []))
        graph += f";[vout][{artwork_input}:v:0]overlay=x=0:y=0:format=auto:shortest=1[vcomposed]"
        video_label = "[vcomposed]"
    source = (
        f"color=c={spec['background'].replace('#', '0x')}:"
        f"s={spec['width']}x{spec['height']}:r={spec['fps']}:d={_n(spec['duration'])}"
    )
    command = [
        str(ffmpeg), "-hide_banner", "-nostdin", "-y",
        "-filter_threads", "1", "-filter_complex_threads", "1",
        "-f", "lavfi", "-i", source,
    ]
    if audio_enabled:
        for track in narration_tracks:
            if track.path is not None:
                command.extend(["-i", str(track.path)])
    if artwork_frames is not None:
        command.extend([
            "-framerate", str(spec["fps"]), "-start_number", "0",
            "-i", str(artwork_frames / "frame_%03d.png"),
        ])
    command.extend([
        "-filter_complex", graph,
        "-map", video_label,
    ])
    if audio_enabled:
        command.extend(["-map", "[norm]" if normalize_narration else "[aout]"])
    else:
        command.append("-an")
    command.extend([
        "-frames:v", str(frame_count(spec)),
        "-r", str(spec["fps"]),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
        "-pix_fmt", "yuv420p", "-threads", "2", "-movflags", "+faststart",
    ])
    if audio_enabled:
        command.extend(["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"])
    command.append(str(output_path))
    return command


def _run_checked(
    command: list[str], *, timeout: float, cwd: Path, label: str,
    log_path: Path | None = None,
) -> subprocess.CompletedProcess:
    log_path = log_path or (cwd / f"{label}.log")
    try:
        result = subprocess.run(
            command, shell=False, cwd=str(cwd), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        log_path.write_text(str(stderr), encoding="utf-8")
        raise RenderError(f"{label} timed out after {timeout:g} seconds") from exc
    log_path.write_text(
        (result.stdout or "") + "\n" + (result.stderr or ""), encoding="utf-8"
    )
    if result.returncode != 0:
        raise RenderError(f"{label} failed with exit code {result.returncode}; see {label}.log")
    return result


def render_video(
    spec: dict,
    *,
    run_dir: str | Path,
    font_path: str | Path,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ffmpeg: str = "ffmpeg",
    narration_tracks: list[NarrationTrack] | None = None,
    normalize_narration: bool = False,
    visual_style: str = "classic",
    artwork_frames: str | Path | None = None,
) -> tuple[Path, float]:
    """Render to a unique temporary MP4, then publish within the run folder."""
    spec = validate_spec(spec)
    run_dir = Path(run_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    font_path = Path(font_path).resolve()
    check_render_memory()
    output_path = run_dir / "video.mp4"
    partial_path = run_dir / "video.partial.mp4"
    if output_path.exists():
        raise RenderError("refusing to replace an existing output file")
    artwork_dir = Path(artwork_frames).resolve() if artwork_frames is not None else None
    if artwork_dir is not None:
        if not artwork_dir.is_dir() or any(
            not (artwork_dir / f"frame_{index:03d}.png").is_file()
            for index in range(frame_count(spec))
        ):
            raise RenderError("artwork sequence must contain one numbered PNG per video frame")
    started = time.perf_counter()
    try:
        loudness_measurements = (
            measure_audio_filtergraph(spec, narration_tracks, ffmpeg=ffmpeg, timeout=timeout)
            if normalize_narration and narration_tracks else None
        )
        with tempfile.TemporaryDirectory(prefix="ffmpeg-work-", dir=run_dir) as raw_work_dir:
            work_dir = Path(raw_work_dir)
            relative_font, textfiles = prepare_filter_assets(
                spec, work_dir=work_dir, font_path=font_path
            )
            command = ffmpeg_command(
                spec, font_path=relative_font, textfile_paths=textfiles,
                output_path=partial_path, narration_tracks=narration_tracks,
                ffmpeg=ffmpeg, normalize_narration=normalize_narration,
                loudness_measurements=loudness_measurements, visual_style=visual_style,
                artwork_frames=artwork_dir,
            )
            _run_checked(
                command, timeout=timeout, cwd=work_dir, label="render",
                log_path=run_dir / "render.log",
            )
        elapsed = time.perf_counter() - started
        if not partial_path.is_file() or partial_path.stat().st_size == 0:
            raise RenderError("FFmpeg returned success without a nonempty MP4")
        os.replace(partial_path, output_path)
        if normalize_narration and narration_tracks:
            try:
                verify_encoded_loudness(output_path, ffmpeg=ffmpeg, timeout=timeout)
            except Exception:
                output_path.unlink(missing_ok=True)
                raise
        return output_path, elapsed
    except Exception:
        partial_path.unlink(missing_ok=True)
        raise


def probe_media(
    media_path: str | Path, *, ffprobe: str = "ffprobe", timeout: float = 60
) -> dict:
    media_path = Path(media_path).resolve()
    command = [
        str(ffprobe), "-v", "error", "-show_entries",
        "format=format_name,duration,size:stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,duration,sample_rate,channels",
        "-of", "json", str(media_path),
    ]
    result = _run_checked(command, timeout=timeout, cwd=media_path.parent, label="probe")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RenderError("FFprobe returned invalid JSON") from exc


def validate_media(media_path: str | Path, spec: dict, *, ffprobe: str = "ffprobe") -> dict:
    spec = validate_spec(spec)
    media_path = Path(media_path).resolve()
    if not media_path.is_file() or media_path.stat().st_size == 0:
        raise RenderError("output MP4 is missing or empty")
    info = probe_media(media_path, ffprobe=ffprobe)
    format_info = info.get("format", {})
    video_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    audio_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if "mp4" not in format_info.get("format_name", ""):
        raise RenderError("output is not an MP4 container")
    audio_expected = any("narration" in scene for scene in spec["scenes"])
    if len(video_streams) != 1 or len(audio_streams) != int(audio_expected):
        expected = "one video and one audio stream" if audio_expected else "one video stream and no audio stream"
        raise RenderError(f"expected exactly {expected}")
    video = video_streams[0]
    checks = {
        "codec_name": "h264",
        "width": spec["width"],
        "height": spec["height"],
        "pix_fmt": "yuv420p",
        "avg_frame_rate": f"{spec['fps']}/1",
    }
    for field, expected in checks.items():
        if video.get(field) != expected:
            raise RenderError(f"unexpected {field}: {video.get(field)!r}; expected {expected!r}")
    try:
        duration = float(format_info["duration"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RenderError("FFprobe did not report a valid duration") from exc
    if abs(duration - spec["duration"]) > 0.1:
        raise RenderError(f"unexpected duration: {duration:.3f}s")
    if audio_expected:
        audio = audio_streams[0]
        for field, expected in (("codec_name", "aac"), ("sample_rate", "48000"), ("channels", 2)):
            if str(audio.get(field)) != str(expected):
                raise RenderError(f"unexpected audio {field}: {audio.get(field)!r}; expected {expected!r}")
        try:
            audio_duration = float(audio["duration"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RenderError("FFprobe did not report a valid audio duration") from exc
        if abs(audio_duration - duration) > 0.1:
            raise RenderError(
                f"audio/video duration mismatch: {audio_duration:.3f}s vs {duration:.3f}s"
            )
    return info


def decode_video(
    media_path: str | Path, *, ffmpeg: str = "ffmpeg", timeout: float = 180,
    include_audio: bool = False,
) -> None:
    media_path = Path(media_path).resolve()
    command = [
        str(ffmpeg), "-hide_banner", "-nostdin", "-v", "error", "-xerror",
        "-threads", "1", "-filter_threads", "1",
        "-i", str(media_path), "-map", "0:v:0",
    ]
    if include_audio:
        command.extend(["-map", "0:a:0"])
    command.extend(["-f", "null", "-"])
    _run_checked(command, timeout=timeout, cwd=media_path.parent, label="decode")


def find_local_font() -> Path:
    windows = Path(os.environ.get("WINDIR", r"C:\Windows"))
    candidates = [
        windows / "Fonts" / "segoeui.ttf",
        windows / "Fonts" / "arial.ttf",
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
        Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
        Path("/Library/Fonts/Arial.ttf"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise RenderError("no supported local font found (DejaVu Sans, Liberation Sans, Segoe UI, or Arial)")


def validate_pipeline(
    spec: dict,
    *,
    run_dir: str | Path,
    font_path: str | Path,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[Path, float, dict]:
    output, elapsed = render_video(
        spec, run_dir=run_dir, font_path=font_path, timeout=timeout, ffmpeg=ffmpeg
    )
    info = validate_media(output, spec, ffprobe=ffprobe)
    decode_video(output, ffmpeg=ffmpeg)
    return output, elapsed, info

