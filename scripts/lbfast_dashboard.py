"""Fixed-route, loopback-only read-only Local Bridge dashboard."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import marshal
import os
import signal
import stat
import sys
import threading
import time
import types
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from scripts.lbfast_base import ACTIVE_MARKER, RUNTIME_PATHS
from scripts.lbfast_dashboard_data import DashboardCollector
from scripts.lbfast_dashboard_github import ObservationError, head, read_command
from scripts.lbfast_native_inspect import InspectionAdapter, InspectionConsole
from scripts.lbfast_prompt_console import (
    BridgePromptAdapter,
    PromptConsole,
    console_get,
    console_post,
    open_store,
)
from scripts.lbfast_workspaces import control_workspace

MAX_ASSET_BYTES = 512 * 1024
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_CONNECTIONS = 16
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/console": ("console.html", "text/html; charset=utf-8"),
    "/console.css": ("console.css", "text/css; charset=utf-8"),
    "/console.js": ("console.js", "text/javascript; charset=utf-8"),
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
WATCH_PATHS = tuple(
    sorted(
        RUNTIME_PATHS
        | {
            "scripts/lbfast_dashboard.py",
            "scripts/lbfast_dashboard_data.py",
            "scripts/lbfast_prompt_console.py",
            "scripts/lbfast_native_inspect.py",
            "scripts/lbfast_dashboard_github.py",
            *(f"dashboard/{name}" for name, _media in ASSETS.values()),
        }
    )
)


def asset_bytes(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("dashboard asset must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            content = stream.read(MAX_ASSET_BYTES + 1)
        if len(content) > MAX_ASSET_BYTES:
            raise ValueError("dashboard asset exceeds size limit")
        return content
    finally:
        os.close(descriptor)


def loaded_fingerprint(assets: dict[str, tuple[bytes, str]]) -> str:
    """Identify actual loaded functions and served assets, never infer a loaded commit."""
    digest = hashlib.sha256()
    for relative in WATCH_PATHS:
        module_name = relative.removesuffix(".py").replace("/", ".")
        module = (
            sys.modules[__name__]
            if module_name == "scripts.lbfast_dashboard"
            else sys.modules.get(module_name)
        )
        if module is None:
            continue
        for name, item in sorted(vars(module).items()):
            candidates = {name: item}
            if isinstance(item, type) and item.__module__ == module.__name__:
                candidates = {f"{name}.{key}": value for key, value in vars(item).items()}
            for key, candidate in sorted(candidates.items()):
                if isinstance(candidate, (staticmethod, classmethod)):
                    candidate = candidate.__func__
                if isinstance(candidate, types.FunctionType) and (
                    candidate.__module__ == module.__name__
                ):
                    digest.update(f"{module_name}.{key}\0".encode())
                    digest.update(marshal.dumps(candidate.__code__))
    for route, (content, media) in sorted(assets.items()):
        digest.update(route.encode() + b"\0" + media.encode() + b"\0" + content)
    return digest.hexdigest()


class DashboardRuntime:
    """Cached loaded identity and read-only observation of committed source changes."""

    def __init__(self, repo: Path, branch: str, assets: dict[str, tuple[bytes, str]]) -> None:
        self.repo = repo
        self.branch = branch
        self._lock = threading.Lock()
        self._startup_fingerprint: str | None = None
        self._state: dict[str, Any] = {
            "instance": uuid.uuid4().hex,
            "started_at": time.time(),
            "startup_checkout_head": None,
            "loaded_head": None,
            "loaded_code_fingerprint": loaded_fingerprint(assets),
            "fingerprint_kind": "python-code-and-assets-v1",
            "observed_checkout_head": None,
            "observed_at": None,
            "update_state": "unavailable",
            "error": None,
        }
        try:
            checkout, clean = self._checkout()
            self._startup_fingerprint = self._source_fingerprint(checkout)
            after, after_clean = self._checkout()
            stable = checkout == after and clean and after_clean
            self._state.update(
                startup_checkout_head=checkout,
                observed_checkout_head=after,
                observed_at=time.time(),
                update_state="unchanged" if stable else "pending",
                error=None if stable else "Waiting for a stable clean checkout",
            )
        except (ObservationError, OSError, ValueError):
            self._state["error"] = "Dashboard source observation unavailable"

    def _checkout(self) -> tuple[str, bool]:
        marker = self.repo / ".git" / ACTIVE_MARKER
        writing = os.path.lexists(marker)
        raw = read_command(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.untrackedCache=false",
                "status",
                "--porcelain=v2",
                "--branch",
                "--untracked-files=normal",
            ],
            cwd=self.repo,
            timeout=2,
            limit=65536,
        )
        lines = raw.splitlines()
        heads = [
            line.removeprefix("# branch.oid ") for line in lines if line.startswith("# branch.oid ")
        ]
        branches = [
            line.removeprefix("# branch.head ")
            for line in lines
            if line.startswith("# branch.head ")
        ]
        if len(heads) != 1 or head(heads[0]) is None or branches != [self.branch]:
            raise ObservationError("Dashboard checkout identity unavailable")
        clean = not any(line and not line.startswith("# ") for line in lines)
        return heads[0], clean and not writing and not os.path.lexists(marker)

    def _source_fingerprint(self, checkout: str) -> str:
        """Hash fixed tracked Git blobs; a clean status alone does not prove disk bytes."""
        raw = read_command(
            ["git", "ls-tree", "--full-tree", "-z", checkout, "--", *WATCH_PATHS],
            cwd=self.repo,
            timeout=2,
            limit=65536,
        )
        entries = {}
        for entry in raw.split("\0"):
            if not entry:
                continue
            metadata, relative = entry.split("\t", 1)
            mode, kind, object_id = metadata.split(" ")
            if (
                mode not in {"100644", "100755"}
                or kind != "blob"
                or head(object_id) is None
                or relative not in WATCH_PATHS
                or relative in entries
            ):
                raise ObservationError("Dashboard committed source identity unavailable")
            entries[relative] = object_id
        if set(entries) != set(WATCH_PATHS):
            raise ObservationError("Dashboard committed source identity incomplete")
        digest = hashlib.sha256()
        for relative, object_id in sorted(entries.items()):
            digest.update(relative.encode() + b"\0" + object_id.encode() + b"\0")
        return digest.hexdigest()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._state)

    def refresh(self) -> None:
        """Observe update needs without restarting or importing mutable checkout files."""
        try:
            checkout, clean = self._checkout()
            fingerprint = self._source_fingerprint(checkout) if clean else None
            after, after_clean = self._checkout()
            stable = checkout == after and clean and after_clean
            changed = stable and fingerprint != self._startup_fingerprint
            with self._lock:
                self._state.update(
                    observed_checkout_head=after,
                    observed_at=time.time(),
                    update_state=(
                        "pending" if not stable else "restart_required" if changed else "unchanged"
                    ),
                    error=(
                        "Waiting for a stable clean checkout"
                        if not stable
                        else "Committed dashboard source changed; restart after verification"
                        if changed
                        else None
                    ),
                )
        except (ObservationError, OSError, ValueError):
            with self._lock:
                self._state.update(
                    observed_at=time.time(),
                    update_state="unavailable",
                    error="Dashboard source observation unavailable",
                )


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = MAX_CONNECTIONS
    allow_reuse_address = True

    def __init__(
        self,
        port: int,
        assets: Path,
        snapshot: Callable[[], dict[str, Any]],
    ) -> None:
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("invalid dashboard port")
        if assets.is_symlink() or not assets.is_dir():
            raise ValueError("dashboard assets must be a regular directory")
        self.assets = {
            route: (asset_bytes(assets / name), media) for route, (name, media) in ASSETS.items()
        }
        self.snapshot = snapshot
        self.console: PromptConsole | None = None
        self.inspection: InspectionConsole | None = None
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(("127.0.0.1", port), DashboardHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def process_request(self, request, client_address) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address) -> None:
        # Never print request content or an upstream exception with credentials.
        print(json.dumps({"event": "DASHBOARD_HTTP_ERROR"}), file=sys.stderr, flush=True)


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "LocalBridgeDashboard/1"
    sys_version = ""

    def log_message(self, _format: str, *args: Any) -> None:
        # Routine refreshes are silent; arbitrary request paths are never logged.
        return

    def respond(self, code: int, content: bytes, media: str) -> None:
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Connection", "close")
        if code == 405:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def error_response(self, code: int, message: str) -> None:
        body = json.dumps({"error": message}, ensure_ascii=True).encode()
        self.respond(code, body, "application/json; charset=utf-8")

    def allowed_request(self) -> bool:
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update({"127.0.0.1", "localhost"})
        host_values = self.headers.get_all("Host", [])
        if len(host_values) != 1 or host_values[0].lower() not in allowed:
            self.error_response(403, "Host is not allowed")
            return False
        origin = self.headers.get("Origin")
        if (
            origin is not None and origin not in {f"http://{name}" for name in allowed}
        ) or self.headers.get("Sec-Fetch-Site") == "cross-site":
            self.error_response(403, "Cross-origin requests are not allowed")
            return False
        return True

    def do_GET(self) -> None:
        if not self.allowed_request():
            return
        if self.path in self.server.assets:
            content, media = self.server.assets[self.path]
            self.respond(200, content, media)
        elif self.path in {"/api/prompts", "/api/inspections"}:
            console_get(self)
        elif self.path == "/favicon.ico":
            self.respond(204, b"", "image/x-icon")
        elif self.path == "/api/snapshot":
            try:
                content = json.dumps(
                    self.server.snapshot(),
                    ensure_ascii=True,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode()
                if len(content) > MAX_SNAPSHOT_BYTES:
                    raise ValueError("snapshot exceeds size limit")
            except Exception:  # noqa: BLE001
                self.error_response(503, "Dashboard observations are temporarily unavailable")
                return
            self.respond(200, content, "application/json; charset=utf-8")
        else:
            self.error_response(404, "Route not found")

    def do_HEAD(self) -> None:
        self.do_GET()

    def reject_method(self) -> None:
        self.error_response(405, "This dashboard supports reads only")

    def do_POST(self) -> None:
        if not self.allowed_request():
            return
        if self.path not in {"/api/prompts", "/api/inspections"}:
            self.reject_method()
            return
        console_post(self)

    do_PUT = reject_method
    do_PATCH = reject_method
    do_DELETE = reject_method
    do_OPTIONS = reject_method
    do_TRACE = reject_method
    do_CONNECT = reject_method


class RefreshWorkers:
    """Bounded collectors and runtime observation run independently of HTTP requests."""

    def __init__(
        self, collector: DashboardCollector, runtime: Callable[[], Any] | None = None
    ) -> None:
        self.stop = threading.Event()
        self.threads = [
            threading.Thread(target=self.refresh, args=(collector.refresh_local, 5), daemon=True),
            threading.Thread(target=self.refresh, args=(collector.refresh_github, 30), daemon=True),
        ]
        if runtime is not None:
            self.threads.append(
                threading.Thread(target=self.refresh, args=(runtime, 5), daemon=True)
            )

    def refresh(self, collect: Callable[[], Any], interval: int) -> None:
        while not self.stop.is_set():
            try:
                collect()
            except Exception as exc:  # noqa: BLE001
                print(
                    json.dumps({"event": "DASHBOARD_REFRESH_ERROR", "type": type(exc).__name__}),
                    file=sys.stderr,
                    flush=True,
                )
            self.stop.wait(interval)

    def start(self) -> None:
        for thread in self.threads:
            thread.start()

    def close(self) -> None:
        self.stop.set()
        deadline = time.monotonic() + 25
        for thread in self.threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--github-repo")
    parser.add_argument("--branch")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--enable-console",
        action="store_true",
        help="Enable the local prompt outbox for this mailbox",
    )
    args = parser.parse_args()
    if not args.github_repo or not args.branch:
        control = control_workspace(args.repo)
        args.github_repo = args.github_repo or control.github_repo
        args.branch = args.branch or control.branch
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    repo = args.repo.resolve(strict=True)
    collector = DashboardCollector(repo, args.github_repo, args.branch)
    server = DashboardServer(args.port, repo / "dashboard", collector.snapshot)
    runtime = DashboardRuntime(repo, args.branch, server.assets)
    operator_resources = []
    if args.enable_console:
        factories = (
            (
                "console",
                "dashboard-console",
                lambda db: PromptConsole(db, BridgePromptAdapter(repo, args.github_repo)),
            ),
            (
                "inspection",
                "native-inspect",
                lambda db: InspectionConsole(db, InspectionAdapter(repo, db, args.github_repo)),
            ),
        )
        for field, directory, factory in factories:
            db = lock = None
            try:
                db, lock = open_store(repo / ".git" / "lbfast-consoles" / directory)
                surface = factory(db)
            except Exception:  # noqa: BLE001 - each operator surface fails independently
                if db is not None:
                    db.close()
                if lock is not None:
                    os.close(lock)
                print(
                    json.dumps({"event": "DASHBOARD_OPERATOR_UNAVAILABLE", "surface": field}),
                    file=sys.stderr,
                    flush=True,
                )
            else:
                setattr(server, field, surface)
                operator_resources.append((surface, db, lock))

    def snapshot() -> dict[str, Any]:
        return {**collector.snapshot(), "dashboard_runtime": runtime.snapshot()}

    server.snapshot = snapshot

    workers = RefreshWorkers(collector, runtime.refresh)

    def stop(_signum, _frame) -> None:
        workers.stop.set()
        for surface, _db, _lock in operator_resources:
            surface.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    workers.start()
    for surface, _db, _lock in operator_resources:
        surface.start()
    print(
        json.dumps({"event": "DASHBOARD_STARTED", "url": f"http://127.0.0.1:{args.port}"}),
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        for surface, _db, _lock in operator_resources:
            surface.stop.set()
        for surface, db, lock in operator_resources:
            surface.close()
            if surface.thread is None or not surface.thread.is_alive():
                db.close()
                os.close(lock)
        workers.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
