"""Speech-to-text and OCR for many reels at once.

macOS 26+ on Apple silicon: native/reelkit.swift (Apple SpeechAnalyzer + Vision), compiled on first
use. Anywhere else, or with REEL_ENGINE=python: mlx-whisper + RapidOCR, one reel at a time.

Both functions take {id: path(s)} and yield (id, result, error) as each reel finishes.
"""
import hashlib, json, os, platform, re, shutil, subprocess, sys, threading
from config import DATA, ROOT, WHISPER_MODEL

SRC = ROOT / "native" / "reelkit.swift"


def reelkit():
    """Path to the compiled helper, or None when this machine can't run it."""
    if os.environ.get("REEL_ENGINE") == "python" or platform.system() != "Darwin" \
            or platform.machine() != "arm64" or int(platform.mac_ver()[0].split(".")[0] or 0) < 26:
        return None
    out = DATA.parent / "bin" / f"reelkit-{hashlib.sha256(SRC.read_bytes()).hexdigest()[:12]}"
    if out.exists():
        return out
    if not shutil.which("swiftc"):
        print("swiftc not found (xcode-select --install); using the slower Python engines", file=sys.stderr)
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    r = subprocess.run(["swiftc", "-O", "-parse-as-library", str(SRC), "-o", str(tmp)], capture_output=True, text=True)
    if r.returncode:
        print("reelkit did not compile; using the slower Python engines\n" + r.stderr[-800:], file=sys.stderr)
        return None
    tmp.rename(out)
    return out


def _kit(jobs, width):
    p = subprocess.Popen([str(reelkit()), str(width)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def feed():
        for j in jobs:
            p.stdin.write(json.dumps(j) + "\n")
        p.stdin.close()
    threading.Thread(target=feed, daemon=True).start()
    seen = set()
    for line in p.stdout:
        o = json.loads(line)
        seen.add(o["id"])
        yield o
    p.wait()
    for j in jobs:                       # a crash must surface as errors, not as silent gaps
        if j["id"] not in seen:
            yield {"id": j["id"], "error": f"reelkit exited {p.returncode} before this reel"}


def speech(wavs: dict):
    """{id: wav} -> (id, [{t, text, conf}], error)"""
    if not wavs:
        return
    if reelkit():
        for o in _kit([{"id": k, "audio": str(v)} for k, v in wavs.items()], 6):
            yield o["id"], o.get("segments") or [], o.get("error")
        return
    import mlx_whisper
    for k, v in wavs.items():
        try:
            r = mlx_whisper.transcribe(str(v), path_or_hf_repo=WHISPER_MODEL, language="en")
            yield k, [{"t": round(s["start"], 1), "text": s["text"].strip(),
                       "conf": round(2.718 ** s["avg_logprob"], 2)} for s in r["segments"]], None
        except Exception as e:
            yield k, [], repr(e)


def ocr(images: dict):
    """{id: [jpg, ...]} -> (id, [unique on-screen lines], error)"""
    if not images:
        return
    if reelkit():
        for o in _kit([{"id": k, "images": [str(p) for p in v]} for k, v in images.items()], 8):
            yield o["id"], dedupe(x for f in o.get("ocr") or [] for x in f), o.get("error")
        return
    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR()
    for k, v in images.items():
        yield k, dedupe(t for p in v for _b, t, score in engine(str(p))[0] or [] if float(score) >= 0.6), None


def dedupe(lines):
    """Captions burned into the video repeat across frames; keep each line once."""
    seen, out = set(), []
    for t in lines:
        key = re.sub(r"\W", "", t.lower())
        if len(key) > 2 and key not in seen:
            seen.add(key)
            out.append(t)
    return out
