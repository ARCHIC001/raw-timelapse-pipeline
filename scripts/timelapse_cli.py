#!/usr/bin/env python3
"""
raw-timelapse-pipeline CLI
Optimized end-to-end workflow for Lightroom Classic keyframe & RAW time-lapse synthesis:
  detect      - Second-level EXIF interval segmentation & jump detection (pure stdlib)
  diagnose    - True linear luminance analysis from embedded previews (avoids blind EXIF stepping)
  inject-xmp  - Safe keyframe PCHIP (Mired WB) interpolation & measured pre-deflicker XMP writer
  analyze     - Linear-light global deflicker, conservative flash suppression & chroma smoothing
  encode      - Fast LUT + compact yuv420p10le pipe, sequential multi-target, auto VideoToolbox/x265
  add-music   - Add music + centered black-background logo outro (0.30x width) at delivery bitrates
  verify      - ffprobe specs check, fast -ss contact sheet & decoded MP4 smoothness metrics
"""
import argparse
import datetime
import glob
import io
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

# Exact Display P3 (D65) -> Rec.709 / sRGB (D65) linear matrix
P3_TO_709 = (
    (1.22494018, -0.22494018, 0.00000000),
    (-0.04205695, 1.04205695, 0.00000000),
    (-0.01963755, -0.07863605, 1.09827360),
)

RAW_EXTS = (".arw", ".nef", ".cr2", ".dng", ".srw", ".pef", ".orf")
TYPE_FMT = {
    1: ("B", 1), 2: ("s", 1), 3: ("H", 2), 4: ("I", 4),
    5: ("II", 8), 6: ("b", 1), 7: ("s", 1), 8: ("h", 2),
    9: ("i", 4), 10: ("ii", 8), 11: ("f", 4), 12: ("d", 8),
}


# -----------------------------
# Pure-stdlib TIFF / EXIF Reader
# -----------------------------

def _read_ifd(f, offset, endian):
    f.seek(offset)
    hdr = f.read(2)
    if len(hdr) < 2:
        return {}
    n = struct.unpack(endian + "H", hdr)[0]
    if n > 500:
        return {}
    raw = f.read(n * 12)
    tags = {}
    for i in range(n):
        entry = raw[i * 12 : (i + 1) * 12]
        if len(entry) < 12:
            break
        tag, ttype, count, val_off = struct.unpack(endian + "HHII", entry)
        if ttype not in TYPE_FMT:
            continue
        fmt, sz = TYPE_FMT[ttype]
        total = sz * count
        if total <= 4:
            vb = entry[8 : 8 + total]
        else:
            pos = f.tell()
            f.seek(val_off)
            vb = f.read(total)
            f.seek(pos)
        if ttype == 2:
            val = vb.split(b"\x00", 1)[0].decode("ascii", "ignore").strip()
        elif ttype in (5, 10) and count == 1 and len(vb) == 8:
            val = struct.unpack(endian + fmt, vb)
        elif count == 1 and len(vb) == sz:
            val = struct.unpack(endian + fmt, vb)[0]
        else:
            val = vb
        tags[tag] = val
    return tags


def _rat(v):
    if isinstance(v, tuple) and len(v) == 2 and v[1] != 0:
        return v[0] / v[1]
    return None


def _fmt_shutter(val):
    if val is None or val <= 0:
        return "?"
    return f"{val:.2g}s" if val >= 1 else f"1/{round(1.0 / val)}"


def _frame_num(path):
    m = re.search(r"(\d+)(?=\.[^.]+$)", os.path.basename(path))
    return int(m.group(1)) if m else -1


def list_raws(input_dir):
    files = []
    for entry in os.listdir(input_dir):
        if entry.startswith("."):
            continue
        if os.path.splitext(entry)[1].lower() in RAW_EXTS:
            files.append(os.path.join(input_dir, entry))
    return sorted(files, key=lambda p: (_frame_num(p), os.path.basename(p)))


def parse_raw_exif(path, extract_jpeg=False):
    with open(path, "rb") as f:
        hdr = f.read(8)
        if len(hdr) < 8 or hdr[:2] not in (b"II", b"MM"):
            raise RuntimeError(f"Unsupported non-TIFF RAW header in {path}")
        endian = "<" if hdr[:2] == b"II" else ">"
        ifd0_off = struct.unpack(endian + "I", hdr[4:8])[0]
        ifd0 = _read_ifd(f, ifd0_off, endian)
        exif_off = ifd0.get(0x8769)
        exif = _read_ifd(f, exif_off, endian) if exif_off else {}
        jbytes = None
        if extract_jpeg:
            # Collect valid JPEG preview candidates across IFD0, SubIFDs (Nikon NEF!), and IFD1.
            cands = []
            def _add_cand(ifd_map):
                joff, jlen = ifd_map.get(0x0201), ifd_map.get(0x0202)
                if isinstance(joff, int) and isinstance(jlen, int) and jlen > 10000:
                    pos = f.tell()
                    f.seek(joff)
                    magic = f.read(3)
                    f.seek(pos)
                    if magic == b"\xff\xd8\xff":
                        cands.append((jlen, joff))

            _add_cand(ifd0)
            sub_val = ifd0.get(0x014A)
            if isinstance(sub_val, int):
                _add_cand(_read_ifd(f, sub_val, endian))
            elif isinstance(sub_val, bytes) and len(sub_val) >= 4:
                offs = struct.unpack(endian + "I" * (len(sub_val) // 4), sub_val[: 4 * (len(sub_val) // 4)])
                for off in offs:
                    if off:
                        _add_cand(_read_ifd(f, off, endian))
            # Check IFD1 fallback
            f.seek(ifd0_off)
            n_ent = struct.unpack(endian + "H", f.read(2))[0]
            f.seek(ifd0_off + 2 + n_ent * 12)
            nxt = f.read(4)
            if len(nxt) == 4:
                next_off = struct.unpack(endian + "I", nxt)[0]
                if next_off:
                    _add_cand(_read_ifd(f, next_off, endian))

            if cands:
                # Prefer medium preview (80KB..2.2MB) for speed & crispness; else largest JPEG
                med = [c for c in cands if 80_000 <= c[0] <= 2_200_000]
                jlen, joff = max(med) if med else max(cands)
                f.seek(joff)
                jbytes = f.read(jlen)
        dt_str = exif.get(0x9003) or ifd0.get(0x9003) or exif.get(0x9004) or ifd0.get(0x0132) or ""
        subsec = exif.get(0x9291, "") or ifd0.get(0x9291, "")
        tz = exif.get(0x9011, "+00:00")
        et_raw = exif.get(0x829A) or ifd0.get(0x829A)
        fn_raw = exif.get(0x829D) or ifd0.get(0x829D)
        iso = exif.get(0x8827) or ifd0.get(0x8827)
        if isinstance(iso, bytes) and len(iso) >= 2:
            iso = struct.unpack(endian + "H", iso[:2])[0]
        et = _rat(et_raw)
        fn = _rat(fn_raw)
        bias_raw = exif.get(0x9204) or ifd0.get(0x9204)
        bv_raw = exif.get(0x9203) or ifd0.get(0x9203)
        ev_cam = None
        if et and fn and iso and iso > 0:
            ev_cam = math.log2(fn * fn / et) - math.log2(iso / 100.0)
        ts = None
        if dt_str:
            dt = datetime.datetime.strptime(dt_str, "%Y:%m:%d %H:%M:%S")
            frac = float("0." + subsec) if (isinstance(subsec, str) and subsec.isdigit()) else 0.0
            ts = dt.timestamp() + frac
        return {
            "file": os.path.basename(path),
            "num": _frame_num(path),
            "model": ifd0.get(0x0110, ""),
            "dt": dt_str + (f".{subsec}" if subsec else ""),
            "dt_raw": dt_str,
            "tz": tz,
            "ts": ts,
            "has_subsec": bool(subsec),
            "et": et,
            "et_raw": list(et_raw) if isinstance(et_raw, tuple) else None,
            "ssv_raw": list(exif[0x9201]) if isinstance(exif.get(0x9201), tuple) else None,
            "fn": fn,
            "fn_raw": list(fn_raw) if isinstance(fn_raw, tuple) else None,
            "av_raw": list(exif[0x9202]) if isinstance(exif.get(0x9202), tuple) else None,
            "iso": int(iso) if isinstance(iso, int) else None,
            "bias": _rat(bias_raw),
            "bias_raw": list(bias_raw) if isinstance(bias_raw, tuple) else None,
            "bv": _rat(bv_raw),
            "bv_raw": list(bv_raw) if isinstance(bv_raw, tuple) else None,
            "focal": _rat(exif.get(0x920A) or ifd0.get(0x920A)),
            "exp_prog": exif.get(0x8822) if exif.get(0x8822) is not None else ifd0.get(0x8822),
            "wb_mode": exif.get(0xA403) if exif.get(0xA403) is not None else ifd0.get(0xA403),
            "ev_cam": ev_cam,
        }, jbytes


def _write_json(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(obj, fp, indent=2, ensure_ascii=False)


# -----------------------------
# Subcommand 1: detect
# -----------------------------

def cmd_detect(args):
    files = list_raws(args.input_dir)
    if len(files) < 2:
        raise RuntimeError(f"Found fewer than 2 RAW files in {args.input_dir}")
    rows = []
    for p in files:
        info, _ = parse_raw_exif(p, extract_jpeg=False)
        rows.append(info)
    rows.sort(key=lambda r: (r["ts"] or 0.0, r["file"]))

    deltas = [round(rows[i]["ts"] - rows[i - 1]["ts"], 3) for i in range(1, len(rows)) if rows[i]["ts"] and rows[i - 1]["ts"]]
    rounded = Counter(int(round(d)) for d in deltas)
    mode_interval = rounded.most_common(1)[0][0]
    tol = max(2.0, 0.25 * mode_interval)

    segments = []
    seg_start = 0
    for i in range(1, len(rows)):
        d = rows[i]["ts"] - rows[i - 1]["ts"]
        if abs(d - mode_interval) > tol:
            segments.append((seg_start, i - 1))
            seg_start = i
    segments.append((seg_start, len(rows) - 1))

    seg_objs = []
    for s, e in segments:
        cnt = e - s + 1
        elapsed = rows[e]["ts"] - rows[s]["ts"]
        seg_dts = [rows[i]["ts"] - rows[i - 1]["ts"] for i in range(s + 1, e + 1)]
        jumps = []
        for i in range(s + 1, e + 1):
            p, c = rows[i - 1], rows[i]
            reasons = []
            if p["iso"] != c["iso"]:
                reasons.append(f"ISO {p['iso']}->{c['iso']}")
            if p["bias"] != c["bias"]:
                reasons.append(f"bias {p['bias']}->{c['bias']}")
            if p["fn"] != c["fn"]:
                reasons.append(f"f/{p['fn']}->f/{c['fn']}")
            if p["focal"] != c["focal"]:
                reasons.append(f"focal {p['focal']}->{c['focal']}")
            if p["ev_cam"] is not None and c["ev_cam"] is not None:
                dev = c["ev_cam"] - p["ev_cam"]
                if abs(dev) > 0.25 and not reasons:
                    reasons.append(f"shutter dEV={dev:+.3f}")
            if reasons:
                jumps.append({
                    "from": p["file"],
                    "to": c["file"],
                    "dt": c["dt"],
                    "reason": ", ".join(reasons),
                    "d_ev_cam": round((c["ev_cam"] - p["ev_cam"]), 4) if (p["ev_cam"] is not None and c["ev_cam"] is not None) else None,
                })
        seg_objs.append({
            "start_file": rows[s]["file"],
            "end_file": rows[e]["file"],
            "start_num": rows[s]["num"],
            "end_num": rows[e]["num"],
            "start_dt": rows[s]["dt"],
            "end_dt": rows[e]["dt"],
            "count": cnt,
            "elapsed_sec": round(elapsed, 3),
            "avg_interval_sec": round(elapsed / max(cnt - 1, 1), 4),
            "min_interval_sec": round(min(seg_dts), 3) if seg_dts else None,
            "max_interval_sec": round(max(seg_dts), 3) if seg_dts else None,
            "iso_range": [min(r["iso"] for r in rows[s : e + 1] if r["iso"] is not None),
                          max(r["iso"] for r in rows[s : e + 1] if r["iso"] is not None)],
            "ev_cam_range": [round(min(r["ev_cam"] for r in rows[s : e + 1] if r["ev_cam"] is not None), 3),
                             round(max(r["ev_cam"] for r in rows[s : e + 1] if r["ev_cam"] is not None), 3)],
            "wb_modes": sorted(set(r["wb_mode"] for r in rows[s : e + 1])),
            "exp_programs": sorted(set(r["exp_prog"] for r in rows[s : e + 1])),
            "jumps_count": len(jumps),
            "manual_jumps": [j for j in jumps if not j["reason"].startswith("shutter ")],
        })

    main_seg = max(seg_objs, key=lambda x: x["count"])
    report = {
        "input_dir": os.path.abspath(args.input_dir),
        "total_raws": len(rows),
        "camera_models": sorted(set(r["model"] for r in rows)),
        "has_subsec": any(r["has_subsec"] for r in rows),
        "dominant_interval_sec": mode_interval,
        "interval_histogram": {str(k): v for k, v in sorted(rounded.items())},
        "main_segment": main_seg,
        "all_segments": seg_objs,
    }
    _write_json(args.output, report)
    print(
        f"Success! Detected {len(rows)} RAWs; main interval segment: "
        f"{main_seg['start_file']} -> {main_seg['end_file']} "
        f"({main_seg['count']} frames, {main_seg['avg_interval_sec']}s avg, "
        f"{len(main_seg['manual_jumps'])} manual jumps). Report: {args.output}"
    )


# -----------------------------
# Numeric / Color Helpers (lazy imports so `detect` stays pure stdlib)
# -----------------------------

def _lazy_cv_stack():
    import cv2
    import numpy as np
    from scipy.sparse import diags
    from scipy.sparse.linalg import spsolve
    return cv2, np, diags, spsolve


def _srgb_to_lin(arr, np):
    return np.where(arr <= 0.04045, arr / 12.92, ((arr + 0.055) / 1.055) ** 2.4).astype(np.float32)


def _lin_to_srgb(arr, np):
    x = np.clip(arr, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * (np.maximum(x, 0.0) ** (1.0 / 2.4)) - 0.055).astype(np.float32)


def _whittaker(y, lam, weights=None):
    _, np, diags, spsolve = _lazy_cv_stack()
    m = len(y)
    if m < 4:
        return y.astype(np.float64).copy()
    D = diags([1.0, -2.0, 1.0], [0, 1, 2], shape=(m - 2, m)).tocsc()
    w = np.ones(m, dtype=np.float64) if weights is None else weights.astype(np.float64)
    W = diags(w, 0, shape=(m, m)).tocsc()
    return spsolve(W + lam * (D.T @ D), w * y.astype(np.float64))


def _robust_whittaker(y, lam, n_iter=6, delta=0.025):
    _, np, _, _ = _lazy_cv_stack()
    w = np.ones(len(y), dtype=np.float64)
    z = y.astype(np.float64)
    for _ in range(n_iter):
        z = _whittaker(y, lam, w)
        r = np.abs(y - z)
        w = np.where(r <= delta, 1.0, delta / (r + 1e-9))
    return _whittaker(y, lam, w)


# -----------------------------
# Subcommand 2: diagnose
# -----------------------------

def cmd_diagnose(args):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from PIL import Image, ImageDraw
    _, np, _, _ = _lazy_cv_stack()

    files = list_raws(args.input_dir)
    if args.start is not None:
        files = [p for p in files if _frame_num(p) >= args.start]
    if args.end is not None:
        files = [p for p in files if _frame_num(p) <= args.end]
    if len(files) < 2:
        raise RuntimeError(f"Too few RAW files selected ({len(files)})")

    lut8 = _srgb_to_lin(np.arange(256, dtype=np.float32) / 255.0, np)
    rows = []
    nums, ev_cam, bv, top_log2, all_log2, p99_lin, bias_arr = [], [], [], [], [], [], []
    for p in files:
        info, jb = parse_raw_exif(p, extract_jpeg=True)
        if not jb:
            raise RuntimeError(f"No embedded JPEG preview found in {p}")
        im = Image.open(io.BytesIO(jb)).resize((320, 213), Image.BILINEAR)
        arr = np.asarray(im)
        lin = lut8[arr]
        lum = np.clip(0.2126 * lin[:, :, 0] + 0.7152 * lin[:, :, 1] + 0.0722 * lin[:, :, 2], 1e-4, 1.0)
        h_cut = int(lum.shape[0] * args.top_ratio)
        tl = math.log2(float(np.mean(lum[:h_cut, :])))
        al = math.log2(float(np.mean(lum)))
        p99 = float(np.percentile(lum, 99))
        info["top_log2"] = tl
        info["all_log2"] = al
        info["p99_lin"] = p99
        rows.append(info)
        nums.append(info["num"])
        ev_cam.append(info["ev_cam"] if info["ev_cam"] is not None else np.nan)
        bv.append(info["bv"] if info["bv"] is not None else np.nan)
        top_log2.append(tl)
        all_log2.append(al)
        p99_lin.append(p99)
        bias_arr.append(info["bias"] if info["bias"] is not None else np.nan)

    nums = np.array(nums, dtype=int)
    ev_cam = np.array(ev_cam, dtype=np.float64)
    bv = np.array(bv, dtype=np.float64)
    top_log2 = np.array(top_log2, dtype=np.float64)
    all_log2 = np.array(all_log2, dtype=np.float64)
    p99_lin = np.array(p99_lin, dtype=np.float64)
    bias_arr = np.array(bias_arr, dtype=np.float64)

    d_lum = np.diff(top_log2)
    d_ev = np.diff(ev_cam)
    valid = np.isfinite(d_ev) & np.isfinite(d_lum)
    corr_shutter = float(np.corrcoef(d_lum[valid], -d_ev[valid])[0, 1]) if np.sum(valid) > 5 else 0.0
    step_mask = valid & (np.abs(d_ev) > 0.1)
    step_dlum_mean = float(np.mean(d_lum[step_mask])) if np.any(step_mask) else 0.0

    # Bias-change windows & largest jumps
    bias_jumps = []
    for i in range(1, len(rows)):
        if np.isfinite(bias_arr[i]) and np.isfinite(bias_arr[i - 1]) and abs(bias_arr[i] - bias_arr[i - 1]) > 0.05:
            bias_jumps.append({
                "index": i,
                "from_num": int(nums[i - 1]),
                "to_num": int(nums[i]),
                "from_bias": float(bias_arr[i - 1]),
                "to_bias": float(bias_arr[i]),
            })

    d2 = np.diff(top_log2, 2)
    top_jumps = sorted(
        [{"from_num": int(nums[i]), "to_num": int(nums[i + 1]), "d_top_ev": round(float(d_lum[i]), 4),
          "d_all_ev": round(float(all_log2[i + 1] - all_log2[i]), 4)}
         for i in range(len(d_lum))],
        key=lambda x: abs(x["d_top_ev"]),
        reverse=True,
    )[:12]

    # Save npz for inject-xmp
    stats_npz = args.stats_npz or (os.path.splitext(args.output)[0] + "_stats.npz")
    np.savez(stats_npz, nums=nums, ev_cam=ev_cam, bv=bv, top_log2=top_log2, all_log2=all_log2,
             p99_lin=p99_lin, bias=bias_arr, top_ratio=args.top_ratio)

    # Diagnostic plot
    plot_path = args.plot or (os.path.splitext(args.output)[0] + ".png")
    fig, axes = plt.subplots(3, 1, figsize=(13, 9), sharex=True)
    axes[0].plot(nums, ev_cam, lw=1.0, label="EV_cam")
    if np.all(np.isfinite(bv)):
        axes[0].plot(nums, bv + (ev_cam[0] - bv[0]), lw=0.8, alpha=0.7, label="BV shifted")
    axes[0].set_ylabel("EV"); axes[0].legend(); axes[0].set_title("RAW Preview Diagnosis: Camera EV vs True Luminance")

    axes[1].plot(nums, top_log2, lw=1.0, color="teal", label=f"Top {int(args.top_ratio*100)}% linear mean (log2)")
    axes[1].plot(nums, all_log2, lw=0.7, alpha=0.5, color="gray", label="Full frame linear mean (log2)")
    for bj in bias_jumps:
        axes[1].axvline(bj["to_num"], color="orange", ls="--", alpha=0.7)
    axes[1].set_ylabel("log2 Lum"); axes[1].legend()

    axes[2].plot(nums[1:], d_lum, lw=0.8, color="purple", label="d(top log2 lum)")
    axes[2].plot(nums[1:], -d_ev, lw=0.5, alpha=0.5, color="gray", label="-d(EV_cam)")
    axes[2].set_ylabel("EV step"); axes[2].set_xlabel("Frame #"); axes[2].legend()
    plt.tight_layout()
    plt.savefig(plot_path, dpi=130)
    plt.close(fig)

    # Anomaly contact sheet
    sheet_path = args.contact_sheet or (os.path.splitext(args.output)[0] + "_anomalies.jpg")
    cand_nums = []
    for j in top_jumps[:6]:
        for k in (j["from_num"], j["to_num"]):
            if k not in cand_nums:
                cand_nums.append(k)
    cand_nums = sorted(cand_nums)[:12]
    if cand_nums:
        num_to_path = {_frame_num(p): p for p in files}
        cols = 4
        rws = (len(cand_nums) + cols - 1) // cols
        canvas = Image.new("RGB", (320 * cols, 213 * rws), (16, 16, 16))
        for idx_c, fn in enumerate(cand_nums):
            _, jb = parse_raw_exif(num_to_path[fn], extract_jpeg=True)
            im = Image.open(io.BytesIO(jb)).resize((320, 213), Image.BILINEAR)
            d = ImageDraw.Draw(im)
            d.rectangle([0, 0, 150, 20], fill=(0, 0, 0))
            pos_i = int(np.where(nums == fn)[0][0])
            d.text((4, 3), f"#{fn} {top_log2[pos_i]:.2f}EV", fill=(255, 255, 0))
            canvas.paste(im, ((idx_c % cols) * 320, (idx_c // cols) * 213))
        canvas.save(sheet_path, quality=85)

    summary = {
        "input_dir": os.path.abspath(args.input_dir),
        "count": len(rows),
        "range": [int(nums[0]), int(nums[-1])],
        "top_ratio": args.top_ratio,
        "exif_step_count": int(np.sum(step_mask)),
        "corr_dlum_vs_neg_devcam": round(corr_shutter, 4),
        "mean_dlum_on_shutter_steps_ev": round(step_dlum_mean, 4),
        "has_real_exif_sawtooth": bool(corr_shutter > 0.5 and abs(step_dlum_mean) > 0.1),
        "hf_d2_rms_ev": round(float(np.sqrt(np.mean(d2 * d2))), 5),
        "bias_jumps": bias_jumps,
        "largest_frame_jumps": top_jumps,
        "stats_npz": os.path.abspath(stats_npz),
        "plot": os.path.abspath(plot_path),
        "contact_sheet": os.path.abspath(sheet_path),
    }
    _write_json(args.output, summary)
    print(
        f"Success! Diagnosed {len(rows)} frames. "
        f"EXIF sawtooth detected={summary['has_real_exif_sawtooth']} "
        f"(corr={summary['corr_dlum_vs_neg_devcam']}, step mean={summary['mean_dlum_on_shutter_steps_ev']:+.4f} EV), "
        f"HF d2 RMS={summary['hf_d2_rms_ev']:.5f} EV, bias jumps={len(bias_jumps)}. Report: {args.output}"
    )


# -----------------------------
# Subcommand 3: inject-xmp
# -----------------------------

def _set_xml_attr(xml_txt, attr, val):
    pat = re.compile(rf'({re.escape(attr)}=")([^"]*)(")')
    new_txt, count = pat.subn(lambda m: f"{m.group(1)}{val}{m.group(3)}", xml_txt, count=1)
    if count != 1:
        raise RuntimeError(f"Attribute {attr} not found uniquely in template (count={count})")
    return new_txt


def _remove_xml_attr(xml_txt, attr):
    return re.sub(rf'\n\s*{re.escape(attr)}="[^"]*"', "", xml_txt)


def _format_like(val, sample_str, is_float=False):
    if is_float:
        return "0.00" if abs(val) < 0.005 else f"{val:+.2f}"
    iv = int(round(val))
    if sample_str.startswith("+") and iv > 0:
        return f"+{iv}"
    if iv > 0 and sample_str.startswith("-"):
        return f"+{iv}"
    return str(iv)


def cmd_inject_xmp(args):
    from scipy.interpolate import PchipInterpolator
    _, np, _, _ = _lazy_cv_stack()

    files = list_raws(args.input_dir)
    if args.start is not None:
        files = [p for p in files if _frame_num(p) >= args.start]
    if args.end is not None:
        files = [p for p in files if _frame_num(p) <= args.end]
    if len(files) < 2:
        raise RuntimeError("Need at least 2 RAW files in range")
    nums = np.array([_frame_num(p) for p in files], dtype=int)

    # Discover keyframes
    if args.keyframes:
        kf_nums = sorted(int(x.strip()) for x in args.keyframes.split(",") if x.strip())
    else:
        kf_nums = []
        for n in nums:
            xp = os.path.join(args.input_dir, f"DSC0{n}.xmp")
            if not os.path.exists(xp):
                # Support arbitrary prefix matching raw filename
                stem = os.path.splitext(os.path.basename([p for p in files if _frame_num(p) == n][0]))[0]
                xp = os.path.join(args.input_dir, stem + ".xmp")
            if os.path.exists(xp):
                txt = open(xp, "r", encoding="utf-8").read()
                m = re.search(r'xmp:Rating="(\d+)"', txt)
                if m and int(m.group(1)) == args.rating:
                    kf_nums.append(int(n))
    if len(kf_nums) < 2:
        raise RuntimeError(f"Found fewer than 2 keyframes (rating={args.rating}): {kf_nums}")

    num_to_raw = {_frame_num(p): p for p in files}
    def xmp_of(n):
        stem = os.path.splitext(os.path.basename(num_to_raw[n]))[0]
        return os.path.join(args.input_dir, stem + ".xmp")

    # Backup all existing XMPs inside range before modifying anything!
    os.makedirs(args.backup_dir, exist_ok=True)
    backed = 0
    for n in nums:
        xp = xmp_of(int(n))
        if os.path.exists(xp):
            shutil.copy2(xp, os.path.join(args.backup_dir, os.path.basename(xp)))
            backed += 1

    # Load keyframe CRS attributes
    kf_txts = {k: open(xmp_of(k), "r", encoding="utf-8").read() for k in kf_nums}
    kf_crs = {k: dict(re.findall(r'crs:(\w+)="([^"]*)"', kf_txts[k])) for k in kf_nums}
    base_kf = args.base_frame if args.base_frame in kf_txts else kf_nums[len(kf_nums) // 2]
    template = kf_txts[base_kf]

    # Identify numeric CRS attributes that differ across keyframes (exclude metadata/exposure handled separately)
    ignore_keys = {"RawFileName", "WhiteBalance", "Exposure2012", "Version", "ProcessVersion", "UUID", "LensProfileEnable"}
    all_keys = sorted(set().union(*(d.keys() for d in kf_crs.values())))
    num_pat = re.compile(r"^[+-]?\d+(\.\d+)?$")
    interp_keys = []
    for key in all_keys:
        if key in ignore_keys:
            continue
        vals = [kf_crs[k].get(key) for k in kf_nums]
        if all(v is not None and num_pat.match(v) for v in vals) and len(set(vals)) > 1:
            interp_keys.append(key)

    x_kf = np.array(kf_nums, dtype=np.float64)
    interp_map = {}
    signed_style = {}
    for key in interp_keys:
        vals_str = [kf_crs[k][key] for k in kf_nums]
        y_kf = np.array([float(v) for v in vals_str], dtype=np.float64)
        is_float = any("." in v for v in vals_str)
        signed_style[key] = (vals_str, is_float)
        if key == "Temperature":
            ym = 1_000_000.0 / np.maximum(y_kf, 1000.0)
            f = PchipInterpolator(x_kf, ym)
            interp_map[key] = 1_000_000.0 / f(nums)
        elif "Hue" in key and "SplitToning" in key:
            # Circular unwrap for 0..360 hue angles
            rad = np.unwrap(np.deg2rad(y_kf))
            f = PchipInterpolator(x_kf, np.rad2deg(rad))
            interp_map[key] = f(nums) % 360.0
        else:
            f = PchipInterpolator(x_kf, y_kf)
            interp_map[key] = f(nums)

    # Base keyframe Exposure2012 curve (always PCHIP-interpolate across keyframes so non-keyframes match!)
    kf_exp = np.array([float(kf_crs[k].get("Exposure2012", "0.00")) for k in kf_nums], dtype=np.float64)
    base_exp = PchipInterpolator(x_kf, kf_exp)(nums)
    exp_corr = np.round(base_exp, 2)
    if args.exposure_mode != "none":
        if not args.stats_npz or not os.path.exists(args.stats_npz):
            raise RuntimeError("--stats-npz from `diagnose` is required when --exposure-mode != none")
        st = np.load(args.stats_npz)
        s_nums = st["nums"].astype(int)
        s_top = st["top_log2"]
        s_ev = st["ev_cam"]
        s_bias = st["bias"]
        idx_map = {int(v): i for i, v in enumerate(s_nums)}
        sel = np.array([idx_map[int(n)] for n in nums], dtype=int)
        top_log2 = s_top[sel]
        ev_cam = s_ev[sel]
        bias_arr = s_bias[sel]

        # Optional EXIF sawtooth removal ONLY in hybrid mode when correlation confirms discrete steps
        exif_fix = np.zeros(len(nums), dtype=np.float64)
        if args.exposure_mode == "hybrid":
            dl = np.diff(top_log2)
            de = np.diff(ev_cam)
            valid = np.isfinite(dl) & np.isfinite(de)
            corr = float(np.corrcoef(dl[valid], -de[valid])[0, 1]) if np.sum(valid) > 5 else 0.0
            if corr > 0.5:
                smooth_ev = _whittaker(ev_cam, lam=50.0)
                exif_fix = np.clip(ev_cam - smooth_ev, -0.5, 0.5)

        lum_est = top_log2 + exif_fix
        # Soften abrupt ExposureBiasValue knees between bracketing keyframes
        bias_bridge = np.zeros(len(nums), dtype=np.float64)
        for i in range(1, len(nums)):
            if np.isfinite(bias_arr[i]) and np.isfinite(bias_arr[i - 1]) and abs(bias_arr[i] - bias_arr[i - 1]) > 0.1:
                left_kfs = [k for k in kf_nums if k < nums[i]]
                right_kfs = [k for k in kf_nums if k > nums[i]]
                if left_kfs and right_kfs:
                    i0 = int(np.where(nums == left_kfs[-1])[0][0])
                    i1 = int(np.where(nums == right_kfs[0])[0][0])
                    w_b = np.ones(len(nums))
                    w_b[i0 : i1 + 1] = 0.05
                    w_b[max(0, i0 - 1) : i0 + 1] = 50.0
                    w_b[i1 : min(len(nums), i1 + 2)] = 50.0
                    target = _whittaker(lum_est, lam=200.0, weights=w_b)
                    diff = target[i0 : i1 + 1] - lum_est[i0 : i1 + 1]
                    # Apply only in direction matching bias change (lift negative drop, pull positive jump)
                    if bias_arr[i] < bias_arr[i - 1]:
                        bias_bridge[i0 : i1 + 1] = np.clip(diff, 0.0, 0.75)
                    else:
                        bias_bridge[i0 : i1 + 1] = np.clip(diff, -0.75, 0.0)

        after_bias = lum_est + bias_bridge
        hf_fix = np.clip(_whittaker(after_bias, lam=args.hf_lam) - after_bias, -args.max_hf_ev, args.max_hf_ev)
        exp_corr = np.round(base_exp + exif_fix + bias_bridge + hf_fix, 2)
        for kn in kf_nums:
            idx_k = int(np.where(nums == kn)[0][0])
            exp_corr[idx_k] = round(float(kf_crs[kn].get("Exposure2012", "0.00")), 2)

    # Detect differing ToneCurvePV2012 point curves across keyframes -> smooth 11-point PCHIP morph!
    tc_blocks = []
    for k in kf_nums:
        m_tc = re.search(r"<crs:ToneCurvePV2012>.*?</crs:ToneCurvePV2012>", kf_txts[k], re.S)
        tc_blocks.append(m_tc.group(0) if m_tc else "")
    morph_tc = bool(all(tc_blocks) and len(set(tc_blocks)) > 1)
    tc_grid_x = np.array([0, 26, 51, 77, 102, 128, 153, 179, 204, 230, 255], dtype=int)
    tc_frame_y = None
    if morph_tc:
        kf_gy = []
        for blk in tc_blocks:
            pts = re.findall(r"<rdf:li>(\d+),\s*(\d+)</rdf:li>", blk)
            px = np.array([int(a) for a, _ in pts], dtype=np.float64)
            py = np.array([int(b) for _, b in pts], dtype=np.float64)
            kf_gy.append(PchipInterpolator(px, py)(tc_grid_x))
        kf_gy = np.array(kf_gy)
        tc_frame_y = np.zeros((len(nums), len(tc_grid_x)), dtype=int)
        for j in range(len(tc_grid_x)):
            tc_frame_y[:, j] = np.clip(np.round(PchipInterpolator(x_kf, kf_gy[:, j])(nums)), 0, 255).astype(int)
        for i in range(len(nums)):
            tc_frame_y[i] = np.maximum.accumulate(tc_frame_y[i])

    now_iso = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    kf_set = set(kf_nums)
    written = 0
    for idx, n in enumerate(nums):
        n_int = int(n)
        if n_int in kf_set and not args.overwrite_keyframes:
            continue
        raw_path = num_to_raw[n_int]
        raw_name = os.path.basename(raw_path)
        info, _ = parse_raw_exif(raw_path, extract_jpeg=False)
        dt_raw = info["dt_raw"]
        tz = info["tz"] or "+00:00"
        dt_iso = f"{dt_raw[:4]}-{dt_raw[5:7]}-{dt_raw[8:10]}T{dt_raw[11:19]}{tz}" if len(dt_raw) >= 19 else now_iso

        txt = template
        for attr in ("xmpMM:DocumentID", "xmpMM:OriginalDocumentID", "photoshop:EmbeddedXMPDigest"):
            txt = _remove_xml_attr(txt, attr)
        # Flagship bodies with embedded lens profiles (e.g., Nikon Z8/Z9 NEF) carry a per-frame digest;
        # strip the template's digest so Lightroom Classic reads each frame's own embedded profile cleanly.
        if re.search(r'crs:LensProfileIsEmbedded="true"', txt, re.IGNORECASE):
            txt = _remove_xml_attr(txt, "crs:LensProfileDigest")

        iid = f"xmp.iid:{uuid.uuid4()}"
        if 'xmp:Rating="' in txt:
            txt = _set_xml_attr(txt, "xmp:Rating", "5" if n_int in kf_set else "0")
        if 'xmp:MetadataDate="' in txt:
            txt = _set_xml_attr(txt, "xmp:MetadataDate", now_iso)
        if "xmp:ModifyDate" in txt:
            txt = _set_xml_attr(txt, "xmp:ModifyDate", dt_iso)
        if "xmp:CreateDate" in txt:
            txt = _set_xml_attr(txt, "xmp:CreateDate", dt_iso)
        if "exif:DateTimeOriginal" in txt:
            txt = _set_xml_attr(txt, "exif:DateTimeOriginal", dt_iso)
        if "photoshop:DateCreated" in txt:
            txt = _set_xml_attr(txt, "photoshop:DateCreated", dt_iso)
        if info["et_raw"]:
            g = math.gcd(info["et_raw"][0], info["et_raw"][1])
            txt = _set_xml_attr(txt, "exif:ExposureTime", f"{info['et_raw'][0]//g}/{info['et_raw'][1]//g}")
            ssv = info["ssv_raw"] or [int(round(-math.log2(info["et"]) * 1_000_000)), 1_000_000]
            if "exif:ShutterSpeedValue" in txt:
                txt = _set_xml_attr(txt, "exif:ShutterSpeedValue", f"{ssv[0]}/{ssv[1]}")
        if info["fn_raw"]:
            g = math.gcd(info["fn_raw"][0], info["fn_raw"][1])
            txt = _set_xml_attr(txt, "exif:FNumber", f"{info['fn_raw'][0]//g}/{info['fn_raw'][1]//g}")
            av = info["av_raw"] or [int(round(2 * math.log2(info["fn"]) * 1_000_000)), 1_000_000]
            if "exif:ApertureValue" in txt:
                txt = _set_xml_attr(txt, "exif:ApertureValue", f"{av[0]}/{av[1]}")
        if info["iso"] is not None:
            if "exif:RecommendedExposureIndex" in txt:
                txt = _set_xml_attr(txt, "exif:RecommendedExposureIndex", str(info["iso"]))
            txt = re.sub(r"(<exif:ISOSpeedRatings>\s*<rdf:Seq>\s*<rdf:li>)\d+(</rdf:li>)", rf"\g<1>{info['iso']}\g<2>", txt)
        if info["bv_raw"] and "exif:BrightnessValue" in txt:
            txt = _set_xml_attr(txt, "exif:BrightnessValue", f"{info['bv_raw'][0]}/{info['bv_raw'][1]}")
        if info["bias_raw"] and "exif:ExposureBiasValue" in txt:
            txt = _set_xml_attr(txt, "exif:ExposureBiasValue", f"{info['bias_raw'][0]}/{info['bias_raw'][1]}")
        if "xmpMM:PreservedFileName" in txt:
            txt = _set_xml_attr(txt, "xmpMM:PreservedFileName", raw_name)
        if "crs:RawFileName" in txt:
            txt = _set_xml_attr(txt, "crs:RawFileName", raw_name)
        if "xmpMM:InstanceID" in txt:
            txt = _set_xml_attr(txt, "xmpMM:InstanceID", iid)
        txt = re.sub(r'(stEvt:instanceID=")[^"]*(")', rf"\g<1>{iid}\g<2>", txt)
        txt = re.sub(r'(stEvt:when=")[^"]*(")', rf"\g<1>{now_iso}\g<2>", txt)
        txt = re.sub(r'(stEvt:softwareAgent=")[^"]*(")', r"\g<1>raw-timelapse-pipeline\g<2>", txt)

        if "crs:WhiteBalance" in txt and ("Temperature" in interp_map or "Tint" in interp_map):
            txt = _set_xml_attr(txt, "crs:WhiteBalance", "Custom")
        if "crs:Exposure2012" in txt:
            txt = _set_xml_attr(txt, "crs:Exposure2012", _format_like(exp_corr[idx], "0.00", is_float=True))
        for key in interp_keys:
            vals_str, is_float = signed_style[key]
            sample = next((v for v in vals_str if v.startswith("+") or v.startswith("-")), vals_str[0])
            txt = _set_xml_attr(txt, f"crs:{key}", _format_like(interp_map[key][idx], sample, is_float=is_float))
        if morph_tc and tc_frame_y is not None:
            if 'crs:ToneCurveName2012="' in txt:
                txt = _set_xml_attr(txt, "crs:ToneCurveName2012", "Custom")
            li_lines = "\n".join(f"     <rdf:li>{int(gx)}, {int(gy)}</rdf:li>" for gx, gy in zip(tc_grid_x, tc_frame_y[idx]))
            tc_block = f"<crs:ToneCurvePV2012>\n    <rdf:Seq>\n{li_lines}\n    </rdf:Seq>\n   </crs:ToneCurvePV2012>"
            txt = re.sub(r"<crs:ToneCurvePV2012>.*?</crs:ToneCurvePV2012>", tc_block, txt, count=1, flags=re.S)

        # Strict XML validation before touching disk!
        ET.fromstring(txt.encode("utf-8"))
        with open(xmp_of(n_int), "w", encoding="utf-8", newline="\n") as out:
            out.write(txt)
        written += 1

    # Validate final count
    for n in nums:
        ET.parse(xmp_of(int(n)))

    report = {
        "input_dir": os.path.abspath(args.input_dir),
        "backup_dir": os.path.abspath(args.backup_dir),
        "backed_up_xmps": backed,
        "total_frames": len(nums),
        "keyframes": kf_nums,
        "base_frame": base_kf,
        "interpolated_crs_keys": interp_keys,
        "exposure_mode": args.exposure_mode,
        "exposure_range_ev": [round(float(np.min(exp_corr)), 2), round(float(np.max(exp_corr)), 2)],
        "written_xmps": written,
    }
    _write_json(args.output, report)
    print(
        f"Success! Validated {len(nums)}/{len(nums)} XMPs ({written} written, {backed} backed up). "
        f"Interpolated {len(interp_keys)} CRS keys; Exposure2012 range {report['exposure_range_ev']} EV. "
        f"Report: {args.output}"
    )


# -----------------------------
# Subcommand 4: analyze
# -----------------------------

def _list_exports(export_dir, start_num=None, end_num=None):
    files = []
    for ext in ("*.jpg", "*.jpeg", "*.JPG", "*.JPEG", "*.tif", "*.tiff", "*.png"):
        files.extend(glob.glob(os.path.join(export_dir, ext)))
    files = [f for f in files if not os.path.basename(f).startswith("._")]
    files = sorted(set(files), key=_frame_num)
    if start_num is not None:
        files = [f for f in files if _frame_num(f) >= start_num]
    if end_num is not None:
        files = [f for f in files if _frame_num(f) <= end_num]
    return files


def _detect_profile(path):
    from PIL import Image, ImageCms
    im = Image.open(path)
    icc = im.info.get("icc_profile")
    if not icc:
        return "sRGB"
    try:
        return ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(icc))).strip()
    except Exception:
        return "unknown"


def cmd_analyze(args):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from PIL import Image
    cv2, np, _, _ = _lazy_cv_stack()

    files = _list_exports(args.export_dir, args.start, args.end)
    N = len(files)
    if N < 4:
        raise RuntimeError(f"Too few exported images ({N}) in {args.export_dir}")
    W, H = Image.open(files[0]).size
    prof = _detect_profile(files[0])
    is_p3 = "p3" in prof.lower()
    p3_mat = np.array(P3_TO_709, dtype=np.float32)
    lut8 = _srgb_to_lin(np.arange(256, dtype=np.float32) / 255.0, np)

    TW, TH = 480, 320
    GX, GY = 12, 8
    nums = np.array([_frame_num(f) for f in files], dtype=int)
    top_mean = np.zeros(N, dtype=np.float64)
    rg_log2 = np.zeros(N, dtype=np.float64)
    bg_log2 = np.zeros(N, dtype=np.float64)
    tile_log2 = np.zeros((N, GY, GX), dtype=np.float64)
    oog_pct = np.zeros(N, dtype=np.float64)
    clip_pct = np.zeros(N, dtype=np.float64)

    def _thumb(path):
        bgr = cv2.imread(path, cv2.IMREAD_COLOR)
        if bgr is None:
            raise RuntimeError(f"Failed reading {path}")
        sm = cv2.resize(bgr, (TW, TH), interpolation=cv2.INTER_AREA)
        return lut8[cv2.cvtColor(sm, cv2.COLOR_BGR2RGB)]

    with ThreadPoolExecutor(max_workers=6) as ex:
        for i, lin in enumerate(ex.map(_thumb, files)):
            if is_p3:
                lin7 = lin @ p3_mat.T
                oog_pct[i] = float(np.mean(np.any((lin7 < -0.005) | (lin7 > 1.005), axis=2)) * 100.0)
                lu = np.clip(lin7, 0.0, 1.0)
            else:
                lu = lin
            lum = np.clip(0.2126 * lu[:, :, 0] + 0.7152 * lu[:, :, 1] + 0.0722 * lu[:, :, 2], 1e-4, 1.0)
            clip_pct[i] = float(np.mean(np.max(lu, axis=2) >= 0.992) * 100.0)
            h_cut = int(TH * args.top_ratio)
            top = lum[:h_cut, :]
            top_mean[i] = math.log2(float(np.mean(top)))
            cm = (top > 0.015) & (top < 0.85)
            if np.sum(cm) > 500:
                trgb = lu[:h_cut, :, :]
                rm = float(np.median(trgb[:, :, 0][cm]))
                gm = float(np.median(trgb[:, :, 1][cm]))
                bm = float(np.median(trgb[:, :, 2][cm]))
                rg_log2[i] = math.log2(max(rm, 1e-4) / max(gm, 1e-4))
                bg_log2[i] = math.log2(max(bm, 1e-4) / max(gm, 1e-4))
            th_s, tw_s = TH // GY, TW // GX
            grid = lum[: GY * th_s, : GX * tw_s].reshape(GY, th_s, GX, tw_s).mean(axis=(1, 3))
            tile_log2[i] = np.log2(np.maximum(grid, 1e-4))

    smooth_g = _robust_whittaker(top_mean, lam=args.global_lam, n_iter=6, delta=0.025)
    global_ev_corr = np.clip(smooth_g - top_mean, -args.max_global_ev, args.max_global_ev)
    global_ev_corr = np.where(np.abs(global_ev_corr) < 0.002, 0.0, global_ev_corr)

    local_ev_field = np.zeros_like(tile_log2)
    if not args.no_local:
        t_ag = tile_log2 + global_ev_corr[:, None, None]
        for gy in range(GY):
            for gx in range(GX):
                y = t_ag[:, gy, gx]
                for i in range(1, N - 1):
                    if y[i] < -8.0:
                        continue
                    nb_avg = 0.5 * (y[i - 1] + y[i + 1])
                    nb_diff = abs(y[i - 1] - y[i + 1])
                    spike = y[i] - nb_avg
                    if gy >= int(GY * args.top_ratio) and spike > 0.18 and nb_diff < 0.35:
                        local_ev_field[i, gy, gx] = float(np.clip(-(spike - 0.05), -1.2, 0.0))
                    elif gy < int(GY * args.top_ratio) and abs(spike) > 0.10 and nb_diff < 0.10:
                        local_ev_field[i, gy, gx] = float(np.clip(-spike * 0.65, -0.15, 0.15))

    rg_smooth = _robust_whittaker(rg_log2, lam=args.chroma_lam, n_iter=6, delta=0.015)
    bg_smooth = _robust_whittaker(bg_log2, lam=args.chroma_lam, n_iter=6, delta=0.015)
    rg_corr = np.where(np.abs(rg_smooth - rg_log2) < 0.003, 0.0, np.clip(rg_smooth - rg_log2, -0.05, 0.05))
    bg_corr = np.where(np.abs(bg_smooth - bg_log2) < 0.003, 0.0, np.clip(bg_smooth - bg_log2, -0.05, 0.05))

    d2_bef = float(np.sqrt(np.mean(np.diff(top_mean, 2) ** 2)))
    d2_aft = float(np.sqrt(np.mean(np.diff(top_mean + global_ev_corr, 2) ** 2)))
    db_drop = 20.0 * math.log10(max(d2_aft, 1e-9) / max(d2_bef, 1e-9))
    d2_rg_bef = float(np.sqrt(np.mean(np.diff(rg_log2, 2) ** 2)))
    d2_rg_aft = float(np.sqrt(np.mean(np.diff(rg_log2 + rg_corr, 2) ** 2)))
    d2_bg_bef = float(np.sqrt(np.mean(np.diff(bg_log2, 2) ** 2)))
    d2_bg_aft = float(np.sqrt(np.mean(np.diff(bg_log2 + bg_corr, 2) ** 2)))
    local_pct = float(np.mean(np.abs(local_ev_field) > 0.005) * 100.0)

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    np.savez(
        args.output,
        nums=nums, files=np.array(files), W=W, H=H, is_p3=is_p3, profile_desc=prof,
        top_mean_log2=top_mean, rg_log2=rg_log2, bg_log2=bg_log2,
        global_ev_corr=global_ev_corr, local_ev_field=local_ev_field,
        rg_corr=rg_corr, bg_corr=bg_corr,
    )

    plot_path = args.report_plot or (os.path.splitext(args.output)[0] + "_report.png")
    fig, axes = plt.subplots(4, 1, figsize=(13, 11), sharex=True)
    axes[0].plot(nums, top_mean, lw=0.9, alpha=0.7, label="Before Stage 2")
    axes[0].plot(nums, top_mean + global_ev_corr, lw=1.0, color="crimson", label="After Stage 2")
    axes[0].legend(); axes[0].set_ylabel("log2 Lum")
    axes[0].set_title(f"Stage 2 Deflicker (HF d2 RMS: {d2_bef:.4f} -> {d2_aft:.4f} EV, {db_drop:.1f} dB)")
    axes[1].plot(nums, global_ev_corr, lw=0.9, color="darkorange", label="Global EV corr")
    axes[1].axhline(0, color="gray", lw=0.5); axes[1].legend(); axes[1].set_ylabel("EV")
    axes[2].plot(nums, np.max(np.abs(local_ev_field), axis=(1, 2)), lw=0.9, color="purple", label=f"Max |local flash corr| ({local_pct:.2f}% active)")
    axes[2].legend(); axes[2].set_ylabel("EV")
    axes[3].plot(nums, rg_corr, lw=0.9, color="red", label="R/G corr (EV)")
    axes[3].plot(nums, bg_corr, lw=0.9, color="blue", label="B/G corr (EV)")
    axes[3].axhline(0, color="gray", lw=0.5); axes[3].legend(); axes[3].set_ylabel("EV"); axes[3].set_xlabel("Frame #")
    plt.tight_layout(); plt.savefig(plot_path, dpi=130); plt.close(fig)

    if args.summary_json:
        _write_json(args.summary_json, {
            "count": N, "size": [W, H], "profile": prof, "is_p3": is_p3,
            "out_of_rec709_pct": {"mean": round(float(np.mean(oog_pct)), 3), "max": round(float(np.max(oog_pct)), 3)},
            "clip_hi_pct": {"mean": round(float(np.mean(clip_pct)), 3), "max": round(float(np.max(clip_pct)), 3)},
            "global_d2_rms_ev": [round(d2_bef, 5), round(d2_aft, 5)],
            "global_reduction_pct": round((1 - d2_aft / max(d2_bef, 1e-9)) * 100.0, 1),
            "global_reduction_db": round(db_drop, 1),
            "chroma_rg_reduction_pct": round((1 - d2_rg_aft / max(d2_rg_bef, 1e-9)) * 100.0, 1),
            "chroma_bg_reduction_pct": round((1 - d2_bg_aft / max(d2_bg_bef, 1e-9)) * 100.0, 1),
            "local_active_pct": round(local_pct, 2),
            "plan_npz": os.path.abspath(args.output),
            "report_plot": os.path.abspath(plot_path),
        })
    print(
        f"Success! Analyzed {N} frames ({W}x{H}, {prof}). "
        f"HF d2 RMS: {d2_bef:.5f} -> {d2_aft:.5f} EV ({(1 - d2_aft/max(d2_bef,1e-9))*100:.1f}%, {db_drop:.1f} dB). "
        f"Local active={local_pct:.2f}%. Plan: {args.output}"
    )


# -----------------------------
# Subcommand 5: encode (OPTIMIZED: 65536 LUT + fused cv2.transform + compact yuv420p10le + sequential auto VT/x265)
# -----------------------------

def _has_videotoolbox():
    try:
        out = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, text=True)
        return "hevc_videotoolbox" in out
    except Exception:
        return False


def _probe_vt_support(w, h, fps, cbr=False):
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=black:s={w}x{h}:r={fps}:d=0.12",
        "-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-pix_fmt", "p010le",
        "-b:v", "75M" if cbr else "50M", *(["-constant_bit_rate", "1"] if cbr else []), "-frames:v", "2", "-f", "mp4", "/dev/null",
    ]
    return subprocess.call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0


def _compute_crop(W, H, aspect):
    if aspect == "original":
        tw = W - (W % 2)
        th = H - (H % 2)
    else:
        rw, rh = [int(x) for x in aspect.split(":")]
        tw = W - (W % 16)
        th = int(round(tw * rh / rw))
        th -= (th % 2)
        if th > H:
            th = H - (H % 2)
            tw = int(round(th * rw / rh))
            tw -= (tw % 2)
    return (H - th) // 2, (H - th) // 2 + th, (W - tw) // 2, (W - tw) // 2 + tw, tw, th


DELIVERY_MBPS = {"8K": 300, "4K": 75, "FHD": 20}
DEFAULT_TARGETS = ",".join(DELIVERY_MBPS)
FOUR_K_RANGE = (65, 80)


def _video_rate(stream):
    label = _delivery_label(stream["width"],stream["height"])
    raw = stream.get("bit_rate")
    actual = int(raw)/1e6 if raw and str(raw).isdigit() else None
    return {
        "delivery_label": label,
        "default_target_mbps": DELIVERY_MBPS.get(label),
        "avg_mbps": round(actual, 3) if actual is not None else None,
        "within_4k_range": (actual is not None and FOUR_K_RANGE[0] <= actual <= FOUR_K_RANGE[1])
                           if label=="4K" else None,
    }


def _parse_spec_target(spec, src_w, src_h, aspect):
    # A bare label uses the project preset. Explicit rates and CRF remain supported.
    res_tok, _, rate_tok = spec.partition(":")
    rt = res_tok.lower()
    if rt in ("native", "src", "full"):
        tw, th = src_w, src_h
    elif "x" in rt:
        tw, th = [int(v) for v in rt.split("x", 1)]
    else:
        long_map = {"8k":7680, "6k":6000, "4k":3840, "2k":2560, "1080p":1920, "fhd":1920}
        if rt not in long_map:
            raise ValueError(f"Unknown resolution token: {rt}")
        rw,rh = (src_w,src_h) if aspect=="original" else map(int,aspect.split(":"))
        edge = long_map[rt]
        tw = 2*round(edge*rw/(2*max(rw,rh)))
        th = 2*round(edge*rh/(2*max(rw,rh)))
    tw -= tw % 2
    th -= th % 2
    if not rate_tok:
        label = _delivery_label(tw,th)
        if label not in DELIVERY_MBPS:
            raise ValueError(f"Specify an explicit bitrate for {res_tok}")
        rate_tok = f"{DELIVERY_MBPS[label]}M"
    is_crf = rate_tok.lower().startswith("crf")
    rate_val = rate_tok[3:] if is_crf else rate_tok
    return tw, th, is_crf, rate_val


def _delivery_label(w,h):
    labels = {7680:"8K",6000:"6K",3840:"4K",2560:"2K",1920:"FHD"}
    return labels.get(max(w,h),f"{w}x{h}")


def _build_encoder_args(encoder, is_crf, rate_val, preset, fps, w, h):
    if encoder == "videotoolbox":
        args = ["-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-pix_fmt", "p010le", "-tag:v", "hvc1"]
        if is_crf:
            # Map CRF (14..24) loosely to VideoToolbox q:v (85..55)
            q = max(40, min(95, int(round(105 - float(rate_val) * 2.2))))
            args += ["-q:v", str(q)]
        else:
            args += ["-b:v", rate_val]
            if (_delivery_label(w,h) == "4K" and rate_val == "75M"
                    and _probe_vt_support(w,h,fps,cbr=True)):
                args += ["-constant_bit_rate", "1"]
        return args
    # libx265 Main 10 software master
    xparams = "aq-mode=2:aq-strength=0.9:deblock=-1,-1:strong-intra-smoothing=0"
    args = ["-c:v", "libx265", "-preset", preset, "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1", "-x265-params", xparams]
    if is_crf:
        args += ["-crf", rate_val]
    else:
        args += ["-b:v", rate_val]
    return args


def _build_luts(np):
    lut8_lin = _srgb_to_lin(np.arange(256, dtype=np.float32) / 255.0, np)
    # 65536-entry linear [0..1] -> sRGB [0..1] float32 LUT (eliminates ~118M pow()/frame!)
    x = np.linspace(0.0, 1.0, 65536, dtype=np.float32)
    lut16_srgb = _lin_to_srgb(x, np)
    return lut8_lin, lut16_srgb


def _frame_to_yuv420p10le(path, is_p3, g_ev, l_field, rg_ev, bg_ev, crop, lut8_lin, lut16_srgb, p3_mat, use_local, warp=None, fast=None):
    cv2, np, _, _ = _lazy_cv_stack()
    y0, y1, x0, x1 = crop
    bgr = cv2.imread(path, cv2.IMREAD_COLOR)
    if bgr is None:
        raise RuntimeError(f"Failed reading {path}")
    if warp is not None:
        bgr = cv2.warpPerspective(bgr, warp @ np.array([[1,0,x0],[0,1,y0],[0,0,1.]]),
            (x1-x0,y1-y0), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP)
    else:
        bgr = bgr[y0:y1, x0:x1]
    if fast is not None:
        import ctypes
        bgr = np.ascontiguousarray(bgr)
        h,w = bgr.shape[:2]
        gain = np.exp2([g_ev+rg_ev,g_ev,g_ev+bg_ev]).astype('f')
        mat = np.ascontiguousarray(gain[:,None]*p3_mat if is_p3 else np.diag(gain),dtype='f')
        local = None
        if use_local and np.max(np.abs(l_field)) > .004:
            local = np.exp2(cv2.resize(l_field.astype('f'),(w,h),interpolation=cv2.INTER_CUBIC))
        out = np.empty(w*h*3//2,dtype='<u2')
        def ptr(a):
            return None if a is None else ctypes.c_void_p(a.ctypes.data)
        assert lut8_lin.dtype == lut16_srgb.dtype == np.float32
        fast(ptr(bgr),ptr(out),w,h,ptr(lut8_lin),ptr(lut16_srgb),ptr(mat),ptr(local),int(gain.max()>1.001))
        return memoryview(out).cast('B')
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    lin = lut8_lin[rgb]

    g_glob = float(2.0 ** g_ev)
    ch_gain = np.array([float(2.0 ** rg_ev) * g_glob, g_glob, float(2.0 ** bg_ev) * g_glob], dtype=np.float32)
    if is_p3:
        # Single fused 3x3 C++ SIMD cv2.transform (replaces two 470MB NumPy allocations!)
        m_fused = (ch_gain[:, None] * p3_mat).astype(np.float32)
        out = cv2.transform(lin, m_fused)
    else:
        out = lin * ch_gain

    if g_glob > 1.001 or ch_gain[0] > 1.001 or ch_gain[2] > 1.001:
        hi = out > 0.90
        if np.any(hi):
            excess = out[hi] - 0.90
            out[hi] = 0.90 + 0.10 * (excess / (excess + 0.10))

    if use_local and np.max(np.abs(l_field)) > 0.004:
        H, W = out.shape[:2]
        ev_map = cv2.resize(l_field.astype(np.float32), (W, H), interpolation=cv2.INTER_CUBIC)
        out *= np.exp2(ev_map)[:, :, None]

    # O(1) 65536-entry LUT instead of pow(1/2.4)!
    idx = np.clip(out * 65535.0, 0.0, 65535.0).astype(np.int32)
    srgb = lut16_srgb[idx]  # float32 in [0, 1]

    # Direct BT.709 TV-range 10-bit (Y: 64..940, U/V: 64..960, center 512) -> 3 bytes/px!
    # Cuts pipe throughput in half vs rgb48le (235.9 -> 118.0 MB/frame at 7680x5120)!
    r, g, b = srgb[:, :, 0], srgb[:, :, 1], srgb[:, :, 2]
    y_f = 0.2126 * r + 0.7152 * g + 0.0722 * b
    u_f = -0.1145721061 * r - 0.3854278939 * g + 0.5 * b
    v_f = 0.5 * r - 0.4541529083 * g - 0.0458470917 * b

    H, W = y_f.shape
    u_ds = cv2.resize(u_f, (W // 2, H // 2), interpolation=cv2.INTER_AREA)
    v_ds = cv2.resize(v_f, (W // 2, H // 2), interpolation=cv2.INTER_AREA)

    y10 = np.clip(y_f * 876.0 + 64.5, 64.0, 940.0).astype("<u2")
    u10 = np.clip(u_ds * 896.0 + 512.5, 64.0, 960.0).astype("<u2")
    v10 = np.clip(v_ds * 896.0 + 512.5, 64.0, 960.0).astype("<u2")
    return y10.tobytes() + u10.tobytes() + v10.tobytes()


def cmd_encode(args):
    import time
    cv2, np, _, _ = _lazy_cv_stack()
    plan = np.load(args.plan, allow_pickle=False)
    files = [str(x) for x in plan["files"]]
    if args.limit > 0:
        files = files[: args.limit]
    N = len(files)
    W, H = int(plan["W"]), int(plan["H"])
    is_p3 = bool(plan["is_p3"])

    y0, y1, x0, x1, tw0, th0 = _compute_crop(W, H, args.aspect)
    crop = (y0, y1, x0, x1)
    targets = [_parse_spec_target(s.strip(), tw0, th0, args.aspect) for s in args.targets.split(",") if s.strip()]
    # Sort largest first -> encode primary once via Python pipe, derive smaller ones directly via FFmpeg!
    targets.sort(key=lambda t: t[0] * t[1], reverse=True)
    os.makedirs(args.output_dir, exist_ok=True)
    out_paths = []
    for tw, th, is_crf, rval in targets:
        label = _delivery_label(tw,th)
        path = os.path.join(args.output_dir, f"{args.prefix}_{label}.mp4")
        if path in out_paths:
            raise ValueError(f"Duplicate delivery label {label}. Use separate prefixes.")
        if os.path.exists(path):
            raise FileExistsError(f"{path} exists. Choose a new --prefix to retain earlier renders.")
        out_paths.append(path)

    # Resolve primary encoder (test VT support at primary resolution!)
    primary_w, primary_h, primary_crf, primary_rate = targets[0]
    if args.encoder == "auto":
        if _has_videotoolbox() and _probe_vt_support(primary_w, primary_h, args.fps):
            enc_primary = "videotoolbox"
        else:
            enc_primary = "libx265"
    else:
        enc_primary = args.encoder

    warps = [None]*N
    motion = None
    if args.tripod:
        os.makedirs(os.path.dirname(os.path.abspath(args.output)),exist_ok=True)
        import tripod
        band = tuple(map(float,args.tripod.split(',')))
        data = tripod.scan(files,band,args.output+'.matches.json')
        if (W,H) != (data['width'],data['height']):
            raise ValueError("Source dimensions changed")
        selected,scores = tripod.choose(data)
        warps,motion = tripod.solve(data,args.motion_params or selected)
        motion["held_out_p95_px"] = scores
        np.save(args.output+'.warps.npy',warps)
        print(motion,flush=True)
    fast = None
    if args.fast_colour:
        import ctypes
        fast = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)),'fast_colour.dylib')).convert
        fast.restype = None
        cv2.setNumThreads(2)
    # Primary FFmpeg command (receives compact yuv420p10le directly!)
    enc_args = _build_encoder_args(enc_primary, primary_crf, primary_rate, args.preset, args.fps, primary_w, primary_h)
    vf_args = ["-vf", f"scale={primary_w}:{primary_h}:flags=lanczos,setsar=1"] if (primary_w != tw0 or primary_h != th0) else []
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
        "-f", "rawvideo", "-pix_fmt", "yuv420p10le", "-s", f"{tw0}x{th0}", "-r", str(args.fps),
        "-color_primaries", "bt709", "-color_trc", "iec61966-2-1", "-colorspace", "bt709", "-color_range", "tv",
        "-i", "-",
        *vf_args,
        *enc_args,
        "-color_primaries", "bt709", "-color_trc", "iec61966-2-1", "-colorspace", "bt709", "-color_range", "tv",
        "-movflags", "+faststart",
        out_paths[0],
    ]

    lut8_lin, lut16_srgb = _build_luts(np)
    p3_mat = np.array(P3_TO_709, dtype=np.float32)
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    tasks = [
        (files[i], is_p3, float(plan["global_ev_corr"][i]), plan["local_ev_field"][i],
         float(plan["rg_corr"][i]), float(plan["bg_corr"][i]), crop, lut8_lin, lut16_srgb, p3_mat, not args.no_local, warps[i], fast)
        for i in range(N)
    ]
    with ThreadPoolExecutor(max_workers=2) as ex:
        for i, buf in enumerate(ex.map(lambda t: _frame_to_yuv420p10le(*t), tasks)):
            proc.stdin.write(buf)
            if (i + 1) % 25 == 0 or (i + 1) == N:
                el = time.time() - t0
                print(f"  [primary {enc_primary}] {i+1}/{N} frames | {el:.1f}s | {(i+1)/max(el,1e-6):.2f} fps", flush=True)
    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"Primary encode failed rc={rc}")
    primary_sec = time.time() - t0

    # Derive smaller targets sequentially from primary master (eliminates dual-encoder CPU contention!)
    derived_info = []
    for k in range(1, len(targets)):
        tw, th, is_crf, rval = targets[k]
        if args.encoder == "auto":
            enc_k = "videotoolbox" if (_has_videotoolbox() and _probe_vt_support(tw, th, args.fps)) else "libx265"
        else:
            enc_k = args.encoder
        eargs = _build_encoder_args(enc_k, is_crf, rval, args.preset, args.fps, tw, th)
        tk0 = time.time()
        dcmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-i", out_paths[0],
            "-vf", f"scale={tw}:{th}:flags=lanczos,setsar=1",
            *eargs,
            "-color_primaries", "bt709", "-color_trc", "iec61966-2-1", "-colorspace", "bt709", "-color_range", "tv",
            "-movflags", "+faststart",
            out_paths[k],
        ]
        subprocess.check_call(dcmd)
        derived_info.append({"path": out_paths[k], "encoder": enc_k, "elapsed_sec": round(time.time() - tk0, 2)})

    rates = []
    for path, (_, _, crf, rate) in zip(out_paths, targets):
        probe = subprocess.check_output(["ffprobe","-v","error","-select_streams","v:0",
            "-show_entries","stream=width,height,bit_rate","-of","json",path],text=True)
        measured = _video_rate(json.loads(probe)["streams"][0])
        rates.append({"path":path, "requested": "crf"+rate if crf else rate, **measured})
        if measured["within_4k_range"] is False:
            print(f"WARNING: {path} outside 65–80 Mbps video range: {measured['avg_mbps']}",file=sys.stderr)
    summary = {
        "rates":rates,
        "frames": N, "tripod": motion, "fast_colour": args.fast_colour,
        "crop": {"src": [W, H], "used": [tw0, th0], "offset_xy": [x0, y0], "aspect": args.aspect},
        "primary": {"path": out_paths[0], "encoder": enc_primary, "elapsed_sec": round(primary_sec, 2),
                    "fps": round(N / max(primary_sec, 1e-6), 3)},
        "derived": derived_info,
        "total_sec": round(time.time() - t0, 2),
    }
    _write_json(args.output, summary)
    print(f"Success! Encoded {len(out_paths)} file(s) in {summary['total_sec']:.1f}s (primary: {enc_primary}). Report: {args.output}")


# -----------------------------
# Subcommand 6: add-music
# -----------------------------

DEFAULT_LOGO_PATH = os.path.expanduser("~/.config/raw-timelapse-pipeline/logo.png")


def _resolve_logo(logo_arg=""):
    candidates = [logo_arg, os.environ.get("RAW_TIMELAPSE_LOGO", ""), DEFAULT_LOGO_PATH]
    for path in candidates:
        if path:
            exp = os.path.expanduser(path)
            if os.path.isfile(exp):
                return exp
    raise RuntimeError(
        "No logo image found for music outro. Pass --logo /path/to/logo.png, "
        "set RAW_TIMELAPSE_LOGO, or save one at ~/.config/raw-timelapse-pipeline/logo.png "
        "(use --no-logo to opt out explicitly)."
    )


def _render_logo_canvas(logo_path, width, height, width_ratio, out_path):
    from PIL import Image
    _, np, _, _ = _lazy_cv_stack()

    if not (0.05 <= width_ratio <= 0.95):
        raise ValueError(f"--logo-width-ratio must be in [0.05, 0.95], got {width_ratio}")
    im = Image.open(logo_path).convert("RGBA")
    arr = np.array(im)
    alpha = arr[:, :, 3]
    if int(alpha.min()) < 250:
        mask = alpha > 16
    else:
        mask = arr[:, :, :3].max(axis=2) > 20
        # Treat dark background luminance as transparency for RGB logos on black
        lum = arr[:, :, :3].max(axis=2)
        arr[:, :, 3] = lum
        im = Image.fromarray(arr, mode="RGBA")
    ys, xs = np.where(mask)
    if len(xs) == 0:
        raise RuntimeError(f"Logo image appears blank: {logo_path}")
    crop = im.crop((int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1))
    target_w = max(2, int(round(width * width_ratio)))
    target_h = max(2, int(round(crop.height * (target_w / crop.width))))
    if target_h > height:
        target_h = height
        target_w = max(2, int(round(crop.width * (target_h / crop.height))))
    resized = crop.resize((target_w, target_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (width, height), (0, 0, 0))
    px = (width - target_w) // 2
    py = (height - target_h) // 2
    canvas.paste(resized, (px, py), resized)
    canvas.save(out_path, format="PNG")
    return {"logo_w": target_w, "logo_h": target_h, "x": px, "y": py}


def _measure_loudness(audio_path, start_s, dur_s):
    af = f"atrim=start={start_s:.6f}:duration={dur_s:.6f},asetpts=PTS-STARTPTS,loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json"
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", audio_path, "-vn", "-af", af, "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", proc.stderr, re.S)
    if not m:
        raise RuntimeError("Could not parse loudnorm measurement JSON from ffmpeg output.")
    data = json.loads(m.group(0))
    return float(data["input_i"]), float(data["input_tp"])


def cmd_add_music(args):
    if not os.path.isfile(args.video):
        raise RuntimeError(f"Missing video: {args.video}")
    if not os.path.isfile(args.audio):
        raise RuntimeError(f"Missing audio: {args.audio}")

    raw_probe = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,nb_frames,duration,color_space,color_primaries,color_transfer,color_range",
        "-show_entries", "format=duration",
        "-of", "json", args.video,
    ], text=True)
    meta = json.loads(raw_probe)
    st = meta["streams"][0]
    w, h = int(st["width"]), int(st["height"])
    fps_num, fps_den = [float(v) for v in st["r_frame_rate"].split("/")]
    fps = fps_num / fps_den
    vid_dur = float(meta["format"].get("duration", st.get("duration", 0.0)))
    nb_frames = int(st.get("nb_frames") or round(vid_dur * fps))
    vid_dur = nb_frames / fps

    use_logo = not args.no_logo
    logo_path = _resolve_logo(args.logo) if use_logo else None
    outro_frames = int(round(args.outro_sec * fps)) if use_logo else 0
    outro_dur = outro_frames / fps
    total_dur = (nb_frames + outro_frames) / fps

    # Auto delivery bitrate from long edge (v0.2.0 presets)
    label = _delivery_label(w, h)
    bitrate = args.bitrate or (f"{DELIVERY_MBPS[label]}M" if label in DELIVERY_MBPS else "75M")

    # Measure loudness on main video body so climax stays consistent & unclipped
    if args.gain_db is not None:
        gain_db = float(args.gain_db)
        meas_i = meas_tp = None
    else:
        meas_i, meas_tp = _measure_loudness(args.audio, args.audio_start, vid_dur)
        gain_db = min(args.target_lufs - meas_i, -1.0 - meas_tp)

    af_in = min(args.audio_fade_in, total_dur * 0.4)
    af_out = min(args.audio_fade_out, max(0.0, total_dur - af_in))
    af_out_st = max(0.0, total_dur - af_out)
    audio_chain = (
        f"atrim=start={args.audio_start:.6f}:duration={total_dur:.6f},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d={af_in:.6f}:curve=qsin,"
        f"afade=t=out:st={af_out_st:.6f}:d={af_out:.6f}:curve=qsin,"
        f"volume={gain_db:.2f}dB,aresample=48000"
    )

    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)
    logo_info = None

    if not use_logo:
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", args.video, "-i", args.audio,
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy",
            "-af", audio_chain,
            "-c:a", "aac", "-b:a", args.audio_bitrate, "-ar", "48000", "-ac", "2",
            "-t", f"{total_dur:.6f}", "-movflags", "+faststart",
            args.output,
        ]
        subprocess.check_call(cmd)
        enc_used = "copy"
    else:
        with tempfile.TemporaryDirectory(prefix="rtl_outro_") as tmpdir:
            canvas_png = os.path.join(tmpdir, "logo_canvas.png")
            logo_info = _render_logo_canvas(logo_path, w, h, args.logo_width_ratio, canvas_png)
            vf_fade = min(args.video_fade_out, vid_dur * 0.25)
            vf_st = max(0.0, vid_dur - vf_fade)
            breath = min(0.08, outro_dur * 0.05)
            li_d = min(0.36, outro_dur * 0.25)
            lo_d = min(0.48, outro_dur * 0.30)
            lo_st = max(breath + li_d, outro_dur - lo_d)
            fc = (
                f"[0:v]fade=t=out:st={vf_st:.6f}:d={vf_fade:.6f}:color=black,setsar=1,format=yuv420p10le[main];"
                f"[1:v]scale=out_color_matrix=bt709:out_range=tv,format=yuv420p10le,"
                f"fade=t=in:st={breath:.6f}:d={li_d:.6f}:color=black,"
                f"fade=t=out:st={lo_st:.6f}:d={lo_d:.6f}:color=black,setsar=1[outro];"
                f"[main][outro]concat=n=2:v=1:a=0,format=yuv420p10le[vout];"
                f"[2:a]{audio_chain}[aout]"
            )
            common_in = [
                "-i", args.video,
                "-loop", "1", "-framerate", st["r_frame_rate"], "-t", f"{outro_dur:.6f}", "-i", canvas_png,
                "-i", args.audio,
            ]
            color_flags = [
                "-pix_fmt", "yuv420p10le",
                "-color_primaries", "bt709", "-color_trc", "iec61966-2-1",
                "-colorspace", "bt709", "-color_range", "tv",
                "-tag:v", "hvc1",
            ]
            if args.encoder == "videotoolbox":
                subprocess.check_call([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *common_in,
                    "-filter_complex", fc,
                    "-map", "[vout]", "-map", "[aout]",
                    "-c:v", "hevc_videotoolbox", "-profile:v", "main10", "-b:v", bitrate,
                    *color_flags,
                    "-c:a", "aac", "-b:a", args.audio_bitrate, "-ar", "48000", "-ac", "2",
                    "-t", f"{total_dur:.6f}", "-movflags", "+faststart",
                    args.output,
                ])
                enc_used = "hevc_videotoolbox"
            else:
                stats_file = os.path.join(tmpdir, "x265_2pass.log")
                x265_common = "log-level=error:colorprim=bt709:transfer=iec61966-2-1:colormatrix=bt709:range=limited"
                subprocess.check_call([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *common_in,
                    "-filter_complex",
                    fc.replace(f";[2:a]{audio_chain}[aout]", ""),
                    "-map", "[vout]", "-an",
                    "-c:v", "libx265", "-profile:v", "main10", "-preset", args.preset, "-b:v", bitrate,
                    "-x265-params", f"pass=1:stats={stats_file}:{x265_common}",
                    "-pix_fmt", "yuv420p10le", "-t", f"{total_dur:.6f}",
                    "-f", "null", "-",
                ])
                subprocess.check_call([
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    *common_in,
                    "-filter_complex", fc,
                    "-map", "[vout]", "-map", "[aout]",
                    "-c:v", "libx265", "-profile:v", "main10", "-preset", args.preset, "-b:v", bitrate,
                    "-x265-params", f"pass=2:stats={stats_file}:{x265_common}",
                    *color_flags,
                    "-c:a", "aac", "-b:a", args.audio_bitrate, "-ar", "48000", "-ac", "2",
                    "-t", f"{total_dur:.6f}", "-movflags", "+faststart",
                    args.output,
                ])
                enc_used = "libx265-2pass"

    report = {
        "output": os.path.abspath(args.output),
        "source_video": os.path.abspath(args.video),
        "audio": os.path.abspath(args.audio),
        "audio_start_s": round(args.audio_start, 3),
        "video_dur_s": round(vid_dur, 3),
        "outro_dur_s": round(outro_dur, 3),
        "total_dur_s": round(total_dur, 3),
        "resolution": f"{w}x{h}",
        "encoder": enc_used,
        "target_bitrate": bitrate,
        "logo": os.path.abspath(logo_path) if logo_path else None,
        "logo_width_ratio": args.logo_width_ratio if use_logo else None,
        "logo_placement": logo_info,
        "audio_measured_i_lufs": meas_i,
        "audio_measured_tp_dbtp": meas_tp,
        "audio_gain_db": round(gain_db, 2),
    }
    if args.report:
        _write_json(args.report, report)
    print(
        f"Success! Music+{'logo' if use_logo else 'no-logo'} video written: {args.output} "
        f"({w}x{h}, {total_dur:.2f}s, {enc_used} {bitrate}, gain {gain_db:+.2f} dB)."
    )


# -----------------------------
# Subcommand 7: verify
# -----------------------------

def cmd_verify(args):
    from PIL import Image
    _, np, _, _ = _lazy_cv_stack()

    results = []
    for path in args.videos:
        if not os.path.exists(path):
            raise RuntimeError(f"Missing video: {path}")
        raw = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,codec_tag_string,profile,level,width,height,pix_fmt,r_frame_rate,nb_frames,duration,bit_rate,color_space,color_primaries,color_transfer,color_range",
            "-show_entries", "format=size,bit_rate,duration",
            "-of", "json", path,
        ], text=True)
        meta = json.loads(raw)
        stream = meta["streams"][0]
        fmt = meta["format"]
        dur = float(fmt.get("duration", stream.get("duration", 0.0)))
        results.append({
            "path": os.path.abspath(path),
            "size_mb": round(int(fmt["size"]) / (1024 * 1024), 2),
            "codec": stream.get("codec_name"),
            "tag": stream.get("codec_tag_string"),
            "profile": stream.get("profile"),
            "level": stream.get("level"),
            "resolution": f"{stream.get('width')}x{stream.get('height')}",
            "pix_fmt": stream.get("pix_fmt"),
            "fps": stream.get("r_frame_rate"),
            "nb_frames": int(stream.get("nb_frames", 0)),
            "duration_s": round(dur, 3),
            **_video_rate(stream),
            "container_mbps": round(int(fmt.get("bit_rate", 0)) / 1e6, 3),
            "color": {
                "space": stream.get("color_space"),
                "primaries": stream.get("color_primaries"),
                "transfer": stream.get("color_transfer"),
                "range": stream.get("color_range"),
            },
        })

    # Fast -ss seek contact sheet on first video
    sheet_path = args.sheet or (os.path.splitext(args.output)[0] + "_sheet.jpg")
    v0 = args.videos[0]
    dur0 = results[0]["duration_s"]
    tmp_imgs = []
    for tag, t in (("0", 0.0), ("mid", max(0.0, dur0 * 0.5)), ("end", max(0.0, dur0 - 0.12))):
        tp = sheet_path + f".{tag}.jpg"
        subprocess.check_call([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{t:.3f}", "-i", v0, "-frames:v", "1", "-vf", "scale=960:-1", tp
        ])
        tmp_imgs.append(tp)
    ims = [Image.open(p) for p in tmp_imgs]
    sheet = Image.new("RGB", (960 * len(ims), ims[0].height))
    for i, im in enumerate(ims):
        sheet.paste(im, (i * 960, 0))
    sheet.save(sheet_path, quality=90)
    for p in tmp_imgs:
        os.remove(p)

    # Decoded flicker metric on smallest video (fast!)
    sm_vid = min(results, key=lambda r: r["size_mb"])["path"]
    w, h = 240, 160
    raw_rgb = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", sm_vid,
        "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"
    ])
    arr = np.frombuffer(raw_rgb, dtype=np.uint8).reshape(-1, h, w, 3)
    lin = _srgb_to_lin(arr.astype(np.float32) / 255.0, np)
    lum = np.clip(0.2126 * lin[:, :, :, 0] + 0.7152 * lin[:, :, :, 1] + 0.0722 * lin[:, :, :, 2], 1e-4, 1.0)
    top_m = np.log2(lum[:, : int(h * 0.73), :].mean(axis=(1, 2)))
    d2_rms = float(np.sqrt(np.mean(np.diff(top_m, 2) ** 2)))
    d1_rms = float(np.sqrt(np.mean(np.diff(top_m) ** 2)))

    report = {
        "videos": results,
        "decoded_check_video": os.path.basename(sm_vid),
        "decoded_frames": int(arr.shape[0]),
        "decoded_hf_d2_rms_ev": round(d2_rms, 5),
        "decoded_d1_rms_ev": round(d1_rms, 5),
        "contact_sheet": os.path.abspath(sheet_path),
    }
    _write_json(args.output, report)
    outside = [r["path"] for r in results if r["within_4k_range"] is False]
    if outside:
        message = "4K video average outside 65–80 Mbps or unavailable: " + ", ".join(outside)
        if args.require_delivery_rates:
            raise ValueError(message)
        print("WARNING: "+message,file=sys.stderr)
    print(f"Success! Verified {len(results)} video(s); decoded {arr.shape[0]} frames, HF d2 RMS={d2_rms:.5f} EV. Report: {args.output}")


# -----------------------------
# Argument Parser
# -----------------------------

def main():
    ap = argparse.ArgumentParser(description="Optimized RAW / Lightroom Classic time-lapse pipeline CLI.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect interval shooting segments and exposure jumps from EXIF.")
    p_det.add_argument("--input-dir", required=True)
    p_det.add_argument("--output", required=True)
    p_det.set_defaults(func=cmd_detect)

    p_diag = sub.add_parser("diagnose", help="Measure true linear preview luminance & flag flicker/flashes.")
    p_diag.add_argument("--input-dir", required=True)
    p_diag.add_argument("--start", type=int, default=None)
    p_diag.add_argument("--end", type=int, default=None)
    p_diag.add_argument("--top-ratio", type=float, default=0.73)
    p_diag.add_argument("--stats-npz", default="")
    p_diag.add_argument("--plot", default="")
    p_diag.add_argument("--contact-sheet", default="")
    p_diag.add_argument("--output", required=True)
    p_diag.set_defaults(func=cmd_diagnose)

    p_inj = sub.add_parser("inject-xmp", help="Interpolate keyframe XMPs (Mired PCHIP) & inject measured pre-deflicker.")
    p_inj.add_argument("--input-dir", required=True)
    p_inj.add_argument("--backup-dir", required=True)
    p_inj.add_argument("--start", type=int, default=None)
    p_inj.add_argument("--end", type=int, default=None)
    p_inj.add_argument("--rating", type=int, default=5)
    p_inj.add_argument("--keyframes", default="")
    p_inj.add_argument("--base-frame", type=int, default=None)
    p_inj.add_argument("--stats-npz", default="")
    p_inj.add_argument("--exposure-mode", choices=["measured", "hybrid", "none"], default="measured")
    p_inj.add_argument("--hf-lam", type=float, default=6.0)
    p_inj.add_argument("--max-hf-ev", type=float, default=0.09)
    p_inj.add_argument("--overwrite-keyframes", action="store_true")
    p_inj.add_argument("--output", required=True)
    p_inj.set_defaults(func=cmd_inject_xmp)

    p_ana = sub.add_parser("analyze", help="Analyze exported sequence for global/local deflicker & chroma smoothing.")
    p_ana.add_argument("--export-dir", required=True)
    p_ana.add_argument("--start", type=int, default=None)
    p_ana.add_argument("--end", type=int, default=None)
    p_ana.add_argument("--top-ratio", type=float, default=0.73)
    p_ana.add_argument("--global-lam", type=float, default=14.0)
    p_ana.add_argument("--max-global-ev", type=float, default=0.14)
    p_ana.add_argument("--chroma-lam", type=float, default=12.0)
    p_ana.add_argument("--no-local", action="store_true")
    p_ana.add_argument("--report-plot", default="")
    p_ana.add_argument("--summary-json", default="")
    p_ana.add_argument("--output", required=True, help="Output stage2_plan.npz path")
    p_ana.set_defaults(func=cmd_analyze)

    p_enc = sub.add_parser("encode", help="Encode 10-bit H.265 MP4s via LUT + compact yuv420p10le pipe.")
    p_enc.add_argument("--plan", required=True)
    p_enc.add_argument("--output-dir", required=True)
    p_enc.add_argument("--prefix", default="timelapse")
    p_enc.add_argument("--targets", default=DEFAULT_TARGETS,
                       help="Default 8K,4K,FHD (300,75,20 Mbps). Subsets and overrides such as 4K,FHD or 6k:crf17 work.")
    p_enc.add_argument("--aspect", default="original", help='e.g. "3:2", "16:9", or "original"')
    p_enc.add_argument("--fps", type=int, default=25)
    p_enc.add_argument("--encoder", choices=["auto", "videotoolbox", "libx265"], default="auto")
    p_enc.add_argument("--preset", default="fast")
    p_enc.add_argument("--no-local", action="store_true")
    p_enc.add_argument("--limit", type=int, default=0)
    p_enc.add_argument("--output", required=True)
    p_enc.add_argument("--tripod",help="Static horizontal band, e.g. 0.39,0.53")
    p_enc.add_argument("--motion-params",type=int,choices=[2,4,5],help="Override automatic model selection")
    p_enc.add_argument("--fast-colour",action="store_true")
    p_enc.set_defaults(func=cmd_encode)

    p_mus = sub.add_parser("add-music", help="Add music + black-background centered logo outro (0.30x width) at delivery bitrates.")
    p_mus.add_argument("--video", required=True)
    p_mus.add_argument("--audio", required=True)
    p_mus.add_argument("--audio-start", type=float, default=0.0)
    p_mus.add_argument("--logo", default="", help="Logo image path (defaults to $RAW_TIMELAPSE_LOGO or ~/.config/raw-timelapse-pipeline/logo.png)")
    p_mus.add_argument("--no-logo", action="store_true", help="Explicitly skip the black-background logo outro")
    p_mus.add_argument("--logo-width-ratio", type=float, default=0.30)
    p_mus.add_argument("--outro-sec", type=float, default=2.48)
    p_mus.add_argument("--video-fade-out", type=float, default=0.56)
    p_mus.add_argument("--audio-fade-in", type=float, default=0.25)
    p_mus.add_argument("--audio-fade-out", type=float, default=2.28)
    p_mus.add_argument("--target-lufs", type=float, default=-14.0)
    p_mus.add_argument("--gain-db", type=float, default=None)
    p_mus.add_argument("--audio-bitrate", default="256k")
    p_mus.add_argument("--bitrate", default="", help="Override auto delivery bitrate (8K=300M, 4K=75M, FHD=20M)")
    p_mus.add_argument("--encoder", choices=["x265-2pass", "videotoolbox"], default="x265-2pass")
    p_mus.add_argument("--preset", default="fast")
    p_mus.add_argument("--report", default="")
    p_mus.add_argument("--output", required=True, help="Output music MP4 path")
    p_mus.set_defaults(func=cmd_add_music)

    p_ver = sub.add_parser("verify", help="Verify final MP4 metadata, fast contact sheet & decoded smoothness.")
    p_ver.add_argument("--videos", nargs="+", required=True)
    p_ver.add_argument("--sheet", default="")
    p_ver.add_argument("--output", required=True)
    p_ver.add_argument("--require-delivery-rates", action="store_true",
                       help="Fail verification if a 4K video stream is outside 65–80 Mbps.")
    p_ver.set_defaults(func=cmd_verify)

    args = ap.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
