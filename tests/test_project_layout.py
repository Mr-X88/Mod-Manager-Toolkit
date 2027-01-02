"""Tests that generated developer files stay out of the project root."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProjectLayoutTests(unittest.TestCase):
    def test_project_root_contains_no_generated_json_or_report_markdown(self) -> None:
        root_json = sorted(path.name for path in ROOT.glob("*.json"))
        self.assertEqual(root_json, [])
        allowed_markdown = {
            "README.md", "CHANGELOG.md", "BUILDING.md", "CONTRIBUTING.md", "FORKING.md",
            "NOTICE.md", "THIRD_PARTY_NOTICES.md",
        }
        root_markdown = {path.name for path in ROOT.glob("*.md")}
        self.assertEqual(root_markdown, allowed_markdown)

    def test_localization_worklists_are_kept_for_tests(self) -> None:
        worklist_dir = ROOT / "localization" / "worklists"
        self.assertTrue((worklist_dir / "LOCALIZATION_UI_TEXT_WORKLIST.json").is_file())
        self.assertTrue((worklist_dir / "LOCALIZATION_LONG_TEXT_WORKLIST.json").is_file())

    def test_generated_reports_are_separate_from_runtime_resources(self) -> None:
        reports = ROOT / "reports" / "localization"
        audit_json = reports / "LOCALIZATION_AUDIT.json"
        audit_markdown = reports / "LOCALIZATION_AUDIT.md"
        # Clean source releases intentionally omit generated reports. In a full
        # developer checkout, however, keep the generated pair under reports/.
        self.assertEqual(audit_json.is_file(), audit_markdown.is_file())
        self.assertFalse((ROOT / "LOCALIZATION_AUDIT.json").exists())
        self.assertFalse((ROOT / "LOCALIZATION_AUDIT.md").exists())


if __name__ == "__main__":
    unittest.main()
