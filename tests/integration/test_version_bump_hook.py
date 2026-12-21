from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from auto_changelog_release_action import action_runtime
from auto_changelog_release_action.git_cliff_version import VERSION_FILE_NAME
from auto_changelog_release_action.release_flow import ReleaseConfig, ReleaseFlowResult
from auto_changelog_release_action.version_bump_flow import VersionBumpConfig, run_version_bump
from tests.support.git_repo import LocalGitRepo, init_local_git_repo


@pytest.fixture
def bump_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalGitRepo:
    repo = init_local_git_repo(tmp_path)
    repo.write("VERSION", "1.2.3\n")
    repo.write("project.lock", "1.2.3\n")
    repo.write("unrelated.txt", "original\n")
    repo.commit_all("feat: initial version")
    repo.write("feature.txt", "new feature\n")
    repo.commit_all("fix: regression")
    monkeypatch.chdir(repo.root)
    return repo


def config(
    repo: LocalGitRepo,
    script: str = "",
    files: str = "",
    *,
    patterns: str = "^fix:",
    forwarded_env: str = "",
) -> VersionBumpConfig:
    return VersionBumpConfig(
        version_file="VERSION",
        version_regex=r"^([^\n]+)$",
        major_patterns_raw="",
        minor_patterns_raw="",
        patch_patterns_raw=patterns,
        revision_range=f"{repo.rev_parse('HEAD^')}..{repo.rev_parse('HEAD')}",
        allow_non_main_release=False,
        git_ref="refs/heads/main",
        post_version_bump=script,
        version_bump_files=files,
        post_version_bump_env=forwarded_env,
    )


def test_existing_bump_without_hook_only_commits_primary_file(bump_repo: LocalGitRepo) -> None:
    result = run_version_bump(config(bump_repo))
    assert result.version_after == "1.2.4"
    assert bump_repo.run("show", "HEAD:VERSION") == "1.2.4"
    assert bump_repo.run("show", "HEAD:project.lock") == "1.2.3"
    assert bump_repo.head_subject() == "chore(version): bump version to 1.2.4"


def test_hook_synchronizes_files_in_same_commit(
    bump_repo: LocalGitRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELEASE_PUBLISH_TOKEN", "secret")
    monkeypatch.setenv("UNRELATED_SECRET", "secret")
    script = """
test -z "${RELEASE_PUBLISH_TOKEN+x}"
test -z "${UNRELATED_SECRET+x}"
test "$VERSION_BEFORE" = 1.2.3
test "$VERSION_AFTER" = 1.2.4
test "$VERSION_BUMP" = patch
test "$(cat "$VERSION_FILE")" = "$VERSION_AFTER"
printf '%s\\n' "$VERSION_AFTER" > project.lock
printf '%s\\n' "$VERSION_AFTER" > "extra file"
"""
    result = run_version_bump(config(bump_repo, script, "project.lock\nextra file"))
    assert result.version_after == "1.2.4"
    assert bump_repo.run("show", "HEAD:VERSION") == "1.2.4"
    assert bump_repo.run("show", "HEAD:project.lock") == "1.2.4"
    assert bump_repo.run("show", "HEAD:extra file") == "1.2.4"
    committed_files = bump_repo.run("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    assert set(committed_files.splitlines()) == {
        "VERSION",
        "project.lock",
        "extra file",
    }
    assert bump_repo.run("status", "--porcelain") == ""


def test_runtime_forwards_only_requested_hook_environment(
    bump_repo: LocalGitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = """
test "$PACKAGE_TOKEN" = "example token"
test "${EMPTY_SETTING+x}" = x
test -z "$EMPTY_SETTING"
test -z "${RELEASE_PUBLISH_TOKEN+x}"
test -z "${UNRELATED_SECRET+x}"
test "$VERSION_AFTER" = 1.2.4
cp "$VERSION_FILE" project.lock
"""
    pre_commit = bump_repo.root / ".git/hooks/pre-commit"
    pre_commit.write_text(
        '#!/bin/sh\nset -e\ntest -z "${PACKAGE_TOKEN+x}"\n'
        'test -z "${RELEASE_PUBLISH_TOKEN+x}"\ntouch .git/commit-environment-checked\n',
        encoding="utf-8",
    )
    pre_commit.chmod(0o700)
    bump_repo.run("config", "core.hooksPath", str(pre_commit.parent))
    (tmp_path / VERSION_FILE_NAME).write_text('GIT_CLIFF_VERSION="v2.14.2"\n', encoding="utf-8")
    environment = {
        "GITHUB_ACTION_PATH": str(tmp_path),
        "GITHUB_API_URL": "https://git.example.invalid/api/v1",
        "GITHUB_SERVER_URL": "https://git.example.invalid",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_OUTPUT": "",
        "GITHUB_ENV": "",
        "GITHUB_EVENT_BEFORE": bump_repo.rev_parse("HEAD^"),
        "GITHUB_SHA": bump_repo.rev_parse("HEAD"),
        "RANGE": f"{bump_repo.rev_parse('HEAD^')}..{bump_repo.rev_parse('HEAD')}",
        "VERSION_FILE": "VERSION",
        "VERSION_REGEX": r"^([^\n]+)$",
        "MAJOR_PATTERNS": "",
        "MINOR_PATTERNS": "",
        "PATCH_PATTERNS": "^fix:",
        "POST_VERSION_BUMP": script,
        "POST_VERSION_BUMP_ENV": "PACKAGE_TOKEN\nEMPTY_SETTING",
        "VERSION_BUMP_FILES": "project.lock",
        "PACKAGE_TOKEN": "example token",
        "EMPTY_SETTING": "",
        "RELEASE_PUBLISH_TOKEN": "release secret",
        "UNRELATED_SECRET": "unrelated secret",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(action_runtime, "ensure_cliff_config", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        action_runtime, "install_git_cliff", lambda *args, **kwargs: Path("/fake/git-cliff")
    )

    def fake_release(release_config: ReleaseConfig, *, cwd: Path) -> ReleaseFlowResult:
        assert release_config.version == "1.2.4"
        assert cwd == bump_repo.root
        assert bump_repo.run("show", "HEAD:project.lock") == "1.2.4"
        return ReleaseFlowResult(
            release_created=True, release_prerelease=False, release_tag="v1.2.4"
        )

    monkeypatch.setattr(action_runtime, "run_release_flow", fake_release)
    action_runtime.run_action_runtime(action_runtime.config_from_environment())
    assert (bump_repo.root / ".git/commit-environment-checked").is_file()
    assert bump_repo.run("show", "HEAD:VERSION") == "1.2.4"
    assert bump_repo.run("show", "HEAD:project.lock") == "1.2.4"


@pytest.mark.parametrize(
    ("script", "forwarded_env"),
    [
        ("true", "NOT_SET"),
        ("true", "PACKAGE_TOKEN=secret"),
        ("", "PACKAGE_TOKEN"),
    ],
)
def test_invalid_hook_environment_rejected_before_bump(
    bump_repo: LocalGitRepo,
    monkeypatch: pytest.MonkeyPatch,
    script: str,
    forwarded_env: str,
) -> None:
    monkeypatch.delenv("NOT_SET", raising=False)
    monkeypatch.setenv("PACKAGE_TOKEN", "secret")
    head = bump_repo.rev_parse("HEAD")
    with pytest.raises(ValueError) as error:
        run_version_bump(config(bump_repo, script, forwarded_env=forwarded_env))
    assert "secret" not in str(error.value)
    assert bump_repo.rev_parse("HEAD") == head
    assert bump_repo.read("VERSION") == "1.2.3\n"
    assert bump_repo.run("status", "--porcelain") == ""


@pytest.mark.parametrize(
    "script",
    [
        "false\ntrue",
        "false | true",
        "printf changed > unrelated.txt",
        "printf changed > undeclared.txt",
        "printf 9.9.9 > VERSION",
        "git add VERSION",
        "rm project.lock",
        "rm project.lock; ln -s unrelated.txt project.lock",
    ],
)
def test_invalid_hook_never_creates_version_commit(bump_repo: LocalGitRepo, script: str) -> None:
    head = bump_repo.rev_parse("HEAD")
    with pytest.raises((RuntimeError, ValueError, subprocess.CalledProcessError)):
        run_version_bump(config(bump_repo, script, "project.lock"))
    assert bump_repo.rev_parse("HEAD") == head
    assert bump_repo.run("tag") == ""


def test_hook_stdin_reader_cannot_consume_following_commands(bump_repo: LocalGitRepo) -> None:
    script = 'cat >/dev/null\ncp "$VERSION_FILE" project.lock'
    result = run_version_bump(config(bump_repo, script, "project.lock"))
    assert result.version_after == "1.2.4"
    assert bump_repo.run("show", "HEAD:project.lock") == "1.2.4"


def test_hook_stdin_reader_cannot_hide_failure(bump_repo: LocalGitRepo) -> None:
    head = bump_repo.rev_parse("HEAD")
    with pytest.raises(subprocess.CalledProcessError) as error:
        run_version_bump(config(bump_repo, "cat >/dev/null\nexit 7"))
    assert error.value.returncode == 7
    assert bump_repo.rev_parse("HEAD") == head


def test_hook_created_commit_is_rejected(bump_repo: LocalGitRepo) -> None:
    with pytest.raises(RuntimeError):
        run_version_bump(config(bump_repo, "git commit --allow-empty -m unexpected"))
    assert bump_repo.head_subject() == "unexpected"
    assert bump_repo.run("tag") == ""


@pytest.mark.parametrize(
    "script",
    [
        'git tag "v$VERSION_AFTER"',
        "git tag -d existing",
        "git tag -f existing HEAD^",
        "git branch unexpected",
        "git update-ref refs/remotes/origin/main HEAD",
        "git update-index --assume-unchanged unrelated.txt",
        "git update-index --skip-worktree unrelated.txt",
    ],
)
def test_hook_git_state_changes_are_rejected(bump_repo: LocalGitRepo, script: str) -> None:
    bump_repo.tag("existing")
    head = bump_repo.rev_parse("HEAD")
    with pytest.raises(RuntimeError):
        run_version_bump(config(bump_repo, script))
    assert bump_repo.rev_parse("HEAD") == head
    assert bump_repo.run("show", "HEAD:VERSION") == "1.2.3"


def test_hook_allows_read_only_git_operations(bump_repo: LocalGitRepo) -> None:
    bump_repo.tag("existing")
    script = """
test "$GIT_OPTIONAL_LOCKS" = 0
git log -1
git describe --tags
git rev-parse HEAD
git status
cp "$VERSION_FILE" project.lock
"""
    result = run_version_bump(config(bump_repo, script, "project.lock"))
    assert result.version_after == "1.2.4"
    assert bump_repo.run("show", "HEAD:project.lock") == "1.2.4"
    assert bump_repo.run("tag") == "existing"


@pytest.mark.parametrize("files", ["../outside", "/tmp/outside", ".git/config"])
def test_invalid_paths_rejected_before_bump(bump_repo: LocalGitRepo, files: str) -> None:
    with pytest.raises(ValueError):
        run_version_bump(config(bump_repo, "true", files))
    assert bump_repo.read("VERSION") == "1.2.3\n"


def test_dirty_worktree_rejected_before_bump(bump_repo: LocalGitRepo) -> None:
    bump_repo.write("unrelated.txt", "local change\n")
    with pytest.raises(RuntimeError):
        run_version_bump(config(bump_repo, "true"))
    assert bump_repo.read("VERSION") == "1.2.3\n"


@pytest.mark.parametrize("file", ["VERSION", "project.lock"])
@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_preexisting_index_flags_rejected_before_bump(
    bump_repo: LocalGitRepo, file: str, flag: str
) -> None:
    bump_repo.run("update-index", flag, file)
    head = bump_repo.rev_parse("HEAD")

    with pytest.raises(ValueError):
        run_version_bump(config(bump_repo, 'cp "$VERSION_FILE" project.lock', "project.lock"))

    assert bump_repo.rev_parse("HEAD") == head
    assert bump_repo.read("VERSION") == "1.2.3\n"
    assert bump_repo.read("project.lock") == "1.2.3\n"


def test_alternate_index_rejected_before_bump(
    bump_repo: LocalGitRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alternate_index = tmp_path / "alternate-index"
    shutil.copyfile(bump_repo.root / ".git/index", alternate_index)
    monkeypatch.setenv("GIT_INDEX_FILE", str(alternate_index))
    bump_repo.write("unrelated.txt", "staged in alternate index\n")
    bump_repo.run("add", "unrelated.txt")
    bump_repo.write("unrelated.txt", "original\n")
    head = bump_repo.rev_parse("HEAD")
    before = alternate_index.read_bytes()

    with pytest.raises(ValueError):
        run_version_bump(config(bump_repo, 'cp "$VERSION_FILE" project.lock', "project.lock"))

    assert bump_repo.rev_parse("HEAD") == head
    assert bump_repo.read("VERSION") == "1.2.3\n"
    assert bump_repo.read("project.lock") == "1.2.3\n"
    assert alternate_index.read_bytes() == before


def test_hook_skipped_when_no_bump_matches(bump_repo: LocalGitRepo) -> None:
    head = bump_repo.rev_parse("HEAD")
    result = run_version_bump(config(bump_repo, "exit 7", patterns="^feat:"))
    assert not result.version_bumped
    assert bump_repo.rev_parse("HEAD") == head
