"""Small real-FFmpeg integration checks for the production V2 filter builder."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from avf_v2.renderer import (
    RenderError,
    build_filter_parts,
    check_render_memory,
    find_local_font,
    prepare_filter_assets,
)
from avf_v2.schema import load_spec


ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "examples" / "neural_network.json"
ARTIFACT_ROOT = ROOT / "Exports" / "avf_v2"
FFMPEG = shutil.which("ffmpeg") or r"C:\ffmpeg\ffmpeg\bin\ffmpeg.exe"


class FFmpegFilterIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path(FFMPEG).is_file():
            raise unittest.SkipTest("actual FFmpeg executable is unavailable")
        ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
        cls.diag = Path(tempfile.mkdtemp(prefix="filter_integration_", dir=ARTIFACT_ROOT))
        cls.spec = load_spec(SPEC_PATH)
        cls.font = find_local_font()
        cls.records: list[dict] = []

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "diag"):
            (cls.diag / "integration_results.json").write_text(
                json.dumps(cls.records, indent=2, ensure_ascii=False), encoding="utf-8"
            )

    def _run_graph(self, label: str, fragments: list[str], *, at_time: float = 0,
                   spec: dict | None = None, record_expect_success: bool = True):
        check_render_memory()
        supplied_spec = spec or self.spec
        with tempfile.TemporaryDirectory(prefix="assets_", dir=self.diag) as raw_work:
            work = Path(raw_work)
            font_name, text_names = prepare_filter_assets(
                supplied_spec, work_dir=work, font_path=self.font
            )
            prefix = f"setpts=PTS+{at_time:.9g}/TB," if at_time else ""
            graph = f"[0:v]{prefix}{','.join(fragments)},format=yuv420p[vout]"
            args = [
                FFMPEG, "-hide_banner", "-nostdin", "-v", "error",
                "-filter_threads", "1", "-filter_complex_threads", "1",
                "-f", "lavfi", "-i", "color=c=black:s=480x854:r=24:d=12",
                "-filter_complex", graph, "-map", "[vout]", "-frames:v", "1",
                "-threads", "1", "-f", "null", "-",
            ]
            try:
                proc = subprocess.run(
                    args, shell=False, cwd=str(work), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=15, check=False,
                )
                record = {
                    "label": label, "args": args, "filter_fragment": graph,
                    "returncode": proc.returncode, "stderr": proc.stderr,
                    "status": "passed" if proc.returncode == 0 else "failed",
                }
            except subprocess.TimeoutExpired as exc:
                stderr = exc.stderr or ""
                if isinstance(stderr, bytes):
                    stderr = stderr.decode("utf-8", errors="replace")
                record = {
                    "label": label, "args": args, "filter_fragment": graph,
                    "returncode": None, "stderr": stderr, "status": "failed_timeout",
                }
            self.records.append(record)
            (self.diag / "integration_results.json").write_text(
                json.dumps(self.records, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            success = record["returncode"] == 0
            self.assertEqual(
                success, record_expect_success,
                f"{label} {record['status']}\nargs={args!r}\nfilter={graph}\nstderr={record['stderr']}",
            )

    def test_00_harness_known_good_and_deliberately_invalid(self):
        check_render_memory()
        cases = [("known_good", "null[vout]", True),
                 ("deliberately_invalid", "not_a_real_filter[vout]", False)]
        results = []
        for label, graph, expect_success in cases:
            args = [
                FFMPEG, "-hide_banner", "-nostdin", "-v", "error",
                "-f", "lavfi", "-i", "color=c=black:s=16x16:r=1:d=2",
                "-filter_complex", graph, "-map", "[vout]", "-frames:v", "1",
                "-threads", "1", "-f", "null", "-",
            ]
            proc = subprocess.run(args, shell=False, cwd=str(self.diag), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=8)
            result = {"label": label, "args": args, "returncode": proc.returncode,
                      "stderr": proc.stderr,
                      "status": "passed" if (proc.returncode == 0) == expect_success else "failed"}
            results.append(result)
            self.assertEqual((proc.returncode == 0), expect_success, result)
        (self.diag / "harness_smoke.json").write_text(
            json.dumps(results, indent=2), encoding="utf-8"
        )

    def _prepared_parts(self, spec: dict | None = None):
        supplied_spec = spec or self.spec
        # Asset names are deterministic, matching prepare_filter_assets' production output.
        text_names = []
        for i, element in enumerate(e for scene in supplied_spec["scenes"] for e in scene["elements"]):
            text = element["text"] if element["type"] == "text" else "glyph"
            line_count = len(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
            text_names.append([f"text_{i:03d}_{line:03d}.txt" for line in range(line_count)])
        scenes, transitions = build_filter_parts(supplied_spec, "avf_font.ttf", text_names)
        return scenes, transitions

    def _element_fragments(self, scenes: list[list[str]], scene_index: int,
                           element_index: int, spec: dict | None = None) -> list[str]:
        supplied = spec or self.spec
        scene = supplied["scenes"][scene_index]
        offset = 1
        for element in scene["elements"][:element_index]:
            value = element["text"] if element["type"] == "text" else "glyph"
            offset += len(value.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
        element = scene["elements"][element_index]
        value = element["text"] if element["type"] == "text" else "glyph"
        count = len(value.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
        return scenes[scene_index][offset:offset + count]

    def test_01_each_scene_background_drawbox_template(self):
        scenes, _ = self._prepared_parts()
        for i, scene in enumerate(scenes):
            self._run_graph(f"scene_{i}_drawbox", [scene[0]], at_time=self.spec["scenes"][i]["start"])

    def test_02_drawtext_templates_text_shape_motion_and_literal_specials(self):
        scenes, _ = self._prepared_parts()
        # Cover text and glyph elements, with and without motion, using builder output.
        selected: dict[tuple, str] = {}
        for scene_index, scene in enumerate(self.spec["scenes"]):
            for element_index, element in enumerate(self.spec["scenes"][scene_index]["elements"]):
                key = (element["type"], bool(element["motion"]), bool(element["fade_in"] or element["fade_out"]))
                fragment = self._element_fragments(scenes, scene_index, element_index)[0]
                selected.setdefault(key, fragment)
        for index, (key, fragment) in enumerate(selected.items()):
            self._run_graph(f"drawtext_variant_{index}_{key}", [fragment], at_time=2.5)
        altered = copy.deepcopy(self.spec)
        altered["scenes"][0]["elements"][0]["text"] = "It's: 50%, C:\\video\\literal\nSecond line"
        altered_scenes, _ = self._prepared_parts(altered)
        self._run_graph("drawtext_special_literal_text", [altered_scenes[0][1]], spec=altered)

    def test_03_motion_expressions_at_representative_timeline_positions(self):
        scenes, _ = self._prepared_parts()
        for scene_index, scene in enumerate(self.spec["scenes"]):
            for element_index, element in enumerate(scene["elements"]):
                if element["motion"]:
                    for line_index, fragment in enumerate(
                        self._element_fragments(scenes, scene_index, element_index)
                    ):
                        self._run_graph(
                            f"motion_{scene['id']}_{element_index}_{line_index}",
                            [fragment], at_time=(element["start"] + element["end"]) / 2,
                        )

    def test_04_fade_filter_templates(self):
        _, transitions = self._prepared_parts()
        for index, fragment in enumerate(transitions):
            self._run_graph(f"transition_fade_{index}", [fragment], at_time=4)

    def test_05_combined_drawbox_and_drawtext_scene_chains(self):
        scenes, _ = self._prepared_parts()
        for index, fragments in enumerate(scenes):
            scene = self.spec["scenes"][index]
            self._run_graph(f"combined_scene_{scene['id']}", fragments,
                            at_time=(scene["start"] + scene["end"]) / 2)

    def test_06_complete_generated_project_filter_graph(self):
        scenes, transitions = self._prepared_parts()
        fragments = [item for scene in scenes for item in scene] + transitions
        self._run_graph("complete_project_filter_graph", fragments, at_time=6)


if __name__ == "__main__":
    unittest.main()
