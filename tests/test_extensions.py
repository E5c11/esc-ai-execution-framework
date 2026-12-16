import unittest

from esc_exec.extensions import (
    API_VERSION,
    CORE,
    ContractError,
    RegistrationError,
    Registry,
    Stage,
    default_registry,
)
from esc_exec.procedures import IMPLEMENT, PROCEDURES, REPORT, VERIFY, procedure_for


def _hook(context):
    return None


class CoreRegistrationTests(unittest.TestCase):
    def test_the_core_registers_its_work_types_and_procedures_is_a_view_of_them(self) -> None:
        registry = default_registry()
        self.assertEqual(PROCEDURES, registry.procedures(CORE))
        self.assertEqual(
            set(PROCEDURES), {"investigate", "plan", "fix", "refactor", "feature", "job", "document"}
        )
        for name in ("investigate", "plan"):
            self.assertTrue(registry.work_types[name].read_only)
        self.assertFalse(registry.work_types["fix"].read_only)

    def test_core_names_are_bare_and_stages_are_the_module_constants(self) -> None:
        registry = default_registry()
        self.assertIs(registry.stages["verify"], VERIFY)
        self.assertEqual(registry.stage_sources["verify"], CORE)
        self.assertEqual(registry.stage_hooks, {})


class _Fixture(unittest.TestCase):
    """A fresh registry with a minimal core, so tests never touch the default one."""

    def setUp(self) -> None:
        self.registry = Registry()
        core = self.registry.api(CORE)
        for name, kind in (("route", "action"), ("implement", "action"), ("verify", "gate"), ("report", "action")):
            core.stage(name, kind, maps_to="test")
        core.work_type("feature", ["route", "implement", "verify", "report"])
        core.work_type("investigate", ["route", "report"], read_only=True)
        self.api = self.registry.api("acme")


class ExtensionRegistrationTests(_Fixture):
    def test_names_are_prefixed_and_bare_stage_names_resolve_own_then_core(self) -> None:
        self.assertEqual(self.api.api_version, API_VERSION)
        review = self.api.stage("review", "gate", after=_hook)
        self.assertEqual(review.name, "acme:review")
        work_type = self.api.work_type("audit", ["route", "implement", "verify", "review", "report"])
        self.assertEqual(work_type.name, "acme:audit")
        self.assertEqual(work_type.source, "acme")
        self.assertIs(work_type.stages[3], review)
        self.assertEqual(self.registry.procedure_for("acme:audit"), work_type.stages)
        self.assertIs(self.registry.stage_hooks["acme:review"].after, _hook)

    def test_another_extensions_stage_is_named_in_full(self) -> None:
        self.registry.api("other").stage("check", "gate", before=_hook)
        work_type = self.api.work_type("audit", ["route", "implement", "verify", "other:check", "report"])
        self.assertEqual(work_type.stages[3].name, "other:check")
        with self.assertRaises(ContractError):
            self.api.work_type("audit2", ["route", "implement", "verify", "check", "report"])

    def test_own_stage_shadows_nothing_in_the_core(self) -> None:
        self.api.stage("route", "action", before=_hook)  # acme:route, not a clash with the core's route
        self.assertIn("acme:route", self.registry.stages)
        work_type = self.api.work_type("audit", ["route", "implement", "verify", "report"])
        self.assertEqual(work_type.stages[0].name, "acme:route")

    def test_clashes_and_malformed_names_are_errors(self) -> None:
        self.api.stage("review", "gate", after=_hook)
        with self.assertRaises(RegistrationError):
            self.api.stage("review", "gate", after=_hook)
        with self.assertRaises(RegistrationError):
            self.api.stage("acme:review2", "gate", after=_hook)
        with self.assertRaises(RegistrationError):
            self.api.stage("Review", "gate", after=_hook)
        with self.assertRaises(RegistrationError):
            self.registry.api("Bad Name")
        with self.assertRaises(RegistrationError):
            self.registry.api(CORE).stage("verify", "gate")
        self.api.context_provider("rules", provide=_hook)
        with self.assertRaises(RegistrationError):
            self.api.context_provider("rules", provide=_hook)
        with self.assertRaises(RegistrationError):
            self.api.context_provider("other", provide="not callable")

    def test_extension_stages_need_behaviour_and_gates_are_fixed(self) -> None:
        with self.assertRaises(RegistrationError):
            self.api.stage("review", "gate")
        with self.assertRaises(RegistrationError):
            self.api.stage("review", "gate", interaction="variable", after=_hook)
        self.api.stage("ask", "question", interaction="variable", before=_hook)


class ContractTests(_Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.review = self.api.stage("review", "gate", after=_hook)

    def assertRefused(self, stages, read_only=False) -> None:
        with self.assertRaises(ContractError):
            self.api.work_type("audit", stages, read_only=read_only)
        self.assertNotIn("acme:audit", self.registry.work_types)

    def test_empty_repeated_or_unknown_stages_are_refused(self) -> None:
        self.assertRefused([])
        self.assertRefused(["route", "implement", "verify", "verify", "report"])
        self.assertRefused(["route", "implement", "verify", "nope", "report"])

    def test_an_unregistered_look_alike_stage_is_refused(self) -> None:
        fake_verify = Stage(name="verify", kind="gate", interaction="fixed", maps_to="mine")
        self.assertRefused(["route", "implement", fake_verify, "report"])

    def test_must_end_with_report(self) -> None:
        self.assertRefused(["route", "implement", "verify"])
        self.assertRefused(["route", "implement", "verify", "report", "review"])

    def test_a_write_work_type_needs_implement_then_verify(self) -> None:
        self.assertRefused(["route", "review", "report"])
        self.assertRefused(["route", "implement", "review", "report"])
        self.assertRefused(["route", "verify", "implement", "report"])

    def test_a_read_only_work_type_has_no_implement(self) -> None:
        self.assertRefused(["route", "implement", "verify", "report"], read_only=True)
        work_type = self.api.work_type("survey", ["route", self.review, "report"], read_only=True)
        self.assertTrue(work_type.read_only)


class ProcedureForTests(unittest.TestCase):
    def test_core_procedures_still_satisfy_the_contract_shape(self) -> None:
        for name, stages in PROCEDURES.items():
            self.assertIs(stages[-1], REPORT, name)
            if IMPLEMENT in stages:
                self.assertIn(VERIFY, stages[stages.index(IMPLEMENT):], name)
        self.assertEqual(procedure_for("fix"), PROCEDURES["fix"])


if __name__ == "__main__":
    unittest.main()
