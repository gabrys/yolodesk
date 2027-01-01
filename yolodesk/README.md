# Yolodesk server

The Yolodesk server provides the Web UI, runs the managed VM, and decides on
agents' tool calls. For an overview and the Docker Compose setup, see the
[main README](../README.md).

Approvals use AAP (Agent Approval Protocol). Claude Code, Codex and Antigravity
call a PreToolUse hook from an AAP adapter (e.g. `aap hook claude-code`) before
a tool call. The adapter asks the server, which allows or denies the call, or
holds it until you click Approve/Deny in the Web UI (or on your phone).

```
 agent ──PreToolUse──▶ aap adapter ──HTTP(S) /api/aap/v1──▶ yolodesk.py serve ──▶ Web UI / phone
   ▲                                                          │  rules.json
   └──────────────── allow / deny ◀───────────────────────────┘  AI review (via yolodesk-agent)
```

## Features

- **Prefix rules.** Approve once and save a rule (e.g. `git status *`) so similar
  calls go through automatically. Rules are stored in `~/.config/yolodesk/rules.json`
  (`/data/rules.json` in Docker). Pick a prefix, or switch to Free-form and type
  the rule yourself.
- **Rules for a project or session.** "Applies to" on a request limits the rule, and
  the 12h accept, to the request's project (the default), its session, or nothing.
  Between equally specific rules, a session rule beats a project rule, which beats
  one that applies everywhere. Session rules go away when the session is deleted, or
  after 3 days without a match. The project name comes from the session's metadata
  file, which agents can edit, so this keeps rules tidy rather than isolating projects.
- **Allow, deny and ask.** The most specific matching rule wins; between equally
  specific rules, deny beats allow, allow beats ask-deny, and ask-deny beats ask-allow. An
  `ask-deny` rule queues the call as if no rule matched, so it can carve exceptions out
  of a broad allow:
  allow `find *` plus ask-deny `find * -delete *`. Set the action when editing a rule.
  An `ask-deny` rule can have a deny reason, which the agent gets unless you type
  another one. If nobody responds, the countdown denies such calls. An `ask-allow`
  rule ("ask, allow by default") also queues the call, but the countdown accepts it,
  like a call that no rule matched: the exact call for 12h, or once if its code may
  change. Longer Python scripts go to the AI review instead.
- **Bundled rules.** Default rules ship in `bundled_rules.json`. Most cover common
  read-only commands, but some are broad: `docker *`, `sed *`, `awk *`,
  `python3 -m unittest *`, `python3 -m pytest *`, `git -C /* worktree add *` and read/write access to
  `/tmp` and to the session's own directory (`<workdir>`), where it keeps its worktrees.
  Elsewhere in `/home/flynn/yolo`, file tools can only read `AGENTS.md` and `files`. Any command
  ending in `--version` or `--help` is allowed too, and so is `rm` with options, such as `-r`, of
  paths in `<workdir>`. `cat`, `head`, `tail`, `cut`, `nl`, `tac`, `sort`, `uniq`, `diff`, `cmp`,
  `comm`, `file`, `od`, `zcat` and `jq .` may read only what file tools may read; `mkdir`, `rmdir`,
  `touch`, `cp` and `rm` of files work only where file tools may write, and `mv` in `<workdir>`.
  `cp` may also copy any files into `<workdir>`. `python3 -m json.tool` follows both limits.
  Less usual forms of these commands ask. File tools can only
  read the shared checkouts in `/home/flynn/git`; editing them there needs approval.
  Git commands must start with `git -C /absolute/path`, so that requests show the
  repository; others are denied, as is git run by path (`/usr/bin/git`). Read-only
  `git -C` commands are allowed, as is `git merge --ff-only` in the project's own
  repositories (`<gitdir>`). In the session's own worktrees, `git add`, `rm`, `mv`,
  `restore`, `reset`, `cherry-pick`, `revert`, `commit`, `checkout`, `switch`,
  `merge --ff-only` and `rebase` (without `--exec`) are allowed, and so is removing those
  worktrees. Other commands there use `ask-allow`, like `git fetch` and `ls-remote` in
  `<gitdir>`, `git clone`, `git init` and `git ls-remote`. Commands that reach beyond the
  worktree use `ask-deny`: `push`, changes to branches, tags, remotes and `config`,
  `switch -C`, `checkout -B`, `--ignore-other-worktrees`, `update-ref`, `gc`,
  `worktree prune`, `stash drop`, `stash clear`, `reflog expire` and `delete`, and options before the command (`-c`, another `-C`), except
  `-c core.editor=true rebase`. So do most commands with `--force` or `-f`, all other
  `git -C` commands and `git config --global`.
  Allow rules that are easy to abuse, such as `sed *`, say how in their `comment`, which
  Yolodesk itself ignores.
  Yolodesk never writes to that file; only updates change it.
  The Rules and Log tabs mark them as "bundled", and the Rules tab can hide them.
  The Log tab can hide the requests they alone decided, or show only those.
  Copy and edit one to add your own rule; the usual precedence applies.
- **A safe shell subset.** Commands are parsed but never evaluated. Chains,
  pipelines and `2>&1` are supported. Loops, substitutions, heredocs, file
  redirections and the like are rejected with a hint. Details are in
  [docs/yolodesk-shell.md](docs/yolodesk-shell.md).
- **Session and project directories in rules.** `<workdir>` stands for the session's own
  directory and `<gitdir>` for the project's repositories, so `git -C <workdir>/* commit *`
  works in every session. In command rules, `<read-allowed-path>` and `<write-allowed-path>`
  stand for a path that the rules let file tools read or write, and `<num>` for a whole number.
  Details are in [docs/yolodesk-shell.md](docs/yolodesk-shell.md#submitted-scripts).
- **Working directory.** Commands may run only in the home directory and in directories
  that a path rule lets file tools read; elsewhere they ask. Details are in
  [docs/yolodesk-shell.md](docs/yolodesk-shell.md#working-directory).
- **Path and domain rules.** File tools (read/edit/write/apply_patch) match on
  paths. Web tools (WebFetch, Codex `webrun`) match on hosts taken from URLs and
  `site:` queries.
- **AI review of Python.** Yolodesk queues longer `python3 -c '…'` scripts
  for the [Yolodesk Agent](../yolodesk-agent/README.md), which runs the selected
  reviewer CLI and reports its verdict. A rejection applies at once, and so does an
  acceptance with high confidence, even if an `ask-deny` rule or the working directory
  queued the script. The agent can appeal a rejection to you with `yscript appeal`.
  Appeals, acceptances with low confidence and failed reviews wait for you, and if nobody
  responds, the countdown accepts them. Agents submit script files from `/tmp`
  with `yscript review` and run the accepted code by its ID; see
  [Submitted scripts](docs/yolodesk-shell.md#submitted-scripts).
- **Continued and forked sessions.** Before starting the new session, Yolodesk Agent saves
  the earlier transcript in its workspace as `parent-session.md`, so the coding agent
  does not have to search other sessions.
- **History, AI usage, and Sessions** in the Web UI. Sessions shows up to 20
  local Codex, Claude Code, and Antigravity sessions reported by Yolodesk Agent.

## Files

| Path | What it is |
|---|---|
| `yolodesk.py` | Command line and server start |
| `yolodesk_server/` | AAP server: rules, approvals, usage, and the HTTP API (`api*.py`, `web.py`) |
| `ui/` | Web UI page: HTML, CSS and JavaScript (`js/`, joined in the order of `JS_FILES` in `yolodesk_server/page.py`) |
| `bundled_rules.json` | Default rules, read-only at run time |
| `systemd/yolodesk.service` | systemd user unit for the server |
| `Dockerfile` | Container image build (build from the repository root) |
| `../deploy/compose.yaml` | Compose example that builds the image locally |
| `docs/yolodesk-shell.md` | Which shell syntax is accepted, and why |
| `tests/` | unittest suite |

## Quick start

```sh
python3 yolodesk.py serve              # http://127.0.0.1:8787
```

| Command | Options |
|---|---|
| `serve` | `--host` (127.0.0.1), `--port` (8787), `--rules` (`~/.config/yolodesk/rules.json`) |

## Connecting agents (AAP)

Yolodesk serves the AAP API under `/api/aap/v1`. Install the hooks with the
`aap` adapter, once per runtime, on the machine where the agents run. The base
URL is the AAP root, without `/v1`:

```sh
aap agent install claude-code --base-url https://yolodesk.example.com/api/aap --instance-token <token>
aap agent install codex       --base-url https://yolodesk.example.com/api/aap --instance-token <token>
aap agent discover            # show detected runtimes and installed hooks
aap agent eject claude-code   # remove the hook again
```

`aap` has no GitHub Copilot CLI runtime, so Yolodesk ships its own
`preToolUse` hook, `yolodesk-agent/copilot_aap_hook.py`, which calls the same
API with runtime `copilot`. Put the AAP root and token in
`~/.config/yolodesk-agent/copilot-aap.json` (mode 0600) as
`{"base_url": "…/api/aap", "instance_token": "<token>"}` and register the
hook in `~/.copilot/hooks/yolodesk-aap.json`:

```json
{"version": 1, "hooks": {"preToolUse": [{"type": "command", "matcher": ".*",
  "bash": "/usr/bin/python3 /path/to/copilot_aap_hook.py", "timeoutSec": 604860}]}}
```

Copilot runs a tool whose hook times out, so `timeoutSec` must outlast an
approval (a week). The hook denies on any error. Managed VMs set this up on
boot, and the Yolodesk Agent starts Copilot sessions with `--allow-all` only
when the hook file is present, leaving the approvals to Yolodesk as for Codex.
In a VM, Copilot has no login of its own: Yolodesk passes it the GitHub CLI's
token after the gh login in the VM tab and on every VM start, so gh must be
signed in with an account that has Copilot. Failures are in the VM log.

The `maple` agent preset runs a local CPU-only model in the Pi CLI, with every
tool call approved through the same hook. It shows up in New session while the
model server runs on the agent's host. A managed VM installs it when
Maple is checked in the first-use setup or the VM tab; see [docs/maple.md](docs/maple.md).
Update the server before the agent.

The `minicpm` preset does the same with MiniCPM5, which is smarter, about three times
slower and needs a VM with 16 GB of memory; see [docs/minicpm.md](docs/minicpm.md).

The `nope` preset is for testing Yolodesk itself: a fake model in Pi that needs no
account and answers every prompt with a refusal. Turn it on in the first-use
setup or the VM tab.

The `or-…` agent presets run OpenRouter models in the same Pi CLI. Turn OpenRouter on
in the first-use setup or the VM tab, then paste the API key under Accounts, where you
also set a weekly budget and edit the presets. Turning it off keeps all of these; see
[docs/openrouter.md](docs/openrouter.md).

Set `YOLODESK_AAP_BEARER_TOKEN` in the server's environment to the same token.
The server checks it on `/api/aap/*` and answers 503 there when it is not set.
Managed VMs use their own internal token.

The server does not authenticate anything else: keep it on a loopback address
and let the reverse proxy guard every path. The adapter sends its token as
`Authorization: Bearer <token>`, so accept that bearer token on `/api/aap/*`
and require Basic Auth for everything else (Web UI, Android app, Yolodesk
Agent on `/api/agent/v1/…`). With Caddy:

```caddyfile
yolodesk.example.com {
    handle /api/aap/* {
        @authorized header Authorization "Bearer {env.YOLODESK_AAP_TOKEN}"
        handle @authorized {
            reverse_proxy http://127.0.0.1:8787
        }
        respond 401
    }
    handle {
        basic_auth {
            <user> <bcrypt-hash>
        }
        reverse_proxy http://127.0.0.1:8787
    }
}
```

The server refuses changes through `/api/ui/*` and VM terminal connections that
come from a page on another site. For this, the proxy must pass on the
`Sec-Fetch-Site` and `Origin` headers and keep the original `Host`, as Caddy does
by default (in nginx: `proxy_set_header Host $http_host;`). Where the browser does
not send `Sec-Fetch-Site`, as some do not for the terminal, the server compares
`Origin` with `Host`.

The adapter keeps its settings in `AAP_CONFIG_DIR` (default: the user config
directory plus `aap`).

## Yolodesk Agent

Python reviews and the AI-usage page need the
[Yolodesk Agent](../yolodesk-agent/README.md): a user service on the machine
that runs the reviewer CLIs (`agy`, `claude`, `codex`, `copilot`, `pi`). It claims review jobs from
`/api/agent/v1/jobs`, runs `review_python.py` locally, reports the verdict, and
pushes usage snapshots. Without a running agent, such a script shows up in
the queue after 45 seconds without a verdict, and after 5 minutes its review
ends with "Review timed out waiting for the agent." You can still approve or
deny it by hand.

The agent logs in with the proxy's Basic Auth credentials (`YOLODESK_USER` /
`YOLODESK_PASSWORD` in its `agent.env`). Installation steps are in the agent's
README.

## Operational endpoints

| Endpoint | Response | Purpose |
|---|---|---|
| `GET /api/status` | `200 OK` `{"status": "OK"}` | Health check used by the Web UI status indicator and Android app |
| `GET /download/yolodesk.apk` | Android APK download | Installs/updates the Yolodesk Android app |

## Running as a service

The unit runs `/usr/local/bin/yolodesk`. Create the symlink from `yolodesk/`:

```sh
sudo ln -sf "$PWD/yolodesk.py" /usr/local/bin/yolodesk
```

Then enable the service:

```sh
systemctl --user link "$PWD/systemd/yolodesk.service"
systemctl --user enable --now yolodesk.service
journalctl --user -u yolodesk -f        # logs
systemctl --user restart yolodesk       # after pulling changes
```

Without `loginctl enable-linger $USER`, the service starts at login rather than at boot.

## Running in Docker

Follow the [quick start](../README.md#quick-start) in the main README.

The sample Compose file publishes the server on `127.0.0.1:8787` and stores
`rules.json`, `rule-hits.json`, `queue.json`, `history.jsonl`, `agent-usage.json`,
`usage-history.sqlite3` (the AI usage charts) and the VM's files in the
`yolodesk_data` volume (`/data`). Put it
behind a reverse proxy as described in [Connecting agents](#connecting-agents-aap).
When built from a release image, the APK is available at
`/download/yolodesk.apk` and is subject to the same reverse-proxy authentication
as the Web UI.

## VM volatile directories

The base image (`vm_builder.py`, `generate_volatile_fs_script()`) mounts these
as tmpfs. They start empty on every boot and their writes never reach
`system.qcow2`. Sizes are a share of VM RAM (`resources.ram_gb`), and tmpfs
uses memory only for what is actually stored:

| Path | Size | Notes |
| --- | --- | --- |
| `/tmp` | 50% | Stock Debian 13 already does this via `tmp.mount`; now explicit in fstab |
| `/var/tmp` | 25% | Nothing in build/provisioning relies on it surviving a reboot |
| `/var/cache/apt` | 25% | Downloaded `.deb`s and `pkgcache.bin` (~100 MB after `apt-get update`) |
| `/var/log` | 5% | Ordered before `cloud-init-local.service`; `/etc/tmpfiles.d/yolodesk-volatile.conf` recreates `/var/log/apt` and `/var/cache/apt/archives/partial` |

journald uses `Storage=volatile` (`/etc/systemd/journald.conf.d/yolodesk-volatile.conf`),
so the journal lives in `/run/log/journal`. Logs do not survive a VM reboot.

These stay on disk on purpose: `/var/lib/cloud` (cloud-init per-instance state),
`/etc/machine-id`, SSH host keys, `/var/lib/apt/lists`, `/var/lib/dpkg`,
`/var/lib/docker` and the rest of `/var/cache`. `/var/cache/debconf` holds the
debconf answer database, so only `/var/cache/apt` is volatile.
`/var/lib/apt/lists` is already emptied when the base image is built.

Base image builds are unaffected because the build VM never reboots. At VM
boot, only missing `[boot.apt_packages]` are downloaded, and the defaults fit
easily. Installing more than ~25% of RAM in packages at once would fail. If
that happens, raise `ram_gb`. A scratch disk recreated on every start was
considered for `/var/cache` but not implemented, because tmpfs is enough for
the usual flow.

Existing VMs pick this up only after a base rebuild followed by **Reset
system**. `BASE_LAYOUT_VERSION` is part of the base hash, so the rebuild
publishes a new `base-<hash>.qcow2` and does not overwrite the file that
current overlays point at.

## Tests

Run from this directory:

```sh
python3 -m unittest discover -s tests -v
```

Tests often run in a VM whose own Yolodesk Agent is in use. They must not touch it:
replace its socket, tmux server, CLIs, model servers and files under the home
directory with mocks or temporary paths.

`tests/test_ui.py` clicks through the web UI in a mobile-sized Chromium or Chrome,
against a server inside the test process. It is skipped when neither browser is
installed, except in CI (`CI` is set), where that is an error. If a test fails, the
error names a directory with a screenshot and the page.

`tests/test_qemu_onboarding.py` is skipped by default. It goes through the
first-use setup in a mobile-sized Chromium and boots a real VM, with Yolodesk in a
throwaway container. It also starts, reopens and deletes a session of the
`nope` preset. A script in the VM stands in for the GitHub CLI, so no account
is used. It needs Docker, `/dev/kvm`, Chromium or Chrome, and internet access (it
downloads the published base image, once per test):

```sh
YOLODESK_RUN_QEMU_TESTS=1 python3 -m unittest discover -s tests -p test_qemu_onboarding.py -v
```

If it fails, the error names a directory with a screenshot and the logs.
