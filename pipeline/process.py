"""Fetched reels -> brief.json, the one file per reel that the note writer reads. No LLM tokens.

  python process.py            # every queued reel in every collection
  python process.py "cool cs"  # one collection

Speech and OCR run at the same time over all reels; GitHub lookups go out as one batched query.
"""
import json, re, subprocess, sys, tempfile, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
import engines
from config import COLLECTIONS, DATA, allowed, slug

URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
GH_RE = re.compile(r"github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+)")
SLUG_RE = re.compile(r"(?<![\w/.])([A-Za-z0-9][A-Za-z0-9-]{1,38}/[A-Za-z0-9_.-]{2,100})(?![\w/])")


def queued(collections):
    """{code: collection} for every fetched reel waiting in the queues."""
    out = {}
    for c in collections:
        q = DATA / f"queue_{slug(c)}.json"
        for code in json.loads(q.read_text())["codes"] if q.exists() else []:
            if (DATA / code / "meta.json").exists():
                out.setdefault(code, c)
    return out


def to_wav(code, tmp):
    src, wav = DATA / code / "audio.m4a", Path(tmp) / f"{code}.wav"
    if not src.exists():
        return None
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vn", "-ar", "16000", "-ac", "1", str(wav)],
                       capture_output=True)
    return wav if r.returncode == 0 and wav.exists() else None


def images(code):
    d = DATA / code
    return sorted(d.glob("img_*.jpg")) or sorted(d.glob("frame_*.jpg"))


def slugs_in(caption, text, lines):
    """(explicit, guessed) owner/repo names: explicit ones came after github.com/."""
    explicit = {s.rstrip(".").removesuffix(".git") for s in GH_RE.findall("\n".join([caption, text, *lines]))}
    guessed = {s.rstrip(".") for s in SLUG_RE.findall("\n".join([caption, *lines])) if not re.search(r"^\d+/|/\d+$", s)}
    return explicit, guessed - explicit


def gh_repos(slugs):
    """{slug: repo info} for the slugs that exist, 50 per GraphQL request."""
    slugs, out = sorted(slugs), {}
    for i in range(0, len(slugs), 50):
        part = slugs[i:i + 50]
        q = "{" + " ".join(
            f'r{j}: repository(owner: {json.dumps(s.split("/")[0])}, name: {json.dumps(s.split("/")[1])}) '
            "{nameWithOwner url stargazerCount description isArchived pushedAt licenseInfo{spdxId}}"
            for j, s in enumerate(part)) + "}"
        r = subprocess.run(["gh", "api", "graphql", "-f", f"query={q}"], capture_output=True, text=True)
        try:                              # missing repos make gh exit 1, but the found ones are still in stdout
            data = json.loads(r.stdout).get("data") or {}
        except ValueError:
            print(f"GitHub lookup failed: {r.stderr.strip()[:200]}", file=sys.stderr)
            continue
        for j, s in enumerate(part):
            if v := data.get(f"r{j}"):
                out[s] = {"full_name": v["nameWithOwner"], "html_url": v["url"], "stars": v["stargazerCount"],
                          "description": v["description"], "archived": v["isArchived"], "pushed_at": v["pushedAt"],
                          "license": (v["licenseInfo"] or {}).get("spdxId")}
    return out


def make_brief(code, collection, segs, lines, repos):
    meta = json.loads((DATA / code / "meta.json").read_text())
    dur = float(meta.get("video_duration") or 0)
    caption = (meta.get("caption") or {}).get("text") or ""
    text = " ".join(s["text"] for s in segs)
    music = (meta.get("clips_metadata") or {}).get("music_info") or {}
    explicit, guessed = slugs_in(caption, text, lines)
    # "and/or" can be a real repo, so a name without github.com/ in front needs some stars to count.
    found = [repos[s] for s in sorted(explicit | guessed) if s in repos and (s in explicit or repos[s]["stars"] >= 50)]
    brief = {
        "code": code, "collection": collection,
        "creator": "@" + meta["user"]["username"], "creator_name": meta["user"].get("full_name"),
        "posted": datetime.fromtimestamp(meta["taken_at"], timezone.utc).strftime("%Y-%m-%d"),
        "duration_s": int(dur), "likes": meta.get("like_count"), "comments": meta.get("comment_count"),
        "music": (music.get("music_asset_info") or {}).get("title"),
        "is_video": bool(dur), "caption": caption, "transcript": text, "segments": segs, "ocr": lines[:80],
        "frames": [p.name for p in images(code)],
        "urls": sorted({u.rstrip(".,;:!?") for u in URL_RE.findall("\n".join([caption, text, *lines]))}),
        "verified_repos": found,
    }
    tmp = DATA / code / "brief.tmp"
    tmp.write_text(json.dumps(brief, indent=1, ensure_ascii=False))
    tmp.rename(DATA / code / "brief.json")


def run(codes: dict, on_ready=lambda codes: None):
    """Build every missing brief. `on_ready(codes)` gets each finished group while the rest still run."""
    ready = [c for c in codes if (DATA / c / "brief.json").exists()]
    todo = [c for c in codes if c not in set(ready)]
    if ready:
        on_ready(ready)
    segs, lines, errors, lock = {}, {}, {}, threading.Lock()
    waiting, flush = [], []

    def finish(group):
        want = set()
        for c in group:
            cap = (json.loads((DATA / c / "meta.json").read_text()).get("caption") or {}).get("text") or ""
            want |= set().union(*slugs_in(cap, " ".join(s["text"] for s in segs[c]), lines[c]))
        repos = gh_repos(want)
        for c in group:
            make_brief(c, codes[c], segs[c], lines[c], repos)
        on_ready(group)

    def arrived(c):
        with lock:
            if c in segs and c in lines:
                waiting.append(c)
            group = waiting[:] if len(waiting) >= 24 else []
            if group:
                waiting.clear()
        if group:
            flush.append(finisher.submit(finish, group))

    def hear(tmp):
        with ThreadPoolExecutor(8) as ex:
            wavs = dict(zip(todo, ex.map(lambda c: to_wav(c, tmp), todo)))
        for c in [c for c, w in wavs.items() if not w]:
            segs[c] = []
            arrived(c)
        for c, s, err in engines.speech({c: w for c, w in wavs.items() if w}):
            if err: errors[c] = err
            segs[c] = s
            arrived(c)

    def read():
        for c, ls, err in engines.ocr({c: images(c) for c in todo}):
            if err: errors[c] = err
            lines[c] = ls
            arrived(c)

    with tempfile.TemporaryDirectory(prefix="reels-") as tmp, ThreadPoolExecutor(2) as finisher:
        with ThreadPoolExecutor(2) as ex:
            for f in as_completed([ex.submit(hear, tmp), ex.submit(read)]):
                f.result()
        if waiting:
            flush.append(finisher.submit(finish, waiting[:]))
        for f in flush:
            f.result()
    if errors:
        print(f"{len(errors)} reel(s) with a speech or OCR error: {errors}", file=sys.stderr)
    return errors


if __name__ == "__main__":
    names = sys.argv[1:] or list(COLLECTIONS)
    for n in names: allowed(n)
    codes = queued(names)
    run(codes, lambda g: print(f"{len(g)} briefs ready", flush=True))
    print(f"{len(codes)} reel(s) processed")
