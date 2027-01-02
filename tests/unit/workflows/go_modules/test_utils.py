import os
import tempfile
from unittest import TestCase, skipIf

from aws_lambda_builders.workflows.go_modules.utils import is_strictly_inside


class TestIsStrictlyInside(TestCase):
    def test_child_is_inside(self):
        self.assertTrue(is_strictly_inside("base", os.path.join("base", "child")))
        self.assertTrue(is_strictly_inside("base", os.path.join("base", "a", "b")))

    def test_directory_itself_is_not_inside(self):
        self.assertFalse(is_strictly_inside("base", "base"))
        self.assertFalse(is_strictly_inside("base", os.path.join("base", ".")))

    def test_traversal_is_not_inside(self):
        self.assertFalse(is_strictly_inside("base", os.path.join("base", "..", "other")))
        self.assertFalse(is_strictly_inside("base", os.path.join("base", "a", "..", "..", "other")))

    def test_sibling_with_common_prefix_is_not_inside(self):
        self.assertFalse(is_strictly_inside(os.path.join("tmp", "a"), os.path.join("tmp", "ab", "x")))

    def test_absolute_path_elsewhere_is_not_inside(self):
        self.assertFalse(is_strictly_inside("base", os.path.join("base", os.path.abspath(os.sep))))

    @skipIf(os.name == "nt", "symlink creation needs extra privileges on Windows")
    def test_symlink_escaping_directory_is_not_inside(self):
        with tempfile.TemporaryDirectory() as base, tempfile.TemporaryDirectory() as outside:
            os.symlink(outside, os.path.join(base, "link"))
            self.assertFalse(is_strictly_inside(base, os.path.join(base, "link", "file")))
