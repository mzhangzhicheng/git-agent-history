# Handoffs between specific sessions

Use `session-handoff` when two or more named conversations should share a task. Each
note has a single recipient. The agent runs the commands in its own session when
asked. Mail is persistent and reading it does not execute commands or launch an agent.

## Install and register

Installing this revision of git-agent-history also installs `session-handoff`.
Both commands run directly from a checkout with Python 3.9 or later. A typical
per-user installation on macOS or Linux is:

```sh
git clone https://github.com/mzhangzhicheng/git-agent-history.git "$HOME/.local/share/git-agent-history-tools"
cd "$HOME/.local/share/git-agent-history-tools"
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/bin/session-handoff" "$HOME/.local/bin/session-handoff"
export PATH="$HOME/.local/bin:$PATH"
```

Use the requested revision when deploying a pinned build. If a checkout or command
already exists, check where it points and reuse a compatible installation. Keep the
checkout on disk. On Windows, run the launchers with Python or use the installed commands.

**Existing archive.** Use its state directory and its existing archive device ID.
Check `git-agent-history status` and the configured repository. For an existing
backup device, the original backup scope applies, including the conversations in
which you discuss a handoff. Each mailbox binds to a single archive identity.

**New device for messages only.** After authenticating with GitHub CLI, register a
fresh state directory against your existing private repository. Replace `OWNER/NAME`.
The new device publishes its device metadata and handoffs. Its agent list is empty.
The local checkout may still contain other devices' backups.

```sh
bin/git-agent-history init --repo OWNER/NAME --handoff-only
bin/git-agent-history autostart
bin/git-agent-history status
```

**Bind the mailbox.** Choose a unique alias on each machine. Example aliases below
are `personal-mac` and `dsw`. The archive device ID comes from the archive's
`status` output and is used with `--from-device`. The alias is used in session
addresses. Substitute the actual state directory if the service uses a custom one.

```sh
session-handoff setup personal-mac --history-state "${GIT_AGENT_HISTORY_HOME:-$HOME/.git-agent-history}"
```

Use `setup dsw` with the server's own state directory on the other end.
The mailbox lives in `~/.local/share/session-handoff` or `SESSION_HANDOFF_HOME`.
On a container, choose persistent storage for both the mailbox and archive state.
Keep the mailbox outside the Git worktree. Run `setup` once per device.
The aliases `company-mac`, `dsw` and `personal-mac` retain the original profile
restrictions. Other aliases accept any supported agent. The `company-mac` profile
uses SSH and cannot bind an archive. The `dsw` profile accepts Codex.

## Pair and send

Run `session-handoff address` inside each selected conversation. Codex and Claude
Code can supply native IDs through `CODEX_THREAD_ID`, `CODEX_SESSION_ID` and
`CLAUDE_CODE_SESSION_ID`. When unavailable, pass `--agent agy --session "$SID"`
before the subcommand, using the agent name and its actual full session ID.
Alternatively set `SESSION_HANDOFF_AGENT` and `SESSION_HANDOFF_SESSION` for that
one process. Conflicting bindings fail. Use the same ID when resuming a review.
The manual binding is also useful for agents that lack a transcript adapter.

In the sending session, substitute the address printed by the receiving session.
Save the generated task ID and share it with the selected recipient.

```sh
REVIEWER='personal-mac/claude-code/00000000-0000-4000-8000-000000000001'
TASK=$(session-handoff new --title "Review validation metrics" --with "$REVIEWER")
printf '%s\n' "$TASK"
session-handoff send "$TASK" --to "$REVIEWER" -m "Please compare run 7 with the baseline."
session-handoff vault-put "$TASK"
```

Repeat `--with` to include additional sessions on the two devices. Each invocation
of `vault-put` stages only this sender's outbound notes to the peer device. The
normal backup worker commits and pushes them on its next cycle. A successful
`vault-put` reports local staging. Check `git-agent-history status` for the push.
For a local task on one device, use `send` and `inbox` directly.

## Read and reply

Set `TASK` to the sender's full task ID and `WRITER` to its archive device ID.
After that device has synced, run these commands inside the receiving conversation:

```sh
git-agent-history pull
session-handoff vault-get "$TASK" --from-device "$WRITER"
session-handoff inbox "$TASK"
```

If using a sparse checkout, include the peer's `devices/$WRITER/session-mail/$TASK`
directory. Reply using the note's full `sender` address with `send`, then run
`vault-put`. The peer uses your archive device ID to retrieve your reply.
After handling a message, run `session-handoff ack "$TASK" "$MESSAGE_ID"`.
Re-importing a note preserves its local acknowledgement. `inbox "$TASK" --all`
also includes acknowledged notes. If a laptop sleeps, the worker resumes syncing
when it is online and the agent can read pending notes in the original session.

## SSH exchange

Use `setup <alias>` without an archive for an SSH-only mailbox. Create a task
with `new --via ssh` and send as above. From the initiating session, use the
existing SSH destination with the remote tool on its PATH:

```sh
set -o pipefail
session-handoff pack "$TASK" --for-device "$PEER_ALIAS" |
  ssh -T "$SSH_DESTINATION" "session-handoff exchange $TASK" |
  session-handoff merge "$TASK"
```

Here `TASK` is the 32-character lowercase hex ID returned by `new`.
The SSH service handles just that request and returns notes addressed to its
sender. Repeat the exchange to retrieve later replies. A task's transport and
membership are fixed at creation. Use separate tasks for separate transports.

## Scope

The mailbox filters accidental cross-session delivery. Anyone with access to
the same OS account or read access to the archive can read the underlying data.
The private archive holds immutable JSON under each writer's
`devices/<archive-device>/session-mail/<task-id>/`. Its version 2 envelope
binds each message to a task. The reader also accepts version 1 records.
Use matching versions of the SSH helper on both ends. Common credential patterns
in titles and notes are redacted. Only share content intended for the chosen
channel. Existing role-based handoffs use their own separate directory.
