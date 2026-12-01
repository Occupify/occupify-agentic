"""Tests for local Git operations and patch management."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from sync_engine.git_ops import (
    apply_patch_or_commit,
    calculate_patch,
    clone_or_fetch,
    create_branch,
    ensure_clean_working_tree,
    get_head_sha,
    is_ancestor,
    is_clean_working_tree,
)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """Create a temporary git repository with initial commit."""
    repo_dir = tmp_path / "test_repo"
    repo_dir.mkdir()

    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Initial Author"
    env["GIT_AUTHOR_EMAIL"] = "initial@example.com"
    env["GIT_COMMITTER_NAME"] = "Initial Committer"
    env["GIT_COMMITTER_EMAIL"] = "committer@example.com"

    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Initial Author"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "initial@example.com"], cwd=repo_dir, check=True)

    test_file = repo_dir / "README.md"
    test_file.write_text("# Project Occupify\n")

    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=repo_dir, env=env, check=True)

    return repo_dir


def test_get_head_sha(git_repo: Path) -> None:
    sha = get_head_sha(str(git_repo), branch="main")
    assert isinstance(sha, str)
    assert len(sha) == 40


def test_create_branch_and_is_ancestor(git_repo: Path) -> None:
    initial_sha = get_head_sha(str(git_repo), branch="main")

    # Create new branch
    create_branch(str(git_repo), "feature-sync", start_point="main")

    # Make commit on feature-sync
    new_file = git_repo / "feature.py"
    new_file.write_text("print('hello world')\n")
    subprocess.run(["git", "add", "feature.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "Add feature"], cwd=git_repo, check=True)

    feature_sha = get_head_sha(str(git_repo), branch="feature-sync")

    assert initial_sha != feature_sha
    # initial_sha should be ancestor of feature-sync
    assert is_ancestor(str(git_repo), ancestor_sha=initial_sha, descendant_sha=feature_sha) is True
    # feature_sha should NOT be ancestor of initial_sha
    assert is_ancestor(str(git_repo), ancestor_sha=feature_sha, descendant_sha=initial_sha) is False


def test_calculate_patch(git_repo: Path) -> None:
    initial_sha = get_head_sha(str(git_repo), branch="main")

    new_file = git_repo / "new_service.py"
    new_file.write_text("def service():\n    return 'OK'\n")
    subprocess.run(["git", "add", "new_service.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "feat: new service"], cwd=git_repo, check=True)

    head_sha = get_head_sha(str(git_repo), branch="main")

    patch = calculate_patch(str(git_repo), base_sha=initial_sha, head_sha=head_sha)
    assert "diff --git" in patch
    assert "new_service.py" in patch
    assert "+def service():" in patch


def test_apply_patch_or_commit_preserves_attribution(git_repo: Path, tmp_path: Path) -> None:
    # 1. Create a change in git_repo
    initial_sha = get_head_sha(str(git_repo), branch="main")
    hello_file = git_repo / "hello.txt"
    hello_file.write_text("Hello Sync Engine\n")
    subprocess.run(["git", "add", "hello.txt"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "Add hello"], cwd=git_repo, check=True)
    head_sha = get_head_sha(str(git_repo), branch="main")

    patch = calculate_patch(str(git_repo), initial_sha, head_sha)

    # 2. Clone repo to target destination
    target_repo = tmp_path / "dest_repo"
    clone_or_fetch(str(git_repo), str(target_repo), branch="main")

    # 3. Create sync branch
    create_branch(str(target_repo), "sync/test-pr", start_point="main")
    # Reset target branch to initial commit so the patch can apply
    subprocess.run(["git", "reset", "--hard", initial_sha], cwd=target_repo, check=True)

    # 4. Apply patch with author metadata and co-authors
    author_name = "Alice Contributor"
    author_email = "alice@contributor.org"
    author_date = "2026-11-05T09:30:00+07:00"
    commit_msg = "feat(hello): add greeting file"
    co_authors = [("Bob Reviewer", "bob@reviewer.org")]

    success, err = apply_patch_or_commit(
        repo_dir=str(target_repo),
        patch_text=patch,
        author_name=author_name,
        author_email=author_email,
        author_date=author_date,
        commit_message=commit_msg,
        co_authors=co_authors,
    )

    assert success is True
    assert err is None

    # Verify commit metadata
    log_author = subprocess.run(
        ["git", "log", "-1", "--format=%an <%ae>"],
        cwd=target_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert log_author == f"{author_name} <{author_email}>"

    log_body = subprocess.run(
        ["git", "log", "-1", "--format=%B"],
        cwd=target_repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert "feat(hello): add greeting file" in log_body
    assert "Co-authored-by: Bob Reviewer <bob@reviewer.org>" in log_body


def test_apply_patch_conflict_handling(git_repo: Path, tmp_path: Path) -> None:
    # 1. Modify README in git_repo
    initial_sha = get_head_sha(str(git_repo), branch="main")
    readme = git_repo / "README.md"
    readme.write_text("# Project Occupify\nVersion 1.0\nLine from source.\n")
    subprocess.run(["git", "add", "README.md"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "Update readme on source"], cwd=git_repo, check=True)
    head_sha = get_head_sha(str(git_repo), branch="main")

    patch = calculate_patch(str(git_repo), initial_sha, head_sha)

    # 2. Clone repo to destination
    target_repo = tmp_path / "dest_repo_conflict"
    clone_or_fetch(str(git_repo), str(target_repo), branch="main")
    subprocess.run(["git", "reset", "--hard", initial_sha], cwd=target_repo, check=True)

    # 3. Create incompatible change in destination README
    dest_readme = target_repo / "README.md"
    dest_readme.write_text("# Incompatible Occupify Header\nCompletely different content.\n")
    subprocess.run(["git", "add", "README.md"], cwd=target_repo, check=True)
    subprocess.run(["git", "commit", "-m", "Conflicting local commit"], cwd=target_repo, check=True)

    # 4. Attempt to apply patch
    success, err = apply_patch_or_commit(
        repo_dir=str(target_repo),
        patch_text=patch,
        author_name="Alice Contributor",
        author_email="alice@contributor.org",
        author_date="2026-11-05T09:30:00Z",
        commit_message="Update readme",
    )

    # Should detect conflict and abort cleanly
    assert success is False
    assert err is not None
    assert is_clean_working_tree(str(target_repo)) is True


def test_clean_working_tree_functions(git_repo: Path) -> None:
    # Initially clean
    assert is_clean_working_tree(str(git_repo)) is True
    assert ensure_clean_working_tree(str(git_repo)) is True

    # Make working tree dirty
    dirty_file = git_repo / "untracked.tmp"
    dirty_file.write_text("dirty content")

    assert is_clean_working_tree(str(git_repo)) is False

    # ensure_clean_working_tree should clean it up
    cleaned = ensure_clean_working_tree(str(git_repo))
    assert cleaned is True
    assert is_clean_working_tree(str(git_repo)) is True
    assert not dirty_file.exists()


def test_clone_or_fetch_detached_head_remote(tmp_path: Path) -> None:
    """Test clone_or_fetch against a remote repo in detached HEAD state (e.g. Jenkins)."""
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=remote_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=remote_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=remote_dir, check=True)
    (remote_dir / "README.md").write_text("hello")
    subprocess.run(["git", "add", "."], cwd=remote_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=remote_dir, check=True)

    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=remote_dir, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(
        ["git", "update-ref", "refs/remotes/origin/main", sha], cwd=remote_dir, check=True
    )
    subprocess.run(["git", "checkout", "--detach", sha], cwd=remote_dir, check=True)
    subprocess.run(["git", "branch", "-D", "main"], cwd=remote_dir, check=True)

    target_dir = tmp_path / "target"
    # First clone
    clone_or_fetch(repo_url=str(remote_dir), target_dir=str(target_dir), branch="main")
    assert target_dir.exists()

    # Second fetch into existing repo
    clone_or_fetch(repo_url=str(remote_dir), target_dir=str(target_dir), branch="main")
    assert target_dir.exists()


def test_push_branch_with_force(tmp_path: Path, monkeypatch) -> None:
    """Test push_branch passes --force flag when force=True."""
    from sync_engine.git_ops import push_branch

    captured_cmds = []

    def mock_run_git(cmd, **kwargs):
        captured_cmds.append(cmd)
        import subprocess

        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("sync_engine.git_ops._run_git", mock_run_git)

    push_branch(
        repo_dir=str(tmp_path),
        branch_name="sync/b/pr-1",
        remote_url="https://github.com/example/repo.git",
        token="secret",
        force=True,
    )

    assert len(captured_cmds) == 1
    assert "--force" in captured_cmds[0]
    assert "-u" in captured_cmds[0]
    assert "sync/b/pr-1" in captured_cmds[0]


def test_apply_patch_or_commit_tree_fallback(tmp_path: Path) -> None:
    """Test apply_patch_or_commit falls back to source tree extraction when patch check fails."""
    source_dir = tmp_path / "src_repo"
    target_dir = tmp_path / "tgt_repo"
    source_dir.mkdir()
    target_dir.mkdir()

    # Init source repo
    subprocess.run(["git", "init", "-b", "main"], cwd=source_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source_dir, check=True)
    (source_dir / "app.py").write_text("print('version 2')\n")
    subprocess.run(["git", "add", "."], cwd=source_dir, check=True)
    subprocess.run(["git", "commit", "-m", "v2 commit"], cwd=source_dir, check=True)
    sha_v2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source_dir, capture_output=True, text=True
    ).stdout.strip()

    # Init target repo with different base (so patch fails)
    subprocess.run(["git", "init", "-b", "main"], cwd=target_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=target_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=target_dir, check=True)
    (target_dir / "app.py").write_text("print('completely different')\n")
    subprocess.run(["git", "add", "."], cwd=target_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial target"], cwd=target_dir, check=True)

    # Deliberately invalid patch to trigger check failure
    bad_patch = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -10,3 +10,4 @@
 non_existent_context_lines
"""

    success, err = apply_patch_or_commit(
        repo_dir=str(target_dir),
        patch_text=bad_patch,
        author_name="Dev",
        author_email="dev@example.com",
        author_date="2026-11-13T10:00:00Z",
        commit_message="Sync app.py via fallback",
        source_dir=str(source_dir),
        source_commit_sha=sha_v2,
        changed_files=["app.py"],
    )

    assert success is True
    assert err is None
    # File in target must now match source v2
    assert (target_dir / "app.py").read_text() == "print('version 2')\n"


def test_apply_patch_or_commit_tree_fallback_binary_file(tmp_path: Path) -> None:
    """Test apply_patch_or_commit correctly extracts binary files (e.g. PDFs) during fallback."""
    source_dir = tmp_path / "src_repo_bin"
    target_dir = tmp_path / "tgt_repo_bin"
    source_dir.mkdir()
    target_dir.mkdir()

    # Init source repo with a binary file containing non-UTF8 bytes (e.g. byte 0x93)
    subprocess.run(["git", "init", "-b", "main"], cwd=source_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source_dir, check=True)

    binary_data = b"%PDF-1.4\x93\x00\xff\xfe\xca\xfe\xba\xbe\n"
    (source_dir / "document.pdf").write_bytes(binary_data)
    subprocess.run(["git", "add", "."], cwd=source_dir, check=True)
    subprocess.run(["git", "commit", "-m", "add binary document"], cwd=source_dir, check=True)
    sha_bin = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source_dir, capture_output=True, text=True
    ).stdout.strip()

    # Init target repo with different base
    subprocess.run(["git", "init", "-b", "main"], cwd=target_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=target_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=target_dir, check=True)
    (target_dir / "README.md").write_text("initial target\n")
    subprocess.run(["git", "add", "."], cwd=target_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=target_dir, check=True)

    # Deliberately invalid patch to trigger check failure and fallback
    bad_patch = """diff --git a/document.pdf b/document.pdf
--- a/document.pdf
+++ b/document.pdf
@@ -10,3 +10,4 @@
 non_existent_context_lines
"""

    success, err = apply_patch_or_commit(
        repo_dir=str(target_dir),
        patch_text=bad_patch,
        author_name="Dev",
        author_email="dev@example.com",
        author_date="2026-11-13T10:00:00Z",
        commit_message="Sync document.pdf via fallback",
        source_dir=str(source_dir),
        source_commit_sha=sha_bin,
        changed_files=["document.pdf"],
    )

    assert success is True, f"Expected success but got error: {err}"
    assert err is None
    # Binary file in target must exactly match original raw bytes
    assert (target_dir / "document.pdf").read_bytes() == binary_data


def test_find_merged_prs_from_history_ignores_side_branch_back_merge(git_repo: Path) -> None:
    """Only first-parent merges into main should be detected, not back-merges into feature branches."""
    from sync_engine.git_ops import GitOps

    baseline_sha = get_head_sha(str(git_repo), branch="main")

    # Feature branch commits
    subprocess.run(["git", "checkout", "-b", "feat/uc3"], cwd=git_repo, check=True)
    (git_repo / "feat.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "feat.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add uc3"], cwd=git_repo, check=True)

    # Advance main independently
    subprocess.run(["git", "checkout", "main"], cwd=git_repo, check=True)
    (git_repo / "other.py").write_text("y = 2\n")
    subprocess.run(["git", "add", "other.py"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "chore: advance main"], cwd=git_repo, check=True)

    # Back-merge main into feature branch (should be ignored)
    subprocess.run(["git", "checkout", "feat/uc3"], cwd=git_repo, check=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "main", "-m", "Merge branch 'main' into feat/uc3"],
        cwd=git_repo,
        check=True,
    )

    # Merge PR #79 into main (should be detected)
    subprocess.run(["git", "checkout", "main"], cwd=git_repo, check=True)
    subprocess.run(
        [
            "git",
            "merge",
            "--no-ff",
            "feat/uc3",
            "-m",
            "Merge pull request #79 from org/feat/uc3",
        ],
        cwd=git_repo,
        check=True,
    )

    prs = GitOps.find_merged_prs_from_history(
        str(git_repo), since_commit=baseline_sha, branch="main"
    )
    assert [p["number"] for p in prs] == [79]


def test_has_commits_ahead(git_repo: Path) -> None:
    """has_commits_ahead returns False when refs match and True once a commit is added."""
    from sync_engine.git_ops import has_commits_ahead

    create_branch(str(git_repo), "sync/empty", start_point="main")
    assert has_commits_ahead(str(git_repo), "main", "sync/empty") is False

    (git_repo / "change.txt").write_text("hello\n")
    subprocess.run(["git", "add", "change.txt"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-m", "add change"], cwd=git_repo, check=True)
    assert has_commits_ahead(str(git_repo), "main", "sync/empty") is True
