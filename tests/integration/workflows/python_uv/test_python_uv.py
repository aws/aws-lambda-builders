import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from base64 import b64encode
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase, skipIf
from unittest.mock import patch

from parameterized import parameterized, parameterized_class

from aws_lambda_builders.builder import LambdaBuilder
from aws_lambda_builders.exceptions import WorkflowFailedError
from aws_lambda_builders.utils import which
from aws_lambda_builders.workflows.python_uv.packager import PythonUvDependencyBuilder
from aws_lambda_builders.workflows.python_uv.utils import EXPERIMENTAL_FLAG_BUILD_PERFORMANCE

IS_WINDOWS = platform.system().lower() == "windows"


class _ExplicitIndexHandler(SimpleHTTPRequestHandler):
    def send_head(self):
        token = b64encode(b"fixture:test-only").decode("ascii")
        if self.path.startswith("/private/") and self.headers.get("Authorization") != f"Basic {token}":
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
            self.end_headers()
            return None
        return super().send_head()


def _write_index_fixture_wheel(package_name, directory):
    wheel_name = f"{package_name}-1.0-py3-none-any.whl"
    dist_info = f"{package_name}-1.0.dist-info"
    with zipfile.ZipFile(directory / wheel_name, "w") as wheel:
        wheel.writestr(f"{package_name}.py", "VALUE = 1\n")
        wheel.writestr(f"{dist_info}/METADATA", f"Metadata-Version: 2.1\nName: {package_name}\nVersion: 1.0\n")
        wheel.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(f"{dist_info}/RECORD", "")
    return wheel_name


@parameterized_class(("experimental_flags",), [([]), ([EXPERIMENTAL_FLAG_BUILD_PERFORMANCE])])
class TestPythonUvWorkflow(TestCase):
    """
    Verifies that `python_uv` workflow works by building a Lambda with simple dependencies
    """

    TEST_DATA_FOLDER = os.path.join(os.path.dirname(__file__), "testdata")
    experimental_flags = []

    def setUp(self):
        self.source_dir = self.TEST_DATA_FOLDER
        self.artifacts_dir = tempfile.mkdtemp()
        self.scratch_dir = tempfile.mkdtemp()
        self.dependencies_dir = tempfile.mkdtemp()

        self.manifest_path_requirements = os.path.join(self.TEST_DATA_FOLDER, "requirements-simple.txt")
        self.manifest_path_pyproject = os.path.join(self.TEST_DATA_FOLDER, "pyproject.toml")

        # PIP-equivalent test files for compatibility validation
        self.manifest_path_numpy = os.path.join(self.TEST_DATA_FOLDER, "requirements-numpy.txt")
        self.manifest_path_wrapt = os.path.join(self.TEST_DATA_FOLDER, "requirements-wrapt.txt")
        self.manifest_path_invalid = os.path.join(self.TEST_DATA_FOLDER, "requirements-invalid.txt")

        self.test_data_files = {
            "__init__.py",
            "main.py",
            "requirements-simple.txt",
            "pyproject.toml",
            "requirements-numpy.txt",
            "requirements-wrapt.txt",
            "requirements-invalid.txt",
            "pyproject-numpy.toml",
            "pyproject-wrapt.toml",
        }

    def tearDown(self):
        shutil.rmtree(self.artifacts_dir)
        shutil.rmtree(self.scratch_dir)
        shutil.rmtree(self.dependencies_dir)

    @parameterized.expand([("standalone",), ("local_wheel",), ("workspace",)])
    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_installs_dependency_pinned_to_explicit_index(self, layout):
        include_local_wheel = layout != "standalone"
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source_dir = root / "function"
            source_dir.mkdir()
            workspace_dir = root if layout == "workspace" else source_dir
            package_dir = root / "private" / "private-demo"
            package_dir.mkdir(parents=True)
            (root / "default").mkdir()

            wheel_name = _write_index_fixture_wheel("private_demo", package_dir)
            local_requirement = local_source = ""
            if include_local_wheel:
                local_wheel = _write_index_fixture_wheel("local_demo", root)
                local_requirement = ', "local-demo==1.0"'
                local_source = f'local-demo = {{ path = "../{local_wheel}" }}'
            (package_dir / "index.html").write_text(f'<a href="{wheel_name}">{wheel_name}</a>', encoding="utf-8")

            credentials = {"UV_INDEX_PRIVATE_USERNAME": "fixture", "UV_INDEX_PRIVATE_PASSWORD": "test-only"}
            handler = partial(_ExplicitIndexHandler, directory=directory)
            with (
                patch.dict(os.environ, {"UV_NO_CACHE": "true", **credentials}),
                ThreadingHTTPServer(("127.0.0.1", 0), handler) as server,
            ):
                origin = f"http://127.0.0.1:{server.server_port}"
                indexes = f'''
[[tool.uv.index]]
name = "private"
url = "{origin}/private/"
explicit = true
[[tool.uv.index]]
url = "{origin}/default/"
default = true
'''
                if layout == "workspace":
                    (root / "pyproject.toml").write_text(
                        '[tool.uv.workspace]\nmembers = ["function"]\n' + indexes, encoding="utf-8"
                    )
                    indexes = ""
                manifest = source_dir / "pyproject.toml"
                manifest.write_text(
                    f'''
[project]
name = "lambda-demo"
version = "1.0"
requires-python = ">=3.10"
dependencies = ["private-demo==1.0"{local_requirement}]
[tool.uv.sources]
private-demo = {{ index = "private" }}
{local_source}
{indexes}
''',
                    encoding="utf-8",
                )
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    python_version = f"{sys.version_info.major}.{sys.version_info.minor}"
                    lock = workspace_dir / "uv.lock"
                    if include_local_wheel:
                        subprocess.run(["uv", "lock", "--python", python_version], cwd=source_dir, check=True)
                        original_lock = lock.read_bytes()
                    LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                        str(source_dir),
                        self.artifacts_dir,
                        self.scratch_dir,
                        str(manifest),
                        runtime=f"python{python_version}",
                        experimental_flags=self.experimental_flags,
                    )
                    if include_local_wheel:
                        self.assertEqual(lock.read_bytes(), original_lock)
                finally:
                    server.shutdown()
                    worker.join()

            self.assertEqual((pathlib.Path(self.artifacts_dir) / "private_demo.py").read_text(), "VALUE = 1\n")
            if include_local_wheel:
                self.assertEqual((pathlib.Path(self.artifacts_dir) / "local_demo.py").read_text(), "VALUE = 1\n")

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_uses_requirements_txt_file(self):
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_requirements,
            runtime="python3.9",
            experimental_flags=self.experimental_flags,
        )

        expected_files = self.test_data_files.union({"six.py", "six-1.16.0.dist-info"})
        output_files = set(os.listdir(self.artifacts_dir))
        self.assertEqual(expected_files.intersection(output_files), expected_files)

    @parameterized.expand(
        [
            ("python3.11", "x86_64", "x86_64", 17, 28),
            ("python3.11", "arm64", "aarch64", 17, 28),
            ("python3.12", "x86_64", "x86_64", 34, 35),
            ("python3.12", "arm64", "aarch64", 34, 35),
        ]
    )
    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_selects_lambda_compatible_wheel(self, runtime, architecture, wheel_arch, supported, too_new):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            source_dir = root / "function"
            source_dir.mkdir()
            wheelhouse = root / "wheelhouse"
            wheelhouse.mkdir()
            for glibc_minor in (supported, too_new):
                tag = f"py3-none-manylinux_2_{glibc_minor}_{wheel_arch}"
                with zipfile.ZipFile(wheelhouse / f"platform_demo-1.0.0-{tag}.whl", "w") as wheel:
                    wheel.writestr("platform_demo.py", f"GLIBC_MINOR = {glibc_minor}\n")
                    wheel.writestr(
                        "platform_demo-1.0.0.dist-info/METADATA",
                        "Metadata-Version: 2.1\nName: platform-demo\nVersion: 1.0.0\n",
                    )
                    wheel.writestr(
                        "platform_demo-1.0.0.dist-info/WHEEL",
                        f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {tag}\n",
                    )
                    wheel.writestr("platform_demo-1.0.0.dist-info/RECORD", "")
            manifest_path = source_dir / "requirements.txt"
            manifest_path.write_text("platform-demo==1.0.0\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"UV_NO_INDEX": "1", "UV_OFFLINE": "1", "UV_FIND_LINKS": wheelhouse.as_uri()},
            ):
                LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                    str(source_dir),
                    self.artifacts_dir,
                    self.scratch_dir,
                    str(manifest_path),
                    runtime=runtime,
                    architecture=architecture,
                    experimental_flags=self.experimental_flags,
                )

            self.assertEqual(
                (pathlib.Path(self.artifacts_dir) / "platform_demo.py").read_text(encoding="utf-8"),
                f"GLIBC_MINOR = {supported}\n",
            )

    @parameterized.expand([(False,), (True,)])
    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_installs_local_wheel_from_requirements_directory(self, relative_paths):
        # Keep paths on the checkout's drive so relative paths also work on Windows.
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as directory:
            root = pathlib.Path(directory)
            source_dir = root / "function"
            source_dir.mkdir()
            wheel_path = source_dir / "local_demo-1.0.0-py3-none-any.whl"
            module = "VALUE = 'from function directory'\n"
            with zipfile.ZipFile(wheel_path, "w") as wheel:
                wheel.writestr("local_demo.py", module)
                wheel.writestr(
                    "local_demo-1.0.0.dist-info/METADATA",
                    "Metadata-Version: 2.1\nName: local-demo\nVersion: 1.0.0\n",
                )
                wheel.writestr(
                    "local_demo-1.0.0.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
                )
                wheel.writestr("local_demo-1.0.0.dist-info/RECORD", "")
            manifest_path = source_dir / "requirements.txt"
            manifest_path.write_text(f"./{wheel_path.name}\n", encoding="utf-8")
            artifacts_dir = root / "artifacts"
            scratch_dir = root / "scratch"
            paths = [source_dir, artifacts_dir, scratch_dir, manifest_path]
            paths = [os.path.relpath(path) if relative_paths else str(path) for path in paths]
            original_cwd = os.getcwd()

            LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                *paths,
                runtime="python3.13",
                experimental_flags=self.experimental_flags,
            )

            self.assertEqual((artifacts_dir / "local_demo.py").read_text(encoding="utf-8"), module)
            self.assertFalse((source_dir / "artifacts").exists())
            self.assertEqual(os.getcwd(), original_cwd)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_uses_pyproject_toml_file(self):
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_pyproject,
            runtime="python3.9",
            experimental_flags=self.experimental_flags,
        )

        expected_files = self.test_data_files.union({"six.py", "six-1.16.0.dist-info"})
        output_files = set(os.listdir(self.artifacts_dir))
        self.assertEqual(expected_files.intersection(output_files), expected_files)

    @parameterized.expand(
        [
            (cutoff, package_cutoff, changed)
            for cutoff, package_cutoff in (
                ("2024-01-01", None),
                ("30 days", None),
                ("2024-01-01", "2023-01-01"),
                ("2024-01-01", "30 days"),
                ("2024-01-01", "false"),
            )
            for changed in (False, True)
        ]
    )
    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_preserves_existing_lock_options(self, cutoff, package_cutoff, changed_manifest):
        with tempfile.TemporaryDirectory() as source_dir:
            manifest_path = pathlib.Path(source_dir) / "pyproject.toml"
            manifest_path.write_text(
                '[project]\nname = "locked-demo"\nversion = "1.0.0"\nrequires-python = ">=3.13"\ndependencies = []\n'
                f'\n[tool.uv]\nexclude-newer = "{cutoff}"\n',
                encoding="utf-8",
            )
            subprocess.run(
                [
                    shutil.which("uv"),
                    "lock",
                    "--offline",
                    "--python",
                    "3.13",
                    "--resolution",
                    "lowest-direct",
                    "--prerelease",
                    "allow",
                    "--fork-strategy",
                    "fewest",
                ]
                + (["--exclude-newer-package", f"six={package_cutoff}"] if package_cutoff else []),
                cwd=source_dir,
                check=True,
                capture_output=True,
            )
            lock_path = pathlib.Path(source_dir) / "uv.lock"
            lock_contents = lock_path.read_bytes()
            self.assertIn(b"exclude-newer", lock_contents)
            if cutoff == "30 days":
                self.assertIn(b'exclude-newer-span = "P30D"', lock_contents)
            if package_cutoff:
                self.assertIn(b"[options.exclude-newer-package]", lock_contents)
            if changed_manifest:
                dependency_dir = pathlib.Path(source_dir) / "dep"
                dependency_dir.mkdir()
                (dependency_dir / "pyproject.toml").write_text(
                    '[project]\nname = "local-dep"\nversion = "1.0.0"\n', encoding="utf-8"
                )
                manifest_path.write_text(
                    manifest_path.read_text(encoding="utf-8").replace(
                        "dependencies = []", 'dependencies = ["local-dep"]'
                    )
                    + '\n[tool.uv.sources]\nlocal-dep = {path = "dep"}\n',
                    encoding="utf-8",
                )

            def build():
                LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                    source_dir,
                    self.artifacts_dir,
                    self.scratch_dir,
                    str(manifest_path),
                    runtime="python3.13",
                    experimental_flags=self.experimental_flags,
                )

            with patch.dict(os.environ, {"UV_OFFLINE": "1"}):
                if changed_manifest:
                    with self.assertRaisesRegex(WorkflowFailedError, "--locked"):
                        build()
                else:
                    build()

            self.assertEqual(lock_path.read_bytes(), lock_contents)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_honors_package_opt_out_from_cutoff(self):
        with tempfile.TemporaryDirectory() as source_dir:
            manifest_path = pathlib.Path(source_dir) / "pyproject.toml"
            # six 1.17.0 was released in December 2024, well after the global cutoff.
            manifest_path.write_text(
                '[project]\nname = "opt-out-demo"\nversion = "1.0.0"\nrequires-python = ">=3.13"\n'
                'dependencies = ["six"]\n'
                '\n[tool.uv]\nexclude-newer = "2020-01-01"\nexclude-newer-package = { six = false }\n',
                encoding="utf-8",
            )
            subprocess.run(
                [shutil.which("uv"), "lock", "--python", "3.13"], cwd=source_dir, check=True, capture_output=True
            )

            LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                str(manifest_path),
                runtime="python3.13",
                experimental_flags=self.experimental_flags,
            )

            self.assertIn("six-1.17.0.dist-info", os.listdir(self.artifacts_dir))

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_with_dependencies_dir(self):
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_requirements,
            runtime="python3.9",
            dependencies_dir=self.dependencies_dir,
            experimental_flags=self.experimental_flags,
        )

        expected_files = self.test_data_files
        output_files = set(os.listdir(self.artifacts_dir))
        self.assertEqual(expected_files.intersection(output_files), expected_files)

        expected_dependencies = {"six.py", "six-1.16.0.dist-info"}
        dependencies_files = set(os.listdir(self.dependencies_dir))
        self.assertEqual(expected_dependencies.intersection(dependencies_files), expected_dependencies)

        # combine_dependencies defaults to True, so dependencies must also be copied into the artifacts dir.
        self.assertEqual(expected_dependencies.intersection(output_files), expected_dependencies)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_builds_numpy_successfully(self):
        """Test that UV can build numpy (same as PIP workflow test)"""
        builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)

        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_numpy,
            runtime="python3.13",
            experimental_flags=self.experimental_flags,
        )

        # Check that numpy was built successfully
        output_files = set(os.listdir(self.artifacts_dir))
        expected_numpy_files = {"numpy", "numpy-2.1.2.dist-info", "numpy.libs"}

        # Verify numpy files are present
        for expected_file in expected_numpy_files:
            self.assertIn(expected_file, output_files, f"Expected {expected_file} in build output")

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_fails_with_wrapt_python313(self):
        """Test that UV fails with wrapt on Python 3.13 (same as PIP workflow)"""
        builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)

        # Should fail due to Python 3.13 incompatibility
        with self.assertRaises(WorkflowFailedError):
            builder.build(
                self.source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                self.manifest_path_wrapt,
                runtime="python3.13",
                experimental_flags=self.experimental_flags,
            )

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_fails_with_invalid_requirements(self):
        """Test that UV properly handles invalid requirements syntax (same as PIP workflow)"""
        builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)

        # Should fail due to invalid syntax (boto3=1.19.99 instead of boto3==1.19.99)
        with self.assertRaises(WorkflowFailedError) as ctx:
            builder.build(
                self.source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                self.manifest_path_invalid,
                runtime="python3.13",
                experimental_flags=self.experimental_flags,
            )

        # Verify error message mentions the syntax issue
        error_message = str(ctx.exception)
        self.assertIn("no such comparison operator", error_message)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_uses_pyproject_with_lock_file(self):
        """Test that UV uses existing uv.lock file for reproducible builds"""
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_pyproject,
            runtime="python3.9",
            experimental_flags=self.experimental_flags,
        )

        # uv.lock exists in testdata alongside pyproject.toml
        # Verify dependencies were installed from lock file
        expected_files = {"six.py", "six-1.16.0.dist-info"}
        output_files = set(os.listdir(self.artifacts_dir))
        for expected_file in expected_files:
            self.assertIn(expected_file, output_files)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_detects_uv_project_over_requirements_files(self):
        """Without a manifest path, a locked uv project wins over requirements.txt and requirements-dev.txt"""
        with tempfile.TemporaryDirectory() as source_dir:
            for name in ("pyproject.toml", "uv.lock"):
                shutil.copy(os.path.join(self.TEST_DATA_FOLDER, name), source_dir)
            # Either file would fail the build if it were picked instead of pyproject.toml
            for name in ("requirements.txt", "requirements-dev.txt"):
                with open(os.path.join(source_dir, name), "w") as f:
                    f.write("this-package-does-not-exist-lambda-builders==1.0\n")

            LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                os.path.join(source_dir, "no-manifest-given"),
                runtime="python3.12",
                experimental_flags=self.experimental_flags,
            )

        output_files = set(os.listdir(self.artifacts_dir))
        self.assertIn("six.py", output_files)
        self.assertIn("six-1.16.0.dist-info", output_files)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_uses_lock_file_with_require_hashes(self):
        """A project that sets [tool.uv.pip] require-hashes builds from its lock file"""
        source_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, source_dir)
        shutil.copy(os.path.join(self.TEST_DATA_FOLDER, "uv.lock"), source_dir)
        manifest = os.path.join(source_dir, "pyproject.toml")
        with open(self.manifest_path_pyproject) as src, open(manifest, "w") as dst:
            dst.write(src.read() + "\n[tool.uv.pip]\nrequire-hashes = true\n")

        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            manifest,
            runtime="python3.12",
            experimental_flags=self.experimental_flags,
        )

        output_files = set(os.listdir(self.artifacts_dir))
        self.assertIn("six.py", output_files)
        self.assertIn("six-1.16.0.dist-info", output_files)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_builds_with_arm64_architecture(self):
        """Test that UV builds for ARM64 architecture"""
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_numpy,
            runtime="python3.12",
            architecture="arm64",
            experimental_flags=self.experimental_flags,
        )

        # Verify numpy was built for ARM64 by checking WHEEL metadata
        wheel_path = os.path.join(self.artifacts_dir, "numpy-2.1.2.dist-info", "WHEEL")
        self.assertTrue(os.path.exists(wheel_path), "WHEEL metadata file should exist")

        with open(wheel_path) as f:
            wheel_content = f.read()
        self.assertIn("aarch64", wheel_content, "WHEEL should contain aarch64 platform tag")

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_builds_with_x86_64_architecture(self):
        """Test that UV builds for x86_64 architecture (default)"""
        builder = LambdaBuilder(
            language="python",
            dependency_manager="uv",
            application_framework=None,
        )
        builder.build(
            self.source_dir,
            self.artifacts_dir,
            self.scratch_dir,
            self.manifest_path_numpy,
            runtime="python3.12",
            architecture="x86_64",
            experimental_flags=self.experimental_flags,
        )

        # Verify numpy was built for x86_64 by checking WHEEL metadata
        wheel_path = os.path.join(self.artifacts_dir, "numpy-2.1.2.dist-info", "WHEEL")
        self.assertTrue(os.path.exists(wheel_path), "WHEEL metadata file should exist")

        with open(wheel_path) as f:
            wheel_content = f.read()
        self.assertIn("x86_64", wheel_content, "WHEEL should contain x86_64 platform tag")

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_builds_numpy_with_pyproject(self):
        """Test that UV can build numpy using pyproject.toml format"""
        builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)

        # Create a temporary directory with pyproject.toml (UV only recognizes exact name)
        temp_source_dir = tempfile.mkdtemp()
        try:
            # Copy main.py to temp directory
            shutil.copy(os.path.join(self.TEST_DATA_FOLDER, "main.py"), temp_source_dir)
            shutil.copy(os.path.join(self.TEST_DATA_FOLDER, "__init__.py"), temp_source_dir)

            # Copy pyproject-numpy.toml as pyproject.toml
            shutil.copy(
                os.path.join(self.TEST_DATA_FOLDER, "pyproject-numpy.toml"),
                os.path.join(temp_source_dir, "pyproject.toml"),
            )

            pyproject_path = os.path.join(temp_source_dir, "pyproject.toml")

            builder.build(
                temp_source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                pyproject_path,
                runtime="python3.13",
                experimental_flags=self.experimental_flags,
            )

            # Check that numpy was built successfully
            output_files = set(os.listdir(self.artifacts_dir))
            expected_numpy_files = {"numpy", "numpy-2.1.2.dist-info", "numpy.libs"}

            # Verify numpy files are present
            for expected_file in expected_numpy_files:
                self.assertIn(expected_file, output_files, f"Expected {expected_file} in build output")

        finally:
            shutil.rmtree(temp_source_dir)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_builds_with_dependencies_within_workspace(self):
        with tempfile.TemporaryDirectory() as workspace_dir:
            shutil.copytree(os.path.join(self.TEST_DATA_FOLDER, "workspace"), workspace_dir, dirs_exist_ok=True)
            os.unlink(os.path.join(workspace_dir, "uv.lock"))
            source_dir = os.path.join(workspace_dir, "app")
            # Both UV commands must resolve relative scratch paths against the builder's cwd
            try:
                scratch_dir = os.path.relpath(self.scratch_dir)
            except ValueError:
                # Windows cannot express relative paths across different drives
                scratch_dir = self.scratch_dir
            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            builder.build(
                source_dir,
                self.artifacts_dir,
                scratch_dir,
                os.path.join(source_dir, "pyproject.toml"),
                runtime=f"python{sys.version_info.major}.{sys.version_info.minor}",
                experimental_flags=self.experimental_flags,
            )

            self.assertTrue(os.path.isfile(os.path.join(workspace_dir, "uv.lock")))
            self.assertTrue(os.path.isfile(os.path.join(self.scratch_dir, "lock_requirements.txt")))
            self.assertFalse(os.path.exists(os.path.join(self.scratch_dir, "uv-cache")))
            self.assertFalse(os.path.exists(os.path.join(source_dir, "uv.lock")))
            for filename in ("__init__.py", "py.typed"):
                installed = pathlib.Path(self.artifacts_dir, "workspace_lib", filename)
                original = pathlib.Path(workspace_dir, "lib", "src", "workspace_lib", filename)
                self.assertEqual(installed.read_bytes(), original.read_bytes())
            self.assertTrue(os.path.isdir(os.path.join(self.artifacts_dir, "workspace_lib-0.1.0.dist-info")))
            self.assertEqual(list(pathlib.Path(self.artifacts_dir).rglob("*.pth")), [])

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_reuses_existing_workspace_lock(self):
        with tempfile.TemporaryDirectory() as workspace_dir:
            shutil.copytree(os.path.join(self.TEST_DATA_FOLDER, "workspace"), workspace_dir, dirs_exist_ok=True)
            source_dir = os.path.join(workspace_dir, "app")
            lock_path = pathlib.Path(workspace_dir, "uv.lock")
            self.assertTrue(lock_path.is_file())
            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            with patch.object(
                PythonUvDependencyBuilder, "_build_from_pyproject", side_effect=AssertionError("Must reuse root lock")
            ):
                builder.build(
                    source_dir,
                    self.artifacts_dir,
                    self.scratch_dir,
                    os.path.join(source_dir, "pyproject.toml"),
                    runtime=f"python{sys.version_info.major}.{sys.version_info.minor}",
                    experimental_flags=self.experimental_flags,
                )
            # uv export may update lock serialization; only the builder's reuse path matters here.
            self.assertTrue(lock_path.is_file())
            self.assertFalse(os.path.exists(os.path.join(source_dir, "uv.lock")))
            self.assertTrue(pathlib.Path(self.artifacts_dir, "workspace_lib", "__init__.py").is_file())
            self.assertEqual(list(pathlib.Path(self.artifacts_dir).glob("workspace_app-*.dist-info")), [])
            self.assertEqual(list(pathlib.Path(self.artifacts_dir).rglob("*.pth")), [])

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_applies_build_options(self):
        with tempfile.TemporaryDirectory() as source_dir:
            pathlib.Path(source_dir, "pyproject.toml").write_text(
                '[project]\nname = "optsapp"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n'
                'dependencies = ["six==1.16.0"]\n\n'
                '[project.optional-dependencies]\ndns = ["idna==3.10"]\n\n'
                '[dependency-groups]\nlambda = ["toml==0.10.2"]\nother = ["pyasn1==0.6.1"]\n\n'
                '[build-system]\nrequires = ["uv_build>=0.8,<1"]\nbuild-backend = "uv_build"\n'
            )
            package_dir = pathlib.Path(source_dir, "src", "optsapp")
            package_dir.mkdir(parents=True)
            package_dir.joinpath("__init__.py").write_text("VALUE = 1\n")

            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            builder.build(
                source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                os.path.join(source_dir, "pyproject.toml"),
                runtime=f"python{sys.version_info.major}.{sys.version_info.minor}",
                experimental_flags=self.experimental_flags,
                options={"uv_groups": ["lambda"], "uv_extras": ["dns"]},
            )

        artifacts = pathlib.Path(self.artifacts_dir)
        self.assertTrue(artifacts.joinpath("six.py").is_file())
        self.assertTrue(artifacts.joinpath("toml", "__init__.py").is_file())
        self.assertTrue(artifacts.joinpath("idna", "__init__.py").is_file())
        self.assertEqual(list(artifacts.glob("pyasn1*")), [])
        # Only dependencies are exported; the project itself is not installed
        self.assertEqual(list(artifacts.glob("optsapp-*.dist-info")), [])
        self.assertEqual(list(artifacts.rglob("*.pth")), [])

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_prunes_runtime_provided_packages(self):
        with tempfile.TemporaryDirectory() as source_dir:
            pathlib.Path(source_dir, "pyproject.toml").write_text(
                '[project]\nname = "pruneapp"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n'
                'dependencies = ["boto3==1.35.0", "requests==2.32.3"]\n'
            )
            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            build_args = (source_dir, self.artifacts_dir, self.scratch_dir, os.path.join(source_dir, "pyproject.toml"))
            runtime = f"python{sys.version_info.major}.{sys.version_info.minor}"

            builder.build(
                *build_args,
                runtime=runtime,
                experimental_flags=self.experimental_flags,
                options={"uv_prune": ["boto3"]},
            )

            artifacts = pathlib.Path(self.artifacts_dir)
            for pruned in ("boto3", "botocore", "s3transfer", "jmespath"):
                self.assertEqual(list(artifacts.glob(f"{pruned}*")), [], pruned)
            # urllib3 stays because requests also needs it
            self.assertTrue(artifacts.joinpath("requests", "__init__.py").is_file())
            self.assertTrue(artifacts.joinpath("urllib3", "__init__.py").is_file())

            with self.assertRaises(WorkflowFailedError) as ctx:
                builder.build(
                    *build_args,
                    runtime=runtime,
                    experimental_flags=self.experimental_flags,
                    options={"uv_prune": ["not-a-locked-package"]},
                )
            self.assertIn("uv_prune names packages not in", str(ctx.exception))

            # uv would export nothing and the build would pass with no dependencies
            with self.assertRaises(WorkflowFailedError) as ctx:
                builder.build(
                    *build_args,
                    runtime=runtime,
                    experimental_flags=self.experimental_flags,
                    options={"uv_prune": ["PruneApp"]},
                )
            self.assertIn("uv_prune cannot name the project being built (pruneapp)", str(ctx.exception))

    @skipIf(which("uv") is None, "uv not available")
    @patch.dict(os.environ, {"UV_COMPILE_BYTECODE": "1"})
    def test_workflow_honors_uv_compile_bytecode_env_without_option(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as disabled_dir:
            requirements = os.path.join(source_dir, "requirements.txt")
            pathlib.Path(requirements).write_text("six==1.16.0\n")
            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            runtime = f"python{sys.version_info.major}.{sys.version_info.minor}"

            builder.build(
                source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                requirements,
                runtime=runtime,
                experimental_flags=self.experimental_flags,
            )
            # Named for the target interpreter, e.g. six.cpython-312.pyc
            tag = f"cpython-{sys.version_info.major}{sys.version_info.minor}"
            pyc_files = list(pathlib.Path(self.artifacts_dir, "__pycache__").glob("six.*.pyc"))
            self.assertEqual([pyc.name for pyc in pyc_files], [f"six.{tag}.pyc"])
            # PEP 552 flags word: 1 = hash-based, unchecked
            self.assertEqual(int.from_bytes(pyc_files[0].read_bytes()[4:8], "little"), 1)

            # An explicit uv_compile_bytecode: false wins over the environment
            builder.build(
                source_dir,
                disabled_dir,
                self.scratch_dir,
                requirements,
                runtime=runtime,
                experimental_flags=self.experimental_flags,
                options={"uv_compile_bytecode": False},
            )
            self.assertTrue(pathlib.Path(disabled_dir, "six.py").is_file())
            self.assertEqual(list(pathlib.Path(disabled_dir).rglob("__pycache__")), [])

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_compiles_unchecked_hash_bytecode_when_enabled(self):
        with (
            patch.dict(os.environ),
            tempfile.TemporaryDirectory() as source_dir,
            tempfile.TemporaryDirectory() as compiled_dir,
        ):
            os.environ.pop("UV_COMPILE_BYTECODE", None)
            requirements = os.path.join(source_dir, "requirements.txt")
            pathlib.Path(requirements).write_text("six==1.16.0\n")
            pathlib.Path(source_dir, "app.py").write_text("import six\n")
            pathlib.Path(source_dir, "pkg").mkdir()
            pathlib.Path(source_dir, "pkg", "mod.py").write_text("VALUE = 1\n")
            builder = LambdaBuilder(language="python", dependency_manager="uv", application_framework=None)
            runtime = f"python{sys.version_info.major}.{sys.version_info.minor}"

            builder.build(
                source_dir,
                self.artifacts_dir,
                self.scratch_dir,
                requirements,
                runtime=runtime,
                experimental_flags=self.experimental_flags,
            )
            self.assertTrue(pathlib.Path(self.artifacts_dir, "six.py").is_file())
            self.assertEqual(list(pathlib.Path(self.artifacts_dir).rglob("__pycache__")), [])

            builder.build(
                source_dir,
                compiled_dir,
                self.scratch_dir,
                requirements,
                runtime=runtime,
                experimental_flags=self.experimental_flags,
                options={"uv_compile_bytecode": True},
            )
            # The dependency, and the function's own source (top level and in a package)
            for pycache, module in (("__pycache__", "six"), ("__pycache__", "app"), ("pkg/__pycache__", "mod")):
                pyc_files = list(pathlib.Path(compiled_dir, pycache).glob(f"{module}.*.pyc"))
                self.assertEqual(len(pyc_files), 1, module)
                # PEP 552 flags word: 1 = hash-based, unchecked
                self.assertEqual(int.from_bytes(pyc_files[0].read_bytes()[4:8], "little"), 1, module)

    @skipIf(which("uv") is None, "uv not available")
    def test_workflow_shows_uv_warnings(self):
        with tempfile.TemporaryDirectory() as source_dir:
            # uv warns about an unknown [tool.uv] key; the build must show that warning
            pathlib.Path(source_dir, "pyproject.toml").write_text(
                '[project]\nname = "warnapp"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n'
                'dependencies = ["six==1.16.0"]\n\n[tool.uv]\nbogus-key = true\n'
            )
            with self.assertLogs("aws_lambda_builders.workflows.python_uv.packager", level="WARNING") as logs:
                LambdaBuilder(language="python", dependency_manager="uv", application_framework=None).build(
                    source_dir,
                    self.artifacts_dir,
                    self.scratch_dir,
                    os.path.join(source_dir, "pyproject.toml"),
                    runtime=f"python{sys.version_info.major}.{sys.version_info.minor}",
                    experimental_flags=self.experimental_flags,
                )

        warnings = [record.getMessage() for record in logs.records if "bogus-key" in record.getMessage()]
        # uv repeats it on lock, export and install; the build shows it once. The wording is uv's and changes
        # between uv releases, so only the prefix the packager adds is checked.
        self.assertEqual(len(warnings), 1, warnings)
        self.assertTrue(warnings[0].startswith("uv warning: "), warnings[0])
        self.assertIn("six.py", os.listdir(self.artifacts_dir))
