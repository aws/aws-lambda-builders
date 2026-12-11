"""
Common utilities for the library
"""

import codecs
import locale
import logging
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple, Union

from aws_lambda_builders.architecture import ARM64

LOG = logging.getLogger(__name__)


def _materialize_symlinked_destination(destination: str) -> None:
    """
    Replace a symlinked destination with a real copy of its target, so copying into it
    does not write into the shared dependencies directory.

    :type destination: str
    :param destination: path that may be a symlink
    """
    if not os.path.islink(destination):
        return

    LOG.debug("Replacing symlinked destination %s with a real copy before copying into it", destination)
    link_target = os.path.realpath(destination)
    os.unlink(destination)

    if os.path.isdir(link_target):
        copytree(link_target, destination)
    elif os.path.isfile(link_target):
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copy2(link_target, destination)


def copytree(
    source: str,
    destination: str,
    ignore: Optional[Callable[[str, List[str]], Set[str]]] = None,
    include: Optional[Callable[[str], bool]] = None,
    maintain_symlinks: bool = False,
) -> None:
    """
    Similar to shutil.copytree except that it removes the limitation that the destination directory should
    be present.

    Parameters
    ----------
    source : str
        Path to the source folder to copy.
    destination : str
        Path to destination folder.
    ignore : Optional[Callable[[str, List[str]], Set[str]]]
        A function that returns a set of file names to ignore, given a list of available file names. Similar to the
        ``ignore`` property of ``shutils.copytree`` method. By default None.
    include : Optional[Callable[[str], bool]]
        A function that will decide whether a file should be copied or skipped it. It accepts file name as parameter
        and return True or False. Returning True will continue copy operation, returning False will skip copy operation
        for that file. By default None.
    maintain_symlinks : bool, optional
        If True, symbolic links in the source are represented as symbolic links in the destination.
        If False, the contents are copied over. By default False.
    """

    if not os.path.exists(source):
        LOG.warning("Skipping copy operation since source %s does not exist", source)
        return

    _materialize_symlinked_destination(destination)

    if not os.path.exists(destination):
        LOG.debug("Creating target folders at %s", destination)
        os.makedirs(destination)

        try:
            # Let's try to copy the directory metadata from source to destination
            LOG.debug("Copying directory metadata from source (%s) to destination (%s)", source, destination)
            shutil.copystat(source, destination)
        except OSError as ex:
            # Can't copy file access times in Windows
            LOG.debug("Unable to copy file access times from %s to %s", source, destination, exc_info=ex)

    names = os.listdir(source)
    if ignore is not None:
        ignored_names = ignore(source, names)
    else:
        ignored_names = set()

    for name in names:
        # Skip ignored names
        if name in ignored_names:
            LOG.debug("File (%s) is in ignored set, skipping it", name)
            continue

        new_source = os.path.join(source, name)
        new_destination = os.path.join(destination, name)

        if include and not os.path.isdir(new_source) and not include(name):
            LOG.debug("File (%s) doesn't satisfy the include rule, skipping it", name)
            continue

        if os.path.islink(new_source) and maintain_symlinks:
            linkto = os.readlink(new_source)
            create_symlink_or_copy(linkto, new_destination)
            shutil.copystat(new_source, new_destination, follow_symlinks=False)
        elif os.path.isdir(new_source):
            copytree(new_source, new_destination, ignore=ignore, include=include, maintain_symlinks=maintain_symlinks)
        else:
            # copy2 would write through a symlinked destination.
            if os.path.islink(new_destination):
                os.unlink(new_destination)
            LOG.debug("Copying source file (%s) to destination (%s)", new_source, new_destination)
            shutil.copy2(new_source, new_destination)


# NOTE: The below function is copied from Python source code and modified
# slightly to return a list of paths that match a given command
#  instead of returning just the first match

# The function "which" at aws_lambda_builders/utils.py was copied from https://github.com/python/cpython/blob/3.7/Lib/shutil.py
# SPDX-License-Identifier: Python-2.0
# Copyright 2019 by the Python Software Foundation


def which(cmd, mode=os.F_OK | os.X_OK, executable_search_paths=None):  # pragma: no cover
    """Given a command, mode, and executable search paths list, return the paths which
    conforms to the given mode on the PATH with the prepended additional search paths,
    or None if there is no such file.
    `mode` defaults to os.F_OK | os.X_OK. the default search `path` defaults
    to the result of os.environ.get("PATH")
    Note: This function was backported from the Python 3 source code.

    :type cmd: str
    :param cmd:
        Executable to be looked up in PATH.

    :type mode: str
    :param mode:
        Modes of access for the executable.

    :type executable_search_paths: list
    :param executable_search_paths:
        List of paths to look for `cmd` in preference order.
    """

    # Check that a given file can be accessed with the correct mode.
    # Additionally check that `file` is not a directory, as on Windows
    # directories pass the os.access check.

    def _access_check(fn, mode):
        return os.path.exists(fn) and os.access(fn, mode) and not os.path.isdir(fn)

    # If we're given a path with a directory part, look it up directly
    # rather than referring to PATH directories. This includes checking
    # relative to the current directory, e.g. ./script
    if os.path.dirname(cmd):
        if _access_check(cmd, mode):
            return cmd

        return None

    path = os.environ.get("PATH", os.defpath)

    if not path:
        return None

    path = path.split(os.pathsep)

    if executable_search_paths:
        path = executable_search_paths + path

    if sys.platform == "win32":
        # PATHEXT is necessary to check on Windows.
        pathext = os.environ.get("PATHEXT", "").split(os.pathsep)
        # See if the given file matches any of the expected path
        # extensions. This will allow us to short circuit when given
        # "python.exe". If it does match, only test that one, otherwise we
        # have to try others.
        if any(cmd.lower().endswith(ext.lower()) for ext in pathext):
            files = [cmd]
        else:
            files = [cmd + ext for ext in pathext]
    else:
        # On other platforms you don't have things like PATHEXT to tell you
        # what file suffixes are executable, so just pass on cmd as-is.
        files = [cmd]

    seen = set()
    paths = []

    for dir in path:
        if not dir:
            # Skip empty entries (e.g. from a trailing path separator), which would resolve to the working directory
            continue
        normdir = os.path.normcase(dir)
        if normdir not in seen:
            seen.add(normdir)
            for thefile in files:
                name = os.path.join(dir, thefile)
                if _access_check(name, mode):
                    paths.append(os.path.abspath(name))
    return paths


def get_goarch(architecture):
    """
    Parameters
    ----------
    architecture : str
        name of the type of architecture

    Returns
    -------
    str
        returns a valid GO Architecture value
    """
    return "arm64" if architecture == ARM64 else "amd64"


def create_symlink_or_copy(source: str, destination: str) -> None:
    """Tries to create symlink, if it fails it will copy source into destination"""
    LOG.debug("Creating symlink; source: %s, destination: %s", source, destination)
    try:
        if Path(destination).exists() and Path(destination).is_symlink():
            # The symlink is already in place, don't try re-creating it
            LOG.debug("Symlink between %s and %s already exists, skipping generating symlink", source, destination)
            return
        os.symlink(Path(source).absolute(), Path(destination).absolute())
    except OSError as ex:
        LOG.warning(
            "Symbolic link creation failed, falling back to copying files instead. To optimize speed, "
            "consider enabling the necessary settings or privileges on your system to support symbolic links.",
            exc_info=ex if LOG.isEnabledFor(logging.DEBUG) else None,
        )
        # A broken link at the destination is one reason os.symlink fails. Remove it so the copy
        # below doesn't write through it.
        if os.path.islink(destination):
            LOG.debug("Removing existing symlink at destination %s before copying", destination)
            os.unlink(destination)
        # copytree only handles directories; a dependency can also be a single file (six.py).
        if os.path.isdir(source):
            copytree(source, destination)
        elif os.path.isfile(source):
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            shutil.copy2(source, destination)
        else:
            LOG.warning("Skipping copy operation since source %s does not exist", source)


def _is_within_directory(directory: Union[str, os.PathLike], target: Union[str, os.PathLike]) -> bool:
    """Checks if target is located under directory"""
    abs_directory = os.path.abspath(directory)
    abs_target = os.path.abspath(target)

    try:
        # commonpath compares whole path components; commonprefix compares characters,
        # which would wrongly treat "/tmp/ab/x" as being inside "/tmp/a".
        return os.path.commonpath([abs_directory, abs_target]) == abs_directory
    except ValueError:
        # Raised for paths on different drives (Windows): they cannot be nested
        return False


def extract_tarfile(tarfile_path: Union[str, os.PathLike], unpack_dir: Union[str, os.PathLike]) -> None:
    """Extracts a tarfile"""
    import tarfile

    with tarfile.open(tarfile_path, "r:*") as tar:
        # Makes sure the tar file is sanitized and is free of directory traversal vulnerability
        # See: https://github.com/advisories/GHSA-gw9q-c7gh-j9vm
        for member in tar.getmembers():
            member_path = os.path.join(unpack_dir, member.name)
            if not _is_within_directory(unpack_dir, member_path):
                raise tarfile.ExtractError("Attempted Path Traversal in Tar File")

        if _has_tar_data_filter():
            tar.extractall(unpack_dir, filter="data")
        else:
            # Python < 3.10.12 / 3.11.4 has no extraction filters. extractall consumes this generator
            # lazily, so each member is checked against what earlier members already put on disk.
            # A later member can change how an earlier, accepted link resolves (a -> b/../x, then b -> .),
            # so check every link the extraction created again afterwards, also when a later member stops
            # the extraction.
            existing_links = _symlinks_under(unpack_dir)
            try:
                tar.extractall(unpack_dir, members=_checked_tar_members(tar, unpack_dir))
            except BaseException:
                _remove_links_outside(unpack_dir, existing_links, raise_error=False)
                raise
            _remove_links_outside(unpack_dir, existing_links)


def _has_tar_data_filter() -> bool:
    """True if tarfile supports extraction filters (Python 3.10.12+, 3.11.4+, 3.12+)"""
    import tarfile

    return hasattr(tarfile, "data_filter")


def _symlinks_under(directory: Union[str, os.PathLike]) -> Dict[str, Tuple[int, int, str]]:
    """
    Maps the path of each symlink physically under directory (symlinked directories are not followed)
    to its (st_dev, st_ino, target), so a link replaced at the same path is told apart from the original
    even when the file system reuses the inode number.
    """
    links = {}
    for root, dirs, files in os.walk(directory):
        for entry in dirs + files:
            path = os.path.join(root, entry)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                links[path] = (info.st_dev, info.st_ino, os.readlink(path))
    return links


def _remove_links_outside(
    unpack_dir: Union[str, os.PathLike], existing_links: Dict[str, Tuple[int, int, str]], raise_error: bool = True
) -> None:
    """
    Removes each symlink under unpack_dir that is not in existing_links (the links there before extraction)
    and resolves outside unpack_dir, then, if raise_error, raises tarfile.ExtractError naming them.
    Walks the directory itself rather than member names, so no name spelling can reach outside it.
    Used only when tarfile.data_filter is not available.
    """
    import tarfile

    real_unpack_dir = os.path.realpath(unpack_dir)
    outside = []
    for path, identity in _symlinks_under(unpack_dir).items():
        if existing_links.get(path) == identity:
            continue
        try:
            inside = os.path.commonpath([real_unpack_dir, os.path.realpath(path)]) == real_unpack_dir
        except ValueError:
            # different drives (Windows)
            inside = False
        if not inside:
            outside.append(path)

    for path in outside:
        os.unlink(path)
    if outside and raise_error:
        names = ", ".join(sorted(os.path.relpath(path, unpack_dir) for path in outside))
        raise tarfile.ExtractError(f"Tar members link outside {unpack_dir}: {names}")


def _passes_through_symlink(unpack_dir: Union[str, os.PathLike], name: str) -> bool:
    """True if name, or any of its leading components, is currently a symlink under unpack_dir"""
    path = str(unpack_dir)
    for part in Path(name).parts:
        path = os.path.join(path, part)
        if os.path.islink(path):
            return True
    return False


def _checked_tar_members(tar, unpack_dir: Union[str, os.PathLike]):
    """
    Yields the members of an open tarfile, raising tarfile.ExtractError for any member that would
    be written, or would link, outside unpack_dir, and for device and FIFO members.
    Used only when tarfile.data_filter is not available.
    """
    import tarfile

    real_unpack_dir = os.path.realpath(unpack_dir)

    def _resolves_inside(path: str) -> bool:
        real_path = os.path.realpath(path)
        try:
            return os.path.commonpath([real_unpack_dir, real_path]) == real_unpack_dir
        except ValueError:
            # different drives (Windows)
            return False

    for member in tar:
        name = member.name
        if name.startswith(("/", "\\")) or os.path.isabs(name):
            raise tarfile.ExtractError(f"Tar member {name!r} has an absolute path")
        if not _resolves_inside(os.path.join(real_unpack_dir, name)):
            raise tarfile.ExtractError(f"Tar member {name!r} would be extracted outside {unpack_dir}")
        if member.isdev():
            raise tarfile.ExtractError(f"Tar member {name!r} is a device or FIFO")
        if member.isdir():
            # extractall sets directory modes and times in a final pass, following symlinks, so a later
            # member could retarget the link before that pass and the change would land outside unpack_dir.
            # A regular file at the path can be replaced by such a link too; a real directory cannot.
            dir_path = os.path.join(unpack_dir, name)
            if _passes_through_symlink(unpack_dir, name):
                raise tarfile.ExtractError(f"Tar directory member {name!r} is, or is under, a symlink")
            if os.path.lexists(dir_path) and not os.path.isdir(dir_path):
                raise tarfile.ExtractError(f"Tar directory member {name!r} would replace a file")
        if member.issym() or member.islnk():
            link = member.linkname
            if link.startswith(("/", "\\")) or os.path.isabs(link):
                raise tarfile.ExtractError(f"Tar member {name!r} links to absolute path {link!r}")
            # symlink targets are relative to the link's own directory, hardlink targets to the archive root
            link_base = os.path.join(real_unpack_dir, os.path.dirname(name)) if member.issym() else real_unpack_dir
            if not _resolves_inside(os.path.join(link_base, link)):
                raise tarfile.ExtractError(f"Tar member {name!r} links outside {unpack_dir}: {link!r}")
            if member.islnk() and (
                _passes_through_symlink(unpack_dir, link) or _passes_through_symlink(unpack_dir, os.path.normpath(link))
            ):
                # for a dangling symlink, tarfile copies it to the hardlink's path, where its relative target
                # is read from another directory, and then sets the member's mode and mtime through it.
                # tarfile looks up the member to copy by the normalized name, so check that one as well.
                raise tarfile.ExtractError(f"Tar hardlink {name!r} targets, or goes through, a symlink: {link!r}")
        yield member


def _locale_encoding() -> str:
    """
    Returns the encoding to decode the output of external tools (pip, npm, maven, ...) with.

    Before Python 3.15, ``locale.getpreferredencoding()`` returned the locale encoding, or "utf-8" when
    UTF-8 mode was enabled (explicitly, or automatically for the C/POSIX locale, PEP 540). Python 3.15
    enables UTF-8 mode by default (PEP 686), so ``getpreferredencoding()`` now returns "utf-8" even for
    non-UTF-8 locales such as a Windows ANSI code page, while external tools still write in that encoding.
    This keeps the pre-3.15 behaviour:

    - UTF-8 mode explicitly requested (PYTHONUTF8=1 or -X utf8): utf-8
    - otherwise the locale encoding (``locale.getencoding()``, Python 3.11+), except that an ASCII locale
      (C/POSIX) is decoded as utf-8, a superset of ASCII
    """
    getencoding = getattr(locale, "getencoding", None)
    if getencoding is None:
        # Python < 3.11: UTF-8 mode is never on by default, so this is the historical behaviour
        return locale.getpreferredencoding()

    if os.environ.get("PYTHONUTF8") == "1" or sys._xoptions.get("utf8") in (True, "1"):
        return "utf-8"

    encoding = getencoding()
    try:
        if codecs.lookup(encoding).name == "ascii":
            return "utf-8"
    except LookupError:
        return "utf-8"
    return encoding


def decode(to_decode: bytes, encoding: Optional[str] = None) -> str:
    """
    Perform a "safe" decoding of a series of bytes. Attempts to find the localized encoding
    if not provided, and avoids raising an exception, instead, if an unrecognized character
    is found, replaces it with a replacement character.

    https://docs.python.org/3/library/codecs.html#codec-base-classes

    Parameters
    ----------
    to_decode: bytes
        Series of bytes to be decoded
    encoding: Optional[str]
        Encoding type. If None, will attempt to find the correct encoding based on locale.

    Returns
    -------
    str
       Decoded string with unrecognized characters replaced with a replacement character
    """
    encoding = encoding or _locale_encoding()
    return to_decode.decode(encoding, errors="replace").strip()
