import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from esc_exec.registry import (
    configured_access_level, framework_paths, sandbox_settings, set_access_level, validate_registry,
)
from esc_exec.model import ManifestState
from esc_exec.sandbox import (
    READ_ONLY, SANDBOXED, SHARED_MOUNT_ROOT, TRUSTED, Sandbox, SandboxError, build_sandbox, bwrap_arguments,
    home_group, prune_groups, require_trusted, resolve_access_level, sandbox_environment, sandbox_root,
    sandbox_usage, shared_cache_mounts,
)
from esc_exec.yaml_io import write_yaml


class AccessLevelTests(unittest.TestCase):
    def test_default_is_sandboxed(self):
        self.assertEqual(SANDBOXED, resolve_access_level(None, "implementation"))

    def test_read_only_work_types_are_always_read_only(self):
        self.assertEqual(READ_ONLY, resolve_access_level(TRUSTED, "plan"))
        self.assertEqual(READ_ONLY, resolve_access_level(SANDBOXED, "investigation"))

    def test_configured_level_wins_for_other_work(self):
        self.assertEqual(TRUSTED, resolve_access_level(TRUSTED, "implementation"))

    def test_unknown_level_fails_instead_of_falling_back(self):
        with self.assertRaises(SandboxError):
            resolve_access_level("full-access", "implementation")

    def test_adapters_without_a_sandbox_refuse_stricter_levels(self):
        require_trusted(TRUSTED, "codex")
        with self.assertRaisesRegex(SandboxError, "codex"):
            require_trusted(SANDBOXED, "codex")


class RegistryAccessTests(unittest.TestCase):
    def test_repository_level_overrides_the_default(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "system.yaml"
            set_access_level(registry, None, SANDBOXED)
            set_access_level(registry, "esc-ai-orchestrator", TRUSTED)
            self.assertEqual(TRUSTED, configured_access_level(registry, "esc-ai-orchestrator"))
            self.assertEqual(SANDBOXED, configured_access_level(registry, "client-repo"))

    def test_nothing_configured_is_none(self):
        with TemporaryDirectory() as directory:
            self.assertIsNone(configured_access_level(Path(directory) / "system.yaml", "any"))

    def test_validation_rejects_unknown_levels_and_relative_read_paths(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "system.yaml"
            write_yaml(registry, {
                "schema_version": 1,
                "access": {"default": "yolo"},
                "sandbox": {"repositories": {"r": {"read_paths": ["relative/path"], "env_passthrough": ["X"]}}},
            })
            result = validate_registry(registry)
            self.assertEqual(ManifestState.INVALID, result.state)
            self.assertTrue(any("access.default" in message for message in result.messages))
            self.assertTrue(any("read_paths" in message for message in result.messages))

    def test_home_group_and_shared_caches_are_validated(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "system.yaml"
            write_yaml(registry, {
                "schema_version": 1,
                "sandbox": {"shared_caches": "yes", "repositories": {"r": {"home_group": "../x"}}},
            })
            messages = validate_registry(registry).messages
            self.assertTrue(any("shared_caches" in message for message in messages))
            self.assertTrue(any("home_group" in message for message in messages))

    def test_valid_sections_pass(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "system.yaml"
            write_yaml(registry, {
                "schema_version": 1,
                "access": {"default": "sandboxed", "repositories": {"r": "trusted"}},
                "sandbox": {"toolchains": ["/opt/x"], "repositories": {"r": {"env_passthrough": ["FIREBASE_TOKEN"]}}},
            })
            self.assertEqual(ManifestState.VALID, validate_registry(registry).state)
            self.assertEqual(["FIREBASE_TOKEN"], sandbox_settings(registry)["repositories"]["r"]["env_passthrough"])

    def test_framework_paths_come_from_the_registered_frameworks(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "system.yaml"
            write_yaml(registry, {"schema_version": 1, "frameworks": {"arch": {"path": "/opt/arch"}}})
            self.assertEqual([Path("/opt/arch")], framework_paths(registry))


class EnvironmentTests(unittest.TestCase):
    HOST = {
        "PATH": "/usr/bin", "HOME": "/home/me", "LANG": "en_ZA.UTF-8", "LC_TIME": "C", "TERM": "xterm",
        "GITHUB_TOKEN": "ghp_secret", "GOOGLE_APPLICATION_CREDENTIALS": "/home/me/key.json",
        "AWS_SECRET_ACCESS_KEY": "x", "SSH_AUTH_SOCK": "/run/ssh", "FIREBASE_TOKEN": "fb",
        "JAVA_HOME": "/home/me/.jdks/jbr",
    }

    def test_secrets_are_dropped_and_harmless_variables_kept(self):
        env = sandbox_environment(self.HOST, Path("/home/me"), (Path("/usr/bin"),), [], (Path("/usr"),))
        for secret in ("GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "AWS_SECRET_ACCESS_KEY", "SSH_AUTH_SOCK",
                       "FIREBASE_TOKEN"):
            self.assertNotIn(secret, env)
        self.assertEqual("en_ZA.UTF-8", env["LANG"])
        self.assertEqual("C", env["LC_TIME"])
        self.assertEqual("/usr/bin", env["PATH"])

    def test_explicit_passthrough_is_the_only_way_in(self):
        env = sandbox_environment(self.HOST, Path("/home/me"), (), ["FIREBASE_TOKEN", "MISSING"], ())
        self.assertEqual("fb", env["FIREBASE_TOKEN"])
        self.assertNotIn("MISSING", env)

    def test_android_sdk_is_passed_when_visible(self):
        host = {**self.HOST, "ANDROID_HOME": "/home/me/Android/Sdk"}
        env = sandbox_environment(host, Path("/home/me"), (), [], (Path("/home/me/Android/Sdk"),))
        self.assertEqual("/home/me/Android/Sdk", env["ANDROID_HOME"])

    def test_java_home_only_when_the_jdk_is_visible(self):
        hidden = sandbox_environment(self.HOST, Path("/home/me"), (), [], (Path("/usr"),))
        visible = sandbox_environment(self.HOST, Path("/home/me"), (), [], (Path("/home/me/.jdks/jbr"),))
        self.assertNotIn("JAVA_HOME", hidden)
        self.assertEqual("/home/me/.jdks/jbr", visible["JAVA_HOME"])


class ArgumentTests(unittest.TestCase):
    def _sandbox(self, **overrides) -> Sandbox:
        values = dict(
            level=SANDBOXED, host_home=Path("/home/me"), sandbox_home=Path("/home/me/.local/share/esc-ai/sandbox/r/home"),
            repository=Path("/src/repo"), writable=(Path("/src/repo/.esc-ai/worktrees/t"),),
            protected=(), read_paths=(Path("/home/me/.nvm/versions/node/v22"),),
            bind_files=(Path("/home/me/.claude/.credentials.json"),), env={"PATH": "/usr/bin"},
            binaries={"claude": Path("/home/me/.local/share/claude/versions/2.1")},
        )
        values.update(overrides)
        return Sandbox(**values)

    def test_home_is_replaced_and_the_worktree_bound_after_the_read_only_repository(self):
        args = bwrap_arguments(self._sandbox(), Path("/src/repo/.esc-ai/worktrees/t"))
        home_bind = args.index("/home/me/.local/share/esc-ai/sandbox/r/home")
        self.assertEqual("--bind", args[home_bind - 1])
        self.assertEqual("/home/me", args[home_bind + 1])
        repository = args.index("/src/repo")
        worktree = args.index("/src/repo/.esc-ai/worktrees/t")
        self.assertEqual("--ro-bind", args[repository - 1])
        self.assertEqual("--bind", args[worktree - 1])
        self.assertLess(repository, worktree)
        self.assertLess(home_bind, args.index("/home/me/.claude/.credentials.json"))
        self.assertEqual(["--chdir", "/src/repo/.esc-ai/worktrees/t"], args[-2:])
        self.assertNotIn("--share-net", args)
        self.assertIn("--die-with-parent", args)

    def test_protected_paths_are_bound_read_only_last(self):
        sandbox = self._sandbox(writable=(Path("/src/repo"),), protected=(Path("/src/repo/.git"),))
        args = bwrap_arguments(sandbox, Path("/src/repo"))
        writable = args.index("--bind", args.index("--ro-bind", args.index("/src/repo") - 1) + 1)
        git = args.index("/src/repo/.git")
        self.assertEqual(["--bind", "/src/repo", "/src/repo"], args[writable:writable + 3])
        self.assertEqual("--ro-bind", args[git - 1])
        self.assertGreater(git, writable)

    def test_wrap_resolves_bare_binaries_and_returns_the_cleared_environment(self):
        argv, env = self._sandbox().wrap(["claude", "-p"], Path("/src/repo"))
        self.assertEqual("bwrap", argv[0])
        self.assertEqual(["/home/me/.local/share/claude/versions/2.1", "-p"], argv[-2:])
        self.assertEqual({"PATH": "/usr/bin"}, env)

    def test_trusted_changes_nothing(self):
        argv, env = self._sandbox(level=TRUSTED).wrap(["npm", "test"], Path("/src/repo"))
        self.assertEqual(["npm", "test"], argv)
        self.assertIsNone(env)


def _fake_host_caches(home: Path) -> None:
    """The shape of real Gradle and Kotlin/Native caches, as found on a developer machine."""
    (home / ".gradle/caches/modules-2/files-2.1/org.example/lib/1.0").mkdir(parents=True)
    (home / ".gradle/caches/modules-2/files-2.1/org.example/lib/1.0/lib-1.0.jar").write_text("jar", encoding="utf-8")
    unpacked = home / ".gradle/wrapper/dists/gradle-9.6.0-bin/abc123"
    (unpacked / "gradle-9.6.0/bin").mkdir(parents=True)
    (unpacked / "gradle-9.6.0-bin.zip.ok").touch()
    (unpacked / "gradle-9.6.0-bin.zip.lck").touch()
    partial = home / ".gradle/wrapper/dists/gradle-9.7.0-bin/def456"
    partial.mkdir(parents=True)
    (partial / "gradle-9.7.0-bin.zip.lck").touch()
    compiler = home / ".konan/kotlin-native-prebuilt-linux-x86_64-2.1.20"
    (compiler / "klib/cache/linux_x64-gSTATIC").mkdir(parents=True)
    (compiler / "klib/cache/linux_x64-gSTATIC/stdlib-cache").write_text("cache", encoding="utf-8")
    (compiler / "provisioned.ok").touch()
    (compiler / ".lock").touch()


class HomeGroupTests(unittest.TestCase):
    def test_a_repository_shares_its_ecosystems_home(self):
        self.assertEqual("ampm", home_group("ampm-kmp", {}, {"ampm": ["ampm-kmp", "ampm-backend"]}))

    def test_a_repository_in_no_ecosystem_gets_its_own(self):
        self.assertEqual("bitefinder", home_group("bitefinder", {}, {"ampm": ["ampm-kmp"]}))

    def test_several_ecosystems_never_guess(self):
        self.assertEqual("shared-lib", home_group("shared-lib", {}, {"a": ["shared-lib"], "b": ["shared-lib"]}))

    def test_explicit_group_wins(self):
        settings = {"repositories": {"shared-lib": {"home_group": "a"}}}
        self.assertEqual("a", home_group("shared-lib", settings, {"a": ["shared-lib"], "b": ["shared-lib"]}))

    def test_group_names_cannot_escape_the_root(self):
        with self.assertRaises(SandboxError):
            home_group("x", {"repositories": {"x": {"home_group": "../elsewhere"}}}, {})

    def test_root_follows_xdg_data_home(self):
        home = Path("/home/me")
        self.assertEqual(Path("/data/esc-ai/sandbox"), sandbox_root({}, home, {"XDG_DATA_HOME": "/data"}))
        self.assertEqual(home / ".local/share/esc-ai/sandbox", sandbox_root({}, home, {}))
        self.assertEqual(Path("/configured"), sandbox_root({"root": "/configured"}, home, {"XDG_DATA_HOME": "/data"}))


class SharedCacheTests(unittest.TestCase):
    def test_mounts_share_complete_caches_read_only_and_keep_lock_files_private(self):
        with TemporaryDirectory() as directory:
            home, private = Path(directory) / "home", Path(directory) / "private"
            _fake_host_caches(home)
            mounts, env = shared_cache_mounts(home, private)
            read_only = {destination: source for mode, source, destination in mounts if mode == "ro"}
            writable = {destination: source for mode, source, destination in mounts if mode == "rw"}
            self.assertEqual(home / ".gradle/caches", read_only[SHARED_MOUNT_ROOT / "gradle-ro-dep-cache"])
            self.assertEqual(str(SHARED_MOUNT_ROOT / "gradle-ro-dep-cache"), env["GRADLE_RO_DEP_CACHE"])
            unpacked = home / ".gradle/wrapper/dists/gradle-9.6.0-bin/abc123"
            self.assertIn(unpacked, read_only)
            self.assertNotIn(home / ".gradle/wrapper/dists/gradle-9.7.0-bin/def456", read_only)  # not fully unpacked
            self.assertTrue(_inside_dir(writable[unpacked / "gradle-9.6.0-bin.zip.lck"], private))
            compiler = home / ".konan/kotlin-native-prebuilt-linux-x86_64-2.1.20"
            self.assertIn(compiler, read_only)
            self.assertTrue(_inside_dir(writable[compiler / ".lock"], private))
            self.assertTrue(_inside_dir(writable[compiler / "klib/cache"], private))
            self.assertIn(compiler / "klib/cache/linux_x64-gSTATIC", read_only)
            order = [destination for _, _, destination in mounts]
            self.assertLess(order.index(compiler), order.index(compiler / "klib/cache"))
            self.assertLess(order.index(compiler / "klib/cache"), order.index(compiler / "klib/cache/linux_x64-gSTATIC"))

    def test_nothing_to_share_on_a_clean_machine(self):
        with TemporaryDirectory() as directory:
            self.assertEqual(([], {}), shared_cache_mounts(Path(directory), Path(directory) / "private"))


def _inside_dir(path: Path, root: Path) -> bool:
    return root in path.parents


class UsageAndPruneTests(unittest.TestCase):
    def test_usage_reports_size_users_and_orphans_and_prune_deletes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "sandbox"
            (root / "ampm/home").mkdir(parents=True)
            (root / "ampm/home/blob").write_bytes(b"x" * 2048)
            (root / "ampm/group.json").write_text('{"repositories": ["ampm-kmp"], "last_used": 1}', encoding="utf-8")
            (root / "old-client/home").mkdir(parents=True)
            usage = {entry["group"]: entry for entry in sandbox_usage(root, {"ampm": ["ampm-kmp", "ampm-backend"]})}
            self.assertGreaterEqual(usage["ampm"]["bytes"], 2048)
            self.assertEqual(["ampm-kmp"], usage["ampm"]["used_by"])
            self.assertEqual([], usage["old-client"]["registered"])
            removed = prune_groups(root, ["old-client"])
            self.assertEqual("old-client", removed[0]["group"])
            self.assertFalse((root / "old-client").exists())
            self.assertTrue((root / "ampm").exists())

    def test_prune_refuses_symlinks_unknown_groups_and_path_tricks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "sandbox"
            root.mkdir()
            precious = Path(directory) / "precious"
            precious.mkdir()
            (root / "link").symlink_to(precious)
            for group in ("link", "missing", "../precious", "."):
                with self.assertRaises(SandboxError):
                    prune_groups(root, [group])
            self.assertTrue(precious.exists())


class PrerequisiteTests(unittest.TestCase):
    PLAN = {"gates": [{"id": "ready", "status": "ready", "checks": [
        {"id": "deploy-check", "prerequisites": [{"kind": "env", "name": "ESC_AI_TEST_TOKEN"}]},
    ]}]}

    def test_host_variable_missing_from_the_sandbox_says_how_to_pass_it(self):
        from esc_exec.environment import check_prerequisites
        os.environ["ESC_AI_TEST_TOKEN"] = "x"
        try:
            self.assertEqual([], check_prerequisites(self.PLAN, Path("."), env=None))
            self.assertEqual([], check_prerequisites(self.PLAN, Path("."), env={"ESC_AI_TEST_TOKEN": "x"}))
            blockers = check_prerequisites(self.PLAN, Path("."), env={"PATH": "/usr/bin"})
        finally:
            del os.environ["ESC_AI_TEST_TOKEN"]
        self.assertEqual(1, len(blockers))
        self.assertIn("env_passthrough", blockers[0])


@unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed")
class RealSandboxTests(unittest.TestCase):
    """Runs real bubblewrap against a throwaway home, repository and worktree: proves what the agent and the gates
    can and cannot reach, rather than what the argument list says."""

    def setUp(self):
        self._directory = TemporaryDirectory()
        root = Path(self._directory.name).resolve()
        self.home = root / "home"
        (self.home / ".ssh").mkdir(parents=True)
        (self.home / ".ssh/id_ed25519").write_text("PRIVATE KEY", encoding="utf-8")
        (self.home / ".claude").mkdir()
        (self.home / ".claude/.credentials.json").write_text("{}", encoding="utf-8")
        (self.home / ".claude/history.jsonl").write_text("client data", encoding="utf-8")
        self.repository = root / "src/repo"
        self.repository.mkdir(parents=True)
        git = ["git", "-C", str(self.repository)]
        subprocess.run([*git, "init", "-q"], check=True)
        (self.repository / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"], check=True)
        self.worktree = self.repository / ".esc-ai/worktrees/t1"
        subprocess.run([*git, "worktree", "add", "-q", "-b", "esc-ai-task-t1", str(self.worktree)], check=True)
        self.host_env = {
            "PATH": os.environ.get("PATH", "/usr/bin"), "HOME": str(self.home), "LANG": "C.UTF-8",
            "GITHUB_TOKEN": "ghp_planted",
        }

    def tearDown(self):
        self._directory.cleanup()

    def _sandbox(self, level: str, workdir: Path | None = None, ecosystems=None, frameworks=()) -> Sandbox:
        return build_sandbox(
            level=level, repository_id="repo", repository=self.repository, workdir=workdir or self.worktree,
            settings={"root": str(Path(self._directory.name) / "sandboxes")}, host_env=self.host_env,
            host_home=self.home, ecosystems=ecosystems, frameworks=frameworks,
        )

    def test_registered_frameworks_are_readable_but_never_writable(self):
        framework = self.home / "src/esc-ai-architecture-framework"
        (framework / "core").mkdir(parents=True)
        (framework / "core/coupling.md").write_text("rules", encoding="utf-8")
        script = (
            f'cat {framework}/core/coupling.md 2>/dev/null && echo; '
            f'echo x > {framework}/core/coupling.md 2>/dev/null && echo WROTE; true'
        )
        self.assertEqual("", self._sh(self._sandbox(SANDBOXED), script).stdout.strip())  # hidden unless registered
        result = self._sh(self._sandbox(SANDBOXED, frameworks=[framework]), script)
        self.assertEqual(["rules"], result.stdout.split(), result.stderr)
        self.assertEqual("rules", (framework / "core/coupling.md").read_text(encoding="utf-8"))

    def test_shared_caches_are_readable_but_never_writable(self):
        _fake_host_caches(self.home)
        sandbox = self._sandbox(SANDBOXED)
        compiler = self.home / ".konan/kotlin-native-prebuilt-linux-x86_64-2.1.20"
        lock = self.home / ".gradle/wrapper/dists/gradle-9.6.0-bin/abc123/gradle-9.6.0-bin.zip.lck"
        result = self._sh(sandbox, (
            'cat "$GRADLE_RO_DEP_CACHE/modules-2/files-2.1/org.example/lib/1.0/lib-1.0.jar" && echo; '
            'echo poison > "$GRADLE_RO_DEP_CACHE/modules-2/poison" 2>/dev/null && echo WROTE-SHARED; '
            f'echo locked > {lock} && echo lock-ok; '
            f'echo locked > {compiler}/.lock && echo konan-lock-ok; '
            f'mkdir {compiler}/klib/cache/linux_arm64-gSTATIC && echo new-cache-ok; '
            f'cat {compiler}/klib/cache/linux_x64-gSTATIC/stdlib-cache && echo; '
            f'echo x > {compiler}/klib/cache/linux_x64-gSTATIC/stdlib-cache 2>/dev/null && echo WROTE-HOST-CACHE; '
            f'echo x > {compiler}/provisioned.ok 2>/dev/null && echo WROTE-COMPILER; true'
        ))
        self.assertEqual(
            ["jar", "lock-ok", "konan-lock-ok", "new-cache-ok", "cache"], result.stdout.split(), result.stderr,
        )
        self.assertFalse((self.home / ".gradle/caches/modules-2/poison").exists())
        self.assertEqual("", lock.read_text(encoding="utf-8"))  # the host's own lock file untouched
        self.assertEqual("", (compiler / ".lock").read_text(encoding="utf-8"))
        self.assertFalse((compiler / "klib/cache/linux_arm64-gSTATIC").exists())  # landed in the group, not the host

    def test_repositories_of_one_ecosystem_share_a_home(self):
        sandbox = self._sandbox(SANDBOXED, ecosystems={"client": ["repo", "other"]})
        self.assertEqual("client", sandbox.group)
        self.assertEqual(Path(self._directory.name).resolve() / "sandboxes/client/home", sandbox.sandbox_home)

    def _sh(self, sandbox: Sandbox, script: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        argv, env = sandbox.wrap(["sh", "-c", script], cwd or self.worktree)
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)

    def test_secrets_and_history_are_not_visible_but_the_claude_login_is(self):
        result = self._sh(self._sandbox(SANDBOXED), (
            'test ! -e "$HOME/.ssh/id_ed25519" && test ! -e "$HOME/.claude/history.jsonl" '
            '&& test -f "$HOME/.claude/.credentials.json" && echo ok'
        ))
        self.assertEqual("ok", result.stdout.strip(), result.stderr)

    def test_planted_token_is_not_in_the_environment(self):
        result = self._sh(self._sandbox(SANDBOXED), 'echo "token=${GITHUB_TOKEN:-none}"')
        self.assertEqual("token=none", result.stdout.strip(), result.stderr)

    def test_worktree_is_writable_and_git_works_in_it(self):
        result = self._sh(self._sandbox(SANDBOXED), "echo change > new.txt && git add new.txt && git status --short")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("new.txt", result.stdout)
        self.assertTrue((self.worktree / "new.txt").exists())

    def test_live_checkout_and_git_hooks_are_not_writable_from_a_worktree(self):
        sandbox = self._sandbox(SANDBOXED)
        live = self._sh(sandbox, f"echo x > {self.repository}/planted.txt")
        hook = self._sh(sandbox, f"echo x > {self.repository}/.git/hooks/pre-commit")
        self.assertNotEqual(0, live.returncode)
        self.assertNotEqual(0, hook.returncode)
        self.assertFalse((self.repository / "planted.txt").exists())
        self.assertFalse((self.repository / ".git/hooks/pre-commit").exists())

    def test_agent_cannot_move_branches_or_rewrite_git_config(self):
        sandbox = self._sandbox(SANDBOXED)
        commit = self._sh(sandbox, "echo c > c.txt && git add c.txt && git -c user.name=a -c user.email=a@a commit -qm x")
        config = self._sh(sandbox, f"git config --file {self.repository}/.git/config core.hooksPath /tmp")
        self.assertNotEqual(0, commit.returncode)
        self.assertNotEqual(0, config.returncode)
        self.assertNotIn("hooksPath", (self.repository / ".git/config").read_text(encoding="utf-8"))

    def test_live_checkout_run_can_edit_files_but_not_git_internals(self):
        sandbox = self._sandbox(SANDBOXED, workdir=self.repository)
        edit = self._sh(sandbox, "echo y >> README.md", cwd=self.repository)
        hook = self._sh(sandbox, "echo x > .git/hooks/pre-commit", cwd=self.repository)
        self.assertEqual(0, edit.returncode, edit.stderr)
        self.assertNotEqual(0, hook.returncode)

    def test_read_only_level_writes_nothing(self):
        result = self._sh(self._sandbox(READ_ONLY), "echo x > new.txt")
        self.assertNotEqual(0, result.returncode)
        self.assertFalse((self.worktree / "new.txt").exists())

    def test_sandbox_home_persists_per_repository(self):
        sandbox = self._sandbox(SANDBOXED)
        self._sh(sandbox, 'mkdir -p "$HOME/.npm" && echo cached > "$HOME/.npm/marker"')
        self.assertTrue((sandbox.sandbox_home / ".npm/marker").exists())
        self.assertFalse((self.home / ".npm").exists())


if __name__ == "__main__":
    unittest.main()
