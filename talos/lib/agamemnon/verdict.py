"""What Agamemnon reads from `ai test`'s verdict lines ("  FAIL <name>  (known…)" / "(flaky…)" /
"<-- unexpected"): the one place for that format, shared by test-base and lint-base."""
import re

# one failing test or lint error; the name may hold spaces (ember, lint messages), the label is split off
FAIL_LINE = re.compile(r"^\s+FAIL (.+?)(?:\s{2,}(?:\((?:known|flaky)[^)]*\)|<-- unexpected))?\s*$", re.M)


def failures(output):
    """The names on the FAIL lines of `ai test` output, in order."""
    return FAIL_LINE.findall(output or "")


def failing(requested, output):
    """The requested tests that fail in the output: a FAIL line names the test itself or contains its name (ember
    lines carry the module before it)."""
    failed = failures(output)
    return [t for t in requested if any(t == f or t in f for f in failed)]


# a suite that reported nothing, couldn't set up, or a filter that matched nothing: no evidence about the named tests
NO_RESULT = re.compile(r"no summary|setup failed|matched no test", re.I)
API_LINE = re.compile(r"^api \w[\w ]*: (\d+) passed, (\d+) failed", re.M)


def named(tests, passed, output):
    """test-base's verdict on the named tests from `ai test --filter` (passed, output): True when they pass, False when
    one fails, None when the run says nothing about them. The run may include whole suites the filter doesn't narrow
    (Gaia's phpunit), whose other failures are not the named tests'. A failed run without FAIL lines stays failed."""
    if passed:
        return True
    failed = failures(output)
    if not failed or failing(tests, output):
        return False
    if NO_RESULT.search(output or ""):
        return None
    api = API_LINE.findall(output or "")
    if api and not any(int(p) + int(f) for p, f in api) and any("::" not in t for t in tests):
        return None                     # an api case was asked for and the api filter ran none
    return True
