# Reading files

`read_file` returns a whole file unless you give it a range. Read like this:

- **Search first, then read around the hits.** Use a search tool when you have one; otherwise `run_command` with
  `git grep -n "<pattern>"` inside a repo, or `grep -rn "<pattern>" <dir> --exclude-dir=node_modules
  --exclude-dir=dist --exclude-dir=vendor` elsewhere. Then `read_file` with `StartLine` and `EndLine` set to the
  lines around each hit (about 40 either side), not the whole file.
- **Never read a generated or very large file whole:** translations (`translations/*.json`), lockfiles
  (`package-lock.json`, `composer.lock`), `graph.json`, anything under `docs/generated/`. Search them, then read a
  range.
- **Batch:** put independent searches and reads in one turn, as several tool calls at once, not one per turn.
- **Check a path before opening it:** list its folder or search for the name first; don't guess paths you haven't seen.
- **Read once:** read CLAUDE.md and each skill's SKILL.md once per run and keep what they say; don't read them again.
