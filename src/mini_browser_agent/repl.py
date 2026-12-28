"""Persistent Python REPL engine with timeout kill-and-restart recovery.

Implements both the parent-side ``Repl`` controller and the child ``--worker``
entrypoint in a single module:
- Cross-platform transport via loopback TCP (127.0.0.1 ephemeral port) + HMAC
  token authentication (no POSIX-only fd passing or socketpair).
- Allowlisted worker environment so API keys and tokens stay out of ``os.environ``.
- Process-tree isolation: POSIX process groups (``start_new_session`` +
  ``killpg``) and Windows Job Objects (``KILL_ON_JOB_CLOSE``) plus
  ``taskkill /F /T`` fallback.
- Per-cell stdout/stderr redirection (including child subprocesses) to
  ``cells/NNNN.txt``, preserving partial output even when a cell is killed.
- Atomic JSON checkpoints (tmp + ``os.replace``) with ``partial.json`` fallback
  and continuous cell numbering across worker restarts.
- Parent-death watchdog thread inside the worker to prevent orphan processes.

Design reference: browser-use v1.0.10 ``browser_use/repl/session.py`` & ``worker.py``.
All code independently implemented.
"""

from __future__ import annotations

import ast
import asyncio
import atexit
import base64
import contextlib
import hmac
import inspect
import io
import json
import os
import pprint
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import weakref
from pathlib import Path
from typing import Any, Literal

from .models import CellResult

# ── Constants ──────────────────────────────────────────────────────

MAX_OUTPUT_CHARS = 12_000
MAX_IMAGES_PER_CELL = 4
MAX_IMAGE_SIDE = 2048
MAX_IMAGE_BYTES = 5_000_000
DEFAULT_CELL_TIMEOUT_S = 60.0
STREAM_LIMIT = 64 * 1024 * 1024
STARTUP_TIMEOUT_S = 30.0
AUTH_TIMEOUT_S = 10.0

BROWSER_HELPER_NAMES = (
    "goto",
    "js",
    "page_info",
    "ax_tree",
    "click",
    "type_text",
    "press_key",
    "screenshot",
    "cdp",
)

ENV_ALLOWLIST = frozenset({
    "PATH",
    "PATHEXT",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "USER",
    "USERNAME",
    "LOGNAME",
    "SHELL",
    "TERM",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "TEMP",
    "TMP",
    "TMPDIR",
    "LANG",
    "LANGUAGE",
    "TZ",
    "XDG_CONFIG_HOME",
    "XDG_RUNTIME_DIR",
    "XDG_CACHE_HOME",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
})

SECRET_KEY_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)

_RESTART_NOTICE = (
    "{reason}. The REPL was restarted: Python variables are lost; "
    "files and browser state survive. Actions may have partially executed: "
    "inspect before retrying."
)


class BrowserNotConnectedError(RuntimeError):
    """Raised when a browser helper is called without an active CDP connection."""


# ── Environment & output helpers ───────────────────────────────────


def worker_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build an allowlisted environment for the REPL worker subprocess.

    Strips any variable whose name looks like a credential from both the parent
    environment and caller-supplied ``extra`` entries.
    """
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if (upper in ENV_ALLOWLIST or upper.startswith("LC_")) and not SECRET_KEY_RE.search(key):
            env[key] = value
    if extra:
        for key, value in extra.items():
            if not SECRET_KEY_RE.search(key):
                env[key] = value
    return env


def clip_output(
    text: str,
    output_path: Path | str,
    limit: int = MAX_OUTPUT_CHARS,
) -> tuple[str, bool]:
    """Clip cell output to ``limit`` characters and point to the full log file."""
    if len(text) <= limit:
        return text, False
    return f"{text[:limit]}\n[Truncated. Full captured output: {output_path}]", True


def _read_head(path: Path, max_chars: int = MAX_OUTPUT_CHARS + 1) -> str:
    """Read up to ``max_chars`` characters from a cell output file."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(max_chars)
    except FileNotFoundError:
        return ""


def _write_atomic(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via a temporary sibling file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


def read_partial(workspace: Path | str) -> dict[str, Any] | None:
    """Load ``workspace/partial.json`` if it exists and contains a JSON object."""
    path = Path(workspace) / "partial.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


# ── Cross-platform process-tree management ─────────────────────────


def _configure_kernel32() -> Any:
    """Configure explicit 64-bit-safe ctypes signatures on ``kernel32``."""
    import ctypes

    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle_t = ctypes.c_void_p
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    kernel32.CreateJobObjectW.restype = handle_t
    kernel32.SetInformationJobObject.argtypes = [
        handle_t,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    kernel32.SetInformationJobObject.restype = ctypes.c_int
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = handle_t
    kernel32.AssignProcessToJobObject.argtypes = [handle_t, handle_t]
    kernel32.AssignProcessToJobObject.restype = ctypes.c_int
    kernel32.TerminateJobObject.argtypes = [handle_t, ctypes.c_uint32]
    kernel32.TerminateJobObject.restype = ctypes.c_int
    kernel32.WaitForSingleObject.argtypes = [handle_t, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [handle_t]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32


def _create_job_for_pid(pid: int) -> int | None:
    """Create a Windows Job Object with ``KILL_ON_JOB_CLOSE`` for ``pid``.

    Returns the integer handle on success, or ``None`` on non-Windows platforms
    or when Job Object creation/assignment fails.
    """
    if sys.platform != "win32":
        return None
    import ctypes

    class BasicLimitInfo(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.c_uint32),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.c_uint32),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.c_uint32),
            ("SchedulingClass", ctypes.c_uint32),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class ExtendedLimitInfo(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInfo),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = _configure_kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None

    info = ExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    # JobObjectExtendedLimitInformation = 9
    kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))

    # PROCESS_SET_QUOTA (0x0100) | PROCESS_TERMINATE (0x0001)
    process = kernel32.OpenProcess(0x0101, False, pid)
    ok = bool(process and kernel32.AssignProcessToJobObject(job, process))
    if process:
        kernel32.CloseHandle(process)
    if not ok:
        kernel32.CloseHandle(job)
        return None
    return int(job)


def _kill_tree(pid: int, job: int | None = None) -> None:
    """Forcefully terminate a worker process and all descendants."""
    if sys.platform == "win32":
        if job is not None:
            kernel32 = _configure_kernel32()
            with contextlib.suppress(OSError):
                kernel32.TerminateJobObject(job, 1)
                kernel32.CloseHandle(job)
        with contextlib.suppress(OSError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                check=False,
            )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(pid, signal.SIGKILL)


_LIVE_WORKERS: dict[int, int | None] = {}
_OWN_JOB: int | None = None  # Worker-side self-owned Job Object on Windows


def _end_worker(pid: int, job: int | None) -> None:
    _LIVE_WORKERS.pop(pid, None)
    _kill_tree(pid, job)


def kill_all_workers() -> None:
    """Terminate every live REPL worker started by this process."""
    while _LIVE_WORKERS:
        pid, job = _LIVE_WORKERS.popitem()
        _kill_tree(pid, job)


atexit.register(kill_all_workers)


async def _wait_proc_exit(proc: subprocess.Popen[bytes]) -> None:
    """Poll until ``proc`` exits and is reaped without binding to a child watcher."""
    while proc.poll() is None:
        await asyncio.sleep(0.02)


# ── Parent-side Repl controller ────────────────────────────────────


class Repl:
    """Manages a persistent Python REPL worker subprocess for one workspace."""

    def __init__(
        self,
        workspace: Path | str,
        *,
        cdp_ws_url: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.cdp_ws_url = cdp_ws_url
        self.extra_env = dict(env) if env else {}
        self.cells_dir = self.workspace / "cells"
        self.partial_path = self.workspace / "partial.json"
        self.log_path = self.workspace / "worker.log"

        self._proc: subprocess.Popen[bytes] | None = None
        self._job: int | None = None
        self._reaper: weakref.finalize | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

        # Keep cell numbering continuous across worker restarts and Repl instances.
        if self.cells_dir.exists():
            nums = [int(p.stem) for p in self.cells_dir.glob("*.txt") if p.stem.isdigit()]
            self.cell_count = max(nums, default=0)
        else:
            self.cell_count = 0

    async def __aenter__(self) -> Repl:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def read_partial(self) -> dict[str, Any] | None:
        """Read ``partial.json`` written by ``checkpoint(..., partial=True)``."""
        return read_partial(self.workspace)

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def start(self) -> None:
        """Launch a fresh worker subprocess and complete loopback token handshake."""
        await self.close()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.cells_dir.mkdir(parents=True, exist_ok=True)

        loop = asyncio.get_running_loop()
        self._loop = loop
        token = secrets.token_hex(32)
        expected_token = token.encode("ascii")
        connected: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            loop.create_future()
        )

        async def on_connect(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=AUTH_TIMEOUT_S)
            except Exception:
                line = b""
            if not connected.done() and hmac.compare_digest(line.strip(), expected_token):
                connected.set_result((reader, writer))
            else:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()

        server = await asyncio.start_server(on_connect, "127.0.0.1", 0, limit=STREAM_LIMIT)
        port = server.sockets[0].getsockname()[1]

        env = worker_env(self.extra_env)
        env.update({
            "MBA_REPL_PORT": str(port),
            "MBA_REPL_TOKEN": token,
            "MBA_REPL_PARENT_PID": str(os.getpid()),
            "MBA_WORKSPACE": str(self.workspace),
            "MBA_CDP_WS": self.cdp_ws_url or "",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUNBUFFERED": "1",
        })

        spawn_kwargs: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )

        try:
            with open(self.log_path, "ab") as log_file:
                self._proc = subprocess.Popen(
                    [sys.executable, "-P", "-m", "mini_browser_agent.repl", "--worker"],
                    cwd=self.workspace,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=log_file,
                    env=env,
                    **spawn_kwargs,
                )
            self._job = _create_job_for_pid(self._proc.pid)
            _LIVE_WORKERS[self._proc.pid] = self._job
            self._reaper = weakref.finalize(self, _end_worker, self._proc.pid, self._job)
            self._reaper.atexit = False

            exited = asyncio.create_task(_wait_proc_exit(self._proc))
            try:
                done, _ = await asyncio.wait(
                    {connected, exited},
                    timeout=STARTUP_TIMEOUT_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not exited.done():
                    exited.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await exited

            if connected not in done:
                raise RuntimeError(f"REPL worker failed to start; see {self.log_path}")

            self._reader, self._writer = connected.result()
            ready_line = await asyncio.wait_for(self._reader.readline(), timeout=STARTUP_TIMEOUT_S)
            if not ready_line:
                raise RuntimeError(f"REPL worker exited before ready; see {self.log_path}")
            ready_msg = json.loads(ready_line)
            if ready_msg.get("type") != "ready":
                raise RuntimeError(f"Unexpected worker ready payload: {ready_msg!r}")
        except BaseException as exc:
            await self.close()
            if isinstance(exc, (TimeoutError, ConnectionError, json.JSONDecodeError)):
                raise RuntimeError(f"REPL worker failed to start; see {self.log_path}") from exc
            raise
        finally:
            server.close()

    async def close(self) -> None:
        """Close the IPC connection and kill the worker process tree. Idempotent."""
        writer, self._writer = self._writer, None
        self._reader = None
        if writer is not None:
            writer.close()
            with contextlib.suppress(RuntimeError, OSError, ConnectionError):
                await writer.wait_closed()

        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        reaper, self._reaper = self._reaper, None
        if reaper is not None:
            reaper.detach()
        if proc is None:
            return

        _end_worker(proc.pid, job)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(_wait_proc_exit(proc), timeout=5.0)

    async def call(
        self,
        code: str,
        timeout: float = DEFAULT_CELL_TIMEOUT_S,
        *,
        op: Literal["exec", "eval"] = "exec",
    ) -> CellResult:
        """Execute a Python cell in the persistent worker with timeout recovery."""
        if op not in ("exec", "eval"):
            raise ValueError(f"Unsupported REPL op: {op!r} (expected 'exec' or 'eval')")

        async with self._get_lock():
            n = 0
            out_path = self.cells_dir / "0000.txt"
            try:
                needs_start = (
                    self._proc is None
                    or self._proc.poll() is not None
                    or self._reader is None
                    or self._writer is None
                    or self._loop is not asyncio.get_running_loop()
                )
                if needs_start:
                    await self.start()

                self.cell_count += 1
                n = self.cell_count
                out_path = self.cells_dir / f"{n:04d}.txt"

                assert self._writer is not None and self._reader is not None
                payload = json.dumps({"op": op, "code": code, "n": n}, ensure_ascii=False)
                self._writer.write(payload.encode("utf-8") + b"\n")
                await self._writer.drain()

                async with asyncio.timeout(timeout):
                    while True:
                        line = await self._reader.readline()
                        if not line:
                            raise ConnectionError("REPL worker exited")
                        msg = json.loads(line)
                        if msg.get("n") == n:
                            return CellResult(
                                n=n,
                                output=msg.get("output", ""),
                                error=msg.get("error"),
                                error_type=msg.get("error_type"),
                                value=msg.get("value"),
                                images=msg.get("images", []),
                                output_file=msg.get("output_file", str(out_path)),
                                timed_out=False,
                                restarted=False,
                                truncated=bool(msg.get("truncated", False)),
                            )
            except TimeoutError:
                await self.close()
                output, truncated = clip_output(_read_head(out_path), out_path)
                reason = f"Cell timed out after {timeout:g}s"
                return CellResult(
                    n=n,
                    output=output,
                    error=_RESTART_NOTICE.format(reason=reason),
                    error_type="CellTimeout",
                    output_file=str(out_path),
                    timed_out=True,
                    restarted=True,
                    truncated=truncated,
                )
            except (ConnectionError, OSError, json.JSONDecodeError):
                await self.close()
                output, truncated = clip_output(_read_head(out_path), out_path)
                reason = "REPL worker exited unexpectedly"
                return CellResult(
                    n=n,
                    output=output,
                    error=_RESTART_NOTICE.format(reason=reason),
                    error_type="WorkerExited",
                    output_file=str(out_path),
                    timed_out=False,
                    restarted=True,
                    truncated=truncated,
                )
            except asyncio.CancelledError:
                await self.close()
                raise


# ── Worker subprocess helpers & entrypoint ─────────────────────────


def _watch_parent(parent_pid: int) -> None:
    """Exit immediately if the parent process dies, preventing orphan workers."""
    if sys.platform == "win32":
        kernel32 = _configure_kernel32()
        handle = kernel32.OpenProcess(0x00100000, False, parent_pid)  # SYNCHRONIZE
        if handle:
            kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)  # INFINITE
            kernel32.CloseHandle(handle)
    else:
        while os.getppid() == parent_pid:
            time.sleep(0.2)
        if os.getpgrp() == os.getpid():
            with contextlib.suppress(OSError):
                os.killpg(os.getpid(), signal.SIGKILL)
    os._exit(1)


def _display_value(value: Any) -> None:
    if value is None:
        return
    if isinstance(value, str):
        print(value)
    else:
        print(pprint.pformat(value, width=120, sort_dicts=False))


def _compile_exec(code: str, cell_n: int) -> Any:
    """Compile a cell with top-level await and REPL-style last-expression display."""
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    tree = compile(code, f"<cell {cell_n}>", "exec", flags=ast.PyCF_ONLY_AST | flags)
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = tree.body[-1]
        call = ast.copy_location(
            ast.Call(
                func=ast.Name(id="__mba_display", ctx=ast.Load()),
                args=[last.value],
                keywords=[],
            ),
            last.value,
        )
        tree.body[-1] = ast.copy_location(ast.Expr(value=call), last)
        ast.fix_missing_locations(tree)
    return compile(tree, f"<cell {cell_n}>", "exec", flags=flags)


def _run_code_obj(code_obj: Any, ns: dict[str, Any], loop: asyncio.AbstractEventLoop) -> Any:
    if code_obj.co_flags & inspect.CO_COROUTINE:
        return loop.run_until_complete(eval(code_obj, ns))
    return exec(code_obj, ns)


def _make_image_collector(images: list[dict[str, str]]) -> Any:
    """Create ``_add_image(data, media_type)`` bound to the per-cell image list."""

    def add_image(data: bytes, media_type: str = "image/png") -> bool:
        if len(images) >= MAX_IMAGES_PER_CELL:
            print(f"[image dropped: {MAX_IMAGES_PER_CELL} per call max]")
            return False

        from PIL import Image

        try:
            img = Image.open(io.BytesIO(data))
            img.load()
        except Exception as exc:
            print(f"[image dropped: not a decodable image ({type(exc).__name__})]")
            return False

        detected = "image/jpeg" if img.format == "MPO" else (img.get_format_mimetype() or media_type)
        out_data = data
        out_media = detected

        if img.format not in ("PNG", "JPEG", "MPO", "WEBP") or img.mode in ("P", "PA"):
            if img.mode not in ("1", "L", "LA", "I", "I;16", "RGB", "RGBA"):
                img = img.convert("RGBA" if getattr(img, "has_transparency_data", False) else "RGB")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            out_data = buf.getvalue()
            out_media = "image/png"

        if len(out_data) > MAX_IMAGE_BYTES or max(img.size) > MAX_IMAGE_SIDE:
            if img.mode.startswith("I"):
                img = img.point(lambda v: v / 256).convert("L")
            rgba = img.convert("RGBA")
            rgba.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            flat = Image.new("RGB", rgba.size, "white")
            flat.paste(rgba, mask=rgba)
            buf = io.BytesIO()
            flat.save(buf, format="JPEG", quality=80)
            out_data = buf.getvalue()
            out_media = "image/jpeg"

        images.append({
            "data": base64.b64encode(out_data).decode("ascii"),
            "media_type": out_media,
        })
        return True

    return add_image


def _install_browser_helpers(
    ns: dict[str, Any],
    cdp_ws_url: str | None,
    workspace: Path,
    loop: asyncio.AbstractEventLoop,
    add_image: Any,
) -> None:
    """Install CDP helpers when available (M2), else fail-fast stubs."""
    if cdp_ws_url:
        try:
            from . import cdp as cdp_module  # type: ignore[attr-defined]
        except ImportError:
            cdp_module = None
        installer = getattr(cdp_module, "install_cdp_helpers", None)
        if callable(installer):
            installer(ns, cdp_ws_url, workspace, loop, add_image)
            return

    def make_stub(helper_name: str) -> Any:
        def unavailable(*args: Any, **kwargs: Any) -> Any:
            raise BrowserNotConnectedError(
                f"Browser helper '{helper_name}()' is unavailable: "
                "no browser is connected to this REPL session."
            )

        unavailable.__name__ = helper_name
        unavailable.__qualname__ = helper_name
        return unavailable

    for name in BROWSER_HELPER_NAMES:
        ns[name] = make_stub(name)


def worker_main() -> None:
    """Entrypoint for the isolated REPL worker subprocess."""
    global _OWN_JOB
    if sys.platform == "win32":
        # Self-owned Job Object catches grandchildren even when spawned via a venv launcher.
        _OWN_JOB = _create_job_for_pid(os.getpid())

    parent_pid = int(os.environ.pop("MBA_REPL_PARENT_PID", "0"))
    port = int(os.environ.pop("MBA_REPL_PORT"))
    token = os.environ.pop("MBA_REPL_TOKEN")
    workspace = Path(os.environ.pop("MBA_WORKSPACE", os.getcwd())).resolve()
    cdp_ws_url = os.environ.pop("MBA_CDP_WS", "") or None

    if parent_pid > 0:
        threading.Thread(target=_watch_parent, args=(parent_pid,), daemon=True).start()

    sock = socket.create_connection(("127.0.0.1", port), timeout=10.0)
    sock.settimeout(None)
    rfile = sock.makefile("rb")
    wfile = sock.makefile("wb")
    try:
        wfile.write(token.encode("ascii") + b"\n")
        wfile.flush()

        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True, write_through=True)  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8", line_buffering=True, write_through=True)  # type: ignore[attr-defined]

        cells_dir = workspace / "cells"
        cells_dir.mkdir(parents=True, exist_ok=True)

        # Append workspace after stdlib imports so -P prevented shadowing during startup.
        for candidate in (str(workspace), os.getcwd()):
            if candidate and candidate not in sys.path:
                sys.path.append(candidate)

        worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(worker_loop)

        images: list[dict[str, str]] = []
        add_image = _make_image_collector(images)

        def show_image(path: str | Path) -> bool:
            p = Path(path)
            if not p.is_absolute():
                p = workspace / p
            ext = p.suffix.lower().lstrip(".").replace("jpg", "jpeg") or "png"
            return add_image(p.read_bytes(), f"image/{ext}")

        def checkpoint(filename: str | Path, value: Any, partial: bool = True) -> str:
            from pydantic_core import to_jsonable_python

            normalized = to_jsonable_python(value, fallback=str)
            raw_path = Path(filename)
            target = raw_path if raw_path.is_absolute() else workspace / raw_path
            _write_atomic(target, json.dumps(normalized, ensure_ascii=False, indent=2))
            if partial:
                payload = {"file": str(filename), "value": normalized}
                _write_atomic(
                    workspace / "partial.json",
                    json.dumps(payload, ensure_ascii=False, indent=2),
                )
            return str(target)

        ns: dict[str, Any] = {
            "__name__": "__main__",
            "__mba_display": _display_value,
            "checkpoint": checkpoint,
            "show_image": show_image,
            "BrowserNotConnectedError": BrowserNotConnectedError,
        }
        _install_browser_helpers(ns, cdp_ws_url, workspace, worker_loop, add_image)

        def send(msg: dict[str, Any]) -> None:
            wfile.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
            wfile.flush()

        send({"type": "ready"})

        for raw_line in rfile:
            msg = json.loads(raw_line)
            n = int(msg["n"])
            op = msg["op"]
            code = msg["code"]
            out_path = cells_dir / f"{n:04d}.txt"
            images.clear()
            error: str | None = None
            error_type: str | None = None
            value: Any = None

            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND | getattr(os, "O_BINARY", 0)
            file_fd = os.open(out_path, flags, 0o644)
            sys.stdout.flush()
            sys.stderr.flush()
            saved_out = os.dup(1)
            saved_err = os.dup(2)
            os.dup2(file_fd, 1)
            os.dup2(file_fd, 2)
            os.close(file_fd)

            try:
                if op == "exec":
                    code_obj = _compile_exec(code, n)
                    _run_code_obj(code_obj, ns, worker_loop)
                elif op == "eval":
                    from pydantic_core import to_jsonable_python

                    code_obj = compile(
                        code,
                        f"<cell {n} eval>",
                        "eval",
                        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
                    )
                    raw_val = (
                        worker_loop.run_until_complete(eval(code_obj, ns))
                        if code_obj.co_flags & inspect.CO_COROUTINE
                        else eval(code_obj, ns)
                    )
                    value = to_jsonable_python(raw_val, fallback=str)
                else:
                    raise ValueError(f"Unsupported op: {op!r}")
            except (SystemExit, KeyboardInterrupt) as exc:
                error_type = type(exc).__name__
                error = f"{error_type} ignored; the REPL keeps running."
            except BaseException as exc:
                error_type = type(exc).__name__
                error = traceback.format_exc().strip()
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os.dup2(saved_out, 1)
                os.dup2(saved_err, 2)
                os.close(saved_out)
                os.close(saved_err)

            output, truncated = clip_output(_read_head(out_path), out_path)
            send({
                "type": "result",
                "n": n,
                "output": output,
                "error": error,
                "error_type": error_type,
                "value": value,
                "images": list(images),
                "output_file": str(out_path),
                "truncated": truncated,
            })
    finally:
        with contextlib.suppress(Exception):
            rfile.close()
        with contextlib.suppress(Exception):
            wfile.close()
        with contextlib.suppress(Exception):
            sock.close()


if __name__ == "__main__":
    if "--worker" in sys.argv[1:]:
        worker_main()
    else:
        raise SystemExit("Usage: python -P -m mini_browser_agent.repl --worker")
