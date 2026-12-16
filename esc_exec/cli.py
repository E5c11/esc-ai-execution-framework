from __future__ import annotations

import argparse
import io
import platform
import sys
import time
from pathlib import Path

import segno

from esc_exec.adapters import detect_build_system
from esc_exec.architecture import check_architecture, generate_architecture_profile
from esc_exec.architecture_templates import TEMPLATES
from esc_exec.bridge import forget_machine, load_machine, save_machine
from esc_exec.bridge_relay import RelayError, ask_phone_to_trust, start_pairing, wait_for_pairing
from esc_exec.checkpoints import create_checkpoint, inspect_checkpoint, update_checkpoint
from esc_exec.contracts import CONTRACT_FORMATS, validate_contract, validate_contract_set
from esc_exec.dependencies import analyze_impact, generate_dependency_graph, validate_dependency_graph
from esc_exec.extension_loading import (
    ExtensionError,
    code_fingerprint,
    disable,
    enable,
    find,
    installed,
    load_one,
    status,
    trial_registry,
)
from esc_exec.extensions import API_VERSION
from esc_exec.indexing import generate_indexes, match_components, validate_indexes
from esc_exec.json_io import load_json, write_json
from esc_exec.lint_config import TEMPLATES as LINT_TEMPLATES
from esc_exec.lint_config import lint_coverage_table, write_eslint_config
from esc_exec.manifests import overall_exit_code, validate_repository
from esc_exec.measurement import compare_efficiency
from esc_exec.onboarding import MANIFEST_GENERATORS, analyze_repository, apply_onboarding_answers
from esc_exec.opencode_adapter import OpenCodeAdapter, OpenCodeClient, OpenCodeError
from esc_exec.registry import (
    add_ecosystem,
    add_route,
    default_registry_path,
    ecosystem_members,
    migrate_legacy_registry,
    read_registry,
    resolve_route,
    sandbox_settings,
    validate_registry,
)
from esc_exec.reporting import summarize_junit
from esc_exec.sandbox import SandboxError, home_group, prune_groups, sandbox_root, sandbox_usage
from esc_exec.task_context import build_task_context, build_verification_plan, generate_verification_profile
from esc_exec.trust import UntrustedRepositoryError, approve, approved_record, revoke, trust_status
from esc_exec.verification_execution import DEFAULT_TIMEOUT_SECONDS, execute_verification_plan


def _registry_path(raw: str | None) -> Path:
    return Path(raw).expanduser() if raw else default_registry_path()


def _print_result(result) -> None:
    print(f"{result.state.value:<10} {result.path}")
    for message in result.messages:
        print(f"  - {message}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="esc-exec")
    parser.add_argument("--registry", help="Override the machine-local route registry path")
    subcommands = parser.add_subparsers(dest="command", required=True)

    route = subcommands.add_parser("route", help="Manage machine-local repository/framework routes")
    route_commands = route.add_subparsers(dest="route_command", required=True)
    route_add = route_commands.add_parser("add")
    route_add.add_argument("kind", choices=("repository", "framework"))
    route_add.add_argument("id")
    route_add.add_argument("path", type=Path)
    route_resolve = route_commands.add_parser("resolve")
    route_resolve.add_argument("kind", choices=("repository", "framework"))
    route_resolve.add_argument("id")
    route_commands.add_parser("list")
    route_commands.add_parser("validate")
    route_ecosystem = route_commands.add_parser("ecosystem")
    route_ecosystem_commands = route_ecosystem.add_subparsers(dest="ecosystem_command", required=True)
    route_ecosystem_add = route_ecosystem_commands.add_parser("add")
    route_ecosystem_add.add_argument("name")
    route_ecosystem_add.add_argument("repositories", nargs="+")

    trust = subcommands.add_parser(
        "trust", help="Review and approve the exact commands a repository makes escape-ai run",
        description="With a repository: show its commands (or what changed since you approved them) and ask you "
                    "to approve. Approving needs an interactive terminal. Without one: the trust state of every "
                    "registered repository.",
    )
    trust.add_argument("repository", nargs="?", help="Registered repository id")
    trust.add_argument("--revoke", action="store_true", help="Withdraw the approval: its commands stop running")
    trust.add_argument(
        "--phone", action="store_true",
        help="Ask the paired phone instead (see `bridge pair`): waits for a passkey-signed answer",
    )

    extensions = subcommands.add_parser(
        "extensions", help="List installed extensions; enable or disable one for named repositories",
        description="Installing an extension does not enable it. Enabling shows the exact code, asks you to approve "
                    "it for named repositories, and pins it: if its code or version changes it stops loading until "
                    "you enable it again. Approving needs an interactive terminal.",
    )
    extension_commands = extensions.add_subparsers(dest="extensions_command")
    extension_commands.add_parser("list", help="Every installed extension and whether it is enabled (the default)")
    extensions_enable = extension_commands.add_parser("enable", help="Review and approve an extension's code")
    extensions_enable.add_argument("name", help="The extension's name (its entry point in esc_ai.extensions)")
    extensions_enable.add_argument(
        "--repository", action="append", default=[], required=True,
        help="A registered repository id it may serve; repeat for several",
    )
    extensions_disable = extension_commands.add_parser("disable", help="Withdraw an approval")
    extensions_disable.add_argument("name")
    extensions_disable.add_argument(
        "--repository", action="append", default=[], help="Only for this repository; repeat for several",
    )

    bridge = subcommands.add_parser("bridge", help="Approve from your phone through esc-ai-bridge")
    bridge_commands = bridge.add_subparsers(dest="bridge_command", required=True)
    bridge_pair = bridge_commands.add_parser(
        "pair", help="Pair a phone: shows a QR code to scan, then waits for the phone (run it in your own terminal)",
    )
    bridge_pair.add_argument("--name", default=platform.node() or "escape-ai machine", help="This machine's name on the phone")
    bridge_pair.add_argument("--timeout", type=float, default=600, help="Seconds to wait for the phone")
    bridge_commands.add_parser("status", help="Show this machine's pairing and its phones")
    bridge_commands.add_parser("forget", help="Forget this machine's pairing (unpair on the phone too)")

    sandbox = subcommands.add_parser("sandbox", help="Inspect and reclaim the disk used by sandbox homes")
    sandbox_commands = sandbox.add_subparsers(dest="sandbox_command", required=True)
    sandbox_commands.add_parser("usage", help="Size, last use and repositories of every sandbox home")
    sandbox_prune = sandbox_commands.add_parser(
        "prune", help="Delete sandbox homes (their caches download again on next use); prune when no run is active",
    )
    sandbox_prune.add_argument("groups", nargs="*", help="Sandbox home groups to delete (see `sandbox usage`)")
    sandbox_prune.add_argument(
        "--orphaned", action="store_true", help="Also every home no registered repository maps to any more",
    )
    sandbox_prune.add_argument("--yes", action="store_true", help="Delete; without it, only show what would go")

    system = subcommands.add_parser("system", help="Manage the machine-local system catalog itself")
    system_commands = system.add_subparsers(dest="system_command", required=True)
    system_commands.add_parser("migrate")

    repository = subcommands.add_parser("repository", help="Repository onboarding analysis and answer application")
    repository_commands = repository.add_subparsers(dest="repository_command", required=True)
    repository_analyze = repository_commands.add_parser("analyze")
    repository_analyze.add_argument("path", type=Path)
    repository_analyze.add_argument("--output", type=Path)
    repository_answer = repository_commands.add_parser("answer")
    repository_answer.add_argument("path", type=Path)
    repository_answer.add_argument("proposal", type=Path)
    repository_answer.add_argument("answers", type=Path)
    repository_answer.add_argument("--output", type=Path)

    manifest = subcommands.add_parser("manifest", help="Generate and validate repository/component manifests")
    manifest_commands = manifest.add_subparsers(dest="manifest_command", required=True)
    generate = manifest_commands.add_parser("generate")
    generate.add_argument("repository", type=Path)
    validate = manifest_commands.add_parser("validate")
    validate.add_argument("repository", type=Path)

    index = subcommands.add_parser("index", help="Generate, validate, and query JSON routing indexes")
    index_commands = index.add_subparsers(dest="index_command", required=True)
    index_generate = index_commands.add_parser("generate")
    index_generate.add_argument("repository")
    index_validate = index_commands.add_parser("validate")
    index_validate.add_argument("repository")
    index_match = index_commands.add_parser("match")
    index_match.add_argument("repository")
    index_match.add_argument("query", nargs="+")
    index_match.add_argument("--limit", type=int, default=3)

    contract = subcommands.add_parser("contract", help="Validate provider-neutral execution contracts")
    contract_commands = contract.add_subparsers(dest="contract_command", required=True)
    contract_validate = contract_commands.add_parser("validate")
    contract_validate.add_argument("kind", choices=tuple(CONTRACT_FORMATS))
    contract_validate.add_argument("path", type=Path)
    contract_set = contract_commands.add_parser("validate-set")
    contract_set.add_argument("directory", type=Path)

    report = subcommands.add_parser("report", help="Create bounded summaries of retained reports")
    report_commands = report.add_subparsers(dest="report_command", required=True)
    report_summarize = report_commands.add_parser("summarize")
    report_summarize.add_argument("profile", type=Path)
    report_summarize.add_argument("source", type=Path)
    report_summarize.add_argument("output", type=Path)
    report_summarize.add_argument("--full-report-path")

    context = subcommands.add_parser("context", help="Build bounded task-specific routing context")
    context_commands = context.add_subparsers(dest="context_command", required=True)
    context_build = context_commands.add_parser("build")
    context_build.add_argument("repository")
    context_build.add_argument("task", type=Path)
    context_build.add_argument("output", type=Path)
    context_build.add_argument("--max-components", type=int, default=10)
    context_build.add_argument("--max-paths", type=int, default=30)
    context_build.add_argument("--max-references", type=int, default=30)

    verification = subcommands.add_parser("verification", help="Manage progressive verification plans")
    verification_commands = verification.add_subparsers(dest="verification_command", required=True)
    profile = verification_commands.add_parser("profile")
    profile_commands = profile.add_subparsers(dest="profile_command", required=True)
    profile_generate = profile_commands.add_parser("generate")
    profile_generate.add_argument("repository")
    profile_generate.add_argument("component")
    verification_plan = verification_commands.add_parser("plan")
    verification_plan.add_argument("repository")
    verification_plan.add_argument("task", type=Path)
    verification_plan.add_argument("output", type=Path)
    verification_execute = verification_commands.add_parser("execute")
    verification_execute.add_argument("repository")
    verification_execute.add_argument("plan", type=Path)
    verification_execute.add_argument("run_dir", type=Path)
    verification_execute.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)

    architecture = subcommands.add_parser("architecture", help="Run component architecture fitness functions")
    architecture_commands = architecture.add_subparsers(dest="architecture_command", required=True)
    architecture_profile = architecture_commands.add_parser("profile")
    architecture_profile_commands = architecture_profile.add_subparsers(dest="architecture_profile_command", required=True)
    architecture_profile_generate = architecture_profile_commands.add_parser("generate")
    architecture_profile_generate.add_argument("repository")
    architecture_profile_generate.add_argument("component")
    architecture_profile_generate.add_argument(
        "--template", choices=TEMPLATES,
        help="Start from a template's rules instead of an empty profile",
    )
    architecture_lint = architecture_commands.add_parser("lint-config", help="Generate an ESLint config from lintable architecture rules")
    architecture_lint_commands = architecture_lint.add_subparsers(dest="lint_config_command", required=True)
    architecture_lint_generate = architecture_lint_commands.add_parser("generate")
    architecture_lint_generate.add_argument("repository")
    architecture_lint_generate.add_argument("component")
    architecture_lint_generate.add_argument("--template", choices=LINT_TEMPLATES, default="web-app")
    architecture_lint_generate.add_argument("--limits", type=Path, help="Declared limits file (default .esc-ai/lint-limits.yaml)")
    architecture_lint_generate.add_argument("--output", help="File to write, relative to the component (default eslint.config.ts)")
    architecture_lint_generate.add_argument("--force", action="store_true")
    architecture_lint_commands.add_parser("coverage", help="Show which rules a linter covers")
    architecture_check = architecture_commands.add_parser("check")
    architecture_check.add_argument("repository")
    architecture_check.add_argument("component")
    architecture_check.add_argument("output", type=Path)

    checkpoint = subcommands.add_parser("checkpoint", help="Create and maintain durable task handoffs")
    checkpoint_commands = checkpoint.add_subparsers(dest="checkpoint_command", required=True)
    checkpoint_create = checkpoint_commands.add_parser("create")
    checkpoint_create.add_argument("repository")
    checkpoint_create.add_argument("task", type=Path)
    checkpoint_create.add_argument("--run-id")
    checkpoint_create.add_argument("--status", choices=("active", "blocked", "ready-to-resume"), default="active")
    checkpoint_update = checkpoint_commands.add_parser("update")
    checkpoint_update.add_argument("repository")
    checkpoint_update.add_argument("task_id")
    checkpoint_update.add_argument("--run-id")
    checkpoint_update.add_argument("--status", choices=("active", "blocked", "ready-to-resume"))
    checkpoint_update.add_argument("--clear-blockers", action="store_true")
    checkpoint_inspect = checkpoint_commands.add_parser("inspect")
    checkpoint_inspect.add_argument("repository")
    checkpoint_inspect.add_argument("task_id")
    for command in (checkpoint_create, checkpoint_update):
        command.add_argument("--completed", action="append", default=[])
        command.add_argument("--decision", action="append", default=[])
        command.add_argument("--remaining", action="append", default=[])
        command.add_argument("--blocker", action="append", default=[])
        command.add_argument("--artifact", action="append", default=[])
        command.add_argument("--last-event-sequence", type=int)

    dependency = subcommands.add_parser("dependency", help="Generate component dependencies and analyze consumers")
    dependency_commands = dependency.add_subparsers(dest="dependency_command", required=True)
    dependency_generate = dependency_commands.add_parser("generate")
    dependency_generate.add_argument("repository")
    dependency_validate = dependency_commands.add_parser("validate")
    dependency_validate.add_argument("repository")
    dependency_impact = dependency_commands.add_parser("impact")
    dependency_impact.add_argument("repository")
    dependency_impact.add_argument("components", nargs="+")
    dependency_impact.add_argument("--output", type=Path, required=True)

    measurement = subcommands.add_parser("measurement", help="Compare execution-efficiency evidence")
    measurement_commands = measurement.add_subparsers(dest="measurement_command", required=True)
    measurement_compare = measurement_commands.add_parser("compare")
    measurement_compare.add_argument("--baseline", type=Path, action="append", required=True)
    measurement_compare.add_argument("--candidate", type=Path, action="append", required=True)
    measurement_compare.add_argument("--output", type=Path, required=True)

    opencode = subcommands.add_parser("opencode", help="Run the OpenCode reference adapter")
    opencode_commands = opencode.add_subparsers(dest="opencode_command", required=True)
    opencode_execute = opencode_commands.add_parser("execute")
    opencode_execute.add_argument("task", type=Path)
    opencode_execute.add_argument("workspace", type=Path)
    opencode_execute.add_argument("adapter", type=Path)
    opencode_execute.add_argument("policy", type=Path)
    opencode_execute.add_argument("--server", default="http://127.0.0.1:4097")
    opencode_execute.add_argument("--session")
    opencode_fork = opencode_commands.add_parser("fork")
    opencode_fork.add_argument("repository")
    opencode_fork.add_argument("session")
    opencode_fork.add_argument("--server", default="http://127.0.0.1:4097")
    return parser


def _resolve_repository(value: str, registry: Path) -> Path:
    candidate = Path(value).expanduser()
    if candidate.is_dir():
        return candidate.resolve()
    return resolve_route(registry, "repositories", value)


def _trust_from_phone(registry: Path, repository_id: str, repository: Path) -> int:
    try:
        outcome = ask_phone_to_trust(registry, repository_id, repository)
    except (RelayError, UntrustedRepositoryError) as exc:
        print(f"NOT APPROVED: {exc}")
        return 3
    print(f"{'APPROVED  ' if outcome.decision == 'approve' else 'NOT APPROVED:'} {repository_id}: {outcome.detail}")
    return 0 if outcome.decision == "approve" else 3


def _bridge_command(args, registry: Path, show=print) -> int:
    if args.bridge_command == "status":
        state = load_machine(registry)
        if state is None:
            show("NOT PAIRED  run `esc-exec bridge pair` in your own terminal")
            return 0
        show(f"Machine     {state.name} ({state.machine_uid}) via {state.relay['site']}")
        for phone in state.phones.values():
            notifications = "notifications on" if phone.subscription else "notifications off"
            show(f"  phone     {phone.label or phone.phone_id[:8]}  {notifications}")
        if not state.phones:
            show("  no phone has paired yet")
        return 0
    if args.bridge_command == "forget":
        show("FORGOTTEN   unpair it on the phone too (Machines)" if forget_machine(registry) else "NOT PAIRED")
        return 0
    if load_machine(registry) is not None:
        show("ALREADY PAIRED  run `esc-exec bridge forget` first to pair again")
        return 2
    try:
        state, url, code = start_pairing(registry, args.name)
    except RelayError as exc:
        show(f"FAILED      {exc}")
        return 2
    return _finish_pairing(registry, state, url, code, args.timeout, show)


def _finish_pairing(registry: Path, state, url: str, code: str, timeout: float, show) -> int:
    show("Scan this with your phone's camera (it holds the pairing key: don't share or screenshot it):")
    show(_qr_text(url))
    show(f"Check code  {code}   (your phone must show the same code)")
    show("Waiting for your phone...")
    try:
        state, problems = wait_for_pairing(state, timeout=timeout)
    except RelayError as exc:
        show(f"FAILED      {exc}")
        return 2
    for problem in problems:
        show(f"ignored     {problem}")
    if not state.paired:
        show("NOT PAIRED  no phone answered in time; run `esc-exec bridge pair` again")
        return 3
    save_machine(registry, state)
    labels = ", ".join(phone.label or phone.phone_id[:8] for phone in state.phones.values())
    show(f"PAIRED      {state.name} with {labels}")
    return 0


def _qr_text(url: str) -> str:
    buffer = io.StringIO()
    segno.make(url, error="m").terminal(out=buffer, compact=True)
    return buffer.getvalue()


def _trust_command(args, registry: Path, ask=input, interactive=None) -> int:
    interactive = sys.stdin.isatty() if interactive is None else interactive
    repositories = read_registry(registry).get("repositories", {}) or {}
    if not args.repository:
        print(f"Trust: {registry.parent / 'trust'}")
        for repository_id in sorted(repositories):
            try:
                state, lines, _ = trust_status(registry, repository_id, resolve_route(registry, "repositories", repository_id))
            except (KeyError, FileNotFoundError, OSError, ValueError) as exc:
                print(f"  {repository_id:<28} ERROR      {exc}")
                continue
            record = approved_record(registry, repository_id) or {}
            detail = {
                "trusted": f"approved {record.get('approved_at', '?')}",
                "changed": f"{len(lines)} change(s) since {record.get('approved_at', '?')}",
                "untrusted": "never approved",
            }[state]
            print(f"  {repository_id:<28} {state.upper():<10} {detail}")
        return 0
    repository_id = args.repository
    if args.revoke:
        print(f"REVOKED    {repository_id}" if revoke(registry, repository_id) else f"NO ACTION  {repository_id} was not approved")
        return 0
    try:
        repository = resolve_route(registry, "repositories", repository_id)
    except (KeyError, FileNotFoundError) as exc:
        print(f"INCOMPLETE {exc.args[0]}")
        return 2
    state, lines, surface = trust_status(registry, repository_id, repository)
    if state == "trusted":
        print(f"TRUSTED    {repository_id}: nothing changed since you approved it")
        return 0
    if state == "untrusted":
        print(f"{repository_id} ({repository}) would make escape-ai run or use:")
    else:
        print(f"{repository_id} changed since you approved it (+ added, - removed, ~ changed):")
    for line in lines:
        print(f"  {line}" if state == "changed" else line)
    if args.phone:
        return _trust_from_phone(registry, repository_id, repository)
    if not interactive:
        print("NOT APPROVED: approving needs an interactive terminal (a script or an agent cannot approve)")
        if load_machine(registry) is not None:
            print(f"           or approve from your phone: esc-exec trust {repository_id} --phone")
        return 3
    answer = ask(f"Approve these for {repository_id}? Type the repository id to approve: ").strip()
    if answer != repository_id:
        print("NOT APPROVED")
        return 3
    try:
        approve(registry, repository_id, repository, surface)
    except UntrustedRepositoryError as exc:
        print(f"NOT APPROVED: {exc}")
        return 3
    print(f"APPROVED   {repository_id}")
    return 0


def _extensions_command(args, registry: Path, ask=input, interactive=None, available=None) -> int:
    interactive = sys.stdin.isatty() if interactive is None else interactive
    available = installed() if available is None else available
    command = args.extensions_command or "list"
    if command == "list":
        print(f"Extensions: API {API_VERSION}; approvals in {registry.parent / 'extensions.json'}")
        if not available:
            print("  none installed")
        for item in available:
            state, detail = status(registry, item)
            print(f"  {item.name:<24} {state.upper():<12} {item.package} {item.version}  {detail}")
        return 0
    if command == "disable":
        outcome = disable(registry, args.name, args.repository)
        print({"disabled": "DISABLED  ", "narrowed": "NARROWED  ", "not enabled": "NO ACTION  not enabled:"}[outcome],
              args.name)
        return 0
    repositories = read_registry(registry).get("repositories", {}) or {}
    unknown = [repository_id for repository_id in args.repository if repository_id not in repositories]
    if unknown:
        print(f"NOT ENABLED: not registered repositories: {', '.join(unknown)}")
        return 2
    try:
        item = find(args.name, available)
        seen = code_fingerprint(item)
    except ExtensionError as exc:
        print(f"NOT ENABLED: {exc}")
        return 2
    state, detail = status(registry, item)
    print(f"Extension  {item.name}  ({state}: {detail})")
    print(f"  package      {item.package} {item.version}")
    print(f"  entry point  {item.value}")
    print(f"  code         {seen.files} file(s) under {seen.location}")
    print(f"  fingerprint  {seen.fingerprint[:16]}")
    print(f"  for          {', '.join(args.repository)}")
    print("Enabling runs this package's Python inside escape-ai, with escape-ai's rights, for these repositories.")
    if not interactive:
        print("NOT ENABLED: enabling needs an interactive terminal (a script or an agent cannot enable an extension)")
        return 3
    if ask("Type the extension's name to enable it: ").strip() != item.name:
        print("NOT ENABLED")
        return 3
    try:
        load_one(trial_registry(), item)  # gate 4 before anything is recorded
        enable(registry, item, seen, args.repository)
    except ExtensionError as exc:
        print(f"NOT ENABLED: {exc}")
        return 3
    print(f"ENABLED    {item.name} for {', '.join(args.repository)}")
    return 0


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _sandbox_command(args, registry: Path) -> int:
    settings = sandbox_settings(registry)
    root = sandbox_root(settings, Path.home())
    ecosystems = ecosystem_members(registry)
    expected: dict[str, list[str]] = {}
    for repository_id in read_registry(registry).get("repositories", {}) or {}:
        try:
            expected.setdefault(home_group(repository_id, settings, ecosystems), []).append(repository_id)
        except SandboxError:
            continue
    usage = sandbox_usage(root, expected)
    if args.sandbox_command == "usage":
        print(f"Sandbox homes: {root}")
        if not usage:
            print("  (none yet)")
        for entry in usage:
            last = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry["last_used"])) if entry["last_used"] else "unknown"
            state = ", ".join(entry["registered"]) if entry["registered"] else "ORPHANED (no registered repository)"
            print(f"  {entry['group']:<28} {_human_size(entry['bytes']):>9}  last used {last}  {state}")
        print(f"  {'total':<28} {_human_size(sum(entry['bytes'] for entry in usage)):>9}")
        print("Shared read-only from your home (not counted): Gradle caches and distributions, Kotlin/Native compilers")
        return 0
    targets = list(dict.fromkeys([
        *args.groups, *(entry["group"] for entry in usage if args.orphaned and not entry["registered"]),
    ]))
    if not targets:
        print("NO ACTION  name sandbox home groups to delete, or pass --orphaned")
        return 0
    known = {entry["group"]: entry for entry in usage}
    unknown = [group for group in targets if group not in known]
    if unknown:
        print(f"INVALID    no sandbox home: {', '.join(unknown)} (see `esc-exec sandbox usage`)")
        return 1
    if not args.yes:
        for group in targets:
            print(f"WOULD DELETE {group} ({_human_size(known[group]['bytes'])}) {known[group]['path']}")
        print("Re-run with --yes to delete.")
        return 0
    try:
        removed = prune_groups(root, targets)
    except SandboxError as exc:
        print(f"INVALID    {exc}")
        return 1
    for entry in removed:
        print(f"DELETED    {entry['group']} ({_human_size(entry['bytes'])})")
    print(f"Freed {_human_size(sum(entry['bytes'] for entry in removed))}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    registry = _registry_path(args.registry)
    if args.command == "system":
        legacy_path = registry.parent / "repositories.yaml"
        if registry.exists():
            print(f"NO ACTION  {registry} already exists")
            return 0
        migrated = migrate_legacy_registry(registry)
        if migrated is None:
            print(f"NO ACTION  no legacy {legacy_path} found")
            return 0
        print(f"MIGRATED   {legacy_path} -> {migrated}")
        return 0
    if args.command == "repository" and args.repository_command == "analyze":
        try:
            proposal = analyze_repository(args.path, registry)
        except (OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1
        if args.output:
            write_json(args.output, proposal)
            print(f"GENERATED  {args.output}")
        actions = ", ".join(f"{entry['action']}={entry['path']}" for entry in proposal["files"])
        print(
            f"ANALYZED   {proposal['repository']['id']} ({proposal['repository']['type']}) "
            f"digest={proposal['input_digest'][:12]} questions={len(proposal['semantic_questions'])}"
        )
        print(f"  files: {actions}")
        return 0
    if args.command == "repository" and args.repository_command == "answer":
        try:
            proposal = load_json(args.proposal)
            answers = load_json(args.answers)
            result = apply_onboarding_answers(args.path, proposal, answers, registry)
        except (OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1
        if args.output:
            write_json(args.output, result)
            print(f"GENERATED  {args.output}")
        print(f"APPLIED    {len(result['written'])} file(s) written")
        if result["empty_profile_id_suggestions"]:
            print(f"  empty profile_id suggestions: {', '.join(result['empty_profile_id_suggestions'])}")
        if result["stub_documents"]:
            print(f"  stub documents: {result['stub_documents']}")
        if result["missing_documents"]:
            print(f"  missing documents: {result['missing_documents']}")
        return 0
    if args.command == "sandbox":
        return _sandbox_command(args, registry)
    if args.command == "trust":
        return _trust_command(args, registry)
    if args.command == "extensions":
        return _extensions_command(args, registry)
    if args.command == "bridge":
        return _bridge_command(args, registry)
    if args.command == "route":
        category = {
            "repository": "repositories",
            "framework": "frameworks",
        }.get(getattr(args, "kind", ""), "")
        if args.route_command == "add":
            if not args.path.expanduser().is_dir():
                print(f"INVALID    Route target is not a directory: {args.path}")
                return 1
            add_route(registry, category, args.id, args.path)
            print(f"REGISTERED {args.kind} `{args.id}` -> {args.path.expanduser().resolve()}")
            return 0
        if args.route_command == "resolve":
            try:
                print(resolve_route(registry, category, args.id))
                return 0
            except (KeyError, FileNotFoundError) as exc:
                print(f"INCOMPLETE {exc.args[0]}")
                return 2
        if args.route_command == "ecosystem":
            add_ecosystem(registry, args.name, args.repositories)
            print(f"REGISTERED ecosystem `{args.name}` -> {', '.join(args.repositories)}")
            return 0
        if args.route_command == "list":
            data = read_registry(registry)
            print(f"Registry: {registry}")
            for kind in ("repositories", "frameworks"):
                print(f"{kind}:")
                for route_id, route in data.get(kind, {}).items():
                    print(f"  {route_id}: {route.get('path')}")
            ecosystems = data.get("ecosystems", {})
            if ecosystems:
                print("ecosystems:")
                for name, ecosystem in ecosystems.items():
                    print(f"  {name}: {', '.join(ecosystem.get('repositories', []))}")
            return 0
        result = validate_registry(registry)
        _print_result(result)
        return result.exit_code

    if args.command == "manifest" and args.manifest_command == "generate":
        try:
            _, _, adapter = detect_build_system(args.repository)
            paths = MANIFEST_GENERATORS[adapter.name](args.repository)
        except (OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1
        for path in paths:
            print(f"GENERATED  {path}")
        return 0

    if args.command == "manifest":
        results = validate_repository(args.repository, registry)
        for result in results:
            _print_result(result)
        return overall_exit_code(results)

    if args.command == "contract":
        if args.contract_command == "validate-set":
            results = validate_contract_set(args.directory)
            for result in results:
                _print_result(result)
            return overall_exit_code(results)
        result = validate_contract(args.kind, args.path)
        _print_result(result)
        return result.exit_code

    if args.command == "report":
        try:
            document = summarize_junit(args.source, args.profile, args.output, args.full_report_path)
        except (OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1
        totals = document["totals"]
        print(
            f"{document['verification']['status'].upper():<10} "
            f"tests={totals['tests']} failed={totals['failed']} errors={totals['errors']} "
            f"summary={args.output} full={document['full_report']['path']}"
        )
        return 0

    if args.command in {"context", "verification"}:
        try:
            repository = _resolve_repository(args.repository, registry)
            if args.command == "context":
                document = build_task_context(
                    repository, args.task, args.output,
                    args.max_components, args.max_paths, args.max_references,
                    registry_path=registry,
                )
                print(
                    f"GENERATED  {args.output} "
                    f"components={len(document['routing']['components'])}"
                )
                return 0
            if args.verification_command == "profile":
                print(f"GENERATED  {generate_verification_profile(repository, args.component)}")
                return 0
            if args.verification_command == "execute":
                plan_document = load_json(args.plan)
                run_dir = args.run_dir if args.run_dir.is_absolute() else repository / args.run_dir
                document = execute_verification_plan(
                    plan_document, repository, run_dir, timeout_seconds=args.timeout_seconds,
                )
                print(f"{document['status'].upper():<10} run={run_dir}")
                return 1 if document["status"] == "failed" else 0
            document = build_verification_plan(repository, args.task, args.output)
            statuses = ", ".join(f"{gate['id']}={gate['status']}" for gate in document["gates"])
            print(f"GENERATED  {args.output} {statuses}")
            return 0
        except (KeyError, OSError, ValueError, FileNotFoundError) as exc:
            print(f"INCOMPLETE {exc}")
            return 2

    if args.command == "architecture" and args.architecture_command == "lint-config":
        try:
            if args.lint_config_command == "coverage":
                for row in lint_coverage_table():
                    print(f"{row['coverage']:<19} {row['rule']:<34} {row['by']}")
                return 0
            repository = _resolve_repository(args.repository, registry)
            print(f"GENERATED  {write_eslint_config(repository, args.component, args.template, args.limits, args.force, args.output)}")
            return 0
        except (KeyError, OSError, ValueError, FileNotFoundError) as exc:
            print(f"INCOMPLETE {exc}")
            return 2

    if args.command == "architecture":
        try:
            repository = _resolve_repository(args.repository, registry)
            if args.architecture_command == "profile":
                print(f"GENERATED  {generate_architecture_profile(repository, args.component, args.template)}")
                if args.template is None:
                    print("INCOMPLETE Author at least one stable architecture rule before checking.")
                    return 2
                return 0
            document = check_architecture(repository, args.component, args.output)
            totals = document["totals"]
            print(
                f"{document['status'].upper():<10} rules={totals['rules']} "
                f"failed={totals['failed']} violations={totals['violations']} report={args.output}"
            )
            return 1 if document["status"] == "failed" else 0
        except (KeyError, OSError, ValueError, FileNotFoundError) as exc:
            print(f"INCOMPLETE {exc}")
            return 2

    if args.command == "checkpoint":
        try:
            repository = _resolve_repository(args.repository, registry)
            if args.checkpoint_command == "inspect":
                print(inspect_checkpoint(repository, args.task_id))
                return 0
            values = {
                "run_id": args.run_id,
                "status": args.status,
                "completed": args.completed,
                "decisions": args.decision,
                "remaining": args.remaining,
                "blockers": args.blocker,
                "artifacts": args.artifact,
                "last_event_sequence": args.last_event_sequence,
            }
            if args.checkpoint_command == "create":
                path = create_checkpoint(repository, args.task, **values)
            else:
                values["clear_blockers"] = args.clear_blockers
                path = update_checkpoint(repository, args.task_id, **values)
            print(f"CHECKPOINT {path}")
            print("COMMIT     Review and commit this checkpoint for durable handoff.")
            return 0
        except (KeyError, OSError, ValueError, FileNotFoundError) as exc:
            print(f"INVALID    {exc}")
            return 1

    if args.command == "dependency":
        try:
            repository = _resolve_repository(args.repository, registry)
            if args.dependency_command == "generate":
                print(f"GENERATED  {generate_dependency_graph(repository)}")
                return 0
            if args.dependency_command == "validate":
                result = validate_dependency_graph(repository)
                _print_result(result)
                return result.exit_code
            document = analyze_impact(repository, args.components, args.output)
            print(
                f"IMPACT     sources={','.join(document['source_components'])} "
                f"consumers={','.join(document['transitive_consumers']) or 'none'} report={args.output}"
            )
            return 0
        except (KeyError, OSError, ValueError, FileNotFoundError) as exc:
            print(f"INCOMPLETE {exc}")
            return 2

    if args.command == "measurement":
        try:
            document = compare_efficiency(args.baseline, args.candidate, args.output)
            print(f"COMPARISON {args.output}")
            for name, dimension in document["dimensions"].items():
                change = dimension["change_percent"]
                rendered = "unavailable" if change is None else f"{change:+.2f}% savings"
                print(f"  {name}: {dimension['status']} ({rendered})")
            return 0
        except (KeyError, OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1

    if args.command == "opencode":
        adapter = OpenCodeAdapter(OpenCodeClient(args.server), registry)
        try:
            if args.opencode_command == "fork":
                print(adapter.fork(args.repository, args.session))
            else:
                print(adapter.execute(args.task, args.workspace, args.adapter, args.policy, args.session))
            return 0
        except (OpenCodeError, ValueError, KeyError, FileNotFoundError) as exc:
            print(f"FAILED     {exc}")
            return 1

    try:
        repository = _resolve_repository(args.repository, registry)
    except (KeyError, FileNotFoundError) as exc:
        print(f"INCOMPLETE {exc.args[0]}")
        return 2
    if args.index_command == "generate":
        try:
            paths = generate_indexes(repository)
        except (KeyError, OSError, ValueError) as exc:
            print(f"INVALID    {exc}")
            return 1
        for path in paths:
            print(f"GENERATED  {path}")
        return 0
    if args.index_command == "validate":
        results = validate_indexes(repository)
        for result in results:
            _print_result(result)
        return overall_exit_code(results)
    try:
        matches = match_components(repository, " ".join(args.query))[:max(args.limit, 0)]
    except (OSError, ValueError, KeyError) as exc:
        print(f"INVALID    {exc}")
        return 1
    if not matches:
        print("NO_MATCH   No component routing terms matched the query.")
        return 2
    for match in matches:
        print(f"MATCH      {match.component_id} score={match.score}")
        print(f"  index: {match.index}")
        for reason in match.reasons:
            print(f"  reason: {reason}")
        for search_root in match.search_roots:
            print(f"  search: {search_root}")
    return 0
