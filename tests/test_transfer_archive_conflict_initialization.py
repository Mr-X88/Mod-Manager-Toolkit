# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import inspect
import unittest

from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog


class TransferArchiveConflictInitializationTests(unittest.TestCase):
    def test_archive_conflict_set_is_initialized_before_source_manager_branch(self):
        """All source managers reach the shared MO2 import call with a defined set."""
        source = inspect.getsource(ProfileTransferDialog._transfer_worker)
        initialization = "archive_path_conflicts: set[str] = set()"
        source_branch = 'if source_manager == "MO2":'

        self.assertIn(initialization, source)
        self.assertIn(source_branch, source)
        self.assertLess(source.index(initialization), source.index(source_branch))

    def test_vortex_export_populates_the_shared_set_instead_of_replacing_it(self):
        source = inspect.getsource(ProfileTransferDialog._transfer_worker)
        self.assertIn("archive_path_conflicts_out=archive_path_conflicts", source)
        self.assertNotIn("archive_path_conflicts: set[str] = set()\n                    if archive_paths is None", source)


if __name__ == "__main__":
    unittest.main()
