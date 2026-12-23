"""
Action to resolve NodeJS dependencies using NPM
"""

import json
import logging
import os
import re
import shutil
from typing import Optional

from aws_lambda_builders import utils
from aws_lambda_builders.actions import ActionFailedError, BaseAction, Purpose
from aws_lambda_builders.utils import extract_tarfile
from aws_lambda_builders.workflows.nodejs_npm.lockfile_closure import dev_packages, production_closure
from aws_lambda_builders.workflows.nodejs_npm.npm import NpmExecutionError, SubprocessNpm

LOG = logging.getLogger(__name__)

# `pkg` or `@scope/pkg` and nothing else, so no traversal, absolute path or drive letter gets through.
NODE_MODULES_PACKAGE_NAME = re.compile(r"^(?:@[^/\\:]+/)?[^.@/\\:][^/\\:]*$")


class NodejsNpmPackAction(BaseAction):
    """
    A Lambda Builder Action that packages a Node.js package using NPM to extract the source and remove test resources
    """

    NAME = "NpmPack"
    DESCRIPTION = "Packaging source using NPM"
    PURPOSE = Purpose.COPY_SOURCE

    def __init__(self, artifacts_dir, scratch_dir, manifest_path, osutils, subprocess_npm):
        """
        :type artifacts_dir: str
        :param artifacts_dir: an existing (writable) directory where to store the output.
            Note that the actual result will be in the 'package' subdirectory here.

        :type scratch_dir: str
        :param scratch_dir: an existing (writable) directory for temporary files

        :type manifest_path: str
        :param manifest_path: path to package.json of an NPM project with the source to pack

        :type osutils: aws_lambda_builders.workflows.nodejs_npm.utils.OSUtils
        :param osutils: An instance of OS Utilities for file manipulation

        :type subprocess_npm: aws_lambda_builders.workflows.nodejs_npm.npm.SubprocessNpm
        :param subprocess_npm: An instance of the NPM process wrapper
        """
        super(NodejsNpmPackAction, self).__init__()
        self.artifacts_dir = artifacts_dir
        self.manifest_path = manifest_path
        self.scratch_dir = scratch_dir
        self.osutils = osutils
        self.subprocess_npm = subprocess_npm

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when NPM packaging fails
        """
        try:
            package_path = "file:{}".format(self.osutils.abspath(self.osutils.dirname(self.manifest_path)))

            LOG.debug("NODEJS packaging %s to %s", package_path, self.scratch_dir)

            tarfile_name = self.subprocess_npm.run(["pack", "-q", package_path], cwd=self.scratch_dir).splitlines()[-1]

            LOG.debug("NODEJS packed to %s", tarfile_name)

            tarfile_path = self.osutils.joinpath(self.scratch_dir, tarfile_name)

            LOG.debug("NODEJS extracting to %s", self.artifacts_dir)

            extract_tarfile(tarfile_path, self.artifacts_dir)

        except NpmExecutionError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmInstallOrUpdateBaseAction(BaseAction):
    """
    A base Lambda Builder Action that is used for installs or updating NPM project dependencies
    """

    PURPOSE = Purpose.RESOLVE_DEPENDENCIES

    def __init__(self, install_dir: str, subprocess_npm: SubprocessNpm, omit_dev: bool = True):
        """
        Parameters
        ----------
        install_dir : str
            Dependencies will be installed in this directory.
        subprocess_npm : SubprocessNpm
            An instance of the NPM process wrapper
        omit_dev : bool
            Passes --omit=dev if True, by default True. False is for installing a whole workspace root,
            whose own dev dependencies (build tools like esbuild) must survive the install; the artifacts
            leave them out at the link step instead.
        """

        super().__init__()
        self.install_dir = install_dir
        self.subprocess_npm = subprocess_npm
        self.omit_dev = omit_dev

    @staticmethod
    def _read_manifest(directory):
        try:
            with open(os.path.join(directory, "package.json"), encoding="utf-8-sig") as manifest_file:
                manifest = json.load(manifest_file)
        except (OSError, ValueError):
            # Let npm handle missing or invalid manifests.
            return None
        return manifest if isinstance(manifest, dict) else None

    def _read_local_dependencies(self, manifest):
        """Derive active and protected dependencies from one parsed manifest."""
        if manifest is None:
            return {}, []

        dependencies = {}
        protected_specs = []

        for section in ("devDependencies", "dependencies", "optionalDependencies"):
            entries = manifest.get(section, {})
            if not isinstance(entries, dict):
                continue

            # Protect every declared source, including omitted dev dependencies
            # and declarations overridden by another dependency section.
            protected_specs.extend(entries.values())

            if section != "devDependencies" or not self.omit_dev:
                dependencies.update(entries)

        return dependencies, protected_specs

    @staticmethod
    def _local_dependency_source(install_dir, spec):
        """Normalize file: and bare local dependency paths."""
        if not isinstance(spec, str) or "\x00" in spec:
            return None

        if spec.startswith("file:"):
            path = spec[5:]
        elif spec.startswith(("./", "../", "/", "~/")) or os.path.isabs(spec):
            path = spec
        elif os.name == "nt" and spec.startswith((".\\", "..\\", "~\\")):
            path = spec
        else:
            return None

        if not path:
            return None

        if path.startswith("~/") or (os.name == "nt" and path.startswith("~\\")):
            expanded = os.path.expanduser(path)
            if expanded == path:
                return None
            path = expanded

        return os.path.realpath(os.path.join(install_dir, path))

    @staticmethod
    def _paths_overlap(first, second):
        """Compare conservatively using case folding on every OS.

        Even on case-sensitive filesystems, treating case variants as
        overlapping errs on the side of preserving source directories.
        """
        first = os.path.normcase(first).casefold()
        second = os.path.normcase(second).casefold()

        try:
            common = os.path.commonpath([first, second])
        except ValueError:
            return False

        return common in (first, second)

    @staticmethod
    def _valid_dependency_name(name):
        return (
            isinstance(name, str)
            and re.fullmatch(r"(?:@[A-Za-z0-9_~-][A-Za-z0-9._~-]*/)?[A-Za-z0-9_~-][A-Za-z0-9._~-]*", name) is not None
        )

    def _remove_local_copy(self, installed, local_source, protected_sources):
        if local_source is None or not os.path.isdir(local_source):
            return
        if not os.path.isfile(os.path.join(local_source, "package.json")):
            return
        if not os.path.isdir(installed) or os.path.islink(installed):
            return
        if os.path.normcase(os.path.realpath(installed)) != os.path.normcase(installed):
            return
        if any(self._paths_overlap(installed, path) for path in protected_sources):
            return

        LOG.debug("Refreshing local npm dependency: %s", installed)
        try:
            shutil.rmtree(installed)
        except OSError as ex:
            raise ActionFailedError(str(ex)) from ex

    def _workspace_root(self, install_dir, manifest):
        """Find the nearest ancestor that declares npm workspaces."""
        root, root_manifest = install_dir, manifest
        while not (root_manifest and root_manifest.get("workspaces")):
            parent = os.path.dirname(root)
            if parent == root:
                return None, None
            root = parent
            root_manifest = self._read_manifest(root)
        return root, root_manifest

    def _workspace_metadata(self, root, modules):
        """Read the installed tree and ask npm for current workspace names."""
        hidden_lockfile = os.path.join(modules, ".package-lock.json")
        if os.path.normcase(os.path.realpath(modules)) != os.path.normcase(modules):
            LOG.debug("Skipping workspace metadata: node_modules resolves to another path")
            return None
        try:
            # Like npm, distrust the hidden lockfile when node_modules is newer.
            # Manual changes can invalidate this metadata until the next npm install.
            if os.path.getmtime(hidden_lockfile) < os.path.getmtime(modules):
                LOG.debug("Skipping workspace metadata: hidden lockfile is stale")
                return None
            with open(hidden_lockfile, encoding="utf-8-sig") as lockfile:
                lock = json.load(lockfile)
            if not isinstance(lock, dict) or lock.get("lockfileVersion") not in (2, 3):
                LOG.debug("Skipping workspace metadata: unsupported hidden lockfile format")
                return None
            packages = lock.get("packages")
            if not isinstance(packages, dict):
                LOG.debug("Skipping workspace metadata: invalid packages mapping")
                return None
            # Let npm expand workspace patterns rather than duplicating its globbing rules.
            names = json.loads(self.subprocess_npm.run(["pkg", "get", "name", "--workspaces", "--json"], cwd=root))
        except (OSError, ValueError, NpmExecutionError) as ex:
            LOG.debug("Skipping workspace metadata: %s", type(ex).__name__)
            return None
        valid_names = isinstance(names, dict) and bool(names)
        if not valid_names:
            LOG.debug("Skipping workspace metadata: npm returned no valid workspace names")
        return (packages, names) if valid_names else None

    def _workspace_member_path(self, root, modules, relative):
        """Accept only a real member directory inside the workspace root."""
        if not isinstance(relative, str) or not relative or "\x00" in relative or os.path.isabs(relative):
            return None
        member = os.path.abspath(os.path.join(root, relative))
        try:
            if os.path.commonpath([root, member]) != root or member == root:
                return None
        except ValueError:
            return None
        if self._paths_overlap(member, modules):
            return None
        if os.path.normcase(os.path.realpath(member)) != os.path.normcase(member):
            return None
        return member

    def _workspace_member(self, root, name, packages):
        """Match npm's workspace name to its installed link and source path."""
        if not self._valid_dependency_name(name):
            return None
        entry = packages.get("node_modules/" + name)
        if not isinstance(entry, dict) or entry.get("link") is not True:
            return None
        modules = os.path.join(root, "node_modules")
        member = self._workspace_member_path(root, modules, entry.get("resolved"))
        if member is None:
            return None
        link = os.path.join(modules, *name.split("/"))
        if os.path.normcase(os.path.realpath(link)) != os.path.normcase(member):
            return None
        return member

    def _workspace_manifests(self, root, manifests, packages, names, current):
        """Collect every member manifest, failing closed on uncertain membership."""
        for name in names:
            member = self._workspace_member(root, name, packages)
            if member is None:
                return None
            member_manifest = current[1] if member == current[0] else self._read_manifest(member)
            if not member_manifest or member_manifest.get("name") != name:
                return None
            manifests[member] = member_manifest
        return manifests

    def _recorded_local_source(self, root, entry):
        if isinstance(entry, dict):
            resolved = entry.get("resolved")
            if isinstance(resolved, str) and resolved.startswith("file:"):
                return self._local_dependency_source(root, resolved)
        return None

    def _workspace_dependency_views(self, root, manifests, packages):
        """Protect all declarations, even omitted ones, and recorded local sources."""
        active, protected = {}, []
        for directory, member_manifest in manifests.items():
            dependencies, specs = self._read_local_dependencies(member_manifest)
            active[directory] = dependencies
            protected.extend(
                path for spec in specs if (path := self._local_dependency_source(directory, spec)) is not None
            )
        for entry in packages.values():
            path = self._recorded_local_source(root, entry)
            if path is not None:
                protected.append(path)
        return active, protected

    def _workspace_installed_copy(self, root, directory, name, source, packages):
        """Find the nearest installed copy only if its recorded source matches."""
        location = directory
        while True:
            installed = os.path.join(location, "node_modules", *name.split("/"))
            if os.path.lexists(installed):
                key = os.path.relpath(installed, root).replace(os.sep, "/")
                entry = packages.get(key)
                if not isinstance(entry, dict) or entry.get("link"):
                    return None
                actual = self._recorded_local_source(root, entry)
                if actual is not None and os.path.normcase(actual) == os.path.normcase(source):
                    return installed
                return None
            if location == root:
                return None
            location = os.path.dirname(location)

    def _workspace_refresh_candidates(self, root, directories, active, packages):
        candidates = {}
        for directory in directories:
            for name, spec in active[directory].items():
                if not self._valid_dependency_name(name):
                    continue
                source = self._local_dependency_source(directory, spec)
                if source is None:
                    continue
                installed = self._workspace_installed_copy(root, directory, name, source, packages)
                if installed is not None:
                    candidates[installed] = source
        return candidates

    def _refresh_workspace_dependencies(self, install_dir, manifest):
        """Use npm's installed tree to identify local copies in a workspace.

        Return False for ordinary projects. For workspaces, fail closed when
        the installed lockfile or npm's workspace membership cannot identify
        the exact copy. Never infer a hoisted package's source from its name.
        """
        root, root_manifest = self._workspace_root(install_dir, manifest)
        if root is None:
            return False
        if root != install_dir:
            npm_root = self.subprocess_npm.resolve_project_root(self.install_dir)
            if not isinstance(npm_root, str):
                LOG.debug("Skipping workspace refresh: npm project root could not be resolved")
                return True
            if os.path.normcase(os.path.realpath(npm_root)) != os.path.normcase(root):
                return False
        metadata = self._workspace_metadata(root, os.path.join(root, "node_modules"))
        if metadata is None:
            LOG.debug("Skipping workspace refresh: installed metadata could not be verified")
            return True
        packages, names = metadata
        # Seed only the root: membership must still be verified for the requested member.
        manifests = self._workspace_manifests(root, {root: root_manifest}, packages, names, (install_dir, manifest))
        if manifests is None or install_dir not in manifests:
            LOG.debug("Skipping workspace refresh: workspace membership could not be verified")
            return True
        active, protected = self._workspace_dependency_views(root, manifests, packages)
        directories = manifests if install_dir == root else (install_dir,)
        candidates = self._workspace_refresh_candidates(root, directories, active, packages)
        # Resolve all candidates first; multiple members can share one hoisted copy.
        for installed, source in candidates.items():
            self._remove_local_copy(installed, source, protected)
        return True

    def _refresh_local_dependencies(self):
        """Refresh installed copies of direct local directory dependencies."""
        install_dir = os.path.realpath(self.install_dir)
        manifest = self._read_manifest(install_dir)
        if self._refresh_workspace_dependencies(install_dir, manifest):
            return

        dependencies, protected_specs = self._read_local_dependencies(manifest)
        modules_dir = os.path.join(install_dir, "node_modules")
        protected_sources = [
            path for spec in protected_specs if (path := self._local_dependency_source(install_dir, spec)) is not None
        ]
        if os.path.normcase(os.path.realpath(modules_dir)) != os.path.normcase(modules_dir):
            return
        for name, spec in dependencies.items():
            if not self._valid_dependency_name(name):
                continue
            local_source = self._local_dependency_source(install_dir, spec)
            installed = os.path.join(modules_dir, *name.split("/"))
            self._remove_local_copy(installed, local_source, protected_sources)


class NodejsNpmInstallAction(NodejsNpmInstallOrUpdateBaseAction):
    """
    A Lambda Builder Action that installs NPM project dependencies
    """

    NAME = "NpmInstall"
    DESCRIPTION = "Installing dependencies from NPM"

    def __init__(
        self,
        install_dir: str,
        subprocess_npm: SubprocessNpm,
        install_links: Optional[bool] = False,
        omit_dev: bool = True,
    ):
        """
        Parameters
        ----------
        install_links : Optional[bool]
            Uses the --install-links npm option if True, by default False. Required when installing into the
            source directory, so that local file dependencies are installed as regular dependencies.

        See NodejsNpmInstallOrUpdateBaseAction for the rest.
        """

        super().__init__(install_dir=install_dir, subprocess_npm=subprocess_npm, omit_dev=omit_dev)
        self.install_links = install_links

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when NPM execution fails
        """
        try:
            LOG.debug("NODEJS installing dependencies in: %s", self.install_dir)

            command = ["install", "-q", "--no-audit", "--no-save"]
            if self.omit_dev:
                command.append("--omit=dev")
            if self.install_links:
                self._refresh_local_dependencies()
                command.append("--install-links")
            self.subprocess_npm.run(command, cwd=self.install_dir)

        except NpmExecutionError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmUpdateAction(NodejsNpmInstallOrUpdateBaseAction):
    """
    A Lambda Builder Action that installs NPM project dependencies, ignoring any lockfile.

    Used when building in source and either no lockfile applies or `experimentalNodejsMonorepo` is off -
    which, the flag being opt-in, is still every in-source build by default, lockfile or not.
    `--no-package-lock` means dependency versions are resolved afresh on every build, so once a caller
    opts in, a project that does have a lockfile is installed with NodejsNpmInstallAction instead to keep
    builds reproducible.
    """

    NAME = "NpmUpdate"
    DESCRIPTION = "Updating dependencies from NPM"

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when NPM execution fails
        """
        try:
            LOG.debug("NODEJS updating dependencies in: %s", self.install_dir)

            self._refresh_local_dependencies()

            command = ["update", "--no-audit", "--no-save"]
            if self.omit_dev:
                command.append("--omit=dev")
            command += [
                "--no-package-lock",
                "--install-links",
            ]
            self.subprocess_npm.run(command, cwd=self.install_dir)

        except NpmExecutionError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmCIAction(BaseAction):
    """
    A Lambda Builder Action that installs NPM project dependencies
    using the CI method - which is faster and better reproducible
    for CI environments, but requires a lockfile (package-lock.json
    or npm-shrinkwrap.json)
    """

    NAME = "NpmCI"
    DESCRIPTION = "Installing dependencies from NPM using the CI method"
    PURPOSE = Purpose.RESOLVE_DEPENDENCIES

    def __init__(self, install_dir: str, subprocess_npm: SubprocessNpm, install_links: Optional[bool] = False):
        """
        Parameters
        ----------
        install_dir : str
            Dependencies will be installed in this directory.
        subprocess_npm : SubprocessNpm
            An instance of the NPM process wrapper
        install_links : Optional[bool]
            Uses the --install-links npm option if True, by default False
        """

        super(NodejsNpmCIAction, self).__init__()
        self.install_dir = install_dir
        self.subprocess_npm = subprocess_npm
        self.install_links = install_links

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when NPM execution fails
        """

        try:
            LOG.debug("NODEJS installing ci in: %s", self.install_dir)

            command = ["ci"]
            if self.install_links:
                command.append("--install-links")

            self.subprocess_npm.run(command, cwd=self.install_dir)

        except NpmExecutionError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmrcAndLockfileCopyAction(BaseAction):
    """
    A Lambda Builder Action that copies lockfile and NPM config file .npmrc
    """

    NAME = "CopyNpmrcAndLockfile"
    DESCRIPTION = "Copying configuration from .npmrc and dependencies from lockfile/shrinkwrap"
    PURPOSE = Purpose.COPY_SOURCE

    def __init__(self, artifacts_dir, source_dir, osutils):
        """
        :type artifacts_dir: str
        :param artifacts_dir: an existing (writable) directory with project source files.
            Dependencies will be installed in this directory.

        :type source_dir: str
        :param source_dir: directory containing project source files.

        :type osutils: aws_lambda_builders.workflows.nodejs_npm.utils.OSUtils
        :param osutils: An instance of OS Utilities for file manipulation
        """

        super(NodejsNpmrcAndLockfileCopyAction, self).__init__()
        self.artifacts_dir = artifacts_dir
        self.source_dir = source_dir
        self.osutils = osutils

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when copying fails
        """

        try:
            for filename in [".npmrc", "package-lock.json", "npm-shrinkwrap.json"]:
                file_path = self.osutils.joinpath(self.source_dir, filename)
                if self.osutils.file_exists(file_path):
                    LOG.debug("%s copying in: %s", filename, self.artifacts_dir)
                    self.osutils.copy_file(file_path, self.artifacts_dir)

        except OSError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmrcCleanUpAction(BaseAction):
    """
    A Lambda Builder Action that cleans NPM config file .npmrc
    """

    NAME = "CleanUpNpmrc"
    DESCRIPTION = "Cleans artifacts dir"
    PURPOSE = Purpose.COPY_SOURCE

    def __init__(self, artifacts_dir, osutils):
        """
        :type artifacts_dir: str
        :param artifacts_dir: an existing (writable) directory with project source files.
            Dependencies will be installed in this directory.

        :type osutils: aws_lambda_builders.workflows.nodejs_npm.utils.OSUtils
        :param osutils: An instance of OS Utilities for file manipulation
        """

        super(NodejsNpmrcCleanUpAction, self).__init__()
        self.artifacts_dir = artifacts_dir
        self.osutils = osutils

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when deleting .npmrc fails
        """

        try:
            npmrc_path = self.osutils.joinpath(self.artifacts_dir, ".npmrc")
            if self.osutils.file_exists(npmrc_path):
                LOG.debug(".npmrc cleanup in: %s", self.artifacts_dir)
                self.osutils.remove_file(npmrc_path)

        except OSError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmLockFileCleanUpAction(BaseAction):
    """
    A Lambda Builder Action that cleans up garbage lockfile left by 7 in node_modules
    """

    NAME = "LockfileCleanUp"
    DESCRIPTION = "Cleans garbage lockfiles dir"
    PURPOSE = Purpose.COPY_SOURCE

    def __init__(self, artifacts_dir, osutils):
        """
        :type artifacts_dir: str
        :param artifacts_dir: an existing (writable) directory with project source files.
            Dependencies will be installed in this directory.

        :type osutils: aws_lambda_builders.workflows.nodejs_npm.utils.OSUtils
        :param osutils: An instance of OS Utilities for file manipulation
        """

        super(NodejsNpmLockFileCleanUpAction, self).__init__()
        self.artifacts_dir = artifacts_dir
        self.osutils = osutils

    def execute(self):
        """
        Runs the action.

        :raises lambda_builders.actions.ActionFailedError: when deleting the lockfile fails
        """

        try:
            npmrc_path = self.osutils.joinpath(self.artifacts_dir, "node_modules", ".package-lock.json")
            if self.osutils.file_exists(npmrc_path):
                LOG.debug(".package-lock cleanup in: %s", self.artifacts_dir)
                self.osutils.remove_file(npmrc_path)

        except OSError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmTestAction(NodejsNpmInstallOrUpdateBaseAction):
    """
    A Lambda Builder Action that runs tests in NPM project
    """

    NAME = "NpmTest"
    DESCRIPTION = "Running tests from NPM"

    def execute(self):
        """
        Runs the action if environment variable `SAM_NPM_RUN_TEST_WITH_BUILD` is `true`.

        :raises lambda_builders.actions.ActionFailedError: when NPM execution fails
        """
        try:
            is_run_test_with_build = os.getenv("SAM_NPM_RUN_TEST_WITH_BUILD", "False")
            if is_run_test_with_build == "true":
                LOG.debug("NODEJS running tests in: %s", self.install_dir)

                command = ["test", "--if-present"]
                self.subprocess_npm.run(command, cwd=self.install_dir)
            else:
                LOG.debug("NODEJS skipping tests")
                LOG.debug("Add env variable 'SAM_NPM_RUN_TEST_WITH_BUILD=true' to run tests with build")

        except NpmExecutionError as ex:
            raise ActionFailedError(str(ex))


class NodejsNpmLinkDependencyClosureAction(BaseAction):
    """
    A Lambda Builder Action that links only this function's own dependencies into the artifacts directory.

    Used when npm installed somewhere other than the function's directory, which is what npm does for a
    workspaces monorepo: it hoists every workspace package's dependencies into one node_modules at the
    monorepo root. Linking that whole directory would ship every sibling function's dependencies too, so
    this asks npm which packages this function actually resolves and links those under their own names.

    Names come from the install path rather than the manifest (`_link_name`), and when npm reports no
    closure the installed packages are linked one by one (`_link_every_installed_package`).
    """

    NAME = "NpmLinkDependencyClosure"
    DESCRIPTION = "Linking this function's dependencies into the artifacts directory"
    PURPOSE = Purpose.LINK_SOURCE

    def __init__(self, install_dir, project_root, artifacts_dir, subprocess_npm, osutils):
        """
        Parameters
        ----------
        install_dir : str
            the directory npm ran in, whose project's closure is wanted
        project_root : str
            the directory npm installed into, linked whole if the closure cannot be resolved
        artifacts_dir : str
            an existing (writable) directory where node_modules is assembled
        subprocess_npm : aws_lambda_builders.workflows.nodejs_npm.npm.SubprocessNpm
            An instance of the NPM process wrapper
        osutils : aws_lambda_builders.workflows.nodejs_npm.utils.OSUtils
            An instance of OS Utilities for file manipulation
        """
        super(NodejsNpmLinkDependencyClosureAction, self).__init__()
        self._install_dir = install_dir
        self._project_root = project_root
        self._artifacts_dir = artifacts_dir
        self._subprocess_npm = subprocess_npm
        self._osutils = osutils

    def execute(self):
        # read the install's own record rather than paying an npm process per function
        closure = production_closure(self._project_root, self._install_dir)
        if closure is None:
            closure = self._subprocess_npm.resolve_dependency_closure(self._install_dir)
        destination = os.path.join(self._artifacts_dir, "node_modules")

        if closure is None:
            self._link_every_installed_package(destination)
            return

        for name, package_dir in self._packages_by_name(self._outermost_packages(closure)).items():
            self._link(package_dir, destination, name)

    def _link_every_installed_package(self, destination):
        """
        Link every package npm installed, when npm could not say which ones this function resolves.

        Per-entry links, not one link for the whole tree: only the overlay is a superset of what the
        function resolves, and it cannot dangle. See aws/aws-lambda-builders#935.

        A superset of the production closure, but not of the dev tree: the shared install at a
        workspace root keeps dev dependencies on purpose, and shipping those would put the root's
        build tools in every function's artifacts, which the per-function install never does.
        """
        dev_dirs, dev_names = dev_packages(self._project_root, self._install_dir)

        # Own directory last, and resolved into one mapping before linking: create_symlink_or_copy keeps
        # the first link at a destination, so linking as we go would give the hoisted copy precedence.
        chosen = {}
        for directory in (self._project_root, self._install_dir):
            tree = os.path.join(directory, "node_modules")
            if not os.path.isdir(tree):
                LOG.debug("NODEJS no dependencies installed in %s, nothing to link from there", tree)
                continue
            LOG.debug("NODEJS linking every package installed in %s into the artifacts", tree)
            for name, package_dir in self._installed_packages(tree):
                if name in dev_names or os.path.realpath(package_dir) in dev_dirs:
                    LOG.debug("NODEJS %s is installed only for development; leaving it out", name)
                    continue
                chosen[name] = package_dir

        if not chosen:
            LOG.warning(
                "No installed dependencies were found for %s; the artifacts will have no node_modules",
                self._install_dir,
            )
        for name, package_dir in chosen.items():
            self._link(package_dir, destination, name)

    def _installed_packages(self, tree):
        """
        `(name, directory)` for every package directly inside one `node_modules`, scopes walked one level.

        Dot entries are npm's bookkeeping (`.package-lock.json`, `.bin`), not packages.
        """
        for entry in sorted(os.listdir(tree)):
            if entry.startswith("."):
                continue
            path = os.path.join(tree, entry)
            if entry.startswith("@"):
                if os.path.isdir(path):
                    for scoped in sorted(os.listdir(path)):
                        if not scoped.startswith("."):
                            yield f"{entry}/{scoped}", os.path.join(path, scoped)
                continue
            yield entry, path

    def _packages_by_name(self, package_dirs):
        """
        Map each package to the one name it will be linked under, resolving same-name collisions.

        A function pinning its own copy of a package the root also hoists produces two paths wanting one
        name; the function's own wins, since that is what its code resolves. See
        aws/aws-lambda-builders#935 for why nesting cannot decide this.
        """
        chosen = {}
        for package_dir in package_dirs:
            name = self._link_name(package_dir)
            if name in chosen:
                if self._is_inside(package_dir, self._install_dir):
                    LOG.debug("NODEJS %s pins its own %s; it wins over %s", self._install_dir, name, chosen[name])
                    chosen[name] = package_dir
                else:
                    # Neither copy is the function's own, so this rule cannot say which should win.
                    LOG.warning(
                        "Two installed copies of %s claim the same name; keeping %s and ignoring %s",
                        name,
                        chosen[name],
                        package_dir,
                    )
                continue
            chosen[name] = package_dir
        return chosen

    def _link_name(self, package_dir):
        """
        The name node must find this package under: the segments after the last `node_modules`, scope
        included.

        From the path, not the manifest - an npm alias makes the two differ, and a dependency's manifest
        is untrusted input to a path. Outside `node_modules` (a workspace dependency, reported as its own
        source directory) the manifest is the only source. See aws/aws-lambda-builders#935.
        """
        segments = os.path.normpath(package_dir).split(os.sep)
        for index in range(len(segments) - 1, -1, -1):
            if os.path.normcase(segments[index]) == "node_modules":
                return self._validated_name("/".join(segments[index + 1 :]), package_dir)

        try:
            name = self._osutils.parse_json(os.path.join(package_dir, "package.json"))["name"]
        except (OSError, ValueError, KeyError) as ex:
            # no readable manifest and no name in the path; guessing one lands it where node will not look
            raise ActionFailedError(f"Cannot read the package name of {package_dir}: {ex}")
        return self._validated_name(name, package_dir)

    @staticmethod
    def _validated_name(name, package_dir):
        if not isinstance(name, str) or not NODE_MODULES_PACKAGE_NAME.match(name):
            raise ActionFailedError(f"{package_dir} claims the unusable package name {name!r}")
        return name

    def _link(self, package_dir, destination, name):
        link_path = os.path.join(destination, *name.split("/"))
        # Second guard behind NODE_MODULES_PACKAGE_NAME. Resolve the PARENT and normalise, not the link
        # itself: realpath follows an existing link to its target outside the artifacts, and commonpath
        # does not interpret a trailing `..`. See aws/aws-lambda-builders#935.
        real_destination = os.path.realpath(destination)
        landing = os.path.normpath(
            os.path.join(os.path.realpath(os.path.dirname(link_path)), os.path.basename(link_path))
        )
        try:
            contained = os.path.commonpath([real_destination, landing]) == real_destination
        except ValueError:
            # different drives on Windows, which is an escape rather than an error to pass on
            contained = False
        if not contained:
            raise ActionFailedError(f"{package_dir} would be linked outside the artifacts as {name!r}")
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        utils.create_symlink_or_copy(package_dir, link_path)

    @staticmethod
    def _is_inside(path, directory):
        parent = os.path.normcase(os.path.realpath(directory))
        return os.path.normcase(os.path.realpath(path)).startswith(parent + os.sep)

    def _outermost_packages(self, closure):
        """
        Keep the packages that need their own entry in node_modules.

        npm reports the project itself, which is not one of its own dependencies, and it reports a nested
        copy of a package that a dependency pins to a different version. A nested copy must stay where it
        is - hoisting it would shadow the top-level version for every other caller - and it is already
        reachable through the dependency that contains it, so only the outermost paths are linked.
        """
        # Compare through normcase, link the original path: npm's spelling and the build's can differ
        # in case on Windows and still name one directory. See aws/aws-lambda-builders#935.
        paths = [os.path.realpath(path) for path in closure]
        excluded = {os.path.normcase(os.path.realpath(d)) for d in (self._project_root, self._install_dir)}
        candidates = [path for path in paths if os.path.normcase(path) not in excluded]

        def is_nested_in_another(path):
            key = os.path.normcase(path)
            return any(
                key != os.path.normcase(other) and key.startswith(os.path.normcase(other) + os.sep)
                for other in candidates
            )

        return [path for path in candidates if not is_nested_in_another(path)]
