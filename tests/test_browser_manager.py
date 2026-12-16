from unittest.mock import AsyncMock, patch

from app.hh_client.browser_manager import (
    DEFAULT_LOCALE,
    DEFAULT_USER_AGENT,
    DEFAULT_VIEWPORT,
    BrowserManager,
)


async def test_browser_manager_start_stop():
    # Создаём вложенные моки
    mock_playwright = AsyncMock()
    mock_chromium = AsyncMock()
    mock_browser = AsyncMock()

    # Настраиваем цепочку: async_playwright() -> playwright_obj
    # playwright_obj.start() -> playwright_obj (возвращаем self)
    mock_playwright.start = AsyncMock(return_value=mock_playwright)
    mock_playwright.chromium = mock_chromium
    mock_chromium.launch.return_value = mock_browser

    with patch('app.hh_client.browser_manager.async_playwright', return_value=mock_playwright):
        manager = BrowserManager(headless=True)
        await manager.start()
        # Теперь manager.browser — это mock_browser
        assert manager.browser is mock_browser
        await manager.stop()
        mock_browser.close.assert_awaited_once()
        mock_playwright.stop.assert_awaited_once()


async def test_create_context():
    mock_playwright = AsyncMock()
    mock_chromium = AsyncMock()
    mock_browser = AsyncMock()
    mock_context = AsyncMock()

    mock_playwright.start = AsyncMock(return_value=mock_playwright)
    mock_playwright.chromium = mock_chromium
    mock_chromium.launch.return_value = mock_browser
    mock_browser.new_context.return_value = mock_context

    with patch('app.hh_client.browser_manager.async_playwright', return_value=mock_playwright):
        # Отключаем прокси для теста
        with patch('app.hh_client.browser_manager.settings.PROXY_SERVER', None):
            manager = BrowserManager()
            await manager.start()
            cookies = [{"name": "test", "value": "1", "domain": ".hh.ru", "path": "/"}]
            with patch('app.hh_client.browser_manager.load_cookies_full', return_value=cookies):
                context = await manager.create_context(cookies)
            assert context is mock_context
            mock_browser.new_context.assert_awaited_once_with(
                viewport=DEFAULT_VIEWPORT,
                locale=DEFAULT_LOCALE,
                user_agent=DEFAULT_USER_AGENT,
                extra_http_headers={"Accept-Language": "ru-RU,ru;q=0.9"},
            )
            mock_context.add_cookies.assert_awaited_once_with(cookies)


async def _started_manager(mocker):
    manager = BrowserManager()
    manager.browser = mocker.AsyncMock()
    manager.browser.new_context.return_value = mocker.MagicMock()
    return manager


async def test_create_context_explicit_empty_proxy_disables_global(mocker):
    manager = await _started_manager(mocker)
    mocker.patch("app.hh_client.browser_manager.settings.PROXY_SERVER", "http://global:8080")

    await manager.create_context(proxy={})

    kwargs = manager.browser.new_context.await_args.kwargs
    assert "proxy" not in kwargs


async def test_create_context_passes_explicit_proxy(mocker):
    manager = await _started_manager(mocker)
    proxy = {"server": "http://acc:8080", "username": "u", "password": "p"}

    await manager.create_context(proxy=proxy)

    kwargs = manager.browser.new_context.await_args.kwargs
    assert kwargs["proxy"] == proxy


async def test_create_context_global_proxy_normalized_with_auth(mocker):
    manager = await _started_manager(mocker)
    mocker.patch("app.hh_client.browser_manager.settings.PROXY_SERVER", "proxy.example:8443")
    mocker.patch("app.hh_client.browser_manager.settings.PROXY_USERNAME", "gu")
    mocker.patch("app.hh_client.browser_manager.settings.PROXY_PASSWORD", "gp")

    await manager.create_context(proxy=None)

    kwargs = manager.browser.new_context.await_args.kwargs
    assert kwargs["proxy"] == {
        "server": "http://proxy.example:8443", "username": "gu", "password": "gp",
    }


async def test_close_context_removes_from_list():
    manager = BrowserManager(headless=True)
    context = AsyncMock()
    manager.contexts.append(context)

    await manager.close_context(context)

    context.close.assert_awaited_once()
    assert manager.contexts == []