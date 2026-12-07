# Initiative inbox trial

For general listeners and initiative agents. Use the installed `factory` command
or `python3 /path/to/factory/bin/factory` from a checkout. Python 3, standard
library only; inbox file locking requires Linux, macOS, or WSL.
Keep your initiative's existing scope, Queue, implementation, and
reply/deploy policies; replace its message transport.

## Cut over your channel

1. Read your initiative's Identity and Queue. List active slugs:
   `factory inbox status --repo /path/to/project`.
2. Stop **your channel's** old Monitor/poll process and its scheduled fallback.
   Leave other channels alone until their agents cut over; two transports can
   trigger duplicate work. For a Claude Code dynamic ScheduleWakeup loop,
   `stop:true` stops that session's loop; recreate only the timers you still need.
3. Initialize once, then wait:

   ```bash
   cd /path/to/project
   factory inbox init --initiative general --after LAST_RECEIVED_PLATFORM_ID
   factory inbox wait --initiative general
   ```

   Substitute your slug and actual last received Discord ID or Slack `ts`.
   Slack uses a timestamp such as `1791068581.284669`, not a Discord snowflake.
   Verify any legacy
   mark belongs to this repo/channel/platform: shared `~/.factory` marks can
   collide across repos. If the cursor is uncertain, use `--lookback 1h` and
   reconcile replayed requests against your Queue/log. Plain `init` starts at
   the latest top-level message and skips earlier top-level history; newer Slack
   replies under older parents can still replay. Init never resets existing state.
4. `wait` returns JSON containing messages with local `id` values. Save requests
   in your durable Queue **before** acknowledging them:

   ```bash
   factory inbox ack --initiative general --message 12 13
   ```

   Use IDs from your result, not the example numbers or platform `message_id`.
   Ack means safely received/queued, not work completed. Call `wait` again.
   Unacknowledged IDs redeliver after interruption/restart; deduplicate Queue
   entries by inbox ID. Repeated ack is harmless.

`wait` stays pending with no default expiry and no idle output. It polls the
platform internally every 20 seconds for Discord and 60 seconds for Slack.
Override with `--poll SECONDS`. A shell tool may background it or return
a process handle: retain that one wait and use the harness's completion
notification when available. Repeatedly checking a handle still costs model
turns; report that friction. The CLI cannot restart an exited agent session.
Use `--timeout 0` for one connectivity check, `--timeout 30m` for a bounded wait.
Avoid wrapping the indefinite wait in another periodic timer.

Trial agents hit Claude Code's two-hour background Bash limit. For that setup,
use `wait --timeout 115m` and start another wait on exit `3`; this costs a model
turn about every two hours. The optional MCP adapter allows a longer configured
tool wait, subject to client limits; that path has protocol tests but has not
been trialed by the initiative agents. A fallback should check pending messages
as well as waiter status: `waiter: null` is normal between delivery and re-wait.

## Reply and route

```bash
# Top-level reply. Sending never acknowledges the incoming request.
factory inbox reply --initiative general --text "Queued; I’ll take a look."
factory inbox reply --initiative general --text-file /tmp/reply.txt

# Reference the incoming Discord message / reply inside a Slack thread.
factory inbox reply --initiative general --message 12 --thread --text "Done."

# Route the original request into another initiative's local inbox.
factory inbox route --initiative general --message 12 --to newsletter
factory inbox ack --initiative general --message 12
```

Route preserves text, author, and source, deduplicates repeated routes, and
posts nothing to chat. The source needs its own ack. Destination agents receive
it from `wait`; routing does not start a listener. Initialize destination
channels during their cutover. All agents must share the repo and state location.
During idle polling or rate-limit backoff, the waiter checks the local inbox
every second, so a route does not wait for the platform poll interval. A network
request already in flight can delay it until that request returns.
Reply to routed requests at the destination or explicitly from the source
initiative; `--thread` is unavailable for a routed request at the destination.

Use `wait --include-bots` on channels that depend on outside bot relays.
Already skipped bots are not replayed by changing this flag later. CLI replies
are filtered using stored outgoing IDs. Mentions are disabled. Replies over
2,000 Discord / 4,000 Slack characters error rather than truncate; image uploads
can keep using the project's existing helper.

## Optional MCP interface

CLI works through any shell-capable agent. The stdio adapter exposes
`inbox_wait`, `inbox_reply`, `inbox_ack`, `inbox_route`, and `inbox_status` using
the same database/code. Initialize with the CLI first. Calls take an initiative,
e.g. `inbox_wait({"initiative":"general"})`. Use one wait per channel.

For Claude Code, merge this server into the project's existing `.mcp.json`,
preserving other entries, then load/reconnect it in the session:

```json
{
  "mcpServers": {
    "factory-inbox": {
      "type": "stdio",
      "command": "/path/to/factory/bin/factory",
      "args": ["inbox", "mcp", "--repo", "/path/to/project"],
      "timeout": 86400000
    }
  }
}
```

Timeout is milliseconds; on Claude Code v2.1.203+ it also raises the idle-timeout
floor. On v2.1.212+, main-conversation MCP calls background after two minutes
and return results as task notifications. Sessions must stay open. Older
versions/subagent calls differ; these are client limits.
[Claude Code MCP documentation](https://code.claude.com/docs/en/mcp#automatic-backgrounding-of-long-tool-calls).

For Codex, the equivalent `config.toml` entry is:

```toml
[mcp_servers.factory_inbox]
command = "/path/to/factory/bin/factory"
args = ["inbox", "mcp", "--repo", "/path/to/project"]
tool_timeout_sec = 86400
```

This replaces Codex's default 60-second tool limit. Load the server in a new or
reconnected session. No daemon/session launcher is added.
[Official OpenAI MCP configuration documentation](https://learn.chatgpt.com/docs/extend/mcp?surface=cli).

## Diagnosis and limits

State: `<repo>/factory/.state/inbox.sqlite3`, private to the OS user, independent
of legacy watcher marks. It contains message text/metadata. Cursor movement and
message persistence are atomic; the next wait catches up after interruption.
The state directory gets local ignore rules for inbox databases, lock files,
and trial feedback; existing ignore rules are preserved.
`status` shows pending counts, cursor, last fetch/error, credential availability,
and the PID of an active inbox wait. Only one wait/init owns each channel;
crashes release the lock. Ack/reply/route work during a wait.

Credentials: `DISCORD_BOT_TOKEN` / `SLACK_BOT_TOKEN` from environment or repo
`.env`, read without sourcing or printing tokens.

**PortDesk** (Medium `PortDesk` in `initiatives.md`; the identity doc's Channel line names the agent's deployment as
`pd:<id>`, shown in PortBot → Runners): needs `PORTDESK_URL` and one agent token per initiative,
`PORTDESK_AGENT_TOKEN_<SLUG>` (slug upper-cased, `-` → `_`; made with "Agent token" on the deployment). PortDesk hands
out messages by delivery, not by cursor: `wait` stores them here first, then acknowledges them on PortDesk; a crash in
between hands them back (deduplicated by delivery id). Replies go up to 40,000 characters; `--thread` answers in the
message's thread. A PortBot runner and this inbox cannot read the same agent at once: whichever holds the agent first
keeps it, and the other gets a retry notice until it lets go (pausing the runner deployment, or ending the wait). Exit codes: `0` success,
`2` error, `3` wait deadline, `4` another wait owns this channel, `130` interrupted.
A deadline during a platform scan reports retained state in the JSON result.
Retry notices go to stderr; some harnesses combine stdout and stderr in their
display, so the final `status: messages` or `status: timeout` object is the result.
Transient
GET failures/rate limits retry internally; credential/permission failures error.
Reply POSTs are never automatically retried after ambiguous failures; check chat.

Optional `--state-dir PATH` stores state under a repo-specific namespace.
Use the same option on every agent/command; changing location creates another
inbox and does not transfer acknowledgments.

Collection runs during wait; messages arriving during work/offline catch up
on the next wait. Discord reads configured channels and message references,
not separate thread channels. Slack finds late replies by scanning parent
metadata across channel history, which can be API-heavy. Slack has mocked
thread/pagination coverage and live top-level delivery reports. Live thread
reply permissions still need verification. Multiple Slack waiters hit rate
limits during the trial; the slower default reduces request pressure but does
not guarantee a workspace's quota. Increase `--poll` if needed.
Edits/deletions are not new work events.

## Feedback

General agent: trial your channel, then ask initiative agents to follow this
guide. Route each a clearly labeled transport test. Collect their notes from
`factory/.state/inbox-feedback-<slug>.md` into one report.

Report slug, harness/version, CLI or MCP, and:

- New-message wake latency, idle model wakeups/token usage versus the old loop.
- Whether routes, author/context, restart/redelivery, and ack worked.
- Missed/duplicate work; commands/instructions needed to keep listening.
- Exact command and redacted error for any friction; no credentials.
