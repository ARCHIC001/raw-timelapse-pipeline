---
name: raw-timelapse-pipeline
description: >-
  End-to-end Lightroom Classic keyframe and RAW time-lapse workflow: second-level
  EXIF interval segmentation, true-luminance brightness/flash diagnosis (avoiding
  blind EXIF sawtooth over-correction), Mired-space PCHIP XMP injection with safe
  backup, linear-light deflicker and chroma smoothing (auto Display P3 to Rec.709),
  fixed-reference tripod stabilization for static landscapes, and fast 10-bit H.265 synthesis via 65536-entry LUT + compact yuv420p10le pipe
  with Apple Silicon hevc_videotoolbox (auto) or libx265 fallback. Use when the
  user wants to detect interval shooting bounds from RAW files, batch-interpolate
  Lightroom Classic keyframe XMPs, deflicker an exported sequence, or encode
  high-resolution (4K/6K/8K) time-lapse videos.
---

# RAW Time-Lapse Pipeline

## Overview

Automates the full Lightroom Classic + RAW time-lapse workflow using physics-grounded signal processing in linear light instead of slow/blurry generative video models:

1. **Detect** — Pure-stdlib EXIF parsing to locate contiguous interval segments and manual ISO/aperture/bias jumps.
2. **Diagnose** — Measures real linear luminance from embedded previews to distinguish genuine flicker/flashes from rounded EXIF shutter steps.
3. **Inject XMP** — Backs up originals, PCHIP-interpolates color/WB (Mired space, zero overshoot), applies conservative measured `Exposure2012` pre-deflicker, validates XML before writing.
4. **Analyze** — Scans LrC exports (auto-detecting `Display P3` / `sRGB` & odd sizes), runs Huber-Whittaker global deflicker, conservative isolated flash suppression, and linear `R/G`/`B/G` chroma smoothing.
5. **Stabilize and encode** — Streams frames through a fused `cv2.transform` + **65536-entry LUT** + **compact `yuv420p10le` pipe** (50% less pipe bandwidth than `rgb48le`), encoding sequentially with **auto `hevc_videotoolbox` 10-bit** (Apple Silicon) or `libx265 Main 10` fallback.
6. **Verify** — Runs `ffprobe`, fast `-ss` contact sheets, and decoded end-to-end `d2 RMS` smoothness checks.

See [workflow-notes.md](./references/workflow-notes.md) for Lightroom Classic preparation checklists, color management rules, and HEVC Level limits.

## Fixed tripod landscapes

For static landscapes, inspect exported frames, select a stationary band and use the [tripod procedure](./references/workflow-notes.md#tripod-landscapes) before delivery. Run encode with `--tripod TOP,BOTTOM` and automatic model selection, followed by decoded landmark checks via `scripts/check_tripod.py`. Prefer the optional compiled `--fast-colour` path on macOS. Skip locking intentional moves. Without a band the CLI preserves the existing unstabilized behavior.

## Dependencies

- `ffmpeg` and `ffprobe` on `PATH`
- Python 3.9+ with `numpy`, `scipy`, `opencv-python-headless`, `pillow`, `matplotlib` (via `uv run` with [pyproject.toml](./pyproject.toml) or a preinstalled environment)
- Note: `detect` uses **pure Python stdlib** and needs no external packages.

## Quick Start

```bash
CLI="uv run --project . scripts/timelapse_cli.py"

# 1. Detect formal interval segment (pure stdlib)
python3 scripts/timelapse_cli.py detect --input-dir /path/to/raws --output out/detect.json

# 2. Diagnose true brightness jumps & flashes
$CLI diagnose --input-dir /path/to/raws --start 1001 --end 1600 --output out/diagnose.json

# 3. After grading keyframes in Lightroom Classic (e.g. 5-star + Cmd+S), inject XMPs
$CLI inject-xmp --input-dir /path/to/raws --backup-dir out/xmp_backup \
  --start 1001 --end 1600 --rating 5 --stats-npz out/diagnose_stats.npz --output out/inject.json

# (Manual LrC step: Select range -> Read Metadata from Files -> Export JPG/TIFF to export_dir)

# 4. Analyze exported frames for global/local deflicker & chroma smoothing
$CLI analyze --export-dir /path/to/export_dir --start 1001 --end 1600 \
  --summary-json out/stage2_summary.json --output out/stage2_plan.npz

# 5. Fast 10-bit H.265 multi-target encode (auto VideoToolbox -> libx265 fallback)
$CLI encode --plan out/stage2_plan.npz --output-dir /path/to/out --prefix timelapse \
  --targets "8K,4K,FHD" --aspect original --fps 25 --encoder auto --output out/encode.json

# 6. Verify outputs
$CLI verify --require-delivery-rates --videos /path/to/out/timelapse_*.mp4 --output out/verify.json
```

## Subcommands

All subcommands write full structured results to `--output` files and print only short status messages to stdout.

- **`detect`**: `--input-dir`, `--output` → JSON with `main_segment`, `all_segments`, `manual_jumps`.
- **`diagnose`**: `--input-dir`, `--start`, `--end`, `--top-ratio` (`0.73` excludes foreground flash), `--output` → JSON + `_stats.npz` + diagnostic PNG + anomaly contact sheet.
- **`inject-xmp`**: `--input-dir`, `--backup-dir` (mandatory), `--rating` (or `--keyframes`), `--exposure-mode measured|hybrid|none`, `--stats-npz`, `--output`. Keyframe XMPs remain untouched unless `--overwrite-keyframes` is set.
- **`analyze`**: `--export-dir`, `--global-lam` (`14.0`), `--chroma-lam` (`12.0`), `--no-local`, `--summary-json`, `--output` (`stage2_plan.npz`) + report PNG.
- **`encode`**: `--plan`, `--output-dir`, `--prefix`, `--targets` (e.g. `"8K,4K,FHD"` or `"6k:crf17"`), `--aspect` (`3:2`, `16:9`, `original`), `--fps`, `--encoder auto|videotoolbox|libx265`, `--preset`, `--limit`, `--output`. Primary largest target runs once over Python pipe; smaller targets are sequentially derived directly from it via FFmpeg (no CPU contention).
- **`verify`**: `--videos ...`, `--sheet`, `--output` → `ffprobe` metadata, `-ss` contact sheet, and decoded `d2 RMS`.

## Common Mistakes

1. **Blindly applying EXIF `1/3 EV` shutter stepping**: Modern mirrorless cameras (e.g., Sony A7R3 interval AE) often record rounded `1/3 EV` shutter values while keeping actual sensor exposure smooth. Always run `diagnose` first; `inject-xmp` defaults to `--exposure-mode measured` and only applies EXIF stepping in `hybrid` mode when correlation confirms real sawtooth flicker.
2. **Ignoring odd export heights or `Display P3` ICC profiles**: Lightroom uncropped exports can produce odd heights (e.g., `7680×5123`), breaking `yuv420p10le`, and wide-gamut `Display P3` tags wash out if treated as `sRGB`. `analyze` and `encode` handle both automatically.
3. **Over-aggressive local deflicker or dual `libx265` encoding**: Broad local tile smoothing causes breathing halos on clouds and dark shadows; `analyze` uses a conservative isolated-spike detector by default. Running two `libx265` encoders in parallel causes severe thread contention on 8-core laptops—`encode` encodes sequentially and probes `hevc_videotoolbox` first.
 
## Delivery names and long edge

Use PREFIX_8K.mp4, PREFIX_4K.mp4 and PREFIX_FHD.mp4. Keep dimensions, frame rate, bitrate and codec in reports. Preserve original aspect by default with no padding or cropping. Treat 8K, 4K, FHD (also 1080p) as long-edge targets of 7680, 3840 and 1920 pixels respectively. Round the short edge to the nearest even pixel. For 3:2 these produce 7680×5120, 3840×2560 and 1920×1280. Only change aspect on explicit request. Use --targets "8K,4K,FHD" --aspect original for this three-version delivery. Check achieved average bitrate in ffprobe. Use two-pass x265 if hardware encoding misses the target materially.

## Delivery video bitrates · v0.2.0

All masters and music edits use the same long-edge presets. The encoder defaults to all three. Use `--targets 4K,FHD` for a subset. Explicit rates are available for user overrides.

| Long edge | Label | Target video Mbps |
|---|---|---:|
| 7680 | 8K | 300 |
| 3840 | 4K | 75 |
| 1920 | FHD | 20 |

For 4K, verify a full-duration video-stream average of 65–80 Mbps, including any black end card. Run `verify --require-delivery-rates` on the final files. The report separates video rate from container rate including audio. For custom music renders, carry these presets into the final encoding step. Prefer two-pass x265 when a static outro causes undershoot. Recheck before replacing previous versions. Retain full source aspect by default.

## Music + Logo Outro (default for music edits)

Whenever adding background music to a delivered video, **always append a centered black-background logo outro** (default visible logo width = **`0.30`× frame width**, `2.48s` fade-in/hold/fade-out after a `0.56s` fade-to-black tail) unless explicitly asked to omit it with `--no-logo`. Keep personal logo assets outside the repository (`$RAW_TIMELAPSE_LOGO` or `~/.config/raw-timelapse-pipeline/logo.png`, or pass `--logo /path/to/logo.png`).

```bash
$CLI add-music --video out/timelapse_4K.mp4 --audio /path/to/track.mp3 \
  --audio-start 104.05 --output out/timelapse_music_4K.mp4 --report out/music_4k.json
$CLI verify --require-delivery-rates --videos out/timelapse_music_4K.mp4 --output out/verify_music.json
```

`add-music` tight-crops the logo artwork, scales its visible width to `0.30×` frame width centered on pure black (`bt709` TV range), applies sample-accurate `atrim` + linear loudness gain (clamped to `-1.0 dBTP` to prevent clipping/pumping), and defaults to `libx265` two-pass at the matching delivery bitrate preset (`8K/4K/FHD` = `300/75/20 Mbps`) so the static outro does not push the 4K video-stream average below `65 Mbps`.
