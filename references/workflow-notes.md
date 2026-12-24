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
- Practical bitrate guidance (25 fps landscape time-lapse):
  - **Archival master**: `4k:crf16` / `8k:250M–400M`
  - **Balanced delivery**: `4k:40M–80M` / `6k:80M–150M` (`crf17–18`)
