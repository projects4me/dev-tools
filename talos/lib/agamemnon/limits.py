"""Time limits Agamemnon's actions and its triage sessions share (a leaf module: no I/O, no imports)."""

TEST_TIMEOUT = 1800     # seconds for `ai test <repo> --changed|--filter|--suite` before resolve-conflict, test-base or
                        # lint-base gives up
# A triage session's Bash calls may wait this long, and do without a timeout argument: test-base and lint-base run
# `ai test` for up to TEST_TIMEOUT (a Gaia or Prometheus run on the Linux host takes well over Claude's default 600 s
# cap, which cut off #5466 and #5469's test-base, adt-5492); 5 more minutes for aga's own setup around it.
SESSION_BASH_TIMEOUT_MS = (TEST_TIMEOUT + 300) * 1000
