"""The only stage that spends Claude tokens. Each call is `claude -p` with no tools, so text written
by strangers can't make it run, read or fetch anything; it can only fill in a JSON form. `links` may
search the web, so it is given resource names only, and this script opens every URL it returns.

  python notes.py write          # briefs without a note -> note.json
  python notes.py links          # official pages for named resources that came without a URL -> links.json
  python notes.py resort         # re-topic, re-score and add actions to notes already in the vault -> resort.json
  python notes.py weave          # connections between reels -> threads.json
"""
import json, re, ssl, subprocess, sys, tempfile, threading, time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse
import certifi
from config import (DATA, EFFORTS, NOTE_CALLS, NOTE_MODEL, RELEVANCE, TOPIC_DESCRIPTIONS, USER_PROFILE)

PROMPTS = Path(__file__).parent / "prompts"
S, N = {"type": "string"}, {"type": "integer"}


def arr(x): return {"type": "array", "items": x}
def obj(**k): return {"type": "object", "properties": k, "required": list(k), "additionalProperties": False}


ACTIONS = arr(obj(do=S, minutes=N, done_when=S))
REL = {"type": "integer", "enum": [1, 2, 3]}
_total = {"cost": 0.0, "calls": 0}
_lock = threading.Lock()
_slots = threading.Semaphore(NOTE_CALLS)      # shared by every caller, so stages that overlap stay within the limit


class LimitReached(Exception):
    pass


def ask(system, payload, schema, tools="", timeout=600):
    cmd = ["claude", "-p", "--model", NOTE_MODEL, "--tools", tools, *(["--allowed-tools", tools] if tools else []),
           "--strict-mcp-config", "--setting-sources", "",
           "--no-session-persistence", "--output-format", "json", "--system-prompt", system,
           "--json-schema", json.dumps(schema)]
    with _slots:
        r = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False), capture_output=True, text=True,
                           timeout=timeout, cwd=tempfile.gettempdir())
    try:
        o = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    with _lock:
        _total["cost"] += o.get("total_cost_usd") or 0
        _total["calls"] += 1
    if o.get("is_error") or not o.get("structured_output"):
        msg = str(o.get("result"))[:300]
        raise LimitReached(msg) if re.search(r"limit|quota|log ?in|credit", msg, re.I) else RuntimeError(msg)
    return o["structured_output"]


def in_batches(items, size, one_batch, label):
    """Run one_batch(items) -> set of finished codes in parallel. Unfinished items get one solo retry."""
    parts = [items[i:i + size] for i in range(0, len(items), size)]
    stop = threading.Event()

    def go(part):
        if stop.is_set():
            return part
        try:
            got = one_batch(part)
            return [x for x in part if x["code"] not in got]
        except LimitReached as e:
            stop.set()
            print(f"Claude stopped answering: {e}", file=sys.stderr)
        except Exception as e:
            print(f"{label}: a batch of {len(part)} failed: {e}", file=sys.stderr)
        return part
    with ThreadPoolExecutor(NOTE_CALLS) as ex:
        left = [x for r in ex.map(go, parts) for x in r]
        if left and not stop.is_set():
            left = [x for r in ex.map(go, [[x] for x in left]) for x in r]
    if left:
        print(f"{label}: {len(left)} not finished, run again to retry: {[x['code'] for x in left]}", file=sys.stderr)
    return left


def rubric():
    return ("\n\nUser profile:\n" + USER_PROFILE + "\n\nRelevance rubric:\n" + RELEVANCE + "\n\nAllowed topics:\n" +
            "\n".join(f"- {t}: {d}" for t, d in TOPIC_DESCRIPTIONS.items()))


def note_system():
    import vault
    steps = {}
    for name, goal in vault.playbooks().items():
        body = (vault.PATHS / f"{name}.md").read_text(encoding="utf-8")
        steps[name] = goal + "".join("\n    " + re.sub(r"\s*→.*", "", l)[:160]
                                     for l in body.splitlines() if "[ ]" in l or "[x]" in l)
    return ((PROMPTS / "note.md").read_text() + rubric() +
            "\n\nPlaybooks (goal, then steps already in it):\n" + "\n".join(f"- {k}: {v}" for k, v in steps.items()) +
            "\n\nKnown tools: " + ", ".join(sorted(p.stem for p in vault.TOOL_DIR.glob("*.md"))) +
            "\n\nExisting titles: " + "; ".join(sorted(p.stem for p in vault.REELS.glob("*.md"))))


NOTE = obj(code=S, title=S, what=S, topics=arr(S), relevance=REL, effort={"type": "string", "enum": EFFORTS}, cost=S,
           tldr=S, showcasing=obj(what=S, who=S, when=S, where=S, why=S), for_you=arr(S), actions=ACTIONS,
           links=arr(obj(name=S, url=S)), missing=arr(S), setup=arr(S), watch_out=arr(S), on_screen=arr(S),
           tools=arr(S), playbook=S, playbook_step=S, playbook_skip=S, proposed_playbook=S,
           fixes=arr(obj(heard=S, actual=S, source=S)))


def write(codes, system=None):
    """brief.json -> note.json for every code that has no note yet."""
    system = system or note_system()
    todo = []
    for c in codes:
        if (DATA / c / "brief.json").exists() and not (DATA / c / "note.json").exists():
            b = json.loads((DATA / c / "brief.json").read_text())
            todo.append({k: b[k] for k in ("code", "collection", "creator", "creator_name", "posted", "duration_s",
                                           "music", "caption", "transcript", "ocr", "urls", "verified_repos")})
            todo[-1]["transcript"] = b["transcript"][:9000]

    def batch(part):
        want, got = {x["code"] for x in part}, set()
        for n in ask(system, {"reels": part}, obj(notes=arr(NOTE)))["notes"]:
            if n["code"] in want:
                (DATA / n["code"] / "note.json").write_text(json.dumps(n, indent=1, ensure_ascii=False))
                got.add(n["code"])
        return got
    return in_batches(todo, 4, batch, "notes")


def opens(name, url):
    """True when the page answers over public https and mentions the resource, so a guessed URL can't get in."""
    host = urlparse(url).hostname or ""
    if not url.startswith("https://") or "." not in host or re.fullmatch(r"[\d.:]+", host):
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context(cafile=certifi.where())) as r:
            page = r.read(400_000).decode("utf-8", "ignore").lower()
    except Exception:
        return False
    words = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if len(w) > 2]
    return bool(words) and sum(w in page for w in words) >= max(1, len(words) * 0.6)


def links(codes):
    """Relevance-3 notes that name a resource without a URL -> links.json. Returns the codes that got one."""
    todo = []
    for c in codes:
        p = DATA / c / "note.json"
        n = json.loads(p.read_text()) if p.exists() else {}
        if n.get("missing") and int(n["relevance"]) == 3 and not (DATA / c / "links.json").exists():
            todo.append({"code": c, "topic": n["title"], "resources": n["missing"][:4]})

    def batch(part):
        want, got = {x["code"] for x in part}, set()
        for r in ask((PROMPTS / "links.md").read_text(), {"reels": part},
                     obj(reels=arr(obj(code=S, links=arr(obj(name=S, url=S))))), tools="WebSearch")["reels"]:
            if r["code"] in want:
                good = [l for l in r["links"] if opens(l["name"], l["url"])]
                (DATA / r["code"] / "links.json").write_text(json.dumps({"links": good}, indent=1, ensure_ascii=False))
                got.add(r["code"])
        return got
    in_batches(todo, 2, batch, "links")
    return [x["code"] for x in todo if (DATA / x["code"] / "links.json").exists()]


def resort():
    """Vault notes that have no actions yet -> resort.json, which `vault.py resort` applies."""
    import vault
    out_p = DATA / "resort.json"
    out = json.loads(out_p.read_text()) if out_p.exists() else {}
    todo = []
    for p in vault.REELS.glob("*.md"):
        fm, body = vault.front(p)
        if fm.get("code") in out or vault.ACTIONS_HEAD in body:
            continue
        head, _, quoted = body.partition("> [!quote]- Caption")
        todo.append({"code": fm["code"], "collection": fm["collection"], "topics": fm["topics"],
                     "note": head[:3500], "caption_and_transcript": quoted[:3500]})

    def batch(part):
        want, got = {x["code"] for x in part}, set()
        for n in ask((PROMPTS / "resort.md").read_text() + rubric(), {"notes": part},
                     obj(notes=arr(obj(code=S, topics=arr(S), relevance=REL, actions=ACTIONS))))["notes"]:
            if n["code"] in want:
                with _lock:
                    out[n["code"]] = n
                got.add(n["code"])
        return got
    left = in_batches(todo, 8, batch, "resort")
    out_p.write_text(json.dumps(out, indent=1, ensure_ascii=False))
    return left


def weave():
    """One call that sees every reel at once -> threads.json. After the first time, only new reels start threads."""
    import vault
    rows, old = vault.reel_rows(), vault.threads()
    seen_p = DATA / "woven.json"
    seen = set(json.loads(seen_p.read_text())) if seen_p.exists() else set()
    new = {r["code"] for r in rows} - seen
    if not new:
        return []
    lines = [f"{'*' if seen and r['code'] in new else ''}{r['code']} | {r['title']} | {', '.join(r['topics'])} | "
             f"{r['what']} | {'; '.join(a['do'] for a in r['actions'])[:300]}"
             for r in rows if r["actions"] or r["relevance"] > 1]
    thread = obj(name=S, area=S, why=S, do=arr(S), first_step=S, minutes=N, done_when=S, priority=REL,
                 reels=arr(obj(code=S, adds=S)))
    got = ask((PROMPTS / "weave.md").read_text() + rubric(),
              {"existing_threads": [t["name"] for t in old], "reels": lines}, obj(threads=arr(thread)))["threads"]
    known, good = {r["code"] for r in rows}, []
    for t in got:
        t["reels"] = [r for r in t["reels"] if r["code"].lstrip("*") in known]
        for r in t["reels"]: r["code"] = r["code"].lstrip("*")
        if len({r["code"] for r in t["reels"]}) >= 2 and t["do"]:
            good.append(t)
    (DATA / "threads.json").write_text(json.dumps(good, indent=1, ensure_ascii=False))
    seen_p.write_text(json.dumps(sorted(known)))
    return good


def spent():
    return f"{_total['calls']} Claude calls, ${_total['cost']:.2f} at API prices"


if __name__ == "__main__":
    t0, cmd = time.time(), (sys.argv[1:] or ["help"])[0]
    if cmd == "write": write(sorted(p.parent.name for p in DATA.glob("*/brief.json")))
    elif cmd == "links": print("links for", links(sorted(p.parent.name for p in DATA.glob("*/note.json"))))
    elif cmd == "resort": resort()
    elif cmd == "weave": print(len(weave()), "threads")
    else: raise SystemExit(__doc__)
    print(f"{cmd}: {time.time() - t0:.0f}s, {spent()}")
