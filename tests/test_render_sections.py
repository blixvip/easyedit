"""Section rendering, reuse (issue #32), and cleanup on failure/interrupt (issue #49)."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from easyedit import render


class _FakeProc:
    def __init__(self, code=0, wait_exc=None, ignore_term=False):
        self.pid, self._code, self._exc, self._ignore_term = 4321, code, wait_exc, ignore_term
        self.returncode, self.terminated, self.killed, self.waited = None, False, False, 0

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if not self._ignore_term:
            self.returncode = -15

    def kill(self):
        self.killed, self.returncode = True, -9

    def wait(self, timeout=None):
        self.waited += 1
        if self._exc is not None:
            exc, self._exc = self._exc, None
            raise exc
        if timeout is not None and self.returncode is None:
            raise subprocess.TimeoutExpired("node", timeout)
        if self.returncode is None:
            self.returncode = self._code
        return self.returncode


class SectionReuseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.job = Path(self.temp.name) / "job"
        rd = self.job / "render"
        rd.mkdir(parents=True)
        (rd / "edit.js").write_text("window.EDIT={};", encoding="utf-8")
        self.edit = {"fps": 30, "frames": 240}
        self.cli = Path(self.temp.name) / "hyperframes.mjs"
        self.cli.write_text("", encoding="utf-8")
        self.calls = []

    def tearDown(self):
        self.temp.cleanup()

    def _fake_popen(self, cmd, **kwargs):
        self.calls.append(cmd)
        Path(cmd[cmd.index("--output") + 1]).write_bytes(b"section")
        return _FakeProc()

    def _render(self, quality, fake_popen=None):
        before = len(self.calls)
        patches = [
            mock.patch.object(render, "CLI", self.cli),
            mock.patch.object(render, "prepare"),
            mock.patch.object(render.subprocess, "Popen", side_effect=fake_popen or self._fake_popen),
            mock.patch.object(render, "encoder", return_value=[]),
            mock.patch.object(render, "run"),
            mock.patch.object(render, "probe", return_value={"duration": 8.0}),
            mock.patch.object(render, "log"),
        ]
        for p in patches:
            p.start()
        try:
            render.render(self.job, self.edit, self.job / "out.mp4", quality=quality)
        finally:
            for p in patches:
                p.stop()
        return len(self.calls) - before

    def test_quality_change_rerenders_sections(self):
        first = self._render("draft")
        self.assertEqual(first, 2)
        # Make the draft sections newer than every source file, so an mtime-only check would reuse them.
        future = time.time() + 3600
        for part in (self.job / "work" / "sections").glob("section-*.mp4"):
            os.utime(part, (future, future))
        second = self._render("high")
        self.assertEqual(second, 2, "sections reused after quality changed from draft to high")
        third = self._render("high")
        self.assertEqual(third, 0)

    def test_launch_failure_cleans_up_started_section_and_handles(self):
        handles, proc0 = [], _FakeProc()

        def fake_popen(cmd, **kw):
            handles.append(kw["stdout"])
            if len(handles) == 1:
                Path(cmd[cmd.index("--frames-cache-dir") + 1]).mkdir(parents=True, exist_ok=True)
                Path(cmd[cmd.index("--output") + 1]).write_bytes(b"partial")
                return proc0
            raise OSError("spawn failed")

        with mock.patch("sys.platform", "linux"), self.assertRaises(OSError):
            self._render("draft", fake_popen)

        work = self.job / "work" / "sections"
        self.assertTrue(proc0.terminated and proc0.waited >= 1)
        self.assertEqual([fh.closed for fh in handles], [True, True])
        self.assertEqual(list((self.job / "render").glob("section-*.html")), [])
        self.assertFalse((work / "cache-0").exists())
        self.assertEqual(list(work.glob("section-*.mp4")), [])

    def test_keyboard_interrupt_stops_remaining_and_keeps_finished_section(self):
        handles, proc0 = [], _FakeProc(code=0)
        proc1 = _FakeProc(wait_exc=KeyboardInterrupt(), ignore_term=True)

        def fake_popen(cmd, **kw):
            handles.append(kw["stdout"])
            Path(cmd[cmd.index("--frames-cache-dir") + 1]).mkdir(parents=True, exist_ok=True)
            Path(cmd[cmd.index("--output") + 1]).write_bytes(b"data")
            return proc0 if len(handles) == 1 else proc1

        with mock.patch("sys.platform", "linux"), self.assertRaises(KeyboardInterrupt):
            self._render("draft", fake_popen)

        work = self.job / "work" / "sections"
        self.assertTrue(proc1.terminated and proc1.killed and proc1.waited >= 2)
        self.assertEqual([fh.closed for fh in handles], [True, True])
        self.assertEqual(list((self.job / "render").glob("section-*.html")), [])
        self.assertFalse((work / "cache-1").exists())
        self.assertEqual([p.name for p in work.glob("section-*.mp4")], ["section-0-120.mp4"])

    def test_nonzero_exit_keeps_system_exit_with_log_tail(self):
        handles = []

        def fake_popen(cmd, **kw):
            fh = kw["stdout"]
            handles.append(fh)
            Path(cmd[cmd.index("--output") + 1]).write_bytes(b"data")
            if len(handles) == 1:
                fh.write("boom: renderer crashed\n")
                fh.flush()
                return _FakeProc(code=1)
            return _FakeProc(code=0)

        with self.assertRaises(SystemExit) as ctx:
            self._render("draft", fake_popen)

        self.assertIn("hyperframes render failed:", str(ctx.exception))
        self.assertIn("boom: renderer crashed", str(ctx.exception))
        self.assertEqual([fh.closed for fh in handles], [True, True])
        self.assertEqual([p.name for p in (self.job / "work" / "sections").glob("section-*.mp4")],
                         ["section-120-240.mp4"])

    def test_windows_stop_uses_taskkill(self):
        proc = _FakeProc()
        proc.returncode = 0
        with mock.patch("sys.platform", "win32"), mock.patch.object(render, "run") as run_mock:
            render._stop(proc)
        run_mock.assert_called_once_with(
            ["taskkill", "/T", "/F", "/PID", "4321"], check=False, capture_output=True
        )
        self.assertEqual(proc.waited, 1)


if __name__ == "__main__":
    unittest.main()
