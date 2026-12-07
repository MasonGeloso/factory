"""A durable initiative inbox. Platform polling stays inside a pending wait call.

Python standard library only; no model, harness, scheduler, or shared legacy marks.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import fcntl
except ImportError:
    fcntl = None


class InboxError(Exception):
    def __init__(self, message, code=2, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class WaitExpired(Exception):
    pass


class LocalMessagesReady(Exception):
    pass


def pause(cancel, delay, ready=None):
    """Sleep without model turns; check a local inbox while the API is idle."""
    deadline = time.monotonic() + delay
    while not cancel.is_set():
        if ready is not None and ready():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        cancel.wait(min(1, remaining) if ready is not None else remaining)
    return False


def now():
    return datetime.now(timezone.utc).isoformat()


def emit(value, stream=sys.stdout):
    print(json.dumps(value, ensure_ascii=False, separators=(",", ":")), file=stream, flush=True)


def credential(name, repo):
    """Read only the requested secret; never source or export the repo's .env."""
    value = os.environ.get(name)
    if value:
        return value.strip().strip("\"'")
    path = repo / ".env"
    if path.exists():
        match = re.search(r"^\s*(?:export\s+)?" + re.escape(name) + r"\s*=\s*(.*?)\s*$",
                          path.read_text(), re.M)
        if match:
            value = match.group(1)
            if value[:1] in ("'", '"') and value.endswith(value[0]):
                return value[1:-1]
            return value.split(" #", 1)[0].strip()
    return ""


@dataclass(frozen=True)
class Channel:
    slug: str
    platform: str
    channel_id: str
    name: str

    @property
    def key(self):
        return f"{self.platform}:{self.channel_id}"

    @property
    def token_env(self):
        # PortDesk: one agent token per initiative, so each initiative posts as its own agent, never a shared bot.
        if self.platform == "portdesk":
            return "PORTDESK_AGENT_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", self.slug.upper())
        return "DISCORD_BOT_TOKEN" if self.platform == "discord" else "SLACK_BOT_TOKEN"

    def public(self):
        return {"platform": self.platform, "id": self.channel_id, "name": self.name}


def channels(repo):
    registry = repo / "factory/initiatives.md"
    if not registry.is_file():
        raise InboxError(f"No initiative registry at {registry}")
    found = {}
    for line in registry.read_text().splitlines():
        cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
        if len(cells) < 6 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", cells[0]):
            continue
        slug, platform = cells[0], cells[2].lower()
        if platform not in ("slack", "discord", "portdesk") or not cells[-1].lower().startswith("active"):
            continue
        identity = repo / f"factory/initiatives/{slug}.md"
        if not identity.is_file():
            raise InboxError(f"Missing identity document for {slug}: {identity}")
        # Read only the Identity section, not growing queues and historical logs.
        head = identity.read_text().split("## Channel capabilities", 1)[0]
        match = re.search(r"\*\*Channel:\*\*\s*(.+?)(?=\n- \*\*|\n##|\Z)", head, re.S)
        description = match.group(1) if match else cells[1]
        # A PortDesk channel is named by the agent's deployment: pd:<deployment id> (PortBot → Runners shows it).
        pattern = {"discord": r"\b(\d{17,20})\b", "portdesk": r"\bpd:(\d{1,9})\b"}.get(platform, r"\b([CG][A-Z0-9]{8,})\b")
        ids = re.findall(pattern, description)
        if not ids:
            raise InboxError(f"No {platform} channel ID in the Identity section for {slug}")
        name = re.search(r"#[\w-]+", description)
        found[slug] = Channel(slug, platform, ids[0], name.group(0) if name else slug)
    return found


def resolve(repo, slug):
    available = channels(repo)
    if slug not in available:
        raise InboxError(f"Unknown or inactive initiative {slug!r}; available: {', '.join(available)}")
    return available[slug]


def state_path(repo, state_dir=None):
    if state_dir:
        namespace = hashlib.sha256(str(repo).encode()).hexdigest()[:16]
        return Path(state_dir).expanduser().resolve() / namespace / "inbox.sqlite3"
    return repo / "factory/.state/inbox.sqlite3"


class Store:
    def __init__(self, path):
        if fcntl is None:
            raise InboxError("Initiative inbox requires POSIX file locking; use Linux, macOS, or WSL")
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Runtime chat history must not become an accidental Git addition.
        ignore_path = self.path.parent / ".gitignore"
        fd = os.open(ignore_path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            existing = handle.read()
            rules = ("inbox.sqlite3*", "inbox-*.lock", "inbox-feedback-*.md", "inbox-trial-report.md")
            missing = [rule for rule in rules if rule not in existing.splitlines()]
            if missing:
                handle.write(("\n" if existing and not existing.endswith("\n") else "") + "\n".join(missing) + "\n")
        # Create private from the first byte, even under a permissive umask.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS channels (
                source TEXT PRIMARY KEY, cursor TEXT NOT NULL,
                initialized_at TEXT NOT NULL, fetched_at TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
                payload TEXT NOT NULL, received_at TEXT NOT NULL, acked_at TEXT,
                UNIQUE(source, external_id)
            );
            CREATE INDEX IF NOT EXISTS pending ON messages(source, acked_at, id);
            CREATE TABLE IF NOT EXISTS outgoing (
                source TEXT NOT NULL, external_id TEXT NOT NULL,
                PRIMARY KEY(source, external_id)
            );
        """)

    def close(self):
        self.db.close()

    def channel(self, key):
        row = self.db.execute("SELECT * FROM channels WHERE source=?", (key,)).fetchone()
        return dict(row) if row else None

    def initialize(self, key, cursor):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO channels VALUES (?, ?, ?, NULL, NULL)",
                            (key, cursor, now()))

    def record(self, key, cursor, messages):
        # Message persistence and cursor movement succeed or roll back together.
        with self.db:
            for message in messages:
                if self.db.execute("SELECT 1 FROM outgoing WHERE source=? AND external_id=?",
                                   (key, message["message_id"])).fetchone():
                    continue
                self.db.execute("INSERT OR IGNORE INTO messages "
                                "(source, external_id, payload, received_at) VALUES (?, ?, ?, ?)",
                                (key, message["message_id"], json.dumps(message, ensure_ascii=False), now()))
            self.db.execute("UPDATE channels SET cursor=?, fetched_at=?, error=NULL WHERE source=?",
                            (cursor, now(), key))

    def pending(self, key, limit):
        rows = self.db.execute("SELECT id, payload FROM messages WHERE source=? AND acked_at IS NULL "
                               "ORDER BY id LIMIT ?", (key, limit)).fetchall()
        return [{**json.loads(row["payload"]), "id": row["id"]} for row in rows]

    def get(self, key, message_id):
        row = self.db.execute("SELECT id, payload FROM messages WHERE id=? AND source=?",
                              (message_id, key)).fetchone()
        if not row:
            raise InboxError(f"Message {message_id} is not in this initiative's inbox")
        return {**json.loads(row["payload"]), "id": row["id"]}

    def ack(self, key, ids):
        # Validate the whole batch first: a typo never partially acknowledges work.
        for message_id in ids:
            self.get(key, message_id)
        with self.db:
            self.db.executemany("UPDATE messages SET acked_at=COALESCE(acked_at, ?) WHERE source=? AND id=?",
                                [(now(), key, message_id) for message_id in ids])

    def count(self, key):
        return self.db.execute("SELECT count(*) FROM messages WHERE source=? AND acked_at IS NULL",
                               (key,)).fetchone()[0]

    def failure(self, key, error):
        with self.db:
            self.db.execute("UPDATE channels SET error=? WHERE source=?", (str(error), key))

    def sent(self, key, external_id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO outgoing VALUES (?, ?)", (key, external_id))

    @contextmanager
    def lock(self, key):
        path = self.path.parent / ("inbox-" + hashlib.sha256(key.encode()).hexdigest()[:16] + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise InboxError("Another inbox wait/init owns this channel; use status or stop that wait", code=4)
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"pid": os.getpid(), "started_at": now()}))
            handle.flush()
            try:
                yield
            finally:
                handle.seek(0)
                handle.truncate()
                fcntl.flock(handle, fcntl.LOCK_UN)


def waiter(path, key):
    lock_path = path.parent / ("inbox-" + hashlib.sha256(key.encode()).hexdigest()[:16] + ".lock")
    if fcntl is None or not lock_path.exists():
        return None
    with lock_path.open() as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                return json.load(handle)
            except ValueError:
                return {"pid": None, "started_at": None}
        else:
            fcntl.flock(handle, fcntl.LOCK_UN)
            return None


class API:
    def __init__(self, channel, token, timeout=20, base=None):
        self.channel = channel
        self.token = token
        self.timeout = timeout
        self.cancel = None
        self.deadline = None
        self.progress = None
        self.pending = None
        self.last_notice = 0
        self.skipped = []
        self.to_ack = set()
        self.base = {"discord": "https://discord.com/api/v10", "slack": "https://slack.com/api"}.get(channel.platform) or (base or "") + "/api"

    def request(self, path, params=None, body=None):
        # Retry the same GET page, rather than restarting a large paginated scan.
        # Never automatically retry a POST: an ambiguous failure may have sent it.
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise InboxError("Wait cancelled; pending messages retained", code=130)
            if body is None and self.pending is not None and self.pending():
                raise LocalMessagesReady()
            remaining = self.deadline - time.monotonic() if self.deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise WaitExpired()
            try:
                return self._request(path, params, body, min(self.timeout, max(.1, remaining)) if remaining is not None else self.timeout)
            except InboxError as error:
                if body is not None or self.cancel is None or error.retry_after is None:
                    raise
                if self.progress and time.monotonic() - self.last_notice >= 60:
                    self.progress(str(error))
                    self.last_notice = time.monotonic()
                delay = error.retry_after
                if self.deadline is not None:
                    delay = min(delay, max(0, self.deadline - time.monotonic()))
                if pause(self.cancel, delay, self.pending):
                    raise LocalMessagesReady()

    def _request(self, path, params=None, body=None, timeout=20):
        url = self.base + "/" + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        auth = ("Bot " if self.channel.platform == "discord" else "Bearer ") + self.token
        headers = {"Authorization": auth, "User-Agent": "DiscordBot (https://github.com/MasonGeloso/factory, 1.0)",
                   "Content-Type": "application/json"}
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read())
        except urllib.error.HTTPError as error:
            if error.code == 409 and self.channel.platform == "portdesk":
                raise InboxError("Another consumer (a runner or another waiter) holds this PortDesk agent; waiting for it to let go",
                                 retry_after=30) from None
            if error.code == 429:
                try:
                    delay = float(error.headers.get("Retry-After", "30"))
                except ValueError:
                    delay = 30
                raise InboxError("Platform rate limit; backing off", retry_after=max(delay, 1)) from None
            if error.code >= 500:
                raise InboxError(f"Platform HTTP {error.code}; retrying", retry_after=20) from None
            raise InboxError(f"Platform HTTP {error.code}; check the bot's credentials and channel permissions") from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise WaitExpired() from None
            # Do not print request objects, auth headers, or platform error bodies.
            raise InboxError("Platform request failed; check connectivity", retry_after=20) from None
        if self.channel.platform == "slack" and not payload.get("ok"):
            error = payload.get("error", "unknown_error")
            retry = 30 if error in ("ratelimited", "internal_error", "service_unavailable") else None
            raise InboxError(f"Slack API: {error}", retry_after=retry)
        return payload

    def latest(self):
        if self.channel.platform == "portdesk":
            # Deliveries exist only for messages sent to the agent; every unacknowledged one is wanted, so start at zero.
            return "0"
        if self.channel.platform == "discord":
            batch = self.request(f"channels/{self.channel.channel_id}/messages", {"limit": 1})
            return batch[0]["id"] if batch else "0"
        batch = self.request("conversations.history", {"channel": self.channel.channel_id, "limit": 1})
        return (batch.get("messages") or [{}])[0].get("ts", f"{time.time():.6f}")

    def poll(self, cursor, include_bots=False):
        if self.channel.platform == "portdesk":
            return self.portdesk(cursor, include_bots)
        return self.discord(cursor, include_bots) if self.channel.platform == "discord" else self.slack(cursor, include_bots)

    @property
    def consumer(self):
        return f"factory-inbox:{self.channel.slug}"

    def portdesk(self, cursor, include_bots):
        # PortDesk hands out deliveries by status, not by reading past a cursor, so out-of-order commits cannot be skipped.
        # The cursor only records the highest delivery id seen. Deliveries are acknowledged on the server in committed(),
        # after they are stored here, so the SQLite row is the durable copy (the same rule as a runner).
        batch = self.request("pb/runner/deliveries/wait", body={
            "deployment_id": int(self.channel.channel_id), "consumer": self.consumer, "wait": 0, "limit": 100, "redeliver": True})
        deliveries = batch.get("deliveries", [])
        highest = str(max([int(cursor)] + [d["id"] for d in deliveries]))
        messages = []
        for d in deliveries:
            author = d.get("author") or {}
            if author.get("bot") and not include_bots:
                self.skipped.append(d["id"])
                continue
            # "d" keeps delivery ids apart from PortDesk message ids (what reply() returns and the outgoing table holds).
            messages.append({"message_id": f"d{d['id']}", "origin": "portdesk", "delivery_id": d["id"], "kind": d.get("kind", "message"),
                             "edit_of": d.get("message_id") if d.get("kind") == "edit" else None,
                             "text": d.get("text", ""), "channel": d.get("channel"),
                             "author": {"id": author.get("id"), "name": author.get("name"), "bot": bool(author.get("bot"))},
                             "sent_at": d.get("sent_at"), "reply_to": d.get("reply_to"), "reply_text": d.get("reply_text"),
                             "attachments": d.get("attachments", []), "untrusted": bool(d.get("untrusted")),
                             "redelivered": bool(d.get("redelivered"))})
        return highest, messages

    def committed(self, messages):
        """Called after a poll's messages are stored locally. PortDesk then marks them acknowledged on its side."""
        if self.channel.platform != "portdesk":
            return
        # A failed acknowledgement is kept and sent with the next one; until then PortDesk hands the message back
        # (redeliver) and the store ignores the duplicate.
        self.to_ack |= {m["delivery_id"] for m in messages if m.get("origin") == "portdesk"} | set(self.skipped)
        self.skipped = []
        if self.to_ack:
            ids = sorted(self.to_ack)
            self.request("pb/runner/deliveries/ack", body={"deployment_id": int(self.channel.channel_id), "ids": ids})
            self.to_ack -= set(ids)

    def discord(self, cursor, include_bots):
        path = f"channels/{self.channel.channel_id}/messages"
        batch = self.request(path, {"after": cursor, "limit": 100})
        # With a full page, walk backwards from latest to the cursor. This works
        # regardless of which end Discord chooses for an `after` window.
        if len(batch) == 100:
            batch = self.request(path, {"limit": 100})
            all_messages = []
            previous = None
            while batch:
                all_messages.extend(m for m in batch if int(m["id"]) > int(cursor))
                earliest = min(int(m["id"]) for m in batch)
                if earliest <= int(cursor) or len(batch) < 100:
                    break
                if previous is not None and earliest >= previous:
                    raise InboxError("Discord pagination did not advance")
                previous = earliest
                batch = self.request(path, {"before": str(earliest), "limit": 100})
            batch = all_messages
        batch = sorted({m["id"]: m for m in batch if int(m["id"]) > int(cursor)}.values(),
                       key=lambda m: int(m["id"]))
        highest = batch[-1]["id"] if batch else cursor
        messages = []
        for m in batch:
            author = m.get("author") or {}
            bot = bool(author.get("bot") or m.get("webhook_id"))
            if (bot and not include_bots) or author.get("system") or m.get("type", 0) not in (0, 19, 20):
                continue
            reference = m.get("referenced_message") or {}
            messages.append({"message_id": m["id"], "origin": "discord", "text": m.get("content", ""),
                             "author": {"id": author.get("id"), "name": author.get("global_name") or author.get("username"), "bot": bot},
                             "sent_at": m.get("timestamp"),
                             "reply_to": (m.get("message_reference") or {}).get("message_id"),
                             "reply_text": reference.get("content"),
                             "attachments": [{k: a.get(k) for k in ("id", "filename", "content_type", "url", "size")}
                                             for a in m.get("attachments", [])],
                             "embeds": m.get("embeds", [])})
        return highest, messages

    def slack_pages(self, method, params):
        cursor = None
        seen = set()
        while True:
            payload = self.request(method, {**params, **({"cursor": cursor} if cursor else {})})
            yield payload.get("messages", [])
            cursor = payload.get("response_metadata", {}).get("next_cursor", "").strip()
            if not cursor:
                if payload.get("has_more"):
                    raise InboxError("Slack returned an incomplete page without a continuation cursor")
                return
            if cursor in seen:
                raise InboxError("Slack pagination did not advance")
            seen.add(cursor)

    def slack(self, cursor, include_bots):
        # Scan parent metadata across all pages so late replies under old parents
        # are discoverable. More API work than event delivery, but zero model calls.
        # Scope is exactly this configured channel; never enumerate other channels.
        messages = {}
        for parents in self.slack_pages("conversations.history", {"channel": self.channel.channel_id, "limit": 200}):
            for parent in parents:
                ts = parent.get("ts", "0")
                if Decimal(ts) > Decimal(cursor):
                    messages[ts] = parent
                if Decimal(parent.get("latest_reply") or "0") > Decimal(cursor):
                    for replies in self.slack_pages("conversations.replies", {
                        "channel": self.channel.channel_id, "ts": ts, "oldest": cursor, "limit": 200,
                    }):
                        for reply in replies:
                            if Decimal(reply["ts"]) > Decimal(cursor):
                                messages[reply["ts"]] = reply
        batch = sorted(messages.values(), key=lambda m: Decimal(m["ts"]))
        highest = batch[-1]["ts"] if batch else cursor
        normalized = []
        for m in batch:
            bot = bool(m.get("bot_id") or m.get("subtype") == "bot_message")
            if bot and not include_bots:
                continue
            if m.get("subtype") in ("channel_join", "channel_leave", "channel_name", "message_deleted", "message_changed"):
                continue
            normalized.append({"message_id": m["ts"], "origin": "slack", "text": m.get("text", ""),
                               "author": {"id": m.get("user") or m.get("bot_id"), "name": m.get("username") or m.get("user"), "bot": bot},
                               "sent_at": datetime.fromtimestamp(float(m["ts"]), timezone.utc).isoformat(),
                               "reply_to": m.get("thread_ts") if m.get("thread_ts") != m["ts"] else None,
                               "reply_text": None,
                               "attachments": [{k: a.get(k) for k in ("id", "name", "mimetype", "url_private_download", "size")}
                                               for a in m.get("files", [])],
                               "blocks": m.get("blocks", [])})
        return highest, normalized

    def reply(self, text, message=None, threaded=False):
        maximum = {"discord": 2000, "portdesk": 40000}.get(self.channel.platform, 4000)
        if not text.strip() or len(text) > maximum:
            raise InboxError(f"Reply must contain 1–{maximum} characters; nothing was sent (no silent truncation)")
        if threaded and message and message["origin"] != self.channel.platform:
            raise InboxError("A routed request cannot be threaded in the destination channel; send a top-level reply")
        if self.channel.platform == "portdesk":
            body = {"deployment_id": int(self.channel.channel_id), "text": text}
            if threaded and message and message["origin"] == "portdesk":
                body["delivery_id"] = message["delivery_id"]
            return str(self.request("pb/agent/reply", body=body)["id"])
        if self.channel.platform == "discord":
            body = {"content": text, "allowed_mentions": {"parse": [], "replied_user": False}}
            if threaded and message and message["origin"] == "discord":
                body["message_reference"] = {"message_id": message["message_id"], "fail_if_not_exists": True}
            result = self.request(f"channels/{self.channel.channel_id}/messages", body=body)
            return result["id"]
        body = {"channel": self.channel.channel_id, "text": text, "unfurl_links": False, "unfurl_media": False}
        if re.search(r"<!(?:here|channel|everyone)(?:\||>)|<@[A-Z0-9]+>", text):
            raise InboxError("Slack mention markup is disabled; use plain names")
        if threaded and message and message["origin"] == "slack":
            body["thread_ts"] = message.get("reply_to") or message["message_id"]
        return self.request("chat.postMessage", body=body)["ts"]


def validate_cursor(channel, cursor):
    cursor = cursor.strip()
    if channel.platform == "portdesk":
        if not re.fullmatch(r"\d{1,18}", cursor):
            raise InboxError("PortDesk --after must be a delivery id")
        return str(int(cursor))
    if channel.platform == "discord":
        if not re.fullmatch(r"\d{1,20}", cursor):
            raise InboxError("Discord --after must be a message ID, not a timestamp")
        if int(cursor) and ((int(cursor) >> 22) + 1420070400000) / 1000 > time.time() + 300:
            raise InboxError("Discord cursor is in the future")
        return str(int(cursor))
    try:
        value = Decimal(cursor)
    except InvalidOperation:
        raise InboxError("Slack --after must be a Slack message timestamp") from None
    if not value.is_finite() or value < 0 or value > Decimal(str(time.time() + 300)):
        raise InboxError("Slack cursor is invalid or in the future (possibly a Discord ID)")
    if value != value.quantize(Decimal("0.000001")):
        raise InboxError("Slack cursor must have at most six decimal places")
    return f"{value:.6f}"


def make_api(channel, repo):
    token = credential(channel.token_env, repo)
    if not token:
        raise InboxError(f"Missing {channel.token_env} in the environment or {repo / '.env'}")
    base = None
    if channel.platform == "portdesk":
        base = credential("PORTDESK_URL", repo).rstrip("/")
        if not re.match(r"https?://", base or ""):
            raise InboxError(f"Missing PORTDESK_URL (the PortDesk address) in the environment or {repo / '.env'}")
    return API(channel, token, base=base)


def initialize(store, channel, api, after=None, lookback=None):
    existing = store.channel(channel.key)
    if existing:
        if after is not None or lookback is not None:
            raise InboxError("This inbox is already initialized; init never resets a cursor or pending messages")
        return existing["cursor"]
    if after is not None:
        cursor = validate_cursor(channel, after)
    elif lookback is not None:
        stamp = max(0, time.time() - lookback)
        if channel.platform == "portdesk":
            raise InboxError("PortDesk inboxes start from the agent's unacknowledged deliveries; --lookback does not apply")
        cursor = str(max(0, int(stamp * 1000 - 1420070400000)) << 22) if channel.platform == "discord" else f"{stamp:.6f}"
    else:
        cursor = validate_cursor(channel, api.latest())
    store.initialize(channel.key, cursor)
    return cursor


def wait(store, channel, api, timeout=None, poll=None, limit=20, include_bots=False,
         cancel=None, progress=None):
    cancel = cancel or threading.Event()
    poll = poll if poll is not None else (60 if channel.platform == "slack" else 20)
    deadline = time.monotonic() + timeout if timeout is not None else None
    api.cancel = cancel
    api.deadline = deadline if timeout else None  # timeout=0 means one complete poll
    def connection_notice(message):
        store.failure(channel.key, message)
        if progress:
            progress(message)
    api.progress = connection_notice
    with store.lock(channel.key):
        cursor = None
        api.pending = lambda: cursor is not None and store.count(channel.key) > 0
        last_notice = 0
        failed = False
        while not cancel.is_set():
            if timeout and time.monotonic() >= deadline:
                return {"status": "timeout", "initiative": channel.slug, "messages": []}
            delay = poll
            try:
                if cursor is None:
                    cursor = initialize(store, channel, api)
                pending = store.pending(channel.key, limit)
                if pending:
                    return {"status": "messages", "initiative": channel.slug, "channel": channel.public(),
                            "messages": pending, "remaining": store.count(channel.key) - len(pending)}
                cursor, batch = api.poll(cursor, include_bots)
                store.record(channel.key, cursor, batch)
                if channel.platform == "portdesk":
                    api.committed(batch)
                if failed:
                    if progress:
                        progress("Platform connection recovered")
                    failed = False
                pending = store.pending(channel.key, limit)
                if pending:
                    return {"status": "messages", "initiative": channel.slug, "channel": channel.public(),
                            "messages": pending, "remaining": store.count(channel.key) - len(pending)}
            except LocalMessagesReady:
                continue
            except WaitExpired:
                return {"status": "timeout", "initiative": channel.slug, "messages": [],
                        "scan_incomplete": True,
                        "note": "Deadline reached during a platform scan; cursor and pending messages retained; call wait again."}
            except InboxError as error:
                store.failure(channel.key, error)
                if error.retry_after is None:
                    raise
                failed = True
                delay = max(poll, error.retry_after)
                if progress and time.monotonic() - last_notice >= 60:
                    progress(str(error))
                    last_notice = time.monotonic()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if failed:
                        raise InboxError("Wait timed out while the platform was unavailable; cursor and pending messages retained")
                    return {"status": "timeout", "initiative": channel.slug, "messages": []}
                delay = min(delay, remaining)
            pause(cancel, delay, api.pending)
        raise InboxError("Wait cancelled; pending messages retained", code=130)


def read_text(args):
    if args.text is not None:
        return args.text
    if args.text_file:
        return Path(args.text_file).expanduser().read_text()
    if sys.stdin.isatty():
        raise InboxError("Provide --text, --text-file, or pipe text on stdin")
    return sys.stdin.read()


def status(repo, path, slug=None):
    available = channels(repo)
    selected = [resolve(repo, slug)] if slug else list(available.values())
    db = None
    if path.exists():
        # Read-only: status must not initialize the trial in the target repo.
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
    output = []
    try:
        for channel in selected:
            row = db.execute("SELECT * FROM channels WHERE source=?", (channel.key,)).fetchone() if db else None
            pending = db.execute("SELECT count(*) FROM messages WHERE source=? AND acked_at IS NULL",
                                 (channel.key,)).fetchone()[0] if db else 0
            output.append({"initiative": channel.slug, "channel": channel.public(),
                           "credential_available": bool(credential(channel.token_env, repo)),
                           "initialized": bool(row), "cursor": row["cursor"] if row else None,
                           "pending": pending, "last_fetch": row["fetched_at"] if row else None,
                           "last_error": row["error"] if row else None,
                           "waiter": waiter(path, channel.key)})
    finally:
        if db:
            db.close()
    return {"repo": str(repo), "state": str(path), "initiatives": output,
            "note": "A pending wait owns collection; the inbox is not a standalone watcher."}


def duration(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", value)
    if not match:
        raise argparse.ArgumentTypeError("Use seconds or a duration such as 30m, 24h, 7d")
    result = float(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    if not math.isfinite(result):
        raise argparse.ArgumentTypeError("Duration must be finite")
    return result


def positive(value):
    result = float(value)
    if not math.isfinite(result) or not result >= 1:
        raise argparse.ArgumentTypeError("Must be at least 1")
    return result


def add_parser(sub):
    parser = sub.add_parser("inbox", help="wait for initiative messages, reply, acknowledge, and route")
    commands = parser.add_subparsers(dest="icmd", required=True)
    for name, description in (
        ("status", "read-only config and pending-message status"),
        ("init", "set a starting cursor once; default starts at the latest message"),
        ("wait", "return pending messages or wait quietly for new ones"),
        ("ack", "acknowledge inbox IDs after durably queuing their requests"),
        ("reply", "send text to the initiative channel (top-level by default)"),
        ("route", "copy an inbox message directly to another initiative's inbox"),
        ("mcp", "serve the same inbox operations as stdio MCP tools"),
    ):
        sp = commands.add_parser(name, help=description)
        sp.add_argument("--repo", default=".", help="repo containing factory/initiatives.md (default: cwd)")
        sp.add_argument("--state-dir", help="optional state root; automatically namespaced per repo")
        if name != "mcp":
            sp.add_argument("--initiative", required=name != "status", help="active initiative slug")
        if name == "init":
            start = sp.add_mutually_exclusive_group()
            start.add_argument("--after", help="last received platform message ID/ts (explicit legacy handoff)")
            start.add_argument("--lookback", type=duration, help="receive recent history, e.g. 24h")
        if name == "wait":
            sp.add_argument("--timeout", type=duration, help="optional maximum wait; default has no expiry; 0 checks once")
            sp.add_argument("--poll", type=positive, help="API poll interval in seconds (default: Discord 20, Slack 60)")
            sp.add_argument("--limit", type=int, default=20, help="maximum messages in one returned batch")
            sp.add_argument("--include-bots", action="store_true", help="receive external bot relays/status; own CLI replies stay filtered")
        if name in ("ack", "route"):
            sp.add_argument("--message", type=int, nargs="+" if name == "ack" else None, required=True, help="local inbox ID(s), not platform IDs")
        if name == "route":
            sp.add_argument("--to", required=True, help="destination active initiative slug in the same repo")
        if name == "reply":
            sp.add_argument("--message", type=int, help="optional local inbox ID for reply context")
            sp.add_argument("--thread", action="store_true", help="reply to that platform message/thread instead of top-level")
            text = sp.add_mutually_exclusive_group()
            text.add_argument("--text")
            text.add_argument("--text-file", help="UTF-8 text file; otherwise read stdin")


def execute(args, cancel=None, progress=None):
    repo = Path(args.repo).expanduser().resolve()
    path = state_path(repo, args.state_dir)
    if args.icmd == "status":
        return status(repo, path, args.initiative)
    channel = resolve(repo, args.initiative)
    if args.icmd == "wait" and not 1 <= args.limit <= 1000:
        raise InboxError("--limit must be between 1 and 1000")
    if args.icmd == "reply" and args.thread and args.message is None:
        raise InboxError("--thread requires --message")
    store = Store(path)
    try:
        if args.icmd == "ack":
            store.ack(channel.key, args.message)
            return {"status": "acked", "initiative": channel.slug, "ids": args.message}
        if args.icmd == "route":
            target = resolve(repo, args.to)
            if target.key == channel.key:
                raise InboxError("Source and destination are the same channel")
            message = store.get(channel.key, args.message)
            routed = {**message, "message_id": f"route:{channel.key}:{message['message_id']}",
                      "origin": "route", "routed_from": {"initiative": channel.slug, "channel": channel.public(),
                                                              "message_id": message["message_id"], "id": message["id"]}}
            routed.pop("id")
            with store.db:
                store.db.execute("INSERT OR IGNORE INTO messages (source, external_id, payload, received_at) VALUES (?, ?, ?, ?)",
                                 (target.key, routed["message_id"], json.dumps(routed, ensure_ascii=False), now()))
            return {"status": "routed", "from": channel.slug, "to": target.slug,
                    "note": "Stored locally; source remains unacknowledged; no platform message was posted."}
        api = make_api(channel, repo)
        if args.icmd == "init":
            with store.lock(channel.key):
                cursor = initialize(store, channel, api, args.after, args.lookback)
            return {"status": "initialized", "initiative": channel.slug, "cursor": cursor, "state": str(path)}
        if args.icmd == "wait":
            return wait(store, channel, api, args.timeout, args.poll, args.limit, args.include_bots, cancel, progress)
        if args.icmd == "reply":
            message = store.get(channel.key, args.message) if args.message is not None else None
            external_id = api.reply(read_text(args), message, args.thread)
            store.sent(channel.key, external_id)
            return {"status": "sent", "initiative": channel.slug, "message_id": external_id,
                    "note": "Sending a reply does not acknowledge the incoming request."}
        raise InboxError("Unknown inbox operation")
    finally:
        store.close()


def main(args):
    if args.icmd == "mcp":
        from factory_inbox_mcp import serve
        return serve(args)
    cancel = threading.Event()
    previous = signal.signal(signal.SIGTERM, lambda *_: cancel.set()) if args.icmd == "wait" else None
    try:
        result = execute(args, cancel, lambda message: emit({"status": "retrying", "detail": message}, sys.stderr))
        emit(result)
        return 3 if result.get("status") == "timeout" else 0
    except KeyboardInterrupt:
        emit({"status": "cancelled", "detail": "Pending messages retained"}, sys.stderr)
        return 130
    except (InboxError, OSError, sqlite3.Error, ValueError) as error:
        emit({"status": "error", "detail": str(error)}, sys.stderr)
        return error.code if isinstance(error, InboxError) else 2
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
