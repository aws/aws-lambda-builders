import json

from aws_lambda_builders.builder import LambdaBuilder


def test_build_in_source_refreshes_local_dependency(tmp_path):
    source_dir = tmp_path / "function"
    local_dep = tmp_path / "local-dependency"
    artifacts_dir = tmp_path / "artifacts"
    scratch_dir = tmp_path / "scratch"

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
    dependency_source.write_text(
        "module.exports = 'original';\n",
        encoding="utf-8",
    )

    manifest = source_dir / "package.json"
    manifest.write_text(
        json.dumps(
            {
                "name": "test-function",
                "version": "1.0.0",
                "dependencies": {"local-dependency": "file:../local-dependency"},
            }
        ),
        encoding="utf-8",
    )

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
            runtime="nodejs20.x",
            build_in_source=True,
        )

    build()

    installed = artifacts_dir / "node_modules" / "local-dependency" / "index.js"

    assert installed.read_text() == "module.exports = 'original';\n"

    dependency_source.write_text(
        "module.exports = 'updated';\n",
        encoding="utf-8",
    )

    build()

    assert installed.read_text() == "module.exports = 'updated';\n"
