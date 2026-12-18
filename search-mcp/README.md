# search-mcp — read-only code search for agy runs

A stdio MCP server with two read-only tools over a Talos run folder. agy (Google Antigravity) has no search tool: it
greps through `run_command` and then reads whole files one by one, so an agy run took about 41 tool calls before its
first edit where a Claude run took about 7. Claude Code has Grep and Read, so Talos gives this server to agy runs only.
Pure Python standard library plus `git`: nothing to install.

## Tools

Both are annotated `readOnlyHint: true`.

| Tool | Arguments | Reply |
|---|---|---|
| `search` | `pattern` (Perl-style regex), `fixed_strings`, `ignore_case`, `paths` (globs), `context` (0–10 lines) | each match as `<line>: <text>` (context lines `<line>- <text>`) under its file's path, at most 200 matching lines; the reply says when there were more |
| `read_ranges` | `files`: up to 20 `{path, start, end}` (start defaults to 1, end to the end of the file) | each range line-numbered under `==> <path>, lines a-b of n <==`; at most 2000 lines and 120,000 characters in all, lines longer than 2000 characters clipped; a cut says where it stopped and which files weren't read |

- **Lines** end at `\n` only, as git counts them (a form feed or U+2028 doesn't start a new one), a `\r` before it
  dropped, so search hits and read_ranges agree. Only regular files are read (a FIFO or device is refused), and only
  as far as the reply can use: a line keeps its first 16 KB, and past the lines asked for the file is read on only
  to count its lines, up to 32 MB (a larger one shows as "a file too large to count").
- **Time limit:** one search gets 30 seconds over all checkouts; then git is stopped with every process it started
  (its own process group on POSIX, `taskkill /T` on Windows) and the reply is an error asking for a narrower pattern
  or paths.
- **What is searched:** `git grep` (tracked and untracked files, not what git ignores, no binaries) in each git
  checkout of the run folder: the folder itself when it is one, and every top-level entry that is one (dot-named
  entries left out, so the `.dev-tools-runtime` link doesn't repeat `dev-tools`). A git built without Perl regexes
  gets POSIX extended ones. Context lines are read from the files.
- **Path globs** are relative to the run folder: `dev-tools/talos/**/*.py` (a first part that names a checkout searches
  only that one), `*.py` (no `/`: that file name in any folder), `lib/**` (inside every checkout).
- **Paths** are relative to the run folder, or absolute inside it. Refused: `..`, anything outside the folder once
  links are resolved; a top-level link to a checkout (Talos links `dev-tools` to the runtime copy) is followed, any
  other link out of the folder is not. A refused or unreadable file gets its own `==> … <==` line and the other files
  are still read. Talos' own `.agents/` folder in the run folder is neither read nor searched.
- **Agents with denied paths don't get it:** the server doesn't keep an agent's `Read(<glob>)` denials (the agy guard
  hook keeps them for agy's own tools, and Talos' rules stay Talos'), so Talos gives the server only to agy runs of
  agents without such denials (`talos/lib/engines/agy.py` `may_search`). Paths outside the run folder are refused for
  everyone, and git never searches what it ignores (`*.env`, `*.local.json`).
- A bad argument (`fixed_strings` and `ignore_case` must be true or false) or pattern is a tool result with
  `isError` and git's or the server's message.

## Run

`server.py <run folder>`. Talos writes it into an agy run's `.agents/mcp_config.json` (`talos/lib/mcp.py`
`search_server`, from `AntigravityEngine.prepare`) as `search`, and allows its tools with the rule `mcp(search/*)`;
`may_search` in `talos/lib/engines/agy.py` decides both.

It has no `search-mcp` / `search-mcp.cmd` launchers, on purpose, like gaia-mcp's server: only Talos starts it, as
`[sys.executable, <copy Talos runs from>/search-mcp/server.py, <run folder>]`. A launcher would pick its own Python
and hand over to the runtime copy by itself; Talos already runs from that copy and must start the server with the
same Python on Windows and Linux.

## Tests

`dev-tools/ai/ai test dev-tools` (or, from this folder, `python -m unittest discover -s tests`): both tools against a
real run folder in a temp dir (git checkouts, a top-level link and a link out of the folder where links can be made),
and `server.py` end to end over stdio.
