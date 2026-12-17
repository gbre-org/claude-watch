# Fresh-laptop developer stack

End-to-end `docker compose` example that wires:

- **claude-container** (this repo, under [`container/`](../../container/)) — Claude Code + `claude-watch` + tmux baked into one image.
- **queue-minisite** (this repo, under `queue-minisite/`) — mobile-friendly Flask UI for the `session-task` work queue.
- [**eichi**](https://github.com/gbre-org/eichi) `search-minisite` — Flask UI for the local sqlite-vec + sentence-transformers semantic-search CLI.
- **ttyd** (this repo, under [`ttyd/`](ttyd/)) — browser-based terminal that attaches to the claude-container's in-container tmux session.

Drop into a freshly cloned setup, run one command, get the integrated experience: a containerised Claude Code shell, a web UI for its work queue at `http://localhost:8000/`, a semantic-search web UI at `http://localhost:8001/`, and a browser terminal at `http://localhost:7681/`.

Looking for periodic event emissions instead? See [`examples/cron/`](../cron/README.md) for a cron-driven `claude-event` example.

## Prerequisites

- Docker Engine (Linux) or Docker Desktop (macOS / Windows). Compose v2 (the `docker compose` subcommand, not legacy `docker-compose`).
- `git`.
- An Anthropic API key (`ANTHROPIC_API_KEY`) if you want the Claude Code service to actually talk to the API.
- A host UID of `1000` is the smoothest path because the container images bake the `hndrewaall` user at uid 1000. Other UIDs work but you'll see permission warnings on bind-mounted state until you adjust the `user:` directives.

## Sibling-repo layout

The compose file uses an in-repo build context (`../../container`) for the
claude-container service and a sibling-repo context (`../../../eichi`) for
eichi search. Clone both repos next to each other:

```sh
mkdir -p ~/code && cd ~/code
git clone https://github.com/gbre-org/claude-watch.git
git clone https://github.com/gbre-org/eichi.git
```

Resulting layout:

```
~/code/
  claude-watch/
    container/          <- claude-container source (this repo)
    examples/compose/   <- you run docker compose from here
  eichi/
```

Any parent directory works (`~/code/`, `~/src/`, `/srv/`, etc.) — only the sibling relationship between `claude-watch/` and `eichi/` matters.

## Pre-flight (host side)

The compose stack expects a few host directories + files to exist; the easiest way to seed them is to run each tool natively once before the first `docker compose up`.

1. **claude-watch / session-task state** — exists under `~/.claude/`, `~/.config/session/`, `~/.config/claude/`, `~/claude-events/`. Created automatically by claude-watch / session-task on first use. If you've never run claude-watch on this host, run `tools/session-task/session-task list` from the repo root once — it bootstraps `~/.config/session/queue.json`.
2. **eichi state** — exists under `~/.local/share/eichi/` (index DB) and `~/.cache/huggingface/` (embedding-model cache). `cd ~/code/eichi && uv venv --python 3.11 && uv pip install -e . && eichi index ~/Documents/notes` (or whatever you want to search) gets both. Skip if you only want the queue UI.

## Run

From `claude-watch/examples/compose/`:

```sh
export ANTHROPIC_API_KEY=sk-ant-...
docker compose up
```

The first build will take a while (Rust + sentence-transformers wheels + Node 20 + the multi-stage claude-watch builder). Subsequent runs are cached.

Once up:

- **http://localhost:8000/** — queue-minisite UI. Lists pending / running / blocked queue items, exposes Stop / Abandon / Force-start buttons.
- **http://localhost:8001/** — eichi search UI. Type a natural-language query, get top-K hits across whatever you've indexed.
- **http://localhost:7681/** — ttyd browser terminal. Drops you directly into the claude-container's tmux session (same view as `docker compose exec claude-container tmux attach`).

## Host state bind-mounts

The `claude-container` service bind-mounts a curated subset of host state into
the container so an in-container `claude` / `claude-watch` boots with the
operator's real config instead of a vanilla blank slate. The mount set is
deliberately narrow — only the paths that materially affect Claude Code
behavior or claude-watch monitoring.

| Host path (default) | env-var override | Container path | Mode | Why |
|---|---|---|---|---|
| `/dev/null` _(default; managed-settings dir)_ | `CLAUDE_HOST_MANAGED_SETTINGS_DIR` | `/mnt/host-managed-claude-config` | `ro` | Host managed / enterprise Claude Code settings tier (`managed-settings.json`, etc.). Set to your host's managed-settings dir to opt in — Linux default `/etc/claude-code`, macOS default `/Library/Application Support/ClaudeCode`. The image bakes a symlink `/etc/claude-code/managed-settings.json -> /mnt/host-managed-claude-config/managed-settings.json`, so the host's managed settings surface at the documented LINUX managed-config path the in-container `claude` actually reads — regardless of where the host OS keeps them (a macOS-path mirror mount inside a Linux container would be silently ignored). The image-baked `/etc/claude-code/CLAUDE.md` (managed-policy CLAUDE.md describing the container runtime) always stays visible; a host managed CLAUDE.md is intentionally not propagated. Default `/dev/null` leaves the symlink dangling — Claude Code sees no managed-settings tier. |
| `~/.claude` | `CLAUDE_HOST_CONFIG_DIR` | `/home/hndrewaall/.claude` | `rw` | User-global Claude Code state: session JSONLs, project state, cache, agent definitions (`agents/*.md`). Claude writes here continuously. |
| `~/.claude.json` | `CLAUDE_HOST_CONFIG_FILE` | `/home/hndrewaall/.claude.json` | `rw` | User-global top-level Claude Code config (MCP servers, model prefs, project allow-list). **macOS:** do **not** leave this at the default `~/.claude.json` — it's a single-file bind mount, and the host's native Claude rewrites that file's inode on every settings change, so the Docker Desktop VirtioFS/gRPC-FUSE mount desyncs and the in-container `claude` reads stale/truncated content. Set `CLAUDE_HOST_CONFIG_FILE=$HOME/.config/claude-container/claude.json` (a dedicated container-only file); `cw --up` seeds it once from `~/.claude.json` via `bin/prepare-host-claude-state`. Linux file bind mounts don't desync this way, so the default is fine there. |
| `~/repos` | `CLAUDE_HOST_REPOS_DIR` | `/home/hndrewaall/repos` | `rw` | Host repo trees (also carries project-tier Claude Code config in each repo's `.claude/`). Read-write so an operator using the in-container `claude` as a daily-driver editor can edit, commit, and push from inside the container without detouring through `/workspace`. |
| `~/bin` | `CLAUDE_HOST_BIN_DIR` | `/home/hndrewaall/bin` | `rw` | Launcher / shim scripts (mostly symlinks into `~/repos/*/bin`). Read-write so the operator can `ln -s` new shims from inside the container without a host shell, symmetric with the `~/repos` mount. |
| `~/claude-events` | `CLAUDE_HOST_EVENTS_DIR` | `/home/hndrewaall/claude-events` | `rw` | claude-event JSONL spool. Host producers write, in-container `claude-event-watch` consumes. |
| `~/.config/session` | _(not overridable; shared with queue-minisite)_ | `/home/hndrewaall/.config/session` | `rw` | session-task queue.json (same path the queue-minisite mounts). |
| `/dev/null` _(default; corp-CA bundle on VPN)_ | `CLAUDE_HOST_CORP_CA_BUNDLE` | _(same path as source)_ | `ro` | Corporate-CA bundle for operators behind a TLS MITM proxy. The forwarded `NODE_EXTRA_CA_CERTS` / `SSL_CERT_FILE` env vars carry an ABSOLUTE host path; this mount makes that path resolve INSIDE the container. Set to the same value as `NODE_EXTRA_CA_CERTS`. Default `/dev/null` is a no-op for non-corp setups. |
| `/dev/null` _(default; host hook-script dir)_ | `CLAUDE_HOST_HOOKS_DIR` | _(same path as source)_ | `ro` | Host directory of settings.json hook scripts referenced by ABSOLUTE host path (e.g. corp telemetry hooks at `~/.local/bin/`). Without this, Claude Code logs `SessionStart:startup hook error — /bin/sh: 1: <path>: not found`. Default `/dev/null` is a no-op for hosts without external hooks. |
| `/dev/null` _(default; operator obligation manifests)_ | `CLAUDE_HOST_OBLIGATIONS_DIR` | `/mnt/host-obligations-config` | `ro` | Operator-managed obligation-manifest dir — one `*.json` row spec per file (schema mirrors the `obligations add` flags). `obligations-init` scans it on EVERY container start and applies each manifest idempotently AFTER the baked container-policy default rows, so operator-specific obligations (e.g. the AskUserQuestion presence-gate) are DECLARATIVE private config — auto-applied, never baked into the shared image, never imperatively `register`-ed per session. Default `/dev/null` is a clean no-op (obligations-init guards with `os.path.isdir()`; absent / empty / non-dir mount = "no user obligations"). Set to your private dir (e.g. `~/.config/claude-container/obligations`) to opt in. See [Operator obligation manifests](#operator-obligation-manifests) below. |

Host-specific integration mounts (shell-history databases, messaging
attachment dirs, etc.) are intentionally out of scope for this example.
Add them in `~/.config/claude-container/docker-compose.override.yml`
(copied from `docker-compose.override.yml.example`) if your operator setup
needs them — the deploy paths (`make deploy-container` [alias `make redeploy`], `cw --up`) point
`COMPOSE_FILE` at that config-dir override so it merges regardless of which
clone or worktree the deploy runs from. (Keeping it out of the repo, rather
than as a gitignored sibling, is deliberate: a gitignored sibling is absent
from every worktree, so deploys run from the build worktree silently dropped
all of these mounts.)

### Operator obligation manifests

The container's obligations gate ships a set of baked, default-seeded
**container-policy** rows (queue discipline, event-must-act, agent-ack, etc.)
that `obligations-init` re-applies on every container start when
`CLAUDE_CONTAINER_OBLIGATIONS=1`. Those are universal and belong in the shared
image.

**Operator-specific** obligations (gates that only YOUR deployment wants —
e.g. blocking the interactive `AskUserQuestion` tool unless an operator-presence
carrier file is fresh) should NOT be baked into the public image and should NOT
rely on an imperative `register-*.sh` you re-run each session (session-scoped
obligation state is WIPED on every container recreate, and nothing re-arms it
automatically — the exact gap this mechanism closes). Instead, declare them as
**bind-mounted manifests**. (The `AskUserQuestion` presence-gate used as the
example below is superseded: the image now bakes an unconditional
`no-console-questions` deny, so an operator presence-gate row on that tool is
redundant and should be retired.)

1. Create a host dir, e.g. `~/.config/claude-container/obligations/`.
2. Drop one JSON file per obligation row. The schema mirrors the
   `obligations add` flags:

   ```json
   {
     "tool_pattern": "AskUserQuestion",
     "predicate": "file_mtime_within",
     "params": { "path": "~/.claude/operator-present", "max_age_secs": 90 },
     "ttl": 0,
     "enforcement": "gate",
     "deny_msg": "Operator presence unknown/stale — AskUserQuestion blocked.",
     "created_by": "claude-config:presence-gate",
     "mandatory": false
   }
   ```

   Required keys: `tool_pattern`, `predicate`, `deny_msg`. Optional:
   `params` (object or pre-serialized JSON string), `ttl` (default `0` =
   non-expiring), `enforcement` (`gate` | `inform`, default `gate`),
   `created_by`, `mandatory` (bool), `exempt_tool_patterns` (list of strings),
   `satisfied_by_tool`, `satisfied_by_cmd_regex`.
3. Point `CLAUDE_HOST_OBLIGATIONS_DIR` at that host dir (in your
   `~/.config/claude-container/deploy.env` or `.env`) and recreate the
   container.

On every start, `obligations-init` scans the mounted dir AFTER seeding the
baked defaults and applies each manifest idempotently. Idempotency is keyed on
`(created_by, tool_pattern, predicate)` — re-applying a re-tuned manifest
REPLACES the prior row rather than duplicating it (manifested rows carry a
`[user-manifest]` marker in `created_by` so re-runs find + replace only their
own rows, never the baked default-seed rows or hand-registered ones). The mount
is read-only so the in-container session cannot tamper with your gate
definitions. An absent / empty / non-directory (`/dev/null`) mount is a clean
no-op — wiring nothing leaves the container exactly as before.

### Corporate VPN / SSL passthrough

Operators VPN'd into a corporate network whose TLS MITM proxy injects a
custom root CA need two things to flow into the container so the
in-container `claude` binary can reach the API:

1. **Env-var forwarding** — set `NODE_EXTRA_CA_CERTS` (Node honors this
   for the `claude` binary), `SSL_CERT_FILE` (OpenSSL / curl),
   `REQUESTS_CA_BUNDLE` (Python requests), and any of
   `HTTPS_PROXY` / `HTTP_PROXY` / `NO_PROXY` (and lowercase variants)
   in your `.env` (compose substitutes them via the `environment:`
   block).
2. **Bind-mount the CA bundle path inside the container** — set
   `CLAUDE_HOST_CORP_CA_BUNDLE` to the SAME absolute path you used for
   `NODE_EXTRA_CA_CERTS` (e.g. `/Users/<you>/.config/corp/corp-ca.pem`
   on macOS). The compose file bind-mounts that file read-only at the
   identical path inside the container so the env-var reference
   resolves.

Without step 2, you'll see the forwarded env vars inside the container
but `claude` will fail with `Unable to connect to API: SSL certificate
verification failed. Check your proxy or corporate SSL certificates.`
because the path the env var points at doesn't exist in the bookworm
filesystem.

### Host hook-script dir

When `~/.claude/settings.json` (which IS bind-mounted into the
container) references hook scripts by absolute host path —
common with corp telemetry corporate telemetry tooling, which auto-installs a
hook into `~/.local/bin/telemetry-hook` and registers it in
settings.json — the path doesn't exist inside the bookworm-slim
container. Claude Code logs

```
SessionStart:startup hook error — /bin/sh: 1: /Users/<you>/.local/bin/telemetry-hook: not found
UserPromptSubmit hook error — /bin/sh: 1: /Users/<you>/.local/bin/telemetry-hook: not found
```

at every session start / prompt submit. The hook silently fails (Claude
Code keeps running), but every prompt logs the error.

Fix: set `CLAUDE_HOST_HOOKS_DIR` in `.env` to the host directory holding
the hook script (e.g. `/Users/<you>/.local/bin`). The compose file
bind-mounts that dir read-only at the SAME path inside the container so
the settings.json reference resolves.

### Host paths on non-default layouts (env-var overrides)

Every Phase-2 mount source is overridable via a `CLAUDE_HOST_*` env var
(see the "env-var override" column in the table above). Defaults resolve
to the standard Linux locations under `${HOME}` (or `/etc` for the
managed-settings tier). Override via `.env` in this directory — `docker
compose up` auto-loads it. A starting `.env.example` ships in this
directory; copy to `.env` and uncomment the lines you need.

This is the recommended fix for any host whose Claude Code config or
operator-tooling paths live somewhere other than the defaults. The
most common case is **macOS**, where Claude Code's _managed_ settings
tier lives at a different path than on Linux:

| Tier | Linux default | macOS default |
|---|---|---|
| Managed / enterprise (`managed-settings.json`) | `/etc/claude-code/` | `/Library/Application Support/ClaudeCode/` |
| User-global (`~/.claude/`) | `${HOME}/.claude` | `${HOME}/.claude` (same) |
| User-global top-level (`~/.claude.json`) | `${HOME}/.claude.json` | `${HOME}/.claude.json` (same) |
| Project-level (`.claude/` in a repo) | `${HOME}/repos/*/.claude` | `${HOME}/repos/*/.claude` (same; arrives via the repos mount) |

The user-tier paths are the same on both OSes per the upstream
[Claude Code settings docs](https://code.claude.com/docs/en/settings) —
no override needed unless your host intentionally relocates them. The
**managed-settings tier** is the one that does differ between Linux and
macOS, and is the env var most macOS operators will want to set.

A minimal macOS `.env` (only needed if you actually have host managed
settings to surface; the image ships a baked managed-policy CLAUDE.md
that describes the in-container runtime when this is unset):

```ini
# Point at the macOS managed-settings location. The dir is staged at
# /mnt/host-managed-claude-config inside the container and its
# managed-settings.json surfaces at /etc/claude-code/managed-settings.json
# (the Linux path the in-container claude reads) via an image-baked
# symlink. The baked managed-policy CLAUDE.md stays visible either way.
CLAUDE_HOST_MANAGED_SETTINGS_DIR=/Library/Application Support/ClaudeCode
```

`.env` values support whitespace literally — no quoting needed for the
embedded space in `Application Support`. If a particular host-state
path doesn't exist on your machine, leave it unset — see "macOS
graceful no-op" below for the bind-mount behavior on missing source
paths.

### macOS graceful no-op

The compose file uses `${HOME}` interpolation on the host side, so the source
paths resolve to `/Users/<you>/...` on macOS. Most of the host-state paths
above (`~/claude-events`, `~/bin`) don't exist on a fresh macOS
workbot. Docker Desktop's bind-mount semantics
auto-create empty directories at the source location when a mount references
a missing path, so the container sees empty dirs — functionally equivalent to
"no host state at all". The in-container claude-watch and claude tolerate
empty/missing state gracefully (they create what they need on first use).

If you're on macOS and want a specific host-state path to actually contain
something, pre-create it on the host before the first `docker compose up`
(e.g. `mkdir -p ~/claude-events`). Otherwise, expect empty mounts and
"vanilla state" behavior for the missing surfaces — which is the same
experience you had before this PR.

(`~/.claude.json` is a file, not a directory; if it's missing on the host
Docker Desktop auto-creates it as an empty directory, which the in-container
claude then ignores. That's the intentional no-op path on a fresh macOS
host.)

## Use the Claude Code shell

The `claude-container` service runs in the foreground by default. To drop into the in-container tmux session:

```sh
docker compose exec claude-container bash
# inside the container:
claude
```

Or use the standalone `claude-tmux` wrapper at [`container/bin/claude-tmux`](../../container/bin/claude-tmux) — it's a more ergonomic entrypoint than `docker compose exec` for interactive use. See [`container/README.md`](../../container/README.md) for details.

### `cw` — one-shot attach from any host terminal

For the most common workflow (VSCode integrated terminal, want to drop straight into the running container's tmux session), the repo ships [`examples/compose/bin/cw`](bin/cw). Symlink it onto your `$PATH`:

```sh
ln -s "$PWD/examples/compose/bin/cw" ~/bin/cw
# or: ln -s "$PWD/examples/compose/bin/cw" /usr/local/bin/cw
```

Then from any host cwd:

```sh
cw                  # attach to the running stack
cw --up             # `docker compose up -d` first, then attach
cw --clear          # EXTERNAL self-clear: /clear + resume, no attach
cw --help           # usage
```

`cw --clear` triggers an in-container **context reset** from the host without attaching — a one-shot `docker compose exec <svc> self-clear` that injects `/clear` + a resume prompt into the claude pane. It's the context-reset analog of externally firing `cwsr` (which rolls the inner claude binary): both drive pane 0 via the same `tmux send-keys` channel. Anything after `--` passes through to `self-clear`, e.g. `cw --clear -- --resume-prompt "resume X"` or `cw --clear -- --no-resume`. Capture anything the fresh session needs with `session-task set` first — the context is wiped a few seconds later.

Under the hood `cw` resolves its own canonical path to find `examples/compose/`, then runs:

```sh
docker compose --project-directory <examples/compose> exec -it claude-container \
    tmux -u new-session -A -s claude-container
```

`tmux new-session -A` attaches if the session exists and creates it otherwise — same resilient pattern the `ttyd` service uses. The compose dir, service name, and tmux session name are all overridable via `CW_COMPOSE_DIR` / `CW_SERVICE` / `CW_SESSION`.

### `mcp-host-bash-server` — generic "run a bash command on the host" MCP server

When the in-container `claude` needs to drive operations the container itself can't reach (corp git pushes, host-only CLIs, scripts under the operator's `$HOME`), the repo ships a single self-contained host-side server, the Rust crate [`crates/mcp-host-bash-server`](../../crates/mcp-host-bash-server). It speaks streamable-HTTP directly, does bearer auth and the allow-list policy in-process (no upstream hop), and surfaces `run_command` / `run_script` / `show_security_rules` tools inside the container via `CLAUDE_MCP_HTTP_BRIDGE`.

Setup (one-time, four steps):

1. Add a `host-bash` placeholder entry to your host's `~/.claude.json` `mcpServers` so the bridge has a name to rewrite (the `command`/`args` get dropped — only the name matters):

   ```sh
   claude mcp add --scope user host-bash echo placeholder
   ```

   `--scope user` writes to the top-level `mcpServers` block, which is what `generate-project-mcp-json` reads first. Bare `claude mcp add` (no `--scope`) defaults to **project** scope and writes under `projects["<cwd>"].mcpServers` instead. The helper now also reads that project-scoped block when `CLAUDE_HOST_PROJECT_DIR` matches the cwd, so either invocation works, but `--scope user` is the simpler operator path — the entry survives running `claude mcp add` from any cwd, and won't accidentally end up under a one-off cwd that doesn't match `CLAUDE_HOST_PROJECT_DIR`.

2. Build + install the server once (from the repo root):

   ```sh
   make install-mcp-host-bash-server
   ```

   This compiles `crates/mcp-host-bash-server` and copies the release binary to `~/bin/mcp-host-bash-server` (re-signed in place on macOS so Gatekeeper doesn't SIGKILL it). No PyPI dependency, no separate installer, no per-launch fetch. Re-run it any time to pick up a new build. It builds and runs on macOS and Linux alike.

3. Start the host-side server (foreground / tmux / launchd):

   ```sh
   ~/bin/mcp-host-bash-server
   ```

   Default port `8766`. The server binds `127.0.0.1` by default (loopback only — `run_command` is a host-shell privilege escalator, so the safe floor is "no LAN / sibling-container / sibling-uid exposure"). macOS Docker Desktop's `host.docker.internal` NAT routes loopback for the default network setup, so the safe default Just Works for the typical Mac compose stack. Linux Docker bridge-net containers that can't reach host loopback have two options:

   - Set `MCP_HOST_BASH_BIND=0.0.0.0` in the server's shell env (or in the launchd plist's `EnvironmentVariables`) to expose beyond loopback. **Pair with bearer-token auth** (see the host-bash block in [`.env.example`](.env.example)) when widening — bare `0.0.0.0` without auth exposes the host shell-exec surface to every reachable caller.
   - OR run the container with `--network host` so it shares the host netns and can dial `127.0.0.1:8766` directly.

   Run `~/bin/mcp-host-bash-server --print-config` to dump the effective policy + bind and exit without listening.

4. Set `CLAUDE_MCP_HTTP_BRIDGE` in `.env` to include `host-bash` (combine with other bridged servers via `:`):

   ```ini
   CLAUDE_MCP_HTTP_BRIDGE=host-bash=http://host.docker.internal:8766/mcp
   ```

   Rebuild + restart the container (`docker compose down && docker compose up -d`). Inside the container, `claude mcp list` should show `host-bash: Connected`.

Security: the server applies an allow-list by default that covers the read-y / observation / standard-dev-tool surface — file inspection (`ls`, `cat`, `head`, `tail`, `grep`, `find`, `file`, `stat`, `diff`, `sort`, `uniq`, `wc`), text munging (`awk`, `sed`, `cut`, `tr`, `xargs`, `base64`, `jq`, `yq`), VCS / forge (`git`, `gh`), shell discovery (`pwd`, `echo`, `which`, `env`, `printenv`, `hostname`, `uname`, `date`, `basename`, `dirname`), language toolchains (`node`, `npm`, `yarn`, `python`, `python3`, `pip`, `make`), corp-dev binaries (`envchain`, `jenkins-builds`), and read-y network probes (`ping`, `host`, `dig`, `nslookup`). Plus `ALLOWED_DIR=/` (path boundary DISABLED by default — the command allow-list, not a directory fence, is the safety floor; narrow to `$HOME` or a subdir to re-enable), `COMMAND_TIMEOUT=30`, `MAX_COMMAND_LENGTH=131072` (run_command, argv-bound), `MAX_SCRIPT_LENGTH=4194304` (run_script, stdin-fed — no OS argv ceiling, so its default is far higher), `ALLOW_SHELL_OPERATORS=false`. Override per-host via `~/.config/claude-container/mcp-host-bash.env` (plain `KEY=VALUE` lines). Soft kill switch: `MCP_HOST_BASH_DISABLED=1` in the server's shell env. See the `host-bash` block in [`.env.example`](.env.example) for the full security write-up — `run_command` is a privilege escalation, keep the allow-list tight.

**Trust profile** (`CW_PROFILE`): set `CW_PROFILE=corp-dev-trusted` in the server's shell env to opt into a wider allow-list that adds host-scheduling tooling — `crontab` (Linux + macOS), `launchctl` (macOS launchd), `systemctl` (Linux systemd user units), `schtasks` / `powershell` / `pwsh` (Windows Task Scheduler), `sw_vers` / `lsb_release` (extra OS detection), file mutation (`tee`, `mkdir`, `chmod`, `cp`, `mv`, `rm`), outbound bytes (`curl`, `wget`, `scp`), key/cert tooling (`openssl`, `ssh-keygen`), container management (`docker`, `docker-compose`), and the detached long-command runner (`hostjob`, see below). Default unset (`corp-dev`) keeps the read-y dev-tooling floor described above. Use the trusted profile when you want the in-container claude to wire periodic claude-event jobs on the host (cron / launchd / systemd timers / Task Scheduler), push artifacts off-host, or recreate the compose stack from inside its own session (`docker compose up -d --force-recreate <svc>`, `docker compose exec <svc> ...`) — see the "Host-side scheduled tasks" section in `container/baked-CLAUDE.md` for the workflow. Note: `docker` / `docker-compose` are trusted-only because the binary covers destructive subcommands (`docker rm`, `docker stop`, `docker kill`) alongside read-y ones (`docker ps`, `docker logs`); the allow-list is per-binary, not per-subcommand. Operator's explicit `ALLOWED_COMMANDS` in `~/.config/claude-container/mcp-host-bash.env` always wins over the profile default.

### Host-exec env injection (`CW_HOST_EXEC_ENV`) — generic, tool-agnostic

All three of cw's host-exec surfaces — the **host-bash MCP server** (`run_command` + `run_script`), **`hostjob`**, and the **`workload`** runner — inject a set of ARBITRARY operator-configured environment variables into every shell they spawn. The vars come from a LOCAL config file (or directory of files) at `CW_HOST_EXEC_ENV` (default `~/.config/claude-container/host-exec-env`), read at spawn time. The file is plain `KEY=VALUE` lines (same lenient parser as `mcp-host-bash.env` — optional `export `, one layer of quotes, `#` comments); a directory is merged in filename order (later files win).

The mechanism is **completely generic — cw references no specific tool.** Whatever `KEY=VALUE` lines you put in the config are applied verbatim. So adding or changing an injected var is **pure local config with no cw code change and no rebuild.** It's best-effort: a missing/unreadable config injects nothing and never fails or slows a call. `show_security_rules` reports the resolved path and the loaded key names (values are never printed — they may be secrets).

This is the same private-config pattern as the docker-compose override: keep the file in your gitignored `~/.config/claude-container/` (out of the public tree). The host-bash server and `hostjob` run on the host and read the host path natively (nothing to mount); the `workload` runner runs in-container, so bind-mount the host file/dir in and point the container's `CW_HOST_EXEC_ENV` at it (see the host-exec-env block in `docker-compose.override.yml.example`).

**Example — capture host-bash / hostjob / workload shell history with atuin** (this is OPERATOR config that lives in the gitignored env file, NOT in cw). Put in `~/.config/claude-container/host-exec-env`:

```
ATUIN_SESSION=<your-atuin-session-id>
BASH_ENV=/Users/you/.config/claude-container/atuin-bracket.sh
```

where `atuin-bracket.sh` wires the atuin preexec/precmd capture hooks. Every host-exec shell then sources it and records into atuin — cw knows nothing about atuin; it just applies the two vars.

### `hostjob` — run host commands past the 30s host-bash cap

`mcp-host-bash-server` enforces a hard `COMMAND_TIMEOUT` (default **30s**, see the
security note above) on every `run_command`, and its allow-list deliberately
omits `sleep`, `nohup`, `bash`, and `&`-backgrounding. That's the right floor
for a host-shell privilege escalator, but it means the in-container `claude`
cannot directly run a host command that takes longer than the cap — `make
container-build`, a large `rsync`, a docker build, a long test run all blow
past 30s and get killed mid-flight.

[`examples/compose/bin/hostjob`](bin/hostjob) is the escape hatch. It launches
the long command **detached** (a small reaper process, detached via
`start_new_session`, that survives the launching `run_command` returning),
streams its output to a per-job log, and records a `status.json` that flips to
`done rc=N` when the worker exits. The agent then polls or blocks-with-timeout
for completion across several short `run_command` calls, each of which returns
well under the 30s cap.

`hostjob` is on the host-bash allow-list under **`CW_PROFILE=corp-dev-trusted`**
(it runs arbitrary host commands, so it lives with the other trusted-only
tooling, not the read-y default), and the launcher prepends its own directory
to `PATH`, so the in-container agent invokes it as **bare `hostjob`** — one
clean argv per call, no shell operators (host-bash forbids
`&&` / `|` / `;` / redirection):

```sh
# Launch a long command detached:
hostjob run --label build -- make container-build

# Block up to ~25s, then exit 75 ("still running") so the caller re-invokes;
# exits 0 once the job is done:
hostjob wait build

# One-shot status + log tail (no blocking):
hostjob poll build --tail 60

# Enumerate known jobs:
hostjob list

# Stop a running job (SIGTERM, grace, then SIGKILL; recycled-pid guarded):
hostjob stop build      # or --all

# Remove finished job state (refuses while still running):
hostjob clean --label build      # or --all
```

If a stale `mcp-host-bash-server` process predates this wiring (bare `hostjob`
rejected with `Security violation: Command 'hostjob' is not allowed`, or not
found on `PATH`), restart the server to pick up the allow-list + `PATH`
change; until then fall back to the absolute form `python3 <path>/hostjob ...`
(`python3` is always on the allow-list).

Typical flow: `run` the command once, then `wait` in a loop — each `wait`
returns 0 (done) or 75 (still running, re-invoke to keep waiting), mirroring
the `EX_TEMPFAIL` re-invoke pattern `session-task`'s `workload babysit` uses.
On `done`, `poll --tail` surfaces the final log output and the worker's exit
code.

**Queue integration** (fail-soft): every `hostjob` gets a first-class
`session-task` queue row (scope `hostjob:<label>`, created-by `hostjob`); the
reaper flips it to `done`/`abandon` on worker exit and emits a `claude-event
--source hostjob --tag hostjob-done`. Depend on a hostjob via its **q-id**
(printed by `run`, stored in `status.json`), not the scope token. `--no-queue`
keeps the row but skips the scope-claiming `register` (non-serializing). If
`session-task` / `claude-event` are absent the job still runs — queue
bookkeeping never blocks the host work.

**Remote queue (opt-in, for hosts without `session-task`).** A host that has no
local `session-task` (e.g. a fresh Mac reached over the MCP tunnel) would
otherwise run jobs UNqueued and invisible on the queue site. Point it at the
queue host instead:

```sh
# env var, or the first line of ~/.config/claude-container/hostjob-queue-remote
export HOSTJOB_QUEUE_REMOTE=ssh://user@queue-host[:port]
# optional: remote command name/path (non-interactive ssh often lacks ~/bin)
export HOSTJOB_QUEUE_REMOTE_CMD=/path/to/session-task
```

Or keep both in the config file (env still overrides the file):

```
# ~/.config/claude-container/hostjob-queue-remote
ssh://user@queue-host[:port]
cmd=/path/to/session-task
```

The first non-comment line that is not `cmd=` is the URL (a file holding only
the URL, as before, still works); `cmd=` is optional and defaults to
`session-task`.

hostjob then runs the same `session-task queue add/register/done/abandon`
calls over `ssh` (existing key; `BatchMode=yes`, 5s connect timeout, so it can
never prompt or hang). The row is created at `run`, closed `done` on exit 0 or
`abandon` (reason `hostjob exit N`) otherwise. A local `session-task` on PATH
is always preferred and the remote is then never contacted. Fail-soft: if the
remote is unreachable (or the setting is invalid) the job still runs, a
`WARNING ... running UNqueued` goes to stderr, `run` prints `queue: (NO ROW ...)`,
and the reason is stored as `queue_missing` in `status.json` so the missing row
is never silent.

With a remote queue host the reaper also streams each output line over a second
`ssh` to `session-task queue hostjob-log-sink <label>` on that host, which
writes `~/.config/session/hostjob-logs/<label>/log` (override dir with
`HOSTJOB_PUSHED_LOG_DIR`; logs older than 30 days are pruned). The queue site
falls back to that file when the runner's own log dir is absent, so the live
log pane works for remote jobs. Fail-soft: a dead sink never affects the job.

**Live-tail line broker** (fail-soft): `run` lazily launches a loopback HTTP
ring-buffer broker (port `HOSTJOB_BROKER_PORT`, default 8799) and tees each
worker output line to it, so live-tail consumers (e.g. the queue-minisite) see
output even across a bind-mount coherence gap. The per-label log file remains
the source of truth; broker I/O never blocks the worker.

State lives under `~/.cache/hostjob/<label>/` (`log` + `status.json`), plus
`~/.cache/hostjob/broker.json` for broker liveness; the script is pure-stdlib
Python and stores nothing outside `$HOME`. It is a generic primitive — it
encodes knowledge of host-bash's own 30s constraint and nothing
application-specific — which is why it ships here alongside the
`mcp-host-bash-server` rather than out-of-tree.

(Complementary, not a replacement: raising `COMMAND_TIMEOUT` lets *everyday*
commands run a little longer without `hostjob`, but `hostjob` is still the
right tool for genuinely long-running, fire-and-poll work. See the follow-up
note in the security section.)

### `cw-session-task` — host-side jobs that write the queue

On a macOS host the queue (`~/.config/session/queue.json`) is shared with the
container over a bind mount, and advisory `flock` is **not coherent** across
that boundary, so a host process running `session-task` races the container's
own writers (see the PostgreSQL-backend note in `tools/session-task/session-task`).
A host launchd/cron job that must write the queue (for example a CI-status
syncer) should call `examples/compose/bin/cw-session-task` instead: it
forwards the call with `docker exec` into the running `claude-container`, so
every writer stays in one lock domain and emitted `claude-event`s land in the
container's event queue.

```sh
cw-session-task queue ci list --json     # same argv as session-task
```

It finds the container by its compose-service label (`CW_SERVICE`, default
`claude-container`; or pin one with `CW_CONTAINER`), execs the CLI at
`CW_SESSION_TASK_PATH` (default: the bind-mounted checkout path), and exits
`75` when no matching container is running (Docker Desktop down or signed out),
so callers can treat it as retryable. Tests: `make test-cw-session-task`.

### Auto-resume the prior conversation (`CLAUDE_AUTO_CONTINUE`)

Set `CLAUDE_AUTO_CONTINUE=resume` in `.env` (commented example near the bottom of `.env.example`) to have the in-container claude launch with `--continue "resume"` instead of bare `claude`. This matches the standard host alias most operators already use:

```bash
#!/usr/bin/env bash
cd ~/repos && exec claude --continue "resume"
```

For the in-container equivalent, pair `CLAUDE_AUTO_CONTINUE=resume` with `CLAUDE_HOST_PROJECT_DIR=<your host repos root>` so Claude Code's cwd-derived project-memory key matches the host (otherwise the resume lands in the empty `/workspace` project bucket).

The value is forwarded verbatim as the `--continue` argument; any non-empty string works. Default unset = bare `claude` (existing behaviour).

### First-launch trust prompt

Claude Code normally shows a "Quick safety check: Is this a project you created or one you trust?" prompt the first time it runs in a new cwd. The `claude-container` entrypoint pre-seeds the trust state for `/workspace` (the Dockerfile `WORKDIR` and the in-container tmux pane's cwd) before launching tmux, so the prompt is skipped on every boot — you land directly at the Claude Code idle prompt.

The pre-seed writes `projects["/workspace"].hasTrustDialogAccepted = true` into the bind-mounted `~/.claude.json`, preserves every other project entry already in the file, and is idempotent (re-running on every container boot is a no-op after the first). When the bind-mount is missing or read-only the entrypoint logs a warning and falls back to showing the prompt — same UX as a stock upstream image.

To pre-trust a different cwd in a downstream image, set `WORKSPACE=/custom/path` in the container env; the entrypoint passes it through to `trust-workspace`. To pre-trust additional paths inside an already-running container, run `docker compose exec claude-container trust-workspace /another/path`.

## ttyd web console

After `docker compose up -d`, a browser-attachable terminal is available at
**http://localhost:7681/** that drops you directly into the claude-container's
tmux session — the same view as `docker compose exec claude-container tmux
attach`. Useful when you want a Claude Code shell from a tablet / phone / second
machine on the LAN without setting up SSH.

### How it's wired

Both `claude-container` and `ttyd` share the named volume `claude-tmux-socket`
mounted at `/tmp/tmux-1000` — tmux's default socket directory for uid 1000.
The claude-container entrypoint creates the session on the default socket
(`tmux new-session -d -s claude-container ...`); ttyd then attaches via
`tmux -S /tmp/tmux-1000/default attach-session -t claude-container`. Both
services run as uid 1000 so socket permissions align.

### Cross-platform volume perms

On Docker Desktop (macOS / Windows), the bundled `tmux-socket-init` service
chowns the shared `/tmp/tmux-1000` volume to uid 1000 mode 0700 on first
start. This is necessary because Docker Desktop's volume layer does not
propagate the image-side directory perms the way native Linux Docker does,
so the named volume otherwise comes up root-owned and tmux refuses to
bind its socket. Harmless no-op on Linux. `claude-container` and `ttyd`
both `depends_on` the init service with `condition:
service_completed_successfully`, so cold-start ordering is guaranteed.

### Theme + font

The default xterm.js theme is Solarized-dark (Ethan Schoonover's public-domain
palette). The default font is `Menlo` with fallback to `monospace`. Override
either by editing the `-t theme=…` / `-t fontFamily=…` flags in the
`ttyd.command` list in `docker-compose.yml`, or by forking
`ttyd/Dockerfile` to bundle a custom font into the image.

### Autodark (page chrome matches system color-scheme)

The ttyd image bundles a build-time-patched `index.html` that adds a
`prefers-color-scheme` media-query CSS block so the page background
around the xterm.js terminal flips between Solarized base03 (dark) and
base3 (light) to match the operator's system color-scheme. Without this,
macOS Safari / Chrome in dark mode would render a white frame around the
dark terminal.

A small `<script>` block in the same patch flips the xterm.js runtime
theme to match the system color-scheme on page load, and reapplies it on
a 2-second `setInterval` to defend against ttyd's post-connect
`SET_PREFERENCES` WebSocket message that otherwise overwrites the
client-side theme. Full details in
[`ttyd/inject-autodark.py`](ttyd/inject-autodark.py).

If you don't want the autodark behavior, drop the `-I /usr/local/share/ttyd/index.html`
line from `ttyd.command` in `docker-compose.yml`. ttyd will then serve
its upstream bundled HTML unchanged.

### Terminal input lock (padlock toggle + idle auto-lock)

The same patched `index.html` adds a subtle padlock button in the
top-right corner. Click it and every keystroke — and every paste — is
dropped before it reaches the PTY, so a browser tab left open on a live
Claude Code / tmux session can't take stray input from a passing cat,
child, or colleague. Click again to unlock. Keys are vetoed at the
terminal layer (xterm.js's `attachCustomKeyEventHandler`), so
browser-native shortcuts — reload, devtools, tab switching, copying a
selection — keep working while the lock is on. The state is persisted in
`localStorage`, so a reload or a sleep-driven reconnect comes back locked
instead of silently reverting.

**Auto-lock.** The padlock engages itself after a period of operator
inactivity — the case the manual button can't help with, because nobody
is there to press it. Activity means *deliberate input to the page*:
`keydown`, `mousedown`, `pointerdown`, `touchstart`, `wheel`, `paste`.
Terminal **output** deliberately does not count — a chatty session (a
build log, `tail -f`, streaming tokens) would otherwise hold an
unattended terminal open indefinitely. An explicit unlock restarts the
countdown from zero, and an auto-lock persists through exactly the same
`localStorage` path as a manual one.

| Knob | Where | Default |
| --- | --- | --- |
| `TTYD_AUTOLOCK_SECONDS` | build arg on the `ttyd` service (`.env` → `docker-compose.yml` → `ttyd/Dockerfile`) | `300` (5 min) |
| `?autolock=<seconds>` | URL query param, per browser tab | falls back to the built-in value |

Both accept `0` to disable auto-lock entirely and leave the manual
padlock as the only path. The idle window is baked in at **build** time
because the image ships a single static `index.html` (ttyd serves it via
`-I`), so there is no request-time render to read a runtime env var
from — change `TTYD_AUTOLOCK_SECONDS` and rebuild:

```bash
TTYD_AUTOLOCK_SECONDS=900 docker compose build ttyd && docker compose up -d ttyd
```

The URL param exists for the one-off case (`http://localhost:7681/?autolock=0`
to keep a long-running demo unlocked) and needs no rebuild. The
build-time value is asserted in the image (the Dockerfile greps the
emitted `var AUTO_LOCK_SECONDS = <n>;`), so a typo'd value fails the
build instead of silently shipping the default.

### Dynamic Claude Code TUI theme (follows the browser)

The autodark block above recolours the **terminal** (xterm.js background +
ANSI palette). That is separate from Claude Code's own `theme` setting,
which controls how the **TUI** itself renders (diffs, syntax, selection,
etc.). Claude Code's `theme: "auto"` picks light vs dark by probing the
terminal background colour — but **only once, at process startup**. So a
browser opened in dark mode statically gets a dark TUI, yet flipping the
OS/browser colour scheme *while a session is live* leaves the TUI theme
stuck. (This is the "theme switching doesn't work dynamically" wall.)

The dynamic-theme wiring fixes the live case by explicitly re-setting the
theme on every change instead of relying on startup auto-detect:

1. **Browser** — the patched `index.html` (`ttyd/inject-autodark.py`,
   `theme-report-injected` block) watches `prefers-color-scheme` and, on
   load and on every change, POSTs `{"theme":"dark"|"light"}` to
   `/theme-report` (debounced; re-arms on a failed POST).
2. **Sidecar** — the `clipboard-upload` service's `POST /theme-report`
   route atomically writes the value to `/host-clipboard/theme` on the
   shared volume (override with `THEME_DEST_PATH`).
3. **Daemon** — `cw-theme-sync` inside `claude-container` (a
   process-compose process) watches that file and, when the pane is
   **idle**, injects `/config theme=<dark|light>` into the Claude Code
   tmux pane. `/config key=value` is a non-interactive slash command that
   hot-applies the theme and re-renders without a restart.

The inject is idle-gated (it never sends an Escape, so a theme toggle
can't interrupt an in-flight turn — a busy pane just defers the swap
until idle), coalescing (a rapid flip only applies the final theme),
idempotent, and serialised with `self-clear` on the same `tmux send-keys`
lock. It persists an explicit `theme` into the Claude Code settings file,
overriding `"auto"` — intended, since a browser is now driving the theme.

Requirements + knobs:

- Needs the **clipboard-upload sidecar** deployed (it hosts the
  `/theme-report` route) and `claude-container` mounting the
  `host-clipboard` volume (the same volume the image-paste feature uses —
  see below). Without the sidecar/volume, `cw-theme-sync` simply idles
  (the report file never appears) and does nothing.
- Disable with `CLAUDE_CONTAINER_THEME_SYNC_DISABLED=true`.
- Tune via `CW_THEME_FILE`, `CW_THEME_PANE`, `CW_THEME_POLL_SECS`
  (see `container/bin/cw-theme-sync`).

**Making something *else* happen on a theme change.** The daemon has
exactly one built-in job — the `/config theme=` inject. Anything else a
deployment wants (poke a kiosk display, flip a host application, emit an
event) goes in an executable drop-in under `CW_THEME_HOOKS_DIR`
(default `/etc/claude-watch/theme-hooks.d`), rather than a forked copy of
`cw-theme-sync` with the extra behaviour spliced in. Drop-ins follow
`run-parts` conventions and are invoked as `<hook> <event> <new_theme>`,
with the rest of the detail in `CW_THEME_*` environment variables. Two
events fire: `changed`, on the file's validated value flip and
**before** the idle gate, and `applied`, only after the inject has been
verified — the split exists because the idle gate can legitimately stay
shut for hours and an external side effect must not inherit that
latency. Failures and timeouts are logged and swallowed; a hook can
never break the inject path. With no hooks directory the feature is
completely inert — no subprocess, no log output. Full contract in
[`docs/theme-hooks.md`](../../docs/theme-hooks.md).

**Alternative producer: the host clipboard-bridge daemon.** The
`/theme-report` sidecar is only *one* way to write `/host-clipboard/theme`.
Deployments that already run the host-side `clipboard-bridge-daemon`
(`bin/clipboard-bridge-daemon`, e.g. a macOS launchd agent bridging the Mac
clipboard into `/host-clipboard`) get theme-sync for free: the daemon also
mirrors the macOS light/dark appearance (`defaults read -g
AppleInterfaceStyle`) into `$LOCAL_DIR/theme` on every change, which is the
same file `cw-theme-sync` watches. No sidecar and no browser POST needed —
the theme follows the **Mac's** appearance rather than the browser tab's.
Opt out with `CLIPBOARD_BRIDGE_THEME_DISABLED=1` on the daemon.

### Image paste from the browser clipboard

Claude Code's `chat:imagePaste` action expects to read a PNG from the host
clipboard via `xclip`, which doesn't work out of the box when the agent
runs inside a container and is being driven from a browser tab: the
container has no access to the operator's clipboard, and the browser's
own paste keystroke is intercepted before xterm.js sees it.

The patched `index.html` makes Cmd+V / Ctrl+V work for both images
AND text in a single keybinding:

1. **Keydown suppression**. A capture-phase `keydown` handler runs
   before xterm.js's own listener and stops the Cmd+V / Ctrl+V
   keystroke from propagating; it does NOT call `preventDefault`, so
   the browser still fires its `paste` event (Safari and Chrome 120+
   silently swallow the paste event if `keydown` is preventDefaulted).
2. **`paste` event handler** (capture phase). Synchronously sniffs
   `event.clipboardData.types`:
   - If ANY `image/*` MIME is advertised (PNG, JPEG, WebP, GIF, …),
     `preventDefault()` + `stopImmediatePropagation()` immediately,
     then async-read the image via `navigator.clipboard.read()` (paste
     keystroke is a valid user gesture for the async Clipboard API,
     no permission prompt). The blob is `POST`ed as raw PNG to the
     sibling `clipboard-upload` sidecar (see
     [`clipboard-upload/`](clipboard-upload/)); the sidecar atomically
     writes `/host-clipboard/clipboard.png` on the volume shared with
     `claude-container`, and the handler then fires the raw `\x16`
     byte (Claude Code's `chat:imagePaste` keybinding) so the
     in-container `xclip` shim picks up the new file. A Solarized
     toast surfaces success / upload errors / permission errors.
   - If NO image MIME is present, the handler returns immediately
     WITHOUT calling `preventDefault`. xterm.js's native paste flow
     then runs and streams the text into the PTY exactly as it would
     for any other terminal. Cmd+Shift+V / Ctrl+Shift+V (xterm.js's
     Clipboard-addon text-paste binding) is now redundant for plain
     text but kept available as a fallback.

The sync `.types` check is fast and reliable across Chrome / Safari /
Firefox; the unreliable bit is the SYNC retrieval of image bytes via
`e.clipboardData.items[i].getAsFile()` (in particular for macOS
Cmd+Shift+4 screenshots, where browsers occasionally surface an empty
items list even though `.types` advertises `image/png`). The handler
uses `.types` for the sync decision and `navigator.clipboard.read()`
for the async byte retrieval.

The async-image / native-text design replaces an earlier two-pronged
approach (a synchronous keydown that fired `\x16` immediately + a
floating "Paste image" button). The synchronous keydown raced against
the async upload — the in-container `xclip` could read stale bytes
before the new PNG landed on the shared volume — and the button was
redundant once the paste-event path worked. The button was removed in
2026-05; the Cmd+V keybinding is now the sole entry point for both
text and image paste. The `chat:imagePaste` byte (`\x16`) is fired
exactly once per image paste, AFTER the upload has completed,
eliminating the race.

`navigator.clipboard.read()` requires a [secure context](https://developer.mozilla.org/en-US/docs/Web/Security/Secure_Contexts)
(HTTPS or `localhost`) and a user gesture (the paste keystroke
qualifies). Plain `http://` to a remote host will not work — front
the ttyd port with a TLS-terminating reverse proxy in that case.

The Mac-side `clipboard-bridge` daemon under [`launchd/`](launchd/)
is an orthogonal channel that writes `/host-clipboard/clipboard.png`
via AppleScript on the operator's laptop. It's useful when the
operator is driving the agent from a non-browser context (e.g. a
shell SSH into the container, or a tmux client outside the browser),
where the browser-side Clipboard API never sees the paste at all.

#### Troubleshooting: pasted image comes back "empty"

If a pasted image is reported as empty in BOTH the ttyd console and a
VS Code remote session, the usual cause is that the
`/host-clipboard` bind-mount is **not present in the running
container** — not an actually-empty clipboard. Both surfaces funnel
through the same in-container `xclip` shim, so a missing mount fails
them identically.

**Why the mount can go missing:** the clipboard-bridge mount lives in
the operator-personal, git-ignored `docker-compose.override.yml`
(`${HOME}/.clipboard-bridge:/host-clipboard:rw`). Docker Compose only
re-reads the merged config — and therefore (re)applies bind-mount
changes — on `docker compose up`. A plain **`docker compose restart`
does NOT re-read the config**, so a container that was last `up`'d
before the override existed (or was `restart`ed rather than recreated)
keeps running with no `/host-clipboard` mount.

**Confirm the mount** from the host:

```sh
docker compose exec claude-container ls -la /host-clipboard
#  → lists clipboard.png/.mime/.meta.json  ⇒ mount is present
#  → "No such file or directory"           ⇒ mount is MISSING
```

The shim also surfaces the misconfiguration itself: when
`/host-clipboard` is absent it writes a one-line diagnostic to stderr
(`xclip-shim: clipboard bridge dir /host-clipboard does not exist …`)
rather than silently returning an empty clipboard.

**Fix:** recreate the container so the override is re-applied — use
`docker compose up -d --force-recreate claude-container` (equivalently
`make deploy-container`, alias `make redeploy`), **not** `docker compose restart`. Bind-mount changes
of any kind require a recreate, not a restart.

### Security note

The published port `7681` is unauthenticated by design for local-only
development. Do **NOT** expose this port publicly without adding an
authentication layer in front (oauth2-proxy, nginx basic-auth, Cloudflare
Access, etc.). ttyd's `--writable` flag means anyone reaching the port has
full shell access to the in-container tmux session — which, by extension,
has read access to the bind-mounted `~/.claude` and `~/repos`.

## First-run indexing (eichi)

The `eichi-search` container will start fine with an empty index but return zero results. Populate it from the host:

```sh
cd ~/code/eichi
uv venv --python 3.11
uv pip install -e .
eichi index ~/Documents/notes        # any directory you want searchable
eichi index ~/.claude/projects       # agent transcripts (a useful corpus)
```

The container will see the updated index next request — no restart required (sqlite-vec re-reads on connect).

## Caveats

### Container username is hardcoded

In-container paths (right-hand side of `volumes:`) hardcode `/home/hndrewaall/...` because the `hndrewaall` user is baked into the `claude-container` and `eichi-search` Dockerfiles at uid 1000. Your **host** user can be anything — bind-mount left-hand sides use `${HOME}` interpolation. If your host UID is not 1000, the bind-mounted state directories will look root-owned to the container; the cleanest fix is to add `user: "$(id -u):$(id -g)"` to each service and `chown` the host directories before launching.

### macOS — host UID 501 vs container UID 1000

macOS user accounts default to **uid 501**, not 1000 — and the container images bake the in-container user at uid/gid `1000:1000` (with `queue-minisite` / `eichi-search` pinning `user: "1000:1000"` in this compose file). The two don't match, and yet the stack works on macOS without any manual fixup. Why:

- **Docker Desktop (macOS / Windows)** runs the engine inside a hidden VM and routes bind mounts through a userland file-sharing layer (gRPC-FUSE / VirtioFS). That layer transparently remaps file ownership so the container sees its expected uid (1000) regardless of the host file's actual owner on the Mac filesystem. Reads + writes round-trip without permission errors. This is purely a Docker Desktop convenience and does NOT apply to Linux.
  - **Caveat for Mac users editing container-written files natively:** the remapping is per-mount, not bidirectional metadata sync. Files the container creates under a bind-mounted path are recorded by the VM as `1000:1000`, and `stat` on the macOS side (uid 501, gid 20 by default) shows them owned by an unknown uid. Reads typically still work via Docker Desktop's permissive defaults, but native editors that check ownership before writing (or any tooling that does `chown` / `chmod`) can complain. Fixes, in order of decreasing effort: (a) `sudo chown -R 501:20 <path>` after the container finishes, (b) add `user: "$(id -u):$(id -g)"` overrides per the Linux instructions below so the container writes as uid 501 directly, or (c) keep editing those files inside the container (via `docker compose exec` or the ttyd console) and treat the host copy as read-only.
- **Linux dev boxes** (native Docker Engine, no Docker Desktop) run the engine directly against the host kernel — bind mounts pass through unchanged, so a uid-1000 container process writing to a host directory owned by uid 1500 will produce files literally owned by uid 1000 on the host, and reading host-owned files may EACCES depending on mode bits.

#### macOS — Docker Desktop file-sharing allowlist

Docker Desktop on macOS ships with a default file-sharing allowlist (`/Users`, `/tmp`, `/private`, `/var/folders`). Bind-mount source paths outside that list are refused at container-start with a "path not shared from the host" error. The user-tier paths (`~/.claude`, `~/repos`, etc.) live under `/Users/<you>` and just work, but if you override `CLAUDE_HOST_MANAGED_SETTINGS_DIR` to the macOS managed-settings location (`/Library/Application Support/ClaudeCode`), that path is outside the default share list and needs to be explicitly added via Docker Desktop → Settings → Resources → File Sharing → "+" → pick the directory → Apply & Restart. The same applies to any custom `CLAUDE_HOST_*` override pointing outside `/Users`. Paraphrased rule: paths outside Docker Desktop's default share list need to be explicitly added via Docker Desktop → Resources → File Sharing.

If you're on a Linux box with a non-1000 host UID, you have three options, in order of decreasing effort:

1. **Run as a uid-1000 user.** Easiest if you're setting up a dedicated dev account anyway — `useradd -u 1000 ...` (or repurpose the existing user) and everything just works.
2. **Override `user:` on each service.** Replace the `user: "1000:1000"` lines in `docker-compose.yml` with `user: "$(id -u):$(id -g)"` (or expand the literal numbers) and `chown -R` the bind-mounted host directories to that same uid/gid before launching. The container's named user (`hndrewaall`) is still uid 1000 inside the image; the override only changes which uid the process runs as.
3. **Rebuild the images with matching uid/gid.** Pass `--build-arg HOSTUID=$(id -u) --build-arg HOSTGID=$(id -g)` through and extend the Dockerfile's `useradd` line. Heaviest path, only worth it for long-lived deployments.

The `claude-container` service does NOT pin a `user:` directive — it inherits from the Dockerfile's `USER hndrewaall` (uid 1000) directly. On Linux with a non-1000 host UID, bind-mounted `~/.claude` / `~/repos` will look root-owned to the container; same options apply.

### Skipping services

`claude-container`, `queue-minisite`, and `eichi-search` are independent — comment any one out in `docker-compose.yml` and the rest still work. For example, `docker compose up queue-minisite eichi-search` skips the heavy Rust + Node build of the claude-container image. The `ttyd` service has a hard dependency on `claude-container` (nothing to attach to otherwise); skip both together or neither.

### No upstream auth gate

`queue-minisite` and `eichi-search` are designed to sit BEHIND an authentication proxy (oauth2-proxy, nginx `auth_request`, etc.). The included compose binds them directly to `localhost:8000` / `localhost:8001` with no gate — fine for local single-user dev, NOT fine for exposure on a public IP. Don't `-p 0.0.0.0:8000:8000` this without an auth layer in front.

## Reboot recovery

The `claude-container` service is declared `restart: unless-stopped`, so
Docker Engine / Docker Desktop brings it (and its siblings) back
automatically after a host reboot or a Docker daemon restart. If the
container does NOT come back — or comes back broken (e.g. `executable
not found`, or missing your operator override mounts) — recover with:

```sh
cd ~/repos/claude-watch && make deploy-container
```

`make deploy-container` is a single `docker compose up -d --force-recreate
claude-container` that rebuilds the image AND re-merges the operator
`docker-compose.override.yml`. That cures both failure modes: the
stale-image `executable not found` case (rebuild picks up the current
image) and the missing-override / bad-config case (recreate re-reads and
re-applies the merged compose config — a plain `docker compose restart`
does not).

**Do NOT** reach for `docker compose down -v` to recover a reboot. The
`-v` needlessly wipes the `claude-container-versions` named volume, which
forces the in-container `claude` to re-download (~285 MB) on next start,
and it does nothing to fix a stale image or a missing mount — the two
actual reboot-recovery failure modes.

## Tear down

```sh
docker compose down              # stop + remove containers (volumes survive)
docker compose down -v           # also nuke the claude-container-versions volume
```

The bind-mounted host state under `~/.claude`, `~/.config/session`, `~/.local/share/eichi`, etc. is untouched by `down` — only named volumes go.

## Persistent macOS auto-start for `mcp-host-bash-server`

For operators who want `mcp-host-bash-server` to stay running across logouts and reboots without manually respawning it after each one, the repo ships a macOS `launchd` LaunchAgent template at [`launchd/org.claude-watch.mcp-host-bash.plist`](launchd/org.claude-watch.mcp-host-bash.plist). See [`launchd/README.md`](launchd/README.md) for the full install walkthrough (`make install-mcp-host-bash-server`, copy the plist into `~/Library/LaunchAgents/`, edit absolute paths + `EnvironmentVariables`, `launchctl bootstrap`, verify with `launchctl print` + `lsof -i :8766`, and the bootout / re-bootstrap flow for picking up changes).

### Remote hostjob telemetry (heartbeat + log push)

A hostjob whose queue lives on another machine (`HOSTJOB_QUEUE_REMOTE=ssh://...`)
reaches the queue host only through ssh. If that ssh key is bound to a
forced-command allow-list, the list must include **`queue heartbeat`** and
**`queue hostjob-log-sink`** in addition to `add|register|done|abandon`;
otherwise the worker runs fine but the queue sees no log and no heartbeat.
(Observed once: a healthy long-running job showed "launch failed / no log"
and a stuck-queue alert until those two subcommands were added to the
allow-list; its heartbeat then arrived and the alert resolved.)

The queue host never abandons a silent remote row on its own evidence. It
asks the runner host through `HOSTJOB_HOST_PROBE_CMD` (exit 0 = worker alive,
1 = gone, other = unknown; env `HOSTJOB_PROBE_LABEL/QID/HOST`). Alive emits an
actionable `hostjob-telemetry-broken` event and leaves the row running;
unknown quarantines it (scope held) and emits the same event; only "gone"
abandons.

Migrating a long-lived job started by an older reaper without restarting it:
fix the allow-list (the old reaper's periodic heartbeat then starts landing),
and backfill the log from the runner host with
`tail -n +1 -F ~/.cache/hostjob/<label>/log | ssh <queue-host> session-task queue hostjob-log-sink <label>`.
