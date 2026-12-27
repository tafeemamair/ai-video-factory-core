from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from avf_v2.pipeline import execute_project
from avf_v2.renderer import (
    RenderError,
    build_filtergraph,
    check_render_memory,
    escape_drawtext_text,
    frame_count,
    make_run_directory,
    prepare_filter_assets,
    render_video,
    scene_frame_ranges,
    validate_media,
)
from avf_v2.schema import SpecError, load_spec, validate_spec


ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "examples" / "neural_network.json"
TEST_TEMP_ROOT = ROOT / "Exports" / "avf_v2_test_tmp"


class SpecAndTimelineTests(unittest.TestCase):
    def setUp(self):
        self.spec = load_spec(SPEC_PATH)

    def test_example_spec_is_valid_and_has_exact_frame_count(self):
        self.assertEqual(frame_count(self.spec), 288)
        self.assertEqual(
            scene_frame_ranges(self.spec),
            [("inputs", 0, 96), ("hidden-layer", 96, 192), ("prediction", 192, 288)],
        )

    def test_rejects_unsupported_animation_type_and_extra_fields(self):
        spec = copy.deepcopy(self.spec)
        spec["scenes"][0]["elements"][0]["type"] = "python"
        with self.assertRaises(SpecError):
            validate_spec(spec)
        spec = copy.deepcopy(self.spec)
        spec["execute"] = "not allowed"
        with self.assertRaises(SpecError):
            validate_spec(spec)

    def test_rejects_invalid_dimensions_and_durations(self):
        for field, value in (("width", 721), ("height", 0), ("duration", 0)):
            spec = copy.deepcopy(self.spec)
            spec[field] = value
            with self.subTest(field=field), self.assertRaises(SpecError):
                validate_spec(spec)

    def test_schema_version_must_be_integer_one(self):
        for version in (True, "1", 2):
            spec = copy.deepcopy(self.spec)
            spec["schema_version"] = version
            with self.subTest(version=version), self.assertRaises(SpecError):
                validate_spec(spec)

    def test_rejects_unsafe_expression_instead_of_evaluating_it(self):
        spec = copy.deepcopy(self.spec)
        spec["scenes"][0]["elements"][0]["motion"] = {"to": [40, 40], "expression": "system()"}
        with self.assertRaises(SpecError):
            validate_spec(spec)

    def test_filter_generation_is_deterministic_and_allowlisted(self):
        a = build_filtergraph(self.spec, "avf_font.ttf")
        b = build_filtergraph(self.spec, "avf_font.ttf")
        self.assertEqual(a, b)
        self.assertIn("fade=t=out", a)
        self.assertIn("drawbox=", a)
        self.assertIn("drawtext=", a)
        self.assertIn("textfile=text_000_000.txt", a)
        self.assertIn("expansion=none", a)
        self.assertNotIn("fontfile='C:", a)
        self.assertNotIn("system()", a)

    def test_studio_visual_style_is_opt_in_and_topic_neutral(self):
        classic = build_filtergraph(self.spec, "avf_font.ttf")
        studio = build_filtergraph(self.spec, "avf_font.ttf", visual_style="studio")
        self.assertNotIn("VISUAL EXPLAINER", classic)
        self.assertIn("VISUAL EXPLAINER", studio)
        self.assertIn("c=0x0A1422", studio)
        self.assertIn("text='01 / 03'", studio)
        self.assertIn("text='03 / 03'", studio)
        with self.assertRaisesRegex(ValueError, "visual_style"):
            build_filtergraph(self.spec, "avf_font.ttf", visual_style="unknown")

    def test_horizontal_rules_and_smoothstep_motion_are_validated_and_rendered(self):
        spec = copy.deepcopy(self.spec)
        moving = next(element for element in spec["scenes"][0]["elements"]
                      if element["motion"] is not None)
        moving["motion"]["easing"] = "smoothstep"
        spec["scenes"][0]["elements"].append({
            "id": "diagram-rule", "type": "shape", "shape": "rule", "size": 180,
            "x": 140, "y": 630, "color": "#35536A", "start": 0.5, "end": 3.8,
            "fade_in": 0, "fade_out": 0, "motion": None,
        })
        validate_spec(spec)
        graph = build_filtergraph(spec, "avf_font.ttf", visual_style="studio")
        self.assertIn("(t-0.2)/3.6", graph)
        self.assertIn("(3-2*((t-0.2)/3.6))", graph)
        self.assertIn("w=180:h=3:c=0x35536A", graph)

        invalid = copy.deepcopy(spec)
        invalid["scenes"][0]["elements"][-1]["x"] = 600
        with self.assertRaisesRegex(SpecError, "rule exceeds the canvas width"):
            validate_spec(invalid)
        invalid_motion = copy.deepcopy(spec)
        invalid_motion["scenes"][0]["elements"][0]["motion"] = {
            "to": [60, 100], "easing": "bounce"
        }
        with self.assertRaisesRegex(SpecError, "motion.easing"):
            validate_spec(invalid_motion)

    def test_filter_assets_use_controlled_relative_names_and_literal_utf8(self):
        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        spec = copy.deepcopy(self.spec)
        target = spec["scenes"][0]["elements"][0]
        target["text"] = "apostrophe's: comma, percent % slash \\ ✓\nsecond line"
        with tempfile.TemporaryDirectory(dir=TEST_TEMP_ROOT) as raw_dir:
            work = Path(raw_dir)
            font = work / "installed.ttf"
            font.write_bytes(b"local font for asset preparation")
            font_name, text_names = prepare_filter_assets(
                spec, work_dir=work, font_path=font
            )
            self.assertEqual(font_name, "avf_font.ttf")
            self.assertEqual(text_names[0], ["text_000_000.txt", "text_000_001.txt"])
            self.assertEqual((work / text_names[0][0]).read_text(encoding="utf-8"), "apostrophe's: comma, percent % slash \\ ✓")
            self.assertEqual((work / text_names[0][1]).read_text(encoding="utf-8"), "second line")
            graph = build_filtergraph(spec, font_name, text_names)
            self.assertIn("textfile=text_000_000.txt", graph)
            self.assertIn("textfile=text_000_001.txt", graph)
            self.assertIn("line_h*1.35", graph)
            self.assertNotIn(target["text"], graph)
            self.assertIn("expansion=none", graph)

    def test_absolute_or_unsafe_filter_asset_paths_are_rejected(self):
        for path in (r"C:\\Windows\\Fonts\\x.ttf", "../outside.ttf", "assets/a:b.ttf"):
            with self.subTest(path=path), self.assertRaises(RenderError):
                build_filtergraph(self.spec, path)

    def test_text_escaping_keeps_filter_separators_literal(self):
        result = escape_drawtext_text("50%, don't stop: [look]; \\\nnext")
        self.assertIn(r"\,", result)
        self.assertIn(r"\'", result)
        self.assertIn(r"\:", result)
        self.assertIn(r"\[", result)
        self.assertIn(r"\;", result)
        self.assertIn(r"\\n", result)

    def test_relative_output_root_is_portable_and_unique_on_project_drive(self):
        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TEST_TEMP_ROOT) as project_temp:
            project_root = Path(project_temp)
            output = make_run_directory("Exports/avf_v2", project_root)
            self.assertTrue(output.is_dir())
            self.assertEqual(output.drive.lower(), project_root.drive.lower())
            self.assertTrue(str(output).startswith(str(project_root)))

    @unittest.skipUnless(os.name == "nt", "Windows drive boundary")
    def test_output_root_on_another_drive_is_rejected(self):
        other_drive = next(f"{letter}:\\temp\\avf" for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ"
                           if f"{letter}:".lower() != ROOT.drive.lower())
        with self.assertRaisesRegex(RenderError, "same drive"):
            make_run_directory(other_drive, ROOT)


class RenderSafetyTests(unittest.TestCase):
    def setUp(self):
        self.spec = load_spec(SPEC_PATH)
        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=TEST_TEMP_ROOT)
        self.run_dir = Path(self.temp.name)
        self.font = self.run_dir / "font.ttf"
        self.font.write_bytes(b"test font placeholder")

    def tearDown(self):
        self.temp.cleanup()

    @patch("avf_v2.renderer.available_ram_gib", return_value=0.7)
    def test_render_gate_rejects_low_available_memory(self, _memory):
        with self.assertRaisesRegex(RenderError, "at least 1.50 GiB"):
            check_render_memory()

    @patch("avf_v2.renderer.check_render_memory", return_value=2.0)
    @patch("avf_v2.renderer.subprocess.run")
    def test_timeout_is_reported_and_partial_output_removed(self, run_mock, _memory):
        run_mock.side_effect = subprocess.TimeoutExpired(["ffmpeg"], 3)
        with self.assertRaisesRegex(RenderError, "timed out"):
            render_video(
                self.spec, run_dir=self.run_dir, font_path=self.font,
                timeout=3, ffmpeg="ffmpeg",
            )
        self.assertFalse((self.run_dir / "video.partial.mp4").exists())
        self.assertTrue((self.run_dir / "render.log").exists())
        self.assertFalse(run_mock.call_args.kwargs["shell"])

    @patch("avf_v2.renderer.check_render_memory", return_value=2.0)
    @patch("avf_v2.renderer.subprocess.run")
    def test_failed_ffmpeg_is_reported_and_partial_output_removed(self, run_mock, _memory):
        run_mock.return_value = subprocess.CompletedProcess(
            args=["ffmpeg"], returncode=1, stdout="", stderr="synthetic failure"
        )
        with self.assertRaisesRegex(RenderError, "exit code 1"):
            render_video(self.spec, run_dir=self.run_dir, font_path=self.font)
        self.assertFalse((self.run_dir / "video.partial.mp4").exists())
        self.assertIn("synthetic failure", (self.run_dir / "render.log").read_text())

    def test_output_validation_rejects_audio_and_checks_video_metadata(self):
        output = self.run_dir / "clip.mp4"
        output.write_bytes(b"placeholder")
        good_probe = {
            "format": {"format_name": "mov,mp4,m4a", "duration": "12.000", "size": "10"},
            "streams": [{
                "codec_type": "video", "codec_name": "h264", "width": 720,
                "height": 1280, "pix_fmt": "yuv420p", "avg_frame_rate": "24/1",
            }],
        }
        with patch("avf_v2.renderer.probe_media", return_value=good_probe):
            self.assertEqual(validate_media(output, self.spec), good_probe)
        bad_probe = copy.deepcopy(good_probe)
        bad_probe["streams"].append({"codec_type": "audio", "codec_name": "aac"})
        with patch("avf_v2.renderer.probe_media", return_value=bad_probe):
            with self.assertRaisesRegex(RenderError, "no audio stream"):
                validate_media(output, self.spec)


class BackendOrchestrationTests(unittest.TestCase):
    def test_backend_protocol_keeps_spec_and_orchestration_separate(self):
        spec = load_spec(SPEC_PATH)

        class FakeBackend:
            def render(self, supplied_spec, run_dir):
                self.assertion = supplied_spec["schema_version"] == 1 and run_dir.is_absolute()
                return run_dir / "fake.mp4", 0.25

            def validate(self, media_path, supplied_spec):
                return {"valid": media_path.name == "fake.mp4" and supplied_spec["fps"] == 24}

            def decode(self, media_path):
                self.decoded = media_path.name == "fake.mp4"

        TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=TEST_TEMP_ROOT) as raw_dir:
            backend = FakeBackend()
            result = execute_project(spec, run_dir=raw_dir, backend=backend)
        self.assertEqual(result[1], 0.25)
        self.assertEqual(result[2], {"valid": True})
        self.assertTrue(backend.assertion)
        self.assertTrue(backend.decoded)


if __name__ == "__main__":
    unittest.main()

