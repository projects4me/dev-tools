"""`ai design-review`: run the design-reviewer agent headless on a repo's change and record its verdict for the
exact tree it reviewed (reviewrecord), which `ai ship` turns into the PR body's design-review line. The engine is
Claude (`claude -p`, headless.py) or, with `--engine agy`, Antigravity (`agy -p`, agyreview.py, adt-5850): same
agent instructions, same diff on stdin, read-only either way.
"""

import os
import re
import subprocess

from . import agyreview, headless, results, reviewrecord
from .common import WORKSPACE, AiError, base_branch, config, git, repo_dir, run_workspace, say

AGENT = "design-reviewer"
ENGINES = ("claude", "agy")
TOOLS = "Read,Grep,Glob"
MAX_TURNS = 40
TIMEOUT_SECONDS = 1200


def default_engine():
    """The engine `design-reviewer` runs on without --engine: `designReviewEngine` in config(.local).json, else Claude."""
    engine = config().get("designReviewEngine") or ENGINES[0]
    if isinstance(engine, str):
        engine = engine.strip().lower()
    if engine not in ENGINES:
        raise AiError(f"designReviewEngine {engine!r} in config.json / config.local.json is not one of {', '.join(ENGINES)}")
    return engine


def agent_file():
    """The design-reviewer definition of the workspace this runs in (`.claude/agents/design-reviewer.md`)."""
    path = (run_workspace() or WORKSPACE) / ".claude" / "agents" / f"{AGENT}.md"
    if not path.exists():
        raise AiError(f"no {AGENT} agent at {path}")
    return path


def parse_agent(text):
    """(model, instructions) from an agent file: its frontmatter `model` and the body after the frontmatter."""
    model, body = None, text
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.S)
    if match:
        body = match.group(2)
        found = re.search(r"^model:\s*(\S+)", match.group(1), re.M)
        model = found.group(1) if found else None
    return model, body.strip()


def review_prompt(repo, folder, base, diff, untracked):
    new_files = "\n".join(untracked) or "(none)"
    return (f"Review the change in the repo `{repo}` (folder `{folder}`) against `origin/{base}`.\n"
            "The diff is below, so don't run git; read the repo's CLAUDE.md and any file you need with Read, Grep "
            "and Glob. Report in the format your instructions give.\n\n"
            f"New untracked files (read them):\n{new_files}\n\n```diff\n{diff}\n```\n")


def change(repo):
    """The working tree's change against the merge base with the base branch, and the untracked files."""
    base = base_branch(repo)
    merge_base = git(repo, "merge-base", f"origin/{base}", "HEAD")
    diff = git(repo, "diff", merge_base)
    untracked = sorted(git(repo, "ls-files", "-o", "--exclude-standard").splitlines())
    if not diff and not untracked:
        raise AiError(f"{repo} has no change against origin/{base} to review")
    return base, diff, untracked


def review(engine, repo, base, diff, untracked):
    """The design-reviewer's report on `engine`. agy runs in a scratch folder, so it gets the repo's absolute path,
    and not the agent's `model`, which names a Claude model: agy uses its own default."""
    model, instructions = parse_agent(agent_file().read_text(encoding="utf-8"))
    cwd = run_workspace() or WORKSPACE
    if engine == "agy":
        return agyreview.ask(review_prompt(repo, repo_dir(repo), base, diff, untracked), instructions, cwd,
                             TIMEOUT_SECONDS)
    return headless.ask(review_prompt(repo, os.path.relpath(repo_dir(repo), cwd), base, diff, untracked),
                        instructions, cwd, TOOLS, MAX_TURNS, TIMEOUT_SECONDS, model)


def cmd_design_review(args):
    """Review the repo's change headless, record the verdict for the tree and print the report."""
    repo = args.repo
    engine = args.engine or default_engine()
    started = results.tree_fingerprint(repo)
    base, diff, untracked = change(repo)
    try:
        report = review(engine, repo, base, diff, untracked)
    except subprocess.TimeoutExpired:
        raise AiError(f"{AGENT} gave no report within {TIMEOUT_SECONDS // 60} minutes; nothing recorded")
    found = reviewrecord.verdict(report)
    stale = results.changed_since(repo, started)
    reviewrecord.record(repo, started, found, report, stale=stale, engine=engine)
    say(report)
    say(f"\ndesign review ({engine}): {reviewrecord.describe(dict(found, stale=stale))} (recorded for this tree)")
    return 0 if found["clean"] and not stale else 1
