import json
from unittest.mock import Mock

import pytest

from aws_lambda_builders.workflows.nodejs_npm.actions import (
    NodejsNpmInstallAction,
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
@pytest.mark.parametrize("spec", ["file:../local", "../local"])
def test_refresh_dependency_types(tmp_path, section, name, omit_dev, removed, spec):
    project = tmp_path / "project"
    project.mkdir()

    local = make_package(tmp_path / "local")
    installed = make_package(project / "node_modules" / name)
    unrelated = make_package(project / "node_modules" / "unrelated")

    action, npm = make_action(
        project,
        {section: {name: spec}},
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
@pytest.mark.parametrize("prefix", ["file:", "./"])
def test_preserves_other_dependency_source(tmp_path, section, prefix):
    project = tmp_path / "project"
    installed = make_package(project / "node_modules" / "local-dependency")
    nested_source = make_package(installed / "nested-source")
    make_package(tmp_path / "local")

    manifest = {
        "dependencies": {
            "local-dependency": "file:../local",
        }
    }

    manifest.setdefault(section, {})["other"] = prefix + "node_modules/local-dependency/nested-source"

    action, npm = make_action(project, manifest)

    action.execute()

    assert installed.exists()
    assert nested_source.exists()
    npm.run.assert_called_once()


@pytest.mark.parametrize(
    "path_type",
    ["relative", "absolute", "home", "file-home"],
)
def test_refresh_additional_local_paths(tmp_path, monkeypatch, path_type):
    project = tmp_path / "project"
    project.mkdir()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    if path_type == "relative":
        local = make_package(project / "local")
        spec = "./local"
    else:
        local = make_package(tmp_path / "local")
        if path_type == "absolute":
            spec = str(local)
        elif path_type == "home":
            spec = "~/local"
        else:
            spec = "file:~/local"

    installed = make_package(project / "node_modules" / "local-dependency")

    action, npm = make_action(
        project,
        {"dependencies": {"local-dependency": spec}},
    )

    action.execute()

    assert not installed.exists()
    assert (local / "index.js").exists()
    npm.run.assert_called_once()


@pytest.mark.parametrize("spec", ["file:../local\x00", "../local\x00"])
def test_rejects_null_characters(tmp_path, spec):
    project = tmp_path / "project"
    installed = make_package(project / "node_modules" / "local-dependency")
    make_package(tmp_path / "local")

    action, npm = make_action(
        project,
        {"dependencies": {"local-dependency": spec}},
    )

    action.execute()

    assert installed.exists()
    npm.run.assert_called_once()


@pytest.mark.parametrize("install_links", [True, False])
def test_install_refreshes_only_when_install_links_enabled(tmp_path, install_links):
    project = tmp_path / "project"
    local = make_package(tmp_path / "local")
    installed = make_package(project / "node_modules" / "local-dependency")

    (project / "package.json").write_text(
        json.dumps({"dependencies": {"local-dependency": "../local"}}),
        encoding="utf-8",
    )

    npm = Mock()
    action = NodejsNpmInstallAction(
        str(project),
        subprocess_npm=npm,
        install_links=install_links,
    )

    def verify_before_install(*args, **kwargs):
        assert installed.exists() != install_links
        assert local.exists()

    npm.run.side_effect = verify_before_install
    action.execute()
    npm.run.assert_called_once()


def test_preserves_sources_from_overridden_declarations(tmp_path):
    project = tmp_path / "project"
    installed = make_package(project / "node_modules" / "local-dependency")
    nested_source = make_package(installed / "nested-source")
    make_package(tmp_path / "local")

    action, npm = make_action(
        project,
        {
            "dependencies": {
                "local-dependency": "../local",
                "other": "1.0.0",
            },
            "devDependencies": {
                "other": "./node_modules/local-dependency/nested-source",
            },
        },
    )

    action.execute()

    assert installed.exists()
    assert nested_source.exists()
    npm.run.assert_called_once()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("recorded_source", ["file:shared", "file:other", "https://example.invalid/pkg.tgz"])
def test_workspace_refresh_requires_matching_installed_source(tmp_path, shared, recorded_source):
    root = tmp_path.resolve()
    member = make_package(root / "function")
    (member / "package.json").write_text(
        json.dumps({"name": "function", "dependencies": {"local": "file:../shared"}}), encoding="utf-8"
    )
    (root / "package.json").write_text(json.dumps({"workspaces": ["function"]}), encoding="utf-8")
    source = make_package(root / "shared")
    installed = make_package(root / "node_modules" / "local")
    unrelated = make_package(root / "node_modules" / "unrelated")
    try:
        (root / "node_modules" / "function").symlink_to(member, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    (root / "node_modules" / ".package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/function": {"link": True, "resolved": "function"},
                    "node_modules/local": {"resolved": recorded_source},
                },
            }
        ),
        encoding="utf-8",
    )

    npm = Mock()
    npm.resolve_project_root.return_value = str(root)

    def run(command, **kwargs):
        if command[0] == "pkg":
            return json.dumps({"function": "function"})
        assert installed.exists() == (recorded_source != "file:shared")
        assert source.exists()
        assert unrelated.exists()

    npm.run.side_effect = run
    action = NodejsNpmInstallAction(str(root if shared else member), npm, install_links=True, omit_dev=not shared)
    action.execute()
    expected_npm_calls = 2
    assert npm.run.call_count == expected_npm_calls


def test_workspace_refresh_preserves_another_members_local_source(tmp_path):
    root = tmp_path.resolve()
    member = make_package(root / "function")
    sibling = make_package(root / "sibling")
    source = make_package(root / "shared")
    installed = make_package(root / "node_modules" / "local")
    protected = make_package(installed / "nested-source")
    (root / "package.json").write_text(json.dumps({"workspaces": ["function", "sibling"]}), encoding="utf-8")
    (member / "package.json").write_text(
        json.dumps({"name": "function", "dependencies": {"local": "../shared"}}), encoding="utf-8"
    )
    (sibling / "package.json").write_text(
        json.dumps({"name": "sibling", "devDependencies": {"protected": "../node_modules/local/nested-source"}}),
        encoding="utf-8",
    )
    try:
        for directory in (member, sibling):
            (root / "node_modules" / directory.name).symlink_to(directory, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    (root / "node_modules" / ".package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/function": {"link": True, "resolved": "function"},
                    "node_modules/sibling": {"link": True, "resolved": "sibling"},
                    "node_modules/local": {"resolved": "file:shared"},
                },
            }
        ),
        encoding="utf-8",
    )
    npm = Mock()
    npm.resolve_project_root.return_value = str(root)
    npm.run.return_value = json.dumps({"function": "function", "sibling": "sibling"})
    NodejsNpmUpdateAction(str(member), npm).execute()
    assert installed.exists()
    assert protected.exists()
    assert source.exists()
