"""Execute an opt-in post-bump hook before the action owns the version commit."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from auto_changelog_release_action.process_utils import run_command, run_git, run_git_stdout
from auto_changelog_release_action.versioning import extract_version

# PATH and HOME are needed by runner-installed tools and their toolchain caches.
# Forward only named runtime/toolchain settings, never the entire runner environment.
HOOK_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "RUSTUP_TOOLCHAIN",
)


@dataclass(frozen=True)
class GitState:
    """Logical Git state that a working-tree transformation must preserve."""

    head: str
    ref: str
    refs: str
    index: str


@dataclass(frozen=True)
class HookContext:
    root: Path
    files: tuple[str, ...]
    git_state: GitState
    environment: dict[str, str] = field(repr=False)
    git_environment: dict[str, str] = field(repr=False)


def _hook_environment(additional_env: str = "") -> dict[str, str]:
    env = {key: os.environ[key] for key in HOOK_ENV_KEYS if key in os.environ}
    for line in additional_env.splitlines():
        key = line.strip()
        if not key:
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError("post_version_bump_env must contain only environment variable names")
        if key not in os.environ:
            raise ValueError(f"Requested hook environment variable is not set: {key}")
        env[key] = os.environ[key]
    env.setdefault("PATH", os.defpath)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _git_environment() -> dict[str, str]:
    # Preserve the runner's Git configuration paths and commit identity without
    # inheriting unrelated secrets or the explicitly forwarded hook variables.
    env = _hook_environment()
    for key in (
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_COMMITTER_DATE",
    ):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


def capture_git_state(root: Path, env: dict[str, str]) -> GitState:
    """Capture refs and logical index entries, not Git's internal cache files."""
    return GitState(
        head=run_git_stdout(["rev-parse", "HEAD"], cwd=root, env=env),
        ref=run_git_stdout(["rev-parse", "--symbolic-full-name", "HEAD"], cwd=root, env=env),
        refs=run_git(
            ["for-each-ref", "--sort=refname", "--format=%(refname) %(objectname) %(symref)"],
            cwd=root,
            env=env,
        ).stdout,
        index=run_git(["ls-files", "--stage", "-v", "-z"], cwd=root, env=env).stdout,
    )


def _status(root: Path, env: dict[str, str]) -> list[str]:
    result = run_git(
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
            "--ignore-submodules=none",
        ],
        cwd=root,
        env=env,
    )
    return [entry for entry in result.stdout.split("\0") if entry]


def _validate_file(root: Path, value: str, *, required: bool) -> str:
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError(f"Invalid repository-relative version bump file: {value!r}")
    target = root / path
    if target.resolve() != target or target.is_symlink():
        raise ValueError(f"Version bump file must not traverse symlinks: {value!r}")
    if (required or target.exists()) and not target.is_file():
        raise ValueError(f"Version bump file must be a regular file: {value!r}")
    return path.as_posix()


def prepare_hook(
    version_file: str, additional_files: str, additional_env: str = ""
) -> HookContext:
    """Validate the opt-in hook prerequisites before modifying the version file."""
    # The release flow expects the normal repository and index. Do not validate
    # one Git context and later publish from another.
    for key in ("GIT_INDEX_FILE", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        if key in os.environ:
            raise ValueError(f"Post-version-bump hook does not support {key}")
    environment = _hook_environment(additional_env)
    git_environment = _git_environment()
    root = Path(run_git_stdout(["rev-parse", "--show-toplevel"], env=git_environment)).resolve()
    if Path.cwd().resolve() != root:
        raise RuntimeError("Post-version-bump hook requires the repository root")
    if _status(root, git_environment):
        raise RuntimeError("Post-version-bump hook requires a clean worktree and index")
    primary = _validate_file(root, version_file, required=True)
    files = [primary]
    for line in additional_files.splitlines():
        if line.strip():
            files.append(_validate_file(root, line.strip(), required=False))
    git_state = capture_git_state(root, git_environment)
    # ls-files -v uses lowercase for assume-unchanged and S for skip-worktree.
    # An existing flag can cause git add to silently omit a modified file.
    for entry in git_state.index.split("\0"):
        if not entry:
            continue
        metadata, _, path = entry.partition("\t")
        flag = metadata[0]
        if path in files and (flag.islower() or flag == "S"):
            raise ValueError(
                f"Version bump file has assume-unchanged or skip-worktree set: {path!r}"
            )
    return HookContext(
        root=root,
        files=tuple(dict.fromkeys(files)),
        git_state=git_state,
        environment=environment,
        git_environment=git_environment,
    )


def run_hook(
    context: HookContext,
    script: str,
    *,
    version_before: str,
    version_after: str,
    bump: str,
    version_regex: str,
) -> None:
    """Run trusted workflow code, then verify its effects before staging any files."""
    env = context.environment.copy()
    env.update(
        VERSION_BEFORE=version_before,
        VERSION_AFTER=version_after,
        VERSION_BUMP=bump,
        VERSION_FILE=context.files[0],
    )
    result = run_command(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=context.root,
        env=env,
        stdin=subprocess.DEVNULL,
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)

    if capture_git_state(context.root, context.git_environment) != context.git_state:
        raise RuntimeError("Post-version-bump hook modified Git state")

    for entry in _status(context.root, context.git_environment):
        if entry[:2] != "??" and entry[0] != " ":
            raise RuntimeError("Post-version-bump hook must not stage changes")
        if entry[3:] not in context.files:
            raise RuntimeError(f"Post-version-bump hook changed an undeclared file: {entry[3:]}")

    for file in context.files:
        _validate_file(context.root, file, required=True)
    primary = context.root / context.files[0]
    if extract_version(primary.read_text(encoding="utf-8"), version_regex) != version_after:
        raise RuntimeError("Post-version-bump hook changed the authoritative version")
