#!/usr/bin/env bash
set -euo pipefail

RAW_DIR="/path/to/raw_sequence"
EXPORT_DIR="${RAW_DIR}/export"
WORK_DIR="./work_timelapse"
OUT_DIR="./output_videos"
CLI="uv run --project . scripts/timelapse_cli.py"

mkdir -p "$WORK_DIR" "$OUT_DIR"

# 1. Detect formal interval segment (pure stdlib)
python3 scripts/timelapse_cli.py detect \
  --input-dir "$RAW_DIR" \
  --output "$WORK_DIR/detect.json"

# 2. Measure true preview luminance & flag flashes (adjust --start/--end from detect.json)
$CLI diagnose \
  --input-dir "$RAW_DIR" \
  --start 1001 --end 1600 \
  --output "$WORK_DIR/diagnose.json"

# 3. After grading 5-star keyframes in Lightroom Classic and saving XMP (Cmd+S):
$CLI inject-xmp \
  --input-dir "$RAW_DIR" \
  --backup-dir "$WORK_DIR/xmp_backup" \
  --start 1001 --end 1600 --rating 5 \
  --stats-npz "$WORK_DIR/diagnose_stats.npz" \
  --exposure-mode measured \
  --output "$WORK_DIR/inject.json"

# 4. In Lightroom Classic: Read Metadata from Files -> Export sequence to $EXPORT_DIR
#    Then analyze exported images:
$CLI analyze \
  --export-dir "$EXPORT_DIR" \
  --start 1001 --end 1600 \
  --summary-json "$WORK_DIR/stage2_summary.json" \
  --output "$WORK_DIR/stage2_plan.npz"

# 5. Fast 10-bit H.265 multi-target encode (auto VideoToolbox -> libx265 fallback)
$CLI encode \
  --plan "$WORK_DIR/stage2_plan.npz" \
  --output-dir "$OUT_DIR" \
  --prefix timelapse \
  --targets "8K,4K,FHD" \
  --aspect original --fps 25 --encoder auto \
  --output "$WORK_DIR/encode.json"

# 6. Verify specs, contact sheet & decoded smoothness
$CLI verify --require-delivery-rates \
  --videos "$OUT_DIR"/timelapse_*.mp4 \
  --output "$WORK_DIR/verify.json"
