"""Render the HyperFrames composition in sections, then mux the soundtrack."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from .util import CACHE, ROOT, log, probe, run

FONTS = {
    "Montserrat.ttf": "https://raw.githubusercontent.com/google/fonts/main/ofl/montserrat/Montserrat%5Bwght%5D.ttf",
    "Anton.ttf": "https://raw.githubusercontent.com/google/fonts/main/ofl/anton/Anton-Regular.ttf",
}
CLI = ROOT / "node_modules" / "hyperframes" / "bin" / "hyperframes.mjs"
PARALLEL = int(os.environ.get("EASYEDIT_PARALLEL", "2"))


FONT_MIN_BYTES = 64 * 1024
FONT_DOWNLOAD_TIMEOUT = 60


def ensure_fonts(dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name, url in FONTS.items():
        cached = CACHE / "fonts" / name
        if not (cached.exists() and cached.stat().st_size >= FONT_MIN_BYTES):
            cached.parent.mkdir(parents=True, exist_ok=True)
            log(f"downloading font {name}")
            _download_font(url, cached)
        shutil.copy2(cached, dest / name)


def _download_font(url: str, cached: Path) -> None:
    part = cached.with_name(cached.name + ".part")
    try:
        with urllib.request.urlopen(url, timeout=FONT_DOWNLOAD_TIMEOUT) as resp:
            with open(part, "wb") as out:
                shutil.copyfileobj(resp, out)
        os.replace(part, cached)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def prepare(render_dir: Path, *, allow_missing_fonts: bool = False) -> None:
    try:
        ensure_fonts(render_dir / "fonts")
    except Exception as exc:
        if not allow_missing_fonts:
            raise
        log(f"preview fonts unavailable; the preview can still be opened, but text may use fallback fonts: {exc}")
    shutil.copy2(ROOT / "template" / "film.js", render_dir / "film.js")


def section_html(render_dir: Path, start: float, dur: float, fps: int, name: str) -> None:
    html = (ROOT / "template" / "index.html").read_text(encoding="utf-8")
    html = (html.replace("__DURATION__", f"{dur:.4f}").replace("__FPS__", str(fps))
            .replace("__MEDIA_START__", f"{start:.4f}").replace("__SEGMENT_START__", f"{start:.4f}"))
    (render_dir / name).write_text(html, encoding="utf-8")


def prepare_preview(job: Path, edit: dict) -> Path:
    """Write the full HyperFrames composition without starting a video render."""
    render_dir = job / "render"
    prepare(render_dir, allow_missing_fonts=True)
    section_html(render_dir, 0, edit["frames"] / edit["fps"], edit["fps"], "index.html")
    return render_dir


def encoder() -> list[str]:
    """NVENC when the GPU has it (seconds instead of minutes), else x264."""
    if os.environ.get("EASYEDIT_ENCODER") == "x264":
        return ["-c:v", "libx264", "-preset", "slow", "-crf", "19"]
    try:
        codecs = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                                text=True, timeout=30).stdout
        if "h264_nvenc" in codecs:
            return ["-c:v", "h264_nvenc", "-preset", "p6", "-rc", "vbr", "-cq", "25", "-b:v", "0"]
    except Exception:
        pass
    return ["-c:v", "libx264", "-preset", "slow", "-crf", "19"]


def section_stamp(rd: Path, fps: int, quality: str) -> str:
    """Hash of every input that changes a rendered section's pixels."""
    h = hashlib.sha256()
    h.update(json.dumps([fps, quality]).encode())
    for path in (rd / "edit.js", ROOT / "template" / "index.html", ROOT / "template" / "film.js"):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    fonts = rd / "fonts"
    if fonts.is_dir():
        for font in sorted(fonts.iterdir()):
            h.update(font.name.encode())
            h.update(font.read_bytes())
    return h.hexdigest()


def _stop(proc, timeout: float = 5.0) -> None:
    if sys.platform == "win32":
        try:
            run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], check=False, capture_output=True)
        except OSError:
            proc.kill()
    else:
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def render(job: Path, edit: dict, out: Path, quality: str = "high",
           only: tuple[float, float] | None = None) -> Path:
    """Split the timeline into PARALLEL sections and render them concurrently.

    Each hyperframes process runs in low-memory mode: one Chrome, frames streamed straight into
    the encoder. Nothing large touches the temp dir (disk capture needs ~9 MB per 1080p frame),
    and running sections side by side gets the parallelism back."""
    if not CLI.exists():
        raise SystemExit("hyperframes not installed: run `npm install` in the easyedit folder")
    rd = job / "render"
    prepare(rd)
    fps, frames = edit["fps"], edit["frames"]
    a0, b0 = (int(only[0] * fps), min(frames, int(only[1] * fps))) if only else (0, frames)
    n = max(1, min(PARALLEL, (b0 - a0) // (fps * 2)))
    marks = [a0 + round(i * (b0 - a0) / n) for i in range(n + 1)]
    section_html(rd, 0, frames / fps, fps, "index.html")  # full composition for `hyperframes preview`
    work = job / "work" / "sections"
    work.mkdir(parents=True, exist_ok=True)
    # Sections are only reusable when everything that changes the pixels is unchanged: quality, fps,
    # the composition, the template and the fonts. Mtimes alone miss draft/high and fps changes.
    stamp = section_stamp(rd, fps, quality)
    stamp_file = work / "stamp.sha256"
    if not stamp_file.exists() or stamp_file.read_text(encoding="utf-8") != stamp:
        for old in work.glob("section-*.mp4"):
            old.unlink(missing_ok=True)
    stamp_file.write_text(stamp, encoding="utf-8")
    env = {**os.environ, "HYPERFRAMES_NO_TELEMETRY": "1"}
    parts, jobs = [], []
    failed = None
    try:
        for k, (a, b) in enumerate(zip(marks, marks[1:])):
            part = work / f"section-{a}-{b}.mp4"
            parts.append(part)
            if part.exists():
                log(f"render: reuse section {a / fps:.1f}-{b / fps:.1f}s")
                continue
            name = f"section-{a}-{b}.html"
            logf = work / f"section-{a}-{b}.log"
            cmd = ["node", str(CLI), "render", ".", "--composition", name, "--fps", str(fps), "--quality", quality,
                   "--low-memory-mode", "--workers", "1", "--frames-cache-dir", str(work / f"cache-{k}"),
                   "--output", str(part), "--quiet"]
            entry = {"proc": None, "fh": None, "logf": logf, "part": part, "name": name, "k": k, "code": None}
            jobs.append(entry)
            section_html(rd, a / fps, (b - a) / fps, fps, name)
            entry["fh"] = logf.open("w", encoding="utf-8")
            entry["proc"] = subprocess.Popen(cmd, cwd=rd, env=env, stdout=entry["fh"], stderr=subprocess.STDOUT)
        if jobs:
            log(f"render: {len(jobs)} section(s) in parallel, {(b0 - a0)} frames @ {fps}fps")
        t0 = time.time()
        for entry in jobs:
            code = entry["proc"].wait()
            entry["code"] = code
            if code != 0:
                entry["fh"].close()
                failed = failed or entry["logf"].read_text(encoding="utf-8", errors="replace")[-1500:]
    finally:
        for entry in jobs:
            proc = entry["proc"]
            if entry["code"] is None and proc is not None:
                code = proc.poll()
                if code is None:
                    _stop(proc)
                else:
                    entry["code"] = code
            if entry["fh"] is not None:
                entry["fh"].close()
            shutil.rmtree(work / f"cache-{entry['k']}", ignore_errors=True)
            (rd / entry["name"]).unlink(missing_ok=True)
            if entry["code"] != 0:
                entry["part"].unlink(missing_ok=True)
    if failed:
        raise SystemExit(f"hyperframes render failed:\n{failed}")
    if jobs:
        log(f"render: frames done in {time.time() - t0:.0f}s ({(b0 - a0) / (time.time() - t0):.1f} fps)")
    listing = work / "concat.txt"
    listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")
    out.parent.mkdir(parents=True, exist_ok=True)
    sound = job / "work" / "soundtrack.m4a"
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", listing,
           "-i", sound, "-map", "0:v", "-map", "1:a", "-shortest", "-c:a", "aac", "-b:a", "256k"]
    if only:
        cmd += ["-af", f"atrim=start={a0 / fps:.3f},asetpts=PTS-STARTPTS"]
    cmd += encoder() + ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    run(cmd)
    log(f"done: {out} ({probe(out)['duration']:.2f}s)")
    return out
