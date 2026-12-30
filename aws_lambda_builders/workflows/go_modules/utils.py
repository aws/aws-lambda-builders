"""
Commonly used utilities
"""

import os
import subprocess


def is_strictly_inside(directory, target):
    """
    Returns True if ``target`` resolves to a path strictly inside ``directory``.

    Both paths are resolved with ``os.path.realpath`` so ``..`` segments, absolute paths and symlinks
    are all accounted for. ``directory`` itself is not considered to be inside ``directory``.
    """
    real_directory = os.path.normcase(os.path.realpath(directory))
    real_target = os.path.normcase(os.path.realpath(target))
    try:
        # commonpath compares whole path components, so "/tmp/ab" is not treated as inside "/tmp/a"
        common = os.path.commonpath([real_directory, real_target])
    except ValueError:
        # Paths on different drives (Windows) cannot be nested
        return False
    return common == real_directory and real_target != real_directory


class OSUtils(object):
    """
    Wrapper around file system functions, to make it easy to
    unit test actions in memory
    """

    @property
    def environ(self):
        return os.environ.copy()

    def joinpath(self, *args):
        return os.path.join(*args)

    def popen(self, command, stdout=None, stderr=None, env=None, cwd=None):
        p = subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env, cwd=cwd)
        return p

    @property
    def pipe(self):
        return subprocess.PIPE
