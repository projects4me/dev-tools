# p4m — Projects4Me dev CLI

One command-line tool to set up, run and manage the Projects4Me stack from this folder.
Pure Python standard library — nothing to `pip install`.

Everything is served over **HTTPS** with real hostnames under one configurable domain:

| URL | Service |
|---|---|
| https://app.local-projects4.me | prometheus (frontend) |
| https://api.local-projects4.me | gaia (API) |
| https://hermes.local-projects4.me | hermes (Socket.IO, `wss://`) |
| https://collab.local-projects4.me | collab (Docs collab server, `wss://`) |
| https://ares.local-projects4.me/docs | ares (AI service) |
| https://mnemosyne.local-projects4.me/health | mnemosyne (workspace knowledge service; its own Postgres `mnemosyne-db` has no route) |
| https://api-test.local-projects4.me | gaia-test (pr4m_test) |
| https://api-test-hermes-down.local-projects4.me | gaia-test-hermes-down |
| https://api-test-ares.local-projects4.me | gaia-test-ares (pr4m_test, `LLM_SERVICE_URL` = ares-dev) |
| https://hermes-test.local-projects4.me | hermes-test |
| `localhost:5432` | postgres (user/pass `nouman`/`nouman`, DBs `pr4m`, `pr4m_test`) |

`gaia-test-ares` is gaia-test with `LLM_SERVICE_URL=http://ares-dev:8000`, so a search through it reaches Ares
(`meta.semantic = ok`) while gaia-test, which has no Ares, keeps reporting it unavailable. Run the meaning-search
api-tester mode against it: `p4m up ares gaia-test-ares`, then `--mode search-semantic` with the API URL
`https://api-test-ares.local-projects4.me`. Wait for the `ares` health check first: until Ares is up the
first search reports `meta.semantic` unavailable.

The domain is the `P4M_DOMAIN` setting in `p4m.env`. Change it and every URL follows.

## Layout

```
Projects4Me\
├─ ares\  docker-images\  gaia\  hermes\  mnemosyne\  prometheus\   ← the repos (untouched)
├─ .dev-tools-runtime\         ← worktree of dev-tools' origin/main the tools run from (`p4m runtime`)
└─ dev-tools\
   ├─ installer\                ← p4m itself
   │  ├─ p4m.cmd / p4m / p4m.py    the CLI (Windows / bash launchers + code)
   │  ├─ configure.py              `p4m configure`: per-engineer settings and credentials; backs up files it rewrites (.bak, last 5)
   │  ├─ mcp_register.py           `p4m mcp register`: registers the gaia (and, with MNEMOSYNE_URL set, mnemosyne) MCP servers with Claude Code; also run by configure
   │  ├─ runtime.py                `p4m runtime`: the runtime copy of dev-tools
   │  └─ P4M-CLI.md                this doc
   ├─ p4m.env                   your settings (created on first run)
   ├─ .p4m\                     generated proxy config, compose overrides, certs
   └─ logs\                     `p4m diag` reports
```

Run `installer/p4m` (or `installer\p4m.cmd` on Windows) from `dev-tools`, or by its full path from anywhere. The repos are found two folders above the script, in the workspace root.

## First run (Windows)

```powershell
cd D:\Claude\Workspace\Projects\Projects4Me\dev-tools
.\p4m setup
```

`p4m.cmd` installs Python 3 with winget if it's missing (then asks you to open a new terminal).
`setup` then:

1. Installs **Git** and **Docker Desktop** with winget if missing (WSL 2 must be enabled — `p4m doctor` tells you).
2. Clones/updates all repos and checks out the expected branch (`dev`; `docker-images` stays on `master`).
3. Creates `p4m.env` (your settings) and `.p4m/` (generated config).
4. Starts the HTTPS proxy, adds its local CA to your Windows trusted roots (**Windows asks you to confirm**),
   and adds the hostnames to the hosts file (**admin prompt**).
5. Pulls and builds images.
6. Installs prometheus `node_modules` into a Docker volume.
7. Starts Postgres (imports `gaia/db/Dump20260810.sql` on first start), runs gaia migrations, seeds `pr4m_test`.
8. Starts everything and prints a health table.

Already set up? Run `.\p4m trust` and `.\p4m hosts` once, then `.\p4m up`.

Put your key in `p4m.env` → `ANTHROPIC_API_KEY=...` to enable ares.

## Docs collab and Clio

The Docs collab server is the `collab` service of hermes' own compose file: `p4m up` starts it with the core
services, `p4m up collab` on its own (`p4m up hermes` names only the relay). The browser opens
`wss://collab.<domain>` (`COLLAB_URL_DEV`), and the doc editor appears once it syncs. Gaia and collab share
`COLLAB_SECRET`, which p4m generates into `p4m.env` (an empty one is replaced). Only gaia-dev notifies collab: the
test Gaias keep `COLLAB_URL` empty. Existing setups need `p4m hosts` once for the new `collab.<domain>` name.

collab runs `node server.js` without a file watcher: after editing `hermes/collab`, run `p4m restart collab`. After a
dependency change, run `p4m down collab` then `p4m up collab --build`: a plain recreate keeps the old `node_modules`
volume.

Clio (Docs Ask/Review) runs in ares. p4m gives ares `COLLAB_URL`, `GAIA_URL`, `HERMES_URL` and `MNEMOSYNE_URL` on
the docker network. The Gaia side is one command, run with the stack up:

    p4m clio setup --project <shortcode>

It signs in to local Gaia as an admin (it asks for the email unless `--email` is given, and always for the password,
which it never stores) with the app's own OAuth client from `prometheus/config/environment.js`, and through Gaia's
API:

1. Ares' own service client (kind `ares`): keeps the one in `p4m.env` when Gaia knows it as an active `ares` client,
   else enrolls a new one with an admin enrollment token, writes `GAIA_CLIENT_ID` and `GAIA_CLIENT_SECRET` to
   `p4m.env` (never printed) and recreates ares. An old client it replaces (e.g. a `runtime`-kind workaround) is
   listed for you to disable in Settings → Services.
2. The Clio agent in the project's workspace (email `clio.<workspace id prefix>@<P4M_DOMAIN>`), bound to that ares
   client (`runtimeId`), with delegation scopes `doc.get docassist.get docassist.update user.get`.
3. Clio's membership of the project (Doc and Docassist are members-only).
4. The project's AI settings: on, provider `anthropic`, Clio acting; a new row gets local limits (60 requests an
   hour per user, 300 per project, budgets 5 and 50 USD).

It reuses what exists and changes only what differs, so it is safe to re-run. It grants no permission: Gaia resolves
permissions permissively, so Clio's user needs no role, and its delegated token's scopes are what narrow it. Without
`--project` it does step 1 only. It ends with what is still missing and exits 1 while anything is:

- `ANTHROPIC_API_KEY` empty in `p4m.env`.
- The ares client's `agent.delegate` and `agent.get` scopes (rbac D-080): Gaia's API can't add scopes to a client
  and the `ares` kind's defaults don't include them, so add them to `serviceclients.scopes` (a JSON list) of the
  record it names by hand, in `p4m db psql`, then `p4m restart ares`.
- Clio's user not active, or the old client to disable.

Ares' model and limit settings go in `p4m.env` too: `ARES_DEFAULT_MODEL`, `ARES_DEFAULT_MAX_TOKENS`,
`ARES_DOCS_{ASK,COMPLETE,REVIEW}_{MODEL,MAX_TOKENS}`, `CLIO_MODEL`, `CLIO_MAX_TOKENS`, `CLIO_MODEL_PRICES`,
`CLIO_RETRY_WAIT_SECONDS`, `CLIO_QUEUE_SIZE`, `CLIO_CONCURRENCY`, `CLIO_ASK_BEFORE_CHARS`, `CLIO_ASK_AFTER_CHARS`,
`CLIO_GROUNDING_MAX_SUBJECTS` and `CLIO_GROUNDING_MAX_KNOWLEDGE_CHARS`. p4m passes each one that is set to the ares
container (then `p4m up ares`) and leaves the unset ones out, so Ares' own default applies.

Until both are set, `p4m up` and `p4m doctor` warn, and ares logs "Clio is off" (search sync stays off too).
Clio results are grounded only when Mnemosyne runs (`p4m up mnemosyne`) with a repository credential and a
finished index; otherwise Ares marks them ungrounded.

## Mnemosyne

Mnemosyne (`mnemosyne/`, branch `main`, its own `docker-compose.yml`) runs as `mnemosyne` plus its Postgres
`mnemosyne-db`. `p4m up mnemosyne` starts both and `https://mnemosyne.<domain>/health` answers through the proxy.

- **Optional checkout.** Without a `mnemosyne/` folder `p4m up` skips it with a note, `p4m down` ignores it and
  nothing else changes. `p4m repos sync` clones it.
- **Gaia.** `MNEMOSYNE_GAIA_URL` is `http://gaia-dev:80` (the docker network, no CA needed).
- **Settings in `p4m.env`.** `p4m up mnemosyne` generates `MNEMOSYNE_CREDENTIAL_KEY_ID` and
  `MNEMOSYNE_CREDENTIAL_KEYS` when the keys are missing and never prints them. Don't change or share them: stored
  repository credentials can't be read with another key. A key is `<key id>:<32 bytes, standard base64>`; a URL-safe
  key (with `-` or `_`, as older p4m versions wrote) is rewritten to standard base64 of the same bytes on the next
  `p4m up mnemosyne`, since Mnemosyne rejects it. `MNEMOSYNE_GAIA_ENROLLMENT_TOKEN` is optional.
- **Enrollment.** Until Mnemosyne's `am-enroll` change is merged (or while no enrollment token is set) the service
  runs but stays unenrolled with Gaia.

Firefox uses its own certificate store: set `security.enterprise_roots.enabled = true` in `about:config`.

## Observability stack (opt-in)

`p4m obs up|down|status` runs `p4m-obs`, an all-in-one `grafana/otel-lgtm` container (pinned tag; Grafana with its
Loki, Tempo and Prometheus datasources plus an OTLP receiver) for developing OpenTelemetry instrumentation. It is
for development only and is never started by `p4m up`.

- **Routing**, chosen by `OBS_ROUTING` in `p4m.env` (then `p4m hosts` and `p4m obs up`):
  - `subdomain` (default): `https://grafana.<domain>`;
  - `path`: `https://<domain>/grafana`. The container gets `GF_SERVER_ROOT_URL` with the prefix and
    `GF_SERVER_SERVE_FROM_SUB_PATH=true`; the proxy forwards the prefix as is.
- **OTLP** is reachable on the docker network: `http://p4m-obs:4318` (HTTP) and `p4m-obs:4317` (gRPC). OTLP/HTTP is
  also published on the host's loopback, `http://127.0.0.1:4318`, for Talos, which runs on the host (port 4318 must
  be free there); nothing else is published.
- **Contract for services:** while the stack is up, p4m sets `OTEL_EXPORTER_OTLP_ENDPOINT=http://p4m-obs:4318` in
  gaia, gaia-test*, hermes, hermes-test, collab, ares and mnemosyne when it creates them (`p4m up <service>` after
  `p4m obs up`). While it is down the variable is not set: a service treats a missing endpoint as telemetry off.
- **Data** lives in the named volume `p4m-obs_obs_data`. `p4m obs down` removes the container, the proxy route and the
  env wiring, not the volume.
- Check: from a service container, `curl -X POST http://p4m-obs:4318/v1/logs -H 'Content-Type: application/json'
  -d '{...}'` shows up in Loki (Grafana, Explore).

## Everyday commands

| Command | What it does |
|---|---|
| `p4m up [svc…]` | Start services (default: all). `--build` to rebuild first |
| `p4m down [svc…]` | Stop services; no args = whole stack. `-v` also deletes volumes (DB!) — never the CA |
| `p4m restart <svc…>` | Restart services |
| `p4m status` | State, health and an HTTPS check for each service |
| `p4m urls` | URL map, plus the URL env vars passed to each service |
| `p4m open [svc]` | Open the app (or a service) in the browser |
| `p4m logs <svc> -f` | Follow container logs (`p4m logs proxy` for routing/TLS) |
| `p4m shell <svc> [cmd…]` | Shell or one-off command, e.g. `p4m shell gaia composer install` |
| `p4m build [svc…]` | Rebuild images (`--pull` for newer bases, `--deps` to reinstall node_modules) |
| `p4m hosts` | Add/refresh the `*.P4M_DOMAIN` block in the hosts file (`--show` to print it) |
| `p4m trust` | Trust the local CA in Windows (or macOS) |
| `p4m db migrate` | `php cli.php migration migrate` for the workspace gaia (in gaia-dev if it mounts this checkout, else a throwaway container); refused in a Talos run workspace (`P4M_WORKSPACE` set) |
| `p4m db prepare-test` | Create + seed `pr4m_test` for the api-tester |
| `p4m db psql [db]` / `dump [db] -o f.sql` | psql shell / dump |
| `p4m db reset [--with-test]` | Wipe the DB volume, re-import the dump, migrate |
| `p4m test api --mode backend,acl` | gaia api-tester against gaia-test (`--filter`, `--mode live`) |
| `p4m test phpunit [path] [--exclude-group G]` / `test hermes` | Unit tests; phpunit runs the whole `tests/phpunit.xml` suite unless a path is given; `--exclude-group` (repeatable) passes through to PHPUnit, e.g. `quarantine` as CI does |
| `p4m test pytest [--src DIR]` | Ares pytest suite (`pytest -q -rfE`). ares-dev mounts only `app/` and has no pytest, so each run is a throwaway `--rm` container with the whole checkout at `/code`, no network and none of ares-dev's environment (Anthropic key, Gaia secret), on image `p4m-test-ares:<hash>`: ares-dev's image plus `requirements-dev.txt`, built once per ares-dev image id and requirements content and shared by all checkouts; building one removes the older unused ones |
| `p4m test lint [--fresh]` | Prometheus `npm run lint:js` and `lint:hbs` on the synced source in the same test container (CRLF `.hbs`/`.js`/`.json` are copied as LF, so template-lint todos match). `ai test prometheus` runs it before ember. Like `test ember`, it runs on the branch merged with the current `origin/dev` (see below) |
| `p4m test ember [--filter X] [--fresh]` | Prometheus tests in a test container: source copied in, incremental `ember build -e test --watch`, `ember test --path` (reruns in seconds); an unfiltered run uses `ember exam --load-balance --parallel=N` when the checkout has ember-exam (`PROMETHEUS_TEST_PARALLEL` in `p4m.env`, default 2, 1 = `ember test`; `PROMETHEUS_TEST_MEMORY` default 6g). Runs on the checkout's own image and node_modules (see below) |
| `p4m test build --out DIR [--src PATH]` | A Prometheus **development** build (`ember build --environment=development`, with `API_HOST_DEV`, `HERMES_URL_DEV` and `COLLAB_URL_DEV` pointing at the local stack) of the checkout as it is (not merged with dev), made in its test container next to the watch test build and copied to `DIR` (emptied first). prometheus-dev and the main checkout are untouched. `ai look` builds both trees with it |
| `p4m test prepare prometheus [--check] [--checkout PATH]` | Build the checkout's Prometheus test image and install its node_modules volume (the same build and install, under the same locks, as `test ember`/`lint`), with no container and no tests; prints what it did, a no-op when both are ready. The default checkout is the one `test ember` uses (`--src` works too). Talos runs it before a Prometheus issue's run; run it by hand before a first `ai test prometheus` on a new `package.json` or `Dockerfile` (a cold install takes minutes). Best effort: a `p4m test clean` or `talos gc` before the first test run can prune what it made, and that run then builds and installs again. `--check` builds and installs nothing and prints one line: exit 0 ready, **3** a cold build or install is due (1 = couldn't tell, e.g. docker down; 2 = argparse's usage error); Talos and `ai test` call it |
| `p4m test slots setup\|status\|reset [K…]` | Gaia test slots: `setup` (re)builds the template database if stale (`--force`: always) and clones it into the slots' databases, `reset` only re-clones it; `status` shows the template, each slot's database, container, checkout and lock (`--src`, `--force`) |
| `p4m test diagnostics` | Gaia CI's PHP diagnostics gate in the test container (`--src`, `--slot` as for api): `tools/quality/lint-php.sh`, then `deprecations-report.php --fail-on-gaia` over `logs/php-diagnostics-phpunit.log`, `logs/php-diagnostics.log` (Apache, via the mounted `diagnostics.ini`) and `logs/php-lint.log`; exit 1 on any entry in Gaia code, or on a missing log ("Cannot read") rather than passing on nothing. `p4m test api --prepare` empties the first two (mode 666, so Apache and the root-run PHPUnit both write them), and so does emptying a container's tree (a new container, a slot switching checkouts) |
| `p4m test api\|phpunit\|diagnostics --slot K` | Run in test slot K: container `p4m-test-gaia-slotK` on database `pr4m_test_K`; `api --prepare` resets the slot from the template instead of re-seeding |
| (gaia runtime check) | Before any `p4m test api\|phpunit`, the container's PHP version is compared with the version in the `FROM` tag of the checkout's `Dockerfile` (e.g. `gaia-env:8.5.12-…`). If the container is older, the run stops with how to rebuild (`p4m build`, `p4m up --build gaia-test`, `p4m test clean`) instead of testing on the old runtime. The version is printed (`runs PHP x`) and `ai test` shows it in the phpunit result |
| `p4m test clean` | remove the throwaway `p4m-test-*` containers (with `--src`, only that checkout's; without, the slot containers too), then (without `--src`) the Prometheus test images and node_modules volumes no container uses |

Every `p4m test` runs against **this workspace's checkout** (the run folder's, when `P4M_WORKSPACE` is set, as in a `.runs/issue-N`; the command says which it tests) (or `--src <path>`). The shared containers serve the
folder `p4m up` ran from; when that is another folder, a throwaway `p4m-test-<service>-<hash>` container is
started from the same image, env, network and mounts with the source pointed here, and kept for reuse.

Gaia suites share the pr4m_test database, so without `--slot` they run one at a time (a lock serialises them).
**Test slots** let several run at once: slot K (1..`TEST_SLOTS`) owns database `pr4m_test_K` and container
`p4m-test-gaia-slotK`, and has its own lock. The slot databases are cloned (`CREATE DATABASE … TEMPLATE`, seconds)
from a template the api-tester harness seeds once per key: the checkout's model metadata (`app/metadata`), its migration DDL code (`core/mvc/db/migration`) and seeds
(`db/seeds`, the harness script). The schema is the checkout's, not pr4m's: a build dumps pr4m into a scratch
database `pr4m_src_<key>`, migrates it with the checkout's code in the slot's container, seeds the template from it
(`SOURCE_DB`) and drops it, so branches that add different models test in parallel and pr4m is never migrated.
The key tracks only metadata and seeds: after a change to the migration code itself, rebuild with
`p4m test slots setup <K> --force`.
Each key has its own template, `pr4m_test_tpl_<key>`, so a branch and its baseline
with different seeds each reuse theirs; at most `TEST_TEMPLATES` are kept and building one more drops the least
recently used. A slot takes its lock, then the templates' lock. A slot serves any checkout: one synced into a slot
that last held another is copied in from scratch. A slot's bind mounts (the PHP settings files) come from the
checkout that created it; `ensure` recreates the container when any bind source no longer exists (e.g. a deleted run
folder), and when it was started with another startup command than the current code's (the test-only PHP ini it writes: OPcache is loaded there only where PHP doesn't build it in, as PHP 8.5 does, so `php` never warns "Failed loading Zend extension"). Prometheus test containers have no bind mounts. `ai test gaia --slot K` runs the gaia suites in slot K.
`phpunit --slot K` needs the slot's database (`p4m test slots setup K`). `p4m test slots status` lists the
templates with their keys.

A run that takes a Gaia test container's lock (an api run, or any slot run) first restarts the container if test
processes (the api-tester harness, `vendor/bin/phpunit`) are still running in it: a killed run's `docker exec` dies
on the host but leaves them writing the tree. A failed copy into the container is retried once: under the lock from
scratch (orphans stopped, tree emptied, folders made writable), without it only with the folders made writable again.
A second failure is a `setup failed:` error naming the runtime folders' owners and the processes found, which
`ai test` reports as `setup failed`, not `no summary`.
| `p4m clio setup [--project CODE] [--email E]` | Local Clio through Gaia's API as the admin: Ares' client, the Clio agent, its membership and AI on for the project (see Docs collab and Clio) |
| `p4m repos status` / `sync` / `fix-eol` | Git state; clone + checkout + pull; CRLF→LF for shell scripts |
| `p4m doctor` | Check tools, WSL, Docker, ports 80/443/5432, hosts file, CA trust, repos |
| `p4m watch start\|stop\|status` | File sync of the prometheus source into its container (started by `p4m up`) |
| `p4m diag [svc…]` | Write a full diagnostics report (status, probes, logs) to `dev-tools/logs/` |
| `p4m runtime setup\|update\|status` | The runtime copy of dev-tools (`.dev-tools-runtime`, a worktree of `origin/main`) that Talos and the agents' tooling run from; `update` fast-forwards it, refusing while a Talos run is active (`--force` for a stale one). See the Talos README |

Service names: `proxy postgres gaia mnemosyne mnemosyne-db hermes collab ares prometheus gaia-test gaia-test-hermes-down gaia-test-ares hermes-test`.
Groups: `all`, `core`, `test`, or a repo name (`gaia` = all gaia services).

## How the URLs are wired

Each service already reads the other services' URLs from environment variables. p4m sets them all
from `P4M_DOMAIN`, and `p4m urls` prints the current values:

| Service | Variable | Value |
|---|---|---|
| prometheus | `API_HOST_DEV` | `https://api.<domain>` |
| prometheus | `HERMES_URL_DEV` | `https://hermes.<domain>` |
| prometheus | `COLLAB_URL_DEV` | `wss://collab.<domain>` |
| gaia | `HERMES_URL` | `https://hermes.<domain>` (gaia-test: `hermes-test.`) |
| gaia | `LLM_SERVICE_URL` | `https://ares.<domain>` |
| gaia | `FRONTEND_HOST` | `app.<domain>` (links in emails) |
| hermes | `GAIA_URL` | `https://api.<domain>` (hermes-test: `api-test.`) |
| hermes | `CORS_ORIGIN` | `https://app.<domain>` |
| gaia (dev only) | `COLLAB_URL` | `http://collab:1234` (docker network) |
| collab | `GAIA_URL` | `http://gaia-dev:80` (docker network) |
| collab | `COLLAB_ALLOWED_ORIGINS` | `https://app.<domain>` |
| ares | `GAIA_URL`, `HERMES_URL` | `http://gaia-dev:80`, `http://hermes:9000` (docker network) |
| ares | `COLLAB_URL`, `MNEMOSYNE_URL` | `ws://collab:1234`, `http://mnemosyne-dev:8000` (docker network) |

A cloud environment sets the same variables to its own hostnames, for example `https://api.projects4.me`.

**Same URLs inside and outside Docker.** Your browser reaches `*.<domain>` through the hosts file
(→ 127.0.0.1 → proxy on ports 80/443). Containers reach the same names because the proxy holds Docker
network aliases for every hostname on the `backend` network. So gaia calls hermes at
`https://hermes.<domain>`, exactly like the browser does. No `localhost:<port>` or
`host.docker.internal` URLs remain.

**HTTPS everywhere.** Caddy issues certificates from its own local CA (stored in the `p4m_caddy_data`
volume). HTTP requests are redirected to HTTPS. Containers trust that CA as follows:

- gaia: a CA bundle mounted over `/etc/ssl/certs/ca-certificates.crt`
- hermes: `NODE_EXTRA_CA_CERTS`

Windows trusts it after `p4m trust`. The app services no longer publish ports of their own. Only
the proxy (80/443), postgres (5432) and ares' debugger (5678) are reachable from Windows.

**Prometheus source is synced, not mounted.** A Windows-drive bind mount made the first ember build
take 15+ minutes. Now the source lives inside the container, and `p4m up` starts
`docker compose watch` in the background, which copies every saved file in within about a second
(log: `dev-tools/logs/watch-prometheus.log`). `p4m status` shows `[file sync: on]`. If edits don't show up, run
`p4m watch start`. After changing `package.json`, run `p4m up prometheus`, which reinstalls dependencies.

**Prometheus lint and tests run on the branch merged with dev,** as GitHub runs CI on a PR's merge ref. Before the sync, `p4m test lint|ember` fetch `origin/dev` and merge the working tree (tracked and untracked-but-not-ignored files, uncommitted edits included) with it in git's object store (`devmerge.py`: a temporary index, `git merge-tree --write-tree`, git 2.38+); the checkout is never changed. Files the merge changes are copied in from git and recorded by blob hash, so a dev that hasn't moved copies nothing again, and a dev already in the branch skips the merge. The run prints `p4m: merged with origin/dev <sha>`; a conflict stops it with `p4m: conflicts with dev: merge origin/dev into the branch first (<files>)`; without an `origin/dev` it runs unmerged and says so. The lint fixes (`--prune`, `--clean-todo`, `--styles`) run on the branch alone, since they copy files back.

**Prometheus tests bring their own image and dependencies.** `p4m test ember` (and `ai test prometheus`) never use
the dev stack's image or its `prometheus_prometheus_node_modules` volume. The test container runs on
`p4m-test-prometheus:<hash of the checkout's Dockerfile>`, built on first use from a context holding only that
Dockerfile (and a stub `package.json`), with node_modules in the volume `p4m-test-prometheus-nm-<hash>`, keyed by
the image and the checkout's `package.json` (+ lockfile) and installed once with that image's
`npm install --no-audit --no-fund`. Checkouts with the same files share them; a branch that changes `package.json` or
the Dockerfile gets its own on the next run, with no manual step. Runs preparing the same image or volume wait for each
other (locks in `<temp>/p4m-test-locks`). `p4m test clean` (without `--src`) and a full `talos gc` remove the ones no container uses. The old
workaround of reinstalling the shared volume by hand (`npx npm@9 install` in `prometheus_prometheus_node_modules`) is
no longer needed.

The install (`prometheus_deps.py`) is built so a killed run (e.g. a tool timeout; a cold install takes ~3 min) can't
break the volume:

- **Naming:** npm runs in a detached container `p4m-test-prometheus-install-<hash>` (the volume's hash), not under
  the run. Docker refuses a second container of that name, so two npm installs never share a tree, even between
  runs that don't share the lock folder.
- **Settling a leftover:** the next run waits for a running install container, and removes an exited or
  never-started one (printing the output tail of a failed one), before it checks the stamp.
- **Prune:** `p4m test clean` (without `--src`) and a full `talos gc` remove stopped install containers first, so
  one never keeps its volume in use.
- **Stamp and ember check:** a fresh install first empties the volume, dot files included, and writes
  `.p4m-deps-stamp` only when `npm install` succeeded and `node_modules/.bin/ember` resolves. A stamp without a
  working ember counts as no install, so a broken volume heals on the next run. A failed install stops the run
  with the tail of npm's output.
- **Cache:** npm's download cache is the volume `p4m-test-prometheus-npm-cache` (at `/root/.npm`), shared by every
  install and never pruned (`docker volume rm` it to reclaim the space).
- **Giving up:** `docker rm -f p4m-test-prometheus-install-<hash>` stops a stuck install; the next run starts over.

**Live reload.** ember's live-reload server runs on port 443 inside the prometheus container, and the
proxy forwards `https://app.<domain>/_lr/*` to it. That way the reload snippet ember injects into
the page works through the proxy.

## Settings — `p4m.env`

| Key | Default | Purpose |
|---|---|---|
| `P4M_DOMAIN` | local-projects4.me | Base domain for every URL. After changing it, run `p4m hosts` then `p4m up` |
| `ANTHROPIC_API_KEY` | empty | ares AI calls |
| `GAIA_CLIENT_ID`, `GAIA_CLIENT_SECRET` | empty | Ares' Serviceclient (kind `ares`), for Clio and search sync; written by `p4m clio setup` |
| `COLLAB_SECRET` | generated | Shared by gaia-dev and collab; recreate both after changing it (`p4m up gaia collab`) |
| `SETTINGS_ENCRYPTION_KEY` | generated | Encrypts Gaia's secure settings (e.g. the SMTP password). A random key per machine, added on first use; never commit it, and don't change it (settings saved with it become unreadable). Recreate gaia after it's added: `p4m up gaia` |
| `GAIA_XDEBUG_PORT` | 9003 | Xdebug client port (repo uses 9000 = hermes) |
| `GAIA_XDEBUG_MODE` | debug,develop | Set to `off` for faster requests |
| `FILE_WATCH_POLLING` | auto | Polling watchers for ember/nodemon/uvicorn (needed on Windows bind mounts) |
| `OBS_ROUTING` | subdomain | How the proxy serves Grafana of `p4m obs`: `subdomain` or `path` |
| `DEFAULT_SERVICES` | all | What `p4m up` starts with no args (`all` or `core`) |
| `TEST_SLOTS` | 2 | Number of Gaia test slots (`p4m test slots`, `--slot K`), 1–16 |
| `TEST_TEMPLATES` | 3 | Slot templates (one per metadata + seeds) to keep, 1–16; the least recently used is dropped |

## Troubleshooting

- **Page keeps loading:** `ember serve` holds requests until its build finishes. Check
  `p4m logs prometheus -f` for `Build successful` / `Serving on`.
- **Anything else:** run `p4m diag`, then share the newest file in `dev-tools/logs/`.
- `http://localhost:4200` / `:8080` / `:9000` are intentionally gone. Use the `https://*.<domain>` URLs.

## What p4m generates (`dev-tools/.p4m/`) and what it leaves alone

- `.p4m/proxy/`: Caddyfile and compose project for the proxy.
- `.p4m/<repo>.override.yml`: layered on each repo's own compose file. These set the URL env vars,
  remove direct ports, attach services to `backend`, mount the CA, and work around the issues in
  `ISSUES.md`.
- `.p4m/certs/`: the exported root CA and the CA bundle.

The repos themselves are **not modified**. The only changes p4m makes inside them are a repo-local
`git config core.autocrlf input`, and CRLF→LF in `*.sh` files that have no other edits.
