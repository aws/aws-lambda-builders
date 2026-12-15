"""
Commonly used utilities
"""

import logging
import os
import platform
import subprocess
import zipfile

from aws_lambda_builders.utils import which

LOG = logging.getLogger(__name__)


class OSUtils(object):
    """
    Convenience wrapper around common system functions
    """

    def popen(self, command, stdout=None, stderr=None, env=None, cwd=None):
        p = subprocess.Popen(command, stdout=stdout, stderr=stderr, env=env, cwd=cwd)
        return p

    def is_windows(self):
        return platform.system().lower() == "windows"

    def which(self, executable, executable_search_paths=None):
        return which(executable, executable_search_paths=executable_search_paths)

    def unzip(self, zip_file_path, output_dir, permission=None):
        """
        This method and dependent methods were copied from SAM CLI, but with the addition of deleting the zip file
        https://github.com/aws/aws-sam-cli/blob/458076265651237a662a372f54d5b3df49fd6797/samcli/local/lambdafn/zip.py#L81

        Unzip the given file into the given directory while preserving file permissions in the process.
        Parameters
        ----------
        zip_file_path : str
            Path to the zip file
        output_dir : str
            Path to the directory where the it should be unzipped to
        permission : int
            Permission to set in an octal int form
        """

        with zipfile.ZipFile(zip_file_path, "r") as zip_ref:
            # For each item in the zip file, extract the file and set permissions if available
            for file_info in zip_ref.infolist():
                extracted_path = self._extract(file_info, output_dir, zip_ref)
                self._set_permissions(file_info, extracted_path)
                self._override_permissions(extracted_path, permission)

        self._override_permissions(output_dir, permission)

        os.remove(zip_file_path)

    def _is_symlink(self, file_info):
        """
        Check the upper 4 bits of the external attribute for a symlink.
        See: https://unix.stackexchange.com/questions/14705/the-zip-formats-external-file-attribute
        Parameters
        ----------
        file_info : zipfile.ZipInfo
            The ZipInfo for a ZipFile
        Returns
        -------
        bool
            A response regarding whether the ZipInfo defines a symlink or not.
        """
        symlink = 0xA
        return (file_info.external_attr >> 28) == symlink

    def _extract(self, file_info, output_dir, zip_ref):
        """
        Unzip the given file into the given directory while preserving file permissions in the process.
        Parameters
        ----------
        file_info : zipfile.ZipInfo
            The ZipInfo for a ZipFile
        output_dir : str
            Path to the directory where the it should be unzipped to
        zip_ref : zipfile.ZipFile
            The ZipFile we are working with.
        Returns
        -------
        string
            Returns the target path the Zip Entry was extracted to.

        Raises
        ------
        ValueError
            If the entry is a symlink, or it resolves to a location outside of output_dir
        """

        # The archive is created by `dotnet lambda package`, which stores the content of linked files as regular
        # files, so a symlink entry is not expected and is treated as unsupported.
        if self._is_symlink(file_info):
            raise ValueError(
                f"Failed to extract '{file_info.filename}' from the zip file. Symlink entries are not supported. "
                "Replace the symlink in your project with the file it points to and rebuild."
            )

        # output_dir can already contain links, so check where the entry resolves to before extracting it
        output_dir_real = os.path.realpath(output_dir)
        member_path = self._member_path(output_dir, file_info.filename)
        for path in (os.path.dirname(member_path), member_path):
            if not self._is_within_directory(output_dir_real, os.path.realpath(path)):
                raise ValueError(
                    f"Failed to extract '{file_info.filename}' from the zip file. "
                    "The entry resolves to a location outside the output directory."
                )

        return zip_ref.extract(file_info, output_dir)

    @staticmethod
    def _member_path(output_dir, filename):
        """
        Return the path zipfile extracts a regular entry to: separators are normalized, and the drive,
        empty, '.' and '..' parts of the name are dropped (see ZipFile._extract_member).
        """
        arcname = filename.replace("/", os.path.sep)
        if os.path.altsep:
            arcname = arcname.replace(os.path.altsep, os.path.sep)
        arcname = os.path.splitdrive(arcname)[1]
        parts = [part for part in arcname.split(os.path.sep) if part not in ("", os.path.curdir, os.path.pardir)]
        return os.path.join(output_dir, *parts)

    @staticmethod
    def _is_within_directory(directory, path):
        """
        Check whether path is directory itself or located inside of it. Both paths are expected to be resolved.
        """
        return path == directory or path.startswith(directory.rstrip(os.path.sep) + os.path.sep)

    def _override_permissions(self, path, permission):
        """
        Forcefully override the permissions on the path
        Parameters
        ----------
        path str
            Path where the file or directory
        permission octal int
            Permission to set
        """
        if permission:
            os.chmod(path, permission)

    def _set_permissions(self, zip_file_info, extracted_path):
        """
        Sets permissions on the extracted file by reading the ``external_attr`` property of given file info.
        Parameters
        ----------
        zip_file_info : zipfile.ZipInfo
            Object containing information about a file within a zip archive
        extracted_path : str
            Path where the file has been extracted to
        """

        # Permission information is stored in first two bytes. Only the 0o755 part of the mode is applied.
        permission = (zip_file_info.external_attr >> 16) & 0o755
        if not permission:
            # Zips created on certain Windows machines, however, might not have any permission information on them.
            # Skip setting a permission on these files.
            LOG.debug("File %s in zipfile does not have permission information", zip_file_info.filename)
            return

        os.chmod(extracted_path, permission)

    @property
    def pipe(self):
        return subprocess.PIPE
