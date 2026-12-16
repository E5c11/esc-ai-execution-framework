"""What a run may reach: access levels and the bubblewrap sandbox that enforces them.

See esc-ai-orchestrator `plan/active/sandboxed-access-levels.md`. Three levels:

- ``trusted``: the operator's whole environment (the behaviour before this module existed);
- ``sandboxed``: the run's worktree read-write, the rest of the repository read-only, a private per-repository
  home, toolchains and system directories read-only, a cleared environment;
- ``read-only``: as ``sandboxed`` with nothing of the repository writable.

The level is machine-local (``access:`` in the registry), never read from the repository, so a repository cannot
declare itself trusted. Read-only work types always run ``read-only``, whatever is configured.

Every process escape-ai starts for a run goes through `Sandbox.wrap`: the agent CLI, ``worktree_setup`` commands
and verification gates, because a gate executes scripts the agent may have edited. The environment is returned
separately and passed as the child's environment, never as ``--setenv`` arguments, so passed-through values do
not appear in the process list.

Building the bubblewrap argument list is pure; `build_sandbox` does the little filesystem work it needs (resolving
toolchains on ``PATH``, creating the sandbox home).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from esc_exec.read_only import is_read_only

TRUSTED, SANDBOXED, READ_ONLY = "trusted", "sandboxed", "read-only"
LEVELS = (READ_ONLY, SANDBOXED, TRUSTED)  # strictest first
DEFAULT_LEVEL = SANDBOXED

# Binaries whose installation is made visible (read-only) when they resolve outside /usr. A repository that needs
# another toolchain names its root in the registry's `sandbox.toolchains`.
DEFAULT_TOOLCHAIN_BINARIES = ("claude", "node", "npm", "npx", "java", "python3", "git")

# Variables naming a toolchain installation (no secrets in an SDK): the directory is made visible read-only and the
# variable passed through, so Gradle finds the JDK and the Android SDK as it does on the host.
TOOLCHAIN_HOME_VARIABLES = ("JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT")

# Only these host variables cross into a sandbox (plus the operator's explicit per-repository passthrough).
# Everything else -- GITHUB_TOKEN, GOOGLE_APPLICATION_CREDENTIALS, AWS_*, SSH_AUTH_SOCK, DBUS_* -- is dropped.
ENV_ALLOWED = ("USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "COLORTERM")
ENV_ALLOWED_PREFIXES = ("LC_",)

SYSTEM_READ_ONLY = (Path("/usr"), Path("/etc"))
SYSTEM_LINKS = ("bin", "sbin", "lib", "lib32", "lib64")
OPTIONAL_READ_ONLY = (Path("/run/systemd/resolve"),)  # where /etc/resolv.conf points on systemd hosts

CLAUDE_CREDENTIALS = Path(".claude/.credentials.json")

# Where shared host caches appear inside a sandbox when they cannot keep their host path.
SHARED_MOUNT_ROOT = Path("/run/esc-ai-shared")
GROUP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
GROUP_RECORD = "group.json"


class SandboxError(RuntimeError):
    pass


def resolve_access_level(configured: str | None, work_type: str | None) -> str:
    """The level a run actually gets: read-only work is always `read-only`; otherwise the configured level, or the
    default when none is configured. An unknown configured value is an error, not a silent fallback."""
    if is_read_only(work_type):
        return READ_ONLY
    level = configured or DEFAULT_LEVEL
    if level not in LEVELS:
        raise SandboxError(f"unknown access level `{level}`; known levels: {', '.join(LEVELS)}")
    return level


def _inside(path: Path, roots: tuple[Path, ...] | list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


@dataclass(frozen=True)
class Sandbox:
    """A resolved description of one run's sandbox. Paths are absolute host paths; inside the sandbox every path
    keeps its host location, so a worktree's `.git` pointer and absolute paths in build files still resolve."""

    level: str
    host_home: Path
    sandbox_home: Path
    repository: Path
    writable: tuple[Path, ...] = ()
    protected: tuple[Path, ...] = ()       # read-only on top of a writable path (e.g. `.git` of a live checkout)
    reopened: tuple[Path, ...] = ()        # writable again inside a read-only part (git's object store)
    shared: tuple[tuple[str, Path, Path], ...] = ()  # ("ro" | "rw", source, destination), in mount order
    group: str = ""                        # whose sandbox home this is (esc_exec.sandbox.home_group)
    read_paths: tuple[Path, ...] = ()      # toolchain roots and the operator's explicit `read_paths`
    bind_files: tuple[Path, ...] = ()      # single host files bound read-write at the same path (Claude login)
    path_entries: tuple[Path, ...] = ()    # PATH inside the sandbox
    env: Mapping[str, str] = field(default_factory=dict)
    binaries: Mapping[str, Path] = field(default_factory=dict)  # bare command name -> real path inside the sandbox

    @property
    def enforced(self) -> bool:
        return self.level != TRUSTED

    def wrap(self, command: list[str], cwd: Path) -> tuple[list[str], dict[str, str] | None]:
        """`(argv, env)` to run `command` in `cwd`. For `trusted`, the command unchanged and `None` (inherit the
        caller's environment). Otherwise a bubblewrap invocation and the cleared environment to pass to it."""
        if not self.enforced:
            return list(command), None
        if not command:
            raise SandboxError("cannot sandbox an empty command")
        program = command[0]
        if "/" not in program and program in self.binaries:
            program = str(self.binaries[program])
        return [*bwrap_arguments(self, cwd), program, *command[1:]], dict(self.env)

    def describe(self) -> dict[str, Any]:
        """What the run could reach, for the run record."""
        return {
            "level": self.level,
            "writable": [str(path) for path in self.writable],
            "read_paths": [str(path) for path in self.read_paths],
            "home_group": self.group,
            "home": str(self.sandbox_home),
            "shared_read_only": [str(source) for mode, source, _ in self.shared if mode == "ro"],
            "env": sorted(self.env),
        }


def bwrap_arguments(sandbox: Sandbox, cwd: Path) -> list[str]:
    """The bubblewrap argument list (without the command). Pure. Mount order matters: later binds sit on top of
    earlier ones, so the sandbox home comes first, then what is visible inside it, then the repository, then its
    writable parts, then protected parts on top of those."""
    args = [
        "bwrap", "--die-with-parent", "--new-session",
        "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
    ]
    for root in SYSTEM_READ_ONLY:
        args += ["--ro-bind", str(root), str(root)]
    for name in SYSTEM_LINKS:
        host = Path("/") / name
        if host.is_symlink():
            args += ["--symlink", os.readlink(host), str(host)]
        elif host.is_dir():
            args += ["--ro-bind", str(host), str(host)]
    for root in OPTIONAL_READ_ONLY:
        args += ["--ro-bind-try", str(root), str(root)]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    args += ["--bind", str(sandbox.sandbox_home), str(sandbox.host_home)]
    for path in sandbox.bind_files:
        args += ["--bind", str(path), str(path)]
    for path in sandbox.read_paths:
        args += ["--ro-bind", str(path), str(path)]
    for mode, source, destination in sandbox.shared:
        args += ["--ro-bind" if mode == "ro" else "--bind", str(source), str(destination)]
    args += ["--ro-bind", str(sandbox.repository), str(sandbox.repository)]
    for path in sandbox.writable:
        args += ["--bind", str(path), str(path)]
    for path in sandbox.protected:
        args += ["--ro-bind", str(path), str(path)]
    for path in sandbox.reopened:
        args += ["--bind", str(path), str(path)]
    args += ["--chdir", str(cwd)]
    return args


def sandbox_environment(
    host_env: Mapping[str, str], host_home: Path, path_entries: tuple[Path, ...], passthrough: list[str],
    visible: tuple[Path, ...],
) -> dict[str, str]:
    """The environment inside the sandbox: an allow-list of harmless host variables, `HOME`, a `PATH` of only
    directories that exist inside, toolchain homes (`JAVA_HOME`, `ANDROID_HOME`) when visible, and the operator's explicit passthrough.
    Pure."""
    env = {
        name: value for name, value in host_env.items()
        if name in ENV_ALLOWED or name.startswith(ENV_ALLOWED_PREFIXES)
    }
    env["HOME"] = str(host_home)
    env["PATH"] = os.pathsep.join(str(path) for path in path_entries)
    for name in TOOLCHAIN_HOME_VARIABLES:
        value = host_env.get(name)
        if value and _inside(Path(value), visible):
            env[name] = value
    for name in passthrough:
        if name in host_env:
            env[name] = host_env[name]
    return env


def _toolchain_root(real: Path) -> Path:
    """The directory to make visible for a resolved binary: the installation prefix when the binary sits in a
    `bin/` directory (Node under nvm, a JDK), otherwise the binary's own directory (Claude Code's versions/)."""
    return real.parent.parent if real.parent.name == "bin" else real.parent


def resolve_toolchains(
    binaries: tuple[str, ...], host_path: str, system: tuple[Path, ...] = SYSTEM_READ_ONLY,
) -> tuple[list[Path], dict[str, Path], list[Path]]:
    """For each binary found on `host_path`: the root to make visible (when outside the system directories), its
    real path, and the PATH directories that work inside. Reads the filesystem; changes nothing."""
    roots: list[Path] = []
    resolved: dict[str, Path] = {}
    path_entries: list[Path] = []
    for name in binaries:
        found = shutil.which(name, path=host_path)
        if not found:
            continue
        real = Path(found).resolve()
        resolved[name] = real
        if not _inside(real, system):
            root = _toolchain_root(real)
            if not any(_inside(root, [existing]) for existing in roots):
                roots = [existing for existing in roots if not _inside(existing, [root])] + [root]
        for directory in (Path(found).parent, real.parent):
            if directory not in path_entries:
                path_entries.append(directory)
    return roots, resolved, path_entries


def git_admin_directory(worktree: Path) -> Path | None:
    """A linked worktree's private git directory (`<repo>/.git/worktrees/<name>`), read from its `.git` file. The
    worktree's own `git status` writes its index there, so it must be writable inside the sandbox."""
    pointer = worktree / ".git"
    if not pointer.is_file():
        return None
    text = pointer.read_text(encoding="utf-8").strip()
    if not text.startswith("gitdir:"):
        return None
    directory = Path(text.split(":", 1)[1].strip())
    return directory if directory.is_absolute() else (worktree / directory).resolve()


def sandbox_root(settings: Mapping[str, Any], host_home: Path, env: Mapping[str, str] | None = None) -> Path:
    """Where sandbox homes live: the registry's `sandbox.root`, else `$XDG_DATA_HOME/esc-ai/sandbox`, else
    `~/.local/share/esc-ai/sandbox`."""
    configured = settings.get("root")
    if configured:
        return Path(configured).expanduser()
    data_home = (os.environ if env is None else env).get("XDG_DATA_HOME", "")
    base = Path(data_home) if data_home and Path(data_home).is_absolute() else host_home / ".local/share"
    return base / "esc-ai" / "sandbox"


def home_group(repository_id: str, settings: Mapping[str, Any], ecosystems: Mapping[str, list[str]]) -> str:
    """Whose sandbox home a repository uses. The boundary that matters is between clients, not between one client's
    repositories, so repositories share a home (caches, downloaded toolchains) with the rest of their ecosystem:
    an explicit `sandbox.repositories.<id>.home_group`, else the one ecosystem the repository belongs to, else its
    own. A repository in several ecosystems gets its own home unless the operator names one: guessing which client
    it belongs to is exactly the mistake this is meant to prevent."""
    explicit = ((settings.get("repositories") or {}).get(repository_id) or {}).get("home_group")
    if explicit:
        group = explicit
    else:
        member_of = sorted(name for name, members in ecosystems.items() if repository_id in (members or []))
        group = member_of[0] if len(member_of) == 1 else repository_id
    if not GROUP_NAME.match(group):
        raise SandboxError(f"sandbox home group `{group}` must be letters, digits, '.', '_' or '-'")
    return group


def _private_copy_name(path: Path) -> str:
    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16] + "-" + path.name


def shared_cache_mounts(host_home: Path, private: Path) -> tuple[list[tuple[str, Path, Path]], dict[str, str]]:
    """Mounts that let a sandbox read the operator's own build caches instead of downloading its own copy, and the
    variables that point the tools at them. Nothing shared is writable: a client's build scripts can read what is
    cached but never plant something another client's build would run. Where a tool insists on writing next to
    what it reads (a lock file, a per-target cache), that one file or folder is private to the sandbox's group
    (under `private`) and the host's existing content is laid back over it read-only.

    - Gradle dependencies: `GRADLE_RO_DEP_CACHE`, Gradle's own read-only cache; misses download into the group home.
    - Gradle wrapper distributions: each fully unpacked one (`*.zip.ok`), with a private lock file.
    - Kotlin/Native compilers: each provisioned one, with a private `.lock` and a private `klib/cache`.

    Not shared: npm (no read-only cache mode) and Maven's local repository (a Maven build must write to it);
    those caches live in the group home. Reads the filesystem; creates only the private files and folders."""
    mounts: list[tuple[str, Path, Path]] = []
    env: dict[str, str] = {}

    def private_file(path: Path) -> Path:
        copy = private / "files" / _private_copy_name(path)
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.touch(exist_ok=True)
        return copy

    def private_directory(path: Path) -> Path:
        copy = private / "directories" / _private_copy_name(path)
        copy.mkdir(parents=True, exist_ok=True)
        return copy

    gradle_caches = host_home / ".gradle/caches"
    if (gradle_caches / "modules-2").is_dir():
        destination = SHARED_MOUNT_ROOT / "gradle-ro-dep-cache"
        mounts.append(("ro", gradle_caches, destination))
        env["GRADLE_RO_DEP_CACHE"] = str(destination)

    dists = host_home / ".gradle/wrapper/dists"
    for distribution in sorted(dists.glob("*/*")) if dists.is_dir() else []:
        if not distribution.is_dir() or distribution.is_symlink() or not any(distribution.glob("*.zip.ok")):
            continue
        mounts.append(("ro", distribution, distribution))
        for lock in sorted(distribution.glob("*.lck")):
            mounts.append(("rw", private_file(lock), lock))

    for compiler in sorted((host_home / ".konan").glob("kotlin-native-prebuilt-*")):
        lock = compiler / ".lock"
        if not compiler.is_dir() or compiler.is_symlink() or not (compiler / "provisioned.ok").is_file() or not lock.is_file():
            continue
        mounts.append(("ro", compiler, compiler))
        mounts.append(("rw", private_file(lock), lock))
        cache = compiler / "klib/cache"
        if cache.is_dir():
            mounts.append(("rw", private_directory(cache), cache))
            for built in sorted(cache.iterdir()):
                if built.is_dir() and not built.is_symlink():
                    mounts.append(("ro", built, built))
    return mounts, env


def _record_group_use(group_dir: Path, repository_id: str) -> None:
    """Which repositories use a group's home and when it was last used: what `esc-exec sandbox usage` shows and
    `prune --orphaned` decides from."""
    record_path = group_dir / GROUP_RECORD
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    repositories = sorted({*record.get("repositories", []), repository_id})
    record_path.write_text(json.dumps({"repositories": repositories, "last_used": int(time.time())}), encoding="utf-8")


def build_sandbox(
    *, level: str, repository_id: str, repository: Path, workdir: Path, settings: Mapping[str, Any] | None = None,
    host_env: Mapping[str, str] | None = None, host_home: Path | None = None,
    ecosystems: Mapping[str, list[str]] | None = None, frameworks: Iterable[Path] = (),
) -> Sandbox:
    """The sandbox for one run of `repository_id`, working in `workdir` (the task's worktree, or the repository
    itself for a run on the live checkout). `settings` is the registry's `sandbox:` section; `ecosystems` maps
    ecosystem name to repository ids (see `home_group`); `frameworks` are the registered framework checkouts,
    visible read-only because a repository's instructions point the agent at their documents."""
    settings = settings or {}
    host_env = dict(os.environ if host_env is None else host_env)
    host_home = (host_home or Path.home()).resolve()
    repository, workdir = repository.resolve(), workdir.resolve()
    if level not in LEVELS:
        raise SandboxError(f"unknown access level `{level}`; known levels: {', '.join(LEVELS)}")
    if level == TRUSTED:
        return Sandbox(level=TRUSTED, host_home=host_home, sandbox_home=host_home, repository=repository)
    if shutil.which("bwrap") is None:
        raise SandboxError(
            f"access level `{level}` needs bubblewrap (`bwrap`), which is not installed; install it "
            "(e.g. `sudo apt install bubblewrap`) or mark the repository `trusted` in the registry's `access:`"
        )
    if _inside(host_home, [repository]) or _inside(repository, [Path("/usr"), Path("/etc")]):
        raise SandboxError(f"repository {repository} cannot be sandboxed at that location")

    per_repository = (settings.get("repositories") or {}).get(repository_id) or {}
    group = home_group(repository_id, settings, ecosystems or {})
    group_dir = sandbox_root(settings, host_home, host_env) / group
    sandbox_home = group_dir / "home"
    sandbox_home.mkdir(parents=True, exist_ok=True)
    _record_group_use(group_dir, repository_id)
    shared, shared_env = (
        shared_cache_mounts(host_home, group_dir / "private") if settings.get("shared_caches", True) else ([], {})
    )

    toolchain_roots, binaries, path_entries = resolve_toolchains(
        DEFAULT_TOOLCHAIN_BINARIES, host_env.get("PATH", os.defpath),
    )
    extra_roots = [Path(path).expanduser().resolve() for path in settings.get("toolchains") or []]
    extra_roots += [Path(host_env[name]).resolve() for name in TOOLCHAIN_HOME_VARIABLES if host_env.get(name)]
    explicit_reads = [Path(path).expanduser().resolve() for path in per_repository.get("read_paths") or []]
    framework_roots = [Path(path).expanduser().resolve() for path in frameworks]
    read_paths = tuple(dict.fromkeys(
        path for path in [*toolchain_roots, *extra_roots, *framework_roots, *explicit_reads] if path.exists()
    ))

    # Claude Code's login is the one host credential that crosses into a sandbox: the agent cannot run without it,
    # and it is bound alone, never with the rest of ~/.claude (history, other sessions' transcripts, settings).
    bind_files: list[Path] = []
    credentials = host_home / CLAUDE_CREDENTIALS
    if credentials.is_file():
        (sandbox_home / CLAUDE_CREDENTIALS).parent.mkdir(parents=True, exist_ok=True)
        bind_files.append(credentials)

    # Git: the agent may stage, diff and inspect, but nothing it writes may run later or move a branch. `hooks/`,
    # `config` (core.hooksPath, core.fsmonitor) and `info/` would give code execution on the operator's next git
    # command, and `refs/` would let it move `main`; they stay read-only. Only the content-addressed object store
    # (where `git add` writes) is reopened. escape-ai commits the task's worktree itself, outside the sandbox
    # (esc_exec.worktree.finalize_worktree), so the agent never needs to.
    writable: list[Path] = []
    protected: list[Path] = []
    reopened: list[Path] = []
    git_directory = repository / ".git"
    if level == SANDBOXED:
        if workdir == repository:
            writable.append(repository)
            if git_directory.is_dir():
                protected.append(git_directory)
        else:
            writable.append(workdir)
            admin = git_admin_directory(workdir)
            if admin is not None:
                writable.append(admin)
        if (git_directory / "objects").is_dir():
            reopened.append(git_directory / "objects")

    visible = (*SYSTEM_READ_ONLY, host_home, *read_paths, repository)
    usable_path = tuple(
        entry for entry in dict.fromkeys([
            *path_entries, *(Path(part) for part in host_env.get("PATH", "").split(os.pathsep) if part),
        ])
        if _inside(entry, (*SYSTEM_READ_ONLY, *read_paths)) or entry in (Path("/bin"), Path("/sbin"))
    )
    env = {
        **sandbox_environment(host_env, host_home, usable_path, list(per_repository.get("env_passthrough") or []), visible),
        **shared_env,
    }
    visible_binaries = {name: real for name, real in binaries.items() if _inside(real, (*SYSTEM_READ_ONLY, *read_paths))}
    return Sandbox(
        level=level, host_home=host_home, sandbox_home=sandbox_home, repository=repository,
        writable=tuple(writable), protected=tuple(protected), reopened=tuple(reopened), read_paths=read_paths,
        bind_files=tuple(bind_files), shared=tuple(shared), group=group,
        path_entries=usable_path, env=env, binaries=visible_binaries,
    )


def trusted_sandbox() -> Sandbox:
    """The pass-through sandbox: callers that are given no sandbox behave exactly as before."""
    home = Path.home()
    return Sandbox(level=TRUSTED, host_home=home, sandbox_home=home, repository=Path("/"))


def run_sandbox(
    registry_path: Path, repository_id: str, repository: Path, workdir: Path, work_type: str | None,
) -> Sandbox:
    """The sandbox for a run, from the machine-local registry: the one entry point adapters and the orchestrator
    share, so the agent, `worktree_setup` and the verification gates of a run always get the same sandbox."""
    from esc_exec.registry import configured_access_level, ecosystem_members, framework_paths, sandbox_settings

    level = resolve_access_level(configured_access_level(registry_path, repository_id), work_type)
    return build_sandbox(
        level=level, repository_id=repository_id, repository=repository, workdir=workdir,
        settings=sandbox_settings(registry_path), ecosystems=ecosystem_members(registry_path),
        frameworks=framework_paths(registry_path),
    )


def require_trusted(sandbox_level: str, provider: str) -> None:
    """Adapters that cannot run their agent inside the sandbox yet refuse a stricter level instead of silently
    running it unsandboxed."""
    if sandbox_level != TRUSTED:
        raise SandboxError(
            f"the {provider} adapter cannot run at access level `{sandbox_level}` yet (only claude-code is "
            "sandboxed); use claude-code, or mark the repository `trusted` under `access.repositories` in the registry"
        )


# --- usage and pruning (`esc-exec sandbox usage|prune`) -----------------------------------------------------------


def _size(path: Path) -> int:
    total = 0
    for directory, _, files in os.walk(path):  # os.walk does not follow symlinks by default
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except OSError:
                continue
    return total


def sandbox_usage(root: Path, expected_groups: Mapping[str, list[str]]) -> list[dict[str, Any]]:
    """One entry per sandbox home under `root`: its size, when it was last used, which repositories have used it,
    and whether any registered repository still maps to it (`expected_groups`: group -> repository ids)."""
    entries = []
    for group_dir in sorted(root.iterdir()) if root.is_dir() else []:
        if not group_dir.is_dir() or group_dir.is_symlink():
            continue
        try:
            record = json.loads((group_dir / GROUP_RECORD).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = {}
        entries.append({
            "group": group_dir.name,
            "path": str(group_dir),
            "bytes": _size(group_dir),
            "last_used": record.get("last_used"),
            "used_by": record.get("repositories", []),
            "registered": expected_groups.get(group_dir.name, []),
        })
    return entries


def prune_groups(root: Path, groups: list[str]) -> list[dict[str, Any]]:
    """Delete the named sandbox homes. Each must be a plain directory directly under `root` (never a symlink, never
    a path that resolves elsewhere). A run in progress for that group loses its caches: prune when idle."""
    removed = []
    resolved_root = root.resolve()
    for group in groups:
        if not GROUP_NAME.match(group):
            raise SandboxError(f"not a sandbox group name: {group!r}")
        target = root / group
        if target.is_symlink() or not target.is_dir() or target.resolve().parent != resolved_root:
            raise SandboxError(f"no sandbox home `{group}` under {root}")
        size = _size(target)
        shutil.rmtree(target)
        removed.append({"group": group, "bytes": size})
    return removed
