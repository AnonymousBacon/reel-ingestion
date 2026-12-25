"""Instagram access. Only ever opens the saved-collection pages and their feeds (hard rule 1).

  python ig.py login                    # opens a window; you log in yourself (never automated)
  python ig.py collections              # prints name -> URL for every saved collection (for config.yaml)
  python ig.py sync                     # every collection in config.yaml
  python ig.py sync "cool cs" "gym"     # only these ("all saved" needs ingest_all_saved: true)

Per reel it saves meta.json, audio.m4a and frame_N.jpg, or img_N.jpg for photos.

Exit codes: 0 ok, 3 login/challenge needed, 4 rate-limited, 5 feed unavailable. On any of them, stop and ask the user.
"""
import json, re, ssl, subprocess, sys, tempfile, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import certifi
from playwright.sync_api import sync_playwright
from media import streams, safe_cdn
from config import (COLLECTIONS, PROFILE, DATA, SYNC, VAULT, IG_APP_ID, REQUEST_GAP_S, MAX_NEW_PER_RUN,
                    INSTAGRAM_USER, ALL_SAVED, DOWNLOADS, allowed, code_dir, slug)

TLS = ssl.create_default_context(cafile=certifi.where())


def synced_codes() -> set:
    """Reels that already have a note, from the sync log and from the notes themselves."""
    log = json.loads(SYNC.read_text()) if SYNC.exists() else {}
    codes = {c for v in log.get("synced", {}).values() for c in v.get("codes", [])}
    for p in (VAULT / "Reels").glob("*.md"):
        if m := re.search(r"^code: ['\"]?([A-Za-z0-9_-]+)", p.read_text(encoding="utf-8"), re.M):
            codes.add(m.group(1))
    return codes


def open_ctx(p, headless=False, offscreen=True):
    # Always a real (headed) window: headless Chromium sends "HeadlessChrome" in its user agent,
    # and Instagram responds by dropping the saved session (sessionid cookie).
    # offscreen=True opens that window outside the screen so it never lands on top of the user's work;
    # `login` passes offscreen=False because the user has to see it.
    args = ["--window-position=-3000,-3000"] if offscreen else []
    return p.chromium.launch_persistent_context(str(PROFILE), headless=headless, args=args,
                                                viewport={"width": 1200, "height": 900})


def blocked(page) -> bool:
    u = page.url
    return "accounts/login" in u or "challenge" in u or "two_factor" in u


def cmd_login():
    with sync_playwright() as p:
        ctx = open_ctx(p, headless=False, offscreen=False)
        page = ctx.new_page()
        page.goto("https://www.instagram.com/accounts/login/")
        print("Log in in the browser window (including 2FA). Waiting up to 10 min…", flush=True)
        for _ in range(300):
            if any(c["name"] == "sessionid" for c in ctx.cookies()):
                print("Logged in; profile saved.")
                ctx.close()
                return
            time.sleep(2)
        ctx.close()
        sys.exit(3)


def cmd_collections():
    """Open only <user>/saved/ and print every collection link on it."""
    if not INSTAGRAM_USER:
        raise SystemExit("Set instagram_user in config.yaml first.")
    base = f"https://www.instagram.com/{INSTAGRAM_USER}/saved/"
    with sync_playwright() as p:
        ctx = open_ctx(p)
        page = ctx.new_page()
        page.goto(base, wait_until="domcontentloaded")
        time.sleep(3)
        if blocked(page):
            print("Instagram wants a login/challenge. Run: python ig.py login"); sys.exit(3)
        links, still = {}, 0
        while still < 4:                 # the page loads about 10 collections at a time
            before = len(links)
            links |= dict(page.eval_on_selector_all(
                f'main a[href*="/{INSTAGRAM_USER}/saved/"]',
                "els => els.map(e => [e.getAttribute('href'), (e.innerText || '').trim()])"))
            still = still + 1 if len(links) == before else 0
            page.mouse.move(600, 500); page.mouse.wheel(0, 4000)
            time.sleep(1.2)
        ctx.close()
    seen = {}
    for href, text in links.items():
        m = re.search(rf"/{re.escape(INSTAGRAM_USER)}/saved/([^/]+)/(\d+)/?", href or "")
        if m:
            name = (text.splitlines()[0] if text else m.group(1).replace("-", " ")).strip()
            if name in seen:              # two collections can share a name
                name = f"{name} {sum(k.split(' (')[0] == name for k in seen) + 1}"
            seen[name] = "https://www.instagram.com" + m.group(0).rstrip("/") + "/"
    print("collections:")
    for name, url in seen.items():
        print(f"  {name}: {url}")


def api_get(page, path):
    """GET an Instagram web-API path from inside the logged-in page (cookies apply)."""
    r = page.evaluate("""async ([path, app]) => {
        const r = await fetch(path, {headers: {'x-ig-app-id': app}, credentials: 'include'});
        return {status: r.status, text: await r.text()};
    }""", [path, IG_APP_ID])
    time.sleep(REQUEST_GAP_S)
    if r["status"] == 429:
        print(f"429 rate-limited on {path}; stopping."); sys.exit(4)
    try:
        return json.loads(r["text"])
    except Exception:
        return {"_status": r["status"]}


def get_bytes(url, tries=3):
    """Download one CDN file. The URL carries its own signature, so no cookies are sent."""
    for t in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60, context=TLS) as r:
                return r.read()
        except Exception as e:
            if t == tries - 1:
                print(f"  download failed: {type(e).__name__}", file=sys.stderr, flush=True)
            time.sleep(2 ** t)
    return None


def grab_frames(d, url, duration):
    """3-8 evenly spaced frames. One download of the smallest usable stream plus one local ffmpeg run
    is about 5x quicker than seeking the remote file once per frame. The video itself is not kept."""
    if any(d.glob("frame_*.jpg")):
        return True
    body = get_bytes(url)
    if not body:
        return False
    n = max(3, min(8, round(duration / 8)))
    with tempfile.TemporaryDirectory(prefix="reel-") as tmp:
        v = Path(tmp) / "v.mp4"
        v.write_bytes(body)
        cmd = ["ffmpeg", "-v", "error", "-y"]
        for i in range(n):          # seeking a local file jumps to each frame instead of decoding everything
            cmd += ["-ss", f"{duration * (i + 0.5) / n:.2f}", "-i", str(v)]
        for i in range(n):
            cmd += ["-map", f"{i}:v", "-frames:v", "1", "-vf", "scale=720:-2", str(d / f"frame_{i}.jpg")]
        subprocess.run(cmd, capture_output=True)
    return any(d.glob("frame_*.jpg"))


def save_media(code, item):
    """Fetch one reel's audio and frames, or its photos. Returns what is still missing; the next sync retries it."""
    d = code_dir(code)
    audio, video = streams(item)
    failed = []
    if audio and not (d / "audio.m4a").exists():
        b = get_bytes(audio)
        (d / "audio.m4a").write_bytes(b) if b else failed.append("audio")
    if video and not grab_frames(d, video, float(item.get("video_duration") or 0)):
        failed.append("frames")
    if not audio and not video:   # photo or carousel
        for j, m in enumerate(item.get("carousel_media") or [item]):
            c = m.get("image_versions2", {}).get("candidates", [])
            url = safe_cdn(c[0]["url"]) if c else None
            if url and not (d / f"img_{j}.jpg").exists():
                b = get_bytes(url)
                (d / f"img_{j}.jpg").write_bytes(b) if b else failed.append(f"img_{j}")
    return code, failed


def feed_path(collection):
    if collection == ALL_SAVED:      # no collections: page through every saved post instead
        return "/api/v1/feed/saved/posts/"
    return f"/api/v1/feed/collection/{COLLECTIONS[collection].rstrip('/').rsplit('/', 1)[-1]}/posts/"


def cmd_sync(*collections):
    """List every collection's feed in one browser session (~20 reels per request, one request a
    second), while media files download in the background. Returns {code: collection} for new reels."""
    collections = collections or tuple(COLLECTIONS)
    for c in collections: allowed(c)
    done, taken = synced_codes(), {}
    state_p = DATA / "sync_state.json"
    state = json.loads(state_p.read_text()) if state_p.exists() else {}
    jobs, capped = [], []
    DATA.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p, ThreadPoolExecutor(DOWNLOADS) as pool:
        ctx = open_ctx(p)
        page = ctx.new_page()
        page.goto(COLLECTIONS[collections[0]], wait_until="domcontentloaded")   # cookies + origin
        time.sleep(2)
        if blocked(page):
            print("Instagram wants a login/challenge. Run: python ig.py login"); sys.exit(3)
        for collection in collections:
            queue, max_id, pages, seen = [], "", 0, 0
            finished_before = state.get(collection, {}).get("reached_end", False)
            while True:
                data = api_get(page, feed_path(collection) + (f"?max_id={max_id}" if max_id else ""))
                pages += 1
                if "items" not in data:
                    print(f"{collection}: feed unavailable (HTTP {data.get('_status')}). Stopping."); sys.exit(5)
                fresh = 0
                for wrapper in data["items"]:
                    item = wrapper.get("media", wrapper)
                    code, seen = item.get("code"), seen + 1
                    if not code or code in done or code in taken:
                        continue
                    fresh += 1
                    taken[code] = collection
                    queue.append(code)
                    item["_collection"] = collection
                    (code_dir(code) / "meta.json").write_text(json.dumps(item))
                    jobs.append(pool.submit(save_media, code, item))
                max_id = data.get("next_max_id")
                end = not data.get("more_available") or not max_id
                # Saves come newest first, so an all-known page means the rest is known too, but only
                # if an earlier run got to the bottom. A run cut short by the cap leaves older reels unseen.
                if end or (fresh == 0 and finished_before):
                    state[collection] = {"reached_end": True}
                    break
                if len(queue) >= MAX_NEW_PER_RUN:
                    state[collection] = {"reached_end": False}
                    capped.append(collection)
                    break
            (DATA / f"queue_{slug(collection)}.json").write_text(
                json.dumps({"collection": collection, "codes": queue}, indent=1))
            print(f"{collection}: {len(queue)} new of {seen} listed, {pages} request(s)", flush=True)
        ctx.close()
        missing = {c: bad for c, bad in (j.result() for j in jobs) if bad}
    state_p.write_text(json.dumps(state, indent=1))
    if missing:
        print(f"{len(missing)} reel(s) with missing files (the next sync retries them): {missing}")
    if capped:
        print(f"STOPPED AT max_new_per_run={MAX_NEW_PER_RUN} in {capped}: confirm with the user, then run again.")
    return taken


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    {"login": cmd_login, "collections": cmd_collections, "sync": lambda: cmd_sync(*args)}.get(
        cmd, lambda: print(__doc__))()
