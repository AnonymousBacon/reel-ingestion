"""Run: python -m unittest discover tests   (no network, no Claude calls, throwaway vault)"""
import json, os, sys, tempfile, unittest
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
(TMP / "config.yaml").write_text(f"""
vault: {TMP}/vault
data_dir: {TMP}/data
instagram_user: me
collections:
  gym: https://www.instagram.com/me/saved/gym/1/
  cs: https://www.instagram.com/me/saved/cs/2/
topics: {{Health: training, Code: programming, Misc: rest}}
""")
os.environ["REEL_CONFIG"] = str(TMP / "config.yaml")
os.environ.pop("REEL_DATA", None)
sys.path.insert(0, str(Path(__file__).parent.parent / "pipeline"))
import ig, notes, process, reels, vault  # noqa: E402
from config import DATA  # noqa: E402


def add_reel(code, collection, title, topic, do="Do 3 sets of 10 squats", **extra):
    d = DATA / code
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text("{}")
    (d / "brief.json").write_text(json.dumps({
        "code": code, "collection": collection, "creator": "@x", "posted": "2026-01-01", "duration_s": 30,
        "caption": "cap <img src=x> [[Fake]]", "transcript": "use cloud code", "urls": ["https://ok.example/a"],
        "verified_repos": []}))
    (d / "note.json").write_text(json.dumps({
        "code": code, "title": title, "what": f"about {title}", "topics": [topic], "relevance": 2, "effort": "5 min",
        "cost": "free", "tldr": "t", "showcasing": {}, "for_you": ["f"], "tools": [], "playbook": "", "missing": [],
        "actions": [{"do": do, "minutes": 10, "done_when": "3 sets logged"}],
        "links": [{"name": "ok", "url": "https://ok.example/a"}, {"name": "bad", "url": "https://made.up/x"}],
        "fixes": [{"heard": "cloud code", "actual": "Claude Code", "source": "screen"}]} | extra))
    q = DATA / f"queue_{collection}.json"
    codes = json.loads(q.read_text())["codes"] if q.exists() else []
    q.write_text(json.dumps({"codes": codes + [code]}))


class Pipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        vault.cmd_init()
        add_reel("AAAAA1", "gym", "Squat basics", "Health")
        add_reel("BBBBB2", "cs", "Timer app", "Code", do="Start a 25-minute timer & write code")
        vault.cmd_render()

    def note(self, t): return (vault.REELS / f"{t}.md").read_text()

    def test_note_content_is_safe_and_corrected(self):
        s = self.note("Squat basics")
        self.assertIn("https://ok.example/a", s)
        self.assertNotIn("made.up", s)                 # URL no source backs up
        self.assertNotIn("<img", s)
        self.assertNotIn("[[Fake]]", s)
        self.assertIn("use Claude Code", s)

    def test_actions_round_trip(self):
        r = {x["code"]: x for x in vault.reel_rows()}["BBBBB2"]
        self.assertEqual(r["actions"], [{"do": "Start a 25-minute timer & write code", "minutes": 10,
                                         "done_when": "3 sets logged", "done": False}])

    def test_known_reels_come_from_notes_and_log(self):
        log = json.loads(vault.SYNC.read_text())
        log["synced"].pop("cs")
        vault.SYNC.write_text(json.dumps(log))
        self.assertEqual(ig.synced_codes(), {"AAAAA1", "BBBBB2"})

    def test_threads_link_reels_survive_reruns_and_close(self):
        t = {"name": "Squat on a timer", "area": "Health", "why": "drill plus timing", "do": ["Set timer", "Squat"],
             "first_step": "Set timer", "minutes": 15, "done_when": "logged", "priority": 3,
             "reels": [{"code": "AAAAA1", "adds": "the drill"}, {"code": "BBBBB2", "adds": "the timing"}]}
        (DATA / "threads.json").write_text(json.dumps([t]))
        self.assertEqual(vault.cmd_threads(), ["Squat on a timer"])
        (DATA / "threads.json").write_text(json.dumps([t]))
        self.assertEqual(vault.cmd_threads(), [])       # same reels: the ticked note is left alone
        rows, thr = reels.load()
        self.assertEqual(dict(reels.neighbours("Squat basics", rows, thr)), {"Timer app": 'both in "Squat on a timer"'})
        tn, rn = reels.search(rows, thr, "squatting")   # stemming
        self.assertEqual((tn, rn[0]), (["Squat on a timer"], "Squat basics"))
        sys.argv = ["reels.py", "done", "Squat on a timer"]; reels.main()
        self.assertEqual(vault.threads()[0]["status"], "done")
        with self.assertRaises(SystemExit) as e: vault.cmd_verify()
        self.assertEqual(e.exception.code, 0)

    def test_resort_moves_topic_and_keeps_user_edits(self):
        p = vault.REELS / "Old note.md"
        fm = {"type": "reel", "what": "w", "creator": "@x", "url": "u", "collection": "gym", "topics": ["[[Misc]]"],
              "relevance": 3, "effort": "5 min", "status": "tried", "cost": "free", "posted": "p", "duration_s": 1, "code": "CCCCC3"}
        p.write_text("---\n" + vault.yaml.safe_dump(fm) + "---\n# Old note\n\n> **TL;DR:** x\n\n## For you\n- y\n")
        vault.upsert_list(vault.TOPIC_DIR / "Misc.md", "", {"Old note": "- [[Old note]]: w"})
        (DATA / "CCCCC3").mkdir(); (DATA / "CCCCC3" / "note.json").write_text('{"relevance": 1}')   # user raised it to 3
        (DATA / "resort.json").write_text(json.dumps({"CCCCC3": {"topics": ["Health", "Invented"], "relevance": 2,
            "actions": [{"do": "Stretch", "minutes": 5, "done_when": "done"}]}}))
        vault.cmd_resort()
        new, body = vault.front(p)
        self.assertEqual((new["topics"], new["relevance"], new["status"]), (["[[Health]]"], 3, "tried"))
        self.assertLess(body.index("## Do this"), body.index("## For you"))
        self.assertNotIn("Old note", (vault.TOPIC_DIR / "Misc.md").read_text())
        self.assertIn("Old note", (vault.TOPIC_DIR / "Health.md").read_text())

    def test_repo_names(self):
        ex, guess = process.slugs_in("see github.com/a-b/c.git and and/or", "", ["owner/tool", "3/10"])
        self.assertEqual(ex, {"a-b/c"})
        self.assertEqual(guess, {"and/or", "owner/tool"})

    def test_failed_batches_are_retried_alone(self):
        calls = []
        def one(part):
            calls.append(len(part))
            if len(part) > 1: raise RuntimeError("too big")
            return {x["code"] for x in part}
        self.assertEqual(notes.in_batches([{"code": c} for c in "abc"], 3, one, "t"), [])
        self.assertEqual(sorted(calls), [1, 1, 1, 3])

    def test_link_check_refuses_local_hosts(self):
        for u in ("http://github.com/x", "https://localhost/x", "https://127.0.0.1/x", "file:///etc/passwd"):
            self.assertFalse(notes.opens("x", u))


if __name__ == "__main__":
    unittest.main()
