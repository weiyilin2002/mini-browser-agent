"""Regression tests for the M1 persistent REPL engine.

Covers all mechanisms in PROJECT.md §5.3 and TASK_TRACKER.md M1-1..M1-8:
- Persistent state, top-level await, REPL expression display, and -P isolation
- Loopback TCP + HMAC token authentication (no pass_fds / socketpair)
- Allowlisted worker environment stripping credentials
- Cell timeout kill-and-restart recovery (variables lost, files & partial output survive)
- Grandchild subprocess termination (Windows Job Object / POSIX killpg)
- External cancellation cleanup
- Subprocess stdout/stderr capture, 12k truncation, continuous cell numbering
- Atomic checkpoint writing and partial.json fallback
- Browser helper stubs failing clearly without a connected browser
- Parent-death watchdog exiting orphan worker
- show_image validation, 2048px downsampling, and 4-image-per-cell cap
"""

from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from PIL import Image

import mini_browser_agent
from mini_browser_agent.repl import (
    BROWSER_HELPER_NAMES,
    MAX_IMAGE_SIDE,
    MAX_IMAGES_PER_CELL,
    MAX_OUTPUT_CHARS,
    Repl,
)

PACKAGE_DIR = Path(mini_browser_agent.__file__).parent


def _is_pid_alive(pid: int) -> bool:
    """Check whether ``pid`` is still running without killing it on Windows."""
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT (0x102) => process has not exited yet.
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.asyncio
async def test_state_persists_across_cells_and_last_expr_displays(tmp_path: Path) -> None:
    """Variables, functions, top-level await, eval, and -P shadowing guard all work."""
    # Place a fake stdlib-shadowing json.py and a legitimate helper module in workspace.
    (tmp_path / "json.py").write_text("raise RuntimeError('shadowed stdlib json!')\n", encoding="utf-8")
    (tmp_path / "my_helper.py").write_text("def double(v):\n    return v * 2\n", encoding="utf-8")

    async with Repl(tmp_path) as repl:
        r1 = await repl.call("x = 20\nx + 1", timeout=15)
        assert r1.n == 1
        assert r1.error is None
        assert r1.output.strip() == "21"
        assert r1["output"].strip() == "21"
        assert r1.to_tool_text() == "21"

        r2 = await repl.call(
            "import asyncio, my_helper\n"
            "await asyncio.sleep(0)\n"
            "y = my_helper.double(x)\n"
            "y",
            timeout=15,
        )
        assert r2.n == 2
        assert r2.error is None
        assert r2.output.strip() == "40"

        r3 = await repl.call("{'sum': x + y}", timeout=15, op="eval")
        assert r3.n == 3
        assert r3.error is None
        assert r3.value == {"sum": 60}


@pytest.mark.asyncio
async def test_loopback_token_auth_and_no_pass_fds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No POSIX-only fd passing exists, and unauthorized loopback clients are rejected."""
    for path in PACKAGE_DIR.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {
            node.attr
            if isinstance(node, ast.Attribute)
            else node.arg
            if isinstance(node, ast.keyword)
            else getattr(node, "id", None)
            for node in ast.walk(tree)
        }
        assert not ({"pass_fds", "socketpair"} & names), f"Forbidden POSIX IPC API in {path}"

    real_start_server = asyncio.start_server
    auth_probe_results: list[bytes] = []

    async def spy_start_server(client_cb, host=None, port=None, **kwargs):
        server = await real_start_server(client_cb, host, port, **kwargs)
        bound_port = server.sockets[0].getsockname()[1]
        # Connect an unauthorized client asynchronously so the event loop handles on_connect.
        reader, writer = await asyncio.open_connection("127.0.0.1", bound_port)
        writer.write(b"invalid-token-attempt\n")
        await writer.drain()
        auth_probe_results.append(await asyncio.wait_for(reader.read(), timeout=2.0))
        writer.close()
        await writer.wait_closed()
        return server

    monkeypatch.setattr(asyncio, "start_server", spy_start_server)

    async with Repl(tmp_path) as repl:
        res = await repl.call("print('auth-ok')", timeout=15)
        assert res.error is None
        assert res.output.strip() == "auth-ok"

    assert auth_probe_results == [b""]


@pytest.mark.asyncio
async def test_worker_env_strips_credentials(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API keys, tokens, passwords, and bootstrap transport secrets never stay in os.environ."""
    monkeypatch.setenv("LLM_API_KEY", "secret-llm-key-value")
    monkeypatch.setenv("OPENAI_API_KEY", "secret-openai-key-value")
    monkeypatch.setenv("GITHUB_TOKEN", "secret-github-token-value")
    monkeypatch.setenv("DB_PASSWORD", "secret-db-password-value")

    async with Repl(tmp_path, env={"CUSTOM_TOKEN": "should-be-dropped", "SAFE_FLAG": "yes"}) as repl:
        res = await repl.call(
            "import json, os\nprint(json.dumps(dict(os.environ)))",
            timeout=15,
        )
        assert res.error is None
        env_map = json.loads(res.output)

    for forbidden in (
        "LLM_API_KEY",
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "DB_PASSWORD",
        "CUSTOM_TOKEN",
        "MBA_REPL_TOKEN",
        "MBA_REPL_PORT",
        "MBA_REPL_PARENT_PID",
    ):
        assert forbidden not in env_map
    assert "secret-" not in res.output
    assert "PATH" in env_map
    assert env_map["SAFE_FLAG"] == "yes"


@pytest.mark.asyncio
async def test_timeout_recovery_loses_variables_but_keeps_files(tmp_path: Path) -> None:
    """Timed-out cell is killed, partial output survives, variables reset, files stay."""
    async with Repl(tmp_path) as repl:
        r1 = await repl.call(
            "import time\n"
            "x = 99\n"
            "open('survived.txt', 'w', encoding='utf-8').write('hello-disk')\n"
            "print('before_hang')\n"
            "time.sleep(30)\n",
            timeout=0.8,
        )
        assert r1.n == 1
        assert r1.timed_out is True
        assert r1.restarted is True
        assert r1.error_type == "CellTimeout"
        assert r1.error is not None
        assert (
            "Cell timed out after 0.8s. The REPL was restarted: "
            "Python variables are lost; files and browser state survive."
        ) in r1.error
        assert "before_hang" in r1.output
        assert "before_hang" in Path(r1.output_file).read_text(encoding="utf-8")

        r2 = await repl.call(
            "import pathlib\n"
            "try:\n"
            "    _ = x\n"
            "    var_status = 'still-there'\n"
            "except NameError:\n"
            "    var_status = 'lost'\n"
            "print(var_status, pathlib.Path('survived.txt').read_text(encoding='utf-8'))\n",
            timeout=15,
        )
        assert r2.n == 2
        assert r2.error is None
        assert r2.timed_out is False
        assert r2.output.strip() == "lost hello-disk"


@pytest.mark.asyncio
async def test_timeout_kills_grandchild_subprocesses(tmp_path: Path) -> None:
    """Killing a timed-out cell terminates grandchild subprocesses spawned inside it."""
    marker = tmp_path / "grandchild-survived.txt"
    code = (
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', "
        f"\"import time; time.sleep(2.0); open({str(marker)!r}, 'w').close()\"])\n"
        "time.sleep(30)\n"
    )
    async with Repl(tmp_path) as repl:
        res = await repl.call(code, timeout=0.8)
        assert res.timed_out is True

    await asyncio.sleep(2.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_cancelled_call_kills_running_cell(tmp_path: Path) -> None:
    """Cancelling repl.call() externally kills the running worker immediately."""
    marker = tmp_path / "cancelled-cell-finished.txt"
    async with Repl(tmp_path) as repl:
        await repl.call("pass", timeout=15)
        code = (
            "import time\n"
            "time.sleep(1.5)\n"
            f"open({str(marker)!r}, 'w').close()\n"
        )
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(repl.call(code, timeout=30), timeout=0.5)

        await asyncio.sleep(2.0)
        assert not marker.exists()

        fresh = await repl.call("print('fresh-worker')", timeout=15)
        assert fresh.error is None
        assert fresh.output.strip() == "fresh-worker"


@pytest.mark.asyncio
async def test_output_capture_subprocesses_truncation_and_continuous_numbering(
    tmp_path: Path,
) -> None:
    """Worker/subprocess stdout & stderr are captured, truncated at 12k, and numbered continuously."""
    async with Repl(tmp_path) as repl:
        r1 = await repl.call(
            "import subprocess, sys\n"
            "print('worker-out')\n"
            "print('worker-err', file=sys.stderr)\n"
            "subprocess.run([sys.executable, '-c', "
            "\"import sys; print('child-out'); print('child-err', file=sys.stderr)\"], check=True)\n",
            timeout=15,
        )
        assert r1.n == 1
        assert r1.error is None
        assert Path(r1.output_file).name == "0001.txt"
        for line in ("worker-out", "worker-err", "child-out", "child-err"):
            assert line in r1.output

        r2 = await repl.call("print('A' * 20_000)", timeout=15)
        assert r2.n == 2
        assert r2.truncated is True
        assert len(r2.output) < MAX_OUTPUT_CHARS + 200
        assert "[Truncated." in r2.output
        assert len(Path(r2.output_file).read_text(encoding="utf-8")) >= 20_000

    # A new Repl instance on the same workspace must continue numbering at 3.
    async with Repl(tmp_path) as repl2:
        r3 = await repl2.call("print('continued')", timeout=15)
        assert r3.n == 3
        assert Path(r3.output_file).name == "0003.txt"
        assert r3.output.strip() == "continued"


@pytest.mark.asyncio
async def test_checkpoint_atomic_and_partial_json(tmp_path: Path) -> None:
    """checkpoint() writes JSON atomically, updates partial.json, and survives timeouts."""
    async with Repl(tmp_path) as repl:
        r1 = await repl.call(
            "checkpoint('sub/progress.json', {'done': [1, 2], 'count': 2})\n"
            "checkpoint('scratch.json', {'tmp': 1}, partial=False)\n",
            timeout=15,
        )
        assert r1.error is None

        progress_file = tmp_path / "sub" / "progress.json"
        scratch_file = tmp_path / "scratch.json"
        assert json.loads(progress_file.read_text(encoding="utf-8")) == {"done": [1, 2], "count": 2}
        assert json.loads(scratch_file.read_text(encoding="utf-8")) == {"tmp": 1}
        assert not list(tmp_path.rglob("*.tmp"))

        expected_partial = {"file": "sub/progress.json", "value": {"done": [1, 2], "count": 2}}
        assert repl.read_partial() == expected_partial

        # Verify partial.json survives a killed cell timeout.
        r2 = await repl.call("import time\ntime.sleep(30)", timeout=0.8)
        assert r2.timed_out is True
        assert repl.read_partial() == expected_partial


@pytest.mark.asyncio
async def test_browser_helpers_fail_clearly_without_browser(tmp_path: Path) -> None:
    """All 9 pre-imported browser helpers raise BrowserNotConnectedError without a browser."""
    async with Repl(tmp_path, cdp_ws_url=None) as repl:
        for name in BROWSER_HELPER_NAMES:
            res = await repl.call(f"{name}()", timeout=15)
            assert res.error is not None, f"{name}() should have failed without browser"
            assert res.error_type == "BrowserNotConnectedError"
            assert "no browser is connected" in res.error

        # REPL must stay healthy after helper errors.
        alive = await repl.call("1 + 1", timeout=15)
        assert alive.error is None
        assert alive.output.strip() == "2"


@pytest.mark.asyncio
async def test_worker_exits_when_parent_dies_abruptly(tmp_path: Path) -> None:
    """Worker exits automatically if its parent process crashes without calling close()."""
    pid_file = tmp_path / "worker_pid.txt"
    parent_script = textwrap.dedent(
        f"""\
        import asyncio, os
        from pathlib import Path
        from mini_browser_agent.repl import Repl

        async def main():
            repl = Repl(Path({tmp_path.as_posix()!r}))
            res = await repl.call(
                "import os; open({pid_file.as_posix()!r}, 'w').write(str(os.getpid()))",
                timeout=15,
            )
            assert res.error is None, res.error
            os._exit(9)

        asyncio.run(main())
        """
    )

    parent = subprocess.Popen(
        [sys.executable, "-c", parent_script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    _, stderr = parent.communicate(timeout=20)
    assert parent.returncode == 9, f"Unexpected parent exit: {stderr.decode(errors='replace')}"
    assert pid_file.exists()

    worker_pid = int(pid_file.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _is_pid_alive(worker_pid):
            break
        await asyncio.sleep(0.1)
    assert not _is_pid_alive(worker_pid), f"Orphan worker {worker_pid} still alive after parent exit"


@pytest.mark.asyncio
async def test_show_image_downsamples_and_caps_at_four(tmp_path: Path) -> None:
    """show_image() downsamples oversized images to 2048px JPEG and caps at 4 per cell."""
    wide_path = tmp_path / "wide.png"
    Image.new("RGB", (3000, 1200), color=(30, 144, 255)).save(wide_path, format="PNG")

    async with Repl(tmp_path) as repl:
        res = await repl.call(
            "results = [show_image('wide.png') for _ in range(5)]\nprint(results)",
            timeout=15,
        )
        assert res.error is None
        assert len(res.images) == MAX_IMAGES_PER_CELL
        assert "image dropped" in res.output
        assert "[True, True, True, True, False]" in res.output

        first = res.images[0]
        assert first["media_type"] == "image/jpeg"
        decoded = Image.open(io.BytesIO(base64.b64decode(first["data"])))
        assert decoded.format == "JPEG"
        assert max(decoded.size) == MAX_IMAGE_SIDE
