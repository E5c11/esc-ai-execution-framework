"""Extension discovery, approval and loading (esc_exec.extension_loading), against real distributions written to a
temporary directory on sys.path, so importlib.metadata finds them exactly as it finds an installed package."""
import argparse
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from importlib import metadata
from pathlib import Path
from tempfile import TemporaryDirectory

from esc_exec.cli import _extensions_command
from esc_exec.extension_loading import (
    ExtensionError,
    api_compatible,
    approvals,
    code_fingerprint,
    disable,
    enable,
    installed,
    load_enabled,
    load_one,
    require_enabled_for,
    status,
    trial_registry,
)
from esc_exec.extensions import CORE, default_registry
from esc_exec.registry import add_route

GOOD = '''
ESC_AI_API = "1.0"

def _after(context):
    return None

def register(api):
    review = api.stage("review", "gate", after=_after)
    api.work_type("audit", ["route", "implement", "verify", review, "report"])
    api.context_provider("rules", provide=_after)
'''

BREAKS_CONTRACT = '''
ESC_AI_API = "1.0"

def _after(context):
    return None

def register(api):
    api.stage("review", "gate", after=_after)
    api.work_type("audit", ["route", "implement", "review", "report"])  # no verify after implement
'''


class _Installed(unittest.TestCase):
    """Writes distributions under a temp dir on sys.path; each test gets unique module names, because a module once
    imported stays in sys.modules."""

    counter = 0

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.site = self.root / "site"
        self.site.mkdir()
        sys.path.insert(0, str(self.site))
        self.registry_path = self.root / "config/system.yaml"
        for repository_id in ("content", "other"):
            (self.root / repository_id).mkdir()
            add_route(self.registry_path, "repositories", repository_id, self.root / repository_id)

    def tearDown(self) -> None:
        sys.path.remove(str(self.site))
        for name in [name for name in sys.modules if name.startswith("escext_")]:
            del sys.modules[name]
        self._tmp.cleanup()

    def install(self, name: str, source: str = GOOD, version: str = "0.1.0", package: str | None = None) -> str:
        _Installed.counter += 1
        module = f"escext_{_Installed.counter}"
        package = package or f"pkg-{module}"
        (self.site / module).mkdir()
        (self.site / module / "__init__.py").write_text(source)
        info = self.site / f"{package.replace('-', '_')}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n")
        (info / "entry_points.txt").write_text(f"[esc_ai.extensions]\n{name} = {module}:register\n")
        return module

    def available(self):
        return installed(metadata.distributions(path=[str(self.site)]))

    def one(self, name: str):
        return next(item for item in self.available() if item.name == name)


class DiscoveryAndPinningTests(_Installed):
    def test_installed_lists_without_importing(self) -> None:
        module = self.install("acme")
        item = self.one("acme")
        self.assertEqual((item.package, item.version, item.module), (f"pkg-{module}", "0.1.0", module))
        self.assertEqual(status(self.registry_path, item)[0], "not enabled")
        self.assertNotIn(module, sys.modules)

    def test_installed_but_not_enabled_is_never_imported_by_loading(self) -> None:
        module = self.install("acme")
        report = load_enabled(self.registry_path, trial_registry(), self.available())
        self.assertEqual((report.loaded, report.problems), ([], {}))
        self.assertNotIn(module, sys.modules)

    def test_enabled_extension_loads_and_a_code_change_unpins_it(self) -> None:
        module = self.install("acme")
        item = self.one("acme")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        self.assertEqual(status(self.registry_path, item)[0], "enabled")
        registry = trial_registry()
        report = load_enabled(self.registry_path, registry, self.available())
        self.assertEqual(report.loaded, ["acme"])
        self.assertIn("acme:audit", registry.work_types)
        self.assertIn("acme:rules", registry.context_providers)

        (self.site / module / "extra.py").write_text("X = 1\n")
        self.assertEqual(status(self.registry_path, item)[0], "changed")
        report = load_enabled(self.registry_path, trial_registry(), self.available())
        self.assertEqual(report.loaded, [])
        self.assertIn("changed", report.problems["acme"])

    def test_a_version_change_unpins_it(self) -> None:
        self.install("acme")
        item = self.one("acme")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        info = next(self.site.glob("*.dist-info"))
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {item.package}\nVersion: 0.2.0\n")
        self.assertEqual(status(self.registry_path, self.one("acme"))[0], "changed")

    def test_enable_refuses_code_that_changed_while_reviewed(self) -> None:
        module = self.install("acme")
        item = self.one("acme")
        seen = code_fingerprint(item)
        (self.site / module / "__init__.py").write_text(GOOD + "\n# edited\n")
        with self.assertRaises(ExtensionError):
            enable(self.registry_path, item, seen, ["content"])
        self.assertEqual(approvals(self.registry_path), {})

    def test_two_packages_claiming_one_name_load_neither(self) -> None:
        self.install("acme")
        self.install("acme", package="impostor")
        item = self.available()[0]
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        report = load_enabled(self.registry_path, trial_registry(), self.available())
        self.assertIn("more than one package", report.problems["acme"])

    def test_approvals_file_is_private(self) -> None:
        self.install("acme")
        item = self.one("acme")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        path = self.registry_path.parent / "extensions.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())["extensions"]["acme"]["repositories"], ["content"])


class PerRepositoryTests(_Installed):
    def test_only_named_repositories_and_the_core_everywhere(self) -> None:
        self.install("acme")
        item = self.one("acme")
        require_enabled_for(self.registry_path, CORE, "other")
        with self.assertRaises(ExtensionError):
            require_enabled_for(self.registry_path, "acme", "content")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        require_enabled_for(self.registry_path, "acme", "content")
        with self.assertRaises(ExtensionError):
            require_enabled_for(self.registry_path, "acme", "other")

    def test_reenabling_the_same_code_adds_repositories_and_disable_narrows(self) -> None:
        self.install("acme")
        item = self.one("acme")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        enable(self.registry_path, item, code_fingerprint(item), ["other"])
        self.assertEqual(approvals(self.registry_path)["acme"]["repositories"], ["content", "other"])
        self.assertEqual(disable(self.registry_path, "acme", ["other"]), "narrowed")
        self.assertEqual(approvals(self.registry_path)["acme"]["repositories"], ["content"])
        self.assertEqual(disable(self.registry_path, "acme"), "disabled")
        self.assertEqual(disable(self.registry_path, "acme"), "not enabled")

    def test_enable_needs_a_repository(self) -> None:
        self.install("acme")
        item = self.one("acme")
        with self.assertRaises(ExtensionError):
            enable(self.registry_path, item, code_fingerprint(item), [])


class LoadRulesTests(_Installed):
    def test_api_compatibility(self) -> None:
        self.assertTrue(api_compatible("1.0"))
        for required in ("2.0", "1.99", "0.9", "1", 1, None):
            self.assertFalse(api_compatible(required), required)

    def test_missing_or_newer_api_is_refused(self) -> None:
        self.install("old", GOOD.replace('ESC_AI_API = "1.0"', ""))
        self.install("new", GOOD.replace('"1.0"', '"1.9"'))
        for name in ("old", "new"):
            with self.assertRaises(ExtensionError):
                load_one(trial_registry(), self.one(name))

    def test_a_contract_failure_registers_nothing(self) -> None:
        self.install("acme", BREAKS_CONTRACT)
        registry = trial_registry()
        before = (dict(registry.stages), dict(registry.work_types))
        with self.assertRaises(ExtensionError) as caught:
            load_one(registry, self.one("acme"))
        self.assertIn("verify", str(caught.exception))
        self.assertEqual((dict(registry.stages), dict(registry.work_types)), before)
        self.assertNotIn("acme", registry.extensions)

    def test_an_import_error_is_reported_not_raised(self) -> None:
        self.install("acme", "raise RuntimeError('boom')\n")
        item = self.one("acme")
        enable(self.registry_path, item, code_fingerprint(item), ["content"])
        report = load_enabled(self.registry_path, trial_registry(), self.available())
        self.assertIn("boom", report.problems["acme"])

    def test_trial_loading_never_touches_escape_ais_registry(self) -> None:
        self.install("acme")
        load_one(trial_registry(), self.one("acme"))
        self.assertNotIn("acme:audit", default_registry().work_types)


class CommandTests(_Installed):
    def run_command(self, argv_namespace, answer="", interactive=True):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = _extensions_command(argv_namespace, self.registry_path, ask=lambda prompt: answer,
                                       interactive=interactive, available=self.available())
        return code, buffer.getvalue()

    def enable_args(self, name="acme", repositories=("content",)):
        return argparse.Namespace(extensions_command="enable", name=name, repository=list(repositories))

    def test_list_shows_installed_and_state(self) -> None:
        self.install("acme")
        code, out = self.run_command(argparse.Namespace(extensions_command=None))
        self.assertEqual(code, 0)
        self.assertRegex(out, r"acme\s+NOT ENABLED")

    def test_enable_needs_a_terminal_and_the_typed_name(self) -> None:
        self.install("acme")
        code, out = self.run_command(self.enable_args(), answer="acme", interactive=False)
        self.assertEqual(code, 3)
        self.assertIn("interactive terminal", out)
        code, _ = self.run_command(self.enable_args(), answer="yes")
        self.assertEqual(code, 3)
        self.assertEqual(approvals(self.registry_path), {})
        code, out = self.run_command(self.enable_args(), answer="acme")
        self.assertEqual(code, 0, out)
        self.assertIn("ENABLED    acme for content", out)

    def test_enable_refuses_unregistered_repositories_and_contract_breakers(self) -> None:
        self.install("acme", BREAKS_CONTRACT)
        code, out = self.run_command(self.enable_args(repositories=("nowhere",)), answer="acme")
        self.assertEqual(code, 2)
        code, out = self.run_command(self.enable_args(), answer="acme")
        self.assertEqual(code, 3)
        self.assertIn("NOT ENABLED", out)
        self.assertEqual(approvals(self.registry_path), {})

    def test_disable(self) -> None:
        self.install("acme")
        self.run_command(self.enable_args(), answer="acme")
        code, out = self.run_command(argparse.Namespace(extensions_command="disable", name="acme", repository=[]))
        self.assertIn("DISABLED", out)
        self.assertEqual(approvals(self.registry_path), {})


if __name__ == "__main__":
    unittest.main()


class RequirementTests(unittest.TestCase):
    def test_parse_and_satisfy(self) -> None:
        from esc_exec.extension_loading import parse_requirement

        self.assertTrue(parse_requirement("acme").satisfied_by("0.0.1"))
        self.assertTrue(parse_requirement("acme>=1.2").satisfied_by("1.2.0"))
        self.assertTrue(parse_requirement("acme >= 1.2").satisfied_by("1.10"))
        self.assertFalse(parse_requirement("acme>=1.2").satisfied_by("1.1.9"))
        self.assertTrue(parse_requirement("acme==1.2").satisfied_by("1.2.0"))
        self.assertFalse(parse_requirement("acme==1.2").satisfied_by("1.2.1"))
        self.assertFalse(parse_requirement("acme>=1.2").satisfied_by("1.2rc1"))
        for bad in ("Acme", "acme>1", "acme>=x", "", 3, None, "acme:audit"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_requirement(bad)


class RepositoryDeclarationTests(_Installed):
    def blockers(self, declared, work_type="acme:audit", registry=None, context_kinds=()):
        from esc_exec.extension_loading import extension_blockers

        return extension_blockers(self.registry_path, registry or trial_registry(), "content", declared, work_type,
                                  self.available(), context_kinds=context_kinds)

    def enable(self, name, repositories=("content",)):
        item = self.one(name)
        enable(self.registry_path, item, code_fingerprint(item), list(repositories))

    def test_nothing_declared_and_a_core_work_type_is_clear(self) -> None:
        self.assertEqual(self.blockers(None, "feature"), [])

    def test_a_declared_extension_must_be_installed_enabled_here_and_new_enough(self) -> None:
        self.assertIn("no installed package", self.blockers(["acme"])[0])
        self.install("acme", version="1.0.0")
        self.assertIn("not enabled", self.blockers(["acme"])[0])
        self.enable("acme", ["other"])
        self.assertIn("not enabled for `content`", self.blockers(["acme"])[0])
        self.enable("acme", ["content"])
        self.assertEqual(self.blockers(["acme"]), [])
        self.assertIn("installed is", self.blockers(["acme>=1.1"])[0])

    def test_a_declared_extension_a_run_does_not_use_is_not_checked(self) -> None:
        self.assertEqual(self.blockers(["acme"], "feature"), [])  # not even installed here
        self.install("acme")
        self.assertEqual(self.blockers(["acme"], "feature"), [])  # installed, not enabled

    def test_an_extension_context_kind_uses_the_extension(self) -> None:
        self.install("acme")
        self.assertIn("context kind `acme:rules`", self.blockers([], "feature", context_kinds=["acme:rules"])[0])
        self.assertIn("not enabled", self.blockers(["acme"], "feature", context_kinds=["acme:rules"])[0])
        self.enable("acme")
        self.assertEqual(self.blockers(["acme"], "feature", context_kinds=["command", "acme:rules"]), [])

    def test_a_declared_extension_that_fails_to_load_blocks(self) -> None:
        self.install("acme", BREAKS_CONTRACT)
        self.enable("acme")
        self.assertIn("verify", self.blockers(["acme"])[0])

    def test_an_extension_work_type_needs_its_extension_declared(self) -> None:
        self.install("acme")
        self.enable("acme")
        registry = trial_registry()
        self.assertIn("does not declare", self.blockers([], "acme:audit", registry)[0])
        self.assertEqual(self.blockers(["acme"], "acme:audit", registry), [])
        self.assertIn("no work type", self.blockers(["acme"], "acme:nothing", registry)[0])

    def test_a_malformed_declaration_blocks(self) -> None:
        self.assertIn("not an extension requirement", self.blockers(["Acme!"])[0])


class ExtensionWorkTypeTests(_Installed):
    def test_contracts_accept_a_prefixed_work_type_and_still_refuse_nonsense(self) -> None:
        from esc_exec.contracts import validate_contract
        from esc_exec.yaml_io import write_yaml

        def messages(work_type):
            path = self.root / "task.yaml"
            write_yaml(path, {"schema_version": 1, "task": {
                "id": "t-1", "title": "t", "repository": "content", "objective": "o", "status": "ready",
                "work_type": work_type, "completion_conditions": ["c"]}})
            return " ".join(validate_contract("task", path).messages)

        self.assertNotIn("work_type", messages("acme:audit"))
        self.assertIn("work_type", messages("knitting"))
        self.assertIn("work_type", messages("Acme:Audit"))

    def test_a_read_only_extension_work_type_is_read_only_once_loaded(self) -> None:
        from esc_exec import extension_loading
        from esc_exec.read_only import is_read_only

        self.install("acme", GOOD.replace(
            "    api.context_provider", '    api.work_type("survey", ["route", review, "report"], read_only=True)\n'
                                       "    api.context_provider"))
        registry = default_registry()
        saved = extension_loading._snapshot(registry)
        try:
            self.assertFalse(is_read_only("acme:survey"))
            load_one(registry, self.one("acme"))
            self.assertTrue(is_read_only("acme:survey"))
            self.assertFalse(is_read_only("acme:audit"))
        finally:
            extension_loading._restore(registry, saved)

    def test_the_repository_manifest_validates_extensions(self) -> None:
        from esc_exec.manifests import _extensions_errors

        self.assertEqual(_extensions_errors({}), [])
        self.assertEqual(_extensions_errors({"extensions": ["acme", "other>=1.2"]}), [])
        self.assertEqual(len(_extensions_errors({"extensions": ["acme", "Nope!"]})), 1)
        self.assertEqual(len(_extensions_errors({"extensions": "acme"})), 1)
