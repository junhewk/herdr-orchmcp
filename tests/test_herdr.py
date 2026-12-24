"""Herdr.layout and Herdr.label, with _json/_run patched so the real herdr is never called."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp.herdr import Herdr, HerdrError  # noqa: E402


def failed():
    return subprocess.CompletedProcess(
        args=["herdr"], returncode=1, stdout="",
        stderr=json.dumps({"error": {"code": "not_found", "message": "no such pane"}}))


class Layout(unittest.TestCase):
    def setUp(self):
        self.h = Herdr(bin_path="herdr")

    def test_returns_width_and_height_for_every_pane(self):
        answer = {"layout": {"panes": [
            {"pane_id": "w1:p1", "rect": {"x": 0, "y": 0, "width": 182, "height": 74}},
            {"pane_id": "w1:p2", "rect": {"x": 0, "y": 0, "width": 90, "height": 74}},
        ]}}
        with mock.patch.object(self.h, "_json", return_value=answer) as call:
            self.assertEqual(self.h.layout("w1:p1"), {"w1:p1": (182, 74), "w1:p2": (90, 74)})
        call.assert_called_once_with(["pane", "layout", "--pane", "w1:p1"])

    def test_returns_empty_when_the_answer_has_no_layout(self):
        with mock.patch.object(self.h, "_json", return_value={}):
            self.assertEqual(self.h.layout("w1:p1"), {})
        with mock.patch.object(self.h, "_json", return_value={"panes": []}):
            self.assertEqual(self.h.layout("w1:p1"), {})

    def test_raises_herdr_error_when_herdr_fails(self):
        with mock.patch.object(self.h, "_run", return_value=failed()):
            with self.assertRaises(HerdrError) as e:
                self.h.layout("w1:p9")
        self.assertEqual((e.exception.code, e.exception.message), ("not_found", "no such pane"))


class Timeout(unittest.TestCase):
    def test_no_answer_is_a_herdr_error(self):
        h = Herdr(bin_path="herdr")
        with mock.patch.object(h, "_run", side_effect=subprocess.TimeoutExpired("herdr", 30)):
            with self.assertRaises(HerdrError) as e:
                h.label("w1:p1", "x")
        self.assertEqual(e.exception.code, "timeout")


class Label(unittest.TestCase):
    def setUp(self):
        self.h = Herdr(bin_path="herdr")

    def test_sends_pane_rename_with_pane_and_text(self):
        with mock.patch.object(self.h, "_json", return_value={}) as call:
            self.assertIsNone(self.h.label("w1:p1", "repo w1"))
        call.assert_called_once_with(["pane", "rename", "w1:p1", "repo w1"])

    def test_raises_herdr_error_when_herdr_fails(self):
        with mock.patch.object(self.h, "_run", return_value=failed()):
            with self.assertRaises(HerdrError) as e:
                self.h.label("w1:p9", "repo w1")
        self.assertEqual((e.exception.code, e.exception.message), ("not_found", "no such pane"))


if __name__ == "__main__":
    unittest.main()
