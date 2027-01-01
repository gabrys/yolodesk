# Shell commands in yolodesk

The approval parser supports a deliberately limited shell syntax. It never
evaluates commands or expands variables. The original command is preserved for
execution; parsed parts are used only for review and rule matching.

Supported syntax:

- Simple commands, single/double quotes, and escaped characters.
- Chains separated by `&&`, `||`, `;`, or newlines.
- Pipelines with `|`. Each command needs approval before the whole call proceeds.
- `xargs` with recognized options and an explicit command. The `xargs` wrapper
  and the invoked command need separate approval; Yolodesk does not inspect or
  expand the input data. Unknown `xargs` options remain part of one command.
  `xargs` commands that invoke a shell, inline Python, `env`, `timeout`, or
  nested `xargs` are rejected rather than unpacked.
- Command-local assignments such as `CI=1 cmd` or `env CI=1 cmd`. Each
  assignment is approved separately from the command: `A=1 B=2 make` has the
  parts `A=1`, `B=2` and `make`. An approved assignment may precede any approved
  command. Rules can cover one value (`CI=1`) or all values (`CI=*`).
- Nested shells: `bash`, `sh` or `zsh` (also by full path) with `-c` or `-lc`.
  The script goes through this same parser, so unsupported syntax inside it is
  rejected too. The wrapper (`bash -c`) and each command in the script are
  approved separately, as are assignments before the shell. Arguments after the script are rejected. Other option spellings
  (such as `bash -ec` or `bash -l -c`) are not unpacked and stay one command.
- `2>&1`, `1>&2`, and output redirections to `/dev/null`. These remain visible
  in the original command but are ignored when matching command prefixes.
- `<(yscript get ID)`, which runs a [submitted script](#submitted-scripts). It is
  the only supported process substitution.
- Inline `python3 -c '…'` scripts. Scripts with more than 3 lines or more than 200 characters are reviewed
  automatically and have a single Accept button for one-time approval. They appear
  in the UI when review finishes or 45 seconds after receipt, whichever comes first. Accepting
  them never creates a rule or approves another request for the same script.
  They are rejected when variables are set before `python3` or arguments follow
  the script. `-I` is optional; without it, Python also imports modules from the
  current directory, which the review does not see. Shorter scripts are ordinary commands and use the usual approval rules.

## Submitted scripts

A Python script in `/tmp`, `/var/tmp` or `/dev/shm` does not run directly,
because it could change between the approval and the run. The agent submits it
instead:

```sh
yscript review /tmp/script.py              # ACCEPTED, REJECTED: reason, or PENDING
yscript appeal ID "REASON"                 # ask you to accept a rejected script
python3 -I <(yscript get ID)               # run an accepted script
python3 -I <(yscript get ID) --flag value  # needs its own approval
```

- Yolodesk stores the accepted code under a random 6-character ID, which stands
  for that code only. `yscript get` returns the stored code and only if it was
  accepted, so later changes to the file have no effect.
- `yscript review` queues the script for an AI review, like long inline Python. A
  rejection, or an acceptance with high confidence, applies at once; the rest waits for
  you, and if nobody responds, the countdown accepts it. Rules never decide it. After PENDING, the same command keeps
  waiting for the same decision.
- Until then, the submission has a review ID of 8 characters. `yscript get` does not take
  it, so a valid ID there always means accepted code.
- When the AI review rejects a script, the agent gets a ready
  `yscript appeal` command with the review ID. Yolodesk still has the code, so the agent
  only says why it is safe or needed. The appeal goes straight to you, without another AI
  review, and the countdown accepts it too. This also works for long inline Python, which then runs
  with `yscript get`. Your own decisions are final and cannot be appealed.
- Acceptance lasts 12 hours or until Yolodesk restarts, which also drops scripts
  still waiting for a decision. The **Rules** tab lists
  accepted scripts, where you can also revoke them.
- Acceptance covers the code. Running it is an ordinary command, decided by the
  command rules below and without an AI review; its card links to the script in
  **Rules**.
- The script runs from a pipe: `__file__` does not point to the original file,
  and because of `-I` modules next to it cannot be imported. It needs bash or
  zsh; `sh` has no process substitution.
- The review covers only the submitted code, not the project files it imports or
  runs. Deny rules for commands do not apply inside the script.

In command rules, the token `<yscript>` stands for `<(yscript get ID)`. No `*`
matches it, whatever the rule's action, so only rules that name it apply. The
bundled rule `python3 -I <yscript>` allows runs without arguments;
`python3 -I <yscript> --verbose` would also allow that one argument, for every
accepted script. A rule never replaces the acceptance of the script itself.

Two more tokens stand for directories, in command and path rules:

- `<workdir>` is the directory of the session that sent the request, `~/yolo/<session ID>`,
  where it keeps its worktrees;
- `<gitdir>` is the clone in `~/git` of any repository configured for the session's project.

So `git -C <workdir>/* commit *` lets every session commit, but only in its own directory.
Request cards offer the tokens in place of these paths. In the arguments of a command, a path below the session directory is offered as
`<workdir>/*`, so that a rule for `git -C <workdir>/my-worktree commit` also covers other
worktrees. Free-form suggests the same; type the path there to name it exactly. A rule with a token matches nothing when the directory
is not known, as in sessions without a workspace. The project comes from the session's metadata file, which
agents can edit, so an agent could switch `<gitdir>` to the repositories of another
project; `<workdir>` cannot be changed this way. As in other
rules, paths are compared as text and symbolic links are not resolved. In allow and ask-allow rules, a
path with `*`, such as `<workdir>/*`, does not match paths with `..`, which could lead out of
the directory; deny and ask-deny rules do match them.

Two tokens, in command rules only, stand for any one path that file tools may use without asking:

- `<read-allowed-path>` is a path that the rules let file tools read;
- `<write-allowed-path>` is a path that the rules let file tools write.

So `tac <read-allowed-path>` allows `tac /tmp/x`, but not `tac /etc/shadow`, and follows later
changes to the path rules. All rules count as for a file tool call from the same session, including
whole-tool rules and limits to a project or session; a path that is denied or asks does not match.

- A token covers one argument. Repeat it for more: a `*` after it matches any arguments,
  including other paths. `**` matches exactly one argument, as in `cut -f ** <read-allowed-path>`.
- It must end the word; text before it is literal, as in `--output=<write-allowed-path>`.
- A relative path counts from the directory the command runs in, also after `cd`. If that is not
  certain, all possible directories must fit. Without a known directory, and after `env` with
  options (such as `env -C`), relative paths do not match. Words that start with `-` never do.
- Programs may read a path in their own way: `git -C /repo worktree add x` does not count `x` from
  the working directory. Do not use the tokens for such arguments.
- In path rules these tokens match nothing.

`<num>` stands for a whole number without a sign: `5`, but not `-5`, `5M` or `1.5`.
It may be a part of a word and repeat, as in `head -<num>`, `tail -n +<num> <read-allowed-path>` or
`sed -n <num>,<num>p <read-allowed-path>`. Request cards offer `<num>` in place of arguments that
are whole numbers, so a rule made from `kill 1234` covers every process. To
allow just one number, type it in Free-form.

Direct calls (`python3 /tmp/x.py`), shell scripts in these directories and code
piped into Python or a shell are rejected with a hint, ahead of all rules. This
detection is a convenience: a call it misses goes through the ordinary rules.
Files in temporary directories run by other interpreters, such as `node`, are
accepted once at a time instead of for 12 hours.

## Working directory

Commands may run in a home directory itself (not in its subdirectories) and in any
directory that a path rule lets file tools read. Elsewhere Yolodesk asks, even if a rule
allows the command, and the countdown denies the call with a hint. To allow another
directory, add a path rule for it.

- `cd` may run anywhere, so `cd /allowed && make` works from any directory. Yolodesk
  follows `cd` within a command; if it is not certain which directory a part runs in, all
  possible ones must be allowed.
- Deny rules, ask-deny rules and a 12h accept of the exact call come before this check.
- Only the directory is checked, not the paths in arguments: `cat /etc/hosts` needs only
  a rule for `cat`. `env -C` and `git -C` do not change which directory is checked.
- Requests without a working directory are not checked.

## Built-in rules and rejected syntax

Two built-in rules reject `curl` and `wget` calls that put an option before the
URL. They cannot be overridden by saved rules, and also apply to calls with
command-local assignments (`CI=1 curl -s …`) or a path (`/usr/bin/curl -s …`).

File redirections such as `> output.txt`, `>> output.txt`, and `< input.txt`
are rejected with guidance to use file operations checked by path-based rules.

Other syntax is rejected before approval rules are consulted: loops,
conditionals, functions, grouping, background execution, command/process
substitution, variable/arithmetic expansion, globbing, brace/tilde expansion,
standalone assignments, heredocs (`<<EOF`, `<<END`, `<<-EOF`), here-strings,
comments, and escaped newlines. Invalid syntax is also rejected.

The response to unsupported syntax is:

> This command contains unsupported shell constructs. To change files, use your
> file-editing tool (e.g. Edit or apply_patch), not a script. Otherwise rewrite
> it as a single python3 -c '…' command, or run several commands separately if
> that makes sense for the task.

Operators and the full original command remain available in the approval UI.
Approvals never turn the parts into independent executions or change the shell's
execution order and success conditions.
