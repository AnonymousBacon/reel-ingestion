"""Everything that touches the vault. Deterministic, no LLM tokens.

  python vault.py init              # create the vault skeleton from template/ (never overwrites)
  python vault.py render            # note.json -> Reels/*.md, Topics, Tools, Collections, Start here, .sync.json
  python vault.py threads           # threads.json -> Threads/*.md (connected reels, one thing to do each)
  python vault.py resort            # resort.json -> new topics, relevance and actions in existing notes
  python vault.py relink CODE ...   # re-render notes after `notes.py links` added links.json
  python vault.py verify            # wikilinks, YAML, topic list

Never deletes a note. `resort` and `relink` skip notes you edited, and `resort` saves a zip of the vault first.
"""
import html, json, re, shutil, sys
from datetime import date, datetime
from pathlib import Path
import yaml
from config import VAULT, SYNC, DATA, ROOT, TOPICS, TOPIC_DESCRIPTIONS, EFFORTS, COLLECTIONS
from process import queued

REELS, TOPIC_DIR, TOOL_DIR, COLL_DIR, PATHS, THREADS = (
    VAULT / x for x in ("Reels", "Topics", "Tools", "Collections", "Paths", "Threads"))
ACTIONS_HEAD = "## Do this"
ACTION_RE = re.compile(r"^- \[(.)\] (.*?) \*\((\d+) min(?:; done when (.*))?\)\*$", re.M)
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)      # about 10x faster than the pure-Python loader
HUB = VAULT / "Playbooks.md"
LINK_RE = re.compile(r"\[\[([^\]|#]+)")
URL_RE = re.compile(r"https?://[^\s)\]>\"']+")
REQUIRED = ["type", "what", "creator", "url", "collection", "topics", "relevance",
            "effort", "status", "cost", "posted", "duration_s", "code"]


# ---------- helpers ----------
def front(p: Path):
    s = p.read_text(encoding="utf-8")
    if not s.startswith("---\n"):
        return {}, s
    head, body = s[4:].split("\n---\n", 1)
    return yaml.load(head, LOADER) or {}, body


def strip_link(x):  # "[[Topic]]" -> "Topic"
    return x.strip("[]") if isinstance(x, str) else x


def all_topics():
    return sorted(set(TOPICS) | {p.stem for p in TOPIC_DIR.glob("*.md")})


def reel_index():
    """{title: frontmatter} for every reel note."""
    return {p.stem: front(p)[0] for p in REELS.glob("*.md")}


def safe_title(t):
    t = t.replace("/", "-")
    t = re.sub(r'[\\:*?"<>|#^\[\]]', "", t).strip()
    return t[:60].rstrip()


def inert(text):
    """Make stranger-written text display-only in Obsidian: no raw HTML (e.g. a tracking
    <img>, <iframe>), no wikilinks or embeds that add fake graph edges, no code blocks
    that a plugin like Dataview or Templater could run."""
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace("[[", "\\[\\[").replace("![", "!\\[").replace("```", "ʼʼʼ"))


def quote(text):
    return "\n".join("> " + inert(ln) if ln.strip() else ">" for ln in text.strip().splitlines()) or "> (empty)"


def bullets(items):
    return "\n".join(f"- {x}" for x in items)


def upsert_list(note: Path, header_md: str, entries: dict, sort_key=None):
    """Merge `entries` {title: line} into the '## Reels' list of `note`, keeping other text."""
    text = note.read_text(encoding="utf-8") if note.exists() else header_md
    if "## Reels" not in text:
        text = text.rstrip() + "\n\n## Reels\n"
    before, after = text.split("## Reels", 1)
    lines = after.lstrip("\n").splitlines()
    items = [l for l in lines if l.startswith("- [[")]
    rest = [l for l in lines if not l.startswith("- [[")]
    have = {LINK_RE.search(l).group(1) for l in items}
    items += [line for t, line in entries.items() if t not in have]
    if sort_key:
        items.sort(key=lambda l: sort_key(LINK_RE.search(l).group(1)))   # stable: keeps prior order
    note.write_text(before + "## Reels\n" + "\n".join(items) + "\n" + ("\n".join(rest) + "\n" if rest else ""),
                    encoding="utf-8")


# ---------- playbooks ----------
def playbooks():
    """{name: goal} for every note in Paths/ with `type: playbook`."""
    out = {}
    for p in PATHS.glob("*.md"):
        fm, _ = front(p)
        if fm.get("type") == "playbook":
            out[p.stem] = fm.get("goal", "")
    return out


def add_line(text, header, line, before=("## Skip", "## Sources")):
    """Append `line` to the end of section `header`; create the section (above `before`) if missing."""
    if header in text:
        start = text.index(header) + len(header)
        nxt = text.find("\n## ", start)
        head, rest = (text, "") if nxt == -1 else (text[:nxt], text[nxt:])
        return head.rstrip("\n") + "\n" + line + "\n" + ("\n" + rest.lstrip("\n") if rest else "")
    cuts = [i for h in before if (i := text.find("\n" + h)) != -1]
    if cuts:
        i = min(cuts)
        return text[:i].rstrip("\n") + f"\n\n{header}\n{line}\n\n" + text[i:].lstrip("\n")
    return text.rstrip("\n") + f"\n\n{header}\n{line}\n"


def append_inline(text, header, link):
    """Add ' · [[X]]' to the one-line list under `header` (Sources, Nothing to act on)."""
    m = re.search(re.escape(header) + r"\n(.*)", text)
    if m and m.group(1).strip():
        return text[:m.end()] + " · " + link + text[m.end():]
    return add_line(text, header, link, before=())


def file_in_playbook(name, reel, step, skip):
    """New steps land in '## New from reels' so existing, hand-ordered steps are never rewritten."""
    p = PATHS / f"{name}.md"
    t = p.read_text(encoding="utf-8")
    link = f"[[{reel}]]"
    t = add_line(t, "## Skip", f"- {link}: {skip}", before=("## Sources",)) if skip else \
        add_line(t, "## New from reels", f"- [ ] {step} → {link}")
    t = append_inline(t, "## Sources", link)
    t = re.sub(r"^reels: (\d+)$", lambda m: f"reels: {int(m.group(1)) + 1}", t, count=1, flags=re.M)
    p.write_text(t, encoding="utf-8")
    if HUB.exists():   # keep the hub table's count in step
        h = HUB.read_text(encoding="utf-8")
        h = re.sub(r"(\| \[\[" + re.escape(name) + r"\]\] \|.*\| )(\d+)( \|)",
                   lambda m: f"{m.group(1)}{int(m.group(2)) + 1}{m.group(3)}", h, count=1)
        HUB.write_text(h, encoding="utf-8")


# ---------- init ----------
def cmd_init():
    """Create the vault skeleton. Existing files are left untouched."""
    made = []
    def put(path: Path, text=None, src=None):
        if path.exists():
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, path) if src else path.write_text(text, encoding="utf-8")
        made.append(str(path.relative_to(VAULT)))
    for src in (ROOT / "template").rglob("*"):
        if src.is_file() and src.name != ".DS_Store":
            put(VAULT / src.relative_to(ROOT / "template"), src=src)
    for d in ("Reels", "Topics", "Tools", "Collections", "Paths", "Threads"):
        (VAULT / d).mkdir(parents=True, exist_ok=True)
    for name, desc in TOPIC_DESCRIPTIONS.items():
        put(TOPIC_DIR / f"{name}.md", f"---\ntype: topic\n---\n# {name}\n\n{desc}\n\n## Reels\n")
    put(SYNC, json.dumps({"scope": "saved reels only; collections: " + ", ".join(COLLECTIONS), "synced": {}}, indent=1))
    print(f"vault: {VAULT}\ncreated {len(made)} files" + "".join(f"\n  {m}" for m in made))


# ---------- reading ----------
def reel_rows():
    """Every reel note as a dict, for the query tool and the connection stage."""
    rows = []
    for p in sorted(REELS.glob("*.md")):
        fm, body = front(p)
        body = html.unescape(body)
        actions = [{"do": do, "minutes": int(m), "done_when": w or "", "done": x != " "}
                   for x, do, m, w in ACTION_RE.findall(body)]
        tldr = re.search(r"^> \*\*TL;DR:\*\* (.*)$", body, re.M)
        rows.append({"title": p.stem, "path": str(p), "code": fm.get("code"), "url": fm.get("url"),
                     "what": fm.get("what") or "", "topics": [strip_link(t) for t in fm.get("topics") or []],
                     "tools": [strip_link(t) for t in fm.get("tools") or []], "collection": fm.get("collection"),
                     "playbook": strip_link(fm.get("playbook")), "relevance": int(fm.get("relevance") or 1),
                     "status": fm.get("status"), "tldr": tldr.group(1) if tldr else "", "actions": actions,
                     "body": body})
    return rows


def threads():
    """Every connection note: its steps, state and the reels behind it."""
    out = []
    for p in sorted(THREADS.glob("*.md")):
        fm, body = front(p)
        body = html.unescape(body)
        first = re.search(r"^\*\*First step:\*\* (.*)$", body, re.M)
        out.append({"name": p.stem, "path": str(p), "area": strip_link(fm.get("area")), "status": fm.get("status"),
                    "minutes": fm.get("minutes"), "priority": fm.get("priority") or 1, "codes": fm.get("codes") or [],
                    "why": fm.get("why") or "", "first_step": first.group(1) if first else "",
                    "steps": re.findall(r"^\d+\. \[(.)\] (.*)$", body, re.M), "done_when": fm.get("done_when") or "",
                    "reels": re.findall(r"^- \[\[([^\]]+)\]\]: (.*)$", body, re.M)})
    return out


# ---------- render ----------
def norm_url(u):
    """Compare URLs without the noise text adds: trailing punctuation, '.git', a final '/'."""
    u = u.rstrip(".,;:!?)]}'\"")
    u = u[:-4] if u.endswith(".git") else u
    return u.rstrip("/")


def action_block(actions):
    return f"{ACTIONS_HEAD}\n" + "\n".join(
        f"- [ ] {one_line(a['do'])} *({max(1, int(a['minutes']))} min"
        + (f"; done when {one_line(a['done_when'])}" if a.get("done_when") else "") + ")*" for a in actions) + "\n"


def one_line(s):
    """Model text on one line, unable to add HTML, wikilinks or embeds to the vault."""
    return inert(re.sub(r"\s+", " ", str(s)).strip()).replace("&amp;", "&")


def sources(d, b, n):
    """(corrections, URLs a note may cite) for one reel. links.json joins the note's own links."""
    corr = json.loads((d / "corrections.json").read_text()) if (d / "corrections.json").exists() else {}
    corr = {"fixes": corr.get("fixes", []) + [f for f in n.get("fixes", []) if f["heard"] and f["actual"] != f["heard"]]}
    found = json.loads((d / "links.json").read_text()) if (d / "links.json").exists() else {}
    have = {norm_url(l["url"]) for l in n.get("links", [])}
    n["links"] = n.get("links", []) + [l for l in found.get("links", []) if norm_url(l["url"]) not in have]
    # A resource that links.json resolved is no longer missing.
    names = [re.findall(r"[a-z0-9]+", l["name"].lower()) for l in found.get("links", [])]
    n["missing"] = [m for m in n.get("missing", []) if not any(
        ws and all(w in m.lower() for w in ws[:2]) for ws in names)]
    return corr, set(b["urls"]) | {r["html_url"] for r in b["verified_repos"]} | {l["url"] for l in found.get("links", [])}


def render_note(b, n, corr, allowed_urls, dropped):
    ok = {norm_url(a) for a in allowed_urls}

    def clean(s):  # rule 4: remove any URL that no source backs up
        for u in URL_RE.findall(s):
            if norm_url(u) not in ok:
                dropped.append(u); s = s.replace(u, "(link not verified)")
        return s

    links = [l for l in n.get("links", []) if norm_url(l["url"]) in ok]
    dropped += [l["url"] for l in n.get("links", []) if norm_url(l["url"]) not in ok]
    repos = sorted({l["url"] for l in links if re.match(r"https://github\.com/[^/]+/[^/]+/?$", l["url"])})
    tools = [t for t in n.get("tools", []) if (TOOL_DIR / f"{t}.md").exists()]

    fm = {"type": "reel", "what": n["what"], "creator": b["creator"],
          "url": f"https://www.instagram.com/reel/{b['code']}/"}
    if repos: fm["repo"] = repos[0] if len(repos) == 1 else repos
    fm |= {"collection": b["collection"], "topics": [f"[[{t}]]" for t in n["topics"]]}
    if tools: fm["tools"] = [f"[[{t}]]" for t in tools]
    if n.get("playbook"): fm["playbook"] = f"[[{n['playbook']}]]"
    fm |= {"relevance": int(n["relevance"]), "effort": n["effort"], "status": "inbox",
           "cost": n.get("cost", "free"), "posted": b["posted"], "duration_s": b["duration_s"], "code": b["code"]}

    sc = n.get("showcasing", {})
    rows = "\n".join(f"| **{k.title()}** | {clean(sc[k])} |" for k in ("what", "who", "when", "where", "why") if sc.get(k))
    parts = [f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)}---\n", f"# {n['title']}\n"]
    if repos:
        parts.append("**Repo:** " + " · ".join(f"[{u[19:]}]({u})" for u in repos) + "\n")
    parts.append(f"> **TL;DR:** {clean(n['tldr'])}\n")
    if n.get("actions"):
        parts.append(clean(action_block(n["actions"])))
    parts += [f"## What it's showcasing\n| | |\n|---|---|\n{rows}\n",
              f"## For you\n{bullets(clean(x) for x in n['for_you'])}\n"]
    link_lines = [f"{l['name']} — {l['url']}" for l in links] + [f"Not found: {m}" for m in n.get("missing", [])]
    if link_lines: parts.append("## Links & exact names\n" + bullets(link_lines) + "\n")
    for key, head in (("setup", "Setup"), ("watch_out", "Watch out"), ("on_screen", "On screen")):
        if n.get(key):
            body = "\n".join(f"{i}. {clean(x)}" for i, x in enumerate(n[key], 1)) if key == "setup" \
                else bullets(clean(x) for x in n[key])
            parts.append(f"## {head}\n{body}\n")
    if b["caption"]:
        parts.append("> [!quote]- Caption\n" + quote(b["caption"]) + "\n")
    tx = b["transcript"]
    for f in corr.get("fixes", []):          # agent returns small {heard, actual, source} diffs, not a rewrite
        tx = tx.replace(f["heard"], f["actual"])
    notes = "".join(f"> *Correction: Whisper heard \"{f['heard']}\"; changed to \"{f['actual']}\" "
                    f"(from the {f.get('source', 'screen')}).*\n>\n" for f in corr.get("fixes", []))
    parts.append("> [!quote]- Transcript (Whisper)\n" + notes +
                 (quote(tx) if tx else "> (no speech; music-only reel)") + "\n")
    return fm, "\n".join(parts)


def topic_header(topic):
    desc = TOPIC_DESCRIPTIONS.get(topic, "")
    return f"---\ntype: topic\n---\n# {topic}\n" + (f"\n{desc}\n" if desc else "")


def cmd_render():
    codes = queued(COLLECTIONS)
    idx = reel_index()
    codes_in_vault = {fm.get("code") for fm in idx.values()}
    topics_ok = set(all_topics())
    books = playbooks()
    report = {"added": [], "skipped_existing": [], "dropped_urls": {}, "proposed_topics": {},
              "proposed_playbooks": {}, "playbook_steps": {}, "no_speech": [],
              "tools_needing_notes": [], "not_ready": []}
    mentions_p = DATA / "tool_mentions.json"
    mentions = json.loads(mentions_p.read_text()) if mentions_p.exists() else {}
    new, drafts = {}, {}   # title -> fm, title -> note.json

    for code in codes:
        d = DATA / code
        if code in codes_in_vault:
            report["skipped_existing"].append(code); continue
        if not (d / "note.json").exists():
            report["not_ready"].append(code); continue
        b = json.loads((d / "brief.json").read_text())
        n = json.loads((d / "note.json").read_text())
        corr, allowed_urls = sources(d, b, n)

        bad = [t for t in n["topics"] if t not in topics_ok]
        for t in bad: report["proposed_topics"].setdefault(t, []).append(code)
        n["topics"] = [t for t in n["topics"] if t in topics_ok] or ["Misc"]
        for t in n.get("tools", []):
            mentions.setdefault(t, [])
            if code not in mentions[t]: mentions[t].append(code)
        if n.get("playbook") not in books:      # unknown name -> proposal, like topics (3-reel rule)
            prop = n.get("proposed_playbook") or n.get("playbook")
            if prop: report["proposed_playbooks"].setdefault(prop, []).append(code)
            n["playbook"], n["_proposed"] = None, bool(prop)

        if not b["transcript"]: report["no_speech"].append(code)

        title = safe_title(n["title"]); base = title; k = 2
        while (REELS / f"{title}.md").exists() or title in new:
            title = f"{base} ({k})"; k += 1
        n["title"] = title
        dropped = []
        fm, md = render_note(b, n, corr, allowed_urls, dropped)
        (REELS / f"{title}.md").write_text(md, encoding="utf-8")
        if dropped: report["dropped_urls"][title] = dropped
        new[title] = fm
        drafts[title] = n
        report["added"].append(title)

    mentions_p.write_text(json.dumps(mentions, indent=1))
    report["tools_needing_notes"] = [t for t, cs in mentions.items()
                                     if len(cs) >= 2 and not (TOOL_DIR / f"{t}.md").exists()]
    idx.update(new)
    rel = lambda t: -int((idx.get(t) or {}).get("relevance", 1))
    line = lambda t: f"- [[{t}]]: {idx[t]['what']}"

    for topic in all_topics():
        hits = {t: line(t) for t, fm in new.items() if f"[[{topic}]]" in fm["topics"]}
        if hits:
            upsert_list(TOPIC_DIR / f"{topic}.md", topic_header(topic), hits, rel)
    for t, fm in new.items():
        for tool in fm.get("tools", []):
            upsert_list(TOOL_DIR / f"{strip_link(tool)}.md", "", {t: line(t)})
    for t, n in drafts.items():
        pb = n.get("playbook")
        if pb:
            file_in_playbook(pb, t, n.get("playbook_step") or n["what"], n.get("playbook_skip"))
            report["playbook_steps"].setdefault(pb, []).append(t)
        elif not n.get("actions") and int(n["relevance"]) == 1 and HUB.exists() and not n.get("_proposed"):
            HUB.write_text(append_inline(HUB.read_text(encoding="utf-8"), "## Nothing to act on", f"[[{t}]]"),
                           encoding="utf-8")
    for c in {fm["collection"] for fm in new.values()}:
        upsert_list(COLL_DIR / f"{c}.md",
                    f"---\ntype: collection\n---\n# {c}\n\nInstagram: {COLLECTIONS.get(c, '')}\n",
                    {t: line(t) for t, fm in new.items() if fm["collection"] == c})

    # .sync.json: append only (step 9)
    s = json.loads(SYNC.read_text())
    for fm in new.values():
        entry = s["synced"].setdefault(fm["collection"], {"date": "", "codes": []})
        entry["codes"] += [fm["code"]] if fm["code"] not in entry["codes"] else []
        entry["date"] = date.today().isoformat()
    SYNC.write_text(json.dumps(s, indent=1))

    # Start here: "Synced so far"
    sh = VAULT / "Start here.md"
    txt = sh.read_text(encoding="utf-8")
    counts = {c: sum(1 for fm in idx.values() if fm.get("collection") == c) for c in s["synced"]}
    lines = [f"- [[{c}]]: {counts[c]} reel{'s' * (counts[c] != 1)}, {date.fromisoformat(v['date']).strftime('%b %-d, %Y')}"
             for c, v in s["synced"].items()]
    todo = [c for c in COLLECTIONS if c not in s["synced"]]
    if todo: lines.append("- Still to do: " + ", ".join(todo))
    txt = re.sub(r"## Synced so far\n(?:- .*\n?)*", "## Synced so far\n" + "\n".join(lines) + "\n", txt)
    sh.write_text(txt, encoding="utf-8")

    (DATA / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False))
    print(json.dumps({k: (len(v) if isinstance(v, (list, dict)) else v) for k, v in report.items()}))


# ---------- threads ----------
def cmd_threads():
    """threads.json -> one note per connection. An existing thread note is never touched, so ticks survive."""
    p = DATA / "threads.json"
    got = json.loads(p.read_text()) if p.exists() else []
    title = {fm.get("code"): t for t, fm in reel_index().items()}
    taken, made = {q.stem for q in VAULT.rglob("*.md")}, []
    THREADS.mkdir(exist_ok=True)
    old = {frozenset(t["codes"]) for t in threads()}
    for t in got:
        codes = [r["code"] for r in t["reels"] if r["code"] in title]
        if len(codes) < 2 or frozenset(codes) in old:
            continue
        name = base = safe_title(t["name"]); k = 2
        while name in taken:
            name = f"{base} ({k})"; k += 1
        taken.add(name)
        clean = lambda s: URL_RE.sub("(link not verified)", one_line(s))
        fm = {"type": "thread", "why": clean(t["why"]), "area": f"[[{t['area'] if t['area'] in all_topics() else 'Misc'}]]",
              "status": "open", "priority": int(t["priority"]), "minutes": int(t["minutes"]),
              "done_when": clean(t["done_when"]), "codes": codes, "created": date.today().isoformat()}
        steps = "\n".join(f"{i}. [ ] {clean(x)}" for i, x in enumerate(t["do"], 1))
        links = "\n".join(f"- [[{title[r['code']]}]]: {clean(r['adds'])}" for r in t["reels"] if r["code"] in title)
        (THREADS / f"{name}.md").write_text(
            f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True, width=1000)}---\n# {name}\n\n"
            f"**First step:** {clean(t['first_step'])}\n\n{clean(t['why'])}\n\n{ACTIONS_HEAD}\n{steps}\n\n"
            f"## Reels behind it\n{links}\n", encoding="utf-8")
        made.append(name)
    p.write_text("[]")      # applied; the notes are the record now
    print(f"{len(made)} new threads")
    return made


# ---------- resort ----------
def cmd_resort():
    """Apply resort.json to notes that still have no actions section. Keeps your status, and your
    relevance if you changed it."""
    p = DATA / "resort.json"
    got = json.loads(p.read_text()) if p.exists() else {}
    if not got:
        print("nothing to re-sort"); return
    backup = DATA.parent / "backups" / f"vault-{datetime.now():%Y-%m-%d-%H%M%S}"
    backup.parent.mkdir(exist_ok=True)
    shutil.make_archive(str(backup), "zip", VAULT)
    ok, moved, acted = set(all_topics()), 0, 0
    for note in REELS.glob("*.md"):
        fm, body = front(note)
        n = got.get(fm.get("code"))
        if not n or ACTIONS_HEAD in body:
            continue
        topics = [f"[[{t}]]" for t in n["topics"] if t in ok]
        if topics and topics != fm["topics"]:
            fm["topics"] = topics; moved += 1
        draft = DATA / fm["code"] / "note.json"
        if not draft.exists() or int(json.loads(draft.read_text())["relevance"]) == fm["relevance"]:
            fm["relevance"] = int(n["relevance"])
        if n["actions"]:
            block = URL_RE.sub("(link not verified)", action_block(n["actions"]))
            cut = body.find("\n## ")
            body = body[:cut + 1] + block + "\n" + body[cut + 1:] if cut != -1 else body.rstrip() + "\n\n" + block
            acted += 1
        note.write_text(f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)}---\n" + body, encoding="utf-8")

    # Topic lists and the "nothing to act on" list follow the notes.
    idx = {r["title"]: r for r in reel_rows()}
    for topic in all_topics():
        page = TOPIC_DIR / f"{topic}.md"
        want = {t: f"- [[{t}]]: {r['what']}" for t, r in idx.items() if topic in r["topics"]}
        if page.exists():
            page.write_text("\n".join(l for l in page.read_text(encoding="utf-8").splitlines()
                                      if not l.startswith("- [[") or LINK_RE.search(l).group(1) in want
                                      or LINK_RE.search(l).group(1) not in idx) + "\n", encoding="utf-8")
        if want:
            upsert_list(page, topic_header(topic), want, lambda t: -(idx.get(t) or {"relevance": 1})["relevance"])
    if HUB.exists():
        def keep(m):
            return m.group(1) + " · ".join(l for l in m.group(2).split(" · ")
                                           if not (idx.get(strip_link(l)) or {}).get("actions"))
        HUB.write_text(re.sub(r"(## Nothing to act on\n)(.*)", keep, HUB.read_text(encoding="utf-8")), encoding="utf-8")
    p.rename(DATA / "resort.applied.json")
    print(f"{moved} notes moved topic, {acted} got actions; backup: {backup}.zip")


# ---------- relink ----------
def cmd_relink(codes):
    """Re-render existing reel notes from their saved agent output (e.g. after a link-guard fix).
    Only touches notes still exactly as rendered: status inbox and the drafted relevance."""
    by_code = {fm.get("code"): t for t, fm in reel_index().items()}
    books = playbooks()
    for code in codes:
        d, title = DATA / code, by_code.get(code)
        if not title or not (d / "note.json").exists():
            print(f"{code}: no note or no saved draft, skipped"); continue
        n = json.loads((d / "note.json").read_text())
        fm_now = reel_index()[title]
        if fm_now.get("status") != "inbox" or fm_now.get("relevance") != int(n["relevance"]):
            print(f"{code}: edited by you, skipped"); continue
        body = (REELS / f"{title}.md").read_text(encoding="utf-8")
        if re.search(r"^- \[[^ ]\] ", body, re.M):
            print(f"{code}: has ticked actions, skipped"); continue
        n["actions"] = [{"do": html.unescape(do), "minutes": int(m), "done_when": html.unescape(w or "")}
                        for _x, do, m, w in ACTION_RE.findall(body)]
        b = json.loads((d / "brief.json").read_text())
        corr, allowed_urls = sources(d, b, n)
        n["title"], n["topics"] = title, [strip_link(t) for t in fm_now["topics"]]
        n["playbook"] = n.get("playbook") if n.get("playbook") in books else None
        dropped = []
        _, md = render_note(b, n, corr, allowed_urls, dropped)
        (REELS / f"{title}.md").write_text(md, encoding="utf-8")
        print(f"{code}: {title}" + (f" (still unverified: {dropped})" if dropped else ""))


# ---------- verify ----------
def cmd_verify():
    names = {p.stem for p in VAULT.rglob("*") if p.is_file() and ".obsidian" not in p.parts} | \
            {p.name for p in VAULT.rglob("*.base")}
    problems = []
    for p in list(VAULT.rglob("*.md")) + list(VAULT.rglob("*.base")):
        if ".obsidian" in p.parts or p.name == "Welcome.md":
            continue
        text = re.sub(r"```.*?```|`[^`\n]*`", "", p.read_text(encoding="utf-8"), flags=re.S)  # code isn't linked
        for t in LINK_RE.findall(text):
            if t not in names:
                problems.append(f"broken link [[{t}]] in {p.relative_to(VAULT)}")
    topics = set(all_topics())
    for p in REELS.glob("*.md"):
        try:
            fm, _ = front(p)
        except Exception as e:
            problems.append(f"bad YAML in {p.name}: {e}"); continue
        miss = [k for k in REQUIRED if k not in fm]
        if miss: problems.append(f"{p.name}: missing {miss}")
        for t in fm.get("topics", []):
            if strip_link(t) not in topics: problems.append(f"{p.name}: unknown topic {t}")
        if fm.get("effort") not in EFFORTS: problems.append(f"{p.name}: effort {fm.get('effort')!r}")
        if fm.get("relevance") not in (1, 2, 3): problems.append(f"{p.name}: relevance {fm.get('relevance')!r}")
    print("\n".join(problems) or "vault OK")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    cmd, *args = sys.argv[1:] or ["help"]
    {"init": cmd_init, "render": cmd_render, "threads": cmd_threads, "resort": cmd_resort, "verify": cmd_verify,
     "relink": lambda: cmd_relink(args)}.get(cmd, lambda: print(__doc__))()
