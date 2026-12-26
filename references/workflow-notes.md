# Workflow Notes & Troubleshooting

## 1. Lightroom Classic Keyframe Preparation

- Put the formal interval RAW files in a dedicated folder and keep a backup.
- Pick 3–8 keyframes at lighting transitions (start, dusk/dawn, color shifts, end) and mark them with a uniform star rating (default `5` stars).
- Edit keyframe #1 first, then **Copy → Paste Settings** to the remaining keyframes before adjusting each one so every XMP carries consistent `crs:*` tags.
- Keep `ProcessVersion`, Lens Corrections, and Aspect/Crop consistent across keyframes. Avoid per-frame Auto Tone / Auto WB or dramatic AI-recomputed masks.
- Select **all** keyframes (or all frames), press `Cmd+S` (`Metadata → Save Metadata to Files`) so `.xmp` sidecars exist before running `inject-xmp`.
- **Embedded lens profiles (e.g. Nikon Z8/Z9 `.NEF`)**: when `crs:LensProfileIsEmbedded="True"`, each frame carries its own `crs:LensProfileDigest`. `inject-xmp` automatically strips the template's copied digest from non-keyframe XMPs so Lightroom Classic applies each RAW's native embedded correction cleanly.
- **SubIFD previews**: `diagnose` inspects `IFD0`, `SubIFD` (`0x014A`), and `IFD1` to extract medium JPEG previews cleanly across Sony `.ARW` and Nikon `.NEF`.
- After `inject-xmp` finishes, in LrC select the full sequence → `Metadata → Read Metadata from Files` → Export as high-quality JPEG (quality `80–95`) or 16-bit TIFF (`sRGB` or `Display P3`, no crop/watermark/output sharpening).

## 2. Color Management & Bit Depth

- **Why `float32` linear + `10-bit` output even from 8-bit JPEG**: matrix conversion (`Display P3 → Rec.709`), exposure gain (`2^EV`), chroma ratio smoothing, and 8K→4K downsampling create fractional precision. Rounding directly in 8-bit causes visible sky banding; computing in `float32` and delivering in `yuv420p10le` eliminates secondary quantization loss.
- **Why `yuv420p10le` pipe instead of `rgb48le`**: `rgb48le` is 6 bytes/pixel (`235.9 MB/frame` at `7680×5120`), carrying 6 unused bits per channel. Direct BT.709 TV-range `yuv420p10le` (`Y: 64..940`, `U/V: 64..960`) is 3 bytes/pixel (`118.0 MB/frame`) while retaining full 10-bit precision.
- **Transfer curve tagging**: this pipeline outputs exact sRGB transfer curve values tagged with `color_primaries=bt709`, `colorspace=bt709`, `color_transfer=iec61966-2-1`, `color_range=tv`, and `-tag:v hvc1` for macOS/QuickTime compatibility.

## 3. Resolution, Bitrate & HEVC Levels

- Standard HEVC **Level 6.2** caps frame area at `35.65 MP` (`8192×4320`). Uncropped 3:2 8K (`7680×5120` = `39.32 MP`) exceeds Level 6.2; `libx265` marks it **Level 8.5**. Most software decoders (DaVinci Resolve, IINA, VLC, FFmpeg) play it smoothly, while some hardware decoders reject it.
- On Apple Silicon, `encode --encoder auto` actively probes `hevc_videotoolbox -profile:v main10 -pix_fmt p010le` at the target resolution before committing; if rejected, it falls back cleanly to `libx265`.

## Tripod landscapes

Inspect the beginning, middle and end. For locked shots, pick a horizontal band of distant, textured rock, skyline or buildings spanning the frame. Exclude moving clouds, water, grass, reflections and celestial objects. Values are fractions of frame height measured from the top. Change the example band for each project. Omit tripod mode on deliberate camera moves, strong parallax or scenes with no reliable anchors.

From the skill folder, build the optional CPU colour path once on macOS. Omit the build and --fast-colour to use the portable NumPy path.

```sh
clang++ -std=c++17 -O3 -ffast-math -shared scripts/fast_colour.cpp -o scripts/fast_colour.dylib
uv run scripts/timelapse_cli.py encode --plan out/stage2_plan.npz --output-dir out \
  --tripod 0.39,0.53 --fast-colour --aspect original --fps 25 --prefix locked \
  --targets 8K,4K,FHD --output out/encode.json
uv run scripts/timelapse_cli.py verify --require-delivery-rates --videos out/locked*.mp4 --output out/verify.json
uv run scripts/check_tripod.py --plan out/stage2_plan.npz --videos out/locked*.mp4 \
  --points '[[0.146,0.463],[0.274,0.503],[0.448,0.473],[0.541,0.478],[0.689,0.446],[0.874,0.461]]' \
  --output out/motion.json
```

The last step requires full-length matching-aspect videos. Replace the example normalized x,y coordinates with independent, fixed details distributed across the shot. Compare adjacent-frame median landmark displacement RMS, P95 and peak in source pixels. Inspect the worst frame pairs and first/middle/last frames. Brightness d2 is a separate metric. If the source is already stable at the measurement floor, skip geometric processing. Check soft frames separately, since registration cannot restore exposure blur.

The encoder compares every frame to the middle image using up to 24 bandpass-filtered patches with normalized correlation and a subpixel peak fit. Three-fold validation selects the simplest model with sufficient improvement (at least 20% and 0.08 px in P95). Override with --motion-params 2 for translation, 4 for similarity, or 5 to add one horizontal perspective coefficient. Review the recorded scores. The search radius is 24 source pixels. Weak consensus or zoom above 2% stops the job. Inspect the frame and change the band or split the sequence before retrying. Avoid applying a second stabilizer in the editor.

The encoder saves .matches.json and .warps.npy alongside the encode report. Matrices map output coordinates back into the source before aspect cropping. One constant zoom covers the sequence with bicubic interpolation margins. The native master is encoded once. Lower resolutions inherit the correction from that master.
 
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

For the 4K 75 Mbps preset, VideoToolbox probes constant bitrate support. If supported it enables this mode. Always recheck measured average after rendering.

## Music + Logo Outro

Use `add-music` whenever delivering a scored edit. By default it resolves the logo from `--logo`, `$RAW_TIMELAPSE_LOGO`, or `~/.config/raw-timelapse-pipeline/logo.png` (keep personal assets outside git), tight-crops visible artwork to `0.30×` frame width centered on pure black (`bt709`, TV range), fades the final `0.56s` of footage to black, holds the logo for `~1.56s` within a `2.48s` card, and normalizes the music body linearly toward `-14 LUFS` (true-peak capped at `-1.0 dBTP`). Because black end cards reduce hardware encoder average bitrate, `add-music` defaults to two-pass `libx265` at the full-duration delivery preset (`8K/4K/FHD` = `300/75/20 Mbps`). Always finish with `verify --require-delivery-rates`. Pass `--no-logo` only when explicitly requesting a music video without an end card.
