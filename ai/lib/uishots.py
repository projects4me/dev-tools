"""The screenshot gate of `ai ship` for Prometheus UI changes (adt-5594).

`ai look` records the pairs it took, tied to the tree like `ai test`'s run (results.tree_fingerprint). A branch that
changes .hbs or .scss files in prometheus ships only with the pairs of the current tree, which are attached to the
issue and listed in the PR, or with a written reason (ship.json `noScreenshots`), which the hand-off shows.
"""

import html
import json
import shutil
import tempfile
from pathlib import Path

from . import results, testmap
from .common import AiError, STATE_DIR, checkout_state_file, repo_dir

UI_SUFFIXES = (".hbs", ".scss")


def _file():
    return checkout_state_file("look-last", ".json")


def record(fingerprint, pairs):
    """Store the pairs [{route, width, theme, pair}] shot of the tree `fingerprint` (a PNG path as string)."""
    STATE_DIR.mkdir(exist_ok=True)
    _file().write_text(json.dumps({"fingerprint": fingerprint, "pairs": pairs}, indent=2), encoding="utf-8")


def clear():
    _file().unlink(missing_ok=True)


def last():
    path = _file()
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
        rec["fingerprint"], rec["pairs"]
        return rec
    except (ValueError, KeyError, TypeError):
        return None            # unreadable (half-written): the same as no record, the gate then says to run `ai look`


def ui_files(repo, base_ref):
    """The template and style files this branch changes; only prometheus has them."""
    if repo != "prometheus":
        return []
    return [f for f in testmap.changed_files(repo_dir(repo), base_ref) if f.endswith(UI_SUFFIXES)]


def gate(repo, base_ref, reason=None):
    """None when the change has no template or style files. Otherwise {"files", "pairs", "reason"}: the pairs
    `ai look` recorded for the current tree, or the reason given; refuses with a message when there is neither."""
    files = ui_files(repo, base_ref)
    if not files:
        return None
    rec = last()
    current = rec is not None and rec["fingerprint"] == results.tree_fingerprint(repo)
    if current and rec["pairs"] and all(Path(p["pair"]).exists() for p in rec["pairs"]):
        return {"files": files, "pairs": rec["pairs"], "reason": None}
    if reason is not None and not isinstance(reason, str):
        raise AiError("ship.json `noScreenshots` must be a text reason")
    if reason and reason.strip():
        return {"files": files, "pairs": [], "reason": reason.strip()}
    if rec is None:
        why = "no recorded `ai look`"
    elif not current:
        why = "the tree changed since the last `ai look`"
    else:
        why = "the last `ai look` took no shots, or its files are gone"
    raise AiError(f"this change touches {len(files)} template/style file(s) ({', '.join(files[:3])}"
                  f"{', ...' if len(files) > 3 else ''}) and {why}: run `dev-tools/ai/ai look prometheus <route>...` "
                  "on the affected routes on the final tree and compare the shots with the issue's expected "
                  "result, or give a `noScreenshots` reason in ship.json (e.g. a style no route shows, or a change that only deletes files)")


def label(pair):
    where = f", scrolled to the {pair['position']}" if pair.get("position") else ""
    return f"{pair['route']} {pair['width']}px {pair['theme']}{where}"


def file_name(pair):
    """A unique attachment name: every route has the same pair file names ('<width>-<theme>[-<position>]-pair.png')
    under its own folder, so the folder goes in front."""
    path = Path(pair["pair"])
    return f"{path.parent.name}-{path.name}"


def pr_section(result):
    """Markdown for the PR description, or ""."""
    if not result:
        return ""
    if result["reason"]:
        return f"## Screenshots\nNone: {result['reason']}"
    items = "\n".join(f"- {label(p)} (`{file_name(p)}`)" for p in result["pairs"])
    return f"## Screenshots\nBefore (origin/dev) and after, attached to the issue:\n{items}"


def notes_html(result):
    if not result:
        return ""
    if result["reason"]:
        return f"<p><strong>Screenshots</strong>: none. Reason: {html.escape(result['reason'])}</p>"
    return ("<p><strong>Screenshots</strong> (before | after, attached to this issue):</p><ul>"
            + "".join(f"<li>{html.escape(label(p))}: <code>{html.escape(file_name(p))}</code></li>"
                      for p in result["pairs"]) + "</ul>")


def attach(result, issue, attach_file, done=(), on_attached=None):
    """Attach each pair to the issue through `attach_file(issue_number=, file_path=)` under its unique name.
    Names in `done` are skipped; `on_attached(name)` runs after each, so a retry doesn't duplicate files."""
    if not result or not result["pairs"]:
        return
    missing = [p["pair"] for p in result["pairs"] if not Path(p["pair"]).exists()]
    if missing:
        raise AiError(f"the recorded shots are gone ({missing[0]}): run `dev-tools/ai/ai look prometheus <route>...` "
                      "again, then ship")
    with tempfile.TemporaryDirectory() as tmp:
        for pair in result["pairs"]:
            name = file_name(pair)
            if name in done:
                continue
            target = Path(tmp) / name
            shutil.copyfile(pair["pair"], target)
            attach_file(issue_number=issue, file_path=str(target))
            if on_attached:
                on_attached(name)
