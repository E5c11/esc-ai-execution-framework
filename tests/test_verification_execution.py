from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest

from esc_exec.contracts import validate_contract
from esc_exec.model import ManifestState
from esc_exec.verification_execution import classify_failure, engine_command, execute_verification_plan


def _ok_command() -> list[str]:
    return [sys.executable, "-c", "import sys; sys.exit(0)"]


def _failing_command() -> list[str]:
    return [sys.executable, "-c", "import sys; sys.exit(1)"]


def _plan(gates: list[dict]) -> dict:
    return {
        "schema_version": 1,
        "task_id": "task-index-review",
        "profiles": [],
        "strategy": {"order": ["focused", "component", "impact", "final"], "stop_on_failure": True},
        "impact": {"graph": "esc-dependencies.json", "source_components": [], "consumer_components": []},
        "gates": gates,
    }


class EngineCommandTests(unittest.TestCase):
    def test_esc_exec_runs_with_the_interpreter_running_the_engine(self):
        import sys
        self.assertEqual(
            [sys.executable, "-m", "esc_exec", "architecture", "check", "."],
            engine_command(["esc-exec", "architecture", "check", "."]),
        )

    def test_any_other_command_is_left_alone(self):
        self.assertEqual(["npm", "run", "lint"], engine_command(["npm", "run", "lint"]))
        self.assertEqual([], engine_command([]))


class ExecuteVerificationPlanTests(unittest.TestCase):
    def test_all_gates_pass_produces_valid_result(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {"id": "component", "status": "ready", "checks": [{"id": "content-tests", "command": _ok_command()}]},
            {"id": "impact", "status": "ready", "checks": [{"id": "recommendations-tests", "command": _ok_command()}]},
            {"id": "final", "status": "ready", "checks": [{"id": "repository-tests", "command": _ok_command()}]},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-1"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertEqual("passed", document["status"])
            outcomes = {gate["id"]: gate["outcome"] for gate in document["gates"]}
            self.assertEqual(
                {"focused": "skipped", "component": "completed", "impact": "completed", "final": "completed"},
                outcomes,
            )
            for gate in document["gates"][1:]:
                check = gate["checks"][0]
                self.assertEqual("passed", check["status"])
                self.assertEqual(0, check["exit_code"])
                self.assertIsInstance(check["duration_ms"], int)
                self.assertTrue((workspace / check["stdout_path"]).is_file())
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_scoped_npm_component_ids_get_flat_log_files(self):
        """A check id built from an npm scoped package name (`@scope/name-typecheck`) used to name a log file
        inside a missing `component-@scope/` directory, and verification crashed with FileNotFoundError."""
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {"id": "component", "status": "ready", "checks": [
                {"id": "@example/domain-typecheck", "command": _ok_command()},
                {"id": "@example/server-typecheck", "command": _ok_command()},
            ]},
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-1"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertEqual("passed", document["status"])
            checks = document["gates"][1]["checks"]
            paths = [workspace / check["stdout_path"] for check in checks]
            self.assertTrue(all(path.is_file() for path in paths))
            self.assertTrue(all(path.parent == run_dir / "logs" for path in paths))
            self.assertEqual(2, len({path.name for path in paths}))
            self.assertIn("%40example%2Fdomain-typecheck", paths[0].name)

    def test_failure_stops_remaining_gates_and_checks(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [
                    {"id": "first", "command": _failing_command()},
                    {"id": "second", "command": _ok_command()},
                ],
            },
            {"id": "impact", "status": "ready", "checks": [{"id": "recommendations-tests", "command": _ok_command()}]},
            {"id": "final", "status": "ready", "checks": [{"id": "repository-tests", "command": _ok_command()}]},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-2"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertEqual("failed", document["status"])
            gates_by_id = {gate["id"]: gate for gate in document["gates"]}
            component_checks = {check["id"]: check for check in gates_by_id["component"]["checks"]}
            self.assertEqual("failed", component_checks["first"]["status"])
            self.assertEqual(1, component_checks["first"]["exit_code"])
            self.assertEqual("not-run", component_checks["second"]["status"])
            self.assertIsNone(component_checks["second"]["exit_code"])
            self.assertEqual("not-run", gates_by_id["impact"]["outcome"])
            self.assertEqual("not-run", gates_by_id["impact"]["checks"][0]["status"])
            self.assertEqual("not-run", gates_by_id["final"]["outcome"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_failed_check_is_annotated_with_a_failure_category(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component", "status": "ready",
                "checks": [{
                    "id": "first",
                    "command": [sys.executable, "-c", "import sys; sys.stderr.write('Connection refused'); sys.exit(1)"],
                }],
            },
            {"id": "impact", "status": "ready", "checks": []},
            {"id": "final", "status": "ready", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-category"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("failed", check["status"])
            self.assertEqual("connectivity", check["failure_category"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_passed_check_has_no_failure_category(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {"id": "component", "status": "ready", "checks": [{"id": "first", "command": _ok_command()}]},
            {"id": "impact", "status": "ready", "checks": []},
            {"id": "final", "status": "ready", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-clean"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertIsNone(document["gates"][1]["checks"][0]["failure_category"])

    def test_input_required_gate_is_skipped_not_executed(self):
        plan = _plan([
            {
                "id": "focused",
                "status": "input-required",
                "checks": [{"id": "content-focused-tests", "command": ["./gradlew", "test", "--tests", "{test_filter}"], "requires": ["test_filter"]}],
            },
            {"id": "component", "status": "ready", "checks": [{"id": "content-tests", "command": _ok_command()}]},
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "ready", "checks": [{"id": "repository-tests", "command": _ok_command()}]},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-3"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertEqual("passed", document["status"])
            gates_by_id = {gate["id"]: gate for gate in document["gates"]}
            self.assertEqual("skipped", gates_by_id["focused"]["outcome"])
            self.assertEqual("skipped", gates_by_id["focused"]["checks"][0]["status"])
            self.assertIsNone(gates_by_id["focused"]["checks"][0]["exit_code"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_missing_executable_surfaces_as_error_not_a_crash(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {"id": "component", "status": "ready", "checks": [{"id": "content-tests", "command": ["esc-ai-nonexistent-binary-xyz"]}]},
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "ready", "checks": [{"id": "repository-tests", "command": _ok_command()}]},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-4"
            document = execute_verification_plan(plan, workspace, run_dir)
            self.assertEqual("failed", document["status"])
            gates_by_id = {gate["id"]: gate for gate in document["gates"]}
            check = gates_by_id["component"]["checks"][0]
            self.assertEqual("error", check["status"])
            self.assertIsNone(check["exit_code"])
            self.assertEqual("not-run", gates_by_id["final"]["outcome"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_timeout_surfaces_as_error(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [{"id": "content-tests", "command": [sys.executable, "-c", "import time; time.sleep(5)"]}],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            run_dir = workspace / ".esc-ai" / "runs" / "run-5"
            document = execute_verification_plan(plan, workspace, run_dir, timeout_seconds=1)
            self.assertEqual("failed", document["status"])
            gates_by_id = {gate["id"]: gate for gate in document["gates"]}
            check = gates_by_id["component"]["checks"][0]
            self.assertEqual("error", check["status"])
            self.assertIsNone(check["exit_code"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def _write_report_profile(self, workspace: Path) -> None:
        (workspace / "esc-report-profile.yaml").write_text(
            "schema_version: 1\nprofile:\n  id: p\n  format: junit-xml\n"
            "limits:\n  max_failures: 10\n  max_message_chars: 200\n",
            encoding="utf-8",
        )

    def test_report_glob_match_is_summarized_and_referenced(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [{
                    "id": "content-tests",
                    "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_report_profile(workspace)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "TEST-A.xml").write_text(
                '<testsuite><testcase classname="A" name="ok"/></testsuite>', encoding="utf-8",
            )
            run_dir = workspace / ".esc-ai" / "runs" / "run-report-1"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("passed", check["status"])
            self.assertIsNotNone(check["report_path"])
            self.assertTrue((workspace / check["report_path"]).is_file())
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def _write_coverage_profile(self, workspace: Path, threshold=None) -> None:
        limits = "  counter_type: LINE\n" + (f"  threshold: {threshold}\n" if threshold is not None else "")
        (workspace / "esc-coverage-report-profile.yaml").write_text(
            f"schema_version: 1\nprofile:\n  id: p\n  format: coverage-xml\nlimits:\n{limits}",
            encoding="utf-8",
        )

    def test_coverage_check_below_threshold_overrides_a_passing_exit_code(self):
        """
        plan/done/coverage-threshold-enforcement.md: the report-generation
        command itself exits 0 regardless of coverage level -- this is the
        real enforcement.
        """
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component", "status": "ready",
                "checks": [{
                    "id": "content-coverage", "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-coverage-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_coverage_profile(workspace, threshold=90)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "report.xml").write_text(
                '<report name="s"><counter type="LINE" missed="20" covered="80"/></report>', encoding="utf-8",
            )
            run_dir = workspace / ".esc-ai" / "runs" / "run-coverage-1"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("failed", check["status"])
            self.assertEqual(0, check["exit_code"])  # the command itself succeeded
            self.assertEqual("coverage-threshold", check["failure_category"])
            self.assertIsNotNone(check["report_path"])
            self.assertEqual("failed", document["status"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_coverage_check_meeting_threshold_stays_passed(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component", "status": "ready",
                "checks": [{
                    "id": "content-coverage", "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-coverage-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_coverage_profile(workspace, threshold=50)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "report.xml").write_text(
                '<report name="s"><counter type="LINE" missed="20" covered="80"/></report>', encoding="utf-8",
            )
            run_dir = workspace / ".esc-ai" / "runs" / "run-coverage-2"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("passed", check["status"])
            self.assertIsNone(check["failure_category"])
            self.assertEqual("passed", document["status"])

    def test_report_glob_aggregates_multiple_matches(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [{
                    "id": "content-tests",
                    "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_report_profile(workspace)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "TEST-A.xml").write_text(
                '<testsuite><testcase classname="A" name="ok"/></testsuite>', encoding="utf-8",
            )
            (reports_dir / "TEST-B.xml").write_text(
                '<testsuite><testcase classname="B" name="broke"><failure message="x"/></testcase></testsuite>',
                encoding="utf-8",
            )
            run_dir = workspace / ".esc-ai" / "runs" / "run-report-2"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            import json
            summary = json.loads((workspace / check["report_path"]).read_text(encoding="utf-8"))
            self.assertEqual(2, summary["totals"]["tests"])
            self.assertEqual(1, summary["totals"]["failed"])

    def test_report_glob_with_no_matches_leaves_report_path_null(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [{
                    "id": "content-tests",
                    "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_report_profile(workspace)
            run_dir = workspace / ".esc-ai" / "runs" / "run-report-3"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("passed", check["status"])
            self.assertIsNone(check["report_path"])

    def test_malformed_report_does_not_crash_run(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {
                "id": "component",
                "status": "ready",
                "checks": [{
                    "id": "content-tests",
                    "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_report_profile(workspace)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "TEST-A.xml").write_text("not valid xml <<<", encoding="utf-8")
            run_dir = workspace / ".esc-ai" / "runs" / "run-report-4"
            document = execute_verification_plan(plan, workspace, run_dir)
            check = document["gates"][1]["checks"][0]
            self.assertEqual("passed", check["status"])
            self.assertIsNone(check["report_path"])
            result = validate_contract("verification-result", run_dir / "verification-result.json")
            self.assertEqual(ManifestState.VALID, result.state, result.messages)

    def test_report_not_located_for_not_run_or_skipped_checks(self):
        plan = _plan([
            {
                "id": "focused",
                "status": "input-required",
                "checks": [{
                    "id": "x", "command": ["./gradlew", "test", "--tests", "{f}"], "requires": ["f"],
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {
                "id": "component",
                "status": "ready",
                "checks": [{
                    "id": "first", "command": _failing_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }, {
                    "id": "second", "command": _ok_command(),
                    "report": {"glob": "reports/*.xml", "profile": "esc-report-profile.yaml"},
                }],
            },
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as temp:
            workspace = Path(temp)
            self._write_report_profile(workspace)
            reports_dir = workspace / "reports"
            reports_dir.mkdir()
            (reports_dir / "TEST-A.xml").write_text(
                '<testsuite><testcase classname="A" name="ok"/></testsuite>', encoding="utf-8",
            )
            run_dir = workspace / ".esc-ai" / "runs" / "run-report-5"
            document = execute_verification_plan(plan, workspace, run_dir)
            focused_check = document["gates"][0]["checks"][0]
            self.assertEqual("skipped", focused_check["status"])
            self.assertIsNone(focused_check["report_path"])
            component_checks = {c["id"]: c for c in document["gates"][1]["checks"]}
            self.assertEqual("failed", component_checks["first"]["status"])
            self.assertIsNotNone(component_checks["first"]["report_path"])
            self.assertEqual("not-run", component_checks["second"]["status"])
            self.assertIsNone(component_checks["second"]["report_path"])

    def test_run_dir_outside_workspace_root_is_rejected(self):
        plan = _plan([
            {"id": "focused", "status": "not-applicable", "checks": []},
            {"id": "component", "status": "ready", "checks": [{"id": "content-tests", "command": _ok_command()}]},
            {"id": "impact", "status": "not-applicable", "checks": []},
            {"id": "final", "status": "not-applicable", "checks": []},
        ])
        with TemporaryDirectory() as workspace_temp, TemporaryDirectory() as run_temp:
            with self.assertRaises(ValueError):
                execute_verification_plan(plan, Path(workspace_temp), Path(run_temp))


class ClassifyFailureTests(unittest.TestCase):
    def test_dependency_resolution_from_401(self):
        self.assertEqual(
            "dependency-resolution",
            classify_failure("", "Could not GET 'https://maven.pkg.github.com/...': Received status code 401"),
        )

    def test_connectivity_from_connection_refused(self):
        self.assertEqual("connectivity", classify_failure("", "java.net.ConnectException: Connection refused"))

    def test_compile_error_from_cannot_find_symbol(self):
        self.assertEqual("compile-error", classify_failure("", "MyFile.java:10: error: cannot find symbol"))

    def test_assertion_from_assertion_error(self):
        self.assertEqual("assertion", classify_failure("", "org.opentest4j.AssertionFailedError: AssertionError"))

    def test_unmatched_output_is_other(self):
        self.assertEqual("other", classify_failure("some ordinary output", "some ordinary error"))

    def test_dependency_resolution_takes_priority_over_generic_patterns(self):
        # A 401 from a registry often also contains generic noise -- the most
        # specific category (the one named in the dogfooding finding this
        # implements) must win, not whichever pattern happens to be checked last.
        self.assertEqual(
            "dependency-resolution",
            classify_failure("", "Execution failed for task ':compileKotlin'.\nReceived status code 401"),
        )

    def test_a_test_named_after_an_http_status_is_not_a_dependency_failure(self):
        # Regression (ampm-backend, 2026-09-01): a real Postgres ConnectException was classified as
        # dependency-resolution only because a failing HTTP test's *name* contained "401" -- no
        # dependency fetch failed anywhere in the log. A bare 401/403/"Unauthorized" must not match;
        # only Gradle's own "status code 40x" wording does.
        log = (
            "GET portal promo-destinations returns 401 when unauthenticated() FAILED\n"
            "java.net.ConnectException: Connection refused"
        )
        self.assertEqual("connectivity", classify_failure("", log))
        self.assertEqual("other", classify_failure("", "the response was 403 Forbidden or Unauthorized, as asserted"))
        self.assertEqual("dependency-resolution", classify_failure("", "Received status code 403 from server: Forbidden"))


if __name__ == "__main__":
    unittest.main()
