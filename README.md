# Yolodesk

Yolodesk is a self-hosted workspace for AI coding agents. It runs them in an
isolated VM, lets you start and steer their sessions from a browser or phone,
and checks their tool calls against your rules, asking you when no rule
matches.

## What it does

- **Managed VM.** Yolodesk builds and runs a Debian 13 VM with QEMU/KVM, with
  Docker, Node.js, uv, Chromium and the coding agents you choose. Guided setup
  covers memory, agents, the GitHub login and your first project. Resetting the
  system disk keeps the home directory, which is on a separate data disk.
  **Reset all data** in the VM tab deletes the VM and everything else Yolodesk
  has saved, and starts the setup again.
- **Projects.** A project groups GitHub repositories, which Yolodesk clones into
  `~/git/<owner>/<repo>` in the VM. The Projects tab shows how many commits each
  clone is ahead of GitHub, pulls, and pushes to the default branch once you have
  seen the commits. Clones must be on their default branch.
- **Sessions.** Start, watch, type into, close and reopen agent sessions. They
  run in tmux, so they don't depend on an open browser tab.
- **Approvals.** Agent hooks send tool calls to Yolodesk over AAP (Agent
  Approval Protocol). Saved rules for commands, paths, domains and tools decide
  the routine ones; the rest wait for you. Longer inline Python scripts get
  an AI review, which decides the clear cases.
- **AI usage.** See how much of each provider's limits you have used, and how
  fast.
- **Android app.** The same UI, plus notifications for waiting approvals.

New sessions offer these presets, depending on what is installed and signed in:

| Preset | Runs |
|---|---|
| `claude-code` | Claude Code |
| `codex` | Codex |
| `copilot` | GitHub Copilot CLI |
| `gemini`, `agy-claude` | Antigravity with a Gemini or Claude model |
| `maple` | Pi with a [local model](yolodesk/docs/maple.md) on the VM's CPU (needs at least 8 GB of VM memory) |
| `minicpm` | Pi with a [smarter but slower local model](yolodesk/docs/minicpm.md) (needs at least 16 GB of VM memory) |
| `nope` | Pi with a fake model that always refuses, for testing Yolodesk itself |

## Quick start

You need an x86-64 Linux host with Docker Compose and `/dev/kvm`. From the
repository root, build the Android app, which the server image includes, and
start the stack:

```sh
(cd yolodesk-apk && ./build.sh)
docker compose -f deploy/compose.yaml up -d --build
```

Open <http://127.0.0.1:8787> and follow the setup. The default VM gets 4 CPUs,
6 GB of RAM, and disks of up to 80 GB (system) and 120 GB (data). Change this in
the setup or later in the **VM** tab; disks can only be made bigger.

All state, including the VM disks and saved agent logins, is in the
`yolodesk_data` Docker volume.

## Remote access

**Do not expose port 8787 directly.** The Web UI has no login of its own, and
anyone who can open it can approve commands and use the VM's terminal. Put it
behind a reverse proxy that provides TLS and requires Basic Auth. The Android
app uses the same address and credentials.

The proxy must handle `/api/aap/*` separately: those requests carry a Bearer
token instead of Basic Auth. See the
[Caddy example](yolodesk/README.md#connecting-agents-aap).

## Agents outside the VM

The managed VM connects to Yolodesk by itself. To use agents on another machine:

1. Set `YOLODESK_AAP_BEARER_TOKEN` for the server and
   [install the approval hooks](yolodesk/README.md#connecting-agents-aap) with
   the same token.
2. Install [Yolodesk Agent](yolodesk-agent/README.md) there for sessions, AI
   usage and script reviews.

## How it fits together

```text
Browser / Android app ──▶ Yolodesk server ──▶ managed VM (QEMU/KVM)
                             ▲                 ├─ coding agents in tmux
                             │                 ├─ approval hooks
                             └─────────────────┴─ Yolodesk Agent
```

| Directory | Contents |
|---|---|
| [`yolodesk/`](yolodesk/README.md) | Server, Web UI and VM management |
| [`yolodesk-agent/`](yolodesk-agent/README.md) | Service that runs next to the coding agents |
| [`yolodesk-apk/`](yolodesk-apk/README.md) | Android app |
| [`deploy/`](deploy/compose.yaml) | Docker Compose example |

## Development

Run the server tests:

```sh
cd yolodesk
python3 -m unittest discover -s tests -v
```

The end-to-end setup test, which boots a real VM, is
[run separately](yolodesk/README.md#tests).

CI builds the server image with a debug APK. Pushes to `main` publish it to
GHCR as `main`, `latest` and `sha-<commit>`; `vX.Y.Z` tags publish a versioned
image. APKs from different CI builds may have different signing keys, so you
may have to uninstall the old app before installing a new one.
