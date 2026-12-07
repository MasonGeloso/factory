"""Inbox reliability checks: real CLI/process lifecycle, mocked platform transport."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import factory_inbox as inbox
import factory_inbox_mcp as mcp


class IdleAPI:
    def __init__(self, repo):
        self.repo = repo

    def latest(self):
        return "0"

    def poll(self, cursor, include_bots=False):
        (self.repo / "polled").touch()
        return cursor, []


def worker(repo, mode):
    inbox.make_api = lambda channel, path: IdleAPI(path)
    if mode == "rate-limited":
        def make_api(channel, path):
            api = inbox.API(channel, "test-only")
            def request(*args):
                (path / "polled").touch()
                raise inbox.InboxError("Platform rate limit; backing off", retry_after=60)
            api._request = request
            return api
        inbox.make_api = make_api
    if mode == "mcp":
        return mcp.serve(argparse.Namespace(repo=repo, state_dir=None))
    parser = argparse.ArgumentParser()
    inbox.add_parser(parser.add_subparsers(dest="cmd"))
    return inbox.main(parser.parse_args(["inbox", "wait", "--repo", repo,
                                        "--initiative", "build", "--poll", "60"]))


def message(external_id="1", text="request", **extra):
    return {"message_id": external_id, "origin": "discord", "text": text,
            "author": {"id": "user", "name": "Human", "bot": False}, **extra}


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        (self.repo / "factory/initiatives").mkdir(parents=True)
        (self.repo / "factory/initiatives.md").write_text(
            "| Slug | Channel | Medium | Scope | Deploy | Status |\n"
            "| general | #general | Discord | All | Ask | active |\n"
            "| build | #build | Discord | Code | Ask | active |\n"
            "| closed | #closed | Discord | None | Ask | archived |\n")
        for slug, channel_id in [("general", "150000000000000001"), ("build", "150000000000000002")]:
            (self.repo / f"factory/initiatives/{slug}.md").write_text(
                f"# {slug}\n\n## Identity\n- **Channel:** #{slug} (Discord, ID {channel_id})\n"
                "- **Scope:** test\n\n## Channel capabilities\n\n## Queue\nirrelevant history\n")
        self.path = inbox.state_path(self.repo)
        self.general = inbox.resolve(self.repo, "general")
        self.build = inbox.resolve(self.repo, "build")

    @contextmanager
    def store(self):
        store = inbox.Store(self.path)
        try:
            yield store
        finally:
            store.close()

    def seed(self):
        with self.store() as store:
            store.initialize(self.general.key, "0")
            store.initialize(self.build.key, "0")
            store.record(self.general.key, "1", [message()])
            return store.pending(self.general.key, 10)[0]["id"]

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "bin/factory"), "inbox", *args,
                               "--repo", str(self.repo)], capture_output=True, text=True, timeout=5)

    def child(self, mode="wait"):
        proc = subprocess.Popen([sys.executable, str(Path(__file__)), "--worker", str(self.repo), mode],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, bufsize=1)
        def clean():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        self.addCleanup(clean)
        return proc

    def read(self, proc, timeout=5):
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            self.assertTrue(selector.select(timeout), "child produced no response")
        return json.loads(proc.stdout.readline())

    def until_polled(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (self.repo / "polled").exists():
                return
            time.sleep(.01)
        self.fail("wait did not begin polling")

    def test_status_is_read_only_and_archived_channels_are_excluded(self):
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual([c["initiative"] for c in data["initiatives"]], ["general", "build"])
        self.assertFalse(self.path.exists())
        with self.assertRaises(inbox.InboxError):
            inbox.resolve(self.repo, "../closed")

    def test_posix_inbox_dependency_does_not_break_existing_cli_commands(self):
        script = ("import runpy,sys; sys.modules['fcntl']=None; "
                  "sys.path.insert(0,sys.argv[1]); sys.argv=sys.argv[2:]; "
                  "runpy.run_path(sys.argv[0],run_name='__main__')")
        command = [sys.executable, "-c", script, str(ROOT / "bin"), str(ROOT / "bin/factory")]
        help_result = subprocess.run([*command, "--help"], capture_output=True, text=True, timeout=5)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        result = subprocess.run([*command, "inbox", "init", "--repo", str(self.repo),
                                 "--initiative", "general", "--after", "0"],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("POSIX", json.loads(result.stderr)["detail"])
        self.assertFalse(self.path.exists())

    def test_environment_parser_never_executes_env_and_prefers_process_env(self):
        (self.repo / ".env").write_text("UNRELATED=$(touch owned)\nexport DISCORD_BOT_TOKEN='local token'\n")
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(inbox.credential("DISCORD_BOT_TOKEN", self.repo), "local token")
        with patch.dict(os.environ, {"DISCORD_BOT_TOKEN": "override"}):
            self.assertEqual(inbox.credential("DISCORD_BOT_TOKEN", self.repo), "override")
        self.assertFalse((self.repo / "owned").exists())

    def test_state_is_repo_and_platform_scoped_and_private(self):
        first = inbox.state_path(self.repo, self.repo / "shared")
        second = inbox.state_path(self.repo / "other", self.repo / "shared")
        self.assertNotEqual(first, second)
        self.assertNotEqual(self.general.key, inbox.Channel("general", "slack", self.general.channel_id, "").key)
        with self.store():
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_runtime_ignore_rules_preserve_existing_rules_and_exclude_inbox_files(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.path.parent.mkdir()
        ignore = self.path.parent / ".gitignore"
        ignore.write_text("keep-my-rule")
        with self.store():
            pass
        first = ignore.read_text()
        self.assertTrue(first.startswith("keep-my-rule\n"))
        with self.store():
            pass
        self.assertEqual(ignore.read_text(), first)
        paths = ["factory/.state/inbox.sqlite3", "factory/.state/inbox.sqlite3-wal",
                 "factory/.state/inbox-example.lock", "factory/.state/inbox-feedback-general.md"]
        result = subprocess.run(["git", "-C", str(self.repo), "check-ignore", *paths], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), paths)

    def test_messages_survive_restart_and_ack_is_idempotent(self):
        local_id = self.seed()
        with self.store() as store:
            api = IdleAPI(self.repo)
            first = inbox.wait(store, self.general, api, timeout=0)
            second = inbox.wait(store, self.general, api, timeout=0)
            self.assertEqual(first["messages"], second["messages"])
            store.ack(self.general.key, [local_id])
            store.ack(self.general.key, [local_id])
            store.record(self.general.key, "1", [message()])
            self.assertEqual(store.count(self.general.key), 0)
            self.assertEqual(inbox.wait(store, self.general, api, timeout=0)["status"], "timeout")

    def test_bad_ack_batch_does_not_partially_acknowledge(self):
        local_id = self.seed()
        with self.store() as store:
            store.record(self.build.key, "2", [message("2")])
            other = store.pending(self.build.key, 1)[0]["id"]
            with self.assertRaises(inbox.InboxError):
                store.ack(self.general.key, [local_id, other])
            self.assertEqual(store.count(self.general.key), 1)

    def test_cursor_and_message_inserts_roll_back_together(self):
        self.seed()
        with self.store() as store:
            with self.assertRaises(KeyError):
                store.record(self.general.key, "3", [message("2"), {}])
            self.assertEqual(store.channel(self.general.key)["cursor"], "1")
            self.assertEqual(store.count(self.general.key), 1)

    def test_init_never_resets_and_validates_platform_cursor(self):
        with self.store() as store:
            api = IdleAPI(self.repo)
            self.assertEqual(inbox.initialize(store, self.general, api, after="1"), "1")
            with self.assertRaises(inbox.InboxError):
                inbox.initialize(store, self.general, api, after="2")
            with self.assertRaises(inbox.InboxError):
                inbox.validate_cursor(self.general, "1234.000001")
            slack = inbox.Channel("slack", "slack", "C12345678", "")
            with self.assertRaises(inbox.InboxError):
                inbox.validate_cursor(slack, "150000000000000001")
            self.assertEqual(inbox.validate_cursor(slack, "1234.000001"), "1234.000001")

    def test_first_routed_delivery_still_initializes_platform_cursor(self):
        with self.store() as store:
            store.initialize(self.general.key, "0")
            store.record(self.general.key, "1", [message()])
        source = self.cli("route", "--initiative", "general", "--message", "1", "--to", "build")
        self.assertEqual(source.returncode, 0, source.stderr)
        with self.store() as store:
            result = inbox.wait(store, self.build, IdleAPI(self.repo), timeout=0)
            self.assertEqual(result["messages"][0]["origin"], "route")
            self.assertEqual(store.channel(self.build.key)["cursor"], "0")

    def test_real_wait_stays_quiet_and_route_wakes_destination_without_a_bot_post(self):
        local_id = self.seed()
        proc = self.child()
        self.until_polled()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            self.assertFalse(selector.select(.1), "idle wait wrote to stdout")
        result = self.cli("route", "--initiative", "general", "--message", str(local_id), "--to", "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.cli("route", "--initiative", "general", "--message", str(local_id),
                                  "--to", "build").returncode, 0)
        received = self.read(proc)
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(len(received["messages"]), 1)
        self.assertEqual(received["messages"][0]["routed_from"]["initiative"], "general")
        with self.store() as store:
            self.assertEqual(store.count(self.general.key), 1)  # routing isn't acknowledgment
            self.assertEqual(store.count(self.build.key), 1)

    def test_wait_lock_reports_owner_and_is_released_after_a_crash(self):
        self.seed()
        proc = self.child()
        self.until_polled()
        result = self.cli("status", "--initiative", "build")
        self.assertEqual(json.loads(result.stdout)["initiatives"][0]["waiter"]["pid"], proc.pid)
        with self.store() as store:
            with self.assertRaises(inbox.InboxError) as error:
                with store.lock(self.build.key):
                    pass
            self.assertEqual(error.exception.code, 4)
        proc.kill()
        proc.wait(timeout=5)
        with self.store() as store:
            with store.lock(self.build.key):
                pass
        self.assertIsNone(inbox.waiter(self.path, self.build.key))

    def test_route_is_delivered_while_platform_requests_are_rate_limited(self):
        local_id = self.seed()
        proc = self.child("rate-limited")
        self.until_polled()
        result = self.cli("route", "--initiative", "general", "--message", str(local_id), "--to", "build")
        self.assertEqual(result.returncode, 0, result.stderr)
        received = self.read(proc)
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(received["messages"][0]["text"], "request")
        with self.store() as store:
            self.assertEqual(store.channel(self.build.key)["cursor"], "0")

    def test_sigterm_cancels_wait_and_retains_other_channel_messages(self):
        self.seed()
        proc = self.child()
        self.until_polled()
        proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 130, stderr)
        with self.store() as store:
            self.assertEqual(store.count(self.general.key), 1)
            with store.lock(self.build.key):
                pass

    def test_bounded_idle_wait_returns_timeout_without_an_extra_deadline_poll(self):
        self.seed()
        with self.store() as store:
            api = IdleAPI(self.repo)
            with patch.object(api, "poll", wraps=api.poll) as poll:
                result = inbox.wait(store, self.build, api, timeout=.02, poll=1)
            self.assertEqual(result["status"], "timeout")
            self.assertEqual(poll.call_count, 1)

    def test_mcp_remains_responsive_during_a_pending_wait_and_cancels_it(self):
        self.seed()
        proc = self.child("mcp")
        def send(value):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **value}) + "\n")
            proc.stdin.flush()
        send({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(self.read(proc)["result"]["protocolVersion"], "2025-03-26")
        send({"method": "notifications/initialized"})
        send({"id": 2, "method": "tools/list"})
        self.assertEqual(len(self.read(proc)["result"]["tools"]), 5)
        send({"id": 3, "method": "tools/call", "params": {"name": "inbox_wait", "arguments": {"initiative": "build"}}})
        self.until_polled()
        send({"id": 4, "method": "ping"})
        self.assertEqual(self.read(proc)["id"], 4)
        send({"method": "notifications/cancelled", "params": {"requestId": 3}})
        response = self.read(proc)
        self.assertEqual(response["id"], 3)
        self.assertTrue(response["result"]["isError"])
        send({"id": 5, "method": "tools/call", "params": {"name": "inbox_wait", "arguments": {"initiative": "general"}}})
        response = self.read(proc)
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(response["result"]["structuredContent"]["messages"][0]["text"], "request")
        send({"id": 6, "method": "tools/call", "params": {"name": "inbox_ack", "arguments": {"initiative": "general", "messages": [True]}}})
        self.assertIn("error", self.read(proc))
        send({"id": 7, "method": "tools/call", "params": {"name": "inbox_wait", "arguments": {"initiative": "build", "timeout": 10**400}}})
        self.assertIn("error", self.read(proc))
        send({"id": 8, "method": "ping"})
        self.assertEqual(self.read(proc)["id"], 8)
        proc.stdin.close()
        proc.stdin = None
        proc.wait(timeout=5)
        self.assertEqual(proc.returncode, 0)


class PlatformTests(unittest.TestCase):
    def setUp(self):
        self.discord = inbox.Channel("general", "discord", "150000000000000001", "#general")
        self.slack = inbox.Channel("slack", "slack", "C12345678", "#slack")

    def test_discord_catches_up_more_than_one_page_in_order_with_full_context(self):
        api = inbox.API(self.discord, "secret")
        messages = [{"id": str(i), "content": "x" * 1900, "author": {"id": "u", "username": "Human"},
                     "message_reference": {"message_id": "old"}, "referenced_message": {"content": "context"},
                     "attachments": [{"id": "a", "filename": "proof.png", "url": "https://example.test/file"}]}
                    for i in range(1, 251)]
        def request(path, params):
            eligible = [m for m in messages if ("after" not in params or int(m["id"]) > int(params["after"]))
                        and ("before" not in params or int(m["id"]) < int(params["before"]))]
            return list(reversed(eligible))[:params["limit"]]
        api.request = request
        cursor, batch = api.poll("5")
        self.assertEqual(cursor, "250")
        self.assertEqual([m["message_id"] for m in batch], [str(i) for i in range(6, 251)])
        self.assertEqual(len(batch[0]["text"]), 1900)
        self.assertEqual(batch[0]["reply_text"], "context")
        self.assertEqual(batch[0]["attachments"][0]["filename"], "proof.png")

    def test_bot_filter_moves_cursor_and_include_bots_can_receive_relays(self):
        api = inbox.API(self.discord, "secret")
        api.request = lambda *args: [{"id": "2", "content": "relay", "author": {"bot": True, "username": "relay"}}]
        self.assertEqual(api.poll("1"), ("2", []))
        self.assertTrue(api.poll("1", True)[1][0]["author"]["bot"])
        with tempfile.TemporaryDirectory() as directory:
            store = inbox.Store(Path(directory) / "inbox.sqlite3")
            try:
                store.initialize(self.discord.key, "1")
                store.sent(self.discord.key, "2")
                cursor, messages = api.poll("1", True)
                store.record(self.discord.key, cursor, messages)
                self.assertEqual(store.count(self.discord.key), 0)
            finally:
                store.close()

    def test_slack_late_reply_to_old_thread_and_history_pagination(self):
        api = inbox.API(self.slack, "secret")
        calls = []
        def request(method, params):
            calls.append((method, params))
            if method == "conversations.replies":
                self.assertEqual(params["ts"], "10.000001")
                return {"ok": True, "messages": [
                    {"ts": "10.000001", "text": "old parent"},
                    {"ts": "100.000002", "thread_ts": "10.000001", "user": "u", "text": "late reply"}]}
            if "cursor" not in params:
                return {"ok": True, "messages": [{"ts": "100.000001", "user": "u", "text": "new parent"}],
                        "response_metadata": {"next_cursor": "older"}}
            return {"ok": True, "messages": [{"ts": "10.000001", "latest_reply": "100.000002"}]}
        api.request = request
        cursor, batch = api.poll("100.000000")
        self.assertEqual(cursor, "100.000002")
        self.assertEqual([m["text"] for m in batch], ["new parent", "late reply"])
        self.assertEqual(batch[1]["reply_to"], "10.000001")
        self.assertEqual(len(calls), 3)

    def test_slack_bad_pagination_does_not_claim_complete_delivery(self):
        api = inbox.API(self.slack, "secret")
        api.request = lambda *args: {"ok": True, "messages": [], "has_more": True}
        with self.assertRaises(inbox.InboxError):
            api.poll("100.000000")

    def test_transport_redacts_http_errors_and_classifies_retryable_errors(self):
        api = inbox.API(self.discord, "SECRET_TOKEN")
        for status, transient in [(429, True), (503, True), (401, False), (403, False)]:
            with self.subTest(status=status):
                failure = urllib.error.HTTPError("https://example.test", status, "SECRET_TOKEN", {}, None)
                with patch("urllib.request.urlopen", side_effect=failure), self.assertRaises(inbox.InboxError) as caught:
                    api.request("messages")
                self.assertEqual(caught.exception.retry_after is not None, transient)
                self.assertNotIn("SECRET_TOKEN", str(caught.exception))

    def test_wait_retries_same_get_page_but_never_retries_a_post(self):
        api = inbox.API(self.discord, "secret")
        api.cancel = threading.Event()
        with patch.object(api, "_request", side_effect=[inbox.InboxError("retry", retry_after=.001), []]) as request:
            self.assertEqual(api.request("page", {"before": "100"}), [])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        with patch.object(api, "_request", side_effect=inbox.InboxError("ambiguous", retry_after=.001)) as request:
            with self.assertRaises(inbox.InboxError):
                api.request("messages", body={"content": "hello"})
            self.assertEqual(request.call_count, 1)

    def test_reply_limits_thread_context_and_disabled_mentions(self):
        api = inbox.API(self.discord, "secret")
        with patch.object(api, "request", return_value={"id": "2"}) as request:
            api.reply("@everyone hello", message(), True)
            body = request.call_args.kwargs["body"]
            self.assertEqual(body["allowed_mentions"], {"parse": [], "replied_user": False})
            self.assertEqual(body["message_reference"]["message_id"], "1")
            with self.assertRaises(inbox.InboxError):
                api.reply("x" * 2001)
            with self.assertRaises(inbox.InboxError):
                api.reply("hello", message(origin="route"), True)
            self.assertEqual(request.call_count, 1)
        api = inbox.API(self.slack, "secret")
        with patch.object(api, "request", return_value={"ts": "2"}) as request:
            api.reply("hello", message("100.000002", origin="slack", reply_to="10.000001"), True)
            self.assertEqual(request.call_args.kwargs["body"]["thread_ts"], "10.000001")
            with self.assertRaises(inbox.InboxError):
                api.reply("<!channel> hello")
            self.assertEqual(request.call_count, 1)

    def test_wait_deadline_interrupts_paginated_scan_without_advancing_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            store = inbox.Store(Path(directory) / "inbox.sqlite3")
            try:
                store.initialize(self.discord.key, "0")
                api = inbox.API(self.discord, "secret")
                def request(*args):
                    time.sleep(.03)
                    return [{"id": str(i), "author": {}} for i in range(1, 101)]
                with patch.object(api, "_request", side_effect=request):
                    result = inbox.wait(store, self.discord, api, timeout=.01)
                self.assertEqual(result["status"], "timeout")
                self.assertTrue(result["scan_incomplete"])
                self.assertEqual(store.channel(self.discord.key)["cursor"], "0")
                self.assertEqual(store.count(self.discord.key), 0)
            finally:
                store.close()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--worker":
        sys.exit(worker(sys.argv[2], sys.argv[3]))
    unittest.main()
