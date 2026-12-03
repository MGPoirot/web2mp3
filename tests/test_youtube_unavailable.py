"""Unavailable YouTube videos must skip one item, not crash a whole playlist."""
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from download_errors import is_throttle_error


def _import_youtube(get_song):
    """Import modules.youtube with its heavy/side-effectful deps stubbed."""
    stubs = {}

    init = types.ModuleType("initialize")
    init.cookie_file = None
    init.deno_bin = None
    init.ytdlp_remote_components = None
    stubs["initialize"] = init

    utils = types.ModuleType("utils")
    utils.input_is = lambda *a, **k: False
    stubs["utils"] = utils

    stubs["yt_dlp"] = types.ModuleType("yt_dlp")

    class YTMusic:
        def __init__(self, *a, **k):
            pass

        def get_song(self, video_id):
            return get_song(video_id)

    ytm = types.ModuleType("ytmusicapi")
    ytm.YTMusic = YTMusic
    stubs["ytmusicapi"] = ytm

    try:
        import requests  # noqa: F401
    except ImportError:
        req = types.ModuleType("requests")
        req.RequestException = Exception
        stubs["requests"] = req

    saved = {n: sys.modules.get(n) for n in list(stubs) + ["modules.youtube", "modules"]}
    sys.modules.update(stubs)
    sys.modules.pop("modules.youtube", None)
    pkg = types.ModuleType("modules")
    pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "src" / "modules")]
    sys.modules["modules"] = pkg
    try:
        import importlib
        return importlib.import_module("modules.youtube")
    finally:
        for n, mod in saved.items():
            if mod is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = mod


class UnavailableVideoTests(unittest.TestCase):
    def test_missing_video_details_returns_none(self):
        yt = _import_youtube(lambda vid: {"playabilityStatus": {"status": "ERROR", "reason": "Video unavailable"}})
        self.assertIsNone(yt._video_details("abcdefghijk"))
        self.assertIsNone(yt.get_description("https://www.youtube.com/watch?v=abcdefghijk",
                                             market="US", print_space=24, response="1"))

    def test_lookup_failure_returns_none(self):
        def boom(_vid):
            raise ConnectionError("offline")

        yt = _import_youtube(boom)
        self.assertIsNone(yt._video_details("abcdefghijk"))

    def test_available_video_returns_details(self):
        details = {"title": "Song", "author": "Artist", "lengthSeconds": "200"}
        yt = _import_youtube(lambda vid: {"videoDetails": details})
        self.assertEqual(yt._video_details("abcdefghijk"), details)


class ThrottleErrorTests(unittest.TestCase):
    def test_throttle_errors_are_recognised(self):
        self.assertTrue(is_throttle_error(RuntimeError("Spotify daily quota exhausted (HTTP 429). Restart tomorrow.")))
        self.assertTrue(is_throttle_error(Exception("http status: 429, code:-1 - /v1/artists/x")))
        self.assertTrue(is_throttle_error(Exception("Max Retries, reason: too many 429 error responses")))

    def test_other_errors_are_not(self):
        self.assertFalse(is_throttle_error(KeyError("videoDetails")))
        self.assertFalse(is_throttle_error(ConnectionError("accounts.spotify.com unreachable")))


if __name__ == "__main__":
    unittest.main()
