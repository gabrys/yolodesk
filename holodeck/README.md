# Yolodesk

An **approval gate for AI coding agents**, originally named Holodeck, speaking
AAP (Agent Approval Protocol). Claude Code, Codex and Antigravity call a
PreToolUse hook from an
AAP adapter (e.g. `aap hook claude-code`) before every tool call. The adapter
asks the Holodeck server, which allows or denies the call, or holds it until
you click Approve/Deny in the Web UI (or on your phone).

```
 agent ──PreToolUse──▶ aap adapter ──HTTP(S) /api/aap/v1──▶ holodeck.py serve ──▶ Web UI / phone
   ▲                                                          │  rules.json
   └──────────────── allow / deny ◀───────────────────────────┘  AI review (via holodeck-agent)
```

## Features

- **Prefix rules.** Approve once and save a rule (e.g. `git status *`) so similar
  calls go through automatically. Rules are stored in `~/.config/holodeck/rules.json`
  (`/data/rules.json` in Docker).
- **A safe shell subset.** Commands are parsed but never evaluated. Chains,
  pipelines and `2>&1` are supported. Loops, substitutions, heredocs, file
  redirections and the like are rejected with a hint. Details are in
  [docs/holodeck-shell.md](docs/holodeck-shell.md).
- **Path and domain rules.** File tools (read/edit/write/apply_patch) match on
  paths. Web tools (WebFetch, Codex `webrun`) match on hosts taken from URLs and
  `site:` queries.
- **AI review of inline Python.** Holodeck queues longer `python3 -c '…'`
  scripts for the [Holodeck Agent](../holodeck-agent/README.md), which runs
  the selected reviewer CLI and reports its verdict.
- **History, AI usage, and Sessions** in the Web UI. Sessions shows up to 20
  local Codex, Claude Code, and Antigravity sessions reported by Holodeck Agent.

## Files

| Path | What it is |
|---|---|
| `holodeck.py` | AAP server and Web UI |
| `systemd/holodeck.service` | systemd user unit for the server |
| `Dockerfile` | Container image build (build from the repository root) |
| `../deploy/compose.yaml` | Published-image deployment example |
| `docs/holodeck-shell.md` | Which shell syntax is accepted, and why |
| `tests/` | unittest suite |

## Quick start

```sh
python3 holodeck.py serve              # http://127.0.0.1:8787
```

| Command | Options |
|---|---|
| `serve` | `--host` (127.0.0.1), `--port` (8787), `--rules` (`~/.config/holodeck/rules.json`) |

## Connecting agents (AAP)

Holodeck serves the AAP API under `/api/aap/v1`. Install the hooks with the
`aap` adapter, once per runtime, on the machine where the agents run. The base
URL is the AAP root, without `/v1`:

```sh
aap agent install claude-code --base-url https://holodeck.example.com/api/aap --instance-token <token>
aap agent install codex       --base-url https://holodeck.example.com/api/aap --instance-token <token>
aap agent discover            # show detected runtimes and installed hooks
aap agent eject claude-code   # remove the hook again
```

`aap` has no GitHub Copilot CLI runtime, so Holodeck ships its own
`preToolUse` hook, `holodeck-agent/copilot_aap_hook.py`, which calls the same
API with runtime `copilot`. Put the AAP root and token in
`~/.config/holodeck-agent/copilot-aap.json` (mode 0600) as
`{"base_url": "…/api/aap", "instance_token": "<token>"}` and register the
hook in `~/.copilot/hooks/holodeck-aap.json`:

```json
{"version": 1, "hooks": {"preToolUse": [{"type": "command", "matcher": ".*",
  "bash": "/usr/bin/python3 /path/to/copilot_aap_hook.py", "timeoutSec": 604860}]}}
```

Copilot runs a tool whose hook times out, so `timeoutSec` must outlast an
approval (a week). The hook denies on any error. Managed VMs set this up on
boot, and the Holodeck Agent starts Copilot sessions with `--allow-all` only
when the hook file is present, leaving the approvals to Holodeck as for Codex.
In a VM, Copilot has no login of its own: Holodeck passes it the GitHub CLI's
token after the gh login in the VM tab and on every VM start, so gh must be
signed in with an account that has Copilot. Failures are in the VM log.

Holodeck itself does no authentication: keep it on a loopback address and let
the reverse proxy guard every path. The adapter sends its token as
`Authorization: Bearer <token>`, so accept that bearer token on `/api/aap/*`
and require Basic Auth for everything else (Web UI, Android app, Holodeck
Agent on `/api/agent/v1/…`). With Caddy:

```caddyfile
holodeck.example.com {
    handle /api/aap/* {
        @authorized header Authorization "Bearer {env.HOLODECK_AAP_TOKEN}"
        handle @authorized {
            reverse_proxy http://127.0.0.10:8787
        }
        respond 401
    }
    handle {
        basic_auth {
            <user> <bcrypt-hash>
        }
        reverse_proxy http://127.0.0.10:8787
    }
}
```

The adapter keeps its settings in `AAP_CONFIG_DIR` (default: the user config
directory plus `aap`).

## Holodeck Agent

Python reviews and the AI-usage page need the
[Holodeck Agent](../holodeck-agent/README.md): a user service on the machine
that runs the reviewer CLIs (`claude`, `codex`). It claims review jobs from
`/api/agent/v1/jobs`, runs `review_python.py` locally, reports the verdict, and
pushes usage snapshots. Without a running agent, such a script shows up in
the queue after 45 seconds without a verdict, and after 5 minutes its review
ends with "Review timed out waiting for the agent." You can still approve or
deny it by hand.

The agent logs in with the proxy's Basic Auth credentials (`HOLODECK_USER` /
`HOLODECK_PASSWORD` in its `agent.env`). Installation steps are in the agent's
README.

## Operational endpoints

| Endpoint | Response | Purpose |
|---|---|---|
| `GET /api/status` | `200 OK` `{"status": "OK"}` | Health check used by the Web UI status indicator and Android app |
| `GET /download/yolodesk.apk` | Android APK download | Installs/updates the Yolodesk Android app |

## Running as a service

When upgrading an existing aap-ui installation, stop and disable any
previously installed server and tunnel units before enabling
`holodeck.service`, and recreate local overrides under the new unit name.
Hooks that call `aap_ui.py hook` or `holodeck.py hook` no longer work; replace
them with the AAP adapter's hooks. Move `~/.config/aap-ui/rules.json` to
`~/.config/holodeck/rules.json` to keep your rules.

The unit runs `/usr/local/bin/holodeck`. Create the symlink from `holodeck/`:

```sh
sudo ln -sf "$PWD/holodeck.py" /usr/local/bin/holodeck
```

Then enable the service:

```sh
systemctl --user link "$PWD/systemd/holodeck.service"
systemctl --user enable --now holodeck.service
journalctl --user -u holodeck -f        # logs
systemctl --user restart holodeck       # after pulling changes
```

Without `loginctl enable-linger $USER`, the service starts at login rather than at boot.

## Running in Docker

```sh
docker volume create holodeck_data
docker compose up -d --build
```

The container listens on `127.0.0.10:8787` and stores `rules.json`, `queue.json`,
`history.jsonl`, `agent-usage.json` and `usage-history.sqlite3` (the AI usage
charts) in the external `holodeck_data` volume (`/data`). Put it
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
| `/var/log` | 5% | Ordered before `cloud-init-local.service`; `/etc/tmpfiles.d/holodeck-volatile.conf` recreates `/var/log/apt` and `/var/cache/apt/archives/partial` |

journald uses `Storage=volatile` (`/etc/systemd/journald.conf.d/holodeck-volatile.conf`),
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
