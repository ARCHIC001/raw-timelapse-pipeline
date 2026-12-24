# raw-timelapse-pipeline

Optimized, physics-grounded RAW & Lightroom Classic time-lapse processing skill for coding agents (Antigravity, Claude Code, Codex) and standalone CLI users.

## Why This Exists

- **Avoids generative-AI mush** on 4K/6K/8K time-lapses: flicker and exposure jumps are linear-light multiplicative gains; correcting them in linear domain preserves 100% sharpness and texture.
- **Avoids blind EXIF Holy-Grail bugs**: measures actual embedded preview luminance first—preventing fake `±0.16 EV` sawtooth flicker on bodies whose AE tracks smoothly while reporting rounded `1/3 EV` EXIF steps.
- **Protects clouds & shadows**: conservative isolated-spike suppression targets transient foreground flashes (e.g. passing headlights on bushes) without introducing cloud breathing or shadow noise pumping.
- **Fast 10-bit H.265 pipeline**:
  - **65536-entry linear→sRGB LUT** replaces per-pixel `pow(1/2.4)` (`~118M` calls/frame at 8K)
  - **Fused `cv2.transform`** (C++ SIMD) combines `Display P3 → Rec.709` matrix & channel gains in a single pass
  - **Compact `yuv420p10le` pipe** cuts IPC bandwidth **50%** vs `rgb48le` (`118.0 MB/frame` vs `235.9 MB/frame` at `7680×5120`)
  - **Sequential multi-target encoding** with automatic `hevc_videotoolbox` Main10 probing on Apple Silicon (and clean `libx265 Main 10` fallback)

## Benchmark (Apple M3 / 24 GB, `7680×5120` JPEG, 1-thread Python stage)

| Pipeline | Per-frame Python time | IPC pipe size | Fidelity vs exact `pow(1/2.4)` |
| :--- | :---: | :---: | :--- |
| Legacy (`pow` + `rgb48le`) | `3750.8 ms` | `235.9 MB` | baseline |
| Optimized (`65536 LUT` + fused `cv2.transform` + `yuv420p10le`) | **`1856.1 ms` (`2.02×`)** | **`118.0 MB` (`-50%`)** | `mean 0.0484 LSB`, `99.9% ≤ 1.0 LSB` (10-bit) |

Hardware encoder probe on Apple M3: `hevc_videotoolbox` `Main 10` (`p010le`) verified supported at `3840×2560`, `6000×4000`, `7680×4320`, and `7680×5120`.

Verified `detect` accuracy on a 620-frame Sony `.ARW` shoot (pure stdlib): correctly isolated the 601-frame formal interval segment (`7.9933s` avg) and 4 manual exposure/ISO/bias jumps.

## Requirements

- `ffmpeg` & `ffprobe`
- Python 3.9+ with `uv` (or preinstalled `numpy`, `scipy`, `opencv-python-headless`, `pillow`, `matplotlib`)
- Lightroom Classic (optional—for RAW rendering with exact Adobe profiles and lens corrections)

## Install as an Agent Skill

```bash
# Antigravity global
git clone https://github.com/ARCHIC001/raw-timelapse-pipeline.git ~/.gemini/config/skills/raw-timelapse-pipeline

# Codex / cross-CLI global
git clone https://github.com/ARCHIC001/raw-timelapse-pipeline.git ~/.agents/skills/raw-timelapse-pipeline
```

## Quick Example

See [examples/sample_run.sh](./examples/sample_run.sh) and [SKILL.md](./SKILL.md).

## License

MIT — see [LICENSE](./LICENSE).
