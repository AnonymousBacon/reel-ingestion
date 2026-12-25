"""One command for everything: sync -> speech/OCR -> notes -> vault -> connections.

  python refresh.py                 # every collection in config.yaml
  python refresh.py "gym" "health"  # only these
  python refresh.py --no-sync       # skip Instagram and finish whatever is already fetched

Safe to stop and run again: each stage skips work that is already on disk.
Stops with ig.py's exit code (3 login, 4 rate limit, 5 feed down) if Instagram objects.
"""
import json, sys, time
from concurrent.futures import ThreadPoolExecutor
import notes, process, vault
from config import COLLECTIONS, DATA, allowed

if __name__ == "__main__":
    args = sys.argv[1:]
    names = [a for a in args if a != "--no-sync"] or list(COLLECTIONS)
    for n in names: allowed(n)
    clock, t = {}, time.time()

    def lap(name):
        global t
        clock[name], t = round(time.time() - t), time.time()

    if "--no-sync" not in args:
        import ig
        ig.cmd_sync(*names)
        lap("sync")
    codes = process.queued(names)
    if codes:
        # Notes start as soon as the first briefs are ready, while the rest are still being transcribed.
        system = notes.note_system()

        def draft(group):
            left = notes.write(group, system)
            notes.links(group)
            return left
        with ThreadPoolExecutor(8) as ex:
            drafts = []
            errors = process.run(codes, lambda group: drafts.append(ex.submit(draft, group)))
            lap("speech, OCR, GitHub")
            left = [x["code"] for d in drafts for x in d.result()]
        lap("notes (after speech ended)")
        vault.cmd_render()
    threads = []
    try:
        if notes.weave():
            threads = vault.cmd_threads()
    except (notes.LimitReached, RuntimeError) as e:
        print(f"connections not made, run again to retry: {e}", file=sys.stderr)
    lap("vault and connections")
    print("seconds:", json.dumps(clock), "|", notes.spent())
    if codes and left:
        print("notes not written:", left)
    print("new threads:", json.dumps(threads, ensure_ascii=False))
    print("report:", DATA / "report.json")
    vault.cmd_verify()
