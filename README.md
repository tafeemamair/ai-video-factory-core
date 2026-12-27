# AI Video Factory Core

A local-first Python and FFmpeg toolkit for rendering frame-validated vertical videos from strictly validated JSON scene specifications. This is the intentionally limited public edition of the AI Video Factory project, built for developers who want a reproducible offline rendering foundation.

## Project background

AI Video Factory began as a practical, local-first video production system for **Tafeem AI Labs**, developed to turn educational and creative briefs into short vertical videos with an auditable production process. The parent system has been used in TAL's video production workflow, with a focus on CPU-friendly operation, reproducibility, human review, and minimizing reliance on paid APIs.

Core is an extraction of the deterministic media foundation of that actively developed system, rather than a new implementation created from scratch.

### Work completed in the parent project

| Milestone | Development work |
| --- | --- |
| M0 — Foundation | Deterministic scene specifications, FFmpeg rendering, asset handling, and media validation. |
| M1 — Speech and captions | Offline speech-recognition evaluation, frame-aligned narration, and word-level caption experiments. |
| M2 — Multimodal QA | Visual motion checks, OCR, semantic relevance evaluation, and unified quality reporting. |
| M3 — Planning | Offline semantic retrieval, structured content planning, asset specifications, and bounded revision. |
| M4 — Orchestration | Persistent job state, dynamic Remotion rendering, approval gates, and media certification. |
| M5 — Production engineering | Observability, lineage, golden evaluation, drift monitoring, security checks, and CI. |

The parent project's December 2026 engineering documentation records 193 Python unit/integration tests and eight Remotion logic/caption checks, with three asset-dependent checks skipped on clean checkouts. These are historical parent-project results, **not** claims about the contents or test coverage of this public repository. The public Core release has its own narrower verification record below.

## Why only Core is public

The goal is to share a useful and maintainable local rendering foundation that other developers can run with a minimal setup, while protecting the obligations and commercial work of Tafeem AI Labs. This intentionally small edition excludes:

- Client footage, briefs, deliverables, private campaign data, and personal voice assets.
- Production-only templates, TAL branding, proprietary orchestration, private prompts, and commercial integrations.
- Credentials, generated production outputs, downloaded model weights, and third-party media whose redistribution rights have not been verified.
- Optional AI and rendering integrations until they can be isolated, documented, tested, and reviewed for licensing independently.

Publishing a constrained Core also reduces setup complexity: developers can work on the scene schema, rendering, narration alignment, and validation without access to TAL's infrastructure or accounts. We intend to evolve the public project on its own merits and welcome reproducible issues and contributions. We do not claim a large external user base or widespread ecosystem adoption at this stage.

## What works today

- Validate a version-1 JSON scene timeline, bounds, frame timing, text, shapes, motion and transitions.
- Construct fixed FFmpeg filter templates without executing JSON-provided code or arbitrary expressions.
- Render H.264/yuv420p MP4 from text and generated geometric elements.
- Optionally align locally supplied WAV narration to the scene timeline, with AAC output and loudness normalization.
- Check media metadata with FFprobe and fully decode video (and audio, when present) before reporting success.
- Use a unique output directory with a machine-readable validation report.

No account, API key, model download or stock media is required for the included silent example. This first release is the deterministic media foundation, not an autonomous AI video generator. AI planning, model-based QA and richer renderer plugins are proposed future work.

## Quick start

**Requirements:** Python 3.10+, FFmpeg and FFprobe on PATH (FFmpeg must support libx264 and drawtext), and an installed TrueType font. Core uses only Python's standard library; it doesn't bundle FFmpeg or fonts.

From the repository root:

```sh
python -m avf_v2 validate examples/neural_network.json
python -m avf_v2 render examples/neural_network.json
```

The renderer creates a unique folder inside `Exports/core/` containing `video.mp4`, diagnostic logs and `validation.json`. On Linux it uses DejaVu Sans or Liberation Sans; on Windows, Segoe UI or Arial. Use `--font path/to/font.ttf` for a locally installed font you have the right to use.

```sh
python -m avf_v2 render examples/neural_network.json --output-root Exports/demo
```

### Narrated scenes

A scene may include a narration object such as:

```json
{"path": "audio/scene1.wav", "leading_pause": 0.2, "trailing_pause": 0.3}
```

The WAV must exist under the asset root (defaults to the specification's directory; override with `--asset-root`). The renderer measures the WAV, expands the scene when required, retimes its animation and checks the final audio/video durations. Use `--normalize-narration` to request loudness normalization. Only use audio that you have the right to process and distribute. No voice or music assets are included.

## Architecture

```text
Scene JSON
  -> schema and timeline validation
  -> optional local WAV alignment
  -> fixed FFmpeg filters / render
  -> FFprobe metadata validation + full decode
  -> MP4 + validation report
```

The `avf_v2` package retains internal module names for compatibility. `pipeline.py` defines a backend protocol for future renderers. No proprietary production workflows, TAL branding, client media, private prompts, model weights or credentials are included.

## Testing

The initial Core candidate was verified independently on Linux: 40 tests passed, one Windows-only check was skipped, and the 288-frame silent example rendered to a 12-second H.264 MP4 that passed FFprobe metadata checks and full decoding. Windows CI and broader platform validation remain future work.

```sh
python -B -m unittest discover -s tests -v
```

Tests cover schema validation, bounded timelines, safe filter construction, local audio handling, failure cleanup, media validation and real FFmpeg filter execution. The integration tests require FFmpeg and an installed font. The Windows-only drive-boundary check is skipped on other platforms.

## Limitations

- Portrait 9:16 canvas, 1–60 seconds, up to 12 scenes and supported text/shape primitives.
- Local installed fonts and FFmpeg versions can change pixel output; validation is deterministic for a given environment, not a promise of byte-identical renders across platforms.
- Linux and Windows memory preflight are supported in code; other operating systems are not yet supported.
- Core does not include AI voice synthesis, automatic footage acquisition, advanced visual QA, Remotion or Three.js.
- Treat diagnostics as local files; they may include paths to user-provided assets. Do not post sensitive logs publicly.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [ROADMAP.md](ROADMAP.md). The repository code and included scene example are intended for distribution under the [MIT license](LICENSE). External executables and installed fonts retain their respective terms; they are not distributed here.
