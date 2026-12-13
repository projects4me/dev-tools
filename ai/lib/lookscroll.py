"""Scroll positions for `ai look --scroll` (adt-5626): which positions to shoot, and the script that scrolls the
page's scroll container to one of them before a shot.

The container is the element given with `--scroll-container`, or else the scrollable element that hides the most
content (the largest scroll range) among those covering at least MIN_COVER of the viewport; the document counts as
one. Not the largest visible area: the document always covers the viewport, and an app page whose long list scrolls
inside an inner element often lets the document scroll a few pixels too. The script reports which element it
scrolled, so the shots can be checked against the right one."""

import json

from .common import AiError

POSITIONS = ("top", "middle", "bottom")
MIN_COVER = 0.2         # share of the viewport a container must cover to be picked (keeps out small side lists)

# {container, scrollTop, scrollHeight, scrollable, fallback}: fallback is true when the selector matched nothing here
# and the automatic pick was used instead; {error} when the selector is not valid CSS.
SCRIPT = """(() => {
  const selector = %(selector)s, position = %(position)s, minCover = %(min_cover)s;
  const root = document.scrollingElement;
  const scrolls = (el) => el.scrollHeight > el.clientHeight + 1;
  const describe = (el) => {
    if (el === root) return "document";
    let name = el.tagName.toLowerCase();
    if (el.id && !/^ember\\d+$/.test(el.id)) name += "#" + CSS.escape(el.id);
    for (const c of el.classList) name += "." + CSS.escape(c);
    return name;
  };
  const visibleArea = (el) => {
    if (el === root) return innerWidth * innerHeight;
    const r = el.getBoundingClientRect();
    return Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0)) *
           Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0));
  };
  const pick = () => {
    const found = [...document.querySelectorAll("*")].filter(
      (e) => e !== root && scrolls(e) && /(auto|scroll|overlay)/.test(getComputedStyle(e).overflowY));
    if (root && scrolls(root)) found.push(root);
    const range = (e) => e.scrollHeight - e.clientHeight;
    const big = found.filter((e) => visibleArea(e) >= minCover * innerWidth * innerHeight);
    big.sort((a, b) => range(b) - range(a));
    return big[0] || root;
  };
  let el = null;
  if (selector) {
    try { el = document.querySelector(selector); } catch (e) { return {error: "is not a valid CSS selector"}; }
  }
  const fallback = Boolean(selector) && !el;
  el = el || pick();
  const max = el.scrollHeight - el.clientHeight;
  el.scrollTo({top: position === "top" ? 0 : position === "middle" ? Math.round(max / 2) : max, behavior: "instant"});
  return {container: describe(el), scrollTop: el.scrollTop, scrollHeight: el.scrollHeight, scrollable: max > 0,
          fallback};
})()"""


def parse_positions(text):
    """The positions in `text` ('top,middle,bottom' or any subset), in the order given, without duplicates; ()
    for None."""
    if text is None:
        return ()
    found = []
    for part in text.split(","):
        position = part.strip().lower()
        if not position:
            continue
        if position not in POSITIONS:
            raise AiError(f"--scroll: '{part.strip()}' is not a position (use {', '.join(POSITIONS)})")
        if position not in found:
            found.append(position)
    if not found:
        raise AiError(f"--scroll needs at least one position ({', '.join(POSITIONS)})")
    return tuple(found)


def script(position, selector=None):
    """The JavaScript expression that scrolls the container to `position` and reports it."""
    if position not in POSITIONS:
        raise ValueError(position)
    return SCRIPT % {"selector": json.dumps(selector), "position": json.dumps(position),
                     "min_cover": json.dumps(MIN_COVER)}


def check(value, selector):
    """The scroll script's result as {container, scrollable, fallback}; an invalid selector fails the run."""
    if value.get("error"):
        raise AiError(f"--scroll-container '{selector}' {value['error']}")
    return {"container": value.get("container"), "scrollable": bool(value.get("scrollable")),
            "fallback": bool(value.get("fallback"))}
