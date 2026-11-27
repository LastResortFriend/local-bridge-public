"""Native provider setup, not a model loop, gateway or credential manager.

Credentials are entered through upstream OpenCode auth login. No generated-text
request or unattended job is made by these setup and metadata-check functions.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError, run

MODELS = ("deepseek-v4-flash", "deepseek-v4-pro")
MARKER = b"opencode-direct-deepseek-v1\n"


def configuration() -> dict[str, Any]:
    return {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "share": "disabled",
        "enabled_providers": ["deepseek"],
        "model": "deepseek/deepseek-v4-pro",
        "small_model": "deepseek/deepseek-v4-pro",
        "provider": {
            "deepseek": {
                "options": {"baseURL": "https://api.deepseek.com/v1"},
                "whitelist": list(MODELS),
            }
        },
        "permission": {"*": "ask", "read": "allow", "glob": "allow", "grep": "allow"},
    }


def original_flash_configuration() -> dict[str, Any]:
    """Exact previously installed defaults; accepted only for this forward update."""
    value = configuration()
    value["model"] = value["small_model"] = "deepseek/deepseek-v4-flash"
    return value


def overlay(root: Path) -> dict[str, Any]:
    return {
        "services": {
            "opencode": {
                "networks": {"default": {}, "egress": {}},
                "environment": {"OPENCODE_PURE": "true"},
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(root / "deepseek.json"),
                        "target": "/config/opencode.json",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    }
                ],
            }
        },
        "networks": {"egress": {"driver": "bridge", "internal": False}},
    }


def files(root: Path) -> dict[str, bytes]:
    from scripts import lbfast_opencode as oc

    return {
        "deepseek.json": oc.document(configuration()),
        "compose.deepseek.json": oc.document(overlay(root)),
    }


def enabled(root: Path) -> bool:
    from scripts import lbfast_opencode as oc

    marker = root / "deepseek.ready"
    if not os.path.lexists(marker):
        return False
    if oc.read_private(marker) != MARKER:
        raise AgentError("OpenCode provider marker differs")
    for name, expected in files(root).items():
        actual = oc.read_private(root / name)
        if actual == expected:
            continue
        if name == "deepseek.json" and actual == oc.document(original_flash_configuration()):
            continue
        raise AgentError("OpenCode provider configuration changed; preserve it for review")
    return True


def stage(root: Path) -> None:
    from scripts import lbfast_opencode as oc

    expected = {**files(root), "deepseek.ready": MARKER}
    for name, value in expected.items():
        if os.path.lexists(root / name) and oc.read_private(root / name) != value:
            raise AgentError("Conflicting OpenCode provider files; no overwrite")
    for name, value in expected.items():
        if not os.path.lexists(root / name):
            oc.create_file(root / name, value)


def command(*args: str) -> tuple[int, str]:
    from scripts import lbfast_opencode as oc

    result = run(
        [
            oc.DOCKER,
            "--host",
            "unix:///var/run/docker.sock",
            "exec",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            oc.NAME,
            *args,
        ],
        timeout=30,
        check=False,
    )
    text = result.stdout
    # v1.18.30 index.ts prints --help to stderr; inspect it only for this fixed
    # help command. The caller returns a capability flag, never the help/log text.
    if args == ("opencode", "auth", "login", "--help"):
        text += result.stderr
    if len(text.encode()) > 65536:
        raise AgentError("OpenCode metadata exceeded its output bound")
    return result.returncode, text


def server_defaults() -> dict[str, Any]:
    """Read upstream configuration/activity, returning no credentials or session text."""
    from scripts import lbfast_opencode as oc

    raw = oc.read_private(oc.ROOT / "server.env", 256).decode("ascii")
    prefix = "OPENCODE_SERVER_PASSWORD="
    password = raw.removeprefix(prefix).strip()
    if (
        not raw.startswith(prefix)
        or len(password) != 64
        or any(c not in "0123456789abcdef" for c in password)
    ):
        raise AgentError("OpenCode local server authentication file is invalid")
    token = base64.b64encode(("opencode:" + password).encode()).decode()
    values = []
    for route in ("/session/status?directory=%2Fworkspace", "/config?directory=%2Fworkspace"):
        connection = http.client.HTTPConnection("127.0.0.1", oc.PORT, timeout=5)
        try:
            connection.request("GET", route, headers={"Authorization": "Basic " + token})
            response = connection.getresponse()
            content = response.read(131073)
            if response.status != 200 or len(content) > 131072:
                raise AgentError("OpenCode configuration observation unavailable")
            value = json.loads(content)
            if not isinstance(value, dict):
                raise AgentError("OpenCode configuration observation is malformed")
            values.append(value)
        except (OSError, ValueError, http.client.HTTPException):
            raise AgentError("OpenCode configuration observation unavailable") from None
        finally:
            connection.close()
    activity, config = values
    allowed = ["deepseek/" + model for model in MODELS]
    return {
        "model": config.get("model") if config.get("model") in allowed else None,
        "small_model": config.get("small_model") if config.get("small_model") in allowed else None,
        "sessions_idle": all(
            isinstance(value, dict) and value.get("type") == "idle" for value in activity.values()
        ),
    }


def apply_pro_default(root: Path) -> dict[str, Any]:
    """Fixed forward default change; same mounts, image, authentication and home."""
    from scripts import lbfast_opencode as oc

    if not enabled(root):
        raise AgentError("OpenCode DeepSeek setup is not present")
    current = oc.read_private(root / "deepseek.json")
    desired = oc.document(configuration())
    observed = server_defaults()
    pro = configuration()["model"]
    if current == desired and observed["model"] == pro and observed["small_model"] == pro:
        return {
            "provider_setup": "already_prepared",
            "container_recreated": False,
            "server_defaults": observed,
        }
    if observed["sessions_idle"] is not True:
        raise AgentError(
            "OpenCode has active sessions; default change deferred without interruption"
        )
    oc.compose(root, "config", "--quiet")
    if current != desired:
        backup = root / "deepseek.flash-default.json"
        pending = root / "deepseek.pro-default.pending.json"
        # Preserve the exact original config; refuse conflicting partial state.
        for path, expected in ((backup, current), (pending, desired)):
            if os.path.lexists(path) and oc.read_private(path) != expected:
                raise AgentError("OpenCode default-change files conflict; preserve originals")
        for path, expected in ((backup, current), (pending, desired)):
            if not os.path.lexists(path):
                oc.create_file(path, expected)
        if oc.read_private(root / "deepseek.json") != current:
            raise AgentError("OpenCode configuration changed during preparation")
        os.replace(pending, root / "deepseek.json")
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    # Recreate is necessary for the atomically replaced read-only bind-mounted file.
    # Existing workspace/home bindings, including the provider key, are unchanged.
    oc.compose(
        root,
        "up",
        "-d",
        "--no-build",
        "--force-recreate",
        "--pull",
        "never",
        "opencode",
        timeout=90,
    )
    item = oc.container_state()
    if (
        item is None
        or item["state"] != "running"
        or not oc.inspect_policy(item, root, deepseek=True)
    ):
        raise AgentError("Inspect the original default-change operation before continuing")
    return {
        "provider_setup": "pro_defaults_applied",
        "container_recreated": True,
        "workspace_and_home_preserved": True,
        "credentials_changed": False,
        "model": pro,
        "small_model": pro,
        "loaded_defaults_verification_pending": True,
    }


def setup(target: Any) -> dict[str, Any]:
    from scripts import lbfast_opencode as oc

    target.require_clean()
    target.require_branch()
    oc.prepare(oc.CONTROL, oc.ROOT, target.head())
    item = oc.container_state()
    if item is None or item["state"] != "running":
        raise AgentError("Start the existing OpenCode pilot before provider setup")
    expected_image = oc.read_private(oc.ROOT / "image-id", 100).decode().strip()
    if (
        item["image"] != expected_image
        or oc.docker("image", "inspect", oc.IMAGE, "--format", "{{.Id}}") != expected_image
    ):
        raise AgentError("OpenCode pinned image identity differs")
    ready = enabled(oc.ROOT)
    if ready and oc.inspect_policy(item, oc.ROOT, deepseek=True):
        return apply_pro_default(oc.ROOT)
    if not oc.inspect_policy(item, oc.ROOT, deepseek=False):
        raise AgentError("Unexpected OpenCode container policy before provider setup")
    code, listing = command("opencode", "session", "list", "--format", "json")
    # OpenCode v1.18.30 session.ts returns no stdout when sessions.length is zero.
    # A nonzero process result still refuses; populated/malformed output is not empty.
    if code != 0 or (listing.strip() and json.loads(listing) != []):
        raise AgentError(
            "Provider setup requires an empty pilot session history; no sessions deleted"
        )
    stage(oc.ROOT)
    oc.compose(oc.ROOT, "config", "--quiet")
    oc.compose(
        oc.ROOT,
        "up",
        "-d",
        "--no-build",
        "--force-recreate",
        "--pull",
        "never",
        "opencode",
        timeout=90,
    )
    final = oc.container_state()
    if (
        final is None
        or final["state"] != "running"
        or not oc.inspect_policy(final, oc.ROOT, deepseek=True)
    ):
        raise AgentError("Provider setup needs original-operation inspection; do not reseed")
    return {
        "provider_setup": "prepared",
        "container_recreated": True,
        "workspace_and_home_preserved": True,
        "credential_added": False,
    }


# Fixed program runs only inside the container, never returning credentials,
# headers, exception text, provider body or account balance. No generation.
PROBE = r"""
import http.client, json, ssl
from pathlib import Path
result = {"credentials_present": False, "authenticated": False, "https_reachable": False,
          "http_status": None, "available_models": [], "generation_requested": False}
connection = None
try:
    path = Path.home() / ".local/share/opencode/auth.json"
    auth = json.loads(path.read_text()) if path.exists() else {}
    entry = auth.get("deepseek", {})
    key = entry.get("key") if entry.get("type") == "api" else None
    if key is not None and (not isinstance(key, str) or not key or len(key) > 1024
                            or any(ord(c) < 33 or ord(c) > 126 for c in key)):
        raise ValueError("invalid credential")
    result["credentials_present"] = bool(key)
    connection = http.client.HTTPSConnection("api.deepseek.com", timeout=12,
                                              context=ssl.create_default_context())
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    connection.request("GET", "/models", headers=headers)
    response = connection.getresponse()
    body = response.read(65537)
    result.update(https_reachable=True, http_status=response.status)
    if response.status == 200 and key and len(body) <= 65536:
        value = json.loads(body)
        names = {item.get("id") for item in value.get("data", []) if isinstance(item, dict)}
        result["authenticated"] = True
        result["available_models"] = [m for m in ("deepseek-v4-flash", "deepseek-v4-pro") if m in names]
except Exception:
    result["error"] = "connection_or_credential_check_failed"
finally:
    if connection is not None:
        connection.close()
print(json.dumps(result))
"""


def check() -> dict[str, Any]:
    from scripts import lbfast_opencode as oc

    item = oc.container_state()
    if (
        not enabled(oc.ROOT)
        or item is None
        or item["state"] != "running"
        or not oc.inspect_policy(item, oc.ROOT)
    ):
        raise AgentError("DeepSeek configuration is not ready for connection checks")
    code, raw = command("python3", "-c", PROBE)
    if code != 0:
        raise AgentError("DeepSeek connection check could not run; no generation requested")
    value = json.loads(raw)
    result = {
        name: value.get(name) is True
        for name in ("credentials_present", "authenticated", "https_reachable")
    }
    status = value.get("http_status")
    result["http_status"] = status if type(status) is int and 100 <= status <= 599 else None
    listed = value.get("available_models")
    result["available_models"] = [m for m in MODELS if isinstance(listed, list) and m in listed]
    result["generation_requested"] = False
    help_code, help_text = command("opencode", "auth", "login", "--help")
    result["native_provider_login_supported"] = help_code == 0 and "--provider" in help_text
    models_code, model_text = command("opencode", "models", "deepseek")
    result["opencode_models"] = [
        "deepseek/" + m
        for m in MODELS
        if models_code == 0 and "deepseek/" + m in model_text.splitlines()
    ]
    result["server_defaults"] = server_defaults()
    result["hard_budget_enforced"] = False
    result["ready_for_unattended_jobs"] = False
    return result
