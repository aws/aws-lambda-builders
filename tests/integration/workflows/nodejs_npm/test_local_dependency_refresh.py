import json
import tempfile
from pathlib import Path
from unittest import TestCase

from parameterized import parameterized

from aws_lambda_builders.builder import LambdaBuilder
from aws_lambda_builders.supported_runtimes import NODEJS_RUNTIMES
from aws_lambda_builders.workflows.nodejs_npm.npm import SubprocessNpm
from aws_lambda_builders.workflows.nodejs_npm.utils import (
    EXPERIMENTAL_FLAG_NODEJS_MONOREPO,
    OSUtils,
)


class TestLocalDependencyRefresh(TestCase):

    def _assert_dependency_layout(self, installed_package, dependency):
        if installed_package.is_symlink():
            self.assertEqual(installed_package.resolve(), dependency.resolve())
        else:
            self.assertNotEqual(installed_package.resolve(), dependency.resolve())

    def _assert_before_rebuild(self, installed, artifact, original, updated):
        # Linked dependencies reflect source edits immediately.
        expected = updated if installed.parent.is_symlink() else original
        self.assertEqual(installed.read_text(encoding="utf-8"), expected)

        # In-source artifacts may link to the installed dependency.
        # Independent copies must still contain the original content.
        artifact_expected = expected if artifact.samefile(installed) else original
        self.assertEqual(artifact.read_text(encoding="utf-8"), artifact_expected)

    @parameterized.expand(
        [
            (
                f"{runtime}_{path_type}_{workflow}",
                runtime,
                spec,
                workflow == "install",
            )
            for runtime in NODEJS_RUNTIMES
            for path_type, spec in [
                ("file", "file:../local-dependency"),
                ("bare", "../local-dependency"),
            ]
            for workflow in ["update", "install"]
        ]
    )
    def test_build_in_source_refreshes_local_dependency(self, _name, runtime, spec, use_lockfile):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_dir = root / "function"
            local_dep = root / "local-dependency"
            artifacts_dir = root / "artifacts"
            scratch_dir = root / "scratch"

            for directory in (
                source_dir,
                local_dep,
                artifacts_dir,
                scratch_dir,
            ):
                directory.mkdir()

            (local_dep / "package.json").write_text(
                json.dumps(
                    {
                        "name": "local-dependency",
                        "version": "1.0.0",
                        "main": "index.js",
                    }
                ),
                encoding="utf-8",
            )

            dependency_source = local_dep / "index.js"

            original = "module.exports = 'original';\\n"
            updated = "module.exports = 'updated';\\n"

            dependency_source.write_text(original, encoding="utf-8")

            manifest = source_dir / "package.json"
            manifest.write_text(
                json.dumps(
                    {
                        "name": "test-function",
                        "version": "1.0.0",
                        "dependencies": {"local-dependency": spec},
                    }
                ),
                encoding="utf-8",
            )

            flags = []
            lockfile = source_dir / "package-lock.json"
            original_lockfile = None

            if use_lockfile:
                SubprocessNpm(OSUtils()).run(
                    [
                        "install",
                        "--package-lock-only",
                        "--install-links",
                        "--no-audit",
                        "--no-fund",
                    ],
                    cwd=str(source_dir),
                )

                original_lockfile = lockfile.read_bytes()
                flags = [EXPERIMENTAL_FLAG_NODEJS_MONOREPO]

            builder = LambdaBuilder(
                language="nodejs",
                dependency_manager="npm",
                application_framework=None,
            )

            def build():
                builder.build(
                    str(source_dir),
                    str(artifacts_dir),
                    str(scratch_dir),
                    str(manifest),
                    runtime=runtime,
                    build_in_source=True,
                    experimental_flags=flags,
                )

            build()

            installed = source_dir / "node_modules" / "local-dependency" / "index.js"

            artifact = artifacts_dir / "node_modules" / "local-dependency" / "index.js"

            self.assertEqual(installed.read_text(encoding="utf-8"), original)
            self.assertEqual(artifact.read_text(encoding="utf-8"), original)

            dependency_source.write_text(updated, encoding="utf-8")

            build()

            self.assertEqual(dependency_source.read_text(encoding="utf-8"), updated)
            self.assertEqual(installed.read_text(encoding="utf-8"), updated)
            self.assertEqual(artifact.read_text(encoding="utf-8"), updated)

            if use_lockfile:
                self.assertEqual(lockfile.read_bytes(), original_lockfile)

    @parameterized.expand(
        [
            (f"{runtime}_{path_type}_{mode}_{lock}", runtime, spec, mode == "shared", lock == "locked")
            for runtime in NODEJS_RUNTIMES
            for path_type, spec in [("file", "file:../shared"), ("bare", "../shared")]
            for mode in ["individual", "shared"]
            for lock in ["locked", "unlocked"]
        ]
    )
    def test_workspace_refreshes_hoisted_local_dependency(self, _name, runtime, spec, shared, locked):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            member = root / "function"
            dependency = root / "shared"
            artifacts = root / "artifacts"
            scratch = root / "scratch"
            for directory in (member, dependency, artifacts, scratch):
                directory.mkdir()
            (root / "package.json").write_text(
                json.dumps({"name": "workspace-root", "version": "1.0.0", "private": True, "workspaces": ["function"]}),
                encoding="utf-8",
            )
            (member / "package.json").write_text(
                json.dumps({"name": "test-function", "version": "1.0.0", "dependencies": {"local-shared": spec}}),
                encoding="utf-8",
            )
            (dependency / "package.json").write_text(
                json.dumps({"name": "local-shared", "version": "1.0.0", "main": "index.js"}), encoding="utf-8"
            )
            source = dependency / "index.js"
            original = "module.exports = 'original';\n"
            updated = "module.exports = 'updated';\n"
            source.write_text(original, encoding="utf-8")
            command = ["install", "--install-links", "--no-audit", "--no-fund"]
            if not locked:
                command.append("--no-package-lock")
            SubprocessNpm(OSUtils()).run(command, cwd=str(root))
            lockfile = root / "package-lock.json"
            original_lockfile = lockfile.read_bytes() if locked else None
            flags = [EXPERIMENTAL_FLAG_NODEJS_MONOREPO]

            def build():
                builder = LambdaBuilder(language="nodejs", dependency_manager="npm", application_framework=None)
                if shared:
                    builder.prepare_shared_project(str(root), experimental_flags=flags)
                builder.build(
                    str(member),
                    str(artifacts),
                    str(scratch),
                    str(member / "package.json"),
                    runtime=runtime,
                    build_in_source=True,
                    download_dependencies=not shared,
                    experimental_flags=flags,
                )

            build()
            installed = root / "node_modules" / "local-shared" / "index.js"
            artifact = artifacts / "node_modules" / "local-shared" / "index.js"
            installed_package = installed.parent

            self._assert_dependency_layout(installed_package, dependency)
            self.assertFalse((member / "node_modules" / "local-shared").exists())
            self.assertEqual(installed.read_text(encoding="utf-8"), original)
            self.assertEqual(artifact.read_text(encoding="utf-8"), original)
            source.write_text(updated, encoding="utf-8")

            self._assert_before_rebuild(installed, artifact, original, updated)

            build()

            self._assert_dependency_layout(installed_package, dependency)

            self.assertEqual(installed.read_text(encoding="utf-8"), updated)
            self.assertEqual(artifact.read_text(encoding="utf-8"), updated)
            self.assertEqual(source.read_text(encoding="utf-8"), updated)
            if locked:
                self.assertEqual(lockfile.read_bytes(), original_lockfile)
            else:
                self.assertFalse(lockfile.exists())
