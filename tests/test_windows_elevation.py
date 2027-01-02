# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import windows_elevation


class WindowsElevationTests(unittest.TestCase):
    def test_non_windows_process_is_not_reported_as_elevated(self) -> None:
        with patch.object(windows_elevation, "os", SimpleNamespace(name="posix")):
            self.assertFalse(windows_elevation.is_process_elevated())

    def test_windows_elevation_state_is_read_only(self) -> None:
        class FakeFunction:
            argtypes = None
            restype = None

            def __call__(self):
                return 1

        fake_shell32 = SimpleNamespace(IsUserAnAdmin=FakeFunction())
        with patch.object(windows_elevation, "os", SimpleNamespace(name="nt")), \
             patch.object(windows_elevation.ctypes, "WinDLL", return_value=fake_shell32, create=True):
            self.assertTrue(windows_elevation.is_process_elevated())


if __name__ == "__main__":
    unittest.main()
