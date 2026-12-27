from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from avf_v2.audio import (
    NarrationError,
    NarrationTrack,
    build_audio_filtergraph,
    loudness_measurement,
    measure_wav_duration,
    prepare_narration,
    verify_encoded_loudness,
)
from avf_v2.renderer import (
    RenderError,
    decode_video,
    frame_count,
    ffmpeg_command,
    validate_media,
)
from avf_v2.schema import SpecError, load_spec, validate_spec


ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "examples" / "neural_network.json"
FONT = Path("avf_font.ttf")
AUDIO_ASSET_ROOT = Path(tempfile.gettempdir()) / "avf-core-audio-fixtures"


def probe_result(duration=1.25, *, format_name="wav", codec="pcm_s16le", code=0, stderr=""):
    stdout = json.dumps({
        "format": {"format_name": format_name, "duration": str(duration)},
        "streams": [{
            "codec_type": "audio", "codec_name": codec,
            "sample_rate": "22050", "channels": 1,
        }],
    })
    return subprocess.CompletedProcess(["ffprobe"], code, stdout, stderr)


class NarrationPlanningTests(unittest.TestCase):
    def test_loudness_measurement_rejects_silence_and_non_finite_values(self):
        payload = '{"input_i":"-20","input_tp":"-2","input_lra":"1","input_thresh":"-30","target_offset":"0"}'
        self.assertEqual(loudness_measurement(payload)["input_i"], -20)
        self.assertIsNone(loudness_measurement(payload.replace("-20", "-inf")))

    def test_encoded_loudness_verification_enforces_integrated_and_peak_limits(self):
        payload = '{"input_i":"-16.5","input_tp":"-1.2","input_lra":"2","input_thresh":"-26","target_offset":"0"}'
        good = subprocess.CompletedProcess(["ffmpeg"], 0, "", payload)
        with patch("avf_v2.audio.subprocess.run", return_value=good):
            self.assertEqual(verify_encoded_loudness("sample.mp4")["input_i"], -16.5)
        bad = subprocess.CompletedProcess(["ffmpeg"], 0, "", payload.replace("-1.2", "-0.8"))
        with patch("avf_v2.audio.subprocess.run", return_value=bad):
            with self.assertRaisesRegex(NarrationError, "true peak exceeds"):
                verify_encoded_loudness("sample.mp4")

    def setUp(self):
        self.spec = load_spec(SPEC_PATH)

    def test_silent_spec_stays_backward_compatible(self):
        result, tracks = prepare_narration(self.spec, asset_root=ROOT)
        self.assertEqual(result, self.spec)
        self.assertEqual(tracks, [])
        self.assertEqual(result["duration"], 12)

    def test_wav_metadata_and_duration_are_measured(self):
        with tempfile.TemporaryDirectory() as raw:
            wav = Path(raw) / "scene.wav"
            wav.write_bytes(b"test")
            with patch("avf_v2.audio.subprocess.run", return_value=probe_result(4.023583)) as run:
                duration, info = measure_wav_duration(wav, ffprobe="ffprobe", timeout=5)
        self.assertAlmostEqual(duration, 4.023583)
        self.assertEqual(info["streams"][0]["codec_name"], "pcm_s16le")
        self.assertFalse(run.call_args.kwargs["shell"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)

    def test_narration_expands_scenes_and_retimes_all_animation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            durations = [4.023583, 4.368390, 3.903764]
            for i in range(3):
                (root / f"s{i}.wav").write_bytes(b"wav")
                self.spec["scenes"][i]["narration"] = {
                    "path": f"s{i}.wav", "leading_pause": 0.25, "trailing_pause": 0.40,
                }
            with patch("avf_v2.audio.subprocess.run", side_effect=[probe_result(d) for d in durations]):
                retimed, tracks = prepare_narration(self.spec, asset_root=root)
        self.assertEqual(len(tracks), 3)
        self.assertGreater(retimed["duration"], self.spec["duration"])
        self.assertEqual(retimed["duration"] * retimed["fps"], round(retimed["duration"] * retimed["fps"]))
        self.assertEqual(len(retimed["transition"]["boundaries"]), 2)
        self.assertEqual(retimed["transition"]["boundaries"], [s["start"] for s in retimed["scenes"][1:]])
        self.assertAlmostEqual(retimed["scenes"][0]["end"], 113 / 24)
        old_element = self.spec["scenes"][0]["elements"][0]
        new_element = retimed["scenes"][0]["elements"][0]
        self.assertAlmostEqual(new_element["start"], round(old_element["start"] * 24 * (113 / 96)) / 24)
        self.assertLessEqual(tracks[0].delay_seconds + tracks[0].duration, retimed["scenes"][0]["end"])

    def test_missing_audio_file_is_rejected(self):
        self.spec["scenes"][0]["narration"] = {"path": "missing.wav"}
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(NarrationError, "does not exist"):
                prepare_narration(self.spec, asset_root=root)

    def test_symlink_or_traversal_cannot_escape_asset_root(self):
        for bad_path in ("../outside.wav", "C:/outside.wav", "/outside.wav", "sub\\outside.wav"):
            supplied = copy.deepcopy(self.spec)
            supplied["scenes"][0]["narration"] = {"path": bad_path}
            with self.subTest(path=bad_path), self.assertRaises(SpecError):
                validate_spec(supplied)

    def test_invalid_wav_metadata_and_ffprobe_failure_are_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            wav = Path(raw) / "bad.wav"
            wav.write_bytes(b"not actually wav")
            with patch("avf_v2.audio.subprocess.run", return_value=probe_result(format_name="mp3")):
                with self.assertRaisesRegex(NarrationError, "invalid narration WAV metadata"):
                    measure_wav_duration(wav)
            with patch("avf_v2.audio.subprocess.run", return_value=probe_result(code=1, stderr="bad input")):
                with self.assertRaisesRegex(NarrationError, "FFprobe failed"):
                    measure_wav_duration(wav)

    def test_ffprobe_timeout_is_reported(self):
        with tempfile.TemporaryDirectory() as raw:
            wav = Path(raw) / "slow.wav"
            wav.write_bytes(b"wav")
            with patch("avf_v2.audio.subprocess.run", side_effect=subprocess.TimeoutExpired(["ffprobe"], 1)):
                with self.assertRaisesRegex(NarrationError, "timed out"):
                    measure_wav_duration(wav, timeout=1)

    def test_audio_graph_includes_delays_silence_and_ordered_concat(self):
        spec = copy.deepcopy(self.spec)
        tracks = []
        for i, scene in enumerate(spec["scenes"]):
            if i == 1:
                tracks.append(NarrationTrack(scene["id"], None, 0, 0, scene["end"] - scene["start"]))
            else:
                tracks.append(NarrationTrack(scene["id"], AUDIO_ASSET_ROOT / f"scene_{i}.wav", 2.0, 0.25, 1.75))
        graph = build_audio_filtergraph(spec, tracks)
        self.assertIn("[1:a:0]", graph)
        self.assertIn("adelay=250:all=1", graph)
        self.assertIn("anullsrc=r=48000:cl=stereo", graph)
        self.assertIn("concat=n=3:v=0:a=1[aout]", graph)


class NarratedMediaTests(unittest.TestCase):
    def setUp(self):
        self.spec = load_spec(SPEC_PATH)
        for scene in self.spec["scenes"]:
            scene["narration"] = {"path": f"assets/{scene['id']}.wav"}

    def test_ffmpeg_command_maps_both_streams_and_uses_aac(self):
        tracks = [
            NarrationTrack(scene["id"], AUDIO_ASSET_ROOT / f"{i}.wav", 1.0, 0.1, 2.9)
            for i, scene in enumerate(self.spec["scenes"])
        ]
        command = ffmpeg_command(
            self.spec, font_path=FONT, output_path="out.mp4",
            narration_tracks=tracks, ffmpeg="ffmpeg",
        )
        self.assertEqual(command.count("-i"), 4)
        self.assertEqual(command[command.index("-map") + 1], "[vout]")
        self.assertEqual(command[command.index("-map", command.index("-map") + 1) + 1], "[aout]")
        self.assertIn("-c:a", command)
        self.assertEqual(command[command.index("-c:a") + 1], "aac")
        self.assertNotIn("-an", command)
        self.assertIn("-threads", command)

    def test_integrated_audio_command_supports_second_pass_without_changing_timing(self):
        tracks = [NarrationTrack(scene["id"], AUDIO_ASSET_ROOT / f"{i}.wav", 1.0, 0.1, 2.9)
                  for i, scene in enumerate(self.spec["scenes"])]
        measurements = {"input_i": -20, "input_tp": -3, "input_lra": 2,
                        "input_thresh": -30, "target_offset": 0}
        command = ffmpeg_command(self.spec, font_path=FONT, output_path="out.mp4",
                                 narration_tracks=tracks, normalize_narration=True,
                                 loudness_measurements=measurements)
        graph = command[command.index("-filter_complex") + 1]
        self.assertIn("concat=n=3:v=0:a=1[aout]", graph)
        self.assertIn("measured_I=-20.000000", graph)
        self.assertIn("[aout]loudnorm=I=-16:TP=-1.5:LRA=7:linear=true", graph)
        self.assertEqual(command[command.index("-frames:v") + 1], str(frame_count(self.spec)))

    def test_video_validation_requires_aac_and_duration_agreement(self):
        video = {
            "codec_type": "video", "codec_name": "h264", "width": 720,
            "height": 1280, "pix_fmt": "yuv420p", "avg_frame_rate": "24/1",
            "duration": "12.000",
        }
        audio = {
            "codec_type": "audio", "codec_name": "aac", "sample_rate": "48000",
            "channels": 2, "duration": "12.000",
        }
        with tempfile.TemporaryDirectory() as raw:
            media = Path(raw) / "mock.mp4"
            media.write_bytes(b"mp4")
            probe = {"format": {"format_name": "mov,mp4,m4a", "duration": "12.000"}, "streams": [video, audio]}
            with patch("avf_v2.renderer.probe_media", return_value=probe):
                self.assertEqual(validate_media(media, self.spec), probe)
            mismatch = copy.deepcopy(probe)
            mismatch["streams"][1]["duration"] = "11.7"
            with patch("avf_v2.renderer.probe_media", return_value=mismatch):
                with self.assertRaisesRegex(RenderError, "duration mismatch"):
                    validate_media(media, self.spec)

    def test_full_decode_maps_audio_when_requested(self):
        with patch("avf_v2.renderer._run_checked") as run:
            decode_video("mock.mp4", ffmpeg="ffmpeg", include_audio=True)
        args = run.call_args.args[0]
        self.assertIn("0:v:0", args)
        self.assertIn("0:a:0", args)


if __name__ == "__main__":
    unittest.main()
