#!/usr/bin/env python3
"""Prepare a single slice from pack.zip: restore byte-exact HTML (audio stripped for render) + exact frame bounds."""
import argparse, json, re, shutil, subprocess, zipfile
from pathlib import Path


def ffprobe_dur(path: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        text=True,
    ).strip()
    return float(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True)
    ap.add_argument("--chapter", required=True)
    ap.add_argument("--part", type=int, required=True)
    ap.add_argument("--total-parts", type=int, required=True)
    ap.add_argument("--fps", type=int, required=True)
    ap.add_argument("--slice-id", required=True)
    ap.add_argument("--work-dir", required=True)
    a = ap.parse_args()

    work = Path(a.work_dir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(a.pack, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        font_css = zf.read("shared/hind_siliguri_embedded.css").decode("utf-8")
        gsap_bytes = zf.read("shared/gsap.min.js")
        ch_info = next(c for c in manifest["chapters"] if c["id"] == a.chapter)
        tpl = zf.read(f"chapters/{a.chapter}/index_tpl.html").decode("utf-8")
        opus_bytes = zf.read(f"chapters/{a.chapter}/audio.opus")

    html = tpl.replace(manifest["font_token"], font_css, 1)
    # Strip <audio> tag in visual render copy so Chrome never tries to fetch/decode audio!
    clean_html = re.sub(r"<audio\b[^>]*>.*?</audio>", "", html, flags=re.IGNORECASE | re.DOTALL)

    html_p = work / "index_render.html"
    gsap_p = work / "gsap.min.js"
    html_p.write_text(clean_html, encoding="utf-8")
    gsap_p.write_bytes(gsap_bytes)

    opus_p = work / f"{a.chapter}.opus"
    wav_p = work / f"{a.chapter}.wav"
    opus_p.write_bytes(opus_bytes)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(opus_p), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav_p)],
        check=True,
    )
    wav_dur = ffprobe_dur(wav_p)
    wav_p.unlink(missing_ok=True)
    opus_p.unlink(missing_ok=True)

    total_frames = int(round(wav_dur * a.fps))
    f0 = (total_frames * a.part) // a.total_parts
    f1 = (total_frames * (a.part + 1)) // a.total_parts

    info = {
        "slice_id": a.slice_id,
        "chapter": a.chapter,
        "part": a.part,
        "total_parts": a.total_parts,
        "fps": a.fps,
        "meta_dur": float(ch_info["meta_dur"]),
        "wav_dur": round(wav_dur, 6),
        "chapter_total_frames": total_frames,
        "chapter_vid_dur": round(total_frames / float(a.fps), 6),
        "start_frame": f0,
        "end_frame": f1,
        "slice_frames": f1 - f0,
        "html_path": str(html_p),
        "gsap_path": str(gsap_p),
    }
    (work / "slice_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    print(f"[PREP OK] {a.slice_id}: frames [{f0}..{f1}) = {f1-f0}f of {total_frames}f @ {a.fps} FPS ({wav_dur:.2f}s)", flush=True)


if __name__ == "__main__":
    main()
