"""ensure_fonts() download hygiene (issue #30)."""
import io
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from easyedit import render


class _InterruptedRead:
    def __init__(self):
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, length=-1):
        self.calls += 1
        if self.calls == 1:
            return b"partial font data" * 1000
        raise OSError("connection reset")


class EnsureFontsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / ".cache"
        self.patch_cache = mock.patch.object(render, "CACHE", self.cache)
        self.patch_cache.start()
        self.addCleanup(self.patch_cache.stop)

    def test_interrupted_download_leaves_no_cached_font(self):
        dest = self.root / "render" / "fonts"

        def interrupted_urlretrieve(url, filename=None):
            Path(filename).write_bytes(b"partial font data")
            raise OSError("connection reset")

        with mock.patch.object(
            render.urllib.request, "urlretrieve", side_effect=interrupted_urlretrieve
        ), mock.patch.object(
            render.urllib.request, "urlopen", side_effect=lambda url, timeout=None: _InterruptedRead()
        ):
            with self.assertRaises(OSError):
                render.ensure_fonts(dest)

        for name in render.FONTS:
            cached = self.cache / "fonts" / name
            self.assertFalse(cached.exists())
            self.assertFalse(cached.with_name(name + ".part").exists())

    def test_small_cached_font_is_redownloaded(self):
        dest = self.root / "render" / "fonts"
        cache_dir = self.cache / "fonts"
        cache_dir.mkdir(parents=True, exist_ok=True)
        good = b"font bytes" * 7000
        for name in render.FONTS:
            (cache_dir / name).write_bytes(b"truncated")

        with mock.patch.object(
            render.urllib.request, "urlopen", side_effect=lambda url, timeout=None: io.BytesIO(good)
        ):
            render.ensure_fonts(dest)

        for name in render.FONTS:
            self.assertEqual((cache_dir / name).read_bytes(), good)
            self.assertEqual((dest / name).read_bytes(), good)

    def test_download_uses_a_timeout(self):
        dest = self.root / "render" / "fonts"
        seen = {}

        def capturing_urlopen(url, timeout=None):
            seen["timeout"] = timeout
            return io.BytesIO(b"font bytes")

        with mock.patch.object(render.urllib.request, "urlopen", side_effect=capturing_urlopen):
            render.ensure_fonts(dest)

        self.assertIsInstance(seen["timeout"], (int, float))
        self.assertGreaterEqual(seen["timeout"], 1)


class RenderCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "template").mkdir()
        (self.root / "template/film.js").write_text("film")
        (self.root / "template/index.html").write_text("__DURATION__ __FPS__")
        self.job = self.root / "job"
        (self.job / "render").mkdir(parents=True)
        (self.job / "render/edit.js").write_text("edit")
        self.cli = self.root / "cli.mjs"
        self.cli.touch()
        self.handles = []
        self.processes = []
        self.real_killpg = getattr(render.os, "killpg", None)
        self.patches = [
            mock.patch.object(render, "ROOT", self.root),
            mock.patch.object(render, "CLI", self.cli),
            mock.patch.object(render, "PARALLEL", 2),
            mock.patch.object(render, "prepare"),
            mock.patch.object(render, "encoder", return_value=[]),
            mock.patch.object(render, "probe", return_value={"duration": 4}),
            mock.patch.object(render, "run"),
        ]
        if hasattr(render.os, "killpg"):
            self.patches.append(mock.patch.object(render.os, "killpg"))
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def launch(self, argv, **kwargs):
        self.handles.append(kwargs["stdout"])
        part = Path(argv[argv.index("--output") + 1])
        part.write_bytes(b"partial render")
        cache = Path(argv[argv.index("--frames-cache-dir") + 1])
        cache.mkdir()
        (cache / "frame").touch()
        proc = mock.Mock(pid=12345, returncode=None)
        proc.poll.side_effect = lambda: proc.returncode

        def finish(*args, **kw):
            proc.returncode = 0
            return 0

        proc.wait.side_effect = finish
        self.processes.append(proc)
        return proc

    def call_render(self):
        return render.render(self.job, {"fps": 10, "frames": 40}, self.job / "out.mp4")

    def assert_cleaned(self):
        self.assertTrue(all(handle.closed for handle in self.handles))
        self.assertEqual(list((self.job / "render").glob("section-*.html")), [])
        self.assertEqual(list((self.job / "work/sections").glob("cache-*")), [])
        self.assertTrue((self.job / "render/index.html").exists())

    def test_first_launch_failure_closes_its_log(self):
        def fail(argv, **kwargs):
            self.handles.append(kwargs["stdout"])
            raise OSError("cannot launch")

        with mock.patch.object(render.subprocess, "Popen", side_effect=fail):
            with self.assertRaisesRegex(OSError, "cannot launch"):
                self.call_render()
        self.assert_cleaned()

    def test_later_launch_failure_reaps_started_renderer(self):
        def start(argv, **kwargs):
            if self.processes:
                self.handles.append(kwargs["stdout"])
                raise OSError("second launch failed")
            return self.launch(argv, **kwargs)

        with mock.patch.object(render.subprocess, "Popen", side_effect=start):
            with self.assertRaisesRegex(OSError, "second launch failed"):
                self.call_render()
        self.assert_cleaned()
        self.processes[0].wait.assert_called()

    def test_keyboard_interrupt_reaps_all_started_renderers(self):
        def start(argv, **kwargs):
            proc = self.launch(argv, **kwargs)
            if len(self.processes) == 1:
                finish = proc.wait.side_effect
                calls = 0

                def interrupt_once(*args, **kw):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise KeyboardInterrupt
                    return finish(*args, **kw)

                proc.wait.side_effect = interrupt_once
            return proc

        with mock.patch.object(render.subprocess, "Popen", side_effect=start):
            with self.assertRaises(KeyboardInterrupt):
                self.call_render()
        self.assert_cleaned()
        for proc in self.processes:
            self.assertIsNotNone(proc.returncode)

    def test_nonzero_exit_preserves_log_tail_and_reaps_other_sections(self):
        def start(argv, **kwargs):
            proc = self.launch(argv, **kwargs)
            if len(self.processes) == 1:
                kwargs["stdout"].write("renderer failure detail")
                kwargs["stdout"].flush()

                def fail(*args, **kw):
                    proc.returncode = 3
                    return 3

                proc.wait.side_effect = fail
            return proc

        with mock.patch.object(render.subprocess, "Popen", side_effect=start):
            with self.assertRaisesRegex(SystemExit, "hyperframes render failed:\nrenderer failure detail"):
                self.call_render()
        self.assert_cleaned()
        self.assertFalse((self.job / "work/sections/section-0-20.mp4").exists())
        for proc in self.processes:
            self.assertIsNotNone(proc.returncode)

    def test_success_keeps_sections_for_mux(self):
        with mock.patch.object(render.subprocess, "Popen", side_effect=self.launch):
            self.call_render()
        self.assert_cleaned()
        self.assertEqual(len(list((self.job / "work/sections").glob("section-*.mp4"))), 2)

    def test_windows_cleanup_uses_taskkill_tree_and_falls_back_to_kill(self):
        part = self.root / "partial.mp4"
        part.touch()
        proc = mock.Mock(pid=12345)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("renderer", 5), 0]
        with mock.patch.object(render.os, "name", "nt"):
            render._stop_renderer(proc, part)
        render.run.assert_called_once_with(
            ["taskkill", "/PID", "12345", "/T", "/F"], check=False,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        proc.kill.assert_called_once()
        self.assertEqual(proc.wait.call_count, 2)
        self.assertFalse(part.exists())

    @unittest.skipUnless(hasattr(render.os, "killpg"), "POSIX process groups required")
    def test_launch_failure_kills_a_real_renderer_and_its_stubborn_child(self):
        ready = self.root / "child.pid"
        child_code = (
            "import os,signal,sys,time; from pathlib import Path; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
        )
        parent_code = (
            "import subprocess,sys,time; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]); "
            "time.sleep(60)"
        )
        popen = subprocess.Popen
        started = []

        def launch(argv, **kwargs):
            self.handles.append(kwargs["stdout"])
            if started:
                raise OSError("second launch failed")
            proc = popen([sys.executable, "-c", parent_code, child_code, str(ready)], **kwargs)
            started.append(proc)
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists(), "child failed to start")
            return proc

        try:
            with mock.patch.object(render.os, "killpg", self.real_killpg), \
                    mock.patch.object(render.subprocess, "Popen", side_effect=launch):
                with self.assertRaisesRegex(OSError, "second launch failed"):
                    self.call_render()
            self.assert_cleaned()
            self.assertIsNotNone(started[0].poll())
            deadline = time.monotonic() + 5
            while True:
                state = subprocess.run(
                    ["ps", "-o", "stat=", "-p", ready.read_text()],
                    capture_output=True, text=True).stdout.strip()
                if not state or state.startswith("Z") or time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
            self.assertTrue(not state or state.startswith("Z"), f"child still running: {state}")
        finally:
            for proc in started:
                try:
                    self.real_killpg(proc.pid, render.signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


if __name__ == "__main__":
    unittest.main()
