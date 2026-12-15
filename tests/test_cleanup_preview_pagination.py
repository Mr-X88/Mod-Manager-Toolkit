# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import unittest
from types import SimpleNamespace

from mo2_vortex_bridge.gui import VortexTransferApp


class FakeTree:
    def __init__(self):
        self.rows = []

    def get_children(self, _parent):
        return list(range(len(self.rows)))

    def delete(self, *_items):
        self.rows.clear()

    def insert(self, _parent, _where, *, values):
        self.rows.append(values)


class FakeVariable:
    def __init__(self):
        self.value = ""

    def set(self, value):
        self.value = value


class FakeButton:
    def __init__(self):
        self.state = None

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)


class CleanupPreviewPaginationTests(unittest.TestCase):
    def make_app_state(self, rows):
        return SimpleNamespace(
            cleanup_keep_tree=FakeTree(),
            cleanup_delete_tree=FakeTree(),
            cleanup_keep_page_var=FakeVariable(),
            cleanup_delete_page_var=FakeVariable(),
            cleanup_preview_rows={"keep": [], "delete": rows},
            cleanup_preview_pages={"keep": 0, "delete": 0},
            cleanup_preview_page_size=300,
            cleanup_preview_rendering=False,
            cleanup_preview_rendered_rows=0,
            cleanup_preview_render_total=0,
            cleanup_plan=None,
            _cleanup_widgets={
                "delete_previous_page": FakeButton(),
                "delete_next_page": FakeButton(),
            },
            _t=lambda key, **values: (
                f"Page {values['page']}/{values['pages']} · showing "
                f"{values['start']}–{values['end']} of {values['total']}"
                if key == "cleanup_page_status" else key
            ),
        )

    def test_only_one_page_is_inserted_and_next_page_is_reachable(self):
        rows = [{"name": f"entry-{index}"} for index in range(725)]
        app = self.make_app_state(rows)
        app._render_cleanup_tree_page = lambda key: VortexTransferApp._render_cleanup_tree_page(app, key)

        VortexTransferApp._render_cleanup_tree_page(app, "delete")
        self.assertEqual(len(app.cleanup_delete_tree.rows), 300)
        self.assertIn("Page 1/3", app.cleanup_delete_page_var.value)
        self.assertEqual(app._cleanup_widgets["delete_previous_page"].state, "disabled")
        self.assertEqual(app._cleanup_widgets["delete_next_page"].state, "normal")

        VortexTransferApp._change_cleanup_page(app, "delete", 1)
        self.assertEqual(len(app.cleanup_delete_tree.rows), 300)
        self.assertEqual(app.cleanup_delete_tree.rows[0][0], "entry-300")
        self.assertIn("Page 2/3", app.cleanup_delete_page_var.value)

        VortexTransferApp._change_cleanup_page(app, "delete", 1)
        self.assertEqual(len(app.cleanup_delete_tree.rows), 125)
        self.assertEqual(app.cleanup_delete_tree.rows[0][0], "entry-600")
        self.assertIn("Page 3/3", app.cleanup_delete_page_var.value)
        self.assertEqual(app._cleanup_widgets["delete_next_page"].state, "disabled")


if __name__ == "__main__":
    unittest.main()
