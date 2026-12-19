"""Shot analysis cache identity."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from easyedit import shots
from easyedit.util import write_json


class ShotsCacheTest(unittest.TestCase):
    def test_cache_for_another_source_is_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "shots-trailer.json"
            write_json(cache, {"v": shots.CACHE_VERSION, "source": str(root / "a" / "trailer.mp4"),
                               "shots": [{"start": 1.0, "end": 2.0}]})
            second = root / "b" / "trailer.mp4"

            # the cache doesn't match, so analyze moves on to probing the file (which doesn't exist)
            with mock.patch.object(shots, "probe", side_effect=RuntimeError("probed")) as probe:
                with self.assertRaises(RuntimeError):
                    shots.analyze(second, cache, mock.Mock())

            probe.assert_called_once_with(second)

    def test_cache_for_the_same_source_is_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "a" / "trailer.mp4"
            cache = root / "shots-trailer.json"
            data = {"v": shots.CACHE_VERSION, "source": str(source), "shots": []}
            write_json(cache, data)

            with mock.patch.object(shots, "probe", side_effect=RuntimeError("probed")) as probe:
                self.assertEqual(shots.analyze(source, cache, mock.Mock()), data)

            probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
