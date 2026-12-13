"""阶段1测试：运行目录分离与存储。"""
import os
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from ai_reader import capture, paths


class PathsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        os.environ[paths.ENV_CACHE_DIR] = str(Path(self._tmp.name) / "cache")
        os.environ[paths.ENV_DATA_DIR] = str(Path(self._tmp.name) / "data")
        self.addCleanup(os.environ.pop, paths.ENV_CACHE_DIR, None)
        self.addCleanup(os.environ.pop, paths.ENV_DATA_DIR, None)

    def test_layout_outside_workspace(self):
        dirs = paths.ensure_layout()
        root = paths.workspace_root()
        for name, path in dirs.items():
            self.assertTrue(path.is_dir(), name)
            self.assertFalse(paths.is_inside(path, root), f"{name} 在工作区内: {path}")

    def test_audio_and_model_dirs_are_separate(self):
        dirs = paths.ensure_layout()
        self.assertNotEqual(dirs["audio"].parent, dirs["models"].parent)
        self.assertNotEqual(dirs["audio"], dirs["models"])

    def test_rejects_workspace_paths(self):
        inside = paths.workspace_root() / "音频缓存"
        with self.assertRaises(paths.StorageError):
            paths.assert_outside_workspace(inside)

    def test_unwritable_dir_reports_error(self):
        locked = Path(self._tmp.name) / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            with self.assertRaises(paths.StorageError):
                paths.ensure_dir(locked / "sub")
        finally:
            locked.chmod(0o700)

    def test_default_layout_on_macos_is_outside_workspace(self):
        os.environ.pop(paths.ENV_CACHE_DIR)
        os.environ.pop(paths.ENV_DATA_DIR)
        try:
            self.assertFalse(paths.is_inside(paths.audio_dir(), paths.workspace_root()))
            self.assertFalse(paths.is_inside(paths.app_data_dir(), paths.workspace_root()))
            self.assertTrue(str(paths.audio_dir()).endswith("ai-listen-assistant/audio"))
        finally:
            os.environ[paths.ENV_CACHE_DIR] = str(Path(self._tmp.name) / "cache")
            os.environ[paths.ENV_DATA_DIR] = str(Path(self._tmp.name) / "data")


class StoreTest(unittest.TestCase):
    def setUp(self):
        from ai_reader.store import Store
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = Store(Path(self._tmp.name) / "store.sqlite")
        self.addCleanup(self.store.close)

    def save_item(self, item_id, **fields):
        self.store.save_content({"id": item_id, "source": "manual", "text": "合成快照",
                                 "chars": 4, "sha256": "fixture", "segments": [], **fields})

    def populate_history(self, item_id, **fields):
        self.save_item(item_id, user_question="合成问题", **fields)
        self.store.save_summary(item_id, {"conclusion": "合成结论"})
        self.store.save_progress(item_id, "full", "Serena", 3)
        self.store.save_highlight(f"highlights-{item_id}", item_id, {"speech_script": "合成听稿"})
        self.store.log_event("playback_start", item_id, voice="Serena")

    def assert_item_removed(self, item_id):
        self.assertIsNone(self.store.get_content(item_id))
        self.assertIsNone(self.store.get_summary(item_id))
        self.assertIsNone(self.store.get_progress(item_id))
        self.assertIsNone(self.store.get_highlight(f"highlights-{item_id}"))
        self.assertNotIn(item_id, [event["item_id"] for event in self.store.recent_events()])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM content_context WHERE item_id=?", (item_id,)).fetchone())

    def test_content_roundtrip(self):
        item = {"id": "c1", "source": "codex", "thread_id": "t1", "turn_id": "r1",
                "text": "你好", "chars": 2, "sha256": "abc",
                "segments": [{"index": 0, "text": "你好"}], "status": "received"}
        self.store.save_content(item)
        got = self.store.get_content("c1")
        self.assertEqual(got["text"], "你好")
        self.assertEqual(got["segments"][0]["index"], 0)

    def test_summary_and_progress(self):
        self.store.save_content({"id": "c2", "source": "manual", "text": "x",
                                 "chars": 1, "sha256": "h", "segments": []})
        self.store.save_summary("c2", {"engine": "local", "status": "ready",
                                       "conclusion": "结论", "key_points": [{"text": "a"}],
                                       "items": [], "speech_script": "稿",
                                       "covers_all_input": True, "errors": []})
        summary = self.store.get_summary("c2")
        self.assertEqual(summary["conclusion"], "结论")
        self.assertTrue(summary["covers_all_input"])
        self.store.save_progress("c2", "full", "Serena", 3)
        self.assertEqual(self.store.get_progress("c2")["segment_index"], 3)

    def test_event_log_has_no_text(self):
        self.save_item("c3")
        self.store.log_event("content_received", "c3", chars=10)
        events = self.store.recent_events()
        self.assertEqual(events[0]["type"], "content_received")
        self.assertNotIn("text", events[0]["detail"])

    def test_purge_older_than(self):
        now = time.time()
        self.populate_history("old", created_at=now - 8 * 86400)
        self.populate_history("playing", created_at=now - 8 * 86400)
        self.populate_history("new", created_at=now - 6 * 86400)
        self.assertEqual(self.store.purge_older_than(0), 0)
        self.assertEqual(self.store.purge_older_than(7, exempt_ids=("playing",)), 1)
        self.assert_item_removed("old")
        self.assertIsNotNone(self.store.get_content("new"))
        self.assertIsNotNone(self.store.get_highlight("highlights-new"))
        self.assertIsNotNone(self.store.get_content("playing"))
        self.assertIsNotNone(self.store.get_progress("playing"))
        self.assertEqual(self.store.purge_older_than(7), 1)
        self.assert_item_removed("playing")

    def test_clear_history_scrubs_linked_and_system_events(self):
        marker = "synthetic-app-history-fixture-marker"
        self.populate_history("recent", text=marker)
        self.populate_history("other")
        self.store.log_event("system_fixture")
        self.assertIn(marker.encode(), self.store.db_path.read_bytes())
        self.assertEqual(self.store.clear_history(), 2)
        self.assertEqual(self.store.list_content(), [])
        self.assertEqual(self.store.recent_events(), [])
        self.assert_item_removed("recent")
        self.assert_item_removed("other")
        self.assertNotIn(marker.encode(), self.store.db_path.read_bytes())
        self.assertEqual(self.store.clear_history(), 0)

    def test_late_writes_after_clear_do_not_restore_history(self):
        self.populate_history("removed")
        self.store.clear_history()
        self.store.save_summary("removed", {"conclusion": "迟到摘要"})
        self.store.save_progress("removed", "full", "Serena", 1)
        self.store.save_highlight("highlights-removed", "removed", {"speech_script": "迟到听稿"})
        self.store.log_event("playback_end", "removed")
        self.store.log_event("system_fixture")
        self.assert_item_removed("removed")
        self.assertEqual([event["type"] for event in self.store.recent_events()], ["system_fixture"])


class CaptureInboxStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "inbox.sqlite"
        text = "synthetic-inbox-content-marker"
        self.record = capture.ReplyRecord("codex/fixture", "turn", text, len(text),
                                          len(text.encode()), capture.digest(text), None, 0)

    def test_metadata_only_inbox_keeps_dedupe_after_promoting_suppressed_reply(self):
        with closing(capture.CaptureInbox(self.path, store_text=False)) as inbox:
            self.assertTrue(inbox.accept(self.record, suppress=True))
            self.assertTrue(inbox.accept(self.record))
            self.assertFalse(inbox.accept(self.record))
            self.assertTrue(inbox.accept(replace(self.record, turn_id="new-turn")))
            self.assertEqual(inbox.count(), 2)
            self.assertEqual(inbox.db.execute("SELECT COUNT(*) FROM replies WHERE text IS NOT NULL").fetchone()[0], 0)

    def test_redacts_legacy_text_without_reopening_accepted_turns(self):
        with closing(capture.CaptureInbox(self.path)) as legacy:
            self.assertTrue(legacy.accept(self.record))
            self.assertIn(self.record.text.encode(), self.path.read_bytes())
        with closing(capture.CaptureInbox(self.path, store_text=False)) as inbox:
            self.assertEqual(inbox.redact_history(), 1)
            self.assertEqual(inbox.redact_history(), 0)
            self.assertNotIn(self.record.text.encode(), self.path.read_bytes())
        with closing(capture.CaptureInbox(self.path, store_text=False)) as restarted:
            self.assertFalse(restarted.accept(self.record))
            self.assertEqual(restarted.count(), 1)
            with self.assertRaises(capture.CaptureError):
                restarted.accept(replace(self.record, sha256=capture.digest("冲突正文")))


if __name__ == "__main__":
    unittest.main()
