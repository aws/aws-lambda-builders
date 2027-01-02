"""
Common utilities for the library
"""

import codecs
import errno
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
            linkto = _get_symlink_target(new_source)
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


def _get_symlink_target(source: str, _seen: Optional[Set[str]] = None) -> str:
    """Anchor a link target without resolving links within the target itself."""
    target = os.readlink(source)
    if os.name != "nt" or os.path.isabs(target):
        return os.path.join(os.path.dirname(source), target)

    parent = os.path.dirname(os.path.abspath(source))
    target = os.path.normpath(target)
    seen = _seen if _seen is not None else set()
    # Windows normalizes target components before following directory links.
    # Expand source-parent symlinks crossed by '..', while keeping junction parents logical.
    while target == os.pardir or target.startswith(os.pardir + os.sep):
        while os.path.islink(parent):
            key = os.path.normcase(os.path.abspath(parent))
            if key in seen:
                raise OSError(errno.ELOOP, "Source-parent symlink cycle", parent)
            seen.add(key)
            # A link to ".." can leave a trailing dot that would consume the next dirname step.
            parent = os.path.normpath(_get_symlink_target(parent, seen))
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            raise OSError(errno.EINVAL, "Symlink target escapes its volume root", source)
        parent = next_parent
        target = target[len(os.pardir) :].lstrip(os.sep) or os.curdir
    return os.path.join(parent, target)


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

        _extract_tar_members(tar, unpack_dir)


def _realpath_allow_missing(path: str) -> str:
    """
    os.path.realpath(path, strict=os.path.ALLOW_MISSING): resolves every symlink in path and takes missing
    components as plain names, but raises any other OSError (a symlink loop, a file used as a directory, a path
    that is too long), where realpath(strict=False) stops resolving and goes on by the text of the path.
    """
    allow_missing = getattr(os.path, "ALLOW_MISSING", None)
    if allow_missing is not None:
        return os.path.realpath(path, strict=allow_missing)
    if os.name != "posix":
        # shortcut: ntpath.realpath has no strict=ALLOW_MISSING on these Pythons, so Windows uses
        # realpath(strict=False); drop this branch when they are no longer supported
        return os.path.realpath(path)

    seen: Dict[str, Optional[str]] = {}

    def join_real(path: str, rest: str) -> str:
        # posixpath._joinrealpath with strict=ALLOW_MISSING, for an absolute str path
        if rest.startswith("/"):
            path, rest = "/", rest[1:]
        for name in rest.split("/"):
            if not name or name == ".":
                continue
            if name == "..":
                path = os.path.dirname(path)
                continue
            new_path = os.path.join(path, name)
            try:
                is_link = stat.S_ISLNK(os.lstat(new_path).st_mode)
            except FileNotFoundError:
                is_link = False
            if not is_link:
                path = new_path
                continue
            if new_path in seen:
                resolved = seen[new_path]
                if resolved is None:
                    raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), new_path)
                path = resolved
                continue
            seen[new_path] = None
            path = join_real(path, os.readlink(new_path))
            seen[new_path] = path
        return path

    path = os.fspath(path)
    # not os.path.abspath: it would drop 'link/..' by text before the link is resolved
    return join_real("/", path if os.path.isabs(path) else os.path.join(os.getcwd(), path))


def _is_absolute_tar_path(name: str) -> bool:
    return name.startswith(("/", os.sep)) or os.path.isabs(name) or bool(os.path.splitdrive(name)[0])


def _file_mode(member) -> int:
    """The mode of a regular file member: no setuid, setgid or sticky bit, no group/other write"""
    mode = member.mode & 0o755
    if not mode & 0o100:
        mode &= ~0o111
    return mode | 0o600


def _filtered_tar_member(member, dest: str) -> Tuple[str, Optional[int], Optional[str]]:
    """
    The checks of tarfile.data_filter, for _extract_tar_members. dest is the real unpack directory.
    Returns the member's name, the mode to give it (None: keep the default) and its normalized link target.
    """
    import tarfile

    name = member.name
    if ".." in name.replace(os.sep, "/").split("/"):
        # the member goes where its name points lexically, as in current tarfile
        name = os.path.normpath(name)
    if _is_absolute_tar_path(name):
        raise tarfile.ExtractError(f"Tar member {member.name!r} has an absolute path")
    if not _is_within_directory(dest, _realpath_allow_missing(os.path.join(dest, name))):
        raise tarfile.ExtractError(f"Tar member {member.name!r} would be extracted outside {dest}")
    is_link = member.issym() or member.islnk()
    if is_link and os.path.normpath(name) == os.curdir:
        raise tarfile.ExtractError(f"Tar link member {member.name!r} would replace {dest}")

    if member.isreg() or member.islnk():
        mode: Optional[int] = _file_mode(member)
    elif member.isdir() or member.issym():
        mode = None
    else:
        raise tarfile.ExtractError(f"Tar member {member.name!r} is a device, FIFO or other special file")

    linkname = None
    if is_link:
        linkname = os.path.normpath(member.linkname)
        if _is_absolute_tar_path(linkname):
            raise tarfile.ExtractError(f"Tar member {member.name!r} links to absolute path {member.linkname!r}")
        # symlink targets are relative to the link's directory, hardlink targets to the archive root
        link_dir = os.path.dirname(name.rstrip("/" + os.sep)) if member.issym() else ""
        if not _is_within_directory(dest, _realpath_allow_missing(os.path.join(dest, link_dir, linkname))):
            raise tarfile.ExtractError(f"Tar member {member.name!r} links outside {dest}: {member.linkname!r}")
    return name, mode, linkname


def _extract_tar_members(tar, unpack_dir: Union[str, os.PathLike]) -> None:
    """
    Extracts the members of an open tarfile into unpack_dir, in archive order, with the checks of
    tarfile.data_filter. It writes each member itself rather than calling TarFile.extract, so the result does
    not depend on the Python version and no mode or time is set through a link:
    - a member is created under the real path of its parent directory, which must be inside unpack_dir
    - an existing file or link at that path is removed first, never written through; a directory is never replaced
    - a hardlink becomes a copy of a regular file extracted before it from this archive
    - modes and times are set on the new file's descriptor or on a real directory, never through a link
    """
    dest = _realpath_allow_missing(os.fspath(unpack_dir))
    os.makedirs(dest, exist_ok=True)
    written: Set[Tuple[int, int]] = set()  # (st_dev, st_ino) of the regular files extracted from this archive
    directories: List[Tuple[str, int]] = []  # times are set last, as extractall does, once their files are in

    for member in tar:
        directory = _extract_tar_member(tar, member, dest, written)
        if directory:
            directories.append((directory, member.mtime))

    for path, mtime in reversed(directories):
        if stat.S_ISDIR(os.lstat(path).st_mode):
            try:
                if os.utime in os.supports_follow_symlinks:
                    os.utime(path, (mtime, mtime), follow_symlinks=False)
                else:
                    os.utime(path, (mtime, mtime))
            except OSError as ex:
                LOG.debug("Could not change the time of %s: %s", path, ex)


def _extract_tar_member(tar, member, dest: str, written: Set[Tuple[int, int]]) -> Optional[str]:
    """Extracts one member for _extract_tar_members; returns the path of a real directory whose time to set"""
    import tarfile

    name, mode, linkname = _filtered_tar_member(member, dest)
    name = name.rstrip("/" + os.sep)
    parent = _realpath_allow_missing(os.path.join(dest, os.path.dirname(name)))
    if not _is_within_directory(dest, parent):
        raise tarfile.ExtractError(f"Tar member {member.name!r} would be extracted outside {dest}")
    base = os.path.basename(name)

    if member.isdir():
        path = parent if base in ("", os.curdir) else _member_path(dest, parent, base, member)
        if not os.path.isdir(path):
            if os.path.lexists(path):
                raise tarfile.ExtractError(f"Tar directory member {member.name!r} would replace a file")
            os.makedirs(path)
        return None if path == dest or os.path.islink(path) else path

    if base in ("", os.curdir):
        raise tarfile.ExtractError(f"Tar member {member.name!r} names a directory")
    path = _member_path(dest, parent, base, member)
    os.makedirs(parent, exist_ok=True)
    if member.islnk() and _keep_listed_again(path, name, linkname, dest, mode, member.mtime, written):
        return None
    _remove_tar_member_path(path, member, written)

    sparse = None
    if member.issym():
        if not _is_within_directory(dest, _realpath_allow_missing(os.path.join(parent, linkname))):
            # checked again from the real directory the link is created in
            raise tarfile.ExtractError(f"Tar member {member.name!r} links outside {dest}: {member.linkname!r}")
        try:
            os.symlink(linkname, path)
            info = os.lstat(path)
            written.add((info.st_dev, info.st_ino))
            return None
        except OSError as ex:
            # e.g. Windows without the symlink privilege: copy the target, as tarfile does, if it is a file of
            # this archive; otherwise skip the member, as tarfile does
            copy = _symlink_target_copy(tar, name, parent, linkname, written)
            if copy is None:
                LOG.debug("Skipping tar member %r: cannot create the symlink (%s)", member.name, ex)
                return None
            data, mode = copy
    elif member.islnk():
        data = _open_extracted_file(os.path.join(dest, linkname), written)
        if data is None:
            raise tarfile.ExtractError(
                f"Tar hardlink {member.name!r} does not link to a file extracted before it: {member.linkname!r}"
            )
    else:
        data = tar.extractfile(member)
        sparse = member.sparse
    with data:
        written.add(_write_tar_file(path, data, mode, member.mtime, sparse, member.size))
    return None


def _symlink_target_copy(tar, name: str, parent: str, linkname: str, written: Set[Tuple[int, int]]):
    """(data, mode) of the file a symlink member points to, if it is a file of this archive, else None"""
    data = _open_extracted_file(os.path.join(parent, linkname), written)
    if data is not None:
        return data, stat.S_IMODE(os.fstat(data.fileno()).st_mode)
    # the target comes later in the archive
    target = _find_tar_file(tar, os.path.join(os.path.dirname(name), linkname))
    if target is None:
        return None
    return tar.extractfile(target), _file_mode(target)


def _find_tar_file(tar, name: str):
    """The last regular file member of the archive named name (after normalization), or None"""
    # the name index is built once per archive; a later member wins over an earlier one with the same name
    index = getattr(tar, "_lb_regular_members", None)
    if index is None:
        index = {}
        for member in tar.getmembers():
            if member.isreg():
                index[os.path.normpath(member.name)] = member
        tar._lb_regular_members = index
    return index.get(os.path.normpath(name))


def _is_extracted_file(path: str, target: str, written: Set[Tuple[int, int]]) -> bool:
    """True if path is a regular file extracted from this archive and target resolves to that same file"""
    try:
        info = os.lstat(path)
        target_info = os.lstat(_realpath_allow_missing(target))
    except OSError:
        return False
    same = (info.st_dev, info.st_ino) == (target_info.st_dev, target_info.st_ino)
    return same and stat.S_ISREG(info.st_mode) and (info.st_dev, info.st_ino) in written


def _member_path(dest: str, parent: str, base: str, member) -> str:
    """Joins the member's file name to its real parent directory; the result must be inside dest"""
    import tarfile

    path = os.path.join(parent, base)
    if not _is_within_directory(dest, path):
        raise tarfile.ExtractError(f"Tar member {member.name!r} would be extracted outside {dest}")
    return path


def _keep_listed_again(
    path: str, name: str, linkname: str, dest: str, mode: Optional[int], mtime: int, written: Set[Tuple[int, int]]
) -> bool:
    """
    True if a hardlink member lists again what this archive already extracted at path (GNU tar does this for
    `tar c pkg pkg/a.txt` and `tar c pkg pkg`): a file keeps its content and gets the mode and time, a symlink stays.
    """
    if _is_extracted_file(path, os.path.join(dest, linkname), written):
        _set_file_mode_and_time(path, mode, mtime)
        return True
    return _is_extracted_symlink_listed_again(path, name, linkname, written)


def _is_extracted_symlink_listed_again(path: str, name: str, linkname: str, written: Set[Tuple[int, int]]) -> bool:
    """True if path is a symlink created from this archive and a hardlink member named name links to its own name"""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return (
        stat.S_ISLNK(info.st_mode)
        and (info.st_dev, info.st_ino) in written
        and os.path.normpath(linkname) == os.path.normpath(name)
    )


def _set_file_mode_and_time(path: str, mode: int, mtime: int) -> None:
    """Sets the mode and time of the regular file path, which is not a link, through a descriptor where possible"""
    fd = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        _set_mode_and_time(fd, path, mode, mtime)
    finally:
        os.close(fd)


def _set_mode_and_time(fd: int, path: str, mode: int, mtime: int) -> None:
    """Sets the mode and time of an open regular file; a failure is logged and ignored, as tarfile does"""
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        else:
            os.chmod(path, mode)
    except OSError as ex:
        LOG.debug("Could not change the mode of %s: %s", path, ex)
    try:
        if os.utime in os.supports_fd:
            os.utime(fd, (mtime, mtime))
        else:
            os.utime(path, (mtime, mtime))
    except OSError as ex:
        LOG.debug("Could not change the time of %s: %s", path, ex)


def _open_extracted_file(path: str, written: Set[Tuple[int, int]]):
    """
    Opens the regular file path resolves to if it was extracted from this archive (its identity is in written);
    otherwise returns None.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(_realpath_allow_missing(path), flags)
    except OSError:
        return None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) not in written:
        os.close(fd)
        return None
    return open(fd, "rb")


def _remove_tar_member_path(path: str, member, written: Set[Tuple[int, int]]) -> None:
    """Removes the file or link at path, without following it, so a member can be created there"""
    import tarfile

    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        raise tarfile.ExtractError(f"Tar member {member.name!r} would replace a directory")
    written.discard((info.st_dev, info.st_ino))
    os.unlink(path)


def _write_tar_file(path: str, data, mode: int, mtime: int, sparse=None, size: int = 0) -> Tuple[int, int]:
    """
    Creates the file path, which must not exist, with data's bytes, mode and mtime; returns (st_dev, st_ino).
    For a sparse member (sparse: its (offset, size) data areas, size: its full size) only the data areas are
    written, so the holes stay holes, as in tarfile.
    """
    import tarfile

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    with open(fd, "wb") as out:
        if sparse is None:
            shutil.copyfileobj(data, out)
        else:
            for offset, length in sparse:
                data.seek(offset)
                out.seek(offset)
                tarfile.copyfileobj(data, out, length)
            out.seek(size)
            out.truncate()
        out.flush()
        # the time is set here only where it can be set through the descriptor
        _set_mode_and_time(fd, path, mode, mtime)
        info = os.fstat(fd)
    return info.st_dev, info.st_ino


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
