"""`ai context <issue>`: a deterministic context pack for starting an issue.

From the issue's text it finds the files, classes and endpoints it names, and prints for each file an
outline (classes, functions and methods with line numbers) instead of the whole file, plus the related
tests, api-tester cases, recent commits and the issue's links (blocked by, blocks, parent, children, split,
relates). Read only the parts you then need with Read (offset/limit) or `sed -n a,bp`.
"""

import json
import re
import subprocess
from pathlib import Path

from . import gaiapack, issuelinks
from .common import PROJECT_FOR_REPO, git, repo_dir, say, strip_html, tracker_call

_PHP_DECL = re.compile(r"^\s*(?:abstract\s+|final\s+)?(?:class|interface|trait)\s+\w+"
                       r"|^\s*(?:(?:public|protected|private|static|abstract|final)\s+)*function\s+&?\w+\s*\(")
_JS_DECL = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+\w+"
                      r"|^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*\w+\s*\("
                      r"|^\s*@(?:action|tracked|service)\b.*"
                      r"|^\s*(?:get |set |async |static )?(?!(?:if|for|while|switch|catch|return)\b)\w+\s*"
                      r"\([^)]*\)\s*\{\s*$"
                      r"|^\s*(?:export\s+)?const\s+\w+\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>"
                      r"|^\s*\w+\s*:\s*(?:attr|belongsTo|hasMany)\(")
_FEATURE_DECL = re.compile(r"^\s*(?:Feature|Scenario(?: Outline)?|Background):")
_SKIP_WORDS = {"null", "true", "false", "none", "status", "test", "id"}
# Lines for the file sections: the issue text decides how many files there are, and Talos puts the whole pack into
# every fresh session's prompt. With the header, links (10 per group) and, for Gaia, its own capped section
# (gaiaPackLines), a pack stays a few hundred lines. The notice naming the files left out, printed after them, is extra.
FILE_LINES = 200


def _candidates(text):
    """Path-like strings, class-like names and API endpoints mentioned in the issue text."""
    paths = set(re.findall(r"[\w./-]+/[\w.-]+\.(?:php|js|ts|hbs|json|feature|sql|py|md|scss|yml|yaml)\b", text))
    classes = set(re.findall(r"\b([A-Z][a-zA-Z0-9]+(?:Controller|Component|Service|Settings|Sender|Mapper|"
                             r"Notification|Mailer|Model|Behavior|Helper|Adapter|Serializer|Test))\b", text))
    classes |= set(re.findall(r"(?:\\|::|\b)([A-Z][a-z]+[A-Z][A-Za-z]+)::", text))
    endpoints = set(re.findall(r"/api/v1/([a-z][a-z0-9_]*)", text))
    return paths, classes, endpoints


def _ls_files(repo):
    return git(repo, "ls-files").splitlines()


def resolve(repo, paths, classes, endpoints):
    """Map the candidates to files that exist in the repo."""
    files = _ls_files(repo)
    found = {}
    for p in paths:
        p = p.lstrip("./")
        for f in files:
            if f == p or f.endswith("/" + p):
                found.setdefault(f, "named")
    for c in classes:
        for f in files:
            if Path(f).stem == c:
                found.setdefault(f, f"class {c}")
    for e in endpoints:
        ctrl = e[:1].upper() + e[1:] + "Controller.php"
        for f in files:
            if f.endswith("/" + ctrl) or f.endswith(f"/metadata/model/{e[:1].upper() + e[1:]}.php"):
                found.setdefault(f, f"endpoint /api/v1/{e}")
    return found


def outline(path, limit=60):
    """Declarations with line numbers (the file's shape, not its body)."""
    p = Path(path)
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    decl = _PHP_DECL if p.suffix == ".php" else _JS_DECL if p.suffix in (".js", ".ts") else \
        _FEATURE_DECL if p.suffix == ".feature" else None
    if not decl:
        return [f"({len(lines)} lines)"]
    out = [f"{i}: {l.strip()[:140]}" for i, l in enumerate(lines, 1) if decl.search(l)]
    if len(out) > limit:
        out = out[:limit] + [f"… {len(out) - limit} more"]
    return [f"({len(lines)} lines)"] + out


def related_tests(repo, f):
    """Tests named after the file first, then tests that mention its class as a whole word."""
    stem = Path(f).stem.replace("Controller", "")
    by_name = [t for t in git(repo, "ls-files", "--", "tests", check=False).splitlines()
               if stem.lower() in Path(t).name.lower()]
    by_word = git(repo, "grep", "-l", "-w", Path(f).stem, "--", "tests", "tools/api-tester/apis",
                  check=False).splitlines()
    seen, out = set(), []
    for t in by_name + by_word:
        if t != f and t not in seen and not t.endswith(".result.cache"):
            seen.add(t)
            out.append(t)
    return out[:6]


def api_cases(repo, endpoint):
    """api-tester case ids hitting /api/v1/<endpoint> (gaia only)."""
    d = repo_dir(repo) / "tools" / "api-tester" / "apis"
    if not d.exists():
        return {}
    out = {}
    for catalog in ("client.json", "acl.json"):
        text = (d / catalog).read_text(encoding="utf-8", errors="replace") if (d / catalog).exists() else ""
        ids = [i for i in re.findall(r'"id"\s*:\s*"([^"]*' + re.escape(endpoint) + r'[^"]*)"', text, flags=re.I)
               if not i.startswith("{")]
        if ids:
            out[catalog] = ids
    return out


def file_section(repo, f, why):
    """The lines printed for one resolved file: its outline, related tests and recent commits."""
    lines = ["", f"== {f}  ({why})"] + [f"  {line}" for line in outline(repo_dir(repo) / f)]
    tests = related_tests(repo, f)
    if tests:
        lines.append("  tests: " + ", ".join(tests))
    log = git(repo, "log", "--oneline", "-3", "--", f, check=False)
    if log:
        lines.append("  recent: " + " | ".join(log.splitlines()))
    return lines


def by_relevance(found):
    """(file, why) pairs, the files the issue names by path first, then by class, then by endpoint; by name within."""
    rank = {"named": 0, "class": 1, "endpoint": 2}
    return sorted(found.items(), key=lambda item: (rank[item[1].split()[0]], item[0]))


def within_cap(sections, cap=FILE_LINES):
    """The sections ((file, lines), in order) that fit in `cap` lines, then one line naming the files left out."""
    out, left, over = [], cap, []
    for f, lines in sections:
        if len(lines) <= left:
            out += lines
            left -= len(lines)
        else:
            over.append(f)
    if over:
        out += ["", f"over the {cap}-line cap, not outlined: " + ", ".join(over)]
    return out


def cmd_context(args):
    issue = tracker_call("get_issue", issue_number=args.issue)
    repo = args.repo or next((r for r, p in PROJECT_FOR_REPO.items() if p == issue["project"]), "gaia")
    text = strip_html(issue.get("description")) + "\n" + "\n".join(strip_html(c["comment"])
                                                                    for c in issue.get("comments") or [])
    paths, classes, endpoints = _candidates(issue.get("description", "") + text)
    found = resolve(repo, paths, classes, endpoints)
    if args.json:       # only the predicted files (Talos' overlap hold); empty when the text names none
        print(json.dumps({"issue": args.issue, "repo": repo, "files": sorted(found)}))
        return
    say(f"#{issue['issueNumber']} [{issue['status']}] {issue['subject']}  (repo {repo})")

    say("\nlinks:")
    for line in issuelinks.report(args.issue):
        say(f"  {line}")

    if not found:
        say("\nno files resolved from the issue text; search with Grep for its key terms")
    for line in within_cap([(f, file_section(repo, f, why)) for f, why in by_relevance(found)]):
        say(line)
    for e in sorted(endpoints):
        cases = api_cases(repo, e)
        for catalog, ids in cases.items():
            say(f"\napi-tester {catalog} cases for {e} ({len(ids)}): " + ", ".join(ids[:20])
                + (" …" if len(ids) > 20 else ""))
    if repo == "gaia":
        say("\n== Gaia pack")
        for line in gaiapack.build(repo_dir(repo), text, endpoints):
            say(line)
    say("\nNext: read only the line ranges you need (Read offset/limit), not whole files.")
