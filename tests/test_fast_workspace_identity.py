import subprocess
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_workspaces import MAX_WORKSPACES, parse_workspace_registry


def document_for(root: Path, entries: list[tuple[str, str, str]]) -> dict:
    return {
        "version": 1,
        "workspaces": {
            f"workspace-{index}": {
                "path": str(root / path),
                "github_repo": repository,
                "branch": branch,
            }
            for index, (path, repository, branch) in enumerate(entries)
        },
    }


@pytest.mark.parametrize("reverse", [False, True])
def test_checkout_roots_cannot_contain_another_workspace(tmp_path: Path, reverse: bool) -> None:
    root = tmp_path / "Projects"
    child = root / "project" / "nested"
    child.mkdir(parents=True)
    entries = [("project", "owner/project", "dev"), ("project/nested", "owner/child", "dev")]
    if reverse:
        entries.reverse()
    before = sorted(path.relative_to(root) for path in root.rglob("*"))
    with pytest.raises(AgentError, match="must not overlap"):
        parse_workspace_registry(document_for(root, entries), project_root=root)
    assert sorted(path.relative_to(root) for path in root.rglob("*")) == before


@pytest.mark.parametrize("alias", ["symlink", "dotdot"])
def test_canonical_checkout_alias_cannot_receive_another_lease_identity(
    tmp_path: Path, alias: str
) -> None:
    root = tmp_path / "Projects"
    checkout = root / "project"
    checkout.mkdir(parents=True)
    if alias == "symlink":
        (root / "alias").symlink_to(checkout, target_is_directory=True)
        alias_path = "alias"
    else:
        (root / "nested").mkdir()
        alias_path = "nested/../project"
    entries = [("project", "owner/project", "dev"), (alias_path, "owner/project", "feature")]
    with pytest.raises(AgentError, match="path is duplicated"):
        parse_workspace_registry(document_for(root, entries), project_root=root)
    assert checkout.is_dir()


def test_aliased_parent_cannot_hide_nested_checkout_overlap(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    child = root / "project" / "nested"
    child.mkdir(parents=True)
    (root / "alias").symlink_to(root / "project", target_is_directory=True)
    entries = [("project", "owner/project", "dev"), ("alias/nested", "owner/project", "feature")]
    with pytest.raises(AgentError, match="must not overlap"):
        parse_workspace_registry(document_for(root, entries), project_root=root)


def test_symlink_escape_is_rejected_before_registration(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "alias").symlink_to(outside, target_is_directory=True)
    with pytest.raises(AgentError, match="must remain below"):
        parse_workspace_registry(
            document_for(root, [("alias", "owner/project", "feature")]), project_root=root
        )


def test_symlink_loop_reports_invalid_registry_without_registration(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    root.mkdir()
    (root / "alias").symlink_to(root / "alias", target_is_directory=True)
    with pytest.raises(AgentError, match="cannot resolve workspace path"):
        parse_workspace_registry(
            document_for(root, [("alias", "owner/project", "feature")]), project_root=root
        )


@pytest.mark.parametrize("repository", ["owner/project", "OWNER/PROJECT", "Owner/Project"])
def test_same_remote_branch_cannot_receive_two_workspace_leases(
    tmp_path: Path, repository: str
) -> None:
    root = tmp_path / "Projects"
    (root / "builder-a").mkdir(parents=True)
    (root / "builder-b").mkdir()
    entries = [("builder-a", "owner/project", "feature"), ("builder-b", repository, "feature")]
    with pytest.raises(AgentError, match="remote branch target is duplicated"):
        parse_workspace_registry(document_for(root, entries), project_root=root)


def test_sibling_feature_checkouts_keep_distinct_branch_identities(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    entries = [
        ("project", "owner/project", "integration"),
        ("project-a", "OWNER/PROJECT", "feature/a"),
        ("project-b", "Owner/Project", "feature/b"),
        ("project-B", "owner/project", "feature/B"),
    ]
    for path, _, _ in entries:
        (root / path).mkdir(parents=True)
    registry = parse_workspace_registry(document_for(root, entries), project_root=root)
    assert [(spec.repo, spec.github_repo, spec.branch) for spec in registry.values()] == [
        (root / path, repository, branch) for path, repository, branch in entries
    ]


@pytest.mark.parametrize("repository", ["./project", "../project", "owner/.", "owner/.."])
def test_github_repository_components_cannot_be_dot_or_dotdot(
    tmp_path: Path, repository: str
) -> None:
    root = tmp_path / "Projects"
    with pytest.raises(AgentError, match="invalid workspace GitHub repository"):
        parse_workspace_registry(
            document_for(root, [("project", repository, "dev")]), project_root=root
        )


@pytest.mark.parametrize("version", [True, False, 1.0, "1", None])
def test_registry_version_must_be_an_integer(tmp_path: Path, version: object) -> None:
    root = tmp_path / "Projects"
    document = document_for(root, [("project", "owner/project", "dev")])
    document["version"] = version
    with pytest.raises(AgentError, match="version must be 1"):
        parse_workspace_registry(document, project_root=root)


def test_registry_entry_budget_limits_startup_work(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    entries = [(f"project-{index}", "owner/project", f"feature/{index}") for index in range(32)]
    assert MAX_WORKSPACES == 32
    registry = parse_workspace_registry(document_for(root, entries), project_root=root)
    assert len(registry) == 32
    entries.append(("extra", "owner/project", "extra"))
    with pytest.raises(AgentError, match="at most 32 entries"):
        parse_workspace_registry(document_for(root, entries), project_root=root)
    assert not root.exists()


@pytest.mark.parametrize(
    "branch",
    ["builders/.hidden", "builders/.hidden/child", "builders/a.lock/child", "HEAD"],
)
def test_unusable_git_branch_is_rejected_before_workspace_registration(
    tmp_path: Path, branch: str
) -> None:
    git_check = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert git_check.returncode != 0
    root = tmp_path / "Projects"
    with pytest.raises(AgentError, match="invalid workspace branch"):
        parse_workspace_registry(
            document_for(root, [("project", "owner/project", branch)]), project_root=root
        )
    assert not root.exists()


@pytest.mark.parametrize(
    "branch",
    [
        "builders/feature",
        "builders/a.locked/child",
        "builders/a./child",
        "builders/a.LOCK/child",
        "builders/HEAD",
    ],
)
def test_valid_nested_git_branch_remains_registerable(tmp_path: Path, branch: str) -> None:
    git_check = subprocess.run(
        ["git", "check-ref-format", "--branch", branch],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert git_check.returncode == 0, git_check.stderr
    root = tmp_path / "Projects"
    registry = parse_workspace_registry(
        document_for(root, [("project", "owner/project", branch)]), project_root=root
    )
    assert registry["workspace-0"].branch == branch
    assert not root.exists()
