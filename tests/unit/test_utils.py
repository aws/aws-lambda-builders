import io
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from contextlib import ExitStack
from pathlib import Path

from unittest import TestCase, skipIf
from unittest.mock import patch, Mock, MagicMock

from tests.testing_utils import read_link_without_junction_prefix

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


def _can_create_symlinks() -> bool:
    with tempfile.TemporaryDirectory() as directory:
        try:
            os.symlink(os.path.join(directory, "target"), os.path.join(directory, "link"))
        except (OSError, NotImplementedError):
            return False
    return True


SKIP_SYMLINKS = not _can_create_symlinks()
SKIP_SYMLINKS_REASON = "this platform or account cannot create symlinks"


def _tar_member(kind, name, arg=None, mode=0o644, mtime=1234567890):
    info = tarfile.TarInfo(name)
    info.mode = mode
    info.mtime = mtime
    data = None
    if kind == "file":
        data = b"x" if arg is None else arg
        info.size = len(data)
    elif kind == "dir":
        info.type = tarfile.DIRTYPE
    elif kind in ("sym", "hard"):
        info.type = tarfile.SYMTYPE if kind == "sym" else tarfile.LNKTYPE
        info.linkname = arg
    else:
        info.type = {"fifo": tarfile.FIFOTYPE, "chr": tarfile.CHRTYPE, "blk": tarfile.BLKTYPE}[kind]
    return info, data


class TestExtractTarMembers(TestCase):
    """extract_tarfile, which writes each member itself through _extract_tar_members"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.temp_dir.name))
        self.unpack_dir = self.root / "unpack"
        self.outside_dir = self.root / "outside"
        self.unpack_dir.mkdir()
        self.outside_dir.mkdir()
        (self.outside_dir / "d").mkdir()
        self.keep = self.outside_dir / "keep"
        self.keep.write_bytes(b"s")
        os.chmod(self.keep, 0o600)
        if not SKIP_SYMLINKS:
            os.symlink(str(self.outside_dir / "elsewhere"), str(self.outside_dir / "editor"))
        for path in (self.keep, self.outside_dir / "d", self.outside_dir):
            os.utime(path, (1000000000, 1000000000))
        self.tar_path = str(self.root / "test.tar")

        # any extraction through TarFile.extract would fail
        extract_patch = patch.object(tarfile.TarFile, "_extract_member", side_effect=AssertionError("extract"))
        extract_patch.start()
        self.addCleanup(extract_patch.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    def _extract(self, *members):
        with tarfile.open(self.tar_path, "w") as tar:
            for info, data in (_tar_member(*member) for member in members):
                tar.addfile(info, io.BytesIO(data) if data is not None else None)
        utils.extract_tarfile(self.tar_path, self.unpack_dir)

    def _reset_unpack_dir(self):
        shutil.rmtree(self.unpack_dir)
        self.unpack_dir.mkdir()

    def _snapshot(self, directory):
        """(type and mode, mtime, content or link target) of every entry under directory, links not followed"""
        entries = {}
        for root, dirs, files in os.walk(directory):
            for entry in [root] + [os.path.join(root, name) for name in dirs + files]:
                info = os.lstat(entry)
                if stat.S_ISLNK(info.st_mode):
                    content = os.readlink(entry)
                elif stat.S_ISREG(info.st_mode):
                    content = Path(entry).read_bytes()
                else:
                    content = None
                entries[os.path.relpath(entry, directory)] = (info.st_mode, info.st_mtime, content)
        return entries

    def _links_outside(self):
        """Names of the symlinks under unpack_dir that resolve outside it"""
        real_unpack_dir = os.path.realpath(self.unpack_dir)
        outside = []
        for root, dirs, files in os.walk(self.unpack_dir):
            for name in dirs + files:
                path = os.path.join(root, name)
                if os.path.islink(path) and not utils._is_within_directory(real_unpack_dir, os.path.realpath(path)):
                    outside.append(os.path.relpath(path, self.unpack_dir))
        return outside

    def _assert_cases(self, cases):
        """
        cases maps a case name to (members, expected): an exception class the extraction must raise, or None
        for a safe extraction. Either way nothing outside unpack_dir changes and no link there leads outside.
        """
        for case, (members, expected) in cases.items():
            with self.subTest(case=case):
                before = self._snapshot(self.outside_dir)
                if expected is None:
                    self._extract(*members)
                else:
                    with self.assertRaises(expected):
                        self._extract(*members)
                self.assertEqual(self._snapshot(self.outside_dir), before)
                self.assertEqual(self._links_outside(), [])
                self._reset_unpack_dir()

    def test_extracts_files_directories_and_links(self):
        self._extract(
            ("dir", "pkg/", None, 0o755, 1111111111),
            ("file", "pkg/a.txt", b"a"),
            ("file", "pkg/lib/b.txt", b"b", 0o600, 1222222222),
            ("hard", "pkg/lib/c.txt", "pkg/a.txt"),
        )

        pkg = self.unpack_dir / "pkg"
        self.assertEqual((pkg / "a.txt").read_bytes(), b"a")
        self.assertEqual((pkg / "lib" / "b.txt").read_bytes(), b"b")
        self.assertEqual((pkg / "lib" / "c.txt").read_bytes(), b"a")
        self.assertEqual((pkg / "lib" / "b.txt").stat().st_mtime, 1222222222)
        self.assertEqual(pkg.stat().st_mtime, 1111111111)

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_extracts_links_that_stay_inside(self):
        self._extract(
            ("file", "./pkg/t.txt", b"t"),
            ("sym", "./pkg/s", "t.txt"),
            ("sym", "pkg/up", "../pkg/./t.txt"),
            ("sym", "a", "b/t.txt"),
            ("sym", "b", "pkg"),
            ("hard", "pkg/h", "pkg/s"),
            ("sym", "pkg/dir_link", "."),
            ("file", "pkg/dir_link/via_link.txt", b"v"),
        )

        pkg = self.unpack_dir / "pkg"
        self.assertEqual(os.readlink(pkg / "s"), "t.txt")
        self.assertEqual(os.readlink(pkg / "up"), os.path.normpath("../pkg/t.txt"))
        self.assertEqual((self.unpack_dir / "a").read_bytes(), b"t")
        # a hardlink to an in-tree symlink becomes a copy of the file it points to
        self.assertFalse((pkg / "h").is_symlink())
        self.assertEqual((pkg / "h").read_bytes(), b"t")
        self.assertEqual((pkg / "via_link.txt").read_bytes(), b"v")

    @skipIf(platform.system().lower() == "windows", "Windows has no POSIX mode bits")
    def test_limits_modes(self):
        self._extract(
            ("file", "run", b"#!", 0o6777),
            ("file", "data", b"d", 0o444),
            ("file", "sticky", b"s", 0o1666),
            ("dir", "dir", None, 0o7777),
        )

        modes = {name: stat.S_IMODE(os.lstat(self.unpack_dir / name).st_mode) for name in ("run", "data", "sticky")}
        self.assertEqual(modes, {"run": 0o755, "data": 0o644, "sticky": 0o644})
        # directories keep the default mode, as with the data filter
        (self.root / "reference").mkdir()
        self.assertEqual(os.lstat(self.unpack_dir / "dir").st_mode, os.lstat(self.root / "reference").st_mode)

    def test_rejects_members_outside_or_special(self):
        self._assert_cases(
            {
                "absolute_name": ([("file", str(self.outside_dir / "x"))], tarfile.ExtractError),
                "parent_name": ([("file", "../outside/x")], tarfile.ExtractError),
                "dotdot_name": ([("file", "a/../../outside/x")], tarfile.ExtractError),
                "fifo": ([("fifo", "p")], tarfile.ExtractError),
                "char_device": ([("chr", "c")], tarfile.ExtractError),
                "block_device": ([("blk", "b")], tarfile.ExtractError),
                "hardlink_outside": ([("hard", "h", "../outside/keep")], tarfile.ExtractError),
                "hardlink_absolute": ([("hard", "h", str(self.keep))], tarfile.ExtractError),
                "hardlink_to_missing": ([("hard", "h", "missing")], tarfile.ExtractError),
                "hardlink_to_directory": ([("dir", "d"), ("hard", "h", "d")], tarfile.ExtractError),
                "hardlink_before_target": ([("hard", "h", "f"), ("file", "f")], tarfile.ExtractError),
                "file_named_like_unpack_dir": ([("file", ".")], tarfile.ExtractError),
                "file_over_directory": ([("dir", "d"), ("file", "d")], tarfile.ExtractError),
            }
        )

    def test_rejects_names_outside_without_the_name_precheck(self):
        for name in [str(self.outside_dir / "x"), "../outside/x", "a/../../outside/x"]:
            with self.subTest(name=name):
                info, data = _tar_member("file", name)
                with tarfile.open(self.tar_path, "w") as tar:
                    tar.addfile(info, io.BytesIO(data))

                with tarfile.open(self.tar_path) as tar, self.assertRaises(tarfile.ExtractError):
                    utils._extract_tar_members(tar, self.unpack_dir)

                self.assertFalse(os.path.lexists(self.outside_dir / "x"))

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_rejects_member_whose_parent_leaves_and_comes_back(self):
        # unpack/out -> outside and outside/back -> unpack: 'out/back' resolves inside, its parent does not
        os.symlink(str(self.outside_dir), str(self.unpack_dir / "out"))
        os.symlink(str(self.unpack_dir), str(self.outside_dir / "back"))
        before = self._snapshot(self.outside_dir)

        with self.assertRaises(tarfile.ExtractError):
            self._extract(("file", "out/back"))

        self.assertEqual(self._snapshot(self.outside_dir), before)

    def test_hardlink_to_file_not_from_the_archive_is_rejected(self):
        (self.unpack_dir / "existing").write_bytes(b"e")

        with self.assertRaises(tarfile.ExtractError):
            self._extract(("hard", "h", "existing"))

    def test_name_that_leaves_and_comes_back_creates_nothing_outside(self):
        # normalized lexically, as tarfile does since 3.12.15 (gh-155999)
        self._assert_cases({"leave_and_return": ([("file", "a/../../unpack/new/f")], None)})
        self.assertEqual(sorted(os.listdir(self.root)), ["outside", "test.tar", "unpack"])

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_rejects_links_outside(self):
        self._assert_cases(
            {
                "symlink_outside": ([("sym", "link", "../outside")], tarfile.ExtractError),
                "symlink_absolute": ([("sym", "link", str(self.outside_dir))], tarfile.ExtractError),
                "write_through_link": (
                    [("sym", "link", "../outside"), ("file", "link/f")],
                    tarfile.ExtractError,
                ),
                "symlink_named_like_unpack_dir": ([("sym", ".", "sub")], tarfile.ExtractError),
                "hardlink_named_like_unpack_dir": ([("file", "f"), ("hard", "./", "f")], tarfile.ExtractError),
                "symlink_loop": ([("sym", "a", "b"), ("sym", "b", "a"), ("file", "a/x")], OSError),
                # the link is created in the real directory of 's', the unpack dir, so '../q' leaves it
                "symlink_under_link_to_unpack_dir": ([("sym", "s", "."), ("sym", "s/a", "../q")], tarfile.ExtractError),
            }
        )

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_links_retargeted_by_later_members_stay_inside(self):
        # a link is created with its target normalized, so a later member that changes where a name leads
        # does not change where the link points
        self._assert_cases(
            {
                "parent": ([("sym", "a", "b/x/../.."), ("sym", "b", ".")], None),
                "chain": ([("sym", "d", "c/.."), ("sym", "c", "b/.."), ("sym", "b", ".")], None),
                "dotdot": ([("sym", "l", "d/.."), ("sym", "d", ".")], None),
                "nested": (
                    [("sym", "a", "b/c/d/../../../outside"), ("sym", "b", "."), ("sym", "c", "."), ("sym", "d", ".")],
                    None,
                ),
                "write_through": ([("sym", "a", "b/../outside"), ("sym", "b", "."), ("file", "a/new.txt")], None),
                "repeated_names": (
                    [
                        ("sym", "a", "b/../outside"),
                        ("sym", "a", "b/../outside"),
                        ("sym", "c", "b/../outside"),
                        ("sym", "b", "."),
                    ],
                    None,
                ),
                "directory_under_link": (
                    [
                        ("file", "sub/d/f"),
                        ("sym", "a", "sub"),
                        ("dir", "a/d", None, 0o777),
                        ("sym", "a", "b/../outside"),
                        ("sym", "b", "."),
                    ],
                    None,
                ),
                "parent_path_through_links": (
                    [
                        ("file", "sub/f"),
                        ("sym", "sub2", "sub"),
                        ("sym", "sub2/../x", "sub"),
                        ("file", "x/editor"),
                        ("sym", "x", "y/../outside"),
                        ("sym", "y", "."),
                        ("sym", "sub2", "sub/missing"),
                    ],
                    None,
                ),
                # a later member stops the extraction; nothing outside changes
                "then_fifo": ([("sym", "a", "b/../outside"), ("sym", "b", "."), ("fifo", "p")], tarfile.ExtractError),
            }
        )

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_rejects_hardlinks_to_links(self):
        hard = ("hard", "h")
        self._assert_cases(
            {
                "retargeted": (
                    [("sym", "a", "b/../outside"), hard + ("a",), ("sym", "b", ".")],
                    tarfile.ExtractError,
                ),
                "dangling_elsewhere": ([("sym", "x/a", "../missing"), hard + ("x/a",)], tarfile.ExtractError),
                "dangling_deep": (
                    [("sym", "x1/x2/x3/a", "../../../outside/keep"), ("hard", "h", "x1/x2/x3/a", 0o777)],
                    tarfile.ExtractError,
                ),
                "dangling": ([("sym", "x/a", "../outside/keep"), ("hard", "h", "x/a", 0o777)], tarfile.ExtractError),
                "dotdot_after_missing": (
                    [("sym", "x/a", "../outside/keep"), ("hard", "h", "y/../x/a", 0o777)],
                    tarfile.ExtractError,
                ),
                "link_named_through_another_link": (
                    [
                        ("file", "sub/deeper/f"),
                        ("sym", "sub2", "sub/deeper"),
                        ("sym", "sub2/../x", "../outside/keep"),
                        ("hard", "h", "x", 0o777),
                    ],
                    tarfile.ExtractError,
                ),
                "link_named_through_another_link_2": (
                    [
                        ("file", "x/y/keep"),
                        ("sym", "s", "x/y"),
                        ("sym", "s/../q/a", "../outside/keep"),
                        ("hard", "h", "q/a", 0o777),
                    ],
                    tarfile.ExtractError,
                ),
            }
        )

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_rejects_directory_members_over_links_and_files(self):
        self._assert_cases(
            {
                "over_link": (
                    [("sym", "a", "b/../outside"), ("dir", "a", None, 0o777), ("sym", "b", ".")],
                    tarfile.ExtractError,
                ),
                "over_file": (
                    [("file", "a"), ("dir", "a", None, 0o777), ("sym", "a", "b/../outside"), ("sym", "b", ".")],
                    tarfile.ExtractError,
                ),
            }
        )

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_rejects_links_outside_with_a_lexical_realpath(self):
        # the realpath shortcut on Windows normalizes 's/..' as text before it resolves 's'
        lexical = lambda path: os.path.realpath(os.path.normpath(path))  # noqa: E731
        with patch.object(utils, "_realpath_allow_missing", side_effect=lexical):
            self._assert_cases(
                {
                    "symlink_under_link_to_unpack_dir": (
                        [("sym", "s", "."), ("sym", "s/a", "../q")],
                        tarfile.ExtractError,
                    ),
                    "symlink_under_nested_link": (
                        [("dir", "d"), ("sym", "s", "d"), ("sym", "s/a", "../../q")],
                        tarfile.ExtractError,
                    ),
                }
            )

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_retargeted_link_target_is_normalized(self):
        self._extract(("sym", "a", "b/../outside"), ("sym", "b", "."))

        self.assertEqual(os.readlink(self.unpack_dir / "a"), "outside")
        self.assertFalse(os.path.lexists(self.unpack_dir / "outside"))

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_file_member_replaces_link_instead_of_writing_through_it(self):
        (self.unpack_dir / "t.txt").write_bytes(b"t")
        self._extract(("sym", "s", "t.txt"), ("file", "s", b"new"))

        self.assertFalse((self.unpack_dir / "s").is_symlink())
        self.assertEqual((self.unpack_dir / "s").read_bytes(), b"new")
        self.assertEqual((self.unpack_dir / "t.txt").read_bytes(), b"t")

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_keeps_links_already_in_unpack_dir(self):
        os.symlink(str(self.outside_dir), str(self.unpack_dir / "existing"))
        before = self._snapshot(self.outside_dir)

        with self.assertRaises(tarfile.ExtractError):
            self._extract(("file", "f"), ("sym", "existing", "f"))
        with self.assertRaises(tarfile.ExtractError):
            self._extract(("file", "existing/f"))

        self.assertEqual(read_link_without_junction_prefix(str(self.unpack_dir / "existing")), str(self.outside_dir))
        self.assertEqual(self._snapshot(self.outside_dir), before)

    def test_symlink_falls_back_to_a_copy_when_symlinks_fail(self):
        with patch("aws_lambda_builders.utils.os.symlink", side_effect=OSError("no symlink privilege")):
            self._extract(("file", "t.txt", b"t"), ("sym", "s", "t.txt"))
            # the target comes later in the archive
            self._extract(("sym", "later", "d/t.txt"), ("file", "d/t.txt", b"d"))
            # skipped, as tarfile does when it can neither create the link nor copy its target
            self._extract(("sym", "missing_target", "missing"))

        self.assertEqual((self.unpack_dir / "s").read_bytes(), b"t")
        self.assertEqual((self.unpack_dir / "later").read_bytes(), b"d")
        self.assertFalse(os.path.lexists(self.unpack_dir / "missing_target"))

    def test_file_listed_twice_keeps_its_content(self):
        # `tar czf x.tgz pkg pkg/a.txt` stores the second entry as a hardlink to the first
        self._extract(
            ("dir", "pkg/", None, 0o755),
            ("file", "pkg/a.txt", b"a", 0o644, 1111111111),
            ("hard", "pkg/a.txt", "pkg/a.txt", 0o755, 1222222222),
        )

        path = self.unpack_dir / "pkg" / "a.txt"
        self.assertEqual(path.read_bytes(), b"a")
        self.assertEqual(path.stat().st_mtime, 1222222222)

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_symlink_listed_twice_keeps_the_link(self):
        # `tar czf x.tgz pkg pkg` stores the second entry of a symlink as a hardlink to its own name
        self._extract(
            ("dir", "pkg/", None, 0o755),
            ("file", "pkg/a.txt", b"a"),
            ("sym", "pkg/s", "a.txt"),
            ("hard", "pkg/s", "pkg/s"),
        )

        link = self.unpack_dir / "pkg" / "s"
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), "a.txt")
        self.assertEqual(link.read_bytes(), b"a")

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_hardlink_to_a_link_that_was_not_extracted_from_the_archive_is_rejected(self):
        os.symlink("keep", str(self.unpack_dir / "s"))

        with self.assertRaises(tarfile.ExtractError):
            self._extract(("hard", "s", "s"))

        self.assertEqual(self.keep.read_bytes(), b"s")

    def test_mode_and_time_errors_do_not_stop_the_extraction(self):
        with ExitStack() as stack:
            stack.enter_context(patch("os.utime", side_effect=PermissionError("utime")))
            stack.enter_context(patch("os.chmod", side_effect=PermissionError("chmod")))
            stack.enter_context(patch("os.fchmod", side_effect=PermissionError("fchmod"), create=True))
            self._extract(
                ("dir", "pkg/", None, 0o755),
                ("file", "pkg/a.txt", b"a", 0o755),
                ("hard", "pkg/a.txt", "pkg/a.txt", 0o755),
            )

        self.assertEqual((self.unpack_dir / "pkg" / "a.txt").read_bytes(), b"a")

    @skipIf(not hasattr(os, "SEEK_HOLE") or platform.system() == "Darwin", "needs a file system with holes")
    def test_sparse_file_keeps_its_holes(self):
        size = 8 * 1024 * 1024
        source = self.root / "sparse-source"
        with open(source, "wb") as f:
            f.write(b"head")
            f.seek(size - 4)
            f.write(b"tail")
        if shutil.which("tar") is None:
            self.skipTest("needs tar")

        # a GNU sparse member made by tar itself
        subprocess.run(
            ["tar", "-C", str(self.root), "-S", "--format=gnu", "-cf", self.tar_path, "sparse-source"], check=True
        )
        with tarfile.open(self.tar_path) as tar:
            if tar.getmember("sparse-source").sparse is None:
                self.skipTest("tar did not store a sparse member")

        utils.extract_tarfile(self.tar_path, self.unpack_dir)

        extracted = self.unpack_dir / "sparse-source"
        self.assertEqual(extracted.stat().st_size, size)
        self.assertEqual(extracted.read_bytes(), source.read_bytes())
        self.assertLess(extracted.stat().st_blocks * 512, size // 2)

    def test_member_path_is_checked_after_joining_the_file_name(self):
        # ntpath.join drops the directory when the file name starts with a drive letter (`D:x.txt`), which only
        # shows when the file name is joined alone to its parent directory
        real_join = os.path.join
        outside = str(self.outside_dir / "x.txt")

        def join(first, *parts):
            # only where the member's file name is joined to its parent; the realpath port joins names too
            frame = sys._getframe(1)
            while frame.f_code.co_filename.endswith("mock.py"):
                frame = frame.f_back
            caller = frame.f_code.co_name
            if parts == ("D:x.txt",) and caller in ("_extract_tar_member", "_member_path"):
                return outside
            return real_join(first, *parts)

        for kind in ("file", "dir"):
            with self.subTest(kind=kind), patch("os.path.join", side_effect=join):
                with self.assertRaises(tarfile.ExtractError):
                    self._extract((kind, "pkg/D:x.txt"))
            self.assertFalse(os.path.exists(outside))
            self._reset_unpack_dir()

    def test_extracts_package_style_gzip_archives(self):
        # what `npm pack` and setuptools sdists contain: a top directory, files, optional directory entries
        archives = {
            "npm": [("file", "package/package.json", b"{}"), ("file", "package/lib/index.js", b"//", 0o755)],
            "sdist": [
                ("dir", "pkg-1.0", None, 0o755),
                ("file", "pkg-1.0/PKG-INFO", b"Metadata-Version: 2.1"),
                ("dir", "pkg-1.0/pkg", None, 0o755),
                ("file", "pkg-1.0/pkg/__init__.py", b""),
            ],
        }
        for case, members in archives.items():
            with self.subTest(case=case):
                gz_path = str(self.root / f"{case}.tar.gz")
                with tarfile.open(gz_path, "w:gz", format=tarfile.PAX_FORMAT) as tar:
                    for info, data in (_tar_member(*member) for member in members):
                        tar.addfile(info, io.BytesIO(data) if data is not None else None)

                utils.extract_tarfile(gz_path, self.unpack_dir)

                for member in members:
                    path = self.unpack_dir / member[1]
                    self.assertEqual(path.is_dir(), member[0] == "dir")
                    if member[0] == "file":
                        self.assertEqual(path.read_bytes(), member[2])
                self._reset_unpack_dir()


class TestExtractTarfile(TestCase):
    def test_extracts_with_the_members_extractor_on_every_python_version(self):
        with tempfile.TemporaryDirectory() as root:
            tar_path = os.path.join(root, "test.tar")
            with tarfile.open(tar_path, "w") as tar:
                info, data = _tar_member("file", "a.txt")
                tar.addfile(info, io.BytesIO(data))
            unpack_dir = os.path.join(root, "unpack")
            with (
                patch.object(utils, "_extract_tar_members") as members,
                patch.object(tarfile.TarFile, "extractall") as extractall,
            ):
                utils.extract_tarfile(tar_path, unpack_dir)

            members.assert_called_once()
            extractall.assert_not_called()


@skipIf(os.name != "posix", "the port is used on POSIX only")
class TestRealpathAllowMissing(TestCase):
    """The port of realpath(strict=ALLOW_MISSING) used on Pythons that do not have it"""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.temp_dir.name)
        os.makedirs(os.path.join(self.root, "dir"))
        Path(self.root, "file").write_text("")
        patcher = patch.object(utils.os.path, "ALLOW_MISSING", None, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp_dir.cleanup()

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_resolves_links_and_missing_components(self):
        os.symlink("dir", os.path.join(self.root, "link"))
        os.symlink("missing/../file", os.path.join(self.root, "dangling"))
        cases = {
            "link/x": "dir/x",
            "link/../file": "file",
            "missing/../dir": "dir",
            "dangling": "file",
            "./dir//x/": "dir/x",
            "link/../link/x": "dir/x",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(
                    utils._realpath_allow_missing(os.path.join(self.root, path)), os.path.join(self.root, expected)
                )

    def test_resolves_relative_path_from_working_directory(self):
        with patch("aws_lambda_builders.utils.os.getcwd", return_value=self.root):
            self.assertEqual(utils._realpath_allow_missing("dir/x"), os.path.join(self.root, "dir", "x"))

    @skipIf(SKIP_SYMLINKS, SKIP_SYMLINKS_REASON)
    def test_raises_on_errors_other_than_missing(self):
        os.symlink("loop2", os.path.join(self.root, "loop1"))
        os.symlink("loop1", os.path.join(self.root, "loop2"))
        for path in ("file/x", "loop1/x"):
            with self.subTest(path=path):
                with self.assertRaises(OSError):
                    utils._realpath_allow_missing(os.path.join(self.root, path))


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
