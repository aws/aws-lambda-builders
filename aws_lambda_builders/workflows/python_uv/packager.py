"""
UV-based Python dependency packager for AWS Lambda
"""

import copy
import logging
import os
import re
from typing import Dict, List, Optional, Set

import tomli_w

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from aws_lambda_builders.architecture import ARM64, X86_64

from .exceptions import LockFileError, MissingUvError, UvBuildError, UvInstallationError
from .utils import OSUtils, UvConfig, normalize_package_name

LOG = logging.getLogger(__name__)


class SubprocessUv:
    """Low-level interface for executing UV commands via subprocess."""

    def __init__(self, osutils: Optional[OSUtils] = None):
        if osutils is None:
            osutils = OSUtils()
        self._osutils = osutils
        self._uv_executable = self._find_uv_executable()
        self._warnings_seen: Set[str] = set()

    def _find_uv_executable(self) -> str:
        """Find UV executable in PATH."""
        uv_path = self._osutils.which("uv")
        if not uv_path:
            raise MissingUvError()
        return uv_path

    @property
    def uv_executable(self) -> str:
        """Get UV executable path."""
        return self._uv_executable

    def get_uv_version(self) -> Optional[str]:
        """
        Get UV version from the executable.

        Returns:
            UV version string or None if unable to determine
        """
        try:
            rc, stdout, stderr = self._osutils.run_subprocess([self._uv_executable, "--version"])
            if rc == 0 and stdout:
                # UV version output format: "uv 0.1.0" -> ["uv", "0.1.0"]
                parts = stdout.strip().split()
                version_index = 1
                if len(parts) > version_index:
                    return parts[version_index]
        except Exception:
            pass
        return None

    def find_python(self, python_version: str) -> Optional[str]:
        """Find an already-installed interpreter matching the requested Python version."""
        rc, stdout, stderr = self.run_uv_command(
            ["python", "find", "--no-project", "--no-python-downloads", python_version]
        )
        if rc == 0 and stdout:
            return stdout.strip()
        diagnostic = (stderr or "").strip() or (stdout or "").strip() or "no diagnostic output"
        LOG.warning("Could not locate target Python %s via uv (exit code %d): %s", python_version, rc, diagnostic)
        return None

    def run_uv_command(self, args: List[str], cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> tuple:
        """
        Execute UV command with given arguments.

        Args:
            args: UV command arguments
            cwd: Working directory
            env: Environment variables

        Returns:
            Tuple of (return_code, stdout, stderr)
        """
        cmd = [self._uv_executable] + args
        LOG.debug("Executing UV command: %s", " ".join(cmd))

        rc, stdout, stderr = self._osutils.run_subprocess(cmd, cwd=cwd, env=env)

        LOG.debug("UV command return code: %d", rc)
        LOG.debug("UV stdout: %s", stdout)
        LOG.debug("UV stderr: %s", stderr)
        self._log_warnings(stderr)

        return rc, stdout, stderr

    def _log_warnings(self, stderr: Optional[str]) -> None:
        """Log each `warning:` block uv prints, once per build; uv repeats some on every command."""
        blocks: List[List[str]] = []
        current = None
        for line in (stderr or "").splitlines():
            if line.startswith("warning:"):
                current = [line]
                blocks.append(current)
            elif current is not None and line[:1] in (" ", "\t"):
                current.append(line)  # uv indents a warning's continuation lines
            else:
                current = None
        for block in blocks:
            message = "\n".join(block)
            if message not in self._warnings_seen:
                self._warnings_seen.add(message)
                LOG.warning("uv %s", message)


class UvRunner:
    """High-level wrapper around UV operations."""

    def __init__(self, uv_subprocess: Optional[SubprocessUv] = None, osutils: Optional[OSUtils] = None):
        if osutils is None:
            osutils = OSUtils()
        if uv_subprocess is None:
            uv_subprocess = SubprocessUv(osutils)

        self._uv = uv_subprocess
        self._osutils = osutils

    @property
    def uv_version(self) -> Optional[str]:
        """Get UV version."""
        return self._uv.get_uv_version()

    def cache_dir(self, cwd: Optional[str] = None) -> Optional[str]:
        """Get the cache directory UV would use, or None if UV can't report it.

        Ask from the project directory: a project can set its own cache-dir in
        ``[tool.uv]``, and UV only reads that when it runs there.
        """
        rc, stdout, _ = self._uv.run_uv_command(["cache", "dir"], cwd)
        if rc != 0 or not stdout:
            return None
        return stdout.strip()

    def install_requirements(
        self,
        requirements_path: str,
        target_dir: str,
        config: Optional[UvConfig] = None,
        python_version: Optional[str] = None,
        platform: Optional[str] = None,
        architecture: Optional[str] = None,
        cwd: Optional[str] = None,
    ) -> None:
        """
        Install requirements using UV pip interface.

        Cache options come from ``config``. Normally that leaves UV on its own default cache,
        which outlives a single build so UV can reuse downloads across functions and builds.
        Only when that default can't be created does the builder point ``config`` at a
        cache under the build's scratch directory, which is discarded after the build.

        Args:
            requirements_path: Path to requirements.txt file
            target_dir: Directory to install dependencies
            config: UV configuration options
            python_version: Target Python version
            platform: Target platform
            architecture: Target architecture
        """
        if config is None:
            config = UvConfig()

        args = ["pip", "install"]

        # Resolve the requirements file before UV changes to the project or workspace directory
        args.extend(["-r", os.path.abspath(requirements_path)])

        # Resolve --target to an absolute path: UV runs from the project or workspace directory,
        # so a relative target (e.g. the incremental-build dependencies dir) would otherwise be
        # created under the UV's cwd instead of the build root.
        target_dir = os.path.abspath(target_dir)
        args.extend(["--target", target_dir])

        target_python = self._find_target_python(python_version) if config.compile_bytecode else None

        # Add configuration arguments that are independent of interpreter selection.
        args.extend(config.to_uv_args())

        # Add platform-specific arguments
        if python_version:
            args.extend(["--python-version", python_version])

            # Use the exact interpreter found by UV instead of repeating a version request that
            # could resolve differently when the install command runs.
            if target_python:
                args.extend(["--python", target_python])

        # UV currently produces timestamp-based bytecode. SAM packages files with normalized
        # timestamps, so that bytecode would be rejected by the Lambda runtime after deployment.
        # Keep UV compilation disabled and generate unchecked-hash bytecode below instead.
        args.append("--no-compile-bytecode")

        if platform and architecture:
            # UV pip install uses --python-platform format
            # Map Lambda architectures to UV platform strings
            platform_mapping = {
                ("linux", X86_64): "x86_64-unknown-linux-gnu",
                ("linux", ARM64): "aarch64-unknown-linux-gnu",
            }

            platform_key = (platform, architecture)
            if platform_key in platform_mapping:
                python_platform = platform_mapping[platform_key]
                if python_version:
                    version_info = tuple(int(part) for part in python_version.split(".")[:2])
                    # Match Lambda's AL2/AL2023 manylinux targets, not the build host's glibc.
                    manylinux_version = "2_34" if version_info >= (3, 12) else "2_17"
                    target_arch = "aarch64" if architecture == ARM64 else "x86_64"
                    python_platform = f"{target_arch}-manylinux_{manylinux_version}"
                args.extend(["--python-platform", python_platform])

        # uv rejects --no-compile-bytecode when UV_COMPILE_BYTECODE is also set ("cannot be used
        # with"), so drop the variable for this command; bytecode is handled by _compile_bytecode.
        env = self._osutils.original_environ()
        env.pop("UV_COMPILE_BYTECODE", None)

        # Execute UV pip install
        rc, stdout, stderr = self._uv.run_uv_command(args, cwd, env=env)

        if rc != 0:
            raise UvInstallationError(reason=f"UV pip install failed: {stderr}")

        LOG.debug("UV pip install completed successfully: %s", stdout)

        if target_python:
            self._compile_bytecode(target_python, target_dir)

    def compile_bytecode(self, python_version: Optional[str], paths: List[str]) -> None:
        """Compile unchecked-hash bytecode for the given files and directories with the target Python."""
        target_python = self._find_target_python(python_version)
        if target_python:
            self._compile_bytecode(target_python, *paths)

    def _find_target_python(self, python_version: Optional[str]) -> Optional[str]:
        """Find the interpreter that compiles bytecode for the target runtime, or None if there isn't one."""
        if not python_version:
            LOG.warning("Target Python version is unavailable; skipping bytecode compilation")
            return None
        return self._uv.find_python(python_version)

    def _compile_bytecode(self, python_executable: str, *paths: str) -> None:
        """Compile reusable bytecode with the interpreter selected for the target runtime."""
        command = [
            python_executable,
            "-m",
            "compileall",
            "-f",
            "-q",
            "--invalidation-mode",
            "unchecked-hash",
            *paths,
        ]
        LOG.debug("Compiling unchecked-hash bytecode: %s", " ".join(command))
        rc, stdout, stderr = self._osutils.run_subprocess(command)
        if rc != 0:
            diagnostic = stderr.strip() or stdout.strip() or "no diagnostic output"
            LOG.warning(
                "Could not compile unchecked-hash bytecode with target Python (exit code %d): %s",
                rc,
                diagnostic,
            )
            return

        LOG.debug("Python bytecode compilation completed successfully: %s", stdout)


class PythonUvDependencyBuilder:
    """High-level dependency builder that orchestrates UV operations."""

    def __init__(
        self, osutils: Optional[OSUtils] = None, runtime: Optional[str] = None, uv_runner: Optional[UvRunner] = None
    ):
        if osutils is None:
            osutils = OSUtils()
        if uv_runner is None:
            uv_runner = UvRunner(osutils=osutils)

        self._osutils = osutils
        self._uv_runner = uv_runner
        self.runtime = runtime

    def build_dependencies(
        self,
        artifacts_dir_path: str,
        scratch_dir_path: str,
        manifest_path: str,
        architecture: str = X86_64,
        config: Optional[UvConfig] = None,
    ) -> None:
        """
        Build Python dependencies using UV.

        Args:
            artifacts_dir_path: Directory to write dependencies
            scratch_dir_path: Temporary directory for build operations
            manifest_path: Path to dependency manifest file
            architecture: Target architecture (X86_64 or ARM64)
            config: UV configuration options
        """
        LOG.info("Building Python dependencies using UV")
        LOG.info("Manifest file: %s", manifest_path)
        LOG.info("Target architecture: %s", architecture)
        LOG.info("Using scratch directory: %s", scratch_dir_path)

        if config is None:
            config = UvConfig()
        config = self._with_writable_cache(config, scratch_dir_path, os.path.dirname(manifest_path))

        # Determine Python version from runtime
        python_version = self._extract_python_version(self.runtime)

        # Determine manifest type and build accordingly
        manifest_name = os.path.basename(manifest_path)

        try:
            # Get the appropriate build handler based on manifest type
            # This dispatch system allows different build strategies:
            # - pyproject.toml: Uses uv export + uv pip install (for cross-platform support)
            # - requirements.txt: Uses uv pip install with platform targeting
            handler = self._get_manifest_handler(manifest_name)

            # Execute the selected build strategy
            # All paths ultimately use UvRunner.install_requirements() with --python-platform
            # for cross-platform Lambda builds (Linux x86_64 or ARM64)
            handler(manifest_path, artifacts_dir_path, scratch_dir_path, python_version, architecture, config)

        except Exception as e:
            LOG.error("Failed to build dependencies: %s", str(e))
            raise

    def _with_writable_cache(self, config: UvConfig, scratch_dir: str, project_dir: str) -> UvConfig:
        """Use a cache under scratch_dir only when UV's own cache can't be created.

        For example, a container build run as a host uid that has no home directory.
        """
        if config.cache_dir or config.no_cache:
            return config
        cache_dir = self._uv_runner.cache_dir(cwd=project_dir)
        if not cache_dir or _can_create_dir(cache_dir):
            return config
        # Absolute, because UV runs from the project and the workspace root in turn.
        fallback = os.path.abspath(os.path.join(scratch_dir, "uv-cache"))
        LOG.warning("UV cache directory %s is not writable, using %s for this build", cache_dir, fallback)
        config = copy.copy(config)
        config.cache_dir = fallback
        return config

    def _get_manifest_handler(self, manifest_name: str):
        """Get the appropriate handler function for a manifest file.

        Uses a dictionary-based dispatch pattern for extensibility.
        This allows easy addition of new manifest types in the future
        without modifying the core dispatch logic.
        """
        # Exact match handlers for specific manifest files
        exact_handlers = {
            "pyproject.toml": self._handle_pyproject_build,
        }

        # Check for exact match first
        if manifest_name in exact_handlers:
            return exact_handlers[manifest_name]

        # Check for requirements file pattern
        if self._is_requirements_file(manifest_name):
            return self._build_from_requirements

        # Generic unsupported file - covers uv.lock and everything else
        raise UvBuildError(reason=f"Unsupported manifest file: {manifest_name}")

    def _handle_pyproject_build(
        self,
        manifest_path: str,
        target_dir: str,
        scratch_dir: str,
        python_version: str,
        architecture: str,
        config: UvConfig,
    ) -> None:
        """
        Smart pyproject.toml handler that checks for uv.lock.

        If uv.lock exists, use lock-based build for more precise dependency resolution.
        Otherwise, use standard pyproject.toml build.
        """
        project_dir = os.path.dirname(manifest_path)
        workspace_dir = self._resolve_workspace_dir(project_dir)
        uv_lock_path = os.path.join(workspace_dir, "uv.lock")

        if os.path.exists(uv_lock_path):
            LOG.info("Found uv.lock at %s - using lock-based build for precise dependencies", uv_lock_path)
            # Use lock file for more precise builds
            self._build_from_lock_file(
                uv_lock_path,
                target_dir,
                scratch_dir,
                python_version,
                architecture,
                config,
                project_dir=project_dir,
                workspace_dir=workspace_dir,
            )
        else:
            # Standard pyproject.toml build
            self._build_from_pyproject(
                manifest_path,
                target_dir,
                scratch_dir,
                python_version,
                architecture,
                config,
                workspace_dir=workspace_dir,
            )

    def _resolve_workspace_dir(self, project_dir: str) -> str:
        """Find the workspace root, falling back for UV versions without this command."""
        version = self._uv_runner.uv_version
        # Only interpret plain release versions. Probe the command for unknown
        # or prerelease versions instead of assuming whether it is supported.
        if version and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            if tuple(int(part) for part in version.split(".")) < (0, 9, 9):
                self._log_workspace_fallback(project_dir)
                return project_dir

        rc, stdout, stderr = self._uv_runner._uv.run_uv_command(["workspace", "dir"], cwd=project_dir)
        workspace_dir = stdout.strip() if rc == 0 else ""
        if workspace_dir:
            return workspace_dir
        if rc != 0 and "unrecognized subcommand 'workspace'" in stderr:
            self._log_workspace_fallback(project_dir)
            return project_dir
        # Other failures do not establish that this is a standalone project. Stop
        # rather than risk missing a workspace lock and regenerating it, or installing
        # workspace-relative dependencies from the wrong directory. This deliberately
        # also stops standalone builds when discovery fails. A successful exit with
        # empty output is still a failure to discover the root, not evidence of no workspace.
        reason = stderr.strip() or f"uv workspace dir returned no workspace path (exit code {rc})"
        raise UvBuildError(reason=f"Could not determine the UV workspace root for {project_dir}: {reason}")

    def _log_workspace_fallback(self, project_dir: str) -> None:
        """Use workspace configuration only as a warning hint, not as a root or membership decision."""
        LOG.debug(
            "This UV build does not support `uv workspace dir` (requires uv >= 0.9.9); "
            "falling back to project directory %s.",
            project_dir,
        )
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.10
            try:
                import tomli as tomllib
            except ModuleNotFoundError:
                LOG.debug("Skipping workspace configuration hint: no TOML parser is available.")
                return

        directory = os.path.abspath(project_dir)
        while True:
            manifest = os.path.join(directory, "pyproject.toml")
            try:
                with open(manifest, "rb") as file:
                    config = tomllib.load(file)
                # Ancestor manifests may contain valid TOML with unrelated value types.
                # Only an actual table is a workspace hint; diagnostics must not fail the build.
                tool_config = config.get("tool")
                uv_config = tool_config.get("uv") if isinstance(tool_config, dict) else None
                has_uv_workspace_table = isinstance(uv_config, dict) and isinstance(uv_config.get("workspace"), dict)
                if has_uv_workspace_table:
                    LOG.warning(
                        "UV does not support `uv workspace dir` (requires uv >= 0.9.9), and workspace "
                        "configuration was found in %s. Falling back to project directory %s. "
                        "If this project is a member of that workspace, upgrade uv. "
                        "Workspace members and exclusions have not been evaluated.",
                        manifest,
                        project_dir,
                    )
                    return
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                LOG.debug("Could not inspect workspace configuration in %s: %s", manifest, error)
            parent = os.path.dirname(directory)
            if parent == directory:
                return
            directory = parent

    def _is_requirements_file(self, filename: str) -> bool:
        """
        Check if a filename represents a valid requirements file.

        Follows Python ecosystem conventions:
        - requirements.txt (standard)
        - requirements-*.txt (environment-specific: dev, test, prod, etc.)
        """
        if filename == "requirements.txt":
            return True

        # Allow environment-specific requirements files like requirements-dev.txt
        # Must have at least one character after the dash and before .txt
        if (
            filename.startswith("requirements-")
            and filename.endswith(".txt")
            and len(filename) > len("requirements-.txt")
        ):
            return True

        return False

    @staticmethod
    def _read_lock_file(lock_path: str) -> Dict:
        try:
            with open(lock_path, "rb") as lock_file:
                return tomllib.load(lock_file)
        except FileNotFoundError:
            # Leave missing-lock diagnostics to UV.
            return {}

    @classmethod
    def _lock_export_options(cls, lock_path: str) -> List[str]:
        """Reuse the resolver settings that produced the lock when checking it for export."""
        options = cls._read_lock_file(lock_path).get("options", {})

        # Relative cutoffs also store a placeholder date for backwards compatibility.
        if "exclude-newer-span" in options:
            options["exclude-newer"] = options["exclude-newer-span"]

        args = []
        for option, flag in (
            ("resolution-mode", "--resolution"),
            ("prerelease-mode", "--prerelease"),
            ("fork-strategy", "--fork-strategy"),
            ("exclude-newer", "--exclude-newer"),
        ):
            if option in options:
                args.extend([flag, options[option]])
        for package, cutoff in options.get("exclude-newer-package", {}).items():
            value = cutoff
            if cutoff is False:
                # UV only accepts the lowercase TOML spelling for an opt-out.
                value = "false"
            elif isinstance(cutoff, dict):
                value = cutoff["span"] if "span" in cutoff else cutoff["timestamp"]
            args.extend(["--exclude-newer-package", f"{package}={value}"])
        return args

    @classmethod
    def _check_prune_names(cls, lock_path: str, prune: List[str]) -> None:
        """Fail on prune names missing from the lock; `uv export --prune` ignores them silently."""
        if not prune:
            return
        lock = cls._read_lock_file(lock_path)
        if not lock:
            return
        packages = lock.get("package", [])

        locked = {package.get("name") for package in packages if isinstance(package, dict)}
        missing = [name for name in prune if normalize_package_name(name) not in locked]
        if missing:
            raise LockFileError(reason=f"Build option uv_prune names packages not in {lock_path}: {', '.join(missing)}")

    @classmethod
    def _lock_has_index_pins(cls, lock_path: str) -> bool:
        """Check uv's lock metadata for dependencies pinned to a named index."""
        for package in cls._read_lock_file(lock_path).get("package", []):
            metadata = package.get("metadata", {})
            requirements = [metadata.get("requires-dist", []), *metadata.get("requires-dev", {}).values()]
            if any("index" in requirement for group in requirements for requirement in group):
                return True
        return False

    @staticmethod
    def _write_pylock(export: str, pylock_path: str, workspace_dir: str) -> None:
        """Write the export to scratch with its local artifact paths resolved."""
        lock = tomllib.loads(export)
        for package in lock.get("packages", []):
            artifacts = [package.get(kind, {}) for kind in ("directory", "archive", "sdist")]
            artifacts.extend(package.get("wheels", []))
            for artifact in artifacts:
                if "path" in artifact:
                    artifact["path"] = os.path.abspath(os.path.join(workspace_dir, artifact["path"]))

        with open(pylock_path, "wb") as lock_file:
            tomli_w.dump(lock, lock_file)

    def _build_from_lock_file(
        self,
        lock_path: str,
        target_dir: str,
        scratch_dir: str,
        python_version: str,
        architecture: str,
        config: UvConfig,
        project_dir: Optional[str] = None,
        workspace_dir: Optional[str] = None,
    ) -> None:
        """Build dependencies from uv.lock file.

        Uses uv export to create an installable lock snapshot, then installs
        with uv pip install which supports cross-platform builds (--python-platform).
        This is necessary because uv sync doesn't support platform targeting.
        """
        LOG.info("Building from UV lock file")

        try:
            if project_dir is None:
                project_dir = os.path.dirname(lock_path)
            self._check_prune_names(lock_path, config.prune)

            # A requirements.txt export drops package-level index pins. A pylock
            # export retains the resolved distribution URLs for platform selection.
            export_format = "pylock.toml" if self._lock_has_index_pins(lock_path) else "requirements.txt"
            export_name = "pylock.toml" if export_format == "pylock.toml" else "lock_requirements.txt"
            temp_requirements = os.path.abspath(os.path.join(scratch_dir, export_name))
            export_args = [
                "export",
                "--locked",  # Reject stale locks rather than rewriting them or omitting new dependencies
                "--format",
                export_format,
                "--no-emit-project",  # Don't include the project itself, only dependencies
                "--no-default-groups",  # Exclude PEP 735 default groups (e.g. dev/test) from Lambda zips
                # Install package bodies instead of editable .pth links, which break in Lambda zips.
                "--no-editable",
                # We want to specify the version because `uv export` might default to using a different one
                # This is important for dependencies that use different versions depending on python version
                "--python",
                python_version,
            ]
            export_dir = project_dir
            if export_format == "pylock.toml":
                # Without an output filename, UV versions resolve paths against
                # either the workspace or the working directory. Make those agree
                # while selecting the requested project or workspace member.
                if workspace_dir is None:
                    workspace_dir = self._resolve_workspace_dir(project_dir)
                export_dir = workspace_dir
                export_args.extend(["--project", os.path.abspath(project_dir)])
            else:
                export_args.extend(["--output-file", temp_requirements])
            export_args.extend(config.to_export_args())
            export_args.extend(self._lock_export_options(lock_path))
            export_args.extend(config.cache_args())

            rc, stdout, stderr = self._uv_runner._uv.run_uv_command(export_args, cwd=export_dir)
            if rc != 0:
                raise LockFileError(reason=f"Failed to export lock file: {stderr}")

            # Export selects the member's dependencies, but exported local paths
            # are relative to the workspace root.
            if workspace_dir is None:
                workspace_dir = self._resolve_workspace_dir(project_dir)
            if export_format == "pylock.toml":
                self._write_pylock(stdout, temp_requirements, workspace_dir)

            # Install with platform targeting
            self._uv_runner.install_requirements(
                requirements_path=temp_requirements,
                target_dir=target_dir,
                config=config,
                python_version=python_version,
                platform="linux",
                cwd=workspace_dir,
                architecture=architecture,
            )
        except LockFileError:
            raise
        except Exception as e:
            raise LockFileError(reason=str(e))

    def _build_from_pyproject(
        self,
        pyproject_path: str,
        target_dir: str,
        scratch_dir: str,
        python_version: str,
        architecture: str,
        config: UvConfig,
        workspace_dir: Optional[str] = None,
    ) -> None:
        """Build dependencies from pyproject.toml file using UV's native workflow."""
        LOG.info("Building from pyproject.toml using UV lock and export")

        try:
            # Generate lock file from pyproject.toml
            LOG.debug("Creating lock file from pyproject.toml")
            lock_args = ["lock", "--no-progress"]
            if python_version:
                lock_args.extend(["--python", python_version])
            # uv lock also needs a writable cache, same as export and pip install.
            lock_args.extend(config.cache_args())

            project_dir = os.path.dirname(pyproject_path)
            rc, stdout, stderr = self._uv_runner._uv.run_uv_command(lock_args, cwd=project_dir)
            if rc != 0:
                raise UvBuildError(reason=f"UV lock failed: {stderr}")

            # Reuse lock file build logic
            if workspace_dir is None:
                workspace_dir = self._resolve_workspace_dir(project_dir)
            lock_path = os.path.join(workspace_dir, "uv.lock")
            self._build_from_lock_file(
                lock_path,
                target_dir,
                scratch_dir,
                python_version,
                architecture,
                config,
                project_dir=project_dir,
                workspace_dir=workspace_dir,
            )

        except Exception as e:
            raise UvBuildError(reason=f"Failed to build from pyproject.toml: {str(e)}")

    def _build_from_requirements(
        self,
        requirements_path: str,
        target_dir: str,
        scratch_dir: str,
        python_version: str,
        architecture: str,
        config: UvConfig,
    ) -> None:
        """Build dependencies from requirements.txt file.

        ``scratch_dir`` is unused here; it is part of the signature shared by every manifest
        handler dispatched from :meth:`build_dependencies`.
        """
        LOG.info("Building from requirements file")

        try:
            # Resolve the manifest before running UV from its directory for local dependencies.
            requirements_path = os.path.abspath(requirements_path)
            self._uv_runner.install_requirements(
                requirements_path=requirements_path,
                target_dir=target_dir,
                config=config,
                python_version=python_version,
                platform="linux",
                architecture=architecture,
                cwd=os.path.dirname(requirements_path),
            )
        except Exception as e:
            raise UvBuildError(reason=f"Failed to build from requirements: {str(e)}")

    def _extract_python_version(self, runtime: Optional[str]) -> str:
        """Extract Python version from runtime string."""
        if not runtime:
            raise UvBuildError(reason="Runtime is required but was not provided")

        # Extract version from runtime like "python3.9" -> "3.9"
        if runtime.startswith("python"):
            return runtime.replace("python", "")

        return runtime


def _can_create_dir(path: str) -> bool:
    """Whether path exists as a writable directory or could be created."""
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            return False
        path = parent
    return os.path.isdir(path) and os.access(path, os.W_OK)
