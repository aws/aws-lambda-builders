import json
from unittest.mock import Mock

import pytest

from aws_lambda_builders.workflows.nodejs_npm.actions import (
    NodejsNpmUpdateAction,
)


def make_package(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "package.json").write_text(
        '{"name": "example", "version": "1.0.0"}',
        encoding="utf-8",
    )
    (path / "index.js").write_text(
        "module.exports = 'example';",
        encoding="utf-8",
    )
    return path


def make_action(project, manifest, omit_dev=True):
    (project / "package.json").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )
    npm = Mock()
    action = NodejsNpmUpdateAction(
        str(project),
        subprocess_npm=npm,
        omit_dev=omit_dev,
    )
    return action, npm


@pytest.mark.parametrize(
    "section,name,omit_dev,removed",
    [
        ("dependencies", "local-dependency", True, True),
        ("dependencies", "@example/local", True, True),
        ("optionalDependencies", "local-dependency", True, True),
        ("devDependencies", "local-dependency", True, False),
        ("devDependencies", "local-dependency", False, True),
    ],
)
def test_refresh_dependency_types(tmp_path, section, name, omit_dev, removed):
    project = tmp_path / "project"
    project.mkdir()

    local = make_package(tmp_path / "local")
    installed = make_package(project / "node_modules" / name)
    unrelated = make_package(project / "node_modules" / "unrelated")

    action, npm = make_action(
        project,
        {section: {name: "file:../local"}},
        omit_dev=omit_dev,
    )

    def verify_before_update(*args, **kwargs):
        assert installed.exists() != removed
        assert local.exists()
        assert unrelated.exists()

    npm.run.side_effect = verify_before_update

    action.execute()

    npm.run.assert_called_once()


def test_preserves_registry_and_tarball_dependencies(tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    registry = make_package(project / "node_modules" / "registry")
    archive = make_package(project / "node_modules" / "archive")

    (tmp_path / "archive.tgz").write_bytes(b"archive")

    action, npm = make_action(
        project,
        {
            "dependencies": {
                "registry": "^1.0.0",
                "archive": "file:../archive.tgz",
            }
        },
    )

    action.execute()

    assert registry.exists()
    assert archive.exists()
    npm.run.assert_called_once()


def test_preserves_symlinked_dependency(tmp_path):
    project = tmp_path / "project"
    modules = project / "node_modules"
    modules.mkdir(parents=True)

    local = make_package(tmp_path / "local")
    installed = modules / "local-dependency"

    try:
        installed.symlink_to(local, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")

    action, npm = make_action(
        project,
        {"dependencies": {"local-dependency": "file:../local"}},
    )

    action.execute()

    assert installed.is_symlink()
    assert (local / "index.js").exists()
    npm.run.assert_called_once()


def test_preserves_symlinked_node_modules(tmp_path):
    project = tmp_path / "project"
    project.mkdir()

    external = tmp_path / "external"
    external.mkdir()

    installed = make_package(external / "local-dependency")
    make_package(tmp_path / "local")

    try:
        (project / "node_modules").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")

    action, npm = make_action(
        project,
        {"dependencies": {"local-dependency": "file:../local"}},
    )

    action.execute()

    assert installed.exists()
    npm.run.assert_called_once()


def test_rejects_path_traversal(tmp_path):
    project = tmp_path / "project"
    (project / "node_modules").mkdir(parents=True)

    protected = make_package(project / "protected")
    make_package(tmp_path / "local")

    action, npm = make_action(
        project,
        {"dependencies": {"../protected": "file:../local"}},
    )

    action.execute()

    assert (protected / "index.js").exists()
    npm.run.assert_called_once()


def test_preserves_original_source(tmp_path):
    project = tmp_path / "project"

    installed = make_package(project / "node_modules" / "local-dependency")

    action, npm = make_action(
        project,
        {"dependencies": {"local-dependency": "file:node_modules/local-dependency"}},
    )

    action.execute()

    assert (installed / "index.js").exists()
    npm.run.assert_called_once()


@pytest.mark.parametrize("manifest", [None, "{invalid json"])
def test_invalid_or_missing_manifest(tmp_path, manifest):
    if manifest is not None:
        (tmp_path / "package.json").write_text(manifest, encoding="utf-8")

    npm = Mock()

    action = NodejsNpmUpdateAction(
        str(tmp_path),
        subprocess_npm=npm,
    )

    action.execute()

    npm.run.assert_called_once()


@pytest.mark.parametrize("section", ["dependencies", "devDependencies"])
def test_preserves_other_dependency_source(tmp_path, section):
    project = tmp_path / "project"
    installed = make_package(project / "node_modules" / "local-dependency")
    nested_source = make_package(installed / "nested-source")
    make_package(tmp_path / "local")

    manifest = {
        "dependencies": {
            "local-dependency": "file:../local",
        }
    }

    manifest.setdefault(section, {})["other"] = "file:node_modules/local-dependency/nested-source"

    action, npm = make_action(project, manifest)

    action.execute()

    assert installed.exists()
    assert nested_source.exists()
    npm.run.assert_called_once()
