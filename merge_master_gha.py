#!/usr/bin/env python3
"""Stage 2 Organic YouTube-Standard Re-Encode + Pink Room-Tone + CapCut/InShot Signature Cleaning + Edge QC."""
import argparse, json, re, shutil, struct, subprocess, tempfile, time, zipfile
from pathlib import Path

FORBIDDEN_CONTAINER_SIGS = (b"lavf", b"lavc", b"x264", b"ffmpeg")
FORBIDDEN_MDAT_RE = re.compile(rb"(?:Lavf\d|Lavc\d|x264\s*-\s*core|FFmpeg)")


def _iter_mp4_boxes(fh, file_size: int):
    """Yield (fourcc, start_offset, end_offset) for every top-level MP4 box."""
    pos = 0
    while pos + 8 <= file_size:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, fourcc = struct.unpack(">I4s", hdr)
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
        elif size == 0:
            size = file_size - pos
        if size < 8:
            break
        end = min(file_size, pos + size)
        yield fourcc, pos, end
        pos = end


def _count_h264_sei_nals(mp4_path: Path) -> int:
    """Count H.264 SEI NAL units (type 6) across the entire video bitstream."""
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-i", str(mp4_path),
            "-map", "0:v:0", "-c:v", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "h264", "-",
        ],
        stdout=subprocess.PIPE,
    )
    sei_count = 0
    tail = b""
    assert proc.stdout is not None
    while True:
        chunk = proc.stdout.read(4 * 1024 * 1024)
        if not chunk:
            break
        buf = tail + chunk
        n = len(buf)
        i = 0
        # Scan Annex-B start codes: 00 00 01 <nal_hdr>
        while True:
            idx = buf.find(b"\x00\x00\x01", i)
            if idx == -1 or idx + 3 >= n:
                break
            nal_type = buf[idx + 3] & 0x1F
            if nal_type == 6:
                sei_count += 1
            i = idx + 3
        tail = buf[-4:]
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"H.264 Annex-B SEI verification failed (rc={rc})")
    return sei_count


def verify_clean_binary(mp4_path: Path) -> dict:
    """
    4-layer CapCut/InShot-grade binary signature verification:
      1. Raw binary scan (case-insensitive) of 100% of non-mdat MP4 atoms (ftyp/moov/udta/meta/free/etc.)
         for Lavf, Lavc, x264, FFmpeg.
      2. Full H.264 elementary stream scan verifying ZERO SEI NAL units (type 6).
      3. Stream scan of mdat for actual ASCII encoder signatures (Lavf<N>/Lavc<N>/x264 - core/FFmpeg)
         without triggering random 4-byte CABAC entropy false positives.
      4. ffprobe format/stream tag inspection for any Lavf/Lavc/x264/FFmpeg strings.
    """
    file_size = mp4_path.stat().st_size
    container_hits = {sig.decode("ascii"): 0 for sig in FORBIDDEN_CONTAINER_SIGS}
    mdat_sig_hits = 0
    boxes_seen = []

    with open(mp4_path, "rb") as fh:
        for fourcc, start, end in _iter_mp4_boxes(fh, file_size):
            box_name = fourcc.decode("latin1")
            boxes_seen.append(box_name)
            fh.seek(start)
            remaining = end - start
            if fourcc != b"mdat":
                data = fh.read(remaining).lower()
                for sig in FORBIDDEN_CONTAINER_SIGS:
                    container_hits[sig.decode("ascii")] += data.count(sig)
            else:
                prev_tail = b""
                chunk_size = 4 * 1024 * 1024
                while remaining > 0:
                    chunk = fh.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    window = prev_tail + chunk
                    for m in FORBIDDEN_MDAT_RE.finditer(window):
                        if not prev_tail or m.start() >= len(prev_tail) - 16:
                            mdat_sig_hits += 1
                    prev_tail = chunk[-32:]

    sei_nal_count = _count_h264_sei_nals(mp4_path)

    probe_txt = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", str(mp4_path)],
        text=True,
    ).lower()
    # Ignore the filename line itself when scanning ffprobe tags
    probe_lines = [ln for ln in probe_txt.splitlines() if not ln.startswith("filename=")]
    probe_body = "\n".join(probe_lines)
    probe_hits = {sig.decode("ascii"): probe_body.count(sig.decode("ascii")) for sig in FORBIDDEN_CONTAINER_SIGS}

    total_container = sum(container_hits.values())
    total_probe = sum(probe_hits.values())
    clean = (total_container == 0 and mdat_sig_hits == 0 and sei_nal_count == 0 and total_probe == 0)
    result = {
        "clean": clean,
        "boxes": boxes_seen,
        "container_hits": container_hits,
        "mdat_signature_hits": mdat_sig_hits,
        "h264_sei_nal_count": sei_nal_count,
        "ffprobe_tag_hits": probe_hits,
    }
    if not clean:
        raise RuntimeError(f"FORBIDDEN SIGNATURE DETECTED IN FINAL MP4 ({mp4_path.name}): {result}")
    print(
        f"[SIGNATURE CHECK PASS] Raw binary 100% clean | boxes={boxes_seen} | "
        f"container_hits=0 | mdat_sig_hits=0 | h264_sei_nals=0 | ffprobe_hits=0",
        flush=True,
    )
    return result


def inspect_edge_window(mp4_path: Path, label: str, start_s: float, win_s: float) -> dict:
    """Inspect a 0.5s edge window for black frames and audio clipping."""
    r_blk = subprocess.run([
        "ffmpeg", "-v", "info",
        "-ss", f"{start_s:.6f}", "-i", str(mp4_path), "-t", f"{win_s:.6f}",
        "-vf", "blackdetect=d=0.01:pix_th=0.10:pic_th=0.98",
        "-an", "-f", "null", "-",
    ], capture_output=True, text=True, check=True)
    blk_matches = re.findall(
        r"black_start:([\d.]+)\s+black_end:([\d.]+)\s+black_duration:([\d.]+)",
        r_blk.stderr,
    )
    black_segments = [
        {"start_s": round(float(s), 4), "end_s": round(float(e), 4), "duration_s": round(float(d), 4)}
        for s, e, d in blk_matches
    ]

    r_vol = subprocess.run([
        "ffmpeg", "-v", "info",
        "-ss", f"{start_s:.6f}", "-i", str(mp4_path), "-t", f"{win_s:.6f}",
        "-vn", "-af", "volumedetect",
        "-f", "null", "-",
    ], capture_output=True, text=True, check=True)
    mv_m = re.search(r"max_volume:\s*([-\d.]+)\s*dB", r_vol.stderr)
    max_vol_db = float(mv_m.group(1)) if mv_m else None
    hist0_m = re.search(r"histogram_0db:\s*(\d+)", r_vol.stderr)
    samples_0db = int(hist0_m.group(1)) if hist0_m else 0
    audio_clipping = bool((max_vol_db is not None and max_vol_db >= -0.1) or samples_0db > 0)

    return {
        "window": label,
        "start_s": round(start_s, 4),
        "duration_s": round(win_s, 4),
        "black_frames_detected": len(black_segments) > 0,
        "black_segments": black_segments,
        "max_volume_db": max_vol_db,
        "samples_0db": samples_0db,
        "audio_clipping_detected": audio_clipping,
    }


def run_edge_qc(mp4_path: Path, total_dur_s: float) -> dict:
    """Check first 0.5s and last 0.5s of final MP4 for black frames or audio clipping."""
    win_s = min(0.5, max(0.05, total_dur_s))
    head = inspect_edge_window(mp4_path, "first_0.5s", 0.0, win_s)
    tail_start = max(0.0, total_dur_s - win_s)
    tail = inspect_edge_window(mp4_path, "last_0.5s", tail_start, win_s)
    issues = []
    if head["black_frames_detected"]:
        issues.append(f"Black frame(s) in first 0.5s: {head['black_segments']}")
    if tail["black_frames_detected"]:
        issues.append(f"Black frame(s) in last 0.5s: {tail['black_segments']}")
    if head["audio_clipping_detected"]:
        issues.append(f"Audio clipping in first 0.5s (max={head['max_volume_db']} dB, 0dB_samples={head['samples_0db']})")
    if tail["audio_clipping_detected"]:
        issues.append(f"Audio clipping in last 0.5s (max={tail['max_volume_db']} dB, 0dB_samples={tail['samples_0db']})")
    passed = len(issues) == 0
    tag = "EDGE QC PASS" if passed else "EDGE QC WARNING"
    print(f"[{tag}] head={head} | tail={tail}", flush=True)
    if issues:
        for iss in issues:
            print(f"  [!] {iss}", flush=True)
    return {
        "passed": passed,
        "issues": issues,
        "first_0_5s": head,
        "last_0_5s": tail,
    }


def main():
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True)
    ap.add_argument("--audio-dir", default="")
    ap.add_argument("--config", required=True)
    ap.add_argument("--slices-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    a = ap.parse_args()

    cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
    sdir = Path(a.slices_dir)
    out_dir = Path(a.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.gettempdir()) / "gha_merge_tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True, exist_ok=True)

    # Order slices strictly by (chapter order in cfg["chapters"], part 0..N-1)
    ch_order = {cid: i for i, cid in enumerate(cfg["chapters"])}
    ordered_slices = sorted(cfg["slices"], key=lambda s: (ch_order[s["chapter"]], int(s["part"])))

    vid_paths = []
    slice_stats = []
    chapter_vid_dur = {}
    for sl in ordered_slices:
        sid = sl["id"]
        vp = sdir / f"{sid}.mp4"
        mp = sdir / f"{sid}_meta.json"
        assert vp.exists(), f"Missing rendered slice video: {vp}"
        assert mp.exists(), f"Missing rendered slice meta: {mp}"
        meta = json.loads(mp.read_text(encoding="utf-8"))
        slice_stats.append(meta)
        vid_paths.append(vp.resolve())
        chapter_vid_dur[sl["chapter"]] = float(meta["chapter_vid_dur"])

    aud_paths = []
    aud_dir = Path(a.audio_dir) if a.audio_dir else None
    aud_src_kind = "unknown"
    with zipfile.ZipFile(a.pack, "r") as zf:
        for cid in cfg["chapters"]:
            vid_dur = chapter_vid_dur[cid]
            src_aud = None
            if aud_dir and (aud_dir / f"{cid}.flac").exists():
                src_aud = aud_dir / f"{cid}.flac"
                aud_src_kind = "100% Lossless FLAC"
            elif aud_dir and (aud_dir / f"{cid}.opus").exists():
                src_aud = aud_dir / f"{cid}.opus"
                aud_src_kind = "Opus"
            elif f"chapters/{cid}/audio.flac" in zf.namelist():
                src_aud = tmp / f"{cid}.flac"
                src_aud.write_bytes(zf.read(f"chapters/{cid}/audio.flac"))
                aud_src_kind = "100% Lossless FLAC"
            else:
                src_aud = tmp / f"{cid}.opus"
                src_aud.write_bytes(zf.read(f"chapters/{cid}/audio.opus"))
                aud_src_kind = "Opus"
            exact_wav = tmp / f"{cid}_exact.wav"
            subprocess.run([
                "ffmpeg", "-y", "-v", "error", "-i", str(src_aud),
                "-af", f"apad=whole_dur={vid_dur:.6f},atrim=0:{vid_dur:.6f},asetpts=PTS-STARTPTS",
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(exact_wav),
            ], check=True)
            aud_paths.append(exact_wav.resolve())

    vlist = tmp / "vid_concat.txt"
    alist = tmp / "aud_concat.txt"
    vlist.write_text("\n".join(f"file '{p}'" for p in vid_paths), encoding="utf-8")
    alist.write_text("\n".join(f"file '{p}'" for p in aud_paths), encoding="utf-8")

    fps = int(cfg["fps"])
    h264_level = "4.1" if fps <= 30 else "4.2"
    master_crf = str(cfg.get("master_crf", 16))
    master_preset = str(cfg.get("master_preset", "medium"))
    total_dur = sum(chapter_vid_dur[cid] for cid in cfg["chapters"])
    fade_dur = min(0.15, max(0.01, total_dur))
    fade_st = max(0.0, total_dur - fade_dur)

    v_filter = (
        "format=yuv420p,noise=alls=1:allf=t,"
        "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
    )
    filter_complex = (
        f"[0:v]{v_filter}[vout];"
        f"[2:a]aformat=sample_rates=48000:channel_layouts=stereo[rt];"
        f"[1:a][rt]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        f"afade=t=out:st={fade_st:.6f}:d={fade_dur:.6f}[aout]"
    )

    out_mp4 = out_dir / cfg["out_name"]
    print(
        f"[STAGE 2] Organic YouTube-Standard Re-Encode: {len(vid_paths)} slices -> "
        f"1080p@{fps}fps High@L{h264_level} CRF {master_crf} ({master_preset}) maxrate=12M "
        f"+ temporal micro-grain + -60dB pink room-tone + {fade_dur:.2f}s tail fade + clean mp42...",
        flush=True,
    )
    subprocess.run([
        "ffmpeg", "-y", "-v", "warning",
        "-fflags", "+genpts", "-f", "concat", "-safe", "0", "-i", str(vlist),
        "-f", "concat", "-safe", "0", "-i", str(alist),
        "-f", "lavfi", "-i", "anoisesrc=color=pink:sample_rate=48000:amplitude=0.001",
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-profile:v", "high", "-level:v", h264_level,
        "-preset", master_preset, "-crf", master_crf,
        "-maxrate", "12M", "-bufsize", "24M",
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-color_range", "tv",
        "-fps_mode", "cfr", "-r", str(fps),
        "-bf", "2", "-g", str(fps * 2),
        "-bsf:v", "filter_units=remove_types=6",
        "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
        "-brand", "mp42",
        "-map_metadata", "-1",
        "-metadata:s:v:0", "encoder=",
        "-metadata:s:a:0", "encoder=",
        "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
        "-movflags", "+faststart+write_colr",
        "-shortest", str(out_mp4),
    ], check=True)

    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate:stream=codec_type,codec_name,profile,level,width,height,r_frame_rate,nb_frames,color_space,color_primaries,color_transfer,color_range",
        "-of", "json", str(out_mp4),
    ], text=True))
    expected_frames = sum(int(m["slice_frames"]) for m in slice_stats)
    vstream = next(s for s in probe["streams"] if s["codec_type"] == "video")
    actual_frames = int(vstream["nb_frames"])
    assert abs(actual_frames - expected_frames) <= 2, f"Master frame mismatch: {actual_frames} vs {expected_frames}"

    actual_dur = float(probe["format"]["duration"])
    sig_check = verify_clean_binary(out_mp4)
    edge_qc = run_edge_qc(out_mp4, actual_dur)

    merge_s = round(time.time() - t0, 2)
    avg_fps = round(sum(m["eff_fps"] for m in slice_stats) / max(1, len(slice_stats)), 2)
    slowest_s = round(max(m["total_s"] for m in slice_stats), 2)
    fastest_s = round(min(m["total_s"] for m in slice_stats), 2)

    bench = {
        "file": out_mp4.name,
        "pipeline": "organic_youtube_v3_reencode",
        "fps": fps,
        "h264_profile": f"high@L{h264_level}",
        "slice_crf": cfg.get("slice_crf", 16),
        "slice_preset": cfg.get("slice_preset", "veryfast"),
        "master_crf": int(master_crf),
        "master_preset": master_preset,
        "maxrate": "12M",
        "audio_bitrate": f"{aud_src_kind} + -60dB pink room-tone + 0.15s fade -> 320k AAC 48kHz stereo",
        "duration_s": round(actual_dur, 2),
        "size_mb": round(out_mp4.stat().st_size / 1e6, 2),
        "bitrate_mbps": round(int(probe["format"]["bit_rate"]) / 1e6, 2),
        "expected_frames": expected_frames,
        "actual_frames": actual_frames,
        "parallel_slices": len(slice_stats),
        "avg_fps_per_runner": avg_fps,
        "fastest_slice_s": fastest_s,
        "slowest_slice_s": slowest_s,
        "merge_reencode_s": merge_s,
        "signature_check": sig_check,
        "edge_qc": edge_qc,
        "slices": [
            {
                "id": m["slice_id"], "frames": m["slice_frames"], "eff_fps": m["eff_fps"],
                "launch_s": m["launch_s"], "load_s": m["load_s"], "render_s": m["render_s"],
                "total_s": m["total_s"], "size_mb": m["size_mb"], "engine": m["browser_engine"],
            }
            for m in slice_stats
        ],
    }
    (out_dir / "render_benchmark.json").write_text(json.dumps(bench, indent=2), encoding="utf-8")
    print("MASTER ORGANIC RE-ENCODE + SIGNATURE CHECK + EDGE QC COMPLETE:")
    print(json.dumps(bench, indent=2), flush=True)
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
