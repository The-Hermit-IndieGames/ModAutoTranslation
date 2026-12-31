"""Tests for source and frozen application directory resolution."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from src.runtime_paths import get_application_dir


class TestRuntimePaths(unittest.TestCase):
    def test_frozen_application_uses_executable_directory(self) -> None:
        executable = Path("C:/portable/MCZhTwPackager/MCZhTwPackager.exe")
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "executable", str(executable)),
        ):
            self.assertEqual(get_application_dir(), executable.resolve().parent)

    def test_source_application_uses_project_directory(self) -> None:
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(
                get_application_dir(),
                Path(__file__).resolve().parent.parent,
            )


if __name__ == "__main__":
    unittest.main()
