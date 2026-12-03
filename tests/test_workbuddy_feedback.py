from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deskpet_platform import workbuddy_feedback
from deskpet_platform.notifications import NotificationStore


class WorkBuddyFeedbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        home = patch("deskpet_platform.workbuddy_feedback.Path.home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.store = NotificationStore(self.root / "notifications.sqlite3")

    def test_completed_turns_are_deduplicated_without_storing_transcript_text(self):
        transcript = self.root / ".workbuddy-ai/projects/example/session.jsonl"
        transcript.parent.mkdir(parents=True)
        event = {"hook_event_name": "Stop", "session_id": "session", "cwd": "/tmp/example",
                 "transcript_path": str(transcript), "stop_hook_active": False}

        def append(role, timestamp=None, **fields):
            with transcript.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "message", "role": role, "timestamp": timestamp,
                                         "content": "private transcript", **fields}) + "\n")

        def stop(**fields):
            return workbuddy_feedback.deliver(self.store, {**event, **fields}, edition="workbuddy_ai")

        append("user", 100)
        append("assistant", 101)
        self.assertTrue(stop())
        self.assertTrue(stop())
        append("user", 102)
        append("assistant", 103, providerData={"isMeta": True})
        with patch("deskpet_platform.workbuddy_feedback.time.sleep"):
            self.assertFalse(stop())
        append("assistant", 104)
        self.assertFalse(stop(is_truncation_recovery=True))
        self.assertTrue(stop())
        append("user")
        append("assistant")
        self.assertTrue(stop())
        self.assertTrue(stop())
        with patch("deskpet_platform.workbuddy_feedback.time.sleep"):
            self.assertFalse(workbuddy_feedback.deliver(self.store, event))
        self.assertEqual([(item["source"], item["title"]) for item in self.store.list()],
                         [("workbuddy_ai", "example")] * 3)
        self.assertNotIn(b"private transcript", self.store.path.read_bytes())

    def test_both_editions_open_the_originating_app_on_each_receiver(self):
        receiver = NotificationStore(self.root / "receiver.sqlite3", source=self.store)
        with patch("deskpet_platform.desktop_launch.sys.platform", "darwin"):
            for edition, bundle in (("workbuddy", "com.workbuddy.workbuddy"),
                                    ("workbuddy_ai", "com.workbuddy.workbuddy-ai")):
                event = {"hook_event_name": "Notification", "notification_type": "permission_prompt",
                         "session_id": edition, "generation_id": "generation"}
                self.assertTrue(workbuddy_feedback.deliver(self.store, event, edition=edition))
                receiver.sync()
                for inbox in (self.store, receiver):
                    records, _ = inbox.legacy_message_snapshot(0, 0, include_session_open=True)
                    row = records[0]
                    self.assertTrue(row.get("open_session"))
                    self.assertEqual(inbox.legacy_notification_launch_args(row["id"], int(row["created_at"])),
                                     ("-b", bundle))
                    cached = inbox.cache_records(active_only=True)[0]
                    self.assertEqual(inbox.cached_notification_launch_args(cached["cache_id"]), ("-b", bundle))

    def test_pre_upgrade_question_uses_the_edition_with_the_session_file(self):
        self.store.add_agent_event("workbuddy", "old-session", "ask", "response", "Question")
        row, = self.store.cache_records(active_only=True)
        with patch("deskpet_platform.desktop_launch.sys.platform", "darwin"):
            for folder, expected in ((".workbuddy-ai", ("-b", "com.workbuddy.workbuddy-ai")),
                                     (".workbuddy", None)):
                project = self.root / folder / "projects" / "example"
                project.mkdir(parents=True)
                (project / "old-session.jsonl").touch()
                self.assertEqual(self.store.cached_notification_launch_args(row["cache_id"]), expected)

    def test_question_results_clear_only_the_matching_pending_event(self):
        event = {"hook_event_name": "PreToolUse", "session_id": "session", "tool_name": "AskUserQuestion",
                 "call_id": "call-1", "tool_input": {"questions": [{"question": "private prompt"}]}}
        self.assertTrue(workbuddy_feedback.deliver(self.store, event))
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "call_id": "call-2"}))
        self.assertFalse(workbuddy_feedback.deliver(self.store, {**event, "tool_name": "Read"}))
        self.assertFalse(workbuddy_feedback.deliver(self.store, {**event, "hook_event_name": "PostToolUse",
                                                                 "session_id": "other"}))
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "hook_event_name": "PostToolUse"}))
        self.assertEqual(self.store.home_summary()["response_count"], 1)
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "call_id": "call-2",
                                                                "hook_event_name": "PostToolUseFailure"}))
        self.assertEqual(self.store.home_summary()["response_count"], 0)
        self.assertNotIn(b"private prompt", self.store.path.read_bytes())

    def test_upgrade_preserves_old_device_receipts_and_pending_question_identity(self):
        event = {"hook_event_name": "PreToolUse", "session_id": "upgrade", "tool_name": "AskUserQuestion",
                 "call_id": "call", "tool_input": {"questions": [{"question": "Pick one"}]}}
        workbuddy_feedback.deliver(self.store, event, edition="workbuddy_ai")
        receiver = NotificationStore(self.root / "receiver.sqlite3", source=self.store)
        receiver.sync()
        for store in (self.store, receiver):
            with closing(store._connect()) as db, db:
                db.execute("UPDATE notifications SET source='workbuddy', launch_host=?",
                           ("workbuddy_ai" if store is self.store else None,))
        old_id = receiver.cache_records(active_only=True)[0]["cache_id"]
        for store in (self.store, receiver):
            with closing(store._connect()) as db, db:
                db.execute("PRAGMA user_version=0")
        receiver.sync()
        row, = receiver.cache_records(active_only=True)
        self.assertEqual(row["source"], "workbuddy_ai")
        self.assertTrue(receiver.dismiss_cached_response(old_id))
        self.assertEqual(self.store.cache_records(active_only=True), [])
        workbuddy_feedback.deliver(self.store, event, edition="workbuddy")
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "hook_event_name": "PostToolUse"}, edition="workbuddy_ai"))
        receiver.sync()
        row, = receiver.cache_records(active_only=True)
        self.assertEqual(row["source"], "workbuddy_desktop")

    def test_identical_ids_from_both_editions_remain_independent(self):
        event = {"hook_event_name": "PreToolUse", "session_id": "same", "tool_name": "AskUserQuestion",
                 "call_id": "same", "tool_input": {"questions": [{"question": "Pick one"}]}}
        for edition in ("workbuddy_ai", "workbuddy"):
            self.assertTrue(workbuddy_feedback.deliver(self.store, event, edition=edition))
        self.assertEqual(len(self.store.cache_records(active_only=True)), 2)
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "hook_event_name": "PostToolUse"},
                                                   edition="workbuddy_ai"))
        row, = self.store.cache_records(active_only=True)
        with patch("sys.platform", "darwin"):
            self.assertEqual(self.store.cached_notification_launch_args(row["cache_id"]), ("-b", "com.workbuddy.workbuddy"))

    def test_sdk_pre_tool_with_complete_answers_does_not_open_a_pending_request(self):
        questions = [{"question": "First private prompt"}, {"question": "Second private prompt"}]
        event = {"hook_event_name": "PreToolUse", "session_id": "session", "tool_name": "AskUserQuestion",
                 "tool_use_id": "call-1", "tool_input": {"questions": questions}}
        answered = {**event, "tool_input": {"questions": questions,
                    "answers": {"First private prompt": "One", "Second private prompt": "Two"}}}
        partial = {**event, "tool_use_id": "call-2", "tool_input": {"questions": questions,
                   "answers": {"First private prompt": "One", "Second private prompt": " "}}}
        self.assertFalse(workbuddy_feedback.deliver(self.store, answered))
        self.assertEqual(self.store.list(), [])
        self.assertTrue(workbuddy_feedback.deliver(self.store, partial))
        self.assertTrue(workbuddy_feedback.deliver(self.store, event))
        self.assertEqual(self.store.home_summary()["response_count"], 1)
        self.assertEqual(sum(row["resolved"] for row in self.store.list()), 1)

        self.assertTrue(workbuddy_feedback.deliver(self.store, {**answered, "tool_use_id": "call-2"}))
        self.assertEqual(self.store.home_summary()["response_count"], 0)
        self.assertTrue(all(row["resolved"] for row in self.store.list()))
        self.assertFalse(workbuddy_feedback.deliver(self.store, {**answered, "hook_event_name": "PostToolUse"}))
        self.assertNotIn(b"private prompt", self.store.path.read_bytes())

    def test_permission_reminder_uses_the_explicit_generation_and_stop(self):
        event = {"hook_event_name": "Notification", "notification_type": "permission_prompt",
                 "session_id": "session-a", "generation_id": "generation", "message": "private prompt"}
        self.assertTrue(workbuddy_feedback.deliver(self.store, event))
        self.assertTrue(workbuddy_feedback.deliver(self.store, event))
        self.assertTrue(workbuddy_feedback.deliver(self.store, {**event, "session_id": "session-b"}))
        self.assertFalse(workbuddy_feedback.deliver(self.store, {**event, "notification_type": "idle_prompt"}))
        self.assertFalse(workbuddy_feedback.deliver(self.store, {**event, "generation_id": None}))
        self.assertEqual(self.store.home_summary()["response_count"], 2)
        stop = {**event, "hook_event_name": "Stop", "stop_hook_active": False}
        self.assertTrue(workbuddy_feedback.deliver(self.store, stop))
        self.assertEqual(self.store.home_summary()["response_count"], 1)
        self.assertTrue(workbuddy_feedback.deliver(self.store, event))
        self.assertEqual(self.store.home_summary()["response_count"], 1)
        self.assertNotIn(b"private prompt", self.store.path.read_bytes())
