"""Exercise SDK command lifetimes from independent builder processes."""

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from aws_lambda_builders.workflows.dotnet_clipackage.dotnetcli import DotnetCLIExecutionError, SubprocessDotnetCLI

# A stand-in SDK fails if two commands use the same tool store at once.
# Each caller imports its own builder instance in a separate Python process.
CALLER = r"""
import sys, time
from pathlib import Path
from aws_lambda_builders.workflows.dotnet_clipackage.dotnetcli import SubprocessDotnetCLI
root, name, store, peer = sys.argv[1:]
root = Path(root)
(root / (name + '.ready')).touch()
while not (root / 'start').exists():
    time.sleep(.01)
command = r'''
import os, sys, time
from pathlib import Path
store, entered, peer = map(Path, sys.argv[1:])
try:
    fd = os.open(store, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
except FileExistsError:
    sys.stderr.write('concurrent tool-store access')
    sys.exit(12)
try:
    entered.touch()
    if str(peer) != 'none':
        deadline = time.monotonic() + 10
        while not peer.exists():
            if time.monotonic() > deadline:
                sys.stderr.write('separate profiles were serialized')
                sys.exit(13)
            time.sleep(.01)
    else:
        time.sleep(.5)
finally:
    os.close(fd)
    store.unlink()
'''
SubprocessDotnetCLI(dotnet_exe=sys.executable).run(
    ['-c', command, store, str(root / (name + '.entered')), peer]
)
"""


def run_callers(tmp_path, profiles, separate_stores=False):
    processes = []
    try:
        for index, profile in enumerate(profiles):
            name = str(index)
            store = tmp_path / (name + ".store" if separate_stores else "shared.store")
            peer = str(tmp_path / (str(1 - index) + ".entered")) if separate_stores else "none"
            env = dict(os.environ, DOTNET_CLI_HOME=str(profile))
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-c", CALLER, str(tmp_path), name, str(store), peer],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
        deadline = time.monotonic() + 10
        while not all((tmp_path / (str(i) + ".ready")).exists() for i in range(len(processes))):
            assert all(p.poll() is None for p in processes), "caller failed before synchronization"
            assert time.monotonic() < deadline, "callers did not reach synchronization"
            time.sleep(0.01)
        (tmp_path / "start").touch()
        results = [(p.communicate(timeout=30), p.returncode) for p in processes]
        assert all(code == 0 for _, code in results), results
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
            p.communicate()


def test_commands_sharing_a_cli_profile_do_not_overlap(tmp_path):
    profile = tmp_path / "profile"
    run_callers(tmp_path, [profile, profile])


def test_separate_cli_profiles_can_run_concurrently(tmp_path):
    run_callers(tmp_path, [tmp_path / "one", tmp_path / "two"], separate_stores=True)


def test_failed_command_does_not_block_the_next_command(tmp_path, monkeypatch):
    monkeypatch.setenv("DOTNET_CLI_HOME", str(tmp_path / "profile"))
    cli = SubprocessDotnetCLI(dotnet_exe=sys.executable)
    with pytest.raises(DotnetCLIExecutionError, match="deliberate failure"):
        cli.run(["-c", "import sys; sys.stderr.write('deliberate failure'); sys.exit(7)"])
    cli.run(["-c", "pass"])
