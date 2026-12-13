"""`ai look prometheus <route>...`: screenshots of Prometheus routes on this branch (after) and on origin/dev
(before), at phone, tablet and desktop widths in light and dark, each pair joined side by side.

Both trees get a development build in their Prometheus test container (`p4m test build`), served on loopback
against gaia-dev and signed in as the gaia-mcp.env user (adt-5593: gaia-dev, not Mirage)."""

import html
import re
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

from . import apitester, cdp, lookscroll, lookserve, results, screen, uishots
from .common import (AiError, STATE_DIR, devstack_locked, git, p4m, repo_dir, run, run_workspace, say,
                     state_locked)

SIZES = ((390, 844), (768, 1024), (1280, 800))      # phone, tablet, desktop: (width, height) in px
THEMES = ("light", "dark")
SIDES = ("before", "after")
WORKERS = 4             # browsers at once
CAPTION = 28            # px above each half of a pair
GAP = 12                # px between the halves
DEV_WORKTREE = "prometheus-dev"


def parse_routes(routes):
    """App paths ('/' first), without duplicates; a full URL or an empty one is refused."""
    found = []
    for raw in routes:
        route = raw.strip()
        if not route or re.match(r"^[a-z][a-z0-9+.-]*://", route, re.I):
            raise AiError(f"'{raw}' is not an app route: give the path, e.g. /app/project/adt/issues")
        route = route if route.startswith("/") else "/" + route
        if route not in found:
            found.append(route)
    return found


def slug(route):
    """A folder name for a route: '/' is 'home'."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", route).strip("-.") or "home"


def out_dir():
    """This checkout's look folder: one per Talos run workspace, else the workspace's."""
    root = run_workspace()
    return STATE_DIR / "look" / (root.name if root else "workspace")


def shots(routes, base, positions=()):
    """[{route, width, height, theme, position, before, after, pair}] with the PNG paths under `base`: one per
    scroll position when `positions` are given (position in the file name), else one unscrolled (position None)."""
    slugs, found = {}, []
    for route in routes:
        name = slug(route)
        slugs[name] = slugs.get(name, 0) + 1
        folder = Path(base) / (name if slugs[name] == 1 else f"{name}-{slugs[name]}")
        for width, height in SIZES:
            for theme in THEMES:
                for position in positions or (None,):
                    stem = f"{width}-{theme}" + (f"-{position}" if position else "")
                    found.append({"route": route, "width": width, "height": height, "theme": theme,
                                  "position": position,
                                  **{side: folder / f"{stem}-{side}.png" for side in (*SIDES, "pair")}})
    return found


def page_loads(found):
    """The shots grouped by page load: every position of a route, width and theme is shot from one load."""
    groups = {}
    for shot in found:
        groups.setdefault((shot["route"], shot["width"], shot["theme"]), []).append(shot)
    return list(groups.values())


def session(grant, now=None):
    """The ember-simple-auth session the oauth2 authenticator would store for a token response, without the refresh
    token: it is single-use, and every shot starts from this one session, so the first page to refresh would sign
    all the others out. Without it the app never refreshes; the access token outlasts a run."""
    data = {"authenticator": "authenticator:oauth2", **{k: v for k, v in grant.items() if k != "refresh_token"}}
    if grant.get("expires_in"):
        data["expires_at"] = int(((now if now is not None else time.time()) + int(grant["expires_in"])) * 1000)
    return {"authenticated": data}


def sign_in(dist):
    """(session, timezone) of the gaia-mcp.env user (GAIA_EMAIL, GAIA_PASSWORD) on the Gaia the build talks to
    (gaia-dev), signed in through the build's own OAuth client as the sign-in page would. The timezone is the
    profile's (None when unknown): the browser runs in it, or the app asks to change it over the page."""
    try:
        host, client_id, secret = lookserve.api_settings(dist)
    except (OSError, ValueError) as e:
        raise AiError(f"can't sign in to the build in {dist}: {e}")
    base, grant = apitester.login("dev", client=(client_id, secret), base=host)
    try:
        me = apitester.get_json(base, "/api/v1/user/me", grant["access_token"])
        timezone = me["data"]["attributes"].get("timezone") or None
    except (AiError, ValueError, KeyError, TypeError):
        timezone = None
    return session(grant), timezone


def pair_page(shot, labels):
    """HTML that puts the before and after shots side by side, each under its caption."""
    width, height = shot["width"], shot["height"]
    where = f", scrolled to the {shot['position']}" if shot.get("position") else ""
    halves = "".join(
        f'<figure><figcaption>{html.escape(labels[side] + where)}</figcaption>'
        f'<img src="{shot[side].resolve().as_uri()}" width="{width}" height="{height}"></figure>'
        for side in SIDES)
    return ("<!doctype html><meta charset=\"utf-8\"><style>"
            f"body{{margin:0;display:flex;gap:{GAP}px;background:#9aa0a6}}figure{{margin:0}}"
            f"figcaption{{height:{CAPTION}px;line-height:{CAPTION}px;padding:0 8px;font:14px sans-serif;"
            "background:#202124;color:#fff;white-space:nowrap;overflow:hidden}img{display:block}"
            f"</style>{halves}")


def pair_size(shot):
    return 2 * shot["width"] + GAP, shot["height"] + CAPTION


# --- builds ----------------------------------------------------------------------------------------------------

def build(src, dist):
    """A development build of the checkout at `src`, copied to `dist` (p4m prints its progress)."""
    try:
        run(p4m("test", "build", "--src", str(src), "--out", str(dist)), capture=False)
    except AiError:
        raise AiError(f"the Prometheus build of {src} failed (see p4m's message above)")
    if not (Path(dist) / "index.html").is_file():
        raise AiError(f"the Prometheus build of {src} has no index.html in {dist}")


def dev_worktree(sha):
    """A detached worktree of prometheus at `sha` (origin/dev), created or moved there; returns its path."""
    path = STATE_DIR / "look" / DEV_WORKTREE
    if (path / ".git").is_file() and run(["git", "rev-parse", "--is-inside-work-tree"], cwd=path, check=False):
        run(["git", "checkout", "--detach", "-f", sha], cwd=path)
        run(["git", "clean", "-fdq"], cwd=path)
    else:
        shutil.rmtree(path, ignore_errors=True)
        git("prometheus", "worktree", "prune")
        git("prometheus", "worktree", "add", "--detach", "-f", str(path), sha)
    return path


def build_dev(dist):
    """Build origin/dev (fetched first) into `dist`; returns its short sha. Parallel runs share the worktree and
    its test container, so one builds at a time."""
    git("prometheus", "fetch", "origin", "dev", "--quiet")
    sha = git("prometheus", "rev-parse", "origin/dev")
    with state_locked("look-dev", wait_seconds=1800, waiting="waiting for another ai look's origin/dev build"):
        build(dev_worktree(sha), dist)
    return sha[:8]


# --- shots -----------------------------------------------------------------------------------------------------

def shoot_route(browser_mod, browser, url, steps, width, height, timezone=None):
    """Shots of one load of an app route, each once the page has settled: `steps` is [(png, script or None)], the
    script run before its shot. Returns [(settled, script value)] per step (cdp.shoot_steps)."""
    for png, _ in steps:
        png.parent.mkdir(parents=True, exist_ok=True)
        png.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="ai-look-", ignore_cleanup_errors=True) as work:
        return cdp.shoot_steps(browser_mod, browser, url, steps, width, height, work,
                               extra=("--ignore-certificate-errors",), timezone=timezone)


def join_pair(browser_mod, browser, shot, labels):
    """The before and after shots side by side in one PNG (a static local page: `--screenshot` is enough)."""
    page = shot["pair"].with_suffix(".html")
    page.write_text(pair_page(shot, labels), encoding="utf-8")
    try:
        with tempfile.TemporaryDirectory(prefix="ai-look-", ignore_cleanup_errors=True) as work:
            browser_mod.screenshot(browser, page, shot["pair"], *pair_size(shot), work)
    finally:
        page.unlink(missing_ok=True)


def take(found, bases, labels, browser_mod, browser, timezone=None, container=None):
    """Shoot every route on both sides, then join each pair. `bases[(side, theme)]` is the server's URL; the
    browser runs in `timezone` when given; scrolled shots scroll `container` (a CSS selector) or the one
    lookscroll picks. Returns (the shots that were still loading when their time ran out, the containers
    scrolled as [{route, width, side, container}])."""
    def side_load(job):
        group, side = job
        first = group[0]
        url = bases[(side, first["theme"])] + first["route"]
        steps = [(shot[side], lookscroll.script(shot["position"], container) if shot["position"] else None)
                 for shot in group]
        results = shoot_route(browser_mod, browser, url, steps, first["width"], first["height"], timezone)
        slow = [shot[side] for shot, (done, _) in zip(group, results) if not done]
        scrolled = [{"route": first["route"], "width": first["width"], "side": side,
                     **lookscroll.check(value, container)} for _, value in results if value]
        return slow, scrolled

    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [pool.submit(side_load, (group, side)) for group in page_loads(found) for side in SIDES]
        try:
            done = [job.result() for job in jobs]
        except AiError:
            pool.shutdown(wait=False, cancel_futures=True)      # don't load every other page first
            raise
        list(pool.map(lambda shot: join_pair(browser_mod, browser, shot, labels), found))
    return [png for slow, _ in done for png in slow], [entry for _, scrolled in done for entry in scrolled]


def containers_report(scrolled):
    """Lines for the output: per route and side the element(s) scrolled and at which widths, e.g.
    '/app/x after: div.feed (390px); document (768, 1280px)', then a WARNING per route, side and width where the
    container doesn't scroll (its shots are all alike) or the --scroll-container selector matched nothing."""
    lines, warnings, by_route = [], [], {}
    for entry in scrolled:
        widths = by_route.setdefault((entry["route"], entry["side"]), {}).setdefault(entry["container"], [])
        if entry["width"] not in widths:
            widths.append(entry["width"])
        where = f"{entry['route']} {entry['width']}px {entry['side']}"
        if entry.get("fallback"):
            warning = f"WARNING: --scroll-container matched nothing on {where}; scrolled {entry['container']} instead"
        elif not entry.get("scrollable", True):
            warning = f"WARNING: {entry['container']} does not scroll on {where}: its positions look the same"
        else:
            continue
        if warning not in warnings:
            warnings.append(warning)
    for (route, side), found in by_route.items():
        parts = [f"{name} ({', '.join(str(w) for w in widths)}px)" for name, widths in found.items()]
        lines.append(f"{route} {side}: {'; '.join(parts)}")
    return lines + warnings


def cmd_look(args):
    routes = parse_routes(args.routes)
    positions = lookscroll.parse_positions(args.scroll)
    if args.scroll_container and not positions:
        raise AiError("--scroll-container needs --scroll (e.g. --scroll top,middle,bottom)")
    browser_mod, config = screen.talos_module("ideas.browser"), screen.talos_module("config")
    try:
        cfg = config.settings()
    except (OSError, ValueError):
        cfg = {}
    try:
        browser = browser_mod.find(cfg.get("browserBin"))
    except config.TalosError as e:
        raise AiError(str(e))
    src = repo_dir("prometheus")
    branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=src)
    base = out_dir()
    fingerprint = results.tree_fingerprint("prometheus")
    shutil.rmtree(base, ignore_errors=True)
    uishots.clear()            # its pairs are gone now: a failed run must not leave a record of them
    dists = {side: base / "build" / side for side in SIDES}
    try:
        say(f"building this branch ({branch}) from {src}")
        build(src, dists["after"])
        say("building origin/dev")
        dev_sha = build_dev(dists["before"])
        labels = {"before": f"before: origin/dev {dev_sha}", "after": f"after: {branch}"}
        found = shots(routes, base, positions)
        signed = {side: (None, None) if args.signed_out else sign_in(dists[side]) for side in SIDES}
        sessions = {side: signed[side][0] for side in SIDES}
        timezone = signed["after"][1]
        say(f"taking {len(found) * 2} shots ({len(routes)} route(s) x {len(SIZES)} widths x {len(THEMES)} themes x "
            + (f"{len(positions)} scroll positions x " if positions else "")
            + f"before/after){', signed out' if args.signed_out else ''}")
        with devstack_locked(), ExitStack() as servers:
            bases = {(side, theme): servers.enter_context(lookserve.serving(dists[side], sessions[side], theme))
                     for side in SIDES for theme in THEMES}
            try:
                slow, scrolled = take(found, bases, labels, browser_mod, browser, timezone, args.scroll_container)
            except (cdp.CdpError, config.TalosError) as e:
                raise AiError(f"headless Chrome failed: {e}")
    finally:
        shutil.rmtree(base / "build", ignore_errors=True)
    for png in slow:
        say(f"WARNING: still loading after {cdp.SETTLE_LIMIT}s, shot as it was: {png}")
    if scrolled:
        say("scrolled (check it is the element the change is about; --scroll-container picks another):")
        for line in containers_report(scrolled):
            say(f"  {line}")
    say("side by side (before | after); open them with Read:")
    for shot in found:
        where = f" {shot['position']}" if shot["position"] else ""
        say(f"  {shot['route']}  {shot['width']}px {shot['theme']}{where}: {shot['pair']}")
    stem = "<width>-<theme>-<position>" if positions else "<width>-<theme>"
    say(f"single shots: {base / '<route>' / (stem + '-before.png')} and -after.png")
    if results.tree_fingerprint("prometheus") != fingerprint:
        say("WARNING: the tree changed while the shots were taken; `ai ship` won't accept them: run `ai look` again")
        return 0
    if slow:
        say("WARNING: some shots were still loading, so `ai ship` won't take this run as evidence: run `ai look` again")
        return 0
    uishots.record(fingerprint, [{"route": s["route"], "width": s["width"], "theme": s["theme"],
                                  **({"position": s["position"]} if s["position"] else {}),
                                  "pair": str(s["pair"])} for s in found])
    return 0
