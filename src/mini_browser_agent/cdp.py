"""Lightweight raw CDP driver and headless Chromium manager.

Connects directly to Chromium's DevTools WebSocket protocol via ``websockets``
(no Playwright, no browser-harness daemon) and exposes both async classes
(``HeadlessBrowser``, ``CDPClient``, ``CDPPage``) and the synchronous REPL
helper installer hook ``install_cdp_helpers`` used by ``repl.py``.

Design reference: browser-use v1.0.10 ``browser_use/browser/`` & worker helpers.
All code independently implemented.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import contextlib
import io
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from PIL import Image
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

from .repl import _create_job_for_pid, _kill_tree, _wait_proc_exit

# ── Constants ──────────────────────────────────────────────────────

DEFAULT_CDP_TIMEOUT_S = 30.0
BROWSER_STARTUP_TIMEOUT_S = 30.0
MAX_SCREENSHOT_SIDE = 2048
MAX_SCREENSHOT_BYTES = 5_000_000
WS_MAX_SIZE = 64 * 1024 * 1024  # Override websockets' 1 MiB default for large captures.

_BUTTON_MASK = {"left": 1, "right": 2, "middle": 4}
_NOISE_ROLES = frozenset({"InlineTextBox", "LineBreak"})
_CONTAINER_ROLES = frozenset({"generic", "none", "presentation"})
_STATE_PROPS = ("focused", "checked", "selected", "disabled", "expanded", "required")

# Mapping: key name -> (DOM key, physical code, windowsVirtualKeyCode, text)
_KEY_DEFINITIONS: dict[str, tuple[str, str, int, str]] = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Space": (" ", "Space", 32, " "),
    " ": (" ", "Space", 32, " "),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
}


class CDPError(RuntimeError):
    """Error returned by a CDP command or navigation failure."""

    def __init__(self, message: str, *, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class JSExecutionError(RuntimeError):
    """Raised when JavaScript evaluated via ``js()`` throws an exception."""


@dataclass(frozen=True)
class BrowserTab:
    """Metadata for a single Chromium page target."""

    target_id: str
    ws_url: str
    url: str = "about:blank"
    title: str = ""


# ── Browser binary discovery & lifecycle ───────────────────────────


def find_chromium_binary(explicit_path: str | Path | None = None) -> str:
    """Locate a local Chrome/Chromium executable across Windows, macOS, and Linux."""
    if explicit_path is not None:
        p = Path(explicit_path)
        if p.is_file():
            return str(p)
        raise FileNotFoundError(f"Configured browser binary not found: {explicit_path}")

    env_path = os.environ.get("CHROME_PATH") or os.environ.get("CHROMIUM_PATH")
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return str(p)
        raise FileNotFoundError(
            f"Browser binary from CHROME_PATH/CHROMIUM_PATH not found: {env_path}"
        )

    for candidate in (
        "chromium",
        "chromium-browser",
        "google-chrome",
        "google-chrome-stable",
        "chrome",
        "msedge",
    ):
        found = shutil.which(candidate)
        if found:
            return found

    platform_paths: list[str] = []
    if sys.platform == "win32":
        prog = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        prog86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", "")
        platform_paths = [
            str(Path(prog) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(prog86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(prog) / "Chromium" / "Application" / "chrome.exe"),
            str(Path(local_app) / "Chromium" / "Application" / "chrome.exe"),
            str(Path(prog) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(prog86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
        ]
    elif sys.platform == "darwin":
        platform_paths = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        platform_paths = [
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
        ]

    for path_str in platform_paths:
        if path_str and Path(path_str).is_file():
            return path_str

    raise FileNotFoundError(
        "No Chrome/Chromium binary found. Install Chromium/Chrome or set CHROME_PATH."
    )


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _tab_from_json(entry: dict[str, Any]) -> BrowserTab:
    return BrowserTab(
        target_id=str(entry.get("id", "")),
        ws_url=str(entry["webSocketDebuggerUrl"]),
        url=str(entry.get("url", "about:blank")),
        title=str(entry.get("title", "")),
    )


class HeadlessBrowser:
    """Manages a local headless Chromium process and its page targets."""

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        no_sandbox: bool | None = None,
        window_size: tuple[int, int] = (1280, 900),
        extra_args: list[str] | None = None,
        startup_timeout_s: float = BROWSER_STARTUP_TIMEOUT_S,
    ) -> None:
        self.binary_path = binary_path
        if no_sandbox is None:
            is_root = hasattr(os, "geteuid") and os.geteuid() == 0
            self.no_sandbox = os.environ.get("CHROME_NO_SANDBOX") == "1" or is_root
        else:
            self.no_sandbox = no_sandbox
        self.window_size = window_size
        self.extra_args = list(extra_args) if extra_args else []
        self.startup_timeout_s = startup_timeout_s

        self._proc: subprocess.Popen[bytes] | None = None
        self._job: int | None = None
        self._reaper: weakref.finalize | None = None
        self._port: int | None = None
        self._user_data_dir: Path | None = None
        self._default_tab: BrowserTab | None = None

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("HeadlessBrowser has not been started.")
        return self._port

    @property
    def default_tab(self) -> BrowserTab:
        if self._default_tab is None:
            raise RuntimeError("HeadlessBrowser has not been started.")
        return self._default_tab

    @property
    def ws_url(self) -> str:
        return self.default_tab.ws_url

    @property
    def user_data_dir(self) -> Path | None:
        return self._user_data_dir

    async def __aenter__(self) -> HeadlessBrowser:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def start(self) -> BrowserTab:
        """Start headless Chromium and wait for its first page CDP WebSocket URL."""
        await self.close()

        binary = find_chromium_binary(self.binary_path)
        port = _pick_free_port()
        user_data_dir = Path(tempfile.mkdtemp(prefix="mba-chromium-"))
        self._port = port
        self._user_data_dir = user_data_dir

        width, height = self.window_size
        args = [
            binary,
            "--headless=new",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            f"--window-size={width},{height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-extensions",
            "--disable-popup-blocking",
            "--disable-gpu",
            "--disable-dev-shm-usage",
        ]
        if self.no_sandbox:
            args.append("--no-sandbox")
        args.extend(self.extra_args)
        args.append("about:blank")

        spawn_kwargs: dict[str, Any] = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if sys.platform == "win32"
            else {"start_new_session": True}
        )

        try:
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **spawn_kwargs,
            )
            self._job = _create_job_for_pid(self._proc.pid)
            self._reaper = weakref.finalize(self, _kill_tree, self._proc.pid, self._job)
            self._reaper.atexit = False

            deadline = time.monotonic() + self.startup_timeout_s
            async with httpx.AsyncClient(trust_env=False, timeout=2.0) as client:
                while time.monotonic() < deadline:
                    if self._proc.poll() is not None:
                        raise RuntimeError(
                            f"Chromium exited prematurely with code {self._proc.returncode}."
                        )
                    try:
                        resp = await client.get(f"http://127.0.0.1:{port}/json/list")
                        if resp.status_code == 200:
                            entries = resp.json()
                            pages = [
                                item
                                for item in entries
                                if item.get("type") == "page" and item.get("webSocketDebuggerUrl")
                            ]
                            if pages:
                                self._default_tab = _tab_from_json(pages[0])
                                return self._default_tab
                            self._default_tab = await self.new_tab("about:blank")
                            return self._default_tab
                    except (httpx.HTTPError, ValueError):
                        pass
                    await asyncio.sleep(0.1)

            raise TimeoutError(
                f"Timed out waiting for Chromium CDP endpoint on 127.0.0.1:{port} "
                f"after {self.startup_timeout_s:g}s."
            )
        except BaseException:
            await self.close()
            raise

    async def list_tabs(self) -> list[BrowserTab]:
        """List open page targets with CDP WebSocket URLs."""
        async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
            resp = await client.get(f"http://127.0.0.1:{self.port}/json/list")
            resp.raise_for_status()
            return [
                _tab_from_json(item)
                for item in resp.json()
                if item.get("type") == "page" and item.get("webSocketDebuggerUrl")
            ]

    async def new_tab(self, url: str = "about:blank") -> BrowserTab:
        """Open a new browser tab and return its target metadata."""
        encoded = urllib.parse.quote(url, safe=":/?=&")
        endpoint = f"http://127.0.0.1:{self.port}/json/new?{encoded}"
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as client:
            resp = await client.put(endpoint)
            if resp.status_code == 405:
                resp = await client.get(endpoint)
            resp.raise_for_status()
            return _tab_from_json(resp.json())

    async def close_tab(self, target_id: str) -> None:
        """Close a specific tab by target ID. Errors for already-closed tabs are ignored."""
        if not target_id or self._port is None:
            return
        with contextlib.suppress(httpx.HTTPError):
            async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                await client.get(f"http://127.0.0.1:{self._port}/json/close/{target_id}")

    async def close(self) -> None:
        """Stop Chromium, terminate its process tree, and clean up temp profile dir."""
        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        reaper, self._reaper = self._reaper, None
        user_data_dir, self._user_data_dir = self._user_data_dir, None
        self._port = None
        self._default_tab = None

        if reaper is not None:
            reaper.detach()

        if proc is not None:
            _kill_tree(proc.pid, job)
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(_wait_proc_exit(proc), timeout=5.0)

        if user_data_dir is not None and user_data_dir.exists():
            shutil.rmtree(user_data_dir, ignore_errors=True)
            if user_data_dir.exists():
                await asyncio.sleep(0.1)
                shutil.rmtree(user_data_dir, ignore_errors=True)


# ── Raw CDP WebSocket client ───────────────────────────────────────


class CDPClient:
    """Async Chrome DevTools Protocol client with id/future request pairing."""

    def __init__(self, ws_url: str, *, default_timeout_s: float = DEFAULT_CDP_TIMEOUT_S) -> None:
        self.ws_url = ws_url
        self.default_timeout_s = default_timeout_s
        self._ws: ClientConnection | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._next_id = 0
        self._pending: dict[int, tuple[asyncio.Future[dict[str, Any]], str]] = {}
        self._listeners: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._closed_reason: str | None = None

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._closed_reason is None

    def on(self, event_name: str, callback: Callable[[dict[str, Any]], Any]) -> None:
        """Subscribe a callback to a CDP event name."""
        self._listeners.setdefault(event_name, []).append(callback)

    async def __aenter__(self) -> CDPClient:
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def connect(self) -> None:
        """Open the WebSocket connection and start the background reader task."""
        await self.close()
        self._closed_reason = None
        self._ws = await ws_connect(self.ws_url, max_size=WS_MAX_SIZE, ping_interval=None)
        self._recv_task = asyncio.create_task(self._recv_loop())

    def _fail_pending(self, exc: BaseException) -> None:
        while self._pending:
            _, (future, _) = self._pending.popitem()
            if not future.done():
                future.set_exception(exc)

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw_message in self._ws:
                msg = json.loads(raw_message)
                msg_id = msg.get("id")
                if isinstance(msg_id, int):
                    entry = self._pending.pop(msg_id, None)
                    if entry is None:
                        continue
                    future, method = entry
                    if future.done():
                        continue
                    if "error" in msg:
                        err = msg["error"] or {}
                        err_text = err.get("message", "Unknown CDP error")
                        future.set_exception(
                            CDPError(
                                f"{method}: {err_text}",
                                code=err.get("code"),
                                data=err.get("data"),
                            )
                        )
                    else:
                        future.set_result(msg.get("result") or {})
                    continue

                method = msg.get("method")
                if isinstance(method, str):
                    params = msg.get("params") or {}
                    for cb in self._listeners.get(method, ()):
                        with contextlib.suppress(Exception):
                            cb(params)
        except asyncio.CancelledError:
            raise
        except (ConnectionClosed, OSError, ValueError) as exc:
            self._closed_reason = str(exc) or "CDP WebSocket closed"
        finally:
            if self._closed_reason is None:
                self._closed_reason = "CDP WebSocket disconnected"
            self._fail_pending(ConnectionError(f"CDP WebSocket disconnected: {self._closed_reason}"))

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a CDP command and wait for its paired response."""
        if not self.is_connected or self._ws is None:
            raise ConnectionError(
                f"CDP client is not connected ({self._closed_reason or 'call connect() first'})."
            )

        self._next_id += 1
        req_id = self._next_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params
        if session_id is not None:
            payload["sessionId"] = session_id

        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = (future, method)
        eff_timeout = self.default_timeout_s if timeout is None else timeout
        try:
            await self._ws.send(json.dumps(payload))
            return await asyncio.wait_for(future, timeout=eff_timeout)
        except ConnectionClosed as exc:
            self._closed_reason = str(exc) or "CDP WebSocket closed"
            raise ConnectionError(f"CDP WebSocket disconnected: {self._closed_reason}") from exc
        finally:
            self._pending.pop(req_id, None)

    async def close(self) -> None:
        """Close the WebSocket and cancel the reader task. Idempotent."""
        recv_task, self._recv_task = self._recv_task, None
        ws, self._ws = self._ws, None
        if self._closed_reason is None:
            self._closed_reason = "closed by caller"

        if recv_task is not None:
            recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recv_task

        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

        self._fail_pending(ConnectionError("CDP client closed"))


# ── Screenshot & AX tree utilities ─────────────────────────────────


def process_screenshot_bytes(
    raw_bytes: bytes,
    *,
    max_side: int = MAX_SCREENSHOT_SIDE,
) -> tuple[bytes, str, str]:
    """Validate screenshot bytes via Pillow and downsample oversized captures.

    Returns ``(image_bytes, file_extension, media_type)``.
    """
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()
        if max(img.size) > max_side or len(raw_bytes) > MAX_SCREENSHOT_BYTES:
            rgba = img.convert("RGBA")
            rgba.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            flat = Image.new("RGB", rgba.size, "white")
            flat.paste(rgba, mask=rgba)
            buf = io.BytesIO()
            flat.save(buf, format="JPEG", quality=85)
            return buf.getvalue(), ".jpg", "image/jpeg"

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), ".png", "image/png"


def _ax_value(field: Any) -> Any:
    if isinstance(field, dict):
        return field.get("value")
    return field


def _format_ax_tree(nodes: list[dict[str, Any]], *, max_nodes: int = 500) -> str:
    """Format ``Accessibility.getFullAXTree`` output into compact readable text."""
    if not nodes:
        return "(empty accessibility tree)"

    node_map: dict[str, dict[str, Any]] = {}
    referenced_children: set[str] = set()
    for node in nodes:
        node_id = str(node.get("nodeId", ""))
        if node_id:
            node_map[node_id] = node
        for child_id in node.get("childIds") or ():
            referenced_children.add(str(child_id))

    roots = [
        node
        for node in nodes
        if str(node.get("nodeId", "")) not in referenced_children
    ]
    if not roots:
        roots = [nodes[0]]

    lines: list[str] = []
    truncated = False
    visited: set[str] = set()

    def walk(node: dict[str, Any], depth: int) -> None:
        nonlocal truncated
        if truncated:
            return
        node_id = str(node.get("nodeId", ""))
        if node_id:
            if node_id in visited:
                return
            visited.add(node_id)

        role = str(_ax_value(node.get("role")) or "")
        name = str(_ax_value(node.get("name")) or "").strip()
        value = _ax_value(node.get("value"))
        value_str = "" if value is None else str(value).strip()

        ignored = bool(node.get("ignored"))
        skip_self = (
            ignored
            or role in _NOISE_ROLES
            or (role in _CONTAINER_ROLES and not name and not value_str)
        )

        next_depth = depth
        if not skip_self:
            if len(lines) >= max_nodes:
                truncated = True
                return

            parts = [f"{'  ' * depth}[{role or 'node'}]"]
            if name:
                parts.append(f'"{name}"')
            if value_str:
                parts.append(f"value={value_str!r}")

            flags: list[str] = []
            for prop in node.get("properties") or ():
                prop_name = prop.get("name")
                prop_val = _ax_value(prop.get("value"))
                if prop_name in _STATE_PROPS and prop_val is True:
                    flags.append(prop_name)
                elif prop_name == "checked" and prop_val == "mixed":
                    flags.append("checked=mixed")
            if flags:
                parts.append(f"({', '.join(flags)})")

            lines.append(" ".join(parts))
            next_depth = depth + 1

        for child_id in node.get("childIds") or ():
            child = node_map.get(str(child_id))
            if child is not None:
                walk(child, next_depth)
                if truncated:
                    return

    for root in roots:
        walk(root, 0)
        if truncated:
            break

    if truncated:
        lines.append(f"... [truncated after {max_nodes} nodes]")
    return "\n".join(lines) if lines else "(no accessible nodes)"


def _parse_js_result(result_obj: dict[str, Any]) -> Any:
    if result_obj.get("subtype") == "error":
        raise JSExecutionError(
            str(result_obj.get("description") or result_obj.get("value") or "JavaScript error")
        )
    if "value" in result_obj:
        return result_obj["value"]
    if result_obj.get("type") == "undefined":
        return None
    if "unserializableValue" in result_obj:
        special = result_obj["unserializableValue"]
        if special == "NaN":
            return float("nan")
        if special == "Infinity":
            return float("inf")
        if special == "-Infinity":
            return float("-inf")
        if special == "-0":
            return 0
        return special
    return result_obj.get("description")


# ── High-level page helpers ────────────────────────────────────────


class CDPPage:
    """High-level page automation helpers built directly on top of ``CDPClient``."""

    def __init__(
        self,
        ws_url_or_client: str | CDPClient,
        *,
        workspace: Path | str | None = None,
        add_image: Callable[[bytes, str], Any] | None = None,
    ) -> None:
        if isinstance(ws_url_or_client, CDPClient):
            self._ws_url: str | None = ws_url_or_client.ws_url
            self._client: CDPClient | None = ws_url_or_client
            self._owns_client = False
        else:
            self._ws_url = ws_url_or_client
            self._client = None
            self._owns_client = True

        self.workspace = Path(workspace).resolve() if workspace is not None else None
        self.add_image = add_image
        self._enabled = False

    async def __aenter__(self) -> CDPPage:
        await self._ensure_client()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def _ensure_client(self) -> CDPClient:
        if self._client is not None and self._client.is_connected:
            if not self._enabled:
                await self._enable_domains(self._client)
            return self._client

        if self._client is not None and not self._owns_client:
            raise ConnectionError("Borrowed CDPClient is disconnected.")

        if self._client is not None:
            await self._client.close()
            self._client = None
            self._enabled = False

        assert self._ws_url is not None
        client = CDPClient(self._ws_url)
        await client.connect()
        self._client = client
        await self._enable_domains(client)
        return client

    async def _enable_domains(self, client: CDPClient) -> None:
        await client.send("Page.enable")
        await client.send("Runtime.enable")
        self._enabled = True

    async def close(self) -> None:
        client, self._client = self._client, None
        self._enabled = False
        if client is not None and self._owns_client:
            await client.close()

    async def cdp(self, method: str, **params: Any) -> dict[str, Any]:
        """Send a raw CDP command to the current page target."""
        timeout = float(params.pop("_timeout", DEFAULT_CDP_TIMEOUT_S))
        client = await self._ensure_client()
        return await client.send(method, params or None, timeout=timeout)

    async def goto(
        self,
        url: str,
        *,
        timeout: float = DEFAULT_CDP_TIMEOUT_S,
        wait_until: Literal["interactive", "complete"] = "complete",
    ) -> dict[str, Any]:
        """Navigate to ``url`` and poll ``document.readyState`` until loaded."""
        deadline = time.monotonic() + timeout
        res = await self.cdp("Page.navigate", url=url, _timeout=timeout)
        error_text = res.get("errorText")
        if error_text:
            raise CDPError(f"Navigation failed ({error_text}): {url}")

        accepted = ("interactive", "complete") if wait_until == "interactive" else ("complete",)
        while time.monotonic() < deadline:
            remaining = max(0.5, deadline - time.monotonic())
            try:
                state = await self.js("document.readyState", timeout=min(5.0, remaining))
                if state in accepted:
                    break
            except (CDPError, JSExecutionError):
                # Execution context may be momentarily destroyed during navigation swap.
                pass
            await asyncio.sleep(0.05)
        else:
            raise TimeoutError(f"Timed out waiting for readyState {accepted!r} on {url}")

        return await self.page_info()

    async def js(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        timeout: float = DEFAULT_CDP_TIMEOUT_S,
    ) -> Any:
        """Evaluate JavaScript in the page context and return its value."""
        resp = await self.cdp(
            "Runtime.evaluate",
            expression=expression,
            returnByValue=True,
            awaitPromise=await_promise,
            _timeout=timeout,
        )
        if "exceptionDetails" in resp:
            details = resp["exceptionDetails"] or {}
            exc_obj = details.get("exception") or {}
            message = (
                exc_obj.get("description")
                or details.get("text")
                or "JavaScript execution error"
            )
            raise JSExecutionError(str(message))
        return _parse_js_result(resp.get("result") or {})

    async def page_info(self) -> dict[str, Any]:
        """Return URL, title, readyState, viewport dimensions, and scroll offsets."""
        expr = """(() => ({
            url: location.href,
            title: document.title,
            ready_state: document.readyState,
            viewport: {width: window.innerWidth, height: window.innerHeight},
            scroll: {
                x: Math.round(window.scrollX),
                y: Math.round(window.scrollY),
                width: document.documentElement ? document.documentElement.scrollWidth : 0,
                height: document.documentElement ? document.documentElement.scrollHeight : 0,
            },
        }))()"""
        return dict(await self.js(expr))

    async def ax_tree(self, *, max_nodes: int = 500) -> str:
        """Fetch and format the page's full accessibility tree as compact text."""
        resp = await self.cdp("Accessibility.getFullAXTree")
        nodes = resp.get("nodes") or []
        return _format_ax_tree(nodes, max_nodes=max_nodes)

    async def click(
        self,
        x: float,
        y: float,
        *,
        button: Literal["left", "middle", "right"] = "left",
        click_count: int = 1,
    ) -> dict[str, Any]:
        """Dispatch mouse move, press, and release events at viewport coordinates."""
        buttons = _BUTTON_MASK.get(button, 1)
        await self.cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        for i in range(1, max(1, click_count) + 1):
            await self.cdp(
                "Input.dispatchMouseEvent",
                type="mousePressed",
                x=x,
                y=y,
                button=button,
                buttons=buttons,
                clickCount=i,
            )
            await self.cdp(
                "Input.dispatchMouseEvent",
                type="mouseReleased",
                x=x,
                y=y,
                button=button,
                buttons=0,
                clickCount=i,
            )
        return {"x": x, "y": y, "button": button, "click_count": max(1, click_count)}

    async def type_text(self, text: str) -> dict[str, Any]:
        """Insert text into the currently focused element."""
        value = str(text)
        await self.cdp("Input.insertText", text=value)
        return {"length": len(value)}

    async def press_key(self, key: str, *, modifiers: int = 0) -> dict[str, Any]:
        """Dispatch a keyDown + keyUp pair for a named key or single character."""
        if key in _KEY_DEFINITIONS:
            dom_key, code, vk_code, text = _KEY_DEFINITIONS[key]
        elif len(key) == 1:
            dom_key = key
            code = f"Key{key.upper()}" if key.isalpha() else ""
            vk_code = ord(key.upper()) if key.isascii() else 0
            text = key if key.isprintable() and not (modifiers & 6) else ""
        else:
            dom_key, code, vk_code, text = key, key, 0, ""

        down_params: dict[str, Any] = {
            "type": "keyDown",
            "key": dom_key,
            "modifiers": modifiers,
        }
        if code:
            down_params["code"] = code
        if vk_code:
            down_params["windowsVirtualKeyCode"] = vk_code
        if text:
            down_params["text"] = text
            down_params["unmodifiedText"] = text

        up_params: dict[str, Any] = {
            "type": "keyUp",
            "key": dom_key,
            "modifiers": modifiers,
        }
        if code:
            up_params["code"] = code
        if vk_code:
            up_params["windowsVirtualKeyCode"] = vk_code

        await self.cdp("Input.dispatchKeyEvent", **down_params)
        await self.cdp("Input.dispatchKeyEvent", **up_params)
        return {"key": dom_key, "modifiers": modifiers}

    async def screenshot(
        self,
        *,
        full_page: bool = False,
        max_side: int = MAX_SCREENSHOT_SIDE,
    ) -> str:
        """Capture a screenshot, validate/downsample it, save to disk, and register image."""
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            metrics = await self.cdp("Page.getLayoutMetrics")
            size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
            width = max(1, math.ceil(float(size.get("width", 1280))))
            height = max(1, math.ceil(float(size.get("height", 900))))
            params["captureBeyondViewport"] = True
            params["clip"] = {"x": 0, "y": 0, "width": width, "height": height, "scale": 1}

        resp = await self.cdp("Page.captureScreenshot", **params)
        raw_bytes = base64.b64decode(resp["data"])
        img_bytes, ext, media_type = process_screenshot_bytes(raw_bytes, max_side=max_side)

        shots_dir = (self.workspace or Path.cwd()) / "screenshots"
        shots_dir.mkdir(parents=True, exist_ok=True)
        existing = [int(p.stem) for p in shots_dir.iterdir() if p.is_file() and p.stem.isdigit()]
        next_idx = max(existing, default=-1) + 1
        out_path = shots_dir / f"{next_idx:04d}{ext}"
        out_path.write_bytes(img_bytes)

        if self.add_image is not None:
            self.add_image(img_bytes, media_type)

        return str(out_path)


# ── Synchronous REPL worker installer hook ─────────────────────────


def install_cdp_helpers(
    ns: dict[str, Any],
    cdp_ws_url: str,
    workspace: Path,
    loop: asyncio.AbstractEventLoop,
    add_image: Callable[[bytes, str], Any],
) -> None:
    """Install synchronous browser helper functions into a REPL worker namespace."""
    page = CDPPage(cdp_ws_url, workspace=workspace, add_image=add_image)

    def _cleanup() -> None:
        with contextlib.suppress(Exception):
            if not loop.is_closed():
                loop.run_until_complete(page.close())

    atexit.register(_cleanup)

    def goto(
        url: str,
        *,
        timeout: float = DEFAULT_CDP_TIMEOUT_S,
        wait_until: Literal["interactive", "complete"] = "complete",
    ) -> dict[str, Any]:
        return loop.run_until_complete(page.goto(url, timeout=timeout, wait_until=wait_until))

    def js(
        expression: str,
        *,
        await_promise: bool = True,
        timeout: float = DEFAULT_CDP_TIMEOUT_S,
    ) -> Any:
        return loop.run_until_complete(
            page.js(expression, await_promise=await_promise, timeout=timeout)
        )

    def page_info() -> dict[str, Any]:
        return loop.run_until_complete(page.page_info())

    def ax_tree(*, max_nodes: int = 500) -> str:
        return loop.run_until_complete(page.ax_tree(max_nodes=max_nodes))

    def click(
        x: float,
        y: float,
        *,
        button: Literal["left", "middle", "right"] = "left",
        click_count: int = 1,
    ) -> dict[str, Any]:
        return loop.run_until_complete(page.click(x, y, button=button, click_count=click_count))

    def type_text(text: str) -> dict[str, Any]:
        return loop.run_until_complete(page.type_text(text))

    def press_key(key: str, *, modifiers: int = 0) -> dict[str, Any]:
        return loop.run_until_complete(page.press_key(key, modifiers=modifiers))

    def screenshot(*, full_page: bool = False, max_side: int = MAX_SCREENSHOT_SIDE) -> str:
        return loop.run_until_complete(page.screenshot(full_page=full_page, max_side=max_side))

    def cdp(method: str, **params: Any) -> dict[str, Any]:
        return loop.run_until_complete(page.cdp(method, **params))

    ns.update({
        "goto": goto,
        "js": js,
        "page_info": page_info,
        "ax_tree": ax_tree,
        "click": click,
        "type_text": type_text,
        "press_key": press_key,
        "screenshot": screenshot,
        "cdp": cdp,
        "CDPError": CDPError,
        "JSExecutionError": JSExecutionError,
    })
