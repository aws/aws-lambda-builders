import io
import os
import platform
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path

from unittest import TestCase, skipIf
from unittest.mock import patch, Mock, MagicMock

from aws_lambda_builders import utils
from aws_lambda_builders.utils import decode, which


class Test_create_symlink_or_copy(TestCase):
    @patch("aws_lambda_builders.utils.os")
    @patch("aws_lambda_builders.utils.copytree")
    def test_must_create_symlink_with_absolute_path(self, patched_copy_tree, patched_os):
        source_path = "source/path"
        destination_path = "destination/path"

        p = MagicMock()
        p.return_value = False

        with patch("aws_lambda_builders.utils.Path.is_symlink", p):
            utils.create_symlink_or_copy(source_path, destination_path)

        patched_os.symlink.assert_called_with(Path(source_path).absolute(), Path(destination_path).absolute())
        patched_copy_tree.assert_not_called()

    @patch("aws_lambda_builders.utils.Path")
    @patch("aws_lambda_builders.utils.os")
    @patch("aws_lambda_builders.utils.copytree")
    def test_must_copy_if_symlink_fails(self, patched_copy_tree, pathced_os, patched_path):
        pathced_os.symlink.side_effect = OSError("Unable to create symlink")
        # Without this the mocked Path makes the already-a-symlink branch truthy and the function
        # returns before it ever calls os.symlink.
        patched_path.return_value.exists.return_value = False

        source_path = "source/path"
        destination_path = "destination/path"
        utils.create_symlink_or_copy(source_path, destination_path)

        pathced_os.symlink.assert_called_once()
        patched_copy_tree.assert_called_with(source_path, destination_path)

    @patch("aws_lambda_builders.utils.Path")
    @patch("aws_lambda_builders.utils.os")
    @patch("aws_lambda_builders.utils.copytree")
    def test_must_not_copy_when_symlink_succeeds(self, patched_copy_tree, pathced_os, patched_path):
        # As above: without this the already-a-symlink early return is taken and os.symlink is never reached.
        patched_path.return_value.exists.return_value = False

        source_path = "source/path"
        destination_path = "destination/path"
        utils.create_symlink_or_copy(source_path, destination_path)

        pathced_os.symlink.assert_called_once()
        patched_copy_tree.assert_not_called()

    def test_falls_back_to_copying_a_top_level_file(self):
        # A dependencies directory holds files as well as packages, and copytree cannot copy a file.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "six.py")
            source.write_text("body")
            destination = Path(tmp, "artifacts", "six.py")

            with patch("aws_lambda_builders.utils.os.symlink", side_effect=OSError("privilege not held")):
                utils.create_symlink_or_copy(str(source), str(destination))

            self.assertTrue(destination.is_file())
            self.assertEqual(destination.read_text(), "body")

    def test_falls_back_to_copying_a_package_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "somepkg")
            source.mkdir()
            (source / "__init__.py").write_text("body")
            destination = Path(tmp, "artifacts", "somepkg")

            with patch("aws_lambda_builders.utils.os.symlink", side_effect=OSError("privilege not held")):
                utils.create_symlink_or_copy(str(source), str(destination))

            self.assertTrue(destination.is_dir())
            self.assertEqual((destination / "__init__.py").read_text(), "body")

    def test_fallback_skips_a_source_that_does_not_exist(self):
        # maintain_symlinks passes raw os.readlink() output, which is often relative to the link
        # rather than the CWD (npm's node_modules/.bin entries), so the fallback must skip it.
        with tempfile.TemporaryDirectory() as tmp:
            destination = Path(tmp, "artifacts", "tsc")

            with patch("aws_lambda_builders.utils.os.symlink", side_effect=OSError("privilege not held")):
                utils.create_symlink_or_copy("../typescript/bin/tsc", str(destination))

            self.assertFalse(destination.exists())

    def test_fallback_does_not_copy_through_a_dangling_destination_link(self):
        # A dangling link at the destination is not exists(), so the already-a-symlink guard misses
        # it and os.symlink raises FileExistsError. The fallback must not then copy through it.
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "six.py")
            source.write_text("body")
            outside = Path(tmp, "outside.txt")
            destination = Path(tmp, "artifacts", "six.py")
            destination.parent.mkdir()
            destination.symlink_to(str(outside))

            utils.create_symlink_or_copy(str(source), str(destination))

            self.assertFalse(outside.exists(), "copy followed a dangling link outside the destination tree")
            self.assertFalse(destination.is_symlink())
            self.assertEqual(destination.read_text(), "body")


class Test_copytree(TestCase):
    def test_does_not_write_through_a_symlinked_destination(self):
        """A linking build leaves symlinks into the shared dependencies directory. Copying the
        source tree over a colliding name must stay inside the destination tree rather than
        following the link and mutating a cache that later builds reuse."""
        with tempfile.TemporaryDirectory() as tmp:
            deps = Path(tmp, "deps", "requests")
            deps.mkdir(parents=True)
            (deps / "__init__.py").write_text("dependency")

            artifacts = Path(tmp, "artifacts")
            artifacts.mkdir()
            os.symlink(str(deps), str(artifacts / "requests"))

            source = Path(tmp, "source", "requests")
            source.mkdir(parents=True)
            (source / "my_helper.py").write_text("user code")

            utils.copytree(str(Path(tmp, "source")), str(artifacts))

            self.assertFalse((deps / "my_helper.py").exists(), "source leaked into the dependencies directory")
            self.assertFalse((artifacts / "requests").is_symlink())
            self.assertEqual((artifacts / "requests" / "my_helper.py").read_text(), "user code")
            self.assertEqual((artifacts / "requests" / "__init__.py").read_text(), "dependency")

    def test_does_not_write_through_a_symlinked_file_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            deps = Path(tmp, "deps")
            deps.mkdir()
            (deps / "six.py").write_text("dependency")

            artifacts = Path(tmp, "artifacts")
            artifacts.mkdir()
            os.symlink(str(deps / "six.py"), str(artifacts / "six.py"))

            source = Path(tmp, "source")
            source.mkdir()
            (source / "six.py").write_text("user code")

            utils.copytree(str(source), str(artifacts))

            self.assertEqual(
                (deps / "six.py").read_text(), "dependency", "source leaked into the dependencies directory"
            )
            self.assertFalse((artifacts / "six.py").is_symlink())
            self.assertEqual((artifacts / "six.py").read_text(), "user code")

    def test_does_not_create_a_file_through_a_dangling_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp, "outside", "six.py")
            outside.parent.mkdir()

            artifacts = Path(tmp, "artifacts")
            artifacts.mkdir()
            os.symlink(str(outside), str(artifacts / "six.py"))

            source = Path(tmp, "source")
            source.mkdir()
            (source / "six.py").write_text("user code")

            utils.copytree(str(source), str(artifacts))

            self.assertFalse(outside.exists(), "copy followed a dangling link outside the destination tree")
            self.assertEqual((artifacts / "six.py").read_text(), "user code")


class TestDecode(TestCase):
    def test_does_not_crash_non_utf8_encoding(self):
        message = "hello\n\n ß".encode("iso-8859-1")
        # Windows will decode this string as expected, *nix systems won't
        expected_message = "hello\n\n ß" if platform.system().lower() == "windows" else "hello\n\n �"
        response = decode(message)
        self.assertEqual(response, expected_message)

    def test_is_able_to_decode_non_utf8_encoding(self):
        message = "hello\n\n ß".encode("iso-8859-1")
        response = decode(message, "iso-8859-1")
        self.assertEqual(response, "hello\n\n ß")

    def test_succeeds_with_utf8_encoding(self):
        message = "hello".encode("utf-8")
        response = decode(message)
        self.assertEqual(response, "hello")


@patch.dict("aws_lambda_builders.utils.os.environ", {}, clear=True)
@patch("aws_lambda_builders.utils.sys._xoptions", {})
@patch("aws_lambda_builders.utils.locale")
class TestDecodeLocaleEncoding(TestCase):
    LATIN1 = "hello\n\n ß".encode("iso-8859-1")
    UTF8 = "café ✓".encode("utf-8")

    def test_uses_locale_encoding(self, mock_locale):
        mock_locale.getencoding.return_value = "iso-8859-1"
        self.assertEqual(decode(self.LATIN1), "hello\n\n ß")

    def test_uses_locale_encoding_when_utf8_mode_is_on_by_default(self, mock_locale):
        # Python 3.15 enables UTF-8 mode by default (PEP 686): getpreferredencoding() reports
        # utf-8 while the locale (and the output of external tools) still uses another encoding
        mock_locale.getpreferredencoding.return_value = "utf-8"
        mock_locale.getencoding.return_value = "cp1252"
        self.assertEqual(decode(self.LATIN1), "hello\n\n ß")

    def test_ascii_c_locale_decodes_as_utf8(self, mock_locale):
        # C/POSIX locale: Python auto-enables UTF-8 mode (PEP 540) and the locale encoding is ASCII
        for ascii_name in ("ANSI_X3.4-1968", "US-ASCII", "ascii"):
            with self.subTest(ascii_name):
                mock_locale.getencoding.return_value = ascii_name
                self.assertEqual(decode(self.UTF8), "café ✓")

    def test_explicit_pythonutf8_env_decodes_as_utf8(self, mock_locale):
        mock_locale.getencoding.return_value = "cp1252"
        with patch.dict("aws_lambda_builders.utils.os.environ", {"PYTHONUTF8": "1"}):
            self.assertEqual(decode(self.UTF8), "café ✓")

    def test_pythonutf8_disabled_uses_locale_encoding(self, mock_locale):
        mock_locale.getencoding.return_value = "cp1252"
        with patch.dict("aws_lambda_builders.utils.os.environ", {"PYTHONUTF8": "0"}):
            self.assertEqual(decode(self.LATIN1), "hello\n\n ß")

    def test_explicit_x_utf8_option_decodes_as_utf8(self, mock_locale):
        mock_locale.getencoding.return_value = "cp1252"
        for value in (True, "1"):
            with self.subTest(value), patch("aws_lambda_builders.utils.sys._xoptions", {"utf8": value}):
                self.assertEqual(decode(self.UTF8), "café ✓")

    def test_unknown_locale_encoding_decodes_as_utf8(self, mock_locale):
        mock_locale.getencoding.return_value = "not-a-real-codec"
        self.assertEqual(decode(self.UTF8), "café ✓")

    def test_falls_back_to_preferred_encoding_without_getencoding(self, mock_locale):
        # locale.getencoding() only exists on Python 3.11+
        del mock_locale.getencoding
        mock_locale.getpreferredencoding.return_value = "iso-8859-1"
        self.assertEqual(decode(self.LATIN1), "hello\n\n ß")


class TestIsWithinDirectory(TestCase):
    def test_target_inside_directory(self):
        self.assertTrue(utils._is_within_directory("/my/path", "/my/path/file"))

    def test_directory_is_within_itself(self):
        self.assertTrue(utils._is_within_directory("/my/path", "/my/path"))

    def test_target_outside_directory(self):
        self.assertFalse(utils._is_within_directory("/my/path", "/another/path/file"))

    def test_sibling_directory_sharing_name_prefix_is_not_within(self):
        # "/my/pathological" shares a string prefix with "/my/path" but is not inside it
        self.assertFalse(utils._is_within_directory("/my/path", "/my/pathological/file"))

    def test_escaping_with_parent_reference_is_not_within(self):
        self.assertFalse(utils._is_within_directory("/my/path", "/my/path/../other/file"))

    @patch("aws_lambda_builders.utils.os.path.commonpath", side_effect=ValueError("different drives"))
    def test_paths_on_different_drives_are_not_within(self, _):
        self.assertFalse(utils._is_within_directory("C:\\my\\path", "D:\\file"))


class TestExtractTarfileWithoutDataFilter(TestCase):
    """Runs extract_tarfile as on Pythons without tarfile.data_filter (< 3.10.12 / 3.11.4)."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.unpack_dir = root / "unpack"
        self.outside_dir = root / "outside"
        self.unpack_dir.mkdir()
        self.outside_dir.mkdir()
        self.tar_path = str(root / "test.tar")

        # Take the fallback path, and make newer Pythons extract without any filter (as old Pythons do),
        # so only the fallback's own checks are exercised.
        data_filter_patch = patch("aws_lambda_builders.utils._has_tar_data_filter", return_value=False)
        data_filter_patch.start()
        self.addCleanup(data_filter_patch.stop)
        no_filter = getattr(tarfile, "fully_trusted_filter", None)
        filter_patch = patch.object(tarfile.TarFile, "extraction_filter", staticmethod(no_filter), create=True)
        filter_patch.start()
        self.addCleanup(filter_patch.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _write_tar(self, *members):
        with tarfile.open(self.tar_path, "w") as tar:
            for info, data in members:
                tar.addfile(info, io.BytesIO(data) if data is not None else None)

    @staticmethod
    def _file(name, data=b"x"):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        return info, data

    @staticmethod
    def _link(name, target, link_type=tarfile.SYMTYPE):
        info = tarfile.TarInfo(name)
        info.type = link_type
        info.linkname = target
        return info, None

    def test_extracts_regular_files(self):
        self._write_tar(self._file("a.txt", b"a"), self._file("dir/b.txt", b"b"))

        utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertEqual((self.unpack_dir / "a.txt").read_bytes(), b"a")
        self.assertEqual((self.unpack_dir / "dir" / "b.txt").read_bytes(), b"b")

    def test_rejects_symlink_pointing_outside(self):
        self._write_tar(self._link("link", "../outside"))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertFalse(os.path.lexists(self.unpack_dir / "link"))

    def test_rejects_symlink_with_absolute_target(self):
        self._write_tar(self._link("link", str(self.outside_dir)))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

    def test_rejects_write_through_symlink_pointing_outside(self):
        self._write_tar(self._link("link", "../outside"), self._file("link/file.txt"))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertEqual(os.listdir(self.outside_dir), [])

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_rejects_symlink_retargeted_outside_by_a_later_member(self):
        # 'a' resolves inside while 'b' does not exist yet; 'b -> .' then makes it point outside
        self._write_tar(self._link("a", "b/../outside"), self._link("b", "."))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertFalse(os.path.lexists(self.unpack_dir / "a"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_rejects_nested_symlink_retargeted_outside_by_later_members(self):
        self._write_tar(
            self._link("a", "b/c/d/../../../outside"),
            self._link("b", "."),
            self._link("c", "."),
            self._link("d", "."),
        )

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertFalse(os.path.lexists(self.unpack_dir / "a"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_allows_symlink_chain_that_stays_inside(self):
        self._write_tar(self._file("sub/file.txt"), self._link("a", "b/file.txt"), self._link("b", "sub"))

        utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertEqual((self.unpack_dir / "a").read_bytes(), b"x")

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_keeps_links_already_in_unpack_dir(self):
        os.symlink(str(self.outside_dir), str(self.unpack_dir / "existing"))
        self._write_tar(self._file("file.txt"))

        utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertTrue(os.path.islink(self.unpack_dir / "existing"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_removes_retargeted_symlink_when_a_later_member_is_rejected(self):
        fifo = tarfile.TarInfo("p")
        fifo.type = tarfile.FIFOTYPE
        for later in [self._file("a/file.txt"), (fifo, None)]:
            with self.subTest(later=later[0].name):
                self._write_tar(self._link("a", "b/../outside"), self._link("b", "."), later)

                with self.assertRaises(tarfile.ExtractError):
                    utils.extract_tarfile(self.tar_path, self.unpack_dir)

                self.assertFalse(os.path.lexists(self.unpack_dir / "a"))
                self.assertEqual(os.listdir(self.outside_dir), [])
                for name in os.listdir(self.unpack_dir):
                    os.unlink(self.unpack_dir / name)

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_rejects_hardlink_to_symlink(self):
        # A dangling symlink makes tarfile extract the hardlink 'h' as a copy of the symlink, with the same
        # relative target read from h's own directory, and then set h's mode and mtime through it.
        secret = self.outside_dir / "secret"
        secret.write_bytes(b"s")
        os.chmod(secret, 0o600)
        os.utime(secret, (1000000000, 1000000000))
        hardlink, _ = self._link("h", "a", link_type=tarfile.LNKTYPE)
        hardlink.mode = 0o777
        hardlink.mtime = 1234567890
        cases = {
            "retargeted": ("a", [self._link("a", "b/../outside/secret"), (hardlink, None), self._link("b", ".")]),
            "other_directory": ("x/a", [self._link("x/a", "../outside/secret"), (hardlink, None)]),
            # tarfile normalizes the hardlink target when it looks up the member to copy
            "dotdot_after_missing": ("y/../x/a", [self._link("x/a", "../outside/secret"), (hardlink, None)]),
        }
        for case, (linkname, members) in cases.items():
            with self.subTest(case=case):
                hardlink.linkname = linkname
                self._write_tar(*members)

                with self.assertRaises(tarfile.ExtractError):
                    utils.extract_tarfile(self.tar_path, self.unpack_dir)

                self.assertFalse(os.path.lexists(self.unpack_dir / "h"))
                self.assertEqual((secret.stat().st_mode & 0o777, secret.stat().st_mtime), (0o600, 1000000000))
                shutil.rmtree(self.unpack_dir)
                self.unpack_dir.mkdir()

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_removes_every_retargeted_symlink_when_a_name_repeats(self):
        self._write_tar(
            self._link("a", "b/../outside"),
            self._link("a", "b/../outside"),
            self._link("c", "b/../outside"),
            self._link("b", "."),
        )

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertFalse(os.path.lexists(self.unpack_dir / "a"))
        self.assertFalse(os.path.lexists(self.unpack_dir / "c"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_keeps_existing_link_named_like_a_member_that_was_not_extracted(self):
        os.symlink(str(self.outside_dir), str(self.unpack_dir / "keep"))
        fifo = tarfile.TarInfo("p")
        fifo.type = tarfile.FIFOTYPE
        self._write_tar((fifo, None), self._link("keep", "file.txt"))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertTrue(os.path.islink(self.unpack_dir / "keep"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_rejects_directory_member_that_could_become_a_symlink(self):
        # extractall sets directory modes and times last, following symlinks; 'b -> .' retargets 'a'
        # to ../outside before that pass
        (self.outside_dir / "d").mkdir()

        def directory(name):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o700
            return info, None

        cases = {
            "at_link": (
                self.outside_dir,
                [self._link("a", "b/../outside"), directory("a"), self._link("b", ".")],
            ),
            # a later symlink member replaces the regular file 'a'
            "over_file": (
                self.outside_dir,
                [self._file("a"), directory("a"), self._link("a", "b/../outside"), self._link("b", ".")],
            ),
            # 'a' points at an existing directory when 'a/d' is extracted, and is replaced afterwards
            "under_link": (
                self.outside_dir / "d",
                [
                    self._file("sub/d/f"),
                    self._link("a", "sub"),
                    directory("a/d"),
                    self._link("a", "b/../outside"),
                    self._link("b", "."),
                ],
            ),
        }
        for case, (outside_target, members) in cases.items():
            with self.subTest(case=case):
                before = os.stat(outside_target)
                self._write_tar(*members)

                with self.assertRaises(tarfile.ExtractError):
                    utils.extract_tarfile(self.tar_path, self.unpack_dir)

                after = os.stat(outside_target)
                self.assertEqual((after.st_mode, after.st_mtime), (before.st_mode, before.st_mtime))
                shutil.rmtree(self.unpack_dir)
                self.unpack_dir.mkdir()

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_removes_existing_link_replaced_by_one_that_resolves_outside(self):
        (self.unpack_dir / "sub").mkdir()
        os.symlink("sub", str(self.unpack_dir / "p"))
        self._write_tar(self._link("p", "b/../outside"), self._link("b", "."))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertFalse(os.path.lexists(self.unpack_dir / "p"))

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_recheck_does_not_follow_links_out_of_unpack_dir(self):
        # 'x' is created under another spelling, 'x/editor' is written while 'x -> sub', then 'x' is retargeted
        # outside and the spelling 'sub2/../x' stops naming 'x'. The recheck must not reach outside/editor.
        os.symlink(str(self.outside_dir / "elsewhere"), str(self.outside_dir / "editor"))
        self._write_tar(
            self._file("sub/f"),
            self._link("sub2", "sub"),
            self._link("sub2/../x", "sub"),
            self._file("x/editor"),
            self._link("x", "y/../outside"),
            self._link("y", "."),
            self._link("sub2", "sub/missing"),
        )

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertTrue(os.path.islink(self.outside_dir / "editor"))
        self.assertFalse(os.path.lexists(self.unpack_dir / "x"))

    def test_rejects_hardlink_pointing_outside(self):
        self._write_tar(self._link("hard", "../outside/secret", link_type=tarfile.LNKTYPE))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

    def test_rejects_absolute_member_name(self):
        self._write_tar(self._file(str(self.outside_dir / "file.txt")))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

        self.assertEqual(os.listdir(self.outside_dir), [])

    def test_rejects_fifo_member(self):
        info = tarfile.TarInfo("fifo")
        info.type = tarfile.FIFOTYPE
        self._write_tar((info, None))

        with self.assertRaises(tarfile.ExtractError):
            utils.extract_tarfile(self.tar_path, self.unpack_dir)

    @skipIf(platform.system().lower() == "windows", "creating symlinks needs extra privileges on Windows")
    def test_allows_symlink_inside_unpack_dir(self):
        self._write_tar(self._file("dir/target.txt", b"t"), self._link("dir/link", "target.txt"))

        utils.extract_tarfile(self.tar_path, self.unpack_dir)

        link = self.unpack_dir / "dir" / "link"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.read_bytes(), b"t")


class TestWhich(TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.working_dir = root / "working"
        self.path_dir = root / "bin"
        self.working_dir.mkdir()
        self.path_dir.mkdir()
        self.original_cwd = os.getcwd()
        os.chdir(self.working_dir)

    def tearDown(self):
        os.chdir(self.original_cwd)
        self.temp_dir.cleanup()

    @staticmethod
    def _create_executable(path):
        path.write_text("")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)

    @staticmethod
    def _tool_file_and_env():
        """
        Return the file name that which("tool") looks for on this platform, and the environment it needs.
        On Windows, which() only tries the name with each PATHEXT extension.
        """
        if sys.platform == "win32":
            return "tool.CMD", {"PATHEXT": os.pathsep.join([".EXE", ".CMD"])}
        return "tool", {}

    @patch("aws_lambda_builders.utils.sys")
    def test_windows_lookup_uses_only_search_paths(self, mock_sys):
        mock_sys.platform = "win32"
        self._create_executable(self.working_dir / "tool.CMD")
        self._create_executable(self.path_dir / "tool.CMD")
        env = {"PATH": str(self.path_dir), "PATHEXT": os.pathsep.join([".EXE", ".CMD"])}

        with patch.dict(os.environ, env):
            self.assertEqual(which("tool"), [os.path.abspath(self.path_dir / "tool.CMD")])

    def test_ignores_empty_path_entries(self):
        tool_file, env = self._tool_file_and_env()
        self._create_executable(self.working_dir / tool_file)
        env["PATH"] = str(self.path_dir) + os.pathsep

        with patch.dict(os.environ, env):
            self.assertEqual(which("tool"), [])

    def test_returns_absolute_paths(self):
        tool_file, env = self._tool_file_and_env()
        self._create_executable(self.working_dir / tool_file)
        env["PATH"] = str(self.path_dir)

        with patch.dict(os.environ, env):
            self.assertEqual(which("tool", executable_search_paths=["."]), [os.path.join(os.getcwd(), tool_file)])
