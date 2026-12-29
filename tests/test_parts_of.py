"""Checks for which download links sync.py picks for one media item.

Run: python -I -m unittest tests/test_parts_of.py  (from the repo folder)

Cases come from the cloud's answers on 29 Dec 2026 (ids in each test's docstring).
Each test must fail on the code before the fix and pass after it.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import sync  # noqa: E402


def link(label=None, item=None, avail=True, url="https://x/y"):
    return {"label": label, "item_number": item, "available": avail, "url": url if avail else None, "type": "mp4"}


class PartsOf(unittest.TestCase):
    def test_2015_multiclip_offered_under_files_only(self):
        """MultiClipEdit, no variations, one file offered (NNgGpm31ygMv8 and three more): must be picked."""
        x = {"type": "MultiClipEdit", "id": "NNgGpm31ygMv8"}
        emb = {"files": [link(item=1)], "variations": []}
        got = sync.Sync.parts_of(x, emb)
        self.assertEqual(sorted(got), [1])

    def test_video_uses_source_variations_first(self):
        """Video (hyperlapse q6Ro1XP26aDK0): source variations are the originals; the files list is not used."""
        x = {"type": "Video", "id": "q6Ro1XP26aDK0"}
        emb = {"files": [link(item=1)], "variations": [link("source", 1), link("source", 2),
                                                       link("high_res_proxy_mp4", 1)]}
        got = sync.Sync.parts_of(x, emb)
        self.assertEqual(sorted(got), [1, 2])
        self.assertEqual(got[1]["label"], "source")

    def test_video_with_no_source_falls_back_to_files(self):
        """Video with no source variation at all: the files list is the only offer left."""
        x = {"type": "Video", "id": "t"}
        emb = {"files": [link(item=1)], "variations": [link("high_res_proxy_mp4", 1)]}
        self.assertEqual(sorted(sync.Sync.parts_of(x, emb)), [1])

    def test_nothing_offered_gives_empty(self):
        """GX010399 / GX010400: files present but not available, no variations: nothing to take."""
        x = {"type": "Video", "id": "6b2effe258f78d31690ed0d1"}
        emb = {"files": [link(item=1, avail=False)], "variations": []}
        self.assertEqual(sync.Sync.parts_of(x, emb), {})


if __name__ == "__main__":
    unittest.main()
