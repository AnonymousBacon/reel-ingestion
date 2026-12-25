# reel-ingestion

Turn the Instagram reels you've saved into an Obsidian vault you'll actually use.

Save a reel, run one command, and get back things to do instead of a pile of links:

```
$ python reels.py next
1. Run a one-week sleep anchor  (35 min, Health & Fitness)
   why: one reel gives the wake-time rule, one the light timing, one the wind-down
   start: Set tomorrow's alarm now.
   ...
   from [Reel A](https://www.instagram.com/reel/...): fixed wake time
   from [Reel B](https://www.instagram.com/reel/...): morning light
```

- **Notes:** one per reel. What it is, 0-3 concrete actions with a time and a finish line, real links, what to watch out for.
- **Threads:** groups of 2-6 reels, often from different subjects, that combine into one thing to do.
- **Hubs:** every note is filed by topic, tool, collection and playbook, with an Obsidian Bases dashboard.

You run it from [Claude Code](https://claude.com/claude-code).

## How it works

```mermaid
flowchart TD
    A["ig.py sync<br/>all collections, one browser session"] --> B["process.py<br/>Apple speech + Vision OCR · GitHub GraphQL"]
    B -->|brief.json, as each group finishes| C["notes.py write<br/>parallel Claude calls, no tools"]
    C --> D["notes.py links<br/>search, then every URL is opened"]
    D --> E["vault.py render<br/>notes and hubs"]
    E --> F["notes.py weave<br/>one call that sees every reel"]
    F --> G["Threads/"]
    G --> H["reels.py next / ask<br/>what agents read"]
```

## Speed
Measured on an M5 Pro, on real saved reels:

| Stage | Before | Now | What changed |
|---|---|---|---|
| Speech to text | 21x real time (Whisper large-v3-turbo) | 129x | Apple SpeechAnalyzer (macOS 26), 6 reels at once |
| On-screen text, 144 frames | 27.6 s (RapidOCR) | 4.8 s | Apple Vision, 8 reels at once |
| Frames, per reel | 3.1 s (one remote seek per frame) | 0.65 s | download the small stream once, seek locally |
| Speech + OCR + GitHub lookups, per reel | 9.4 s | 0.7 s | the above, overlapped; GitHub in one GraphQL query |
| Notes, 74 reels | three chained agents per batch | 104 s at 8 parallel calls | one call per 4 reels does verifying, sorting and drafting |
| A question to the vault, 295 reels | read the notes | 0.1 s | `reels.py`, SQLite full-text search in memory |

Accuracy: Apple's engine got 42 of 154 names that Whisper had misheard on these reels; Whisper got 36. That set was picked
from Whisper's own mistakes, so read it as "no worse", not "better". The note call fixes names using the caption and on-screen text.

What stays slow on purpose: Instagram listing, at one request a second.

## Requirements
- **macOS 26+ on Apple silicon** with the Xcode command line tools (`xcode-select --install`). The Swift helper compiles itself on first use.
  Older macOS on Apple silicon: also install `pipeline/requirements-fallback.txt` (Whisper + RapidOCR, slower).
- Python 3.10+, [ffmpeg](https://ffmpeg.org/) (`brew install ffmpeg`)
- [GitHub CLI](https://cli.github.com/), logged in (`gh auth login`). It's used to check repos and star counts.
- [Claude Code](https://claude.com/claude-code) to write the notes
- [Obsidian](https://obsidian.md/) 1.9+ (for Bases)

## Setup
```bash
git clone <this repo> && cd reel-ingestion
python3 -m venv ~/reel-pipeline/.venv
~/reel-pipeline/.venv/bin/pip install -r pipeline/requirements.txt
~/reel-pipeline/.venv/bin/python -m playwright install chromium
cp config.example.yaml config.yaml
```
Edit `config.yaml`:
- `vault`: where the Obsidian vault should live
- `instagram_user`: your handle
- `topics`: your fixed topic list
- `profile`: a few lines about you; this drives the "For you" section and the relevance score

Then:
```bash
cd pipeline
~/reel-pipeline/.venv/bin/python vault.py init         # creates the vault skeleton
~/reel-pipeline/.venv/bin/python ig.py login           # log in yourself in the window that opens
~/reel-pipeline/.venv/bin/python ig.py collections     # prints your saved collections
```
Paste the collections you want into `collections:` in `config.yaml`. Anything not listed is never touched.

**No collections?** Set `ingest_all_saved: true` and run `refresh.py`. It pages through
everything you've saved, and the note writer sorts each reel into topics and playbooks, so you don't
need to organize anything on Instagram.

## Run it
```bash
python refresh.py                       # new reels from every collection
python reels.py next --minutes 30       # what to do now
python reels.py ask "sleep insomnia"    # a subject
```
Or open Claude Code in this folder and say "refresh my reels" or "what should I do next?". [CLAUDE.md](CLAUDE.md) is
the runbook, and the `reels` skill tells agents how to answer. To use the skill from any folder, link it:
`ln -s "$PWD/.claude/skills/reels" ~/.claude/skills/reels`

## Cost
Speech, OCR, rendering and search run locally and cost nothing. Notes, links and threads use your Claude Code plan.
The 74-reel run came to about $3 at API prices, roughly 4 cents a reel. Reels that already have a note are never sent again.

## Safety rails built in
- **No invented links:** `vault.py render` removes any URL that didn't come from the reel, a
  GitHub lookup or a page the script itself opened, and reports it.
- **Strangers' text can't act:** the calls that read reel text have no tools. The call that searches the web gets resource names only.
- **Fixed topics:** notes can only use the topics in your config.
- **No overwrites, no deletes:** your edits to `status` and `relevance` and your ticked boxes stay. `vault.py resort` zips the vault first.
- **Allow-list:** only collections in `config.yaml` are read; `blocked:` wins over everything.

## ⚠️ Instagram terms
This tool reads Instagram's **private web API** with **your own logged-in browser session**.
That may break Instagram's Terms of Use, and Instagram can change or block it at any time. Use it at
your own risk, only on your own account, and only for posts you saved. It is rate-limited to about
one request per second and stops at the first sign of rate limiting or a login challenge. It never
types your password; you log in yourself.

## Layout
```
pipeline/       refresh.py (runs it all) · ig.py · process.py · engines.py · notes.py · vault.py · reels.py (questions)
pipeline/prompts/   the four prompts
native/         reelkit.swift: Apple speech and OCR
.claude/skills/reels/   how agents answer from the vault
template/       vault skeleton used by `vault.py init`
tests/
```

## License
MIT. See [LICENSE](LICENSE).
