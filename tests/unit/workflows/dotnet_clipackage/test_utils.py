import os
import platform
import stat
import tempfile
from unittest import TestCase, skipIf
from zipfile import ZipFile, ZipInfo

from aws_lambda_builders.workflows.dotnet_clipackage.utils import OSUtils


class TestDotnetCliPackageWorkflow(TestCase):
    def test_unzip_keeps_execute_permission_on_linux(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with tempfile.TemporaryDirectory(dir=temp_dir) as output_dir:
                test_file_name = "myFileToZip"
                path_to_file_to_zip = os.path.join(temp_dir, test_file_name)
                path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
                expected_output_file = os.path.join(output_dir, test_file_name)
                with open(path_to_file_to_zip, "a") as the_file:
                    the_file.write("Hello World!")

                # Set execute permissions on the file before zipping (won't do anything on Windows)
                st = os.stat(path_to_file_to_zip)
                os.chmod(path_to_file_to_zip, st.st_mode | stat.S_IEXEC | stat.S_IXOTH | stat.S_IXGRP)

                # Zip the file
                with ZipFile(path_to_zip_file, "w") as myzip:
                    myzip.write(path_to_file_to_zip, test_file_name)

                # Unzip the file
                OSUtils().unzip(path_to_zip_file, output_dir)
                self.assertTrue(os.path.exists(expected_output_file))

                # Assert that execute permissions are still applied
                self.assertTrue(os.access(expected_output_file, os.X_OK))

    @staticmethod
    def _symlink_info(name):
        link_info = ZipInfo(name)
        link_info.create_system = 3  # Unix
        link_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        return link_info

    def _assert_symlink_entry_not_supported(self, link_target):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            sibling_dir = os.path.join(temp_dir, "sibling")
            os.makedirs(sibling_dir)
            link_target = link_target.format(sibling_dir=sibling_dir)
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr(self._symlink_info("link"), link_target.encode("utf-8"))
                myzip.writestr("link/file.txt", "Hello World!")

            with self.assertRaisesRegex(ValueError, "Symlink entries are not supported"):
                OSUtils().unzip(path_to_zip_file, output_dir)

            self.assertFalse(os.path.lexists(os.path.join(output_dir, "link")))
            self.assertEqual(os.listdir(sibling_dir), [])

    def test_unzip_does_not_support_symlink_with_absolute_target(self):
        self._assert_symlink_entry_not_supported("{sibling_dir}")

    def test_unzip_does_not_support_symlink_with_parent_relative_target(self):
        self._assert_symlink_entry_not_supported("../sibling")

    def test_unzip_does_not_support_symlink_with_local_target(self):
        self._assert_symlink_entry_not_supported("target.txt")

    def test_unzip_empty_zip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            os.makedirs(output_dir)
            with ZipFile(path_to_zip_file, "w"):
                pass

            OSUtils().unzip(path_to_zip_file, output_dir, permission=0o755)

            self.assertEqual(os.listdir(output_dir), [])
            self.assertFalse(os.path.exists(path_to_zip_file))

    @skipIf(platform.system().lower() == "windows", "Creating symlinks requires extra privileges on Windows")
    def test_unzip_does_not_extract_through_existing_link_to_sibling_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            sibling_dir = os.path.join(temp_dir, "sibling")
            os.makedirs(output_dir)
            os.makedirs(sibling_dir)
            os.symlink(sibling_dir, os.path.join(output_dir, "lib"))
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr("lib/file.txt", "Hello World!")

            with self.assertRaisesRegex(ValueError, "outside the output directory"):
                OSUtils().unzip(path_to_zip_file, output_dir)

            self.assertEqual(os.listdir(sibling_dir), [])

    @skipIf(platform.system().lower() == "windows", "Creating symlinks requires extra privileges on Windows")
    def test_unzip_does_not_extract_onto_existing_link_to_sibling_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            sibling_file = os.path.join(temp_dir, "sibling.txt")
            os.makedirs(output_dir)
            with open(sibling_file, "w") as handle:
                handle.write("original")
            os.symlink(sibling_file, os.path.join(output_dir, "file.txt"))
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr("file.txt", "Hello World!")

            with self.assertRaisesRegex(ValueError, "outside the output directory"):
                OSUtils().unzip(path_to_zip_file, output_dir)

            with open(sibling_file) as handle:
                self.assertEqual(handle.read(), "original")

    @skipIf(platform.system().lower() == "windows", "Creating symlinks requires extra privileges on Windows")
    def test_unzip_extracts_through_existing_link_to_inner_folder(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            os.makedirs(os.path.join(output_dir, "real"))
            os.symlink("real", os.path.join(output_dir, "lib"))
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr("lib/file.txt", "Hello World!")

            OSUtils().unzip(path_to_zip_file, output_dir)

            self.assertTrue(os.path.isfile(os.path.join(output_dir, "real", "file.txt")))

    @skipIf(platform.system().lower() == "windows", "Creating symlinks requires extra privileges on Windows")
    def test_unzip_does_not_extract_through_link_to_folder_sharing_output_dir_prefix(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            prefixed_dir = os.path.join(temp_dir, "out2")
            os.makedirs(output_dir)
            os.makedirs(prefixed_dir)
            os.symlink(prefixed_dir, os.path.join(output_dir, "lib"))
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr("lib/file.txt", "Hello World!")

            with self.assertRaisesRegex(ValueError, "outside the output directory"):
                OSUtils().unzip(path_to_zip_file, output_dir)

            self.assertEqual(os.listdir(prefixed_dir), [])

    def test_unzip_places_entries_under_output_dir(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "nested", "out")
            with ZipFile(path_to_zip_file, "w") as myzip:
                myzip.writestr("../parent.txt", "x")
                myzip.writestr("/absolute.txt", "x")
                myzip.writestr("a/../../nested.txt", "x")

            OSUtils().unzip(path_to_zip_file, output_dir)

            self.assertEqual(os.listdir(os.path.join(temp_dir, "nested")), ["out"])
            self.assertTrue(os.path.isfile(os.path.join(output_dir, "parent.txt")))
            self.assertTrue(os.path.isfile(os.path.join(output_dir, "absolute.txt")))
            self.assertTrue(os.path.isfile(os.path.join(output_dir, "a", "nested.txt")))

    @skipIf(platform.system().lower() == "windows", "Unix permission bits are not applied on Windows")
    def test_unzip_applies_0o755_part_of_file_mode(self):
        modes = {
            "setuid": (0o4755, 0o755),
            "setgid": (0o2755, 0o755),
            "sticky": (0o1755, 0o755),
            "group_other_write": (0o777, 0o755),
            "regular": (0o644, 0o644),
            "executable": (0o755, 0o755),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            path_to_zip_file = os.path.join(temp_dir, "myZip.zip")
            output_dir = os.path.join(temp_dir, "out")
            with ZipFile(path_to_zip_file, "w") as myzip:
                for name, (requested_mode, _) in modes.items():
                    file_info = ZipInfo(name)
                    file_info.create_system = 3  # Unix
                    file_info.external_attr = (stat.S_IFREG | requested_mode) << 16
                    myzip.writestr(file_info, "x")

            OSUtils().unzip(path_to_zip_file, output_dir)

            for name, (_, expected_mode) in modes.items():
                actual_mode = stat.S_IMODE(os.stat(os.path.join(output_dir, name)).st_mode)
                self.assertEqual(actual_mode, expected_mode, name)
