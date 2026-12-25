"""Ask the vault what to do. This is the entry point for agents: small, ranked answers, no LLM call.

  python reels.py next [--area Security] [--minutes 20] [-n 3]   # best open things to do, with the reels behind them
  python reels.py ask "sleep asleep bedtime insomnia" [-n 4]     # connections, actions and reels on a subject
                                                                 # word search: pass several related words
  python reels.py show "<reel or thread name>"                   # one note in full
  python reels.py done "<thread name>"                           # close a thread; it stops coming up
  python reels.py areas                                          # what is saved, per topic

Add --json for machine-readable output.
"""
import argparse, json, re, sqlite3, sys
from pathlib import Path
from vault import reel_rows, threads

STOP = set("a an and are as at be but by can do for from get give have help how i if in into is it me my of on or "
           "reel reels saved should so some something that the their them this to up want was what when which while "
           "with you your about any best better more need make".split())


def load():
    return reel_rows(), threads()


def search(reels, thr, query):
    """(thread names, reel titles), best first. BM25 with stemming over an index built in memory each time, so it is never stale."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in STOP]
    if not words:
        return [], []
    db = sqlite3.connect(":memory:")
    db.execute("create virtual table d using fts5(kind unindexed, name, tags, main, rest, tokenize='porter unicode61')")
    db.executemany("insert into d values ('reel',?,?,?,?)", [
        (r["title"], " ".join(r["topics"] + r["tools"] + [r["collection"] or "", r["playbook"] or ""]),
         " ".join([r["what"], r["tldr"], *(a["do"] for a in r["actions"])]), r["body"]) for r in reels])
    db.executemany("insert into d values ('thread',?,?,?,?)", [
        (t["name"], t["area"] or "", " ".join([t["why"], t["first_step"], *(s for _x, s in t["steps"])]),
         " ".join(f"{n} {adds}" for n, adds in t["reels"])) for t in thr])
    hits = db.execute("select kind, name, bm25(d, 0, 6, 3, 4, 1) s from d where d match ? order by s",
                      (" OR ".join(f'"{w}"' for w in words),)).fetchall()
    strong = hits[0][2] / 2 if hits else 0       # bm25 is negative; a thread must score at least half the best hit
    return [n for k, n, s in hits if k == "thread" and s <= strong], [n for k, n, _s in hits if k == "reel"]


def neighbours(title, reels, thr, limit=3):
    """Reels tied to this one: same thread first, then a shared tool or playbook."""
    by = {r["title"]: r for r in reels}
    out = {}
    for t in thr:
        names = [n for n, _ in t["reels"]]
        if title in names:
            for n in names:
                if n != title: out.setdefault(n, f"both in \"{t['name']}\"")
    me = by.get(title)
    for r in reels if me else []:
        if r["title"] != title:
            if shared := set(me["tools"]) & set(r["tools"]):
                out.setdefault(r["title"], f"both use {sorted(shared)[0]}")
            elif me["playbook"] and me["playbook"] == r["playbook"]:
                out.setdefault(r["title"], f"same playbook: {me['playbook']}")
    return list(out.items())[:limit]


def thread_card(t, reels):
    by = {r["title"]: r for r in reels}
    return {"thread": t["name"], "why": t["why"], "minutes": t["minutes"], "first_step": t["first_step"],
            "steps": [s for x, s in t["steps"] if x == " "], "done_when": t["done_when"], "area": t["area"],
            "reels": [{"title": n, "adds": a, "url": (by.get(n) or {}).get("url")} for n, a in t["reels"]]}


def reel_card(r, reels, thr):
    return {"reel": r["title"], "what": r["what"], "url": r["url"], "topics": r["topics"],
            "actions": [a for a in r["actions"] if not a["done"]],
            "connected": [{"title": n, "how": how} for n, how in neighbours(r["title"], reels, thr)]}


def cmd_next(a, reels, thr):
    pool = [t for t in thr if t["status"] == "open"
            and (not a.area or a.area.lower() in (t["area"] or "").lower())
            and (not a.minutes or (t["minutes"] or 999) <= a.minutes)]
    pool.sort(key=lambda t: (-t["priority"], t["minutes"] or 999))
    # One per area before a second from the same area, so one subject can't fill the answer.
    turn, order = {}, []
    for t in pool:
        turn[t["area"]] = turn.get(t["area"], 0) + 1
        order.append((turn[t["area"]] - 1, len(order), t))
    cards = [thread_card(t, reels) for *_k, t in sorted(order, key=lambda x: x[:2])[:a.n]]
    used = {r["title"] for c in cards for r in c["reels"]}
    singles = [r for r in reels if r["title"] not in used and r["status"] in ("inbox", "try")
               and any(not x["done"] and (not a.minutes or x["minutes"] <= a.minutes) for x in r["actions"])
               and (not a.area or any(a.area.lower() in t.lower() for t in r["topics"]))]
    singles.sort(key=lambda r: (-r["relevance"], min(x["minutes"] for x in r["actions"])))
    return cards + [reel_card(r, reels, thr) for r in singles[:max(0, a.n - len(cards))]]


def cmd_ask(a, reels, thr):
    tn, rn = search(reels, thr, " ".join(a.text))
    t_by, r_by = {t["name"]: t for t in thr}, {r["title"]: r for r in reels}
    cards = [thread_card(t_by[n], reels) for n in tn if t_by[n]["status"] == "open"][:max(1, a.n // 2)]
    used = {r["title"] for c in cards for r in c["reels"]}
    ranked = [r_by[n] for n in rn if n not in used and r_by[n]["status"] != "skip"][:a.n * 3]
    ranked.sort(key=lambda r: not r["actions"])              # stable: something to do beats nothing to do
    return cards + [reel_card(r, reels, thr) for r in ranked[:a.n]]


def show(cards):
    for i, c in enumerate(cards, 1):
        if "thread" in c:
            print(f"{i}. {c['thread']}  ({c['minutes']} min, {c['area']})\n   why: {c['why']}\n   start: {c['first_step']}")
            for s in c["steps"]: print(f"   - {s}")
            print(f"   done when: {c['done_when']}")
            for r in c["reels"]: print(f"   from [{r['title']}]({r['url']}): {r['adds']}")
        else:
            print(f"{i}. {c['reel']}  ({', '.join(c['topics'])})\n   {c['what']}\n   {c['url']}")
            for x in c["actions"]:
                print(f"   - {x['do']} ({x['minutes']} min; done when {x['done_when']})")
            for n in c["connected"]: print(f"   connected: {n['title']} ({n['how']})")
        print()
    if not cards:
        print("Nothing saved matches. Try other words, or `reels.py areas`.")


def find(name, reels, thr):
    items = {x.get("title") or x["name"]: x["path"] for x in [*thr, *reels]}
    hits = [n for n in items if n.lower() == name.lower()] or [n for n in items if name.lower() in n.lower()]
    if len(hits) != 1:
        raise SystemExit(f"{len(hits)} notes match {name!r}" + (": " + "; ".join(hits[:8]) if hits else ""))
    return hits[0], Path(items[hits[0]])


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", choices=["next", "ask", "show", "done", "areas"])
    p.add_argument("text", nargs="*")
    p.add_argument("--area"); p.add_argument("--minutes", type=int); p.add_argument("-n", type=int, default=3)
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    reels, thr = load()
    if a.cmd in ("next", "ask"):
        cards = (cmd_next if a.cmd == "next" else cmd_ask)(a, reels, thr)
        print(json.dumps(cards, indent=1, ensure_ascii=False)) if a.json else show(cards)
    elif a.cmd == "areas":
        areas = {}
        for r in reels:
            for t in r["topics"]:
                x = areas.setdefault(t, [0, 0, 0]); x[0] += 1; x[1] += bool(r["actions"])
        for t in thr:
            if t["status"] == "open" and t["area"] in areas: areas[t["area"]][2] += 1
        for t, (n, k, th) in sorted(areas.items(), key=lambda x: -x[1][0]):
            print(f"{t}: {n} reels, {k} with actions, {th} open threads")
    elif a.cmd == "show":
        print(find(" ".join(a.text), reels, thr)[1].read_text(encoding="utf-8").split("> [!quote]- Caption")[0])
    else:
        name, path = find(" ".join(a.text), [], thr)
        path.write_text(re.sub(r"^status: open$", "status: done", path.read_text(encoding="utf-8"), count=1, flags=re.M),
                        encoding="utf-8")
        print(f"closed: {name}")


if __name__ == "__main__":
    main()
