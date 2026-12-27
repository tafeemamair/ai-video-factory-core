"""Exercise the public CLI on generated assets only."""
from __future__ import annotations
import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
import wave

from avf_v2.__main__ import main
from avf_v2.renderer import find_local_font, RenderError

ROOT = Path(__file__).resolve().parents[1]


class CoreCLITests(unittest.TestCase):
    def test_validate_broken_json_returns_error(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "broken.json"
            path.write_text("{", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["validate", str(path)]), 2)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_render_silent_wav_narration_and_validate(self):
        try:
            font = find_local_font()
        except RenderError as exc:
            self.skipTest(str(exc))
        spec = {
            "schema_version": 1, "title": "Generated fixture", "width": 144,
            "height": 256, "fps": 24, "duration": 1,
            "background": "#102030",
            "transition": {"type": "none", "boundaries": [], "duration": 0.25},
            "scenes": [{"id": "test", "start": 0, "end": 1,
                        "background": "#102030",
                        "elements": [{"id": "label", "type": "text", "text": "Fixture",
                                      "x": 12, "y": 60, "color": "#FFFFFF", "font_size": 20,
                                      "start": 0, "end": 1, "fade_in": 0,
                                      "fade_out": 0, "motion": None}],
                        "narration": {"path": "fixture.wav"}}],
        }
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            path = Path(raw)
            with wave.open(str(path / "fixture.wav"), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\x00\x00" * 8000)
            source = path / "spec.json"
            source.write_text(json.dumps(spec), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                result = main(["render", str(source), "--output-root", str(path / "renders"),
                               "--font", str(font)])
            self.assertEqual(result, 0)
            reports = list((path / "renders").glob("*/validation.json"))
            self.assertEqual(len(reports), 1)
            report = json.loads(reports[0].read_text(encoding="utf-8"))
            self.assertEqual(report["validation"], "PASS")
            self.assertEqual(report["frames"], 24)
            self.assertTrue((reports[0].parent / "video.mp4").is_file())


if __name__ == "__main__":
    unittest.main()
