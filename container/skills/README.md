# container/skills/

**CONTAINER-ONLY** slash-command source files baked into the [claude-container](https://github.com/gbre-org/claude-watch/tree/main/container) image. Each file is one skill that the in-container `claude` process can invoke as `/<plugin>:<name>` (the plugin name is `claude-container`, set by `/opt/claude-container/plugin/.claude-plugin/plugin.json`).

## Want to add a skill that lives OUTSIDE this repo? (no image rebuild)

Skills in **this** dir (and the shared [`skills/`](../../skills/) dir) are **baked** into the image — changing them needs a rebuild. If you want to autoload an **out-of-tree Agent Skill** — one that lives in another repo (your own scratch notes repo, a personal tools checkout, etc.) or any host path — **without** rebuilding the image, use the **linked-skills** mechanism instead:

```sh
# From a repo that ships Agent Skills under .claude/skills/ (or a skills/ dir):
make install-linked-skills SRC=~/repos/<repo>
```

That **COPIES** each `<name>/SKILL.md` into a central host dir (`~/.config/claude-container/linked-skills`) that is bind-mounted read-only over the image path `/opt/claude-container/linked-skills`. `entrypoint.sh` loads it as a **second `--plugin-dir`**, so the skills surface in-container as `/linked-skills:<name>` on the next session start. Adding/updating a skill is then a pure runtime op — re-run the installer, no docker rebuild, no compose edit.

**First-time enable** needs the bind-mount wired once: set `CLAUDE_HOST_LINKED_SKILLS_DIR` (default `/dev/null`, a graceful no-op) to the central dir in your compose override, then one `make deploy-container` (force-recreate) to pick up the mount. After that, `make install-linked-skills` + next session start is all it takes.

Full mechanism, why `--plugin-dir` (not `--add-dir`), the symlink-vs-copy rationale, and the exact "what makes a change go live" table: **[`docs/linked-skills.md`](../../docs/linked-skills.md)**.

## This dir vs. the shared [`skills/`](../../skills/) dir

The repo has two skill dirs, and picking the wrong one has real consequences:

| | [`skills/`](../../skills/) (repo root) | `container/skills/` (here) |
| --- | --- | --- |
| Scope | works in ANY deployment | needs the container to exist |
| Host deploy | installed by `make install-skills` (a dep of `make deploy-systemd`) as `/cw-<name>` | **never installed** |
| Container | baked; `/claude-container:<name>` | baked; `/claude-container:<name>` |

A skill belongs **here** only if it drives the container's own lifecycle (recreate / restart / roll the inner `claude`), edits its bind-mounts or compose shape, or depends on in-container-only paths (`/opt/claude-container/...`), the in-container tmux pane, or the `host-bash` MCP bridge. Anything that would still make sense on a machine with no container belongs in [`skills/`](../../skills/) instead — otherwise it is invisible on host deploys, which is exactly how the `distill` metaskill sat container-only for weeks.

Everything from this repo is prefixed in **both** modes — `claude-container:` via the plugin namespace here, `cw-` via a filename prefix on the host — so a claude-watch skill is always distinguishable from one the operator wrote themselves.

## What goes here

- One Markdown file per skill: `<name>.md`.
- Skill bodies follow the same shape as the host's `~/.claude/commands/<name>.md` files: a one-line summary at the top, then `## Steps` / `## Important` / etc. The first line should be the skill's prompt-injection summary so the agent sees it in `--help`-style listings.
- No frontmatter is required (mirroring the host shape). If a skill needs metadata (description override, allowed-tools restriction), add a YAML frontmatter block at the top — Claude Code's plugin loader honours it.

## How they get baked in

The Dockerfile copies this directory — and the shared [`skills/`](../../skills/) dir alongside it — into the image at two paths:

1. `/opt/claude-container/skills/` — canonical bake path; documented for operators who want to inspect what shipped with their image (e.g. `ls /opt/claude-container/skills/`).
2. `/opt/claude-container/plugin/commands/` — the path Claude Code's plugin loader actually reads. The Dockerfile populates this dir at build time and the entrypoint launches `claude` with `--plugin-dir /opt/claude-container/plugin`, so every baked skill becomes discoverable as `/claude-container:<name>` in the in-container session.

The two paths share contents (the Dockerfile copies both source dirs into both targets). Operators reading `/opt/claude-container/skills/` see the same files Claude Code actually loads — the merge of the shared and container-only sets.

## How a fresh container session discovers them

`entrypoint.sh` adds `--plugin-dir /opt/claude-container/plugin` to the `CLAUDE_CMD` it spawns under tmux. Claude Code's plugin loader walks `commands/` inside the plugin dir and registers each `<name>.md` as a slash command. Inside an interactive session the agent can verify discovery with:

```
/claude-container:claude-code-restart   # invoke the baked Claude-Code-restart skill
```

Listings: ask the agent "list available skills" — the plugin's commands show up with the `claude-container:` prefix.

## How to add a new skill

0. **First decide which dir.** If the skill would still make sense with no container present, it goes in [`skills/`](../../skills/), not here — see the table at the top.
1. Drop `container/skills/<name>.md` in this dir. Match the existing tone — short, punchy, references in-container paths (not host paths).
2. (Optional) Add a test in `container/tests/` asserting the file exists at the baked path. The skeleton in [`container/tests/baked-dirs.test`](../tests/baked-dirs.test) already covers `claude-code-restart.md`, `restart-container.md`, and `start-watchers.md` — extend it for new skills.
3. Rebuild the image (`make compose-build` from the repo root, or `docker compose build claude-container` from `examples/compose/`).
4. `cwsr` the running container — wait, that won't pick up the new skill (it only re-execs claude with the same `--plugin-dir` arg pointing at the same already-baked files; the new files only land after a container rebuild). Recommend `docker compose up -d --force-recreate claude-container` instead.

## Test conventions

- Unit-style tests for skill files live alongside other container tests in [`container/tests/`](../tests/).
- The baseline test ([`container/tests/baked-dirs.test`](../tests/baked-dirs.test)) asserts every documented skill is non-empty and references the right backing tool (e.g. `claude-code-restart` references `cwsr`).
- A skill-discovery integration test ([`container/tests/skill-restart-discovery.test`](../tests/skill-restart-discovery.test)) exercises the `--plugin-dir` wiring against a synthetic input directory — no docker required.

## Currently shipping

- [`claude-code-restart.md`](claude-code-restart.md) — restart the in-container `claude` (Claude Code) process via `cwsr` (mirrors the host's `/cw-restart` skill, which uses `claude-watch update --force` against the systemd daemon; the container variant rolls only the inner pane-0 process, NOT the container — for that see the sibling `restart-container` skill).
- [`restart-container.md`](restart-container.md) — restart the whole CONTAINER via `docker compose restart claude-container` (issued through host-bash): re-runs `entrypoint.sh` → `obligations-init` (RE-SEEDS obligations) and clears in-container process state, WITHOUT recreating from the image / picking up env / mount changes. Distinct from `claude-code-restart.md` (inner-process roll) and from force-recreate (`make deploy-container`, picks up image / env / mounts).
- [`deploy-container.md`](deploy-container.md) — FULL force-recreate redeploy via `make deploy-container` (a single `docker compose up -d --force-recreate claude-container`, issued through host-bash): the ONLY one of the three that picks up a REBUILT IMAGE, changed entrypoint-time env vars, or new / changed bind-mounts. Documents the host-side-execution requirement (`docker` is not in the container), the build-worktree + `container-build` + main-clone-sync sequence, and the `COMPOSE_FILE` base+override discovery gotcha. Distinct from `restart-container.md` (same container, process-tree restart) and `claude-code-restart.md` (inner-process roll).
- [`start-watchers.md`](start-watchers.md) — discover and launch any baked container-scoped watchers (today: none; the dir is a stub for phase-2 watcher integrations).
- [`self-clear.md`](self-clear.md) — trigger a clean CONTEXT reset of the in-container Claude Code session via `self-clear`: inject `/clear` into pane 0, poll tmux until the clear completes, then inject a resume prompt — a PROGRAMMATIC context reset that doesn't wait on the daemon's resume-injection path. Distinct from `claude-code-restart.md` (rolls the inner `claude` binary) and `restart-container.md` (restarts the container) — self-clear changes neither, only the conversation context.
- [`self-mcp-reconnect.md`](self-mcp-reconnect.md) — force a stale MCP server's TOOL DISCOVERY to refresh via `self-mcp-reconnect`: drive the interactive `/mcp` picker end-to-end (open the list, select a server, choose "Reconnect", confirm the inline result) for the case where `claude mcp list` says Connected but the session's cached tool list is still stale (typically `mcp-adaptor` after a host-side re-auth, e.g. missing `doc_search` tools). Reuses self-clear's pane primitives; changes neither the binary nor the container.
- [`edit-host-mounts.md`](edit-host-mounts.md) — probe the host (via the `host-bash` MCP bridge) for bind-mount candidates — gh CLI token, gitconfig, ssh-agent socket, extra repo roots — and write / update the operator's `~/.config/claude-container/docker-compose.override.yml`. Re-runnable: parses the existing override, proposes adds / removes / changes, confirms, then writes — never blows the file away.
- [`authoring-skills.md`](authoring-skills.md) — meta-skill for writing a NEW skill for this system: SKILL.md/frontmatter authoring basics, plus the baked-vs-linked delivery decision (baked = `container/skills/<name>.md`, needs an image rebuild + recreate; linked = any repo's own `SKILL.md`, installed via `scripts/install-linked-skills.sh` with no rebuild — see [`docs/linked-skills.md`](../../docs/linked-skills.md)).

Deployment-agnostic skills — `distill`, `pr-comment-triage`, `setup-hooks` — moved to the shared [`skills/`](../../skills/) dir. They are still baked here and still invoked `/claude-container:<name>` in the container; they are ALSO installed on host deploys as `/cw-<name>`. See [`skills/README.md`](../../skills/README.md).
