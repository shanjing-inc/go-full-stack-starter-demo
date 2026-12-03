#!/usr/bin/env python3
"""验证工程命令与租约的 Go 缓存自动回收、并发保护及失败隔离。"""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import project
import runtime_cleanup as cleanup


class AutomaticCacheTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / ".tools/gocache"
        self.cache.mkdir(parents=True)
        self.go = self.root / ".tools/go/bin/go"
        self.go.parent.mkdir(parents=True)
        self.go.touch()
        for item in (
            patch.dict(os.environ, STARTER_ISOLATED_BUILD="0"),
            patch.object(cleanup, "process_references", return_value=([], [])),
            patch.object(cleanup, "disk_size", return_value=cleanup.CACHE_LIMIT + 1),
        ):
            item.start()
            self.addCleanup(item.stop)

    def test_command_checks_before_work_and_after_releasing_shared_lock(self):
        events = []
        with patch.object(
            cleanup.subprocess, "run", side_effect=lambda *a, **k: events.append("clean")
        ):
            with cleanup.cache_activity(self.root, recycle=True):
                events.append("work")
                self.assertIn("缓存锁", cleanup.clean_cache(self.root)["reason"])
        self.assertEqual(events, ["clean", "work", "clean"])

    def test_lock_only_context_does_not_start_maintenance(self):
        with patch.object(cleanup.subprocess, "run") as run:
            with cleanup.cache_activity(self.root):
                pass
        run.assert_not_called()

    def test_cleanup_failure_preserves_original_business_failure(self):
        output = io.StringIO()
        with (
            patch.object(cleanup, "disk_size", side_effect=[0, cleanup.CACHE_LIMIT + 1]),
            patch.object(cleanup.subprocess, "run", side_effect=OSError("回收失败")),
            contextlib.redirect_stdout(output),
        ):
            with self.assertRaisesRegex(RuntimeError, "业务失败"):
                with cleanup.cache_activity(self.root, recycle=True):
                    raise RuntimeError("业务失败")
        self.assertIn("回收失败", output.getvalue())

    def test_cleanup_failure_does_not_fail_successful_command(self):
        with (
            patch.object(
                cleanup.subprocess, "run", side_effect=subprocess.TimeoutExpired("go", 120)
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with cleanup.cache_activity(self.root, recycle=True):
                pass

    def test_exit_and_interrupt_keep_their_original_status(self):
        for error in (SystemExit(17), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with patch.object(cleanup.subprocess, "run") as run:
                    with self.assertRaises(type(error)) as stopped:
                        with cleanup.cache_activity(self.root, recycle=True):
                            raise error
                    self.assertIs(stopped.exception, error)
                    self.assertEqual(run.call_count, 2)

    def test_last_shared_holder_recycles_cache(self):
        with patch.object(cleanup.subprocess, "run") as run:
            with contextlib.redirect_stdout(io.StringIO()):
                with cleanup.cache_activity(self.root, recycle=True):
                    with cleanup.cache_activity(self.root, recycle=True):
                        self.assertEqual(run.call_count, 1)
                    self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_count, 2)

    def test_busy_process_defers_until_next_command_without_runtime_cooldown(self):
        state = self.root / ".runtime/cleanup-latest.json"
        state.parent.mkdir()
        cleanup.write_json(state, {"sweptAt": time.time()})
        original = state.read_bytes()
        busy = ([], [("123", "go")])
        with patch.object(cleanup.subprocess, "run") as run:
            with (
                patch.object(cleanup, "process_references", return_value=busy),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with cleanup.cache_activity(self.root, recycle=True):
                    pass
            run.assert_not_called()
            with cleanup.cache_activity(self.root, recycle=True):
                pass
            self.assertEqual(run.call_count, 2)
        self.assertEqual(state.read_bytes(), original)

    def test_isolated_child_keeps_parent_cache(self):
        with (
            patch.dict(os.environ, STARTER_ISOLATED_BUILD="1"),
            patch.object(cleanup, "clean_cache") as clean,
        ):
            with cleanup.cache_activity(self.root, recycle=True):
                pass
        clean.assert_not_called()

    def test_symlink_snapshot_keeps_parent_cache(self):
        snapshot = self.root / "snapshot"
        (snapshot / ".tools").mkdir(parents=True)
        (snapshot / ".tools/gocache").symlink_to(self.cache, target_is_directory=True)
        with patch.object(cleanup, "clean_cache") as clean:
            with cleanup.cache_activity(snapshot, recycle=True):
                pass
        clean.assert_not_called()

    def test_project_main_automatically_recycles_cache(self):
        events = []
        with (
            patch.object(project, "ROOT", self.root),
            patch.object(project, "run_project", side_effect=lambda: events.append("work")),
            patch.object(
                cleanup.subprocess, "run", side_effect=lambda *a, **k: events.append("clean")
            ),
        ):
            project.main()
        self.assertEqual(events, ["clean", "work", "clean"])

    def test_lease_finish_automatically_recycles_cache(self):
        runtime = cleanup.runtime_base(self.root) / "dev-cache-test"
        runtime.mkdir()
        with (
            patch.object(cleanup.subprocess, "run") as run,
            patch.object(cleanup, "safe_maintain"),
        ):
            lease = cleanup.RunLease(self.root, runtime, "dev")
            self.assertEqual(run.call_count, 1)
            lease.finish("stopped")
            self.assertEqual(run.call_count, 2)

    def test_limit_boundary_preserves_cache_and_cleans_only_when_exceeded(self):
        with patch.object(cleanup.subprocess, "run") as run:
            for size, expected in (
                (cleanup.CACHE_LIMIT, "保留"),
                (cleanup.CACHE_LIMIT + 1, "回收Go缓存"),
            ):
                with patch.object(cleanup, "disk_size", return_value=size):
                    result = cleanup.clean_cache(self.root, dry_run=True)
                self.assertEqual(result["action"], expected)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
