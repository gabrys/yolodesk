# Yolodesk Agent

Yolodesk Agent runs next to your coding agents and connects them to the
[Yolodesk server](../yolodesk/README.md). It:

- reports agent sessions and starts, controls and closes them in tmux,
- measures AI usage with the provider CLIs,
- runs AI reviews of Python scripts,
- connects the `yscript` command, with which agents
  [submit scripts](../yolodesk/docs/yolodesk-shell.md#submitted-scripts), to
  Yolodesk.

The managed VM has it preinstalled. Install it yourself only to use agents on
another machine.

It does not approve tool calls. That needs separate
[approval hooks](../yolodesk/README.md#connecting-agents-aap).

## Supported agents

| Agent | Command | Sessions | AI usage | Script reviews |
|---|---|---|---|---|
| Claude Code | `claude` | yes | yes | yes |
| Codex | `codex` | yes | yes | no |
| Antigravity | `agy` | yes | yes | yes |
| GitHub Copilot CLI | `copilot` | yes | yes | fallback |
| Pi with [MiniCPM5](../yolodesk/docs/minicpm.md) | `pi` | yes | no limits | no |
| Pi with [OpenRouter](../yolodesk/docs/openrouter.md) | `pi` | yes | yes | paid fallback |

## Install

You need Linux with systemd, Python 3.11 or newer, tmux, and the agent CLIs
installed and signed in for the user who will run the service. From this
directory:

```sh
install -d -m 700 ~/.config/yolodesk-agent
install -d ~/.local/bin ~/.local/share/yolodesk-agent ~/.config/systemd/user
install -m 644 ai_usage.py copilot_aap_hook.py pi_review_extension.js pi_yolodesk_extension.js yolodesk_agent.py local_sessions.py parent_transcript.py review_python.py yscript.py ~/.local/share/yolodesk-agent/
install -m 644 yolodesk-agent.service ~/.config/systemd/user/
install -m 755 yscript.py ~/.local/bin/yscript
```

`yscript` must be on the coding agents' `PATH`. It talks to the agent through
`~/.local/state/yolodesk-agent/yscript.sock` and holds no credentials itself.

Create `~/.config/yolodesk-agent/agent.env` with mode `0600`:

```ini
YOLODESK_URL=https://yolodesk.example.com
YOLODESK_USER=usage-agent
YOLODESK_PASSWORD=replace-with-the-proxy-basic-auth-password
```

The username and password are for the reverse proxy's Basic Auth. The URL must
use HTTPS, except on loopback, where you can also leave out the credentials.
Set `YOLODESK_HOSTNAME` to show a name other than the machine's hostname. The
proxy must allow requests to `/api/agent/v1/*` to stay open for 25 seconds.

Start the service and check its log:

```sh
systemctl --user daemon-reload
systemctl --user enable --now yolodesk-agent
journalctl --user -u yolodesk-agent -f
```

The service looks for CLIs in `~/.local/bin`, `/usr/local/bin`, `/usr/bin` and
`/bin`. If yours are elsewhere, override `PATH` with
`systemctl --user edit yolodesk-agent`.

To upgrade, update the server, repeat the three `install -m` commands, then
run `systemctl --user daemon-reload` and
`systemctl --user restart yolodesk-agent`.

## Sessions

Yolodesk starts sessions in `tmux -L persistent`, session `main`. To attach to
it from a terminal:

```sh
tmux -L persistent attach -t main
```

Sessions you start in that tmux session yourself also show up as active. Start
Codex there with `codex --no-daemon`, or the agent cannot match it to its pane.
Sessions outside it can appear only as closed, and cannot be reopened while
they are still running.

- **Starting.** CLIs start in the home directory and get the project's
  repositories, as directories, in the first prompt.
- **Workspaces.** Each session started from Yolodesk has its own directory,
  `~/yolo/<session ID>`, with its metadata in `ysession.json`. The
  first prompt points the session to `~/yolo/AGENTS.md`, which tells it to change code only in git worktrees there, and to use the shared checkouts,
  such as `~/git/<owner>/<repo>`, for reading and for integrating finished work when you
  ask. It also asks for simple commands instead of complex Bash scripts, which AAP
  denies. This is an instruction, not a sandbox. Do not edit
  `AGENTS.md` or `README.md` in `~/yolo`: they are read-only, and the agent resets
  them whenever it starts a new session. Deleting a session removes its metadata and attachments, but
  not its worktrees; use `git worktree remove`.
- **Attachments.** Each session shares `~/yolo/<session ID>/attachments` with you.
  - *From you.* The paperclip button of a message uploads a file of up to 10 MB to Yolodesk and
    lists it under the prompt, where you can remove it again. Images are scaled down to 2000 px and
    lose their EXIF data. The message ends with an `Attachments:` list of its files, as
    `[file](<ID>)` or `[image](<ID>)`, which counts towards its length limit. Before passing the message on, the agent downloads the file to
    the attachments and replaces the ID with the path, which the coding agent opens like any other
    file. It keeps its name, with spaces and special characters replaced. If that fails, the
    message is not sent. Yolodesk keeps its copy for 7 days, so that the message can be sent
    again.
  - *From the agent.* Any file a coding agent saves there shows up under the paperclip button in
    the bar of the open session, as a list or a gallery with thumbnails. You can also click `attachments/<name>` in its terminal. Images
    (PNG, JPEG, GIF, WebP, SVG) and UTF-8 text open in Yolodesk; other files, HTML included, can
    only be downloaded, which the Android app does not support. `~/yolo/AGENTS.md` tells agents
    about it.
  - The files stay on the agent's machine and can be opened only while the agent runs. The 100
    newest are listed; subdirectories, hidden files and symbolic links are not. Deleting a session
    deletes its attachments.
- **Preview.** While a preview is open, the agent resizes the tmux window to
  100×300. It restores the previous sizing 15 seconds after the last request. While the
  session's terminal is open, the window keeps the terminal's size instead.
- **Closing.** Closing a session ends the CLI and discards unsent text. The
  conversation can be reopened.
- **Terminal.** For sessions in the Yolodesk VM, *Terminal* in the menu of an open session
  attaches to its tmux window, with full keyboard input. Like the terminal in the VM tab, it
  goes through Yolodesk over SSH. Sessions of agents elsewhere have only the preview.

Reports are sent every 15 seconds and include session titles and directory
paths.

## AI usage

The agent reads limits through the provider CLIs. A slow CLI does not hold up
session reports. Yolodesk shows an error for a provider that has had no
successful measurement for 12 minutes.

Every 30 minutes the agent also sends a one-line prompt to Claude Code (Haiku),
and to Antigravity when one of its limit windows has not started yet. This
starts the time window of the limit and uses a small part of it.

Once an hour the agent asks Antigravity, over ACP (Agent Client Protocol), which models
the account can use. Yolodesk then does not offer sessions with other models or pick them as
reviewers. This uses no quota.

## Script reviews

Yolodesk picks a reviewer based on which agent wrote the script and how much of
each limit is left. Antigravity (Claude or Gemini), Claude Code and Codex
are the usual reviewers, with Copilot in reserve. If Pi has an OpenRouter key, GPT,
Claude and Kimi can review through it too, but as they are
[billed per review](../yolodesk/docs/openrouter.md#ai-review), subscriptions
with room to spare go first. The agent runs one review at a time.

The script goes to the reviewer's cloud provider, even if a local model wrote
it. The reviewer also rates its confidence as high or low. Yolodesk applies a
rejection, or an acceptance with high confidence, at once; the rest waits for you or the countdown.
The request card and the Log show the verdict and the confidence.

## Test the connection

With the variables from `agent.env` set, this collects and sends one report:

```sh
python3 yolodesk_agent.py --once
```
