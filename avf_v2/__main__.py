"""Command-line interface for the offline, deterministic Core renderer."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys

from .audio import NarrationError, prepare_narration
from .renderer import (
    RenderError, decode_video, find_local_font, frame_count, make_run_directory,
    render_video, validate_media,
)
from .schema import SpecError, load_spec


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m avf_v2")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="validate a JSON timeline without rendering")
    validate.add_argument("spec", type=Path)
    render = commands.add_parser("render", help="render and certify a local MP4")
    render.add_argument("spec", type=Path)
    render.add_argument("--output-root", type=Path, default=Path("Exports/core"))
    render.add_argument("--asset-root", type=Path, help="root containing narration WAVs (default: spec directory)")
    render.add_argument("--font", type=Path, help="path to an installed local TTF/OTF")
    render.add_argument("--normalize-narration", action="store_true", help="check and normalize supplied narration")
    render.add_argument("--timeout", type=float, default=300, help="render timeout in seconds")
    args = parser.parse_args(argv)
    output = None
    try:
        spec = load_spec(args.spec)
        if args.command == "validate":
            print(json.dumps({"valid": True, "title": spec["title"], "frames": frame_count(spec),
                              "duration_seconds": spec["duration"]}, ensure_ascii=False))
            return 0
        if not math.isfinite(args.timeout) or args.timeout <= 0 or args.timeout > 3600:
            raise RenderError("timeout must be between 0 and 3600 seconds, exclusive of zero")
        spec, tracks = prepare_narration(spec, asset_root=args.asset_root or args.spec.resolve().parent)
        if args.normalize_narration and not tracks:
            raise RenderError("normalization requires supplied narration WAVs")
        font = args.font.resolve() if args.font else find_local_font()
        run_dir = make_run_directory(args.output_root, Path.cwd())
        output, elapsed = render_video(
            spec, run_dir=run_dir, font_path=font, timeout=args.timeout,
            narration_tracks=tracks, normalize_narration=args.normalize_narration,
        )
        metadata = validate_media(output, spec)
        decode_video(output, include_audio=bool(tracks))
        report = {"validation": "PASS", "video": output.name, "frames": frame_count(spec),
                  "render_seconds": elapsed, "media": metadata}
        (run_dir / "validation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"PASS: {output}")
        return 0
    except (SpecError, RenderError, NarrationError, OSError, ValueError) as exc:
        if output is not None:
            output.unlink(missing_ok=True)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
