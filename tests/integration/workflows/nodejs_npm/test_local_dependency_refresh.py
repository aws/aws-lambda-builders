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
