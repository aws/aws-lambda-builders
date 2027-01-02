"""
Go Modules Workflow
"""

from aws_lambda_builders.exceptions import WorkflowFailedError
from aws_lambda_builders.workflow import BaseWorkflow, BuildDirectory, BuildInSourceSupport, Capability

from .actions import GoModulesBuildAction
from .builder import GoModulesBuilder
from .utils import OSUtils, is_strictly_inside
from .validator import GoRuntimeValidator


class GoModulesWorkflow(BaseWorkflow):
    NAME = "GoModulesBuilder"

    CAPABILITY = Capability(language="go", dependency_manager="modules", application_framework=None)

    DEFAULT_BUILD_DIR = BuildDirectory.SOURCE
    BUILD_IN_SOURCE_SUPPORT = BuildInSourceSupport.EXCLUSIVELY_SUPPORTED

    def __init__(
        self, source_dir, artifacts_dir, scratch_dir, manifest_path, runtime=None, osutils=None, mode=None, **kwargs
    ):
        super(GoModulesWorkflow, self).__init__(
            source_dir, artifacts_dir, scratch_dir, manifest_path, runtime=runtime, **kwargs
        )

        if osutils is None:
            osutils = OSUtils()

        options = kwargs.get("options") or {}
        handler = options.get("artifact_executable_name", None)
        trim_go_path = options.get("trim_go_path", False)

        # For provided runtimes, the binary must be named "bootstrap"
        if runtime == "provided":
            output_path = osutils.joinpath(artifacts_dir, "bootstrap")
        else:
            # The handler comes from the template, so it must not be able to send the compiled
            # executable outside the artifacts directory (e.g. "../../usr/local/bin/x" or "/usr/bin/x")
            if not handler:
                raise WorkflowFailedError(
                    workflow_name=self.NAME,
                    action_name="ValidateHandler",
                    reason="A handler (executable name) is required to build a Go function",
                )
            output_path = osutils.joinpath(artifacts_dir, handler)
            if not is_strictly_inside(artifacts_dir, output_path):
                raise WorkflowFailedError(
                    workflow_name=self.NAME,
                    action_name="ValidateHandler",
                    reason=f"Invalid handler '{handler}': must resolve to a file inside the artifacts directory.",
                )

        builder = GoModulesBuilder(
            osutils,
            binaries=self.binaries,
            handler=handler,
            mode=mode,
            architecture=self.architecture,
            trim_go_path=trim_go_path,
        )

        self.actions = [GoModulesBuildAction(source_dir, output_path, builder)]

    def get_validators(self):
        return [GoRuntimeValidator(runtime=self.runtime, architecture=self.architecture)]
