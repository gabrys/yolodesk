# Yolodesk Agent

The agent runs on the machine and under the user account that runs the AI
provider CLIs. It requires Python 3 and the provider CLIs configured for
that user.
For AI usage, the agent uses `~/.codex/packages/app-server-daemon/current/bin/codex`
if it exists, and falls back to `codex` from `PATH`.
Copilot CLI usage is the plan's monthly quota, read with `account.getQuota`
from `copilot --headless`; this sends no prompt and uses no AI credits.

## Configure Yolodesk

Yolodesk does not authenticate the agent itself. Its reverse proxy must
require HTTP Basic Auth on `/api/agent/v1/…` (see the Yolodesk README) and
allow the job claim request to remain open for up to 25 seconds.

The server accepts one reporting source via `PUT /api/agent/v1/report` and
persists its measurements in `agent-usage.json` next to the rules file.

The server keeps the usage history behind the AI usage chart in
`usage-history.sqlite3` next to the rules file: one `usage_series` row per
provider, model group and window, built from the reports of all agents
(`window_reset` and `duration_s` identify each window), with the series as
`[[%, minutes since the window start], …]`. Values are rounded down to 2 %
and read as steps; only changes are stored, plus a final point for the
latest measurement. A dip of 1–2 % below the last stored value is ignored,
since reported % can jitter, and a measurement older than the last stored
one is skipped. The chart covers only the time some agent was reporting.
Windows that ended over 60 days ago are deleted.
The report also includes metadata for all identified active tmux sessions
and up to 10 of the most recently active local sessions without a pane,
across Codex, Claude Code, and Antigravity. The Sessions tab uses
`GET /api/ui/sessions`. The report contains directory paths and available
session titles.
For active sessions in the `main` session of `tmux -L persistent`, the
report can also include the window and pane indices. Claude Code uses its
live process registry and Antigravity uses its conversation presence lock.
Launch interactive Codex with `codex --no-daemon` so the TUI process holds
its own thread lock and the agent can match it to a pane by PID. The
Sessions tab sorts active sessions by last activity, with
recent sessions without an identified pane in a separate table.

Click an active session to open a preview of the visible tmux pane.
The preview URL identifies the runtime and conversation so reloading the
page reopens the same session while it has an active pane.
The browser refreshes the snapshot every three seconds using xterm.js to
render ANSI colors. While the preview requests frames, the agent keeps the
tmux window at 100 columns by 160 rows. A split pane uses its share of that
space. The snapshot contains the visible pane. If it has an unusually
large blank gap, the browser shortens it to fit the view and scrolls to the
bottom. Resizing the browser recalculates the gap at the same tmux size.
After 15 seconds without a frame request, the agent restores the
window's previous sizing mode. Update both the server and the agent to use
this feature.
Type in the field below the preview. Shift+Enter or Alt+Enter inserts a
line break. Enter sends the whole draft. The agent sends literal text with
Alt+Enter between lines and ordinary Enter after the last line, then
captures a new frame.
With focus in the preview, use **Shift+Escape** to send Escape and
**Shift+Arrow** to send an arrow key to tmux. Pressing Escape on its own
closes the preview.

**Close** sends SIGTERM to the CLI's foreground process group and waits
for it to leave the selected pane. Any unsent text in the prompt is
discarded; the conversation itself stays resumable. If the CLI stays open,
the session remains active.
**Closed** shows the most recent conversations without a tmux pane,
including sessions closed directly in the CLI.

In **Closed**, **Reopen** starts the saved conversation in a new
window in `tmux -L persistent` session `main`. If the same conversation is
already running in `main`, Yolodesk opens that pane. A conversation detected
running outside `main` cannot be reopened through Yolodesk.

**New session** starts Codex, Claude Code, or Antigravity in a directory
seen in Active or Closed sessions, or in a custom directory under `~` or
`/tmp` (choose **Other…** in the directory selector to type a path with
live subdirectory suggestions from the agent), with an optional initial prompt.
The prompt accepts Shift+Enter or Alt+Enter for line breaks and Enter to start.
The agent checks the directory, marks it as trusted in the selected CLI's
local configuration if needed, and launches the installed interactive CLI.
Yolodesk opens the preview when the next session report includes the pane.
Both actions require the matching server and agent versions.

Use **ttyd** in the preview to share the tmux window through a temporary
Cloudflare Quick Tunnel. The agent needs `uvx`, `ttyd`, and `cloudflared`
on the service's PATH. It runs `cf-share-tmux` with terminal input enabled
and a random URL path. Yolodesk opens the terminal in a separate browser
tab or window. Anyone with the full URL can type into the terminal with the agent
user's permissions. The share stops after ten minutes or when you share
another window.
The AI usage tab uses the existing `GET /api/ui/usage` endpoint. Each
provider's last successful measurement is displayed for up to 12 minutes,
inclusive. After that the provider card shows an error.

The same agent claims one Python review at a time through
`POST /api/agent/v1/jobs/claim` and submits the verdict through
`PUT /api/agent/v1/jobs/{job_id}/result`. Review jobs are saved with their
approval requests in `queue.json` and expire after five minutes. The agent
runs `agy` locally with the sandbox and strict tool permissions enabled
while continuing to report usage.
Reviews use Claude Sonnet 5.5 (Medium) or Gemini 4 Hydrogen (Low) on agy, or
Sonnet (low effort) through `claude -p`, selected using the requesting runtime
and usage: windows above 60% or a weekly window used ahead of its pace cost a
point. A model the agy plan does not list in `/usage` is never picked, so on
free Antigravity (Gemini 4 Hydrogen only, weekly limit only) reviews alternate
between Gemini Low and Claude Code, and move to Claude Code while the weekly
limit runs ahead of pace.
Copilot (`copilot -p`, model `auto`, no tools) is a reserve reviewer: it costs an
extra point and is only used while its quota is measured. Update the agent
before the server, as older agents reject this reviewer.
The verdict is advisory. Approval remains a separate action in Yolodesk.

## Install the agent

From this directory, on the CLI host:

```sh
install -d -m 700 ~/.config/yolodesk-agent
install -d ~/.local/share/yolodesk-agent ~/.config/systemd/user
install -m 644 ai_usage.py copilot_aap_hook.py pi_yolodesk_extension.js yolodesk_agent.py local_sessions.py review_python.py ~/.local/share/yolodesk-agent/
install -m 644 yolodesk-agent.service ~/.config/systemd/user/
```

Create the environment file on first install with permissions `0600` and keep
its contents on upgrades.
Set these values in `~/.config/yolodesk-agent/agent.env`:

```ini
YOLODESK_URL=https://yolodesk.example.com
YOLODESK_USER=usage-agent
YOLODESK_PASSWORD=replace-with-the-proxy-basic-auth-password
```

Use a username and password accepted by the reverse proxy's Basic Auth.

Start the user service and check its log:

```sh
systemctl --user daemon-reload
systemctl --user enable --now yolodesk-agent
journalctl --user -u yolodesk-agent -f
```

The service attempts to send every 15 seconds. Sessions are current in every
report; usage is the latest finished measurement, with its own time in
`usage_measured_at` (`null` before the first one), so a slow provider CLI does
not delay the sessions.
If a collection is still running, the previous snapshot is resent with its
original timestamp. Set the same environment variables and run
`python3 yolodesk_agent.py --once` to collect and send one snapshot. Loopback
HTTP also supports local testing without credentials.
