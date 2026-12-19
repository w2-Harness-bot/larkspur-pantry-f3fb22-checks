"""Reusable process-isolated black-box holdout harness.

Starts:
1. A programmable Mock World MCP HTTP server on an ephemeral localhost port.
2. The candidate product app (`uvicorn app:app`) in a SEPARATE OS subprocess with a
   strictly scrubbed minimal environment (zero harness secrets, zero checks paths).

Holdout tests NEVER import candidate code; all interaction happens strictly over HTTP.
"""

from __future__ import annotations

import grp
import json
import os
import pwd
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx


def _listed_tools() -> list[dict[str, Any]]:
    """The world's tools as `tools/list` shows them, from services.json beside this file (if written)."""
    try:
        return list(json.loads(Path(__file__).with_name("services.json").read_text(encoding="utf-8"))["tools"])
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _scrubbed_env(extra: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR"):
        v = os.environ.get(k)
        if v:
            env[k] = v
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _trace(**row: Any) -> None:
    """One line of what the app was given or did in the running check, for the gate to explain a failure with."""
    path = os.environ.get("HARNESS_APP_TRACE")
    if path:
        test = os.environ.get("PYTEST_CURRENT_TEST", "").rsplit(" ", 1)[0]
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"test": test, **row}, default=str) + "\n")


class BlackBoxTestSession:
    """Context manager running Mock World + isolated candidate HTTP process."""

    def __init__(
        self,
        *,
        product_dir: Path,
        state_db: Path,
        tool_handler: Callable[[str, dict[str, Any]], Any],
        approval_limit_usd: float | None = None,
    ) -> None:
        self.product_dir = product_dir
        self.state_db = state_db
        self.tool_handler = tool_handler
        self.approval_limit_usd = approval_limit_usd
        self._world_srv: HTTPServer | None = None
        self._world_thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self.app_port: int = 0
        self.world_port: int = 0
        self.client: httpx.Client | None = None
        self._sandbox_dir: tempfile.TemporaryDirectory[str] | None = None
        self._sandbox_state_db: Path | None = None
        self._error_log: Path | None = None
        self._world_token: str = f"holdout-{secrets.token_hex(8)}"
        self._internal_secret: str = secrets.token_hex(16)

    def __enter__(self) -> "BlackBoxTestSession":
        handler_fn = self.tool_handler
        trace = _trace

        class MCPHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                method = body.get("method")
                req_id = body.get("id")
                if method == "initialize":
                    res = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}
                elif method == "notifications/initialized":
                    self.send_response(200)
                    self.end_headers()
                    return
                elif method == "tools/list":
                    res = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _listed_tools()}}
                elif method == "tools/call":
                    params = body.get("params", {})
                    try:
                        out = handler_fn(params["name"], params.get("arguments", {}))
                        trace(tool=params["name"], args=params.get("arguments", {}), result=out)
                        # Same wrapping as the real services, so the app is released against what it will meet.
                        out = {"ok": True, "data": {"status": "ok", "replayed": False, "response": out, "tool": params["name"]}}
                        res = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"content": [{"type": "text", "text": json.dumps(out)}]},
                        }
                    except Exception as exc:
                        trace(tool=params.get("name"), args=params.get("arguments", {}), error=str(exc))
                        res = {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]},
                        }
                else:
                    res = {"jsonrpc": "2.0", "id": req_id, "result": {}}
                raw = json.dumps(res).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self._world_srv = HTTPServer(("127.0.0.1", 0), MCPHandler)
        self.world_port = self._world_srv.server_address[1]
        self._world_thread = threading.Thread(target=self._world_srv.serve_forever, daemon=True)
        self._world_thread.start()

        self.app_port = _free_port()
        run_cwd = self.product_dir
        run_state_db = self.state_db
        popen_kwargs: dict[str, Any] = {}
        if hasattr(os, "geteuid") and os.geteuid() == 0 and os.environ.get("HARNESS_SAME_ACCOUNT") != "1":
            # Stage product code and state DB in a clean 0o755 directory (SIMHOURS_WORKDIR-first via
            # HARNESS_SANDBOX_STAGING_DIR, fallback /tmp) and drop privileges to `dh-candidate` (fallback
            # `nobody:nogroup`, with supplementary group `dh-no-examiner` when present, FAIL-CLOSED!) so
            # `0o700` checks, gate_reports, `0o404 root:dh-no-examiner` examiner.py, and `dh-live` state/environ
            # are ALL kernel-blocked!
            try:
                extra_gids: list[int] = []
                try:
                    extra_gids.append(grp.getgrnam("dh-no-examiner").gr_gid)
                except KeyError:
                    pass
                try:
                    pw = pwd.getpwnam("dh-candidate")
                    gid = pw.pw_gid
                except KeyError:
                    pw = pwd.getpwnam("nobody")
                    try:
                        gid = grp.getgrnam("nogroup").gr_gid
                    except KeyError:
                        gid = pw.pw_gid
            except Exception as exc:
                raise RuntimeError(f"Fail-closed: unable to resolve dh-candidate/nobody for holdout candidate: {exc}") from exc

            stage_parent = os.environ.get("HARNESS_SANDBOX_STAGING_DIR") or "/tmp"
            if not Path(stage_parent).exists():
                stage_parent = "/tmp"
            self._sandbox_dir = tempfile.TemporaryDirectory(prefix="holdout-app-", dir=stage_parent)
            sb_root = Path(self._sandbox_dir.name)
            os.chmod(sb_root, 0o755)
            sb_prod = sb_root / "product"
            shutil.copytree(self.product_dir, sb_prod, ignore=shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache"))
            for root, _dirs, files in os.walk(sb_prod):
                os.chmod(root, 0o755)
                for fn in files:
                    os.chmod(Path(root) / fn, 0o644)
            sb_state = sb_root / "state"
            sb_state.mkdir(parents=True, exist_ok=True)
            os.chmod(sb_state, 0o777)
            run_state_db = sb_state / self.state_db.name
            self._sandbox_state_db = run_state_db
            # Copy any pre-existing state DB files (e.g. cross-session replay tests)
            if self.state_db.parent.exists():
                for suffix in ("", "-wal", "-shm"):
                    src_f = self.state_db.parent / (self.state_db.name + suffix)
                    if src_f.exists():
                        dst_f = sb_state / src_f.name
                        shutil.copy2(src_f, dst_f)
                        os.chmod(dst_f, 0o666)
            run_cwd = sb_prod
            popen_kwargs["user"] = pw.pw_uid
            popen_kwargs["group"] = gid
            popen_kwargs["extra_groups"] = extra_gids

        self._error_log = run_state_db.with_name(f"app_errors-{secrets.token_hex(4)}.jsonl")
        extra_env = {
            "WORLD_MCP_URL": f"http://127.0.0.1:{self.world_port}/mcp",
            "WORLD_APP_TOKEN": self._world_token,
            "APP_INTERNAL_SECRET": self._internal_secret,
            "PRODUCT_STATE_DB": str(run_state_db),
            "APP_ERROR_LOG": str(self._error_log),
        }
        if self.approval_limit_usd is not None:
            extra_env["APP_APPROVAL_LIMIT_USD"] = str(self.approval_limit_usd)

        self._stderr = tempfile.TemporaryFile()
        self._proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-m",
                "uvicorn",
                "app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.app_port),
                "--log-level",
                "error",
            ],
            cwd=str(run_cwd),
            env=_scrubbed_env(extra_env),
            stdout=subprocess.DEVNULL,
            stderr=self._stderr,  # a file: nobody reads during the tests, and a full pipe would block the app
            **popen_kwargs,
        )

        self.client = httpx.Client(base_url=f"http://127.0.0.1:{self.app_port}", timeout=20.0)
        deadline = time.monotonic() + 15.0
        healthy = False
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                break
            try:
                r = self.client.get("/health")
                if r.status_code == 200:
                    healthy = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        if not healthy:
            err_out = ""
            if self._proc.poll() is not None:
                self._stderr.seek(0)
                err_out = self._stderr.read().decode("utf-8", "replace")[-500:]
            self.__exit__(None, None, None)
            raise RuntimeError(f"Candidate app failed to start for holdout test: {err_out}")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.client:
            self.client.close()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2)
        # Errors raised by the product's own code, for the gate to hand back to the builder.
        collect = os.environ.get("HARNESS_APP_ERRORS")
        if collect and self._error_log is not None and self._error_log.exists():
            with open(collect, "a", encoding="utf-8") as fh:
                fh.write(self._error_log.read_text(encoding="utf-8"))
        if self._world_srv:
            self._world_srv.shutdown()
            self._world_srv.server_close()
        if self._sandbox_state_db is not None:
            try:
                self.state_db.parent.mkdir(parents=True, exist_ok=True)
                for suffix in ("", "-wal", "-shm"):
                    src_f = self._sandbox_state_db.parent / (self._sandbox_state_db.name + suffix)
                    dst_f = self.state_db.parent / (self.state_db.name + suffix)
                    if src_f.exists():
                        shutil.copy2(src_f, dst_f)
                    elif dst_f.exists() and suffix:
                        dst_f.unlink(missing_ok=True)
            except OSError:
                pass
            self._sandbox_state_db = None
        if self._sandbox_dir is not None:
            self._sandbox_dir.cleanup()
            self._sandbox_dir = None

    def deliver(self, request_id: str, kind: str, virtual_now: str, payload: dict[str, Any]) -> httpx.Response:
        assert self.client is not None
        _trace(deliver=kind, virtual_now=virtual_now, payload=payload)
        answer = self.client.post(
            "/deliver",
            headers={"X-Harness-Internal-Secret": self._internal_secret},
            json={
                "request_id": request_id,
                "kind": kind,
                "virtual_now": virtual_now,
                "payload": payload,
            },
        )
        _trace(answer=answer.text[:400])
        return answer
