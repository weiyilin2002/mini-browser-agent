"""Integration tests for the M2 raw CDP driver and headless browser manager.

All tests use local ``data:`` URL pages and a real local headless Chrome/Chromium
instance — zero external internet access and zero paid API calls.
"""

from __future__ import annotations

import asyncio
import base64
import io
import urllib.parse
from pathlib import Path

import pytest
import pytest_asyncio
from PIL import Image

from mini_browser_agent.cdp import (
    MAX_SCREENSHOT_SIDE,
    BrowserTab,
    CDPClient,
    CDPError,
    CDPPage,
    HeadlessBrowser,
    JSExecutionError,
)
from mini_browser_agent.repl import Repl

pytestmark = pytest.mark.asyncio(loop_scope="module")


def _data_url(html: str) -> str:
    return "data:text/html;charset=utf-8," + urllib.parse.quote(html, safe="")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def shared_browser():
    async with HeadlessBrowser() as browser:
        yield browser


@pytest_asyncio.fixture(loop_scope="module")
async def tab(shared_browser: HeadlessBrowser):
    new_t = await shared_browser.new_tab("about:blank")
    try:
        yield new_t
    finally:
        await shared_browser.close_tab(new_t.target_id)


async def test_headless_browser_lifecycle_and_tab_management() -> None:
    """HeadlessBrowser starts, manages tabs via HTTP endpoints, and cleans up on close."""
    browser = HeadlessBrowser()
    await browser.start()
    temp_dir = browser.user_data_dir
    assert temp_dir is not None and temp_dir.exists()
    assert browser.ws_url.startswith("ws://127.0.0.1:")

    extra = await browser.new_tab("about:blank")
    tabs = await browser.list_tabs()
    tab_ids = {t.target_id for t in tabs}
    assert browser.default_tab.target_id in tab_ids
    assert extra.target_id in tab_ids

    await browser.close_tab(extra.target_id)
    tabs_after = await browser.list_tabs()
    assert extra.target_id not in {t.target_id for t in tabs_after}

    await browser.close()
    assert not temp_dir.exists()


async def test_cdp_client_concurrent_pairing_error_and_disconnect(
    shared_browser: HeadlessBrowser,
) -> None:
    """Concurrent CDP commands pair by id, errors raise CDPError, disconnect wakes futures."""
    t = await shared_browser.new_tab("about:blank")
    async with CDPClient(t.ws_url) as client:
        assert client.is_connected

        results = await asyncio.gather(
            client.send("Runtime.evaluate", {"expression": "10 + 1", "returnByValue": True}),
            client.send("Runtime.evaluate", {"expression": "10 + 2", "returnByValue": True}),
            client.send("Runtime.evaluate", {"expression": "10 + 3", "returnByValue": True}),
        )
        assert [r["result"]["value"] for r in results] == [11, 12, 13]

        with pytest.raises(CDPError, match="NonExistent.method"):
            await client.send("NonExistent.method")

        # Register a pending future directly, then close the tab to trigger disconnect.
        pending_fut: asyncio.Future[dict] = asyncio.get_running_loop().create_future()
        client._pending[999999] = (pending_fut, "Simulated.wait")
        await shared_browser.close_tab(t.target_id)

        with pytest.raises(ConnectionError, match="disconnected"):
            await asyncio.wait_for(pending_fut, timeout=5.0)
        assert not client.is_connected


async def test_goto_page_info_and_js_evaluation_and_errors(tab: BrowserTab) -> None:
    """goto(), page_info(), and js() handle data: URLs, promises, and JS exceptions."""
    url = _data_url(
        "<!doctype html><html><head><title>CDP Smoke</title></head>"
        "<body><p id='msg'>hello-cdp</p></body></html>"
    )
    async with CDPPage(tab.ws_url) as page:
        info = await page.goto(url)
        assert info["title"] == "CDP Smoke"
        assert info["ready_state"] == "complete"
        assert info["viewport"]["width"] > 0
        assert info["viewport"]["height"] > 0

        assert await page.js("document.getElementById('msg').textContent") == "hello-cdp"
        assert await page.js("({a: 1, b: [2, 3]})") == {"a": 1, "b": [2, 3]}
        assert await page.js("Promise.resolve(42)") == 42
        assert await page.js("undefined") is None

        with pytest.raises(JSExecutionError, match="js-boom"):
            await page.js("throw new Error('js-boom')")


async def test_ax_tree_formats_roles_names_and_values(tab: BrowserTab) -> None:
    """ax_tree() keeps meaningful roles/names/values and skips aria-hidden noise."""
    url = _data_url(
        "<!doctype html><html><head><title>AX Test</title></head><body>"
        "<div><div>"
        "<h1>Order Form</h1>"
        "<input aria-label='Email' value='bot@local' />"
        "<button>Send</button>"
        "<span aria-hidden='true'>SecretNoise</span>"
        "</div></div>"
        "</body></html>"
    )
    async with CDPPage(tab.ws_url) as page:
        await page.goto(url)
        tree = await page.ax_tree()

    assert "heading" in tree
    assert "Order Form" in tree
    assert "textbox" in tree
    assert "Email" in tree
    assert "bot@local" in tree
    assert "button" in tree
    assert "Send" in tree
    assert "SecretNoise" not in tree


async def test_click_type_text_and_press_key(tab: BrowserTab) -> None:
    """click(), type_text(), and press_key() dispatch real Input events."""
    url = _data_url(
        "<!doctype html><html><body style='margin:0'>"
        "<button id='btn' style='width:160px;height:60px' "
        "onclick=\"window.clicks=(window.clicks||0)+1;document.getElementById('inp').focus()\">"
        "Focus</button>"
        "<input id='inp' onkeydown=\"if(event.key==='Enter'){window.submitted=this.value}\" />"
        "</body></html>"
    )
    async with CDPPage(tab.ws_url) as page:
        await page.goto(url)
        rect = await page.js(
            "(() => { const r = document.getElementById('btn').getBoundingClientRect(); "
            "return {x: r.left + r.width / 2, y: r.top + r.height / 2}; })()"
        )
        await page.click(rect["x"], rect["y"])
        await page.type_text("MiniAgent 123")
        await page.press_key("Enter")

        assert await page.js("window.clicks") == 1
        assert await page.js("document.getElementById('inp').value") == "MiniAgent 123"
        assert await page.js("window.submitted") == "MiniAgent 123"


async def test_screenshot_saves_file_and_downsamples_oversized_page(
    tab: BrowserTab,
    tmp_path: Path,
) -> None:
    """screenshot() writes valid image files and downsamples >2048px full-page captures."""
    captured: list[tuple[bytes, str]] = []
    url = _data_url(
        "<!doctype html><html><body style='margin:0'>"
        "<div style='width:1200px;height:4200px;"
        "background:linear-gradient(#1e90ff,#ff6347)'>Tall Page</div>"
        "</body></html>"
    )
    async with CDPPage(
        tab.ws_url,
        workspace=tmp_path,
        add_image=lambda data, media: captured.append((data, media)),
    ) as page:
        await page.goto(url)

        normal_path = Path(await page.screenshot())
        assert normal_path.exists()
        with Image.open(normal_path) as img:
            assert img.width > 0 and img.height > 0

        full_path = Path(await page.screenshot(full_page=True))
        assert full_path.exists()
        assert len(captured) == 2

        full_bytes, media_type = captured[-1]
        assert media_type == "image/jpeg"
        with Image.open(full_path) as saved_img:
            assert saved_img.format == "JPEG"
            assert max(saved_img.size) == MAX_SCREENSHOT_SIDE
        with Image.open(io.BytesIO(full_bytes)) as mem_img:
            assert max(mem_img.size) == MAX_SCREENSHOT_SIDE


async def test_repl_worker_drives_browser_and_page_survives_cell_timeout(
    tab: BrowserTab,
    tmp_path: Path,
) -> None:
    """REPL worker executes sync CDP helpers, and page state survives worker timeout restart."""
    url = _data_url(
        "<!doctype html><html><head><title>REPL+CDP</title></head>"
        "<body><div id='state'>initial</div></body></html>"
    )
    async with Repl(tmp_path, cdp_ws_url=tab.ws_url) as repl:
        r1 = await repl.call(
            f"goto({url!r})\n"
            "js(\"document.getElementById('state').textContent = 'mutated-by-cell-1'\")\n"
            "ephemeral_var = 777\n"
            "shot = screenshot()\n"
            "print('shot_saved:', shot)\n",
            timeout=20,
        )
        assert r1.error is None, r1.error
        assert len(r1.images) == 1
        assert base64.b64decode(r1.images[0]["data"])

        r2 = await repl.call("import time\ntime.sleep(30)", timeout=0.8)
        assert r2.timed_out is True
        assert r2.restarted is True

        r3 = await repl.call(
            "print('has_var:', 'ephemeral_var' in globals())\n"
            "print('title:', page_info()['title'])\n"
            "print('state:', js(\"document.getElementById('state').textContent\"))\n",
            timeout=20,
        )
        assert r3.error is None, r3.error
        assert "has_var: False" in r3.output
        assert "title: REPL+CDP" in r3.output
        assert "state: mutated-by-cell-1" in r3.output
