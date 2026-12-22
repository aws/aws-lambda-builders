from unittest import TestCase
from pathlib import Path
import os

from parameterized import parameterized

from aws_lambda_builders.exceptions import WorkflowFailedError

from aws_lambda_builders.workflows.go_modules.workflow import GoModulesWorkflow
from aws_lambda_builders.workflows.go_modules.actions import GoModulesBuildAction
from aws_lambda_builders.architecture import X86_64, ARM64


class TestGoModulesWorkflow(TestCase):
    """
    the workflow requires an external utility (builder) to run, so it is extensively tested in integration tests.
    this is just a quick wiring test to provide fast feedback if things are badly broken
    """

    def test_workflow_sets_up_builder_actions(self):
        workflow = GoModulesWorkflow(
            "source",
            "artifacts",
            "scratch_dir",
            "manifest",
            runtime="go1.x",
            options={"artifact_executable_name": "main"},
        )

        self.assertEqual(len(workflow.actions), 1)
        self.assertIsInstance(workflow.actions[0], GoModulesBuildAction)

    def test_workflow_sets_up_builder_actions_provided(self):
        workflow = GoModulesWorkflow(
            "source",
            "artifacts",
            "scratch_dir",
            "manifest",
            runtime="provided",
            options={"artifact_executable_name": "main"},
        )

        self.assertEqual(len(workflow.actions), 1)
        self.assertIsInstance(workflow.actions[0], GoModulesBuildAction)
        self.assertEqual(workflow.actions[0].output_path, str(Path("artifacts", "bootstrap")))

    def test_must_validate_architecture(self):
        workflow = GoModulesWorkflow(
            "source",
            "artifacts",
            "scratch",
            "manifest",
            options={"artifact_executable_name": "foo"},
        )
        workflow_with_arm = GoModulesWorkflow(
            "source",
            "artifacts",
            "scratch",
            "manifest",
            options={"artifact_executable_name": "foo"},
            architecture=ARM64,
        )

        self.assertEqual(workflow.architecture, "x86_64")
        self.assertEqual(workflow_with_arm.architecture, "arm64")

    @parameterized.expand(["main", "bootstrap", "cmd/helloWorld", "cmd/./api"])
    def test_accepts_handler_inside_artifacts_dir(self, handler):
        workflow = GoModulesWorkflow(
            "source", "artifacts", "scratch", "manifest", runtime="go1.x", options={"artifact_executable_name": handler}
        )
        self.assertEqual(workflow.actions[0].output_path, os.path.join("artifacts", handler))

    @parameterized.expand(
        [
            "../main",
            "../../usr/local/bin/git",
            "cmd/../../main",
            os.path.abspath(os.path.join(os.sep, "usr", "local", "bin", "git")),
            ".",
            "cmd/..",
        ]
    )
    def test_rejects_handler_outside_artifacts_dir(self, handler):
        with self.assertRaises(WorkflowFailedError) as raised:
            GoModulesWorkflow(
                "source",
                "artifacts",
                "scratch",
                "manifest",
                runtime="go1.x",
                options={"artifact_executable_name": handler},
            )
        self.assertIn("Invalid handler", str(raised.exception))

    @parameterized.expand([None, ""])
    def test_rejects_missing_handler(self, handler):
        with self.assertRaises(WorkflowFailedError) as raised:
            GoModulesWorkflow(
                "source",
                "artifacts",
                "scratch",
                "manifest",
                runtime="go1.x",
                options={"artifact_executable_name": handler},
            )
        self.assertIn("handler (executable name) is required", str(raised.exception))

    def test_provided_runtime_ignores_handler_path(self):
        workflow = GoModulesWorkflow(
            "source",
            "artifacts",
            "scratch",
            "manifest",
            runtime="provided",
            options={"artifact_executable_name": "../../usr/local/bin/git"},
        )
        self.assertEqual(workflow.actions[0].output_path, os.path.join("artifacts", "bootstrap"))
