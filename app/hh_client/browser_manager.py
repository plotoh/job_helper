# app/hh_client/browser_manager.py
import logging
from pathlib import Path
from typing import Any, List, Optional, Union

from playwright.async_api import Browser, BrowserContext, async_playwright

from app.config import settings
from app.hh_client.cookie_loader import load_cookies_full
from app.hh_client.profile import (
    DEFAULT_BROWSER_VERSION,
    ProfileFingerprint,
    build_init_script,
    load_profile_metadata,
    resolve_fingerprint,
    safe_profile_key,
    save_profile_metadata,
)
from app.utils.proxy_utils import normalize_proxy_server

logger = logging.getLogger(__name__)

# Реалистичные параметры контекста: дефолтный 1280x720 чаще ловит
# перекрытия/вне вьюпорта, а ru-RU нужен для русской вёрстки и текстов.
DEFAULT_VIEWPORT = {"width": 1440, "height": 900}
DEFAULT_LOCALE = "ru-RU"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
BROWSER_ARGS = [
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-gpu",
]


class BrowserManager:
    """
    Управляет браузером и контекстами.

    Для production-профилей (profile_key) создаёт persistent-контекст с
    отдельным user_data_dir и замороженным отпечатком. create_context без
    profile_key остаётся обычным инкогнито-контекстом (скрипты/тесты).
    """

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.playwright = None
        self.browser: Optional[Browser] = None
        self.contexts: List[BrowserContext] = []

    @property
    def browser_version(self) -> str:
        raw = getattr(self.browser, "version", None)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return DEFAULT_BROWSER_VERSION

    def profile_directory(self, profile_key: str) -> Path:
        return Path(settings.PROFILES_DIR) / safe_profile_key(profile_key)

    def resolve_profile_fingerprint(
        self,
        profile_key: str,
        *,
        seed: Optional[str] = None,
        stored_version: Optional[str] = None,
        stored_fingerprint: Any = None,
    ) -> tuple[ProfileFingerprint, bool]:
        """Заморозить отпечаток из БД/файла или пересоздать при смене версии."""
        if stored_version is None and stored_fingerprint is None:
            stored_version, stored_fingerprint = load_profile_metadata(
                self.profile_directory(profile_key)
            )
        return resolve_fingerprint(
            seed or f"profile:{profile_key}",
            self.browser_version,
            stored_version,
            stored_fingerprint,
        )

    async def _launch_chromium(
        self,
        *,
        persistent_dir: Optional[str] = None,
        options: Optional[dict] = None,
    ):
        """Запуск Chromium: сначала полный channel=chromium (без HeadlessChrome
        в Client Hints), при недоступности — bundled headless shell."""
        if not self.playwright:
            raise RuntimeError("Playwright not started. Call start() first.")
        chromium = self.playwright.chromium
        launch_kwargs: dict[str, Any] = {
            "headless": self.headless,
            "args": list(BROWSER_ARGS),
        }
        if options:
            launch_kwargs.update(options)

        try:
            if persistent_dir is not None:
                return await chromium.launch_persistent_context(
                    persistent_dir, channel="chromium", **launch_kwargs
                )
            return await chromium.launch(channel="chromium", **launch_kwargs)
        except Exception as e:
            logger.debug(
                "Chromium channel='chromium' недоступен (%s), "
                "используем bundled binary",
                type(e).__name__,
            )
            if persistent_dir is not None:
                return await chromium.launch_persistent_context(
                    persistent_dir, **launch_kwargs
                )
            return await chromium.launch(**launch_kwargs)

    async def start(self):
        """Запускает браузер (один экземпляр)."""
        self.playwright = await async_playwright().start()
        self.browser = await self._launch_chromium()
        logger.info(
            "Browser started (headless=%s, version=%s)",
            self.headless,
            self.browser_version,
        )

    def _resolve_final_proxy(
        self, proxy: Optional[dict]
    ) -> Optional[dict]:
        final_proxy = proxy
        if final_proxy is None and settings.PROXY_SERVER:
            server = normalize_proxy_server(settings.PROXY_SERVER)  # ← нормализация!
            final_proxy = {"server": server}
            if settings.PROXY_USERNAME:
                final_proxy["username"] = settings.PROXY_USERNAME
            if settings.PROXY_PASSWORD:
                final_proxy["password"] = settings.PROXY_PASSWORD
            logger.info(f"🌐 Using global proxy: {server}")
        return final_proxy

    async def _create_persistent_context(
        self,
        *,
        profile_key: str,
        final_proxy: Optional[dict],
        cookies_source: Optional[Union[str, List[dict]]],
        fingerprint: Optional[Union[ProfileFingerprint, dict]],
        seed: Optional[str],
    ) -> BrowserContext:
        if fingerprint is None:
            fp, refrozen = self.resolve_profile_fingerprint(profile_key, seed=seed)
            if refrozen:
                logger.info(
                    "🧬 Профиль %s: отпечаток создан/пересоздан (%s)",
                    profile_key,
                    fp.version,
                )
        elif isinstance(fingerprint, ProfileFingerprint):
            fp = fingerprint
        else:
            parsed = ProfileFingerprint.from_dict(fingerprint)
            if parsed is None:
                fp, _ = self.resolve_profile_fingerprint(profile_key, seed=seed)
                logger.warning(
                    "🧬 Профиль %s: повреждённый отпечаток, пересоздан (%s)",
                    profile_key,
                    fp.version,
                )
            else:
                fp = parsed

        profile_dir = self.profile_directory(profile_key)
        profile_dir.mkdir(parents=True, exist_ok=True)
        save_profile_metadata(profile_dir, fp)

        context_options: dict[str, Any] = {
            "viewport": dict(fp.viewport),
            "locale": fp.locale,
            "timezone_id": fp.timezone,
            "user_agent": fp.user_agent,
            "extra_http_headers": {
                "Accept-Language": "ru-RU,ru;q=0.9",
                "sec-ch-ua": fp.sec_ch_ua,
                "sec-ch-ua-mobile": fp.sec_ch_ua_mobile,
                "sec-ch-ua-platform": fp.sec_ch_ua_platform,
            },
        }
        if final_proxy:
            context_options["proxy"] = final_proxy
            logger.info(
                f"🌐 Context proxy: {final_proxy.get('server')} "
                f"(auth={'yes' if 'username' in final_proxy else 'no'})"
            )
        else:
            logger.info("🌐 Context без прокси (direct)")

        context = await self._launch_chromium(
            persistent_dir=str(profile_dir),
            options=context_options,
        )
        await context.add_init_script(build_init_script(fp))
        logger.info(
            "🧬 Persistent profile %s: %s (browser=%s)",
            profile_key,
            fp.version,
            fp.browser_version,
        )
        return context

    async def create_context(
            self,
            cookies_source: Optional[Union[str, List[dict]]] = None,
            proxy: Optional[dict] = None,
            *,
            profile_key: Optional[str] = None,
            fingerprint: Optional[Union[ProfileFingerprint, dict]] = None,
            seed: Optional[str] = None,
    ) -> BrowserContext:
        """
        Создаёт контекст и загружает cookies.

        cookies_source: путь к Netscape-файлу или список cookies в формате Playwright.
        proxy: словарь параметров прокси ИЛИ None (взять глобальный из settings)
        ИЛИ {} (без прокси).
        profile_key: ключ persistent-профиля (отдельный user_data_dir и
        замороженный отпечаток). Без него — обычный инкогнито-контекст.
        """
        if profile_key is not None:
            if not self.playwright:
                raise RuntimeError("Playwright not started. Call start() first.")
        elif not self.browser:
            raise RuntimeError("Browser not started. Call start() first.")

        final_proxy = self._resolve_final_proxy(proxy)

        if profile_key is not None:
            context = await self._create_persistent_context(
                profile_key=profile_key,
                final_proxy=final_proxy,
                cookies_source=cookies_source,
                fingerprint=fingerprint,
                seed=seed,
            )
        else:
            context_options = {
                "viewport": dict(DEFAULT_VIEWPORT),
                "locale": DEFAULT_LOCALE,
                "user_agent": DEFAULT_USER_AGENT,
                "extra_http_headers": {"Accept-Language": "ru-RU,ru;q=0.9"},
            }
            if final_proxy:
                context_options["proxy"] = final_proxy
                logger.info(
                    f"🌐 Context proxy: {final_proxy.get('server')} "
                    f"(auth={'yes' if 'username' in final_proxy else 'no'})"
                )
            else:
                logger.info("🌐 Context без прокси (direct)")

            context = await self.browser.new_context(**context_options)

        # --- Дефолтные таймауты ---
        context.set_default_timeout(20000)  # 20 сек
        context.set_default_navigation_timeout(45000)  # 45 сек

        # --- Загружаем cookies ---
        if cookies_source:
            if isinstance(cookies_source, str):
                cookies_list = load_cookies_full(cookies_source)
            else:
                cookies_list = cookies_source
            if cookies_list:
                await context.add_cookies(cookies_list)
                logger.info(f"Added {len(cookies_list)} cookies to new context")

        self.contexts.append(context)
        return context

    async def reload_cookies(self, context: BrowserContext, cookies: List[dict]) -> None:
        """Заменить cookies в уже открытом контексте (hot-reload файла)."""
        await context.clear_cookies()
        if cookies:
            await context.add_cookies(cookies)

    async def close_context(self, context: BrowserContext):
        if context in self.contexts:
            await context.close()
            self.contexts.remove(context)

    async def stop(self):
        for ctx in self.contexts:
            try:
                await ctx.close()
            except Exception as e:
                logger.warning(f"Error closing context: {e}")
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()
        logger.info("Browser stopped")

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.stop()
