#!/usr/bin/env python3
"""autoshorts CLI — viral clip pipeline.

Subcommands:
    pick                  pick the next video to process from INPUT_FOLDER
    transcribe <video>    Whisper transcription with word timestamps
    analyze <video>       highlight selection with local fallback
    extract <video>       FFmpeg cut a single clip
    hook <video>          FFmpeg hook-text overlay
    preview <video>       extract a single frame for visual QA by the agent running the skill
    publish <video>       manual TikTok/Instagram upload
    review                list generated clips and receipts
    approve <video>       authorize this exact file for YouTube
    uploads               reconcile approved YouTube uploads
    mark-processed <video>
    list-processed
    learn                 weekly: pull analytics, find winners/losers, refresh HOT.md
    reflect               post-publish: extract qualitative patterns from approved vs rejected hooks
    monitor               watch INPUT_FOLDER, optionally record live streams
    serve                 run the monitor with file logging
    install               register serve to start at logon (per-user, no admin needed)
    search-live           search YouTube for live GTA streams, print candidates
"""
from __future__ import annotations

import argparse
import cc_publish
from concurrent.futures import ThreadPoolExecutor
import tempfile
from filelock import FileLock
from youtube_queue import write_json
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib import request as urlrequest

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

INPUT_FOLDER = Path(os.getenv("INPUT_FOLDER", ROOT / "input")).expanduser()
OUTPUT_FOLDER = Path(os.getenv("OUTPUT_FOLDER", ROOT / "output")).expanduser()
STATE_FOLDER = ROOT / "state"
STATE_FILE = STATE_FOLDER / "processed.json"

LEARNINGS_FOLDER = ROOT / "learnings"
HOT_FILE = LEARNINGS_FOLDER / "HOT.md"
POST_HISTORY = LEARNINGS_FOLDER / "post-history.jsonl"
CANDIDATE_HISTORY = LEARNINGS_FOLDER / "candidate-history.jsonl"
METRICS_FILE = LEARNINGS_FOLDER / "metrics.jsonl"
RUNS_FOLDER = LEARNINGS_FOLDER / "runs"

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".m4v", ".webm"}
GEMINI_MODEL = "gemini-3.6-flash"
UPLOAD_POST_BASE = "https://api.upload-post.com/api"


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


# ---------- helpers ----------

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_state() -> dict:
    if not STATE_FILE.exists():
        return {"cycle_started_at": None, "processed": []}
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state.setdefault("cycle_started_at", None)
    state.setdefault("processed", [])
    # Backfill schema: old records may only have processed_at, not last_processed_at.
    for rec in state["processed"]:
        if "last_processed_at" not in rec:
            rec["last_processed_at"] = rec.get("processed_at")
        if "first_processed_at" not in rec:
            rec["first_processed_at"] = rec.get("processed_at")
        if "cycles_count" not in rec:
            rec["cycles_count"] = 1
    return state


def save_state(state: dict) -> None:
    STATE_FOLDER.mkdir(parents=True, exist_ok=True)
    write_json(STATE_FILE, state)


def video_slug(video: Path) -> str:
    return video.stem.replace(" ", "_")


def video_output_dir(video: Path) -> Path:
    d = OUTPUT_FOLDER / video_slug(video)
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.stderr.write(res.stderr)
        raise SystemExit(f"ffmpeg failed: {' '.join(cmd)}")


def ffprobe_duration(video: Path) -> float:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(res.stdout.strip())


def ffprobe_dimensions(video: Path) -> tuple[int, int]:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0:s=x",
            str(video),
        ],
        capture_output=True, text=True, check=True,
    )
    w, h = res.stdout.strip().split("x")
    return int(w), int(h)


# ---------- pick ----------

def cmd_pick(_: argparse.Namespace) -> None:
    """Print the path of the next video to process.

    Cycle strategy: each video is picked at most once per cycle. When every
    video in INPUT_FOLDER has been processed in the current cycle, a new cycle
    starts and they all become available again. Newest unprocessed-this-cycle
    wins, so freshly added videos still jump the queue.
    """
    if not INPUT_FOLDER.exists():
        raise SystemExit(f"INPUT_FOLDER not found: {INPUT_FOLDER}")

    candidates = [
        p for p in INPUT_FOLDER.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    ]
    if not candidates:
        raise SystemExit(f"no videos in {INPUT_FOLDER}")

    state = load_state()
    cycle_start = state.get("cycle_started_at")
    by_hash = {rec["hash"]: rec for rec in state["processed"]}

    def is_available(p: Path) -> bool:
        rec = by_hash.get(sha256_of(p))
        if rec is None:
            return True  # never processed
        last = rec.get("last_processed_at")
        if cycle_start is None or last is None:
            return False  # processed before cycle tracking existed → treat as taken
        return last < cycle_start

    available = [p for p in candidates if is_available(p)]
    new_cycle = False

    if not available:
        # All videos processed in current cycle → start a new one.
        state["cycle_started_at"] = datetime.now().isoformat(timespec="seconds")
        save_state(state)
        cycle_start = state["cycle_started_at"]
        available = list(candidates)
        new_cycle = True

    available.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    chosen = available[0]
    rec = by_hash.get(sha256_of(chosen)) or {}

    print(json.dumps({
        "path": str(chosen),
        "name": chosen.name,
        "size_mb": round(chosen.stat().st_size / 1_000_000, 1),
        "mtime": datetime.fromtimestamp(chosen.stat().st_mtime).isoformat(),
        "duration_s": round(ffprobe_duration(chosen), 1),
        "previous_cycles_completed": rec.get("cycles_count", 0),
        "remaining_in_cycle": len(available) - 1,
        "cycle_started_at": cycle_start,
        "new_cycle_started": new_cycle,
    }, indent=2))


# ---------- transcribe ----------

def cmd_transcribe(args: argparse.Namespace) -> None:
    from faster_whisper import WhisperModel

    video = Path(args.video).resolve()
    out_dir = video_output_dir(video)
    out_path = Path(args.output) if args.output else out_dir / "transcript.json"

    if not has_audio(video):
        write_json(out_path, {"video": video.name, "duration": ffprobe_duration(video), "segments": []})
        return
    model_name = args.model or os.getenv("WHISPER_MODEL", "medium")
    print(f"[transcribe] loading whisper {model_name}…", file=sys.stderr)
    model = WhisperModel(model_name, device="cpu", compute_type="int8")

    print(f"[transcribe] running on {video.name}…", file=sys.stderr)
    segments_iter, info = model.transcribe(
        str(video),
        language=os.getenv("WHISPER_LANGUAGE") or None,
        condition_on_previous_text=False,
        word_timestamps=True,
        vad_filter=True,
        **({"clip_timestamps":[float(args.clip_start), float(args.clip_end)]}
           if getattr(args, "clip_start", None) is not None and getattr(args, "clip_end", None) is not None else {}),
    )

    segments = []
    for seg in segments_iter:
        words = []
        for w in (seg.words or []):
            words.append({"s": round(w.start, 3), "e": round(w.end, 3), "t": w.word.strip()})
        segments.append({
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": seg.text.strip(),
            "words": words,
        })

    payload = {
        "video": video.name,
        "language": info.language,
        "language_probability": round(info.language_probability, 3),
        "duration": round(info.duration, 3),
        "segments": segments,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(out_path, payload)
    print(f"[transcribe] {len(segments)} segments → {out_path}", file=sys.stderr)
    print(str(out_path))


# ---------- analyze ----------

ANALYZE_PROMPT = """You are an expert short-form viral video editor. You are given:
1. A long video file.
2. A transcript with sentence-level segments and per-word timestamps.

TASK
Find ALL moments suitable for TikTok / Instagram Reels / YouTube Shorts. Be generous — return every viable candidate, do not artificially limit. Quality over filler, but do not stop at 3 if there are 8 good ones.

REQUIREMENTS
- Duration 20-60 seconds.
- Self-contained: makes sense without prior context. Avoid moments that reference unseen context ("as I said earlier", "going back to that").
- Strong hook in the first 2 seconds: surprise, controversy, emotional peak, punchline, contrarian take, actionable tip, story climax.
- `start` MUST equal an existing word's start time in the transcript and `end` MUST equal an existing word's end time. Do NOT invent timestamps. Snap to word boundaries.
- Use multimodal cues from the video itself: laughter, gestures, scene changes, energy peaks, reactions.
- If two candidates overlap, return only the stronger one.

FOR EACH CLIP RETURN
- id (sequential int starting at 1)
- start (float seconds, snapped to a word's start_time)
- end (float seconds, snapped to a word's end_time)
- hook_text (max 8 words, attention-grabbing, SAME LANGUAGE as the video)
- reason (1 short sentence on why this is viral)
- viral_score (integer 1-10, 10 = certain hit)

OUTPUT
Return STRICT JSON only, no commentary, no markdown:
{"language": "<iso lang>", "clips": [{"id": 1, "start": 12.34, "end": 45.67, "hook_text": "...", "reason": "...", "viral_score": 8}, ...]}
"""

PRIORS_HEADER = """
PRIOR LEARNINGS FROM THIS CREATOR'S PAST CLIPS
The patterns below are derived from real engagement data on this creator's previously published clips. Apply them when selecting moments AND when writing hooks. They override the generic guidance above when they conflict.

"""

PRIORS_FOOTER = "\n\n--- end of prior learnings ---\n\nTRANSCRIPT\n"
TRANSCRIPT_HEADER = "\nTRANSCRIPT\n"


OLLAMA_URL = (os.getenv("OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
def _auto_ollama_model() -> str:
    """First installed text model, so the fallback works on any machine."""
    try:
        with urlrequest.urlopen(f"{OLLAMA_URL}/api/tags", timeout=3) as r:
            tags = json.loads(r.read().decode("utf-8"))
        for m in tags.get("models") or []:
            if "completion" in (m.get("capabilities") or ["completion"]):
                return m["name"]
    except Exception:
        pass
    return "qwen3:4b"


OLLAMA_MODEL = os.getenv("OLLAMA_MODEL")


def ollama_model() -> str:
    return OLLAMA_MODEL or _auto_ollama_model()


def _ollama_alive() -> bool:
    try:
        with urlrequest.urlopen(f"{OLLAMA_URL}/api/tags", timeout=2) as r:
            r.read(1)
        return True
    except Exception:
        return False


def _ensure_ollama() -> None:
    """Start a local Ollama server when it is installed but not running."""
    if _ollama_alive():
        return
    exe = shutil.which("ollama")
    if not exe:
        fallback = Path(os.getenv("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
        exe = str(fallback) if fallback.exists() else None
    if not exe:
        raise RuntimeError("Ollama is not installed and Gemini is unavailable")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    subprocess.Popen(
        [exe, "serve"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    for _ in range(40):
        time.sleep(0.5)
        if _ollama_alive():
            return
    raise RuntimeError("Ollama did not start within 20 seconds")


def _ollama_generate(prompt: str, timeout: int = 75) -> str:
    _ensure_ollama()
    payload = json.dumps({
        "model": ollama_model(),
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "format": "json",
        "think": False, "options": {"temperature": 0.1, "num_predict": 700},
    }).encode("utf-8")
    req = urlrequest.Request(
        f"{OLLAMA_URL}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urlrequest.urlopen(req, timeout=timeout) as r:
        resp = json.loads(r.read().decode("utf-8"))
    content = (resp.get("message") or {}).get("content", "")
    if not content:
        raise RuntimeError("Ollama returned an empty response")
    return content


def _parse_json_payload(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in model response")
    return json.loads(text[start:end + 1])


LOCAL_ANALYZE_PROMPT = """You are an expert short-form viral video editor. You have a timestamped transcript of a long video.

Pick the best 1-3 moments for TikTok / Instagram Reels / YouTube Shorts.
Rules:
- Each clip must be 20-60 seconds and understandable on its own.
- Start and end must be timestamps that appear in the transcript.
- The hook must grab attention in the first two seconds.
- hook_text: max 8 words, same language as the transcript.
- viral_score: integer 1-10.
- If two clips overlap, keep only the stronger one.

Return ONLY one JSON object, exactly in this shape:
{"language": "hi", "clips": [{"id": 1, "start": 12.3, "end": 45.6, "hook_text": "...", "reason": "...", "viral_score": 8}]}

Do NOT return the transcript. Do NOT include a "segments" or "words" key.

PRIOR LEARNINGS (may be empty):
{priors}

TRANSCRIPT:
{transcript}
"""


def _local_analyze_prompt(transcript_data: dict, priors: str = "") -> str:
    lines = []
    for seg in transcript_data.get("segments", []):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"[{float(seg.get('start', 0)):.2f}-{float(seg.get('end', 0)):.2f}] {text}")
    transcript = "\n".join(lines)
    # Keep the prompt bounded for small local models.
    if len(transcript) > 8500:
        stride = (len(transcript) + 7999) // 8000
        transcript = "\n".join(lines[::stride])[:8500]
    return (
        LOCAL_ANALYZE_PROMPT
        .replace("{priors}", priors.strip() or "(none)")
        .replace("{transcript}", transcript)
    )


FALLBACK_CLIP_RANGE = (20.0, 60.0)


def _segment_fallback_clips(transcript_data: dict) -> dict:
    """No AI available: pack consecutive transcript segments into 20-60 s clips, hooks from the first words."""
    segs = [s for s in transcript_data.get("segments", []) if (s.get("text") or "").strip()]
    clips, current = [], []
    for seg in segs:
        if current and float(seg.get("end", 0)) - float(current[0].get("start", 0)) > FALLBACK_CLIP_RANGE[1]:
            clips.append(current)
            current = []
        current.append(seg)
        if float(seg.get("end", 0)) - float(current[0].get("start", 0)) >= FALLBACK_CLIP_RANGE[0]:
            clips.append(current)
            current = []
    if current:
        clips.append(current)
    out = []
    for group in clips:
        start, end = float(group[0]["start"]), float(group[-1]["end"])
        # Drop an undersized tail into the previous clip when that keeps it within the maximum.
        if end - start < FALLBACK_CLIP_RANGE[0] and out:
            prev = out[-1]
            if end - prev["_raw_start"] <= FALLBACK_CLIP_RANGE[1]:
                out.pop()
                group = prev["_segments"] + group
                start, end = float(group[0]["start"]), float(group[-1]["end"])
        text = " ".join((s.get("text") or "").strip() for s in group)
        out.append({
            "_segments": group,
            "_raw_start": start,
            "start": round(start, 3),
            "end": round(end, 3),
            "hook_text": (text[:60].rsplit(" ", 1)[0] or text[:60]).strip(),
            "reason": "Transcript-based pick (AI analysis unavailable).",
            "viral_score": 5,
        })
    for i, c in enumerate(out, start=1):
        c.pop("_segments", None)
        c.pop("_raw_start", None)
        c["id"] = i
    return {"language": transcript_data.get("language", ""), "clips": out}


def _normalize_clip_data(data: dict, transcript_data: dict) -> dict:
    """Snap model timestamps to real word boundaries and keep the clips usable."""
    words = []
    for seg in transcript_data.get("segments", []):
        for w in seg.get("words", []):
            if w.get("s") is not None and w.get("e") is not None:
                words.append((float(w["s"]), float(w["e"]), (w.get("t") or w.get("w") or "").strip()))
    if not words:
        words = [(float(x["start"]), float(x["end"]), x.get("text", ""))
                 for x in transcript_data.get("segments", []) if x.get("end", 0) > x.get("start", 0)]
    if not words:
        raise RuntimeError("no timed speech")
    starts = [w[0] for w in words]
    ends = [w[1] for w in words]
    duration = float(transcript_data.get("duration") or ends[-1])

    clips = []
    for i, c in enumerate(data.get("clips") or [], start=1):
        try:
            raw_start = float(c.get("start"))
            raw_end = float(c.get("end"))
        except (TypeError, ValueError):
            continue
        start = min(starts, key=lambda x: abs(x - raw_start))
        end = min(ends, key=lambda x: abs(x - raw_end))
        if end <= start:
            continue
        start = max(0.0, min(start, duration))
        end = min(end, duration, start + 60)
        if end > start and end - start < 20:
            end = min(duration, start + 20)
            start = max(0, end - 20)
        if end <= start or any(start < x["end"] and end > x["start"] for x in clips):
            continue
        hook = str(c.get("hook_text") or c.get("hook") or "").strip()
        if not hook:
            hook = " ".join(w[2] for w in words if start <= w[0] < min(start + 2, end))[:80]
        clips.append({
            "id": len(clips) + 1,
            "start": round(start, 3),
            "end": round(end, 3),
            "hook_text": hook,
            "reason": str(c.get("reason") or "").strip(),
            "viral_score": max(1, min(10, int(c.get("viral_score") or 5))),
        })
    if not clips:
        raise RuntimeError("model returned no usable clips")
    return {"language": data.get("language") or transcript_data.get("language", ""), "clips": clips}


def _analyze_with_gemini(video: Path, prompt: str, api_key: str) -> dict:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    print(f"[analyze] uploading {video.name} to Gemini Files API…", file=sys.stderr)
    uploaded = client.files.upload(file=str(video))

    deadline = time.monotonic() + 120
    while uploaded.state.name == "PROCESSING":
        if time.monotonic() > deadline:
            raise TimeoutError("Gemini processing")
        time.sleep(3)
        uploaded = client.files.get(name=uploaded.name)
        print(f"[analyze] file state: {uploaded.state.name}", file=sys.stderr)

    if uploaded.state.name != "ACTIVE":
        raise RuntimeError(f"video upload failed: {uploaded.state.name}")

    print(f"[analyze] calling {GEMINI_MODEL}…", file=sys.stderr)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[uploaded, prompt],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )
    return _parse_json_payload(response.text)


def cmd_analyze(args: argparse.Namespace) -> None:
    api_key = None if getattr(args, "local_only", False) else os.getenv("GEMINI_API_KEY")

    video = Path(args.video).resolve()
    out_dir = video_output_dir(video)
    transcript_path = Path(args.transcript) if args.transcript else out_dir / "transcript.json"
    out_path = Path(args.output) if args.output else out_dir / "clips.json"

    if not transcript_path.exists():
        raise SystemExit(f"transcript not found: {transcript_path}")

    transcript = transcript_path.read_text(encoding="utf-8")
    transcript_data = json.loads(transcript)

    # Inject prior learnings if HOT.md exists with content.
    hot_text = ""
    priors_block = ""
    if HOT_FILE.exists():
        hot_text = HOT_FILE.read_text(encoding="utf-8").strip()
        if hot_text:
            priors_block = PRIORS_HEADER + hot_text + PRIORS_FOOTER
            print(f"[analyze] injecting {len(hot_text)} chars of priors from HOT.md", file=sys.stderr)

    if priors_block:
        prompt = ANALYZE_PROMPT + priors_block + transcript
    else:
        prompt = ANALYZE_PROMPT + TRANSCRIPT_HEADER + transcript

    data, source = None, ""
    if not any(x.get("text", "").strip() for x in transcript_data.get("segments", [])):
        duration = float(transcript_data.get("duration") or ffprobe_duration(video))
        if duration <= 0:
            raise ValueError("Video has no duration")
        write_json(out_path, {"analyzer": "timed", "clips": [{"id": 1, "start": 0,
                   "end": min(30, duration), "hook_text": "", "reason": "No speech. Review manually."}]})
        return
    if api_key:
        try:
            data, source = _analyze_with_gemini(video, prompt, api_key), f"gemini:{GEMINI_MODEL}"
        except Exception as e:
            print(f"[analyze] Gemini unavailable ({e}); falling back to local Ollama", file=sys.stderr)
    else:
        print("[analyze] GEMINI_API_KEY missing; using local Ollama", file=sys.stderr)

    if data is not None:
        try:
            data = _normalize_clip_data(data, transcript_data)
        except (RuntimeError, ValueError, TypeError, AttributeError) as e:
            print(f"[analyze] Gemini output unusable ({e}); falling back to local Ollama", file=sys.stderr)
            data = None

    if data is None:
        model = ollama_model()
        print(f"[analyze] local model: {model}", file=sys.stderr)
        try:
            prompt = _local_analyze_prompt(transcript_data, hot_text)
            backend = "ollama"
            if os.name == "nt" and OLLAMA_URL in ("http://127.0.0.1:11434", "http://localhost:11434") and os.getenv("USE_CUDA", "1") == "1":
                try:
                    import gpu_local
                    raw = gpu_local.generate(model, prompt)
                    backend = "cuda"
                except Exception as exc:
                    log(f"CUDA unavailable ({type(exc).__name__}), using Ollama")
                    raw = _ollama_generate(prompt)
            else:
                raw = _ollama_generate(prompt)
            parsed = _parse_json_payload(raw)
            # Weak local outputs (no hooks, no scores) are worse than a clean segment-based pick.
            clips = parsed.get("clips") or []
            if not clips or all(not str(c.get("hook_text") or "").strip() and not c.get("viral_score") for c in clips):
                raise ValueError("local output lacked hooks/scores")
            data, source = _normalize_clip_data(parsed, transcript_data), f"{backend}:{model}"
        except Exception as e:
            print(f"[analyze] local analyzer failed ({e}); using transcript segments", file=sys.stderr)
            data = _normalize_clip_data(_segment_fallback_clips(transcript_data), transcript_data)
            source = "segments"

    data["analyzer"] = source
    write_json(out_path, data)
    n = len(data.get("clips", []))
    print(f"[analyze] {n} clip candidates → {out_path}", file=sys.stderr)

    # Log every candidate to candidate-history so reflect can compare approved vs rejected.
    now_iso = datetime.now().isoformat(timespec="seconds")
    for c in data.get("clips", []):
        append_jsonl(CANDIDATE_HISTORY, {
            "video_source": video.name,
            "analyzed_at": now_iso,
            "clip_id": c.get("id"),
            "start": c.get("start"),
            "end": c.get("end"),
            "duration_s": (c.get("end", 0) - c.get("start", 0)) if c.get("end") and c.get("start") is not None else None,
            "hook_text": c.get("hook_text"),
            "viral_score_gemini": c.get("viral_score"),
            "reason_gemini": c.get("reason"),
            "language": data.get("language"),
            "had_priors": bool(priors_block),
        })

    print(str(out_path))


# ---------- extract ----------

def cmd_extract(args: argparse.Namespace) -> None:
    video = Path(args.video).resolve()
    start = float(args.start)
    end = float(args.end)
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    # Re-encode for frame-accurate cuts (copy mode would snap to keyframes).
    run_ffmpeg([
        "-ss", f"{start:.3f}",
        "-to", f"{end:.3f}",
        "-i", str(video),
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart",
        str(out),
    ])
    print(str(out))


# ---------- hook overlay ----------

DEFAULT_FONT = next(
    (p for p in (r"C:\Windows\Fonts\impact.ttf", "/System/Library/Fonts/Supplemental/Impact.ttf") if Path(p).exists()),
    r"C:\Windows\Fonts\impact.ttf",
)


def render_hook_png(text: str, png_path: Path, video_w: int, font_path: str,
                    font_size: int = 72, max_ratio: float = 0.85) -> None:
    """Render hook text to a transparent PNG sized to the video width.

    Auto-wraps long text. Each line gets a semi-opaque black "pill" behind it
    (TikTok/Instagram style) plus white fill + black stroke on the text itself,
    so the hook stays legible on any background — including pure black or
    pure white frames where stroke alone would fail.

    Avoids ffmpeg's drawtext filter (which requires libfreetype, often missing).
    """
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.truetype(font_path, font_size)
    max_w = int(video_w * max_ratio)

    # Greedy word wrap on the available width minus the pill horizontal padding.
    plate_pad_x = 26
    plate_pad_y = 10
    line_gap = 10  # vertical gap between consecutive pills
    text_max_w = max_w - plate_pad_x * 2

    words = text.split()
    lines: list[str] = []
    current: list[str] = []
    for w in words:
        candidate = " ".join(current + [w])
        bbox = font.getbbox(candidate)
        if (bbox[2] - bbox[0]) > text_max_w and current:
            lines.append(" ".join(current))
            current = [w]
        else:
            current.append(w)
    if current:
        lines.append(" ".join(current))

    # Use font ascent/descent for stable line geometry.
    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    pill_h = line_h + plate_pad_y * 2
    canvas_pad = 12  # outer padding so stroke isn't clipped
    total_h = pill_h * len(lines) + line_gap * (len(lines) - 1) + canvas_pad * 2

    img = Image.new("RGBA", (video_w, total_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    plate_color = (0, 0, 0, 200)  # ~78% opacity black

    for i, line in enumerate(lines):
        bbox = font.getbbox(line)
        line_w = bbox[2] - bbox[0]

        text_x = (video_w - line_w) // 2
        pill_top = canvas_pad + i * (pill_h + line_gap)
        text_y = pill_top + plate_pad_y

        plate_x0 = text_x - plate_pad_x
        plate_y0 = pill_top
        plate_x1 = text_x + line_w + plate_pad_x
        plate_y1 = pill_top + pill_h
        radius = min(24, pill_h // 3)
        draw.rounded_rectangle(
            (plate_x0, plate_y0, plate_x1, plate_y1),
            radius=radius, fill=plate_color,
        )

        draw.text(
            (text_x, text_y), line, font=font,
            fill=(255, 255, 255, 255),
            stroke_width=3, stroke_fill=(0, 0, 0, 255),
        )

    img.save(png_path, "PNG")


def cmd_hook(args: argparse.Namespace) -> None:
    video = Path(args.video).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    font = args.font or DEFAULT_FONT
    if not Path(font).exists():
        raise SystemExit(f"font not found: {font}")

    duration = float(args.duration)
    video_w, video_h = ffprobe_dimensions(video)

    png_path = out.with_suffix(".hook.png")
    render_hook_png(args.text, png_path, video_w, font)

    overlay = (
        f"[0:v][1:v]overlay=0:H*0.08:enable='lte(t,{duration})'"
    )

    run_ffmpeg([
        "-i", str(video),
        "-i", str(png_path),
        "-filter_complex", overlay,
        "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(out),
    ])
    png_path.unlink(missing_ok=True)
    print(str(out))


# ---------- preview (frame extraction for agent-side QA) ----------

def cmd_preview(args: argparse.Namespace) -> None:
    """Extract one frame from a final clip so the agent running the skill
    (Claude / openclaw) can view it with their multimodal vision and decide
    whether the hook overlay looks correct. We do NOT call Gemini here —
    the agent reviews the PNG directly.
    """
    clip = Path(args.video).resolve()
    if not clip.exists():
        raise SystemExit(f"clip not found: {clip}")

    if args.output:
        out = Path(args.output).resolve()
    else:
        out = clip.with_name(f"preview_{clip.stem}.png")
    out.parent.mkdir(parents=True, exist_ok=True)

    run_ffmpeg([
        "-ss", f"{args.at_time:.3f}",
        "-i", str(clip),
        "-frames:v", "1",
        "-q:v", "2",
        str(out),
    ])
    print(str(out))


# ---------- publish ----------

def cmd_publish(args: argparse.Namespace) -> None:
    import requests

    api_key = os.getenv("UPLOAD_POST_API_KEY")
    profile = os.getenv("UPLOAD_POST_PROFILE")
    if not api_key or not profile:
        raise SystemExit("UPLOAD_POST_API_KEY or UPLOAD_POST_PROFILE missing in .env")

    video = Path(args.video).resolve()
    if not video.exists():
        raise SystemExit(f"video not found: {video}")

    platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    if not args.dry_run and any(p.lower() == "youtube" for p in platforms):
        raise SystemExit("For YouTube use approve VIDEO --privacy private or public")
    timezone = args.timezone or os.getenv("TIMEZONE", "Europe/Madrid")

    data = [
        ("user", profile),
        ("title", args.title or ""),
        ("description", args.description or ""),
    ]
    for p in platforms:
        data.append(("platform[]", p))
    if args.tiktok_title:
        data.append(("tiktok_title", args.tiktok_title))
    if args.instagram_title:
        data.append(("instagram_title", args.instagram_title))
    if args.youtube_title:
        data.append(("youtube_title", args.youtube_title))
    if "tiktok" in platforms:
        post_mode = "MEDIA_UPLOAD" if args.tiktok_mode == "draft" else "DIRECT_POST"
        data.append(("post_mode", post_mode))
        if args.tiktok_privacy:
            data.append(("privacy_level", args.tiktok_privacy))
    if args.schedule:
        data.append(("scheduled_date", args.schedule))
        data.append(("timezone", timezone))
    elif args.add_to_queue:
        data.append(("add_to_queue", "true"))

    if args.dry_run:
        print(json.dumps({
            "DRY_RUN": True,
            "endpoint": f"{UPLOAD_POST_BASE}/upload",
            "video": str(video),
            "fields": [(k, v) for k, v in data],
        }, indent=2, ensure_ascii=False))
        return

    with video.open("rb") as fh:
        files = {"video": (video.name, fh, "video/mp4")}
        res = requests.post(
            f"{UPLOAD_POST_BASE}/upload",
            headers={"Authorization": f"Apikey {api_key}"},
            data=data,
            files=files,
            timeout=600,
        )

    if res.status_code >= 400:
        sys.stderr.write(res.text + "\n")
        raise SystemExit(f"upload-post HTTP {res.status_code}")

    body = res.json()

    # Append to post-history.jsonl so cmd_learn can correlate metrics → clip context.
    request_id = body.get("request_id")
    if request_id:
        append_jsonl(POST_HISTORY, {
            "request_id": request_id,
            "job_id": body.get("job_id"),
            "video_source": args.video_source,
            "clip_id": args.clip_id,
            "hook_text": args.hook_text,
            "viral_score_gemini": args.viral_score,
            "reason_gemini": args.reason,
            "duration_s": ffprobe_duration(video) if video.exists() else None,
            "platforms": platforms,
            "tiktok_title": args.tiktok_title,
            "instagram_title": args.instagram_title,
            "youtube_title": args.youtube_title,
            "general_title": args.title,
            "tiktok_mode": args.tiktok_mode if "tiktok" in platforms else None,
            "scheduled_date": args.schedule,
            "published_at": datetime.now().isoformat(timespec="seconds"),
            "clip_file": str(video),
        })

    print(json.dumps(body, indent=2, ensure_ascii=False))


# ---------- state ----------

def cmd_mark_processed(args: argparse.Namespace) -> None:
    video = Path(args.video).resolve()
    state = load_state()
    digest = sha256_of(video)
    now = datetime.now().isoformat(timespec="seconds")

    if state.get("cycle_started_at") is None:
        state["cycle_started_at"] = now

    existing = next((r for r in state["processed"] if r["hash"] == digest), None)
    if existing:
        existing["last_processed_at"] = now
        existing["cycles_count"] = existing.get("cycles_count", 1) + 1
        existing.setdefault("history", []).append({
            "processed_at": now,
            "clips_generated": args.clips_generated,
            "clips_published": args.clips_published,
        })
        existing["clips_generated"] = args.clips_generated
        existing["clips_published"] = args.clips_published
        cycle_n = existing["cycles_count"]
    else:
        rec = {
            "path": str(video),
            "name": video.name,
            "hash": digest,
            "first_processed_at": now,
            "last_processed_at": now,
            "cycles_count": 1,
            "clips_generated": args.clips_generated,
            "clips_published": args.clips_published,
            "history": [{
                "processed_at": now,
                "clips_generated": args.clips_generated,
                "clips_published": args.clips_published,
            }],
        }
        state["processed"].append(rec)
        cycle_n = 1
    if getattr(args, "pipeline", None):
        record = existing or rec
        record["pipeline"] = args.pipeline
        stat = video.stat()
        record["file_signature"] = [stat.st_size, stat.st_mtime_ns]
    save_state(state)
    print(f"marked: {video.name} (cycle #{cycle_n})")


def cmd_list_processed(_: argparse.Namespace) -> None:
    state = load_state()
    print(json.dumps(state, indent=2, ensure_ascii=False))


# ---------- learn ----------

LEARN_META_PROMPT = """You are a senior short-form content strategist. You have access to engagement data from this creator's previously published clips.

Below you will see:
1. The CURRENT HOT.md (or empty if none yet) — the patterns we currently believe in.
2. A list of WINNERS — clips that performed in the top 20% by composite score (0.6·views + 0.4·engagement_rate).
3. A list of LOSERS — clips that performed in the bottom 20%.

For each clip you see: the hook_text on screen, the duration, the original Gemini viral_score, the per-platform metrics, and the original reason Gemini gave for picking it.

YOUR JOB
Produce an updated HOT.md containing only patterns supported by the new evidence, merged with the existing HOT.md. Keep what is still corroborated; remove what the new data contradicts; add new patterns that show up in the winners and are absent from the losers.

CONSTRAINTS
- Maximum 80 lines of markdown.
- Each bullet is a single, actionable, falsifiable rule. Avoid platitudes ("be engaging").
- Cite sample sizes when meaningful: "(seen in 4/5 winners, 0/5 losers)".
- Do not include raw post titles or PII.
- If the evidence is weak (fewer than 5 winners or 5 losers), output the existing HOT.md with at most a single appended bullet noting "evidence still thin, X clips analyzed so far".
- Write in the language that dominates the creator's hooks. If the hooks are in Spanish, write the rules in Spanish. If mixed, prefer Spanish.

OUTPUT
Return ONLY the updated HOT.md content as plain markdown. No preamble, no JSON wrapper, no closing remarks. Just the file body."""


def _post_metrics(platforms: dict) -> dict:
    """Sum views/engagement across all platforms in a post-analytics response."""
    total_views = 0
    total_engagement = 0
    per_platform = {}
    for platform, data in (platforms or {}).items():
        m = (data or {}).get("post_metrics") or {}
        views = int(m.get("views") or m.get("impressions") or m.get("reach") or 0)
        likes = int(m.get("likes") or 0)
        comments = int(m.get("comments") or 0)
        shares = int(m.get("shares") or 0)
        saves = int(m.get("saves") or 0)
        eng = likes + comments + shares + saves
        total_views += views
        total_engagement += eng
        per_platform[platform] = {
            "views": views, "likes": likes, "comments": comments,
            "shares": shares, "saves": saves, "engagement": eng,
        }
    eng_rate = total_engagement / total_views if total_views else 0.0
    return {
        "total_views": total_views,
        "total_engagement": total_engagement,
        "engagement_rate": eng_rate,
        "per_platform": per_platform,
    }


def _zscore(values: list[float]) -> list[float]:
    if not values:
        return []
    n = len(values)
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    sd = var ** 0.5
    if sd == 0:
        return [0.0] * n
    return [(v - mean) / sd for v in values]


def cmd_learn(args: argparse.Namespace) -> None:
    import requests
    from google import genai
    from google.genai import types

    api_key_up = os.getenv("UPLOAD_POST_API_KEY")
    api_key_g = os.getenv("GEMINI_API_KEY")
    if not api_key_up:
        raise SystemExit("UPLOAD_POST_API_KEY missing in .env")
    if not api_key_g:
        raise SystemExit("GEMINI_API_KEY missing in .env")

    history = read_jsonl(POST_HISTORY)
    if not history:
        raise SystemExit("post-history.jsonl is empty — publish some clips first")

    now = datetime.now()
    soak_seconds = args.soak_days * 86400
    max_age_seconds = args.max_age_days * 86400
    eligible = []
    for h in history:
        try:
            pub = datetime.fromisoformat(h["published_at"])
        except (KeyError, ValueError):
            continue
        age = (now - pub).total_seconds()
        if soak_seconds <= age <= max_age_seconds:
            eligible.append(h)

    print(f"[learn] {len(eligible)} clips in soak window ({args.soak_days}–{args.max_age_days} days old)",
          file=sys.stderr)
    if not eligible:
        raise SystemExit("no clips in soak window — wait or shorten --soak-days")

    # Fetch fresh metrics per clip.
    enriched = []
    for h in eligible:
        rid = h.get("request_id")
        if not rid:
            continue
        url = f"{UPLOAD_POST_BASE}/uploadposts/post-analytics/{rid}"
        try:
            r = requests.get(url, headers={"Authorization": f"Apikey {api_key_up}"}, timeout=30)
        except requests.RequestException as e:
            print(f"[learn] {rid}: HTTP error {e}", file=sys.stderr)
            continue
        if r.status_code >= 400:
            print(f"[learn] {rid}: HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
            continue
        body = r.json()
        snap = {
            "fetched_at": now.isoformat(timespec="seconds"),
            "request_id": rid,
            "raw": body,
        }
        append_jsonl(METRICS_FILE, snap)

        m = _post_metrics(body.get("platforms") or {})
        enriched.append({**h, "metrics": m})

    if len(enriched) < 5:
        msg = f"only {len(enriched)} clips have analytics — need ≥5 winners + ≥5 losers, retry later"
        print(f"[learn] {msg}", file=sys.stderr)
        run_path = RUNS_FOLDER / f"learn-{now.strftime('%Y-%m-%d')}.md"
        run_path.parent.mkdir(parents=True, exist_ok=True)
        run_path.write_text(f"# Learn run — {now.date()}\n\n{msg}\n")
        return

    # Composite score per clip.
    views = [c["metrics"]["total_views"] for c in enriched]
    engs = [c["metrics"]["engagement_rate"] for c in enriched]
    z_views = _zscore(views)
    z_engs = _zscore(engs)
    for i, c in enumerate(enriched):
        c["composite"] = (
            args.weight_views * z_views[i]
            + args.weight_engagement * z_engs[i]
        )

    enriched.sort(key=lambda c: c["composite"], reverse=True)
    n = len(enriched)
    top_n = max(5, int(n * args.top_pct))
    bot_n = max(5, int(n * args.bottom_pct))
    winners = enriched[:top_n]
    losers = enriched[-bot_n:]

    def render_clip(c: dict) -> str:
        m = c["metrics"]
        return json.dumps({
            "hook_text": c.get("hook_text"),
            "duration_s": c.get("duration_s"),
            "viral_score_gemini": c.get("viral_score_gemini"),
            "reason_gemini": c.get("reason_gemini"),
            "platforms": c.get("platforms"),
            "video_source": c.get("video_source"),
            "metrics": {
                "total_views": m["total_views"],
                "total_engagement": m["total_engagement"],
                "engagement_rate": round(m["engagement_rate"], 4),
                "per_platform": m["per_platform"],
            },
            "composite_score": round(c["composite"], 3),
        }, ensure_ascii=False)

    winners_text = "\n".join(render_clip(c) for c in winners)
    losers_text = "\n".join(render_clip(c) for c in losers)

    current_hot = HOT_FILE.read_text(encoding="utf-8") if HOT_FILE.exists() else ""

    full_prompt = (
        LEARN_META_PROMPT
        + "\n\n## CURRENT HOT.md\n"
        + (current_hot or "(empty — first learn run)")
        + f"\n\n## WINNERS (top {len(winners)} of {n})\n"
        + winners_text
        + f"\n\n## LOSERS (bottom {len(losers)} of {n})\n"
        + losers_text
    )

    client = genai.Client(api_key=api_key_g)
    print(f"[learn] calling {GEMINI_MODEL} with {len(winners)} winners + {len(losers)} losers…",
          file=sys.stderr)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[full_prompt],
        config=types.GenerateContentConfig(
            response_mime_type="text/plain",
        ),
    )

    new_hot = response.text.strip()
    if HOT_FILE.exists():
        backup = LEARNINGS_FOLDER / f"HOT.{now.strftime('%Y%m%d-%H%M%S')}.md.bak"
        backup.write_text(HOT_FILE.read_text(encoding="utf-8"))
    LEARNINGS_FOLDER.mkdir(parents=True, exist_ok=True)
    HOT_FILE.write_text(new_hot + "\n")

    # Audit run.
    run_path = RUNS_FOLDER / f"learn-{now.strftime('%Y-%m-%d')}.md"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    audit = [
        f"# Learn run — {now.isoformat(timespec='seconds')}",
        "",
        f"- soak: {args.soak_days}d / max age: {args.max_age_days}d",
        f"- weights: views={args.weight_views} engagement={args.weight_engagement}",
        f"- cohort: {n} clips with analytics",
        f"- winners ({len(winners)}):",
    ]
    for w in winners:
        audit.append(f"  - score={w['composite']:.2f}  views={w['metrics']['total_views']}  "
                     f"eng_rate={w['metrics']['engagement_rate']:.4f}  hook=\"{w.get('hook_text')}\"")
    audit.append(f"- losers ({len(losers)}):")
    for l in losers:
        audit.append(f"  - score={l['composite']:.2f}  views={l['metrics']['total_views']}  "
                     f"eng_rate={l['metrics']['engagement_rate']:.4f}  hook=\"{l.get('hook_text')}\"")
    audit.append("")
    audit.append("## New HOT.md")
    audit.append("")
    audit.append(new_hot)
    run_path.write_text("\n".join(audit))
    print(f"[learn] HOT.md updated ({len(new_hot)} chars), audit → {run_path}", file=sys.stderr)


# ---------- reflect ----------

REFLECT_META_PROMPT = """You are observing how a creator manually filters AI-suggested short-form clip candidates BEFORE any engagement data exists.

You will see:
1. The candidates the system OFFERED (hook + duration + Gemini's score + reason).
2. The candidates the creator APPROVED (subset that got published).
3. The candidates the creator REJECTED (offered but not published).

YOUR JOB
Identify qualitative patterns that explain the creator's filter. Examples: "approves hooks that contain a number", "rejects hooks that ask a question", "approves clips ≤30s", "rejects topics about X".

CONSTRAINTS
- Output 3-8 short observations.
- Each observation: rule + evidence count ("approved 4/5 hooks with numbers, rejected 0/3 question-form hooks").
- Do not extrapolate to engagement — you have no metrics. This is purely about creator preference.
- Write in the dominant language of the candidate hooks.

OUTPUT
Return STRICT JSON:
{"observations": [{"rule": "...", "evidence": "..."}, ...]}
"""


def cmd_reflect(args: argparse.Namespace) -> None:
    from google import genai
    from google.genai import types

    api_key_g = os.getenv("GEMINI_API_KEY")
    if not api_key_g:
        raise SystemExit("GEMINI_API_KEY missing in .env")

    candidates = read_jsonl(CANDIDATE_HISTORY)
    posts = read_jsonl(POST_HISTORY)
    if not candidates:
        raise SystemExit("candidate-history.jsonl is empty — run analyze on at least one video first")
    if not posts:
        raise SystemExit("post-history.jsonl is empty — publish some clips first")

    cutoff = datetime.now().timestamp() - args.window_days * 86400
    recent_candidates = []
    for c in candidates:
        try:
            ts = datetime.fromisoformat(c["analyzed_at"]).timestamp()
        except (KeyError, ValueError):
            continue
        if ts >= cutoff:
            recent_candidates.append(c)

    approved_keys = set()
    for p in posts:
        try:
            ts = datetime.fromisoformat(p["published_at"]).timestamp()
        except (KeyError, ValueError):
            continue
        if ts >= cutoff:
            approved_keys.add((p.get("video_source"), p.get("hook_text")))

    approved = []
    rejected = []
    for c in recent_candidates:
        key = (c.get("video_source"), c.get("hook_text"))
        if key in approved_keys:
            approved.append(c)
        else:
            rejected.append(c)

    if not approved or not rejected:
        raise SystemExit(f"need both approved and rejected candidates in window; got {len(approved)} approved, {len(rejected)} rejected")

    def short(c: dict) -> dict:
        return {
            "hook": c.get("hook_text"),
            "duration_s": c.get("duration_s"),
            "viral_score_gemini": c.get("viral_score_gemini"),
            "reason_gemini": c.get("reason_gemini"),
            "language": c.get("language"),
        }

    full_prompt = (
        REFLECT_META_PROMPT
        + "\n\n## OFFERED\n" + json.dumps([short(c) for c in recent_candidates], ensure_ascii=False, indent=2)
        + "\n\n## APPROVED\n" + json.dumps([short(c) for c in approved], ensure_ascii=False, indent=2)
        + "\n\n## REJECTED\n" + json.dumps([short(c) for c in rejected], ensure_ascii=False, indent=2)
    )

    client = genai.Client(api_key=api_key_g)
    print(f"[reflect] {len(approved)} approved + {len(rejected)} rejected, calling {GEMINI_MODEL}…",
          file=sys.stderr)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=[full_prompt],
        config=types.GenerateContentConfig(response_mime_type="application/json"),
    )

    try:
        data = json.loads(response.text)
    except json.JSONDecodeError:
        raise SystemExit(f"Gemini returned non-JSON: {response.text[:300]}")

    now = datetime.now()
    run_path = RUNS_FOLDER / f"reflect-{now.strftime('%Y-%m-%d-%H%M')}.md"
    run_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Reflect run — {now.isoformat(timespec='seconds')}",
        "",
        f"- window: last {args.window_days} days",
        f"- approved: {len(approved)} / rejected: {len(rejected)}",
        "",
        "## Observations (NOT auto-promoted to HOT.md — read and curate manually)",
        "",
    ]
    for o in data.get("observations", []):
        lines.append(f"- **{o.get('rule')}** — {o.get('evidence')}")
    run_path.write_text("\n".join(lines) + "\n")
    print(f"[reflect] {len(data.get('observations', []))} observations → {run_path}", file=sys.stderr)
    print(json.dumps(data, indent=2, ensure_ascii=False))


# ---------- live discovery + monitor ----------

FETCHED_FILE = STATE_FOLDER / "fetched-live.json"
SERVE_LOG = STATE_FOLDER / "serve.log"
LIVE_SEARCH_QUERY = os.getenv("LIVE_SEARCH_QUERY", "GTA 5")
LIVE_GAMES = ("GTA 5", "GTA 6")


def log(msg: str) -> None:
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def search_live(query: str, limit: int = 10) -> list[dict]:
    """YouTube search filtered to Live streams (sp=EgJAAQ== is YouTube's 'Live' filter)."""
    import yt_dlp
    from urllib.parse import quote_plus

    filters = "EgQwAUAB" if cc_publish.enabled() else "EgJAAQ%3D%3D"
    url = f"https://www.youtube.com/results?search_query={quote_plus(query)}&sp={filters}"
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "playlistend": limit,
            "socket_timeout": 15, "extractor_retries": 1}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    results = []
    for e in info.get("entries") or []:
        if e and e.get("id"):
            results.append({
                "id": e["id"],
                "title": e.get("title") or "",
                "channel": e.get("channel") or e.get("uploader") or "",
                "url": f"https://www.youtube.com/watch?v={e['id']}",
            })
    return results


def load_fetched() -> dict:
    return json.loads(FETCHED_FILE.read_text(encoding="utf-8")) if FETCHED_FILE.exists() else {}


def queue():
    from direct_youtube import DirectQueue
    return DirectQueue(STATE_FOLDER)


def cmd_queue(args):
    q = queue()
    if args.cmd == "approve":
        try:
            q.approve(args.video, args.privacy, args.title)
        except (ValueError, OSError) as exc:
            raise SystemExit(str(exc))
    if args.cmd != "review":
        q.flush()
    for _, j in q.items():
        print(j["status"], j.get("privacy", ""), j["video"], j["title"], j.get("receipt", j.get("request_id", "")))


def has_audio(video):
    return bool(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "csv=p=0", str(video)]).strip())


def caption_words(transcript, start, end):
    return [{"s": max(start,w["s"]), "e": min(end,w["e"]), "w": w.get("t") or w.get("w") or ""}
            for seg in transcript.get("segments", []) for w in seg.get("words", [])
            if w["e"] > start and w["s"] < end]


def refine_captions(video, clip, transcript, origin, out):
    """Decode the same cut and loudness mix as PeakCut. Return source-relative times."""
    from faster_whisper import WhisperModel
    start, end = float(clip["start"]), float(clip["end"])
    if not 0 <= start < end <= ffprobe_duration(video) + .15 or end-start > 60.01:
        raise ValueError("Invalid caption boundaries")
    model_name = os.getenv("CAPTION_MODEL") or "medium"
    language = os.getenv("WHISPER_LANGUAGE") or (
        transcript.get("language") if transcript.get("language_probability", 0) >= .8 else None)
    segments = []
    with tempfile.TemporaryDirectory(dir=out) as folder:
        audio = Path(folder) / "cut.m4a"
        run_ffmpeg(["-ss", f"{start:.2f}", "-t", f"{end-start:.2f}", "-i", str(video),
                    "-map", "0:a:0", "-vn", "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
                    "-c:a", "aac", "-b:a", "160k", "-ar", "48000", str(audio)])
        try:
            model = WhisperModel(model_name, device="cpu", compute_type="int8", local_files_only=True)
        except OSError:
            model = WhisperModel(model_name, device="cpu", compute_type="int8")
        parts, info = model.transcribe(str(audio), language=language, word_timestamps=True,
                                       temperature=0, condition_on_previous_text=False, vad_filter=False)
        for part in parts:
            if part.no_speech_prob > .65 or part.avg_logprob < -1 or part.compression_ratio > 2.4:
                continue
            words = []
            for w in part.words or []:
                s, e = max(start, round(start+w.start, 3)), min(end, round(start+w.end, 3))
                if words and w.word.startswith("-") and len(w.word) > 1 and 0 <= s-words[-1]["e"] < .1 and e > s:
                    words[-1]["t"] += w.word.strip()
                    words[-1]["e"] = e
                elif e > s and w.word.strip():
                    words.append(dict(s=s, e=e, t=w.word.strip(), probability=round(w.probability, 3)))
            if words and sum(w["probability"] for w in words)/len(words) >= .45:
                segments.append(dict(start=words[0]["s"], end=words[-1]["e"],
                                     text=" ".join(w["t"] for w in words), words=words))
    result = dict(model=model_name, language=info.language, segments=segments)
    write_json(out / f"clip_{int(clip['id'])}_captions.json", result)
    # Keep a suggested quote only when it occurs in the actual cut.
    import re
    def tokens(text):
        return re.findall(r"\w+", text.casefold())
    hook = clip.get("hook_text") or ""
    quote = tokens(hook)
    def contains_quote(seg):
        spoken = tokens(seg["text"])
        return any(spoken[i:i+len(quote)] == quote for i in range(len(spoken)))
    from shorts_feedback import bonus, hook_traits, current_weights
    weights = current_weights(STATE_FOLDER)
    def confidence(seg):
        return sum(w["probability"] for w in seg["words"]) / len(seg["words"])
    choices = [(confidence(seg), seg["text"]) for seg in segments
               if 3 <= len(seg["words"]) <= 8 and len(seg["text"]) <= 65]
    match = next((seg for seg in segments if quote and contains_quote(seg)), None)
    if match:
        choices.insert(0, (confidence(match)+.04, hook))
    # A weak trend should not displace a clearly better transcribed phrase.
    def hook_score(choice):
        quality, text = choice
        return quality + max(-.1, min(.1, bonus(hook_traits(text), weights)))
    hook = max(choices, key=hook_score, default=(0, ""))[1]
    clip["hook_text"] = cc_publish.headline(hook, origin)
    return result



def render_highlight(video, out, c, transcript):
    homes = [os.getenv("PEAKCUT_HOME"), r"G:\AI assistant sakura\peakcut", r"F:\AI\assistant\peakcut"]
    home = next((Path(d) for d in homes if d and (Path(d) / "studio/render.py").exists()), None)
    if not home:
        raise RuntimeError("Set PEAKCUT_HOME to your PeakCut installation")
    if str(home) not in sys.path:
        sys.path.insert(0, str(home))
    from studio import render
    start, end = float(c["start"]), float(c["end"])
    if not 0 <= start < end <= ffprobe_duration(video) + .15 or end - start > 60.01:
        raise ValueError("Invalid highlight boundaries")
    words = caption_words(transcript, start, end)
    clip = dict(start=start, end=end, hook=c.get("hook_text") or "", layout="blur", style="bounce")
    name = f"clip_{int(c['id'])}_final"
    with tempfile.TemporaryDirectory(dir=out) as folder:
        work = Path(folder)
        src = video.resolve()
        if not has_audio(src):
            silent = work / "with_audio.mp4"
            run_ffmpeg(["-ss", str(start), "-i", str(src), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
                        "-t", str(end-start), "-c:v", "libx264", "-c:a", "aac", str(silent)])
            src = silent
            clip.update(start=0, end=end-start)
        result = render.render_clip(src, work, name, clip, words, *ffprobe_dimensions(src))
        final = work / result["file"]
        if (abs(ffprobe_duration(final) - (end-start)) > .25 or
                ffprobe_dimensions(final) != (1080, 1920) or not has_audio(final)):
            raise RuntimeError("Rendered highlight failed duration, size or audio validation")
        for ext in (".ass", ".jpg", ".mp4"):
            file = final.with_suffix(ext)
            file.replace(out / file.name)
        return out / final.name


def process_video(video, digest=None):
    digest = digest or sha256_of(video)
    # Never reuse stale pre-migration transcripts, clips, or approvals.
    out = OUTPUT_FOLDER / ("auto-" + digest[:20])
    out.mkdir(parents=True, exist_ok=True)
    transcript, choices = out / "transcript.json", out / "clips.json"
    if not transcript.exists():
        cmd_transcribe(argparse.Namespace(video=str(video), model=None, output=str(transcript)))
    if not choices.exists():
        cmd_analyze(argparse.Namespace(video=str(video), transcript=str(transcript), output=str(choices),
                                       local_only=os.getenv("MONITOR_USE_GEMINI") != "1"))
    analysis = json.loads(choices.read_bytes())
    clips = analysis["clips"]
    origin = {}
    if video.stem.startswith("live-"):
        metadata = STATE_FOLDER / "streams" / (video.stem[5:] + ".json")
        if metadata.exists():
            origin = json.loads(metadata.read_bytes())
    automatic = (cc_publish.enabled() and origin.get("auto_cc") is True and
                 origin.get("recording_sha") == digest and origin.get("license") == "creativeCommon" and
                 origin.get("game") in LIVE_GAMES and video.stem == "live-" + origin.get("id", ""))
    if origin:
        from highlights import rank
        from shorts_feedback import current_weights
        options = {}
        if automatic:
            options = dict(transcript=json.loads(transcript.read_bytes()), weights=current_weights(STATE_FOLDER))
        clips = rank(video, clips, analysis.get("analyzer"), ffprobe_duration(video), **options)
        if automatic:
            write_json(out / "ranked.json", clips)
        write_json(out / "selected.json", clips[:1] if automatic else clips)
    if automatic:
        clips = clips[:1]
        for c in clips:
            c["hook_text"] = cc_publish.headline(c.get("hook_text"), origin)
    if not clips:
        raise ValueError("No usable clips")
    rendered = []
    for c in sorted(clips, key=lambda c: c.get("viral_score", 0), reverse=True)[:3]:
        captions = json.loads(transcript.read_bytes())
        if automatic and captions.get("segments"):
            captions = refine_captions(video, c, captions, origin, out)
            from shorts_feedback import hook_traits
            c.setdefault("features", {}).update(hook_traits(c["hook_text"]))
            write_json(out / "selected.json", clips)
        final = render_highlight(video, out, c, captions)
        rendered.append((final, c))
    if sha256_of(video) != digest:
        raise RuntimeError("Input changed during rendering")
    for final, c in rendered:
        if automatic:
            from direct_youtube import captioned
            if not captioned(final.with_suffix(".ass")):
                log(f"Skipped uncaptioned clip: {final.name}")
                continue
            queue().register_public(final, digest, origin, c)
            continue
        queue().register(final, c.get("hook_text") or origin.get("title") or video.stem, digest,
                         origin=origin, analyzer=analysis.get("analyzer"), start=c["start"], end=c["end"])
    return len(rendered)


def record_live(entry, seconds):
    # Download into staging, then expose only a complete, bounded recording.
    import yt_dlp
    INPUT_FOLDER.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=INPUT_FOLDER) as tmp:
        opts = {"quiet": True, "noplaylist": True, "format": "b[height<=1080]/bv*[height<=1080]+ba",
                "socket_timeout": 15, "retries": 2, "extractor_retries": 2}
        if shutil.which("node"):
            opts["js_runtimes"] = {"node": {}}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(entry["url"], download=False)
        if not info.get("is_live"):
            raise ValueError("Stream is no longer live")
        sources = info.get("requested_formats") or [info]
        inputs = []
        for source in sources:
            inputs.extend(["-rw_timeout", "15000000", "-i", source["url"]])
        output = Path(tmp) / "bounded.mp4"
        command = ["ffmpeg", "-nostdin", "-v", "error", *inputs, "-map", "0:v:0",
                   "-map", f"{len(sources)-1}:a:0", "-t", str(seconds), "-fs", "536870912",
                   "-c:v", "copy", "-c:a", "aac", str(output)]
        try:
            status = subprocess.run(command, capture_output=True, timeout=seconds + 60)
        except subprocess.TimeoutExpired:
            raise TimeoutError("Recording exceeded wall-clock limit") from None
        if status.returncode:
            raise ValueError("Recording failed")
        if not 0 < ffprobe_duration(output) <= seconds + .5 or not has_audio(output):
            raise ValueError("Incomplete recording")
        ffprobe_dimensions(output)
        if entry.get("auto_cc"):
            if info.get("id") != entry["id"] or info.get("channel_id") != entry["channel_id"]:
                raise ValueError("Stream identity changed")
            write_json(STATE_FOLDER / "streams" / (entry["id"] + ".json"),
                       dict(entry, recording_sha=sha256_of(output)))
        output.replace(INPUT_FOLDER / ("live-" + entry["id"] + ".mp4"))


def finish_live(wait=False):
    fetched = load_fetched()
    for vid, job in list(LIVE_JOBS.items()):
        if wait or job.done():
            del LIVE_JOBS[vid]
            try:
                job.result()
                fetched[vid] = {"complete": True}
            except Exception as exc:
                log(f"Recording {vid} failed: {exc}")
                fetched[vid] = {"retry_at": time.time() + 300}
            write_json(FETCHED_FILE, fetched)


def poll_live(max_live):
    import re
    finish_live()
    if len(LIVE_JOBS) >= max_live:
        return
    fetched = load_fetched()
    INPUT_FOLDER.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(INPUT_FOLDER).free < 5 * 1024**3:
        log("Live recording paused: less than 5 GiB free")
        return
    if not cc_publish.enabled() and sum(j["status"] == "review" for _, j in queue().items()) >= 12:
        log("Live recording paused until you review some clips")
        return
    seconds = max(10, min(1800, int(os.getenv("LIVE_SECONDS", "90"))))
    schedule = STATE_FOLDER / "discovery.json"
    state = json.loads(schedule.read_bytes()) if schedule.exists() else {}
    games = sorted(LIVE_GAMES, key=lambda game: state.get(game, 0))
    for game in games:
        if len(LIVE_JOBS) >= max_live:
            break
        if state.get(game, 0) > time.time():
            continue
        try:
            if cc_publish.enabled():
                found = search_live(game, 35)
                eligible = cc_publish.sources(queue().session, [v["id"] for v in found], game)
                candidates = [dict(e, auto_cc=True) for e in eligible.values()]
                log(f"{game}: {len(candidates)} Creative Commons live results")
            else:
                candidates = search_live(game)
        except Exception as exc:
            log(f"{game} search failed: {type(exc).__name__}")
            candidates = []
        state[game] = time.time() + 300
        edition = "5|v" if game == "GTA 5" else "6|vi"
        for entry in candidates:
            vid = entry["id"]
            old = fetched.get(vid, {})
            if not re.search(rf"(?:gta|grand\s+theft\s+auto)[\s_-]*(?:{edition})\b",entry["title"],re.I):
                continue
            if not re.fullmatch(r"[\w-]{11}", vid) or vid in LIVE_JOBS or old.get("complete") or old.get("retry_at",0) > time.time():
                continue
            if (INPUT_FOLDER / ("live-" + vid + ".mp4")).exists():
                continue
            write_json(STATE_FOLDER / "streams" / (vid + ".json"), dict(entry, game=game))
            LIVE_JOBS[vid] = LIVE_POOL.submit(record_live, entry, seconds)
            state[game] = time.time() + 900
            log(f"Recording {game} for up to {seconds}s: {vid}")
            break
        write_json(schedule, state)


def alert_review():
    from review_inbox import notify
    def launch(count):
        exe = Path(sys.executable).with_name("pythonw.exe")
        subprocess.Popen([str(exe), str(ROOT / "review_inbox.py"), "--notify", str(count)],
                         cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
        log(f"Desktop alert launched for {count} new clip(s)")
    notify(queue(), STATE_FOLDER, launch)


LIVE_POOL = ThreadPoolExecutor(max_workers=2)
LIVE_JOBS = {}


def monitor_once():
    queue().flush()
    sync_upload_counts()
    failures = []
    if not INPUT_FOLDER.exists():
        return
    records = [r for r in load_state()["processed"] if r.get("pipeline") == 2]
    known = {r["hash"] for r in records}
    known_files = {r["path"]:r.get("file_signature") for r in records}
    for p in sorted(INPUT_FOLDER.iterdir()):
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            continue
        try:
            before = p.stat()
            if not before.st_size or known_files.get(str(p.resolve())) == [before.st_size, before.st_mtime_ns]:
                continue
            digest = sha256_of(p)
            if digest in known:
                continue
            time.sleep(2)
            if p.stat().st_mtime_ns != before.st_mtime_ns or p.stat().st_size != before.st_size:
                continue
            n = process_video(p, digest)
            cmd_mark_processed(argparse.Namespace(video=str(p.resolve()), clips_generated=n, clips_published=0, pipeline=2))
            known.add(digest)
            log(f"done {p.name}: {n} clips prepared")
            queue().flush()
        except (Exception, SystemExit) as e:
            failures.append(p.name)
            log(f"failed {p.name}: {e!r} (retry next cycle)")
    if failures:
        raise RuntimeError(f"Failed inputs: {failures}")


def sync_upload_counts():
    counts = {}
    for _, item in queue().items():
        if item["status"] == "confirmed":
            source = item["source"]
            counts[source] = counts.get(source, 0) + 1
    state = load_state()
    changed = False
    for r in state["processed"]:
        count = counts.get(r["hash"], 0)
        if r.get("pipeline") == 2 and count > r["clips_published"]:
            r["clips_published"] = count
            r["history"][-1]["clips_published"] = count
            changed = True
    if changed:
        save_state(state)


def run_loop(interval: int, max_live: int, once: bool = False) -> None:
    next_feedback = 0
    while True:
        if not once and cc_publish.enabled() and time.monotonic() >= next_feedback:
            next_feedback = time.monotonic() + 300
            try:
                from shorts_feedback import refresh
                analysis = refresh(queue(), STATE_FOLDER)
                if analysis:
                    log(f"YouTube feedback: {analysis}")
            except Exception as exc:
                log(f"YouTube feedback unavailable: {type(exc).__name__}")
        try:
            try:
                poll_live(min(max_live, 2))
                if once:
                    finish_live(wait=True)
            except Exception as exc:
                log(f"Live discovery unavailable: {type(exc).__name__}")
            monitor_once()
        except Exception as exc:
            log(f"cycle error: {exc!r}")
            if once:
                raise
        if once:
            return
        if os.name == "nt":
            try:
                alert_review()
            except Exception as exc:
                log(f"Review alert failed: {exc!r}")
        time.sleep(max(5, interval))


def cmd_monitor(args: argparse.Namespace) -> None:
    log(f"monitoring {INPUT_FOLDER} every {args.interval}s; live query '{LIVE_SEARCH_QUERY}'")
    run_loop(args.interval, args.max_live, args.once)


def quiet_windows_children():
    """Keep console helpers invisible in the dedicated pythonw service process."""
    if os.name != "nt":
        return
    # Apply at Popen construction so yt-dlp's subclasses and imported aliases
    # also inherit the setting. Leave explicit console/detached requests alone.
    import functools
    import inspect
    original = subprocess.Popen.__init__
    signature = inspect.signature(original)

    @functools.wraps(original)
    def quiet_init(self, *args, **kwargs):
        call = signature.bind(self, *args, **kwargs)
        flags = call.arguments.get("creationflags", 0)
        if not flags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
            call.arguments["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        original(*call.args, **call.kwargs)

    subprocess.Popen.__init__ = quiet_init


def cmd_serve(args: argparse.Namespace) -> None:
    quiet_windows_children()
    # pythonw has no console, so send all output to a log file.
    STATE_FOLDER.mkdir(parents=True, exist_ok=True)
    logf = SERVE_LOG.open("a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = logf
    log(f"serve started (pid {os.getpid()}) live={args.max_live} games={LIVE_GAMES}")
    run_loop(args.interval, args.max_live)


def _startup_dir() -> Path:
    # Per-user Startup folder: writable without Administrator rights.
    override = os.getenv("AUTOSHORTS_STARTUP_DIR")
    if override:
        return Path(override).expanduser()
    appdata = os.getenv("APPDATA")
    if not appdata:
        raise SystemExit("APPDATA is not set; cannot locate the Windows Startup folder")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def cmd_install(args: argparse.Namespace) -> None:
    startup = _startup_dir()
    launcher = startup / "autoshorts-serve.vbs"
    if getattr(args, "uninstall", False):
        if launcher.exists():
            launcher.unlink()
            print(f"removed {launcher}")
        else:
            print(f"not installed: {launcher}")
        return

    if not queue().ready():
        raise SystemExit("Autostart blocked until a private YouTube test is confirmed")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    cmd = f'"{exe}" "{ROOT / "autoshorts.py"}" serve'
    vbs = (
        'Set sh = CreateObject("WScript.Shell")\r\n'
        f'sh.Run "{cmd.replace(chr(34), chr(34) * 2)}", 0, False\r\n'
    )
    startup.mkdir(parents=True, exist_ok=True)
    launcher.write_text(vbs, encoding="utf-8")
    print(f"installed per-user startup launcher: {launcher}")
    print(f"it runs `serve` at logon; log: {SERVE_LOG}")
    print(f"remove it with: {sys.executable} {ROOT / 'autoshorts.py'} install --uninstall")


def cmd_search_live(args: argparse.Namespace) -> None:
    results = search_live(args.query or LIVE_SEARCH_QUERY, args.limit)
    print(json.dumps(results, indent=2, ensure_ascii=False))


# ---------- argparse ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="autoshorts")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("pick").set_defaults(func=cmd_pick)

    t = sub.add_parser("transcribe")
    t.add_argument("video")
    t.add_argument("--model", default=None)
    t.add_argument("--output", default=None)
    t.set_defaults(func=cmd_transcribe)

    a = sub.add_parser("analyze")
    a.add_argument("video")
    a.add_argument("--transcript", default=None)
    a.add_argument("--output", default=None)
    a.set_defaults(func=cmd_analyze)

    e = sub.add_parser("extract")
    e.add_argument("video")
    e.add_argument("--start", required=True)
    e.add_argument("--end", required=True)
    e.add_argument("--output", required=True)
    e.set_defaults(func=cmd_extract)

    h = sub.add_parser("hook")
    h.add_argument("video")
    h.add_argument("--text", required=True)
    h.add_argument("--duration", default="3")
    h.add_argument("--font", default=None)
    h.add_argument("--output", required=True)
    h.set_defaults(func=cmd_hook)

    pv = sub.add_parser("preview", help="extract a single frame so the agent can visually QA the hook")
    pv.add_argument("video", help="path to clip_<ID>_final.mp4")
    pv.add_argument("--at-time", type=float, default=1.0,
                    help="timestamp (s) within the hook window; default 1.0 (mid-hook)")
    pv.add_argument("--output", default=None,
                    help="override output path; default: preview_<clip_stem>.png next to the clip")
    pv.set_defaults(func=cmd_preview)

    pub = sub.add_parser("publish")
    pub.add_argument("video")
    pub.add_argument("--platforms", required=True, help="comma-separated: tiktok,instagram,youtube")
    pub.add_argument("--title", default="")
    pub.add_argument("--description", default="")
    pub.add_argument("--tiktok-title", default=None)
    pub.add_argument("--instagram-title", default=None)
    pub.add_argument("--youtube-title", default=None)
    pub.add_argument("--schedule", default=None, help="ISO-8601 like 2026-05-01T10:00:00")
    pub.add_argument("--timezone", default=None)
    pub.add_argument("--add-to-queue", action="store_true")
    pub.add_argument("--tiktok-mode", choices=["draft", "direct"], default="draft",
                     help="draft → MEDIA_UPLOAD (lands in TikTok inbox), direct → DIRECT_POST")
    pub.add_argument("--tiktok-privacy", default="PUBLIC_TO_EVERYONE",
                     help="PUBLIC_TO_EVERYONE | MUTUAL_FOLLOW_FRIENDS | FOLLOWER_OF_CREATOR | SELF_ONLY")
    pub.add_argument("--dry-run", action="store_true")
    pub.add_argument("--clip-id", type=int, default=None,
                     help="for learning loop: the id from clips.json")
    pub.add_argument("--hook-text", default=None,
                     help="for learning loop: the on-screen hook overlay text")
    pub.add_argument("--viral-score", type=int, default=None,
                     help="for learning loop: Gemini's viral_score 1-10")
    pub.add_argument("--reason", default=None,
                     help="for learning loop: Gemini's reason explaining why this clip is viral")
    pub.add_argument("--video-source", default=None,
                     help="for learning loop: source video filename (e.g. larry-openclaw.mp4)")
    pub.set_defaults(func=cmd_publish)

    m = sub.add_parser("mark-processed")
    m.add_argument("video")
    m.add_argument("--clips-generated", type=int, default=0)
    m.add_argument("--clips-published", type=int, default=0)
    m.set_defaults(func=cmd_mark_processed)

    sub.add_parser("list-processed").set_defaults(func=cmd_list_processed)

    learn = sub.add_parser("learn", help="weekly: pull analytics, find winners/losers, refresh HOT.md")
    learn.add_argument("--soak-days", type=int, default=7,
                       help="ignore posts younger than this (analytics not mature)")
    learn.add_argument("--max-age-days", type=int, default=90,
                       help="ignore posts older than this (stale)")
    learn.add_argument("--top-pct", type=float, default=0.20)
    learn.add_argument("--bottom-pct", type=float, default=0.20)
    learn.add_argument("--weight-views", type=float, default=0.6)
    learn.add_argument("--weight-engagement", type=float, default=0.4)
    learn.set_defaults(func=cmd_learn)

    reflect = sub.add_parser("reflect", help="post-publish: extract qualitative patterns from approved vs rejected hooks")
    reflect.add_argument("--window-days", type=int, default=30,
                         help="how far back to look for candidates and approvals")
    reflect.set_defaults(func=cmd_reflect)

    mon = sub.add_parser("monitor", help="watch INPUT_FOLDER, auto-process new videos, auto-fetch live streams")
    mon.add_argument("--interval", type=int, default=300, help="seconds between checks")
    mon.add_argument("--max-live", type=int, default=0, help="max concurrent live downloads")
    mon.add_argument("--once", action="store_true", help="run one cycle and exit")
    mon.set_defaults(func=cmd_monitor)

    sv = sub.add_parser("serve", help="run monitor in the background, logging to state/serve.log")
    sv.add_argument("--interval", type=int, default=30)
    sv.add_argument("--max-live", type=int, default=int(os.getenv("LIVE_SLOTS", "0")))
    sv.set_defaults(func=cmd_serve)

    inst = sub.add_parser("install", help="register serve to start at logon (per-user, no admin needed)")
    inst.add_argument("--uninstall", action="store_true", help="remove the startup launcher")
    inst.set_defaults(func=cmd_install)

    sl = sub.add_parser("search-live", help="search YouTube for live streams")
    sl.add_argument("--query", default=None)
    sl.add_argument("--limit", type=int, default=10)
    sl.set_defaults(func=cmd_search_live)
    for name in ("review", "uploads", "approve"):
        command = sub.add_parser(name)
        if name == "approve":
            command.add_argument("video", type=Path)
            command.add_argument("--privacy", choices=["private", "public"], required=True)
            command.add_argument("--title")
        command.set_defaults(func=cmd_queue)

    return p


def main() -> None:
    args = build_parser().parse_args()
    if args.cmd in ("serve", "monitor"):
        STATE_FOLDER.mkdir(parents=True, exist_ok=True)
        with FileLock(str(STATE_FOLDER / "monitor.lock"), timeout=0):
            args.func(args)
    else:
        args.func(args)


if __name__ == "__main__":
    main()
