import os

from unittest import TestCase
from unittest.mock import patch, MagicMock

from aws_lambda_builders.workflows.dotnet_clipackage.dotnetcli import SubprocessDotnetCLI, DotnetCLIExecutionError


class TestSubprocessDotnetCLI(TestCase):
    @patch("aws_lambda_builders.workflows.dotnet_clipackage.utils.OSUtils")
    def setUp(self, MockOSUtils):
        self.os_utils = MockOSUtils.return_value
        lock_patch = patch("aws_lambda_builders.workflows.dotnet_clipackage.dotnetcli.FileLock")
        self.file_lock = lock_patch.start()
        self.addCleanup(lock_patch.stop)
        mkdir_patch = patch("aws_lambda_builders.workflows.dotnet_clipackage.dotnetcli.os.makedirs")
        mkdir_patch.start()
        self.addCleanup(mkdir_patch.stop)

    def test_dotnetcli_name_windows(self):
        self.os_utils.reset_mock()
        self.os_utils.is_windows.return_value = True

        dotnetCli = SubprocessDotnetCLI(os_utils=self.os_utils)

        assert dotnetCli.dotnet_exe == "dotnet.exe"

    def test_dotnetcli_name_non_windows(self):
        self.os_utils.reset_mock()
        self.os_utils.is_windows.return_value = False

        dotnetCli = SubprocessDotnetCLI(os_utils=self.os_utils)

        assert dotnetCli.dotnet_exe == "dotnet"

    def test_invalid_args(self):
        self.os_utils.reset_mock()
        self.os_utils.is_windows.return_value = True

        dotnetCli = SubprocessDotnetCLI(os_utils=self.os_utils)

        self.assertRaises(ValueError, dotnetCli.run, None)
        self.assertRaises(ValueError, dotnetCli.run, [])

    def test_success_exitcode(self):
        self.os_utils.reset_mock()
        self.os_utils.is_windows.return_value = True

        proc = MagicMock()
        mockStdOut = MagicMock()
        mockStdErr = MagicMock()
        proc.communicate.return_value = (mockStdOut, mockStdErr)
        proc.returncode = 0

        mockStdOut.decode.return_value = "useful info"
        mockStdErr.decode.return_value = "useful error"

        self.os_utils.popen.return_value = proc

        dotnetCli = SubprocessDotnetCLI(os_utils=self.os_utils)
        dotnetCli.run(["--info"])

    def test_error_exitcode(self):
        self.os_utils.reset_mock()
        self.os_utils.is_windows.return_value = True

        proc = MagicMock()
        mockStdOut = MagicMock()
        mockStdErr = MagicMock()
        proc.communicate.return_value = (mockStdOut, mockStdErr)
        proc.returncode = -1

        mockStdOut.decode.return_value = "useful info"
        mockStdErr.decode.return_value = "useful error"

        self.os_utils.popen.return_value = proc

        dotnetCli = SubprocessDotnetCLI(os_utils=self.os_utils)
        self.assertRaises(DotnetCLIExecutionError, dotnetCli.run, ["--info"])

    def test_profile_lock_matches_sdk_home_and_working_directory(self):
        proc = self.os_utils.popen.return_value
        proc.communicate.return_value = (b"", b"")
        proc.returncode = 0
        default_home = os.path.abspath("default-profile")
        custom_home = os.path.abspath("custom-profile")
        cwd = os.path.abspath("source")
        for configured_home, expected_home in [
            (custom_home, custom_home),
            ("relative-profile", os.path.join(cwd, "relative-profile")),
            ("", default_home),
        ]:
            with (
                self.subTest(configured_home=configured_home),
                patch.dict(
                    os.environ,
                    {"DOTNET_CLI_HOME": configured_home, "HOME": default_home, "USERPROFILE": default_home},
                ),
            ):
                SubprocessDotnetCLI(os_utils=self.os_utils).run(["--info"], cwd=cwd)
                self.file_lock.assert_called_with(os.path.join(expected_home, ".dotnet", "aws-lambda-builders.lock"))

    def test_lock_is_released_when_process_cannot_start(self):
        self.os_utils.popen.side_effect = OSError("cannot start SDK")
        with self.assertRaises(OSError):
            SubprocessDotnetCLI(os_utils=self.os_utils).run(["--info"])
        self.file_lock.return_value.__exit__.assert_called_once()
