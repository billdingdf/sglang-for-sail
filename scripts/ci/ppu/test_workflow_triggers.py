# SPDX-License-Identifier: Apache-2.0
import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
BRANCHES = {"release-v0523": "release/v0.5.23", "release-v100": "release/v1.0.0"}


class WorkflowLoader(yaml.BaseLoader):
    # Keep the Actions key "on" as a string and reject duplicate mapping keys.
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError(f"Duplicate YAML key at {node.start_mark}")
        return mapping


class TestWorkflowTriggers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflows = {
            name: yaml.load(
                (ROOT / ".github/workflows" / f"{name}-test-ppu.yml").read_text(),
                Loader=WorkflowLoader,
            )
            for name in ("pr", "nightly")
        }

    def assert_events(self, events):
        pr, nightly = events["pr"], events["nightly"]
        for unused in ("push", "pull_request"):
            self.assertNotIn(unused, pr)
            self.assertNotIn(unused, nightly)
        for workflow in (pr, nightly):
            self.assertCountEqual(
                workflow["pull_request_target"]["branches"], BRANCHES.values()
            )
        self.assertCountEqual(
            pr["pull_request_target"]["types"],
            "opened synchronize reopened edited labeled unlabeled ready_for_review converted_to_draft".split(),
        )
        self.assertCountEqual(
            nightly["pull_request_target"]["types"],
            "labeled synchronize reopened ready_for_review".split(),
        )
        self.assertCountEqual(
            pr["workflow_dispatch"]["inputs"],
            "preflight_only model_filter run_model_sanity run_all_tests run_legacy_sanity".split(),
        )
        self.assertCountEqual(
            pr["workflow_call"]["inputs"],
            "legacy_call ref run_all_tests run_legacy_sanity".split(),
        )
        self.assertEqual(
            pr["workflow_call"]["inputs"]["legacy_call"]["default"], "true"
        )
        self.assertCountEqual(
            nightly["workflow_dispatch"]["inputs"],
            "target_ref model_filter image_tag image_digest skip_wheel_build wheel_artifact_run_id".split(),
        )

    def test_live_workflow_events_and_delegation(self):
        self.assert_events(
            {name: workflow["on"] for name, workflow in self.workflows.items()}
        )
        approval_workflow = yaml.load(
            (ROOT / ".github/workflows/ppu-approval.yml").read_text(),
            Loader=WorkflowLoader,
        )
        self.assertIn(
            "target_branch", approval_workflow["on"]["workflow_call"]["outputs"]
        )
        self.assertIn("target_branch", approval_workflow["jobs"]["approval"]["outputs"])
        self.assertIn("reason", approval_workflow["on"]["workflow_call"]["outputs"])
        self.assertIn("reason", approval_workflow["jobs"]["approval"]["outputs"])
        for name, workflow in self.workflows.items():
            jobs = workflow["jobs"]
            self.assertEqual(
                jobs["pr-gate"]["uses"], "./.github/workflows/ppu-approval.yml"
            )
            for job, branch in BRANCHES.items():
                self.assertEqual(
                    jobs[job]["uses"],
                    f"t-head/sglang-for-sail/.github/workflows/{name}-test-ppu.yml@{branch}",
                )
                job_if = jobs[job]["if"]
                self.assertIn(
                    f"needs.pr-gate.outputs.target_branch == '{branch}'", job_if
                )
                self.assertNotIn("github.base_ref", job_if)
        self.assertIn("pr-test-ppu-finish", self.workflows["pr"]["jobs"])
        self.assertEqual(
            self.workflows["pr"]["jobs"]["pr-test-ppu-finish"]["needs"],
            ["framework-scope", "pr-gate", "release-v0523", "release-v100"],
        )
        for name, workflow in self.workflows.items():
            conc = workflow["concurrency"]["group"]
            gate_if = workflow["jobs"]["pr-gate"]["if"]
            self.assertNotIn('"run-ci"', conc)
            self.assertNotIn('"run-ci"', gate_if)
        nightly_jobs = self.workflows["nightly"]["jobs"]
        self.assertEqual(
            nightly_jobs["pr-gate-multinode"]["uses"],
            "./.github/workflows/ppu-approval.yml",
        )
        self.assertEqual(
            nightly_jobs["pr-gate-multinode"]["with"]["label"],
            "run-ci-ppu-multinode",
        )
        self.assertIn("multinode-", self.workflows["nightly"]["concurrency"]["group"])
        self.assertIn("run-ci-ppu-nightly", nightly_jobs["release-v0523"]["if"])
        self.assertEqual(
            nightly_jobs["release-v100"]["needs"],
            ["pr-gate", "pr-gate-multinode"],
        )
        self.assertIn(
            "needs.pr-gate-multinode.outputs.sha == needs.pr-gate.outputs.sha",
            nightly_jobs["release-v100"]["if"],
        )
        finish_steps = self.workflows["pr"]["jobs"]["pr-test-ppu-finish"]["steps"]
        result_step = next(
            step
            for step in finish_steps
            if step.get("name")
            == "Require Fast Sanity results for the approved PR head"
        )
        self.assertEqual(
            result_step["env"]["PPU_RUN_ATTEMPT"], "${{ github.run_attempt }}"
        )
        self.assertGreaterEqual(int(result_step["with"]["retries"]), 1)
        expected_secrets = {
            key: f"${{{{ secrets.{key} }}}}"
            for key in (
                "PPU_CI_K8S_RUNTIME_DIGEST",
                "PPU_CI_RECIPE_IMAGE_REPO",
                "PPU_CI_RECIPE_ALLOWED_IMAGE_REPOS",
            )
        }
        for name, workflow in self.workflows.items():
            for job in BRANCHES:
                with self.subTest(workflow=name, job=job):
                    secrets = workflow["jobs"][job]["secrets"]
                    self.assertNotEqual(secrets, "inherit")
                    self.assertEqual(secrets, expected_secrets)
        tiers = json.loads((ROOT / "scripts/ci/opt_in_ci_tiers.json").read_text())
        self.assertEqual(
            tiers["ppu-extra"],
            {
                "label": "run-ci-ppu-extra",
                "workflows": [".github/workflows/pr-test-ppu-extra.yml"],
            },
        )

    def test_retargeting_runs_scope_but_metadata_edits_do_not_cancel_ci(self):
        workflow = self.workflows["pr"]
        scope = workflow["jobs"]["framework-scope"]
        base_edit = "github.event.action != 'edited' || github.event.changes.base"
        self.assertIn(base_edit, scope["if"])
        self.assertIn(base_edit, workflow["run-name"])
        group = workflow["concurrency"]["group"]
        self.assertIn(
            "github.event.action == 'edited' && !github.event.changes.base", group
        )
        self.assertIn("format('ignored-event-{0}', github.run_id)", group)

    def test_exempt_pr_runs_the_named_finish_without_approval_or_checkout(self):
        jobs = self.workflows["pr"]["jobs"]
        scope = jobs["framework-scope"]
        gate = jobs["pr-gate"]
        finish = jobs["pr-test-ppu-finish"]

        self.assertGreaterEqual(int(scope["timeout-minutes"]), 10)
        self.assertEqual(
            scope["steps"][-1]["env"]["BASE_SHA"],
            "${{ steps.target.outputs.base-sha }}",
        )
        self.assertEqual(
            scope["steps"][-1]["env"]["REQUESTED"],
            "${{ steps.target.outputs.requested }}",
        )
        self.assertEqual(
            scope["outputs"]["required"], "${{ steps.scope.outputs.required }}"
        )
        self.assertEqual(gate["needs"], "framework-scope")
        required = "needs.framework-scope.outputs.required == 'true'"
        self.assertEqual(gate["if"], required)
        self.assertEqual(
            finish["if"], "always() && needs.framework-scope.result != 'skipped'"
        )
        self.assertEqual(
            " ".join(finish["name"].split()),
            "${{ needs.framework-scope.result == 'skipped' && 'ignored-ppu-dispatch-finish' || 'pr-test-ppu-finish' }}",
        )
        validate, checkout, verify = finish["steps"]
        self.assertNotIn("if", validate)
        self.assertEqual(checkout["if"], required)
        self.assertEqual(verify["if"], required)
        self.assertIn("ppu_pr_result.cjs", verify["with"]["script"])

    def test_finish_requires_a_valid_scope_decision(self):
        finish = self.workflows["pr"]["jobs"]["pr-test-ppu-finish"]
        validate = finish["steps"][0]
        self.assertEqual(
            validate["env"]["SCOPE_RESULT"], "${{ needs.framework-scope.result }}"
        )
        self.assertEqual(
            validate["env"]["PPU_REQUIRED"],
            "${{ needs.framework-scope.outputs.required }}",
        )
        for result in ("success", "failure", "cancelled", ""):
            for required in ("true", "false", "", "unknown"):
                with (
                    self.subTest(result=result, required=required),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    summary = Path(tmp) / "summary"
                    proc = subprocess.run(
                        ["bash", "-eo", "pipefail", "-c", validate["run"]],
                        env=dict(
                            os.environ,
                            SCOPE_RESULT=result,
                            PPU_REQUIRED=required,
                            GITHUB_STEP_SUMMARY=str(summary),
                        ),
                        capture_output=True,
                        text=True,
                    )
                    valid = result == "success" and required in ("true", "false")
                    self.assertEqual(proc.returncode == 0, valid, proc)
                    exempt = valid and required == "false"
                    self.assertEqual(summary.exists(), exempt)
                    if exempt:
                        self.assertIn(
                            "Only allowlisted documentation changed",
                            summary.read_text(),
                        )

    def test_missing_value_is_detected_on_its_own_event(self):
        for name, event, prop, required in (
            ("pr", "pull_request_target", "types", "synchronize"),
            ("pr", "pull_request_target", "types", "edited"),
            ("nightly", "pull_request_target", "types", "synchronize"),
            ("pr", "workflow_dispatch", "inputs", "run_legacy_sanity"),
        ):
            with self.subTest(workflow=name, event=event, required=required):
                events = copy.deepcopy(
                    {key: value["on"] for key, value in self.workflows.items()}
                )
                values = events[name][event][prop]
                if isinstance(values, dict):
                    del values[required]
                else:
                    values.remove(required)
                with self.assertRaises(AssertionError):
                    self.assert_events(events)

    def test_equivalent_yaml_and_duplicate_keys(self):
        compact = "on:\n  pull_request_target:\n    types: [opened, synchronize]\n"
        spaced = "'on' :\n  pull_request_target :\n    types:  [ \"opened\", 'synchronize' ]\n"
        self.assertEqual(
            yaml.load(compact, Loader=WorkflowLoader),
            yaml.load(spaced, Loader=WorkflowLoader),
        )
        with self.assertRaises(ValueError):
            yaml.load(compact + "  pull_request_target: {}\n", Loader=WorkflowLoader)


class TestDocumentationScope(unittest.TestCase):
    """Run the dispatcher's classifier on actual Git diffs."""

    @classmethod
    def setUpClass(cls):
        path = ROOT / ".github/workflows/pr-test-ppu.yml"
        jobs = yaml.load(path.read_text(), Loader=WorkflowLoader)["jobs"]
        script = jobs["framework-scope"]["steps"][-1]["run"]
        cls.classify = script[script.index("MERGE_BASE=") :]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Scope Test")
        self.git("config", "user.email", "scope@example.com")
        self.git("config", "core.filemode", "true")
        self.git("commit", "-qm", "empty base", "--allow-empty")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, check=True)

    def commit(self, files):
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if content is None:
                path.unlink()
            else:
                path.write_bytes(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "fixture", "--allow-empty")

    def check_scope(self, expected, requested="false", base="HEAD^"):
        output = self.root / "output"
        output.write_text("")
        proc = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", self.classify],
            cwd=self.repo,
            env=dict(
                os.environ,
                BASE_SHA=base,
                HEAD_SHA="HEAD",
                REQUESTED=requested,
                RUNNER_TEMP=str(self.root),
                GITHUB_OUTPUT=str(output),
            ),
            capture_output=True,
            text=True,
        )
        if expected is None:
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(output.read_text(), "")
        else:
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(output.read_text(), f"required={expected}\n")

    def test_only_text_documentation_can_skip(self):
        self.commit(
            {
                "README.MD": b"intro",
                "docs/user guide.MdX": b"guide",
                "test/registered/notes\nwith newline.RST": b"notes",
            }
        )
        self.check_scope("false")
        self.check_scope("true", requested="true")
        self.check_scope(None, requested="")
        self.check_scope(None, requested="invalid")
        self.check_scope(None, base="missing-base")
        self.commit({"README.MD": b"updated"})
        self.check_scope("false")
        self.commit({"README.MD": None})
        self.check_scope("false")
        self.check_scope("true", base="HEAD")  # Empty diff.

    def test_any_other_path_requires_ppu(self):
        for path in (
            ".github/workflows/lint.yml",
            ".github/workflows/pr-title.yml",
            "scripts/ci/utils/unrelated_ci.py",
            "test/manual/helper.py",
            "test/registered/unit/fixture.json",
            "test/ppu/policy/model.yaml",
            "python/sglang/srt/managers/scheduler.py",
            "benchmark/bench_serving.py",
            "docs/image.png",
            "docs/guide.md.py",
            "docs/notes.txt",
            "CMakeLists.txt",
            "requirements.txt",
            "new-directory/unknown",
        ):
            with self.subTest(path=path):
                self.commit({path: b"content"})
                self.check_scope("true")
        self.commit({"README.md": b"intro", "tools/new.sh": b"script"})
        self.check_scope("true")

    def test_both_sides_of_renames_and_deletions_count(self):
        self.commit({"guide.md": b"content"})
        self.commit({"guide.md": None, "guide.rst": b"content"})
        self.check_scope("false")
        self.commit({"guide.rst": None, "tool.py": b"content"})
        self.check_scope("true")
        self.commit({"tool.py": None, "guide.md": b"content"})
        self.check_scope("true")
        self.commit({"tool.py": b"code"})
        self.commit({"tool.py": None})
        self.check_scope("true")

    def test_document_suffix_cannot_exempt_binary_or_special_files(self):
        self.commit({"image.md": b"binary\0data"})
        self.check_scope("true")
        self.commit({"image.md": None})
        self.check_scope("true")
        (self.repo / "link.md").symlink_to("target")
        self.commit({})
        self.check_scope("true")
        self.commit({"script.md": b"#!/bin/sh\n"})
        (self.repo / "script.md").chmod(0o755)
        self.commit({})
        self.check_scope("true")


if __name__ == "__main__":
    unittest.main()
