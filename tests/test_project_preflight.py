"""Operator preflight remains bounded, actionable and nonmutating."""

from __future__ import annotations

import json
import os
import subprocess
import venv
from pathlib import Path

import pytest

from scripts import project_preflight as preflight
from scripts.lbfast_execution import CommandResult


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, capture_output=True
    ).stdout.strip()


def make_registry(
    path: Path,
    registered: Path,
    *,
    name: str = "local-bridge",
    github_repo: str = "owner/local-bridge",
    branch: str = "control",
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "workspaces": {
                    name: {
                        "path": str(registered),
                        "github_repo": github_repo,
                        "branch": branch,
                    }
                },
            }
        )
    )


def install_tool_metadata(repo: Path, name: str, version: str) -> None:
    site = (
        repo
        / ".venv/lib"
        / f"python{os.sys.version_info.major}.{os.sys.version_info.minor}"
        / "site-packages"
    )
    metadata = site / f"{name}-{version}.dist-info/METADATA"
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(f"Name: {name}\nVersion: {version}\n")


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, Path, Path]:
    projects = tmp_path / "Projects"
    registered = projects / "local-bridge"
    registered.mkdir(parents=True)
    registry = tmp_path / "control/config/workspaces.json"
    make_registry(registry, registered)

    repo = projects / "proposed"
    repo.mkdir()
    git(repo, "init", "-b", "dev")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "remote", "add", "origin", "https://github.com/owner/project.git")
    (repo / ".gitignore").write_text(".venv/\n")
    (repo / "app.py").write_text("VALUE = 1\n")
    git(repo, "add", ".gitignore", "app.py")
    git(repo, "commit", "-m", "fixture")
    venv.EnvBuilder(with_pip=False).create(repo / ".venv")
    install_tool_metadata(repo, "pytest", "8.4.2")
    install_tool_metadata(repo, "ruff", "0.13.0")
    return repo, registry, projects


def snapshot(repo: Path) -> tuple[bytes, bytes, bytes, bytes, str, str, bytes, bytes]:
    return (
        (repo / ".git/config").read_bytes(),
        (repo / ".git/index").read_bytes(),
        (repo / ".git/HEAD").read_bytes(),
        (repo / ".git/refs/heads/dev").read_bytes(),
        git(repo, "rev-parse", "HEAD"),
        git(repo, "status", "--porcelain"),
        (repo / "app.py").read_bytes(),
        (repo / ".venv/pyvenv.cfg").read_bytes(),
    )


def inspect(
    checkout: tuple[Path, Path, Path],
    *,
    profile: str = "local-bridge",
    profiles: frozenset[str] = frozenset({"local-bridge"}),
):
    repo, registry, projects = checkout
    return preflight.preflight(
        checkout=repo,
        workspace="proposed",
        github_repo="owner/project",
        branch="dev",
        verification_profile=profile,
        registry_path=registry,
        project_root=projects,
        supported_profiles=profiles,
    )


@pytest.mark.parametrize(
    ("raw", "identity"),
    [
        ("https://github.com/Owner/Project", "Owner/Project"),
        ("https://github.com/owner/project.git", "owner/project"),
        ("git@github.com:owner/project", "owner/project"),
        ("git@github.com:owner/project.git", "owner/project"),
        ("ssh://git@github.com/owner/project", "owner/project"),
        ("ssh://git@github.com/owner/project.git", "owner/project"),
    ],
)
def test_remote_identity_accepts_only_fixed_credential_free_forms(raw, identity) -> None:
    assert preflight._remote_identity(raw) == (identity, False)


@pytest.mark.parametrize(
    ("raw", "credentialed"),
    [
        ("http://github.com/owner/project", False),
        ("ftp://github.com/owner/project", False),
        ("git://github.com/owner/project", False),
        ("file:///owner/project", False),
        ("//github.com/owner/project", False),
        ("github.com/owner/project", False),
        ("github.com:owner/project", False),
        ("owner@github.com:owner/project", True),
        ("user:secret@github.com:owner/project", True),
        ("https://git@github.com/owner/project", True),
        ("https://user:secret@github.com/owner/project", True),
        ("ssh://github.com/owner/project", False),
        ("ssh://owner@github.com/owner/project", True),
        ("ssh://git:secret@github.com/owner/project", True),
        ("ssh://git@github.com:22/owner/project", False),
        ("https://github.com/owner/project?ref=x", False),
        ("https://github.com/owner/project#fragment", False),
        ("https://github.com/owner/%70roject", False),
        ("https://github.com/owner/project/extra", False),
        ("https://github.com/owner", False),
        ("https://github.com/./project", False),
        ("https://github.com/owner/..", False),
        ("\x00https://github.com/owner/project", False),
        ("\x01https://github.com/owner/project", False),
        ("\x07https://github.com/owner/project", False),
        ("\x85https://github.com/owner/project", False),
        ("https://github.com/owner/project\n", False),
    ],
)
def test_remote_identity_rejects_unsupported_ambiguous_or_userinfo_forms(raw, credentialed) -> None:
    assert preflight._remote_identity(raw) == (None, credentialed)


@pytest.mark.parametrize(
    ("fetch_url", "push_url", "ok", "expected"),
    [
        (
            "https://github.com/owner/project.git",
            "ssh://git@github.com/OWNER/PROJECT",
            True,
            set(),
        ),
        (
            "git@github.com:OWNER/PROJECT",
            "https://github.com/owner/project",
            True,
            set(),
        ),
        (
            "ftp://github.com/owner/project",
            "ftp://github.com/owner/project",
            False,
            {"remote-ambiguous", "fetch-remote-mismatch", "push-remote-mismatch"},
        ),
        (
            "https://git@github.com/owner/project",
            "https://git@github.com/owner/project",
            False,
            {
                "remote-embedded-credentials",
                "remote-ambiguous",
                "fetch-remote-mismatch",
                "push-remote-mismatch",
            },
        ),
        (
            "user:secret@github.com:owner/project",
            "user:secret@github.com:owner/project",
            False,
            {
                "remote-embedded-credentials",
                "remote-ambiguous",
                "fetch-remote-mismatch",
                "push-remote-mismatch",
            },
        ),
        (
            "\x01https://github.com/owner/project",
            "\x01https://github.com/owner/project",
            False,
            {"remote-ambiguous", "fetch-remote-mismatch", "push-remote-mismatch"},
        ),
    ],
)
def test_preflight_remote_forms_are_bounded_and_nonmutating(
    checkout, fetch_url, push_url, ok, expected
) -> None:
    repo, registry, _projects = checkout
    git(repo, "config", "remote.origin.url", fetch_url)
    git(repo, "config", "remote.origin.pushurl", push_url)
    checkout_before = snapshot(repo)
    registry_before = registry.read_bytes()
    environment_before = dict(os.environ)

    result = inspect(checkout)

    assert result["ok"] is ok
    assert {item["code"] for item in result["blockers"]} == expected
    assert snapshot(repo) == checkout_before
    assert registry.read_bytes() == registry_before
    assert dict(os.environ) == environment_before
    assert fetch_url not in json.dumps(result)
    assert push_url not in json.dumps(result)


def test_valid_existing_checkout_reports_identity_tools_and_no_mutation(checkout) -> None:
    repo, _registry, _projects = checkout
    before = snapshot(repo)
    result = inspect(checkout)
    assert result["ok"] is True
    assert result["requested"]["verification_profile"] == "local-bridge"
    assert result["observed"]["head"] == git(repo, "rev-parse", "HEAD")
    assert result["observed"]["branch"] == "dev"
    assert result["observed"]["remote"] == {
        "fetch": ["owner/project"],
        "push": ["owner/project"],
        "url_rewrite": False,
    }
    assert result["observed"]["python"]["private_venv"] is True
    assert result["observed"]["tools"] == {"pytest": "8.4.2", "ruff": "0.13.0"}
    assert result["claims"]["application_dependencies_verified"] is False
    assert result["claims"]["prevents_later_remote_drift"] is False
    assert result["claims"]["external_target_selected_or_authorized"] is False
    assert snapshot(repo) == before


def test_stale_index_stat_remains_byte_identical_and_clean(checkout) -> None:
    repo = checkout[0]
    tracked = repo / "app.py"
    index = repo / ".git/index"
    original_index = index.read_bytes()
    metadata = tracked.stat()
    os.utime(
        tracked,
        ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 2_000_000_000),
    )
    stale_index = index.read_bytes()
    assert stale_index == original_index

    result = inspect(checkout)

    assert result["ok"] is True
    assert index.read_bytes() == stale_index
    assert tracked.read_bytes() == b"VALUE = 1\n"


def test_cli_runs_same_bounded_preflight_on_synthetic_checkout(checkout, capsys) -> None:
    repo, registry, projects = checkout
    before = snapshot(repo)
    status = preflight.main(
        [
            "--checkout",
            str(repo),
            "--workspace",
            "proposed",
            "--github-repo",
            "owner/project",
            "--branch",
            "dev",
            "--verification-profile",
            "local-bridge",
        ],
        registry_path=registry,
        project_root=projects,
        supported_profiles=frozenset({"local-bridge"}),
    )
    result = json.loads(capsys.readouterr().out)
    assert status == 0 and result["ok"] is True
    assert snapshot(repo) == before


def test_python_project_is_pending_until_runtime_support_exists(checkout) -> None:
    result = inspect(checkout, profile="python-project")
    assert not result["ok"]
    assert [item["code"] for item in result["blockers"]] == ["verification-profile-unavailable"]
    assert inspect(
        checkout,
        profile="python-project",
        profiles=frozenset({"local-bridge", "python-project"}),
    )["ok"]


@pytest.mark.parametrize(
    ("collision", "expected"),
    [
        ("name", "registered-name-conflict"),
        ("remote-branch", "registered-remote-branch-conflict"),
    ],
)
def test_permanent_registry_identity_collisions_are_distinct_and_nonmutating(
    checkout, collision, expected
) -> None:
    repo, registry, projects = checkout
    registered = projects / "elsewhere"
    registered.mkdir()
    if collision == "name":
        make_registry(
            registry,
            registered,
            name="proposed",
            github_repo="owner/elsewhere",
            branch="other",
        )
    else:
        make_registry(
            registry,
            registered,
            name="elsewhere",
            github_repo="OWNER/PROJECT",
            branch="dev",
        )
    registry_before = registry.read_bytes()
    checkout_before = snapshot(repo)

    result = inspect(checkout)

    assert result["ok"] is False
    assert expected in {item["code"] for item in result["blockers"]}
    assert registry.read_bytes() == registry_before
    assert snapshot(repo) == checkout_before


@pytest.mark.parametrize(
    ("workspace", "repository", "branch", "profile"),
    [
        ("Bad Name", "owner/project", "dev", "local-bridge"),
        ("proposed", "not-a-repo", "dev", "local-bridge"),
        ("proposed", "owner/project", "../dev", "local-bridge"),
        ("proposed", "owner/project", "dev", "other"),
    ],
)
def test_malformed_identity_is_rejected_before_probes(
    checkout, monkeypatch, workspace, repository, branch, profile
) -> None:
    monkeypatch.setattr(
        preflight,
        "_run",
        lambda *_args, **_kwargs: pytest.fail("malformed input reached command execution"),
    )
    with pytest.raises(ValueError):
        preflight.preflight(
            checkout=checkout[0],
            workspace=workspace,
            github_repo=repository,
            branch=branch,
            verification_profile=profile,
            registry_path=checkout[1],
            project_root=checkout[2],
        )


def test_nested_root_dirty_branch_and_registered_overlap_are_distinct(checkout) -> None:
    repo, registry, projects = checkout
    (repo / "nested").mkdir()
    nested = preflight.preflight(
        checkout=repo / "nested",
        workspace="proposed",
        github_repo="owner/project",
        branch="other",
        verification_profile="local-bridge",
        registry_path=registry,
        project_root=projects,
        supported_profiles=frozenset({"local-bridge"}),
    )
    assert "checkout-not-git-root" in {item["code"] for item in nested["blockers"]}

    (repo / "dirty.txt").write_text("dirty\n")
    dirty = inspect(checkout)
    codes = {item["code"] for item in dirty["blockers"]}
    assert "working-tree-dirty" in codes

    make_registry(registry, repo)
    overlap = inspect(checkout)
    assert "registered-root-overlap" in {item["code"] for item in overlap["blockers"]}


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        ("fetch", "fetch-remote-mismatch"),
        ("push", "push-remote-mismatch"),
        ("rewrite", "remote-url-rewrite"),
    ],
)
def test_remote_mismatches_and_rewrites_are_blockers(checkout, mutation, expected) -> None:
    repo = checkout[0]
    if mutation == "fetch":
        git(repo, "remote", "set-url", "origin", "https://github.com/owner/wrong.git")
    elif mutation == "push":
        git(
            repo,
            "remote",
            "set-url",
            "--add",
            "--push",
            "origin",
            "https://github.com/owner/wrong.git",
        )
    else:
        git(
            repo,
            "config",
            "url.https://mirror.invalid/.insteadOf",
            "https://github.com/",
        )
    before = snapshot(repo)
    result = inspect(checkout)
    assert expected in {item["code"] for item in result["blockers"]}
    assert snapshot(repo) == before


def test_remote_credentials_are_never_returned(checkout) -> None:
    repo = checkout[0]
    secret = "SECRET-REMOTE-TOKEN"
    git(
        repo,
        "remote",
        "set-url",
        "origin",
        f"https://{secret}@github.com/owner/project.git",
    )
    result = inspect(checkout)
    assert "remote-embedded-credentials" in {item["code"] for item in result["blockers"]}
    assert secret not in json.dumps(result)


def test_absent_venv_and_missing_tools_are_actionable(checkout) -> None:
    repo = checkout[0]
    (repo / ".venv/pyvenv.cfg").unlink()
    result = inspect(checkout)
    assert "venv-missing" in {item["code"] for item in result["blockers"]}

    venv.EnvBuilder(with_pip=False, clear=True).create(repo / ".venv")
    result = inspect(checkout)
    codes = {item["code"] for item in result["blockers"]}
    assert {"pytest-missing", "ruff-missing"} <= codes


@pytest.mark.parametrize(
    ("probe", "expected"),
    [
        (CommandResult(0, True, "", False), "probe-timeout"),
        (CommandResult(0, False, "x", True), "probe-output-limit"),
    ],
)
def test_probe_timeout_and_output_limits_are_explicit(
    tmp_path: Path, monkeypatch, probe, expected
) -> None:
    monkeypatch.setattr(preflight, "run_diagnostic", lambda *_args, **_kwargs: probe)
    with pytest.raises(preflight.ProbeFailure, match=".") as raised:
        preflight._run(["git", "status"], cwd=tmp_path)
    assert raised.value.code == expected


def test_incompatible_python_is_distinct(checkout, monkeypatch) -> None:
    actual = preflight._venv_probe(checkout[0])

    def incompatible(_repo):
        return {**actual, "version": [3, 10, 14]}

    monkeypatch.setattr(preflight, "_venv_probe", incompatible)
    result = inspect(checkout)
    assert "python-incompatible" in {item["code"] for item in result["blockers"]}
