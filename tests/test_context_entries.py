"""A task's `context:` entries (esc_exec.context_entries, esc_exec.context_providers): checked, provided, recorded,
put in every adapter's real prompt, and part of the command surface the operator approves."""
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from esc_exec.claude_code_adapter import ClaudeCodeAdapter
from esc_exec.codex_adapter import CodexAdapter
from esc_exec.context_entries import (
    MAX_ENTRY_CHARS,
    ContextError,
    ResolvedEntry,
    entry_blockers,
    manifest_errors,
    prompt_lines,
)
from esc_exec.context_providers import resolve
from esc_exec.extensions import CORE, Registry
from esc_exec.indexing import generate_indexes
from esc_exec.manifests import repository_manifest_path
from esc_exec.opencode_adapter import OpenCodeAdapter
from esc_exec.trust import command_surface, describe_surface, fingerprint
from esc_exec.yaml_io import load_yaml, write_yaml
import tests.test_claude_code_adapter as claude_tests
import tests.test_root_cause as root_cause_tests
from tests.test_claude_code_adapter import FakeClaudeCodeClient, _register_trusted

PY = sys.executable
MANIFEST = {"context_commands": [
    {"id": "rules", "command": [PY, "-c", "import json,sys; print(json.dumps({'args': sys.argv[1:]}))"]},
    {"id": "text", "command": [PY, "-c", "print('not json')"]},
    {"id": "fails", "command": [PY, "-c", "import sys; sys.stderr.write('bad subject'); sys.exit(4)"]},
    {"id": "huge", "command": [PY, "-c", f"import json; print(json.dumps('x' * {MAX_ENTRY_CHARS + 1}))"]},
]}


def _registry_with_provider(provide):
    registry = Registry()
    registry.api(CORE)
    registry.api("acme").context_provider("rules", provide=provide)
    return registry


class ManifestTests(unittest.TestCase):
    def test_context_commands_are_validated(self) -> None:
        self.assertEqual(manifest_errors({}), [])
        self.assertEqual(manifest_errors(MANIFEST), [])
        self.assertEqual(len(manifest_errors({"context_commands": "rules"})), 1)
        bad = {"context_commands": [{"id": "Rules", "command": ["x"]}, {"id": "a", "command": []},
                                    {"id": "b", "command": ["x"]}, {"id": "b", "command": ["y"]}]}
        self.assertEqual(len(manifest_errors(bad)), 3)


class BlockerTests(unittest.TestCase):
    def blockers(self, entries, registry=None):
        return entry_blockers({"context": entries}, MANIFEST, registry or Registry())

    def test_none_is_fine(self) -> None:
        self.assertEqual(entry_blockers({}, {}, Registry()), [])

    def test_good_entries_pass(self) -> None:
        registry = _registry_with_provider(lambda request: {})
        entries = [{"id": "rules", "kind": "command", "command": "rules", "args": ["--subject", "physics"]},
                   {"id": "checks", "kind": "acme:rules", "params": {"paper": "p1"}, "description": "Checks"}]
        self.assertEqual(self.blockers(entries, registry), [])

    def test_what_is_refused(self) -> None:
        cases = {
            "not one of the repository's context_commands": [{"id": "a", "kind": "command", "command": "nope"}],
            "args must be": [{"id": "a", "kind": "command", "command": "rules", "args": "--x"}],
            "no loaded extension": [{"id": "a", "kind": "acme:rules"}],
            "kind must be": [{"id": "a", "kind": "shell", "run": "cat /etc/passwd"}],
            "used twice": [{"id": "a", "kind": "command", "command": "rules"}] * 2,
            "needs an id": [{"kind": "command", "command": "rules"}],
        }
        for expected, entries in cases.items():
            with self.subTest(expected):
                self.assertIn(expected, " ".join(self.blockers(entries)))
        self.assertEqual(entry_blockers({"context": "rules"}, MANIFEST, Registry()), ["task context must be a list of entries"])


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def resolve(self, entries, registry=None):
        return resolve({"context": entries}, MANIFEST, registry or Registry(), self.root, self.root / "context")

    def test_a_command_runs_with_its_args_and_is_recorded(self) -> None:
        [entry] = self.resolve([{"id": "rules", "kind": "command", "command": "rules", "args": ["--subject", "physics"],
                                 "description": "The rules"}])
        self.assertEqual(json.loads(entry.text), {"args": ["--subject", "physics"]})
        record = json.loads((self.root / "context" / "rules.json").read_text())
        self.assertEqual(record["value"], {"args": ["--subject", "physics"]})
        self.assertEqual(entry.description, "The rules")

    def test_command_failures_name_the_entry(self) -> None:
        for command, expected in (("text", "did not print JSON"), ("fails", "exited 4"), ("huge", "over the")):
            with self.subTest(command):
                with self.assertRaises(ContextError) as caught:
                    self.resolve([{"id": command, "kind": "command", "command": command}])
                self.assertIn(expected, str(caught.exception))
                self.assertIn(f"`{command}`", str(caught.exception))

    def test_an_extension_provider_gets_its_params_and_the_task(self) -> None:
        seen = []
        registry = _registry_with_provider(lambda request: seen.append(request) or ["rule-1", "rule-2"])
        [entry] = self.resolve([{"id": "checks", "kind": "acme:rules", "params": {"paper": "p1"}}], registry)
        self.assertEqual(json.loads(entry.text), ["rule-1", "rule-2"])
        self.assertEqual((seen[0].params, seen[0].entry_id, seen[0].repository), ({"paper": "p1"}, "checks", self.root))
        self.assertIn("context", seen[0].task)

    def test_a_failing_or_unserialisable_provider_is_a_context_error(self) -> None:
        def boom(request):
            raise KeyError("paper")
        for provide in (boom, lambda request: {1, 2}):
            with self.assertRaises(ContextError):
                self.resolve([{"id": "checks", "kind": "acme:rules"}], _registry_with_provider(provide))

    def test_blockers_stop_resolution_before_anything_runs(self) -> None:
        with self.assertRaises(ContextError):
            self.resolve([{"id": "a", "kind": "command", "command": "nope"}])
        self.assertFalse((self.root / "context").exists())


class PromptTests(unittest.TestCase):
    ENTRIES = [ResolvedEntry("rules", "command", "The rules", '{"ECHO-01": "must"}')]

    def test_lines(self) -> None:
        self.assertEqual(prompt_lines([]), [])
        text = "\n".join(prompt_lines(self.ENTRIES))
        self.assertIn("--- context `rules`: The rules ---", text)
        self.assertIn('{"ECHO-01": "must"}', text)

    def test_every_adapter_puts_it_in_the_real_prompt(self) -> None:
        context = root_cause_tests.AgentSeesTheRootCauseTests.CONTEXT
        with TemporaryDirectory() as temp:
            repository = Path(temp)
            prompts = {
                "claude": ClaudeCodeAdapter(None, repository / "r.yaml")._prompt(context, ["Read"], repository, self.ENTRIES),
                "codex": CodexAdapter(None, repository / "r.yaml")._prompt(context, "read-only", repository, self.ENTRIES),
                "opencode": OpenCodeAdapter._prompt(context, {"read": True, "edit": False, "bash": False, "webfetch": False}, repository, self.ENTRIES),
            }
        for name, prompt in prompts.items():
            with self.subTest(adapter=name):
                self.assertIn('{"ECHO-01": "must"}', prompt)


class EndToEndTests(unittest.TestCase):
    def test_a_task_context_command_reaches_the_claude_prompt_and_the_run_record(self) -> None:
        examples = Path(__file__).parents[1] / "examples/contracts"
        with TemporaryDirectory() as temp:
            root = Path(temp)
            registry = root / "registry.yaml"
            repository = claude_tests.ClaudeCodeAdapterTests._repository(root)
            manifest = load_yaml(repository_manifest_path(repository))
            manifest["context_commands"] = MANIFEST["context_commands"][:1]
            write_yaml(repository_manifest_path(repository), manifest)
            generate_indexes(repository)
            _register_trusted(registry, "ampm-backend", repository)
            task = load_yaml(examples / "task.yaml")
            task["context"] = [{"id": "rules", "kind": "command", "command": "rules", "args": ["--paper", "p1"]}]
            task_path = root / "task.yaml"
            write_yaml(task_path, task)
            client = FakeClaudeCodeClient()
            run_dir = ClaudeCodeAdapter(client, registry).execute(
                task_path, examples / "workspace.yaml", examples / "adapter-claude-code.yaml", examples / "policy.yaml",
            )
            self.assertIn('"--paper"', client.prompts[0])
            self.assertTrue((run_dir / "context" / "rules.json").is_file())


class TrustSurfaceTests(unittest.TestCase):
    def test_context_commands_are_approved_like_any_command_and_absent_ones_change_nothing(self) -> None:
        with TemporaryDirectory() as temp:
            repository = claude_tests.ClaudeCodeAdapterTests._repository(Path(temp))
            before = command_surface(repository)
            self.assertNotIn("context_commands", before)
            manifest = load_yaml(repository_manifest_path(repository))
            manifest["context_commands"] = [{"id": "rules", "command": ["node", "tools/rules/select.js"]}]
            write_yaml(repository_manifest_path(repository), manifest)
            after = command_surface(repository)
            self.assertNotEqual(fingerprint(before), fingerprint(after))
            self.assertIn("rules: node tools/rules/select.js", "\n".join(describe_surface(after)))


if __name__ == "__main__":
    unittest.main()
