# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from mo2_vortex_bridge.windows_launcher import relaunch_with_pythonw_if_needed


class WindowsLauncherTests(unittest.TestCase):
    def test_relaunches_python_console_interpreter_using_sibling_pythonw(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            python = root / "python.exe"
            pythonw = root / "pythonw.exe"
            script = root / "Mod_Manager_Toolkit.pyw"
            python.touch()
            pythonw.touch()
            script.touch()
            popen = Mock()

            relaunched = relaunch_with_pythonw_if_needed(
                script_path=script,
                argv=["--example", "two words"],
                executable=python,
                platform_name="nt",
                popen=popen,
            )

            self.assertTrue(relaunched)
            popen.assert_called_once()
            command = popen.call_args.args[0]
            self.assertEqual(command, [str(pythonw.resolve()), str(script.resolve()), "--example", "two words"])
            self.assertEqual(popen.call_args.kwargs["cwd"], str(root.resolve()))
            self.assertTrue(popen.call_args.kwargs["close_fds"])

    def test_does_not_relaunch_when_already_running_with_pythonw(self) -> None:
        popen = Mock()
        self.assertFalse(relaunch_with_pythonw_if_needed(
            script_path="bridge.pyw", executable="pythonw.exe", platform_name="nt", popen=popen,
        ))
        popen.assert_not_called()

    def test_does_not_relaunch_on_non_windows(self) -> None:
        popen = Mock()
        self.assertFalse(relaunch_with_pythonw_if_needed(
            script_path="bridge.pyw", executable="python.exe", platform_name="posix", popen=popen,
        ))
        popen.assert_not_called()

    def test_does_not_relaunch_when_matching_pythonw_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            python = Path(temp) / "python.exe"
            python.touch()
            popen = Mock()
            self.assertFalse(relaunch_with_pythonw_if_needed(
                script_path=Path(temp) / "bridge.pyw",
                executable=python,
                platform_name="nt",
                popen=popen,
            ))
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
