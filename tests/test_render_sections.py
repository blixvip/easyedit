"""Section reuse must follow quality, fps and template content, not just mtimes (issue #32)."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from easyedit import render


class _FakeProc:
    def wait(self):
        return 0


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

    def _render(self, quality):
        before = len(self.calls)
        patches = [
            mock.patch.object(render, "CLI", self.cli),
            mock.patch.object(render, "prepare"),
            mock.patch.object(render.subprocess, "Popen", side_effect=self._fake_popen),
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


if __name__ == "__main__":
    unittest.main()
