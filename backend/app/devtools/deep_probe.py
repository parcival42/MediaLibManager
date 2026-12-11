"""Measurement probe for the planned deep-compare rework.

Run inside the app container, with two or more source videos:

    python -m app.devtools.deep_probe /media/<a> /media/<b> [/media/<c> ...]

Read-only towards the media library: clips and variants are written to a
temporary directory under the data dir and removed afterwards (``--keep``
keeps them).

Reports, per source:

1. keyframe statistics and the stage-1 extraction cost on the full file,
2. how fast frames drift apart (pHash distance after 0.5 / 1 / 2.5 / 5 s),

and, for a clip cut from each source plus derived variants (re-encode,
prepended intro taken from another source, cut-out middle sequence):

3. stage 1: offset voting on keyframe hashes thinned to a fixed spacing,
4. stage 2: seek-based verification at fixed positions.

Two different sources compared with each other serve as negative control.
"""
import argparse
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections import Counter
from io import BytesIO

import imagehash
from PIL import Image

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PTS_RE = re.compile(r"pts_time:\s*(-?[0-9.]+)")
HASH_SCALE = "scale=64:64"   # as in enrichment: pHash reduces to 32x32 anyway
SHORT_VIDEO = 60.0           # below this, sample densely (1 frame per second)
SPARSE_KF_SECONDS = 15.0     # fewer keyframes than one per this -> seek fallback
VERIFY_FPS = 5               # frame rate of the stage-2 search window
DRIFT_FPS = 4
DRIFT_DELTAS = (0.5, 1.0, 2.5, 5.0)
MIN_VOTES = 3                # votes (smoothed) an offset needs to be verified
MIN_VOTES_SHORT = 2          # floor for videos with only a handful of hashes
MAX_OFFSETS = 3              # distinct offsets verified per pair
SELF_MIN_DURATION = 30 * 60  # sources at least this long get a self control
SELF_SEGMENT_MAX = 20 * 60   # segment length of the self control (capped at 1/4)
ENCODE = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-g", "300", "-an"]

Frames = list[tuple[float, int]]   # (seconds from start, 64-bit pHash)


class ProbeError(RuntimeError):
    pass


# --- tools --------------------------------------------------------------------

def run(cmd: list[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ProbeError(f"{cmd[0]} failed: {err[-1] if err else proc.returncode}")
    return proc


def split_png(data: bytes) -> list[bytes]:
    chunks: list[bytes] = []
    pos = data.find(PNG_MAGIC)
    while pos != -1:
        nxt = data.find(PNG_MAGIC, pos + len(PNG_MAGIC))
        chunks.append(data[pos:nxt] if nxt != -1 else data[pos:])
        pos = nxt
    return chunks


def phash(chunk: bytes) -> int:
    with Image.open(BytesIO(chunk)) as im:
        return int(str(imagehash.phash(im)), 16)


def hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


def duration(path: str) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=nw=1:nk=1", path]).stdout.decode().strip()
    return float(out.splitlines()[0])


def frame_size(path: str) -> tuple[int, int]:
    out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "stream=width,height", "-of", "csv=p=0",
               path]).stdout.decode().strip()
    w, h = out.splitlines()[0].split(",")[:2]
    return int(w), int(h)


# --- hashing --------------------------------------------------------------------

def keyframe_hashes(path: str) -> Frames:
    """pHash of every keyframe, timestamps relative to the first one."""
    proc = run(["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "info",
                "-skip_frame", "nokey", "-i", path, "-map", "0:v:0",
                "-vf", f"{HASH_SCALE},showinfo", "-fps_mode", "passthrough",
                "-f", "image2pipe", "-vcodec", "png", "-"])
    times = []
    for line in proc.stderr.decode("utf-8", "replace").splitlines():
        if "showinfo" in line:
            m = PTS_RE.search(line)
            if m:
                times.append(float(m.group(1)))
    pngs = split_png(proc.stdout)
    if len(times) != len(pngs):
        print(f"  ! {len(times)} timestamps vs {len(pngs)} frames, using the shorter list")
    n = min(len(times), len(pngs))
    if not n:
        return []
    t0 = times[0]
    return [(times[i] - t0, phash(pngs[i])) for i in range(n)]


def window_hashes(path: str, start: float, length: float, fps: float) -> Frames:
    proc = run(["ffmpeg", "-hide_banner", "-v", "error", "-ss", f"{start:.3f}",
                "-i", path, "-t", f"{length:.3f}", "-map", "0:v:0",
                "-vf", f"fps={fps},{HASH_SCALE}",
                "-f", "image2pipe", "-vcodec", "png", "-"])
    return [(start + i / fps, phash(c)) for i, c in enumerate(split_png(proc.stdout))]


def frame_hash(path: str, t: float) -> int | None:
    proc = run(["ffmpeg", "-hide_banner", "-v", "error", "-ss", f"{t:.3f}",
                "-i", path, "-map", "0:v:0", "-frames:v", "1", "-vf", HASH_SCALE,
                "-f", "image2pipe", "-vcodec", "png", "-"])
    chunks = split_png(proc.stdout)
    return phash(chunks[0]) if chunks else None


def thin(frames: Frames, spacing: float) -> Frames:
    kept: Frames = []
    for t, h in frames:
        if not kept or t - kept[-1][0] >= spacing:
            kept.append((t, h))
    return kept


def stage1_hashes(path: str, dur: float, spacing: float) -> tuple[Frames, dict]:
    """The stage-1 hash list as planned: dense for short videos, thinned
    keyframes otherwise, seek sampling if keyframes are too sparse."""
    info: dict = {}
    if dur < SHORT_VIDEO:
        info["method"] = "dense 1/s"
        return window_hashes(path, 0.0, dur, 1), info
    kf = keyframe_hashes(path)
    info["keyframes"] = len(kf)
    if len(kf) >= 2:
        gaps = [b[0] - a[0] for a, b in zip(kf, kf[1:])]
        info["kf_gap_mean"] = statistics.mean(gaps)
        info["kf_gap_max"] = max(gaps)
    kept = thin(kf, spacing)
    if len(kept) >= dur / SPARSE_KF_SECONDS:
        info["method"] = "keyframes"
        return kept, info
    info["method"] = "seek fallback"
    out: Frames = []
    t = 0.0
    while t < dur:
        h = frame_hash(path, t)
        if h is not None:
            out.append((t, h))
        t += spacing
    return out, info


# --- measurements ---------------------------------------------------------------

def report_full_file(path: str, spacing: float) -> None:
    dur = duration(path)
    size = os.path.getsize(path)
    t0 = time.monotonic()
    frames, info = stage1_hashes(path, dur, spacing)
    secs = time.monotonic() - t0
    print(f"  duration {dur / 60:.1f} min, size {size / 1e9:.2f} GB")
    print(f"  method {info['method']}, {len(frames)} hashes kept"
          + (f", {info['keyframes']} keyframes" if "keyframes" in info else ""))
    if "kf_gap_mean" in info:
        print(f"  keyframe gap mean {info['kf_gap_mean']:.1f} s, max {info['kf_gap_max']:.1f} s")
    print(f"  extraction {secs:.1f} s ({size / 1e6 / max(secs, 1e-3):.0f} MB/s)")


def report_drift(path: str, dur: float, verify_thr: int, coarse_thr: int, n: int = 10) -> None:
    per: dict[float, list[int]] = {d: [] for d in DRIFT_DELTAS}
    span = max(DRIFT_DELTAS) + 0.5
    for i in range(n):
        t = max(0.0, (dur - span) * (i + 0.5) / n)
        hs = window_hashes(path, t, span, DRIFT_FPS)
        if not hs:
            continue
        for d in DRIFT_DELTAS:
            idx = int(round(d * DRIFT_FPS))
            if idx < len(hs):
                per[d].append(hamming(hs[0][1], hs[idx][1]))
    print(f"  {'shift':>6} {'median':>7} {'p90':>5} {'max':>5}"
          f" {'<=' + str(verify_thr):>6} {'<=' + str(coarse_thr):>6}")
    for d, ds in per.items():
        if not ds:
            continue
        ds.sort()
        p90 = ds[min(len(ds) - 1, int(len(ds) * 0.9))]
        ok_v = sum(x <= verify_thr for x in ds) / len(ds)
        ok_c = sum(x <= coarse_thr for x in ds) / len(ds)
        print(f"  {d:>5}s {statistics.median(ds):>7.1f} {p90:>5} {ds[-1]:>5}"
              f" {ok_v:>6.0%} {ok_c:>6.0%}")


def vote(a: Frames, b: Frames, threshold: int, spacing: float) -> Counter:
    bins: Counter = Counter()
    for ta, ha in a:
        for tb, hb in b:
            if hamming(ha, hb) <= threshold:
                bins[round((tb - ta) / spacing) * spacing] += 1
    return bins


def pick_offsets(bins: Counter, spacing: float, window: float,
                 min_votes: int) -> list[tuple[float, int]]:
    """Distinct offsets worth verifying.

    Votes of a true offset spread over neighbouring bins (frames do not sit on
    a common grid), so each bin is scored with its two neighbours. Picked
    offsets suppress every bin the stage-2 search window already covers, so
    the next pick is a genuinely different offset (e.g. the second segment of
    a cut) instead of a neighbour of the first.
    """
    smoothed = {o: sum(bins.get(o + k * spacing, 0) for k in (-1, 0, 1)) for o in bins}
    radius = window + spacing
    picked: list[tuple[float, int]] = []
    for o, c in sorted(smoothed.items(), key=lambda x: -x[1]):
        if c < min_votes or len(picked) >= MAX_OFFSETS:
            break
        if all(abs(o - p) > radius for p, _ in picked):
            picked.append((o, c))
    return picked


def verify(a_path: str, a_dur: float, b_path: str, b_dur: float,
           offsets: list[float], positions: int, window: float) -> list:
    results = []
    for i in range(positions):
        t = a_dur * (i + 0.5) / positions
        ha = frame_hash(a_path, t)
        best = None  # (distance, refined offset)
        if ha is not None:
            for off in offsets:
                tb = t + off
                if tb < -window or tb > b_dur + window:
                    continue
                start = max(0.0, tb - window)
                for tt, hb in window_hashes(b_path, start, 2 * window, VERIFY_FPS):
                    d = hamming(ha, hb)
                    if best is None or d < best[0]:
                        best = (d, tt - t)
        results.append((t, best))
    return results


def report_pair(label: str, a: tuple, b: tuple, expected: list[float] | None, args) -> None:
    (a_path, a_dur, a_frames), (b_path, b_dur, b_frames) = a, b
    print(f"\n--- {label}")
    print(f"  stage 1: {len(a_frames)} vs {len(b_frames)} hashes")
    bins = vote(a_frames, b_frames, args.coarse_threshold, args.spacing)
    top = bins.most_common(5)
    print("  top offset bins: " + (", ".join(f"{o:+.0f}s:{c}" for o, c in top) or "none"))
    if expected is not None:
        for e in expected:
            near = sum(bins.get(round(e / args.spacing) * args.spacing + k * args.spacing, 0)
                       for k in (-1, 0, 1))
            print(f"  expected offset {e:+.1f}s: {near} votes (+-1 bin)")
    # Short videos have only a few hashes; a fixed vote floor would reject
    # them outright, so it scales down to MIN_VOTES_SHORT.
    min_votes = min(MIN_VOTES, max(MIN_VOTES_SHORT, min(len(a_frames), len(b_frames)) // 2))
    picked = pick_offsets(bins, args.spacing, args.verify_window, min_votes)
    if not picked:
        print(f"  stage 2: skipped, no offset with {min_votes}+ votes")
        return
    print("  offsets picked (smoothed votes): "
          + ", ".join(f"{o:+.0f}s:{c}" for o, c in picked))
    offsets = [o for o, _ in picked]
    res = verify(a_path, a_dur, b_path, b_dur, offsets, args.verify_positions, args.verify_window)
    matched = [r for r in res if r[1] is not None and r[1][0] <= args.verify_threshold]
    print(f"  stage 2: {len(matched)}/{len(res)} positions within distance "
          f"{args.verify_threshold} (offsets tried: "
          + ", ".join(f"{o:+.0f}s" for o in offsets) + ")")
    print("  " + "  ".join(
        f"{t:.0f}s:" + (f"d{r[0]}@{r[1]:+.1f}" if r else "-") for t, r in res))


# --- variants -------------------------------------------------------------------

def make_clip(src: str, dst: str, length: float) -> None:
    run(["ffmpeg", "-v", "error", "-y", "-i", src, "-t", f"{length:.3f}",
         "-map", "0:v:0", "-c", "copy", "-an", dst])


def make_segment(src: str, dst: str, start: float, length: float) -> None:
    run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-i", src,
         "-t", f"{length:.3f}", "-map", "0:v:0", "-c", "copy", "-an", dst])


def make_reencode(base: str, dst: str) -> None:
    run(["ffmpeg", "-v", "error", "-y", "-i", base, "-vf", "scale=-2:480", *ENCODE, dst])


def make_cut(base: str, dst: str, cut_from: float, cut_to: float) -> None:
    vf = (f"fps=25,select='not(between(t,{cut_from:.3f},{cut_to:.3f}))',"
          "setpts=N/25/TB,scale=-2:480")
    run(["ffmpeg", "-v", "error", "-y", "-i", base, "-vf", vf, *ENCODE, dst])


def make_intro(base: str, donor: str, donor_dur: float, dst: str, intro: float) -> float:
    """Prepend ``intro`` seconds of ``donor``; returns the actual intro length,
    which is shorter when the donor itself is shorter."""
    w, h = frame_size(base)
    H = 480
    W = int(round(H * w / h / 2)) * 2
    start = donor_dur * 0.1 if donor_dur * 0.9 > intro else 0.0
    intro = min(intro, donor_dur - start)
    fc = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,"
          f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25[i];"
          f"[1:v]scale={W}:{H},setsar=1,fps=25[m];[i][m]concat=n=2:v=1:a=0[v]")
    run(["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{intro:.3f}",
         "-i", donor, "-i", base, "-filter_complex", fc, "-map", "[v]", *ENCODE, dst])
    return intro


# --- main -----------------------------------------------------------------------

def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("sources", nargs="+", help="source videos (two or more recommended)")
    p.add_argument("--minutes", type=float, default=10, help="clip length per source, 0 = whole video")
    p.add_argument("--spacing", type=float, default=5, help="stage-1 hash spacing (s)")
    p.add_argument("--coarse-threshold", type=int, default=10)
    p.add_argument("--verify-threshold", type=int, default=8)
    p.add_argument("--verify-positions", type=int, default=15)
    p.add_argument("--verify-window", type=float, default=5, help="+- seconds")
    p.add_argument("--intro", type=float, default=37, help="prepended intro (s)")
    p.add_argument("--cut-start", type=float, default=0.4, help="fraction of the clip")
    p.add_argument("--cut-len", type=float, default=0.15, help="fraction of the clip")
    p.add_argument("--skip-full", action="store_true",
                   help="skip the full-file extraction timing (reads every source completely)")
    p.add_argument("--self-gap", type=float, default=60,
                   help="gap (s) between the two adjacent segments of the self control")
    p.add_argument("--self-only", action="store_true",
                   help="only run the self controls (no variants, no cross-source control)")
    p.add_argument("--keep", action="store_true", help="keep the temporary files")
    args = p.parse_args()

    work = os.path.join(os.environ.get("MEDIALIB_DATA", "/data"), f"deep-probe-{os.getpid()}")
    os.makedirs(work, exist_ok=True)
    print(f"work dir: {work}")
    try:
        durs = [duration(s) for s in args.sources]

        for i, (src, dur) in enumerate(zip(args.sources, durs)):
            print(f"\n=== source {i}: {os.path.basename(src)}")
            if not args.skip_full:
                report_full_file(src, args.spacing)
            print("  frame drift (pHash distance to the frame N seconds earlier):")
            report_drift(src, dur, args.verify_threshold, args.coarse_threshold)

        cache: dict[str, tuple] = {}

        def load(path: str) -> tuple:
            if path not in cache:
                d = duration(path)
                frames, _ = stage1_hashes(path, d, args.spacing)
                cache[path] = (path, d, frames)
            return cache[path]

        # Self control: two non-overlapping segments of the same long video
        # share setting, lighting and people but are different content -- the
        # hardest negative available without a second, similar-looking video.
        for i, (src, dur) in enumerate(zip(args.sources, durs)):
            if dur < SELF_MIN_DURATION:
                continue
            seg = min(SELF_SEGMENT_MAX, dur / 4)
            print(f"\npreparing self control of source {i} ({seg / 60:.1f} min segments)…",
                  flush=True)
            pairs = [
                ("first vs last part", dur * 0.1, dur * 0.9 - seg),
                (f"adjacent parts, ~{args.self_gap:.0f}s gap",
                 dur * 0.4, dur * 0.4 + seg + args.self_gap),
            ]
            for k, (label, start_a, start_b) in enumerate(pairs):
                seg_a = os.path.join(work, f"s{i}_self{k}_a.mkv")
                seg_b = os.path.join(work, f"s{i}_self{k}_b.mkv")
                make_segment(src, seg_a, start_a, seg)
                make_segment(src, seg_b, start_b, seg)
                report_pair(f"self control, source {i}: {label} "
                            f"({start_a / 60:.0f} min vs {start_b / 60:.0f} min)",
                            load(seg_a), load(seg_b), None, args)
        if args.self_only:
            return 0

        bases = []
        for i, (src, dur) in enumerate(zip(args.sources, durs)):
            length = dur if args.minutes <= 0 else min(dur, args.minutes * 60)
            base = os.path.join(work, f"s{i}_base.mkv")
            print(f"\npreparing variants of source {i} ({length / 60:.1f} min clip)…", flush=True)
            make_clip(src, base, length)
            bases.append(base)
            length = duration(base)

            reenc = os.path.join(work, f"s{i}_reencode.mp4")
            make_reencode(base, reenc)
            report_pair(f"source {i}: clip vs re-encode", load(base), load(reenc), [0.0], args)

            cut_from = length * args.cut_start
            cut_to = cut_from + length * args.cut_len
            cut = os.path.join(work, f"s{i}_cut.mp4")
            make_cut(base, cut, cut_from, cut_to)
            report_pair(f"source {i}: clip vs middle cut ({cut_to - cut_from:.0f}s removed)",
                        load(base), load(cut), [0.0, -(cut_to - cut_from)], args)

            if len(args.sources) > 1:
                j = (i + 1) % len(args.sources)
                intro = os.path.join(work, f"s{i}_intro.mp4")
                intro_len = make_intro(base, args.sources[j], durs[j], intro, args.intro)
                report_pair(f"source {i}: clip vs {intro_len:.0f}s intro from source {j}",
                            load(base), load(intro), [intro_len], args)

        for i in range(len(bases)):
            for j in range(i + 1, len(bases)):
                report_pair(f"negative control: source {i} vs source {j}",
                            load(bases[i]), load(bases[j]), None, args)
    except ProbeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if args.keep:
            print(f"\nkept: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
