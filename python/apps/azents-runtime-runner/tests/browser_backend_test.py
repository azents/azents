"""Native Patchright behavior and recovery from a retired engine selection."""

import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiohttp import web
from azents_runtime_control.browser_configuration import BrowserImplementation
from azents_runtime_control.browser_contract import (
    BrowserAuthority,
    BrowserOpenCommand,
)
from browser_test import authority, observe, site, target

from azents_runtime_runner.browser import BrowserFailure, RunnerBrowserManager
from azents_runtime_runner.browser_input import BrowserInputKey

# Imported pytest fixtures retain their original local HTTP-only implementation.
__all__ = ["site"]


async def test_legacy_selection_does_not_start_a_different_browser(
    tmp_path: Path,
) -> None:
    profile = tmp_path / ".azents" / "browser-state-camoufox" / "fixture"
    profile.parent.mkdir(parents=True)
    profile.write_bytes(b"existing profile data")
    manager = RunnerBrowserManager(
        workspace_root=tmp_path,
        proxy=None,
        input_key=BrowserInputKey(),
        implementation=BrowserImplementation.CAMOUFOX,
    )
    try:
        with pytest.raises(BrowserFailure, match="only supports Patchright") as failure:
            await manager.initialize()
        assert failure.value.code == "browser_unavailable"
        assert manager.driver is None and not manager.contexts
        assert manager.display.process is None
        assert profile.read_bytes() == b"existing profile data"
    finally:
        await manager.close()


async def test_patchright_reuses_profiles_without_sharing_session_state(
    tmp_path: Path, site: str
) -> None:
    actor = authority(tmp_path)
    other = BrowserAuthority("other-session", str(tmp_path / "other"))
    for restarting in (False, True):
        manager = RunnerBrowserManager(
            workspace_root=tmp_path,
            proxy=None,
            input_key=BrowserInputKey(),
            implementation=BrowserImplementation.PATCHRIGHT,
        )
        try:
            opened = await manager.execute(BrowserOpenCommand(actor, None, site, None))
            own = manager.contexts[actor.session_id]
            cookies = await own.cookies(site)
            names = {cookie["name"] for cookie in cookies}
            assert ("patchright" in names) is restarting
            await own.add_cookies(
                [
                    {
                        "name": "patchright",
                        "value": "sentinel",
                        "url": site,
                        "expires": datetime.now(UTC).timestamp() + 3600,
                    }
                ]
            )
            dom = await observe(manager, actor, target(opened))
            assert dom.refs
            image = await observe(manager, actor, target(opened), "image")
            assert image.capture is not None
            assert Path(image.capture.path).read_bytes().startswith(b"\x89PNG")
            await manager.execute(BrowserOpenCommand(other, None, site, None))
            assert not await manager.contexts[other.session_id].cookies(site)
        finally:
            await manager.close()


async def test_configured_proxy_is_authoritative_even_for_loopback(
    tmp_path: Path,
) -> None:
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.raw_path)
        return web.Response(
            text="<title>Authoritative proxy route</title>", content_type="text/html"
        )

    application = web.Application()
    application.router.add_route("*", "/{path:.*}", handler)
    proxy = web.AppRunner(application)
    await proxy.setup()
    server = web.TCPSite(proxy, "127.0.0.1", 0)
    await server.start()
    manager = RunnerBrowserManager(
        workspace_root=tmp_path,
        proxy=f"http://127.0.0.1:{proxy.addresses[0][1]}",
        input_key=BrowserInputKey(),
        implementation=BrowserImplementation.PATCHRIGHT,
    )
    try:
        # This owned port is bound but not listening; a direct browser request
        # cannot succeed. Only the configured proxy can produce the sentinel.
        with socket.socket() as unreachable:
            unreachable.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{unreachable.getsockname()[1]}/fixture"
            opened = await manager.execute(
                BrowserOpenCommand(authority(tmp_path), None, url, None)
            )
            assert opened.page is not None
            assert opened.page.title == "Authoritative proxy route"
            assert url in seen
    finally:
        await manager.close()
        await proxy.cleanup()
