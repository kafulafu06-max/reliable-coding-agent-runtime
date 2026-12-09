"""XLSX checks kept outside the repository presented to the agent."""

from io import BytesIO
import unittest

from openpyxl import load_workbook
from tablib import Databook, Dataset


class XlsxSheetNamesTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self._close_workbook)
        self.workbook = None

    def _close_workbook(self):
        if self.workbook is not None:
            self.workbook.close()

    def load_export(self, value, **options):
        self.workbook = load_workbook(
            BytesIO(value.export("xlsx", **options)), read_only=True,
        )
        return self.workbook

    def test_dataset_keeps_valid_unicode_title(self):
        workbook = self.load_export(Dataset(title="Résumé 2021"))
        self.assertEqual(workbook.sheetnames, ["Résumé 2021"])

    def test_dataset_replaces_every_forbidden_character(self):
        workbook = self.load_export(Dataset(title="Q1/\\*?:[]"))
        self.assertEqual(workbook.sheetnames, ["Q1-------"])

    def test_dataset_honors_custom_replacement(self):
        workbook = self.load_export(Dataset(title="Plan[A/B]"), invalid_char_subst="_")
        self.assertEqual(workbook.sheetnames, ["Plan_A_B_"])

    def test_title_is_truncated_after_replacement(self):
        workbook = self.load_export(Dataset(title="z" * 30 + "/extra"))
        self.assertEqual(workbook.sheetnames, ["z" * 30 + "-"])

    def test_databook_sanitizes_names_and_preserves_cells(self):
        first = Dataset((17,), headers=("count",), title="North/West")
        second = Dataset((23,), headers=("count",), title="South[East]")
        workbook = self.load_export(Databook((first, second)), invalid_char_subst="_")
        self.assertEqual(workbook.sheetnames, ["North_West", "South_East_"])
        self.assertEqual(workbook["North_West"]["A2"].value, 17)
        self.assertEqual(workbook["South_East_"]["A2"].value, 23)

    def test_databook_uses_default_replacement_and_untitled_fallback(self):
        workbook = self.load_export(Databook((Dataset(title="A:B"), Dataset())))
        self.assertEqual(workbook.sheetnames, ["A-B", "Sheet1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
