"""Read-only onboarding preflight for a proposed external Python checkout."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from scripts.lbfast_execution import OUTPUT_LIMIT, run_diagnostic

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = Path(__file__).resolve().parents[1] / "config/workspaces.json"
PROBE_TIMEOUT_SECONDS = 5
MAX_REGISTRY_BYTES = 128 * 1024
WORKSPACE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+!-]{0,63}$")
PROFILES = frozenset({"local-bridge", "python-project"})


class ProbeFailure(RuntimeError):
    def __init__(self, code: str, action: str) -> None:
        super().__init__(action)
        self.code = code
        self.action = action


def _run(argv: list[str], *, cwd: Path, allow_no_match: bool = False) -> str:
    result = run_diagnostic(argv, cwd=cwd, timeout=PROBE_TIMEOUT_SECONDS)
    if result.timed_out:
        raise ProbeFailure("probe-timeout", "Retry after the fixed read-only probe can finish.")
    if result.output_truncated:
        raise ProbeFailure("probe-output-limit", "Reduce anomalous probe output before onboarding.")
    if result.returncode == 1 and allow_no_match:
        return ""
    if result.returncode != 0:
        raise ProbeFailure(
            "probe-failed", "Repair the checkout so the fixed read-only probe succeeds."
        )
    if len(result.output.encode("utf-8")) > OUTPUT_LIMIT:
        raise ProbeFailure("probe-output-limit", "Reduce anomalous probe output before onboarding.")
    return result.output.rstrip("\n")


def _runtime_profiles() -> frozenset[str]:
    try:
        from scripts import lbfast_workspaces
    except (ImportError, OSError):
        return frozenset({"local-bridge"})
    values = getattr(lbfast_workspaces, "VERIFICATION_PROFILES", {"local-bridge"})
    if not isinstance(values, (set, frozenset)) or not all(value in PROFILES for value in values):
        return frozenset({"local-bridge"})
    return frozenset(values)


def _validate_identity(workspace: str, github_repo: str, branch: str, profile: str) -> None:
    if WORKSPACE_NAME.fullmatch(workspace) is None:
        raise ValueError("invalid workspace name")
    if GITHUB_REPO.fullmatch(github_repo) is None or any(
        part in {".", ".."} for part in github_repo.split("/")
    ):
        raise ValueError("invalid GitHub repository identity")
    if (
        BRANCH_NAME.fullmatch(branch) is None
        or branch == "HEAD"
        or ".." in branch
        or "//" in branch
        or "@{" in branch
        or branch.endswith(("/", ".", ".lock"))
        or any(part.startswith(".") or part.endswith(".lock") for part in branch.split("/"))
    ):
        raise ValueError("invalid branch")
    if profile not in PROFILES:
        raise ValueError("invalid verification profile")


def _read_registry_roots(path: Path) -> list[tuple[str, Path, str, str]]:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ProbeFailure(
            "registry-unavailable", "Restore the fixed Local Bridge workspace registry."
        ) from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > MAX_REGISTRY_BYTES:
            raise ProbeFailure(
                "registry-invalid", "Repair the bounded regular-file workspace registry."
            )
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_REGISTRY_BYTES + 1)
        if len(raw) > MAX_REGISTRY_BYTES:
            raise ProbeFailure("registry-invalid", "Reduce the workspace registry to its bound.")
        document = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise ProbeFailure("registry-invalid", "Repair the workspace registry JSON.") from exc
    finally:
        os.close(descriptor)
    if (
        not isinstance(document, dict)
        or document.get("version") != 1
        or not isinstance(document.get("workspaces"), dict)
    ):
        raise ProbeFailure("registry-invalid", "Restore the version-1 workspace registry shape.")
    roots: list[tuple[str, Path, str, str]] = []
    for name, spec in document["workspaces"].items():
        if (
            not isinstance(name, str)
            or not isinstance(spec, dict)
            or not isinstance(spec.get("path"), str)
            or not Path(spec["path"]).is_absolute()
            or not isinstance(spec.get("github_repo"), str)
            or not isinstance(spec.get("branch"), str)
        ):
            raise ProbeFailure(
                "registry-invalid", "Repair malformed registered workspace identities."
            )
        try:
            _validate_identity(name, spec["github_repo"], spec["branch"], "local-bridge")
            roots.append(
                (
                    name,
                    Path(spec["path"]).resolve(strict=False),
                    spec["github_repo"].casefold(),
                    spec["branch"],
                )
            )
        except (OSError, RuntimeError, ValueError) as exc:
            raise ProbeFailure(
                "registry-invalid", "Repair an invalid registered workspace identity."
            ) from exc
    return roots


def _remote_identity(raw: str) -> tuple[str | None, bool]:
    if not raw:
        return None, False
    unsafe = "%" in raw or any(
        character.isspace() or ord(character) < 0x20 or 0x7F <= ord(character) <= 0x9F
        for character in raw
    )
    scp = re.fullmatch(r"git@github\.com:([^/]+)/([^/]+)", raw) if not unsafe else None
    if scp:
        owner, repo = scp.groups()
        credentialed = False
    elif re.fullmatch(r"[^/@]+@github\.com:.*", raw):
        return None, True
    else:
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return None, False
        if parsed.scheme == "https":
            credentialed = "@" in parsed.netloc
            if unsafe or parsed.netloc != "github.com":
                return None, credentialed
        elif parsed.scheme == "ssh":
            credentialed = "@" in parsed.netloc and not parsed.netloc.startswith("git@")
            if unsafe or parsed.netloc != "git@github.com":
                return None, credentialed
        else:
            return None, "@" in parsed.netloc
        if parsed.query or parsed.fragment:
            return None, credentialed
        parts = parsed.path.split("/")
        if len(parts) != 3 or parts[0] or not parts[1] or not parts[2]:
            return None, credentialed
        owner, repo = parts[1:]
    repo = repo.removesuffix(".git")
    identity = f"{owner}/{repo}"
    if GITHUB_REPO.fullmatch(identity) is None or any(
        part in {".", ".."} for part in identity.split("/")
    ):
        return None, credentialed
    return identity, credentialed


def _remote_set(raw: str) -> tuple[set[str], bool, bool]:
    identities: set[str] = set()
    credentialed = False
    malformed = False
    values = [value for value in raw.splitlines() if value]
    if len(values) != 1:
        malformed = True
    for value in values:
        identity, has_credentials = _remote_identity(value)
        credentialed |= has_credentials
        if identity is None:
            malformed = True
        else:
            identities.add(identity.casefold())
    return identities, credentialed, malformed


def _venv_probe(repo: Path) -> dict[str, Any]:
    venv = repo / ".venv"
    python = venv / "bin/python"
    configuration = venv / "pyvenv.cfg"
    if venv.is_symlink() or not venv.is_dir() or not configuration.is_file():
        raise ProbeFailure("venv-missing", "Create a private .venv before onboarding.")
    if not (python.is_file() or python.is_symlink()) or not os.access(python, os.X_OK):
        raise ProbeFailure("venv-python-missing", "Restore the private .venv Python executable.")
    code = (
        "import importlib.metadata as m,json,pathlib,sys;"
        "root=pathlib.Path(sys.executable).parent.parent;"
        "tag=f'python{sys.version_info.major}.{sys.version_info.minor}';"
        "paths=[str(root/'lib'/tag/'site-packages'),"
        "str(root/'lib64'/tag/'site-packages'),str(root/'Lib'/'site-packages')];"
        "d={};"
        'exec("for x in m.distributions(path=paths):\\n'
        " n=(x.metadata.get('Name') or '').casefold();\\n"
        " if n in ('pytest','ruff'): d[n]=x.version\");"
        "print(json.dumps({'version':list(sys.version_info[:3]),"
        "'executable':sys.executable,'tools':d},sort_keys=True))"
    )
    raw = _run([str(python), "-I", "-S", "-B", "-c", code], cwd=repo)
    try:
        result = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ProbeFailure("venv-probe-invalid", "Repair the private Python environment.") from exc
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("version"), list)
        or len(result["version"]) != 3
        or not all(type(value) is int for value in result["version"])
        or not isinstance(result.get("executable"), str)
        or not isinstance(result.get("tools"), dict)
    ):
        raise ProbeFailure("venv-probe-invalid", "Repair the private Python environment.")
    result["private"] = Path(result["executable"]).resolve(strict=False) == python.resolve(
        strict=False
    )
    return result


def preflight(
    *,
    checkout: Path,
    workspace: str,
    github_repo: str,
    branch: str,
    verification_profile: str,
    registry_path: Path = REGISTRY_PATH,
    project_root: Path = PROJECT_ROOT,
    supported_profiles: frozenset[str] | None = None,
) -> dict[str, Any]:
    _validate_identity(workspace, github_repo, branch, verification_profile)
    blockers: list[dict[str, str]] = []

    def block(code: str, action: str) -> None:
        if not any(item["code"] == code for item in blockers):
            blockers.append({"code": code, "action": action})

    observed: dict[str, Any] = {}
    requested = {
        "workspace": workspace,
        "github_repo": github_repo,
        "branch": branch,
        "verification_profile": verification_profile,
    }
    try:
        root = project_root.expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        root = project_root.expanduser().resolve(strict=False)
        block("project-root-unavailable", "Restore the fixed project root before onboarding.")
    if not checkout.is_absolute():
        candidate = checkout
        block("checkout-not-absolute", "Provide an absolute proposed checkout path.")
    else:
        candidate = checkout.expanduser()
        try:
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            resolved = candidate.resolve(strict=False)
            block("checkout-missing", "Prepare the existing checkout before running preflight.")
        if candidate != resolved:
            block("checkout-not-canonical", "Use the canonical non-symlink checkout path.")
        candidate = resolved
        if candidate == root or not candidate.is_relative_to(root):
            block("checkout-out-of-scope", "Use a checkout strictly below the fixed project root.")
        if not candidate.is_dir():
            block("checkout-missing", "Prepare the existing checkout before running preflight.")

    try:
        registered = _read_registry_roots(registry_path)
    except ProbeFailure as exc:
        block(exc.code, exc.action)
        registered = []
    for name, registered_root, registered_repo, registered_branch in registered:
        if name == workspace and candidate != registered_root:
            block(
                "registered-name-conflict",
                f"Choose a workspace name not permanently bound to {registered_root}.",
            )
        if (
            github_repo.casefold() == registered_repo
            and branch == registered_branch
            and (name != workspace or candidate != registered_root)
        ):
            block(
                "registered-remote-branch-conflict",
                f"Choose a repository and branch not permanently bound to workspace {name!r}.",
            )
        if (
            candidate == registered_root
            or candidate.is_relative_to(registered_root)
            or registered_root.is_relative_to(candidate)
        ):
            block(
                "registered-root-overlap",
                f"Choose a checkout that does not overlap registered workspace {name!r}.",
            )

    profiles = _runtime_profiles() if supported_profiles is None else supported_profiles
    if verification_profile not in profiles:
        block(
            "verification-profile-unavailable",
            "Integrate runtime support for the requested profile before registration.",
        )

    if candidate.is_dir():
        try:
            top = Path(_run(["git", "rev-parse", "--show-toplevel"], cwd=candidate)).resolve(
                strict=False
            )
            if top != candidate:
                block("checkout-not-git-root", "Select the exact Git top-level checkout.")
            current_branch = _run(["git", "branch", "--show-current"], cwd=candidate)
            observed["branch"] = current_branch
            if current_branch != branch:
                block("branch-mismatch", "Switch to the exact proposed development branch.")
            status = _run(["git", "--no-optional-locks", "status", "--porcelain"], cwd=candidate)
            if status:
                block("working-tree-dirty", "Commit or remove local changes before onboarding.")
            head = _run(["git", "rev-parse", "HEAD"], cwd=candidate)
            if re.fullmatch(r"[0-9a-f]{40}", head) is None:
                block("head-invalid", "Repair the checkout HEAD before onboarding.")
            else:
                observed["head"] = head

            rewrites = _run(
                [
                    "git",
                    "config",
                    "--null",
                    "--get-regexp",
                    r"^url\..*\.(insteadOf|pushInsteadOf)$",
                ],
                cwd=candidate,
                allow_no_match=True,
            )
            if rewrites:
                block(
                    "remote-url-rewrite",
                    "Remove or explicitly resolve Git URL rewrite ambiguity before onboarding.",
                )
            fetch_raw = _run(["git", "remote", "get-url", "--all", "origin"], cwd=candidate)
            push_raw = _run(
                ["git", "remote", "get-url", "--push", "--all", "origin"], cwd=candidate
            )
            fetch, fetch_credentials, fetch_malformed = _remote_set(fetch_raw)
            push, push_credentials, push_malformed = _remote_set(push_raw)
            expected = github_repo.casefold()
            if fetch_credentials or push_credentials:
                block(
                    "remote-embedded-credentials",
                    "Replace credential-bearing remote URLs with credential-helper routing.",
                )
            if fetch_malformed or push_malformed:
                block("remote-ambiguous", "Configure one unambiguous GitHub origin URL.")
            if fetch != {expected}:
                block(
                    "fetch-remote-mismatch", "Set origin fetch to the proposed GitHub repository."
                )
            if push != {expected}:
                block("push-remote-mismatch", "Set origin push to the proposed GitHub repository.")
            observed["remote"] = {
                "fetch": sorted(fetch),
                "push": sorted(push),
                "url_rewrite": bool(rewrites),
            }
        except ProbeFailure as exc:
            block(exc.code, exc.action)

        try:
            environment = _venv_probe(candidate)
        except ProbeFailure as exc:
            block(exc.code, exc.action)
        else:
            version = environment["version"]
            observed["python"] = {
                "version": ".".join(str(value) for value in version),
                "private_venv": bool(environment["private"]),
            }
            if not environment["private"]:
                block("venv-not-private", "Recreate .venv as this checkout's private environment.")
            if not ((3, 11) <= tuple(version[:2]) < (3, 14)):
                block("python-incompatible", "Use Python 3.11, 3.12 or 3.13 for onboarding.")
            tools: dict[str, str] = {}
            for name in ("pytest", "ruff"):
                value = environment["tools"].get(name)
                if not isinstance(value, str) or VERSION.fullmatch(value) is None:
                    block(f"{name}-missing", f"Install {name} in the private .venv.")
                else:
                    tools[name] = value
            observed["tools"] = tools

    return {
        "version": 1,
        "ok": not blockers,
        "requested": requested,
        "observed": observed,
        "blockers": blockers,
        "limits": {
            "probe_timeout_seconds": PROBE_TIMEOUT_SECONDS,
            "probe_output_bytes": OUTPUT_LIMIT,
        },
        "claims": {
            "read_only": True,
            "application_dependencies_verified": False,
            "prevents_later_remote_drift": False,
            "external_target_selected_or_authorized": False,
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--github-repo", required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--verification-profile", choices=sorted(PROFILES), required=True)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    registry_path: Path = REGISTRY_PATH,
    project_root: Path = PROJECT_ROOT,
    supported_profiles: frozenset[str] | None = None,
) -> int:
    args = _parser().parse_args(argv)
    try:
        result = preflight(
            checkout=args.checkout,
            workspace=args.workspace,
            github_repo=args.github_repo,
            branch=args.branch,
            verification_profile=args.verification_profile,
            registry_path=registry_path,
            project_root=project_root,
            supported_profiles=supported_profiles,
        )
    except ValueError as exc:
        result = {
            "version": 1,
            "ok": False,
            "blockers": [{"code": "invalid-input", "action": str(exc)}],
        }
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
