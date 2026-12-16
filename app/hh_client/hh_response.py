# app/hh_client/hh_response.py
import asyncio
import logging

from playwright.async_api import BrowserContext

from app.config import settings
from app.hh_client import page_utils
from app.hh_client.interfaces import IResponseService
from app.hh_client.response_result import ResponseResult
from app.hh_client.response_status import ResponseStatus

logger = logging.getLogger(__name__)

# === Селекторы ===

# Гость: форма логина/регистрации или кнопка входа в шапке.
GUEST_MARKERS = [
    'form[data-qa="auth-form"]',
    'form[data-qa="account-login-form"]',
    '[data-qa="applicant-login-card"]',
    '[data-qa="applicant-login-input-email"]',
    '[data-qa="expand-login-by-password"]',
    'input[data-qa="login"]',
    '[data-qa="account-signup-email"]',
    'a[data-qa*="mainmenu_loginButton"]',
    'button[data-qa*="mainmenu_loginButton"]',
]

# Сильные гостевые маркеры для fallback по DOM (на случай скрытых mobile-дублей).
GUEST_FORM_FALLBACK_MARKERS = [
    'form[data-qa="auth-form"]',
    'form[data-qa="account-login-form"]',
    '[data-qa="applicant-login-card"]',
    '[data-qa="account-type-cards"]',
]

LOGIN_FORM_SELECTORS = [
    '[data-qa="account-login-form"]',
    'form[data-qa="auth-form"]',
    '[data-qa="applicant-login-card"]',
    '[data-qa="applicant-login-input-email"]',
    '[data-qa="expand-login-by-password"]',
    'input[data-qa="login"]',
]

# Авторизованный пользователь: актуальная Magritte-шапка + старые маркеры.
LOGGED_IN_MARKERS = [
    '[data-qa*="mainmenu_logoffUser"]',
    '[data-qa="applicant-header-resumes"]',
    '[data-qa*="mainmenu_profile-link"]',
    '[data-qa*="mainmenu_vacancyResponses"]',
    '[data-qa="profileAndResumes-button"]',
    '[data-qa="applicantProfileDesktopDrop-button"]',
    '[data-qa="vacancyResponses-button"]',
    '[data-qa="applicantProfileDesktopDrop"]',
]

# Логаут может лежать в закрытом меню — присутствие в DOM тоже явный признак входа.
LOGGED_IN_DOM_FALLBACK_MARKERS = [
    '[data-qa*="mainmenu_logoffUser"]',
    '[data-qa="applicant-header-resumes"]',
    '[data-qa*="mainmenu_profile-link"]',
    '[data-qa*="mainmenu_vacancyResponses"]',
    '[data-qa="profileAndResumes-button"]',
    '[data-qa="applicantProfileDesktopDrop-button"]',
    '[data-qa="vacancyResponses-button"]',
]

RESPOND_BUTTON_SELECTORS = [
    'a[data-qa="vacancy-response-link-top"]',
    'button[data-qa="vacancy-response-link-top"]',
    'a[data-qa="vacancy-response-link-bottom"]',
    'button[data-qa="vacancy-response-link-bottom"]',
]

ATTACH_LETTER_SELECTOR = '[data-qa="responded-success-attach-cover-letter"]'
ATTACH_LETTER_SELECTORS = [
    ATTACH_LETTER_SELECTOR,
    '[data-qa="responded-success-attach-cover-letter-text"]',
]

TEST_INDICATORS = [
    '[data-qa="employer-asking-for-test"]',
    '[data-qa="task-question"]',
    '[data-qa="task-body"]',
    '[data-qa="test-description"]',
]

# Актуальный ответ hh.ru: код ошибки лежит в атрибуте data-qa-popup-error-code.
ERROR_CODE_SELECTOR = '[data-qa-popup-error-code]'
TEST_ERROR_CODES = frozenset({"test-required", "test-service-down"})
ALREADY_RESPONDED_ERROR_CODES = frozenset({"alreadyapplied"})

LETTER_FIELD_SELECTORS = [
    'textarea[data-qa="vacancy-response-popup-form-letter-input"]',
    'textarea[data-qa="vacancy-response-letter"]',
    '[contenteditable="true"][data-qa="vacancy-response-popup-form-letter-input"]',
]

SUBMIT_POPUP_SELECTORS = [
    'button[data-qa="vacancy-response-submit-popup"]',
    'button[data-qa="vacancy-response-letter-submit"]',
]

SUCCESS_SELECTORS = [
    '[data-qa="vacancy-response-success-standard-notification"]',
    '[data-qa="vacancy-response-success"]',
    '[data-qa="cover-letter-after-send"]',
    '[data-qa="vacancy-response-success-notification"]',
]

SUCCESS_TEXT_PATTERNS = [
    r'резюме доставлено',
    r'отклик отправлен',
    r'вы откликнулись',
    r'отклик успешно отправлен',
]

ERROR_NOTIFICATION_SELECTORS = [
    '[data-qa="vacancy-response-error-notification"]',
    'div[data-qa="vacancy-response-error"]',
]

ALREADY_RESPONDED_SELECTORS = [
    '[data-qa="already-responded-text"]',
    '[data-qa="vacancy-response-link-view-topic"]',
]

ALREADY_RESPONDED_TEXT_PATTERNS = [
    r'вы откликнулись',
    r'резюме доставлено',
    r'вы уже откликались',
]

ARCHIVED_SELECTORS = [
    '[data-qa="vacancy-title-archived-text"]',
    '[data-qa="vacancy-archive-description"]',
    '[data-qa="vacancy-view-vacancies-from-search"]',
]

# Модалка «вакансия в другой стране» (актуальные Magritte data-qa + старые).
OTHER_COUNTRY_MODAL_SELECTORS = [
    '[data-qa="relocation-warning-title"]',
    '[data-qa="relocation-warning-confirm"]',
    '[data-qa="relocation-warning"]',
    '[data-qa="vacancy-response-relocation-warning"]',
    '[data-qa="other-country-warning"]',
]

OTHER_COUNTRY_CONFIRM_SELECTORS = [
    '[data-qa="relocation-warning-confirm"]',
    '[data-qa="relocation-warning-submit"]',
    '[data-qa="apply-anyway"]',
    'button:has-text("Всё равно откликнуться")',
    'button:has-text("Все равно откликнуться")',
]

OTHER_COUNTRY_CANCEL_SELECTORS = [
    '[data-qa="relocation-warning-abort"]',
    'button:has-text("Отменить")',
    'button:has-text("Отмена")',
]

AUTH_WAIT_SECONDS = 5.0
PRE_RESPONSE_WAIT_SECONDS = 8.0
POST_CLICK_WAIT_SECONDS = 12.0
SUBMIT_OUTCOME_WAIT_SECONDS = 15.0
ATTACH_OUTCOME_WAIT_SECONDS = 10.0
POLL_INTERVAL_SECONDS = 0.3


class TransientResponseError(Exception):
    """Сбой исполнения отклика (Playwright/страница), а не терминальный исход.

    Поднимается из _respond_to_vacancy вместо ResponseStatus.FAILED, чтобы
    воркер мог применить политику повторов (pending до MAX_RESPONSE_ATTEMPTS).
    """


class AuthUndeterminedError(TransientResponseError):
    """Ни формы логина, ни маркеров профиля — авторизацию определить нельзя.

    Транзиентный сбой с отдельным error_type: воркер повторяет его один раз,
    а после серии таких событий останавливает аккаунт на ручную проверку
    cookies (иначе отклики уходили бы «в никуда» как outcome_unknown).
    """


# Терминальный признак только один: локатор не найден (селектор устарел или
# элемента нет в DOM). Всё остальное — таймауты, target closed, net::ERR,
# strict mode violation — транзиентно: после повтора/перезагрузки страница
# может успеть отрисоваться, а повтор ограничен MAX_RESPONSE_ATTEMPTS.
_TERMINAL_ERROR_MARKERS = (
    "resolved to 0 elements",
    "no element",
    "locator not found",
)


def is_permanent_response_error(error: BaseException) -> bool:
    """True — локатор не найден, повтор не поможет."""
    text = str(error).lower()
    return any(marker in text for marker in _TERMINAL_ERROR_MARKERS)


class HHResponseService(IResponseService):
    _last_debug_screenshot: str | None = None

    # ---------- Служебные ----------

    async def _handle_dialogs(self, page):
        await page_utils.handle_dialogs(page)

    async def _close_overlays(self, page):
        """Скрывает плавающие оверлеи (виджет чата и т.п.), мешающие кликам."""
        for sel in [
            '[data-qa="chatik-activator-navi-item"]',
            '[data-qa="chatik-activator"]',
            '.chatik-activator-navi-item',
        ]:
            try:
                loc = await page_utils.first_visible(page.locator(sel))
                if loc is not None:
                    await page.evaluate(
                        "sel => document.querySelectorAll(sel).forEach(e => e.style.display='none')",
                        sel,
                    )
                    logger.debug(f"Скрыли оверлей: {sel}")
            except Exception:
                pass

    async def _probe_auth_state(self, page) -> bool | None:
        """Однократная проверка авторизации по видимым/присутствующим маркерам."""
        # Явные видимые маркеры гостя
        for sel in GUEST_MARKERS:
            try:
                loc = await page_utils.first_visible(page.locator(sel))
            except Exception:
                loc = None
            if loc is not None:
                logger.debug(f"🔍 Признак гостя: {sel}")
                return False

        # Явные видимые маркеры авторизованного
        for sel in LOGGED_IN_MARKERS:
            try:
                loc = await page_utils.first_visible(page.locator(sel))
            except Exception:
                loc = None
            if loc is not None:
                logger.debug(f"🔍 Признак авторизации: {sel}")
                return True

        # Некоторые маркеры профиля лежат в закрытом меню — проверяем DOM.
        for sel in LOGGED_IN_DOM_FALLBACK_MARKERS:
            try:
                if await page.locator(sel).count() > 0:
                    logger.debug(f"🔍 Признак авторизации (DOM): {sel}")
                    return True
            except Exception:
                continue

        # Гостевая форма в DOM (даже если анимация ещё не показала её видимой).
        for sel in GUEST_FORM_FALLBACK_MARKERS:
            try:
                if await page.locator(sel).count() > 0:
                    logger.debug(f"🔍 Признак гостя (DOM): {sel}")
                    return False
            except Exception:
                continue

        return None

    async def _is_logged_in(self, page, timeout: float = 0.0) -> bool | None:
        """
        Проверяет, залогинен ли пользователь.

        True  — явные признаки авторизации.
        False — явные признаки гостя (форма логина/регистрации/кнопка входа).
        None  — вёрстка не дала однозначного ответа.
        """
        if timeout <= 0:
            return await self._probe_auth_state(page)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            state = await self._probe_auth_state(page)
            if state is not None:
                return state
            if loop.time() >= deadline:
                break
            await asyncio.sleep(min(0.25, max(0.0, deadline - loop.time())))

        # Не удалось определить — не считаем залогиненным молча (fail-closed:
        # вызывающий код поднимет AuthUndeterminedError).
        logger.warning("🤔 Не удалось определить статус авторизации")
        return None

    async def _safe_click(
            self,
            locator,
            label: str = "element",
            timeout: int = page_utils.DEFAULT_CLICK_TIMEOUT_MS,
    ) -> bool:
        """Ограниченный клик с JS-fallback (см. page_utils.safe_click)."""
        return await page_utils.safe_click(locator, label, timeout=timeout)

    async def _dump_page_debug(self, page, tag: str):
        screenshot_path = await page_utils.dump_page_debug(page, tag, screenshot=True)
        if screenshot_path:
            self._last_debug_screenshot = screenshot_path

    # ---------- Детекторы ----------

    async def _has_visible_text_pattern(self, page, pattern: str) -> bool:
        try:
            loc = await page_utils.first_visible(page.locator(f'text=/{pattern}/i'))
        except Exception:
            return False
        return loc is not None

    async def _find_attach_button(self, page):
        _, loc = await page_utils.first_visible_match(page, ATTACH_LETTER_SELECTORS)
        return loc

    async def _is_already_responded(self, page) -> bool:
        for sel in ALREADY_RESPONDED_SELECTORS:
            try:
                loc = await page_utils.first_visible(page.locator(sel))
            except Exception:
                loc = None
            if loc is not None:
                return True
        if await self._find_attach_button(page) is not None:
            return True
        for pattern in ALREADY_RESPONDED_TEXT_PATTERNS:
            if await self._has_visible_text_pattern(page, pattern):
                return True
        return False

    async def _get_error_code(self, page) -> str | None:
        try:
            loc = await page_utils.first_visible(page.locator(ERROR_CODE_SELECTOR))
            if loc is None:
                return None
            raw = await loc.get_attribute('data-qa-popup-error-code')
        except Exception:
            return None
        if not raw:
            return None
        value = str(raw).strip()
        return value or None

    @staticmethod
    def _status_from_error_code(code: str | None) -> ResponseStatus | None:
        if not code:
            return None
        normalized = code.strip().lower()
        if normalized in TEST_ERROR_CODES:
            return ResponseStatus.TEST_REQUIRED
        if normalized in ALREADY_RESPONDED_ERROR_CODES:
            return ResponseStatus.ALREADY_RESPONDED
        return ResponseStatus.FAILED

    async def _has_error_notification(self, page) -> bool:
        _, loc = await page_utils.first_visible_match(page, ERROR_NOTIFICATION_SELECTORS)
        return loc is not None

    async def _is_test_modal(self, page) -> bool:
        code = await self._get_error_code(page)
        if code and code.strip().lower() in TEST_ERROR_CODES:
            logger.debug(f"🧪 Тест-код ошибки: {code}")
            return True
        for sel in TEST_INDICATORS:
            try:
                loc = await page_utils.first_visible(page.locator(sel))
            except Exception:
                loc = None
            if loc is not None:
                logger.debug(f"🧪 Тест-индикатор: {sel}")
                return True
        return False

    async def _is_other_country_modal(self, page) -> bool:
        """Модалка 'вакансия в другой стране'. Только по актуальным data-qa."""
        _, loc = await page_utils.first_visible_match(
            page, OTHER_COUNTRY_MODAL_SELECTORS
        )
        return loc is not None

    async def _is_vacancy_archived(self, page) -> bool:
        """Вакансия в архиве — отклик невозможен."""
        _, loc = await page_utils.first_visible_match(page, ARCHIVED_SELECTORS)
        if loc is not None:
            return True
        return await self._has_visible_text_pattern(page, r'Вакансия в архиве')

    async def _is_login_required(self, page) -> bool:
        """HH показывает форму логина — сессия для этого запроса недействительна."""
        sel, loc = await page_utils.first_visible_match(page, LOGIN_FORM_SELECTORS)
        if loc is not None:
            logger.debug(f"🔐 Признак логина: {sel}")
            return True
        return False

    async def _has_success_marker(self, page) -> bool:
        _, loc = await page_utils.first_visible_match(page, SUCCESS_SELECTORS)
        if loc is not None:
            return True
        for pattern in SUCCESS_TEXT_PATTERNS:
            if await self._has_visible_text_pattern(page, pattern):
                return True
        return False

    async def _find_letter_field(self, page_or_frame):
        for sel in LETTER_FIELD_SELECTORS:
            try:
                loc = await page_utils.first_visible(page_or_frame.locator(sel))
            except Exception:
                continue
            if loc is not None:
                logger.info(f"✅ Поле письма найдено: {sel}")
                return loc
        return None

    async def _check_iframe(self, page):
        iframes = page.locator('iframe[src*="vacancy-response"], iframe[src*="response"]')
        try:
            count = await iframes.count()
        except Exception:
            return None
        for i in range(min(count, 5)):
            try:
                iframe = iframes.nth(i)
                if not await iframe.is_visible():
                    continue
                frame = await iframe.content_frame()
                if frame is not None:
                    return frame
            except Exception:
                continue
        return None

    async def _locate_letter_field(self, page):
        field = await self._find_letter_field(page)
        if field is not None:
            return field
        frame = await self._check_iframe(page)
        if frame is not None:
            return await self._find_letter_field(frame)
        return None

    async def _fill_letter_field(self, letter_field, message: str) -> None:
        try:
            await letter_field.click(timeout=3000)
        except Exception:
            # Иногда поле уже в фокусе/перекрыто анимацией — fill сам сфокусирует.
            pass
        await letter_field.fill(message, timeout=10000)
        logger.info("📨 Письмо вставлено")

    # ---------- Обработка модалки «другая страна» ----------

    async def _handle_other_country_modal(self, page) -> str:
        """'not_found' | 'proceed' | 'skipped'."""
        if not await self._is_other_country_modal(page):
            return 'not_found'

        logger.warning("🌍 Модалка 'другая страна'")
        await self._close_overlays(page)

        if not settings.RESPOND_TO_OTHER_COUNTRY:
            _, cancel_btn = await page_utils.first_visible_match(
                page, OTHER_COUNTRY_CANCEL_SELECTORS
            )
            if cancel_btn is not None:
                await self._safe_click(cancel_btn, "«Отменить» (другая страна)")
            return 'skipped'

        sel, confirm_btn = await page_utils.first_visible_match(
            page, OTHER_COUNTRY_CONFIRM_SELECTORS
        )
        if confirm_btn is None:
            logger.error("❌ Кнопка подтверждения не найдена")
            await self._dump_page_debug(page, "other_country_no_confirm")
            return 'skipped'

        logger.info(f"✅ Кнопка 'Всё равно откликнуться': {sel}")
        ok = await self._safe_click(confirm_btn, "«Всё равно откликнуться»")
        if not ok:
            return 'skipped'

        async def _modal_gone():
            return not await self._is_other_country_modal(page)

        await page_utils.poll_until(_modal_gone, timeout=3.0, interval=0.2)
        return 'proceed'

    # ---------- Поиск кнопок ----------

    async def _find_submit_button(self, page, timeout: float = 3.0):
        _, btn = await page_utils.wait_for_visible_match(
            page, SUBMIT_POPUP_SELECTORS, timeout=timeout
        )
        return btn

    # ---------- Прикладывание письма ----------

    async def _wait_for_attach_outcome(self, page):
        async def _probe():
            if await self._is_test_modal(page):
                return ResponseStatus.TEST_REQUIRED
            if await self._has_success_marker(page):
                return ResponseStatus.SUCCESS
            return None

        return await page_utils.poll_until(
            _probe,
            timeout=ATTACH_OUTCOME_WAIT_SECONDS,
            interval=POLL_INTERVAL_SECONDS,
        )

    async def _attach_cover_letter(self, page, message: str) -> ResponseStatus:
        attach_btn = await self._find_attach_button(page)
        if attach_btn is None:
            logger.error("❌ Кнопка 'Приложить сопроводительное' не найдена")
            return ResponseStatus.FAILED

        await self._close_overlays(page)
        try:
            await attach_btn.scroll_into_view_if_needed(timeout=3000)
        except Exception:
            pass

        logger.info("🖱️ Кликаем 'Приложить сопроводительное письмо'")
        clicked = await self._safe_click(attach_btn, "«Приложить сопроводительное»")
        if not clicked:
            await self._dump_page_debug(page, "attach_click_failed")
            return ResponseStatus.WO_SOPROVOD

        async def _find_field():
            return await self._locate_letter_field(page)

        letter_field = await page_utils.poll_until(
            _find_field,
            timeout=8.0,
            interval=POLL_INTERVAL_SECONDS,
        )

        if await self._is_test_modal(page):
            return ResponseStatus.TEST_REQUIRED

        if letter_field is None:
            await self._dump_page_debug(page, "attach_no_field")
            return ResponseStatus.WO_SOPROVOD

        try:
            await self._fill_letter_field(letter_field, message)
        except Exception as e:
            logger.error(f"❌ Не удалось заполнить поле: {e}")
            return ResponseStatus.WO_SOPROVOD

        submit_button = await self._find_submit_button(page)
        if submit_button is None:
            return ResponseStatus.WO_SOPROVOD

        clicked_submit = await self._safe_click(submit_button, "«Отправить письмо»")
        if not clicked_submit:
            logger.warning("⚠️ Клик по «Отправить письмо» не сработал")

        status = await self._wait_for_attach_outcome(page)
        if status is not None:
            return status

        # Маркера успеха нет — отклик мог уйти, но подтверждения нет.
        logger.warning("⚠️ Письмо отправлено, но маркер успеха не найден")
        return ResponseStatus.OUTCOME_UNKNOWN

    # ---------- Основной метод ----------

    async def respond_to_vacancy(
            self, vacancy_url: str, resume_id: str, message: str, context: BrowserContext
    ) -> ResponseResult:
        """Отклик на вакансию. Возвращает статус вместе с контекстом попытки."""
        self._last_debug_screenshot = None
        try:
            raw = await self._respond_to_vacancy(vacancy_url, resume_id, message, context)
        except AuthUndeterminedError as e:
            logger.error("❓ Авторизация не определена: %s", e)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                error_type="auth_unknown",
                details=str(e),
                transient=True,
                screenshot=self._last_debug_screenshot,
            )
        except TransientResponseError as e:
            logger.error("❌ Транзиентный сбой отклика: %s", e)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                error_type="exception",
                details=str(e),
                transient=True,
                screenshot=self._last_debug_screenshot,
            )
        try:
            status = ResponseStatus(raw)
        except ValueError:
            logger.error("❌ Неизвестный статус отклика: %r", raw)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                raw_status=raw,
                error_type="unknown_status",
                details=f"unknown status: {raw!r}",
                screenshot=self._last_debug_screenshot,
            )
        return ResponseResult(
            status=status,
            screenshot=self._last_debug_screenshot,
        )

    async def _detect_pre_response_state(self, page):
        attach_btn = await self._find_attach_button(page)
        if attach_btn is not None:
            return ("attach", attach_btn)
        if await self._is_vacancy_archived(page):
            return ("archived", None)
        if await self._is_login_required(page):
            return ("login_required", None)
        sel, btn = await page_utils.first_visible_match(page, RESPOND_BUTTON_SELECTORS)
        if btn is not None:
            return ("respond", sel, btn)
        if await self._is_already_responded(page):
            return ("already_responded", None)
        return None

    async def _select_resume_if_needed(self, page, resume_id: str) -> bool:
        """Fallback старой формы: выбрать резюме, если селектор виден без поля письма."""
        try:
            selector = await page_utils.first_visible(
                page.locator('div[data-qa="resume-selector"]')
            )
        except Exception:
            selector = None
        if selector is None:
            return False

        radio = page.locator(f'input[type="radio"][value="{resume_id}"]')
        chosen = await page_utils.first_visible(radio)
        if chosen is None:
            radio = page.locator('input[type="radio"][name="resume"]')
            chosen = await page_utils.first_visible(radio)
        if chosen is None:
            return False
        await self._safe_click(chosen, "выбор резюме")
        return True

    async def _detect_post_click_state(self, page, resume_id: str | None = None,
                                       resume_state: dict | None = None):
        if await self._is_test_modal(page):
            return ("test", None)
        if await self._is_other_country_modal(page):
            return ("country", None)
        attach_btn = await self._find_attach_button(page)
        if attach_btn is not None:
            return ("attach", attach_btn)
        if await self._has_success_marker(page):
            return ("success", None)
        field = await self._locate_letter_field(page)
        if field is not None:
            return ("letter_field", field)
        if (
            resume_id
            and resume_state is not None
            and not resume_state.get("tried")
            and await self._select_resume_if_needed(page, resume_id)
        ):
            resume_state["tried"] = True
            field = await self._locate_letter_field(page)
            if field is not None:
                return ("letter_field", field)
        if await self._is_login_required(page):
            return ("login", None)
        code = await self._get_error_code(page)
        if code:
            return ("error", code)
        if await self._has_error_notification(page):
            return ("error", None)
        if await self._is_already_responded(page):
            return ("already", None)
        return None

    async def _wait_for_submit_outcome(self, page):
        async def _probe():
            if await self._is_test_modal(page):
                return ResponseStatus.TEST_REQUIRED
            if await self._has_success_marker(page):
                return ResponseStatus.SUCCESS
            if await self._is_login_required(page):
                return ResponseStatus.AUTH_REQUIRED
            code = await self._get_error_code(page)
            if code:
                return self._status_from_error_code(code) or ResponseStatus.FAILED
            if await self._has_error_notification(page):
                return ResponseStatus.FAILED
            return None

        return await page_utils.poll_until(
            _probe,
            timeout=SUBMIT_OUTCOME_WAIT_SECONDS,
            interval=POLL_INTERVAL_SECONDS,
        )

    async def _submit_letter(self, page, letter_field, message: str) -> ResponseStatus:
        logger.debug("🔬 [diag] заполняем поле письма")
        try:
            await self._fill_letter_field(letter_field, message)
        except Exception as e:
            logger.error(f"❌ Не удалось заполнить поле: {e}")
            return ResponseStatus.FAILED

        submit_button = await self._find_submit_button(page)
        if submit_button is None:
            if await self._has_success_marker(page):
                return ResponseStatus.SUCCESS
            logger.warning("❌ Кнопка отправки не найдена")
            return ResponseStatus.FAILED

        logger.debug("🔬 [diag] клик отправки")
        clicked = await self._safe_click(submit_button, "«Отправить отклик»", timeout=4000)
        if not clicked:
            logger.warning("⚠️ Клик по кнопке отправки не сработал")

        status = await self._wait_for_submit_outcome(page)
        if status is not None:
            return status

        await self._dump_page_debug(page, "unclear_result")
        return ResponseStatus.OUTCOME_UNKNOWN

    async def _respond_to_vacancy(
            self, vacancy_url: str, resume_id: str, message: str, context: BrowserContext
    ) -> ResponseStatus:
        page = None
        try:
            try:
                page = await asyncio.wait_for(context.new_page(), timeout=15)
            except asyncio.TimeoutError:
                logger.error("❌ Таймаут context.new_page() — Chromium мёртв")
                raise TransientResponseError("timeout context.new_page()") from None

            logger.info(f"➡️ Переход: {vacancy_url}")
            await page.goto(vacancy_url, wait_until="domcontentloaded", timeout=60000)
            await self._handle_dialogs(page)

            # --- Проверка авторизации ---
            logged_in = await self._is_logged_in(page, timeout=AUTH_WAIT_SECONDS)
            if logged_in is False:
                logger.error("❌ Пользователь НЕ авторизован (cookies устарели?)")
                await self._dump_page_debug(page, "not_logged_in")
                return ResponseStatus.AUTH_REQUIRED
            if logged_in is None:
                # Гадать нельзя: если сессия истекла, а вёрстка не показала
                # форму логина, отклик уйдёт «в никуда» и станет терминальным
                # outcome_unknown — вакансия и квота сгорят. Поэтому это
                # транзиентный сбой: один повтор, затем failed, а серия из 3
                # подряд останавливает аккаунт (см. AccountWorker._do_response).
                await self._dump_page_debug(page, "auth_undetermined")
                raise AuthUndeterminedError(
                    "не удалось определить статус авторизации"
                )
            logger.debug("🔬 [diag] авторизация OK")

            # --- Состояние страницы до клика ---
            state = await page_utils.poll_until(
                lambda: self._detect_pre_response_state(page),
                timeout=PRE_RESPONSE_WAIT_SECONDS,
                interval=POLL_INTERVAL_SECONDS,
            )
            if state is None:
                if await self._is_already_responded(page):
                    return ResponseStatus.ALREADY_RESPONDED
                logger.warning("❌ Кнопка отклика не найдена")
                await self._dump_page_debug(page, "no_respond_button")
                return ResponseStatus.FAILED

            kind = state[0]
            if kind == "attach":
                logger.debug("🔬 [diag] есть кнопка 'Приложить' → _attach_cover_letter")
                return await self._attach_cover_letter(page, message)
            if kind == "archived":
                logger.info("📦 Вакансия в архиве — пропускаем")
                return ResponseStatus.ARCHIVED
            if kind == "login_required":
                logger.warning("🔐 HH запросил авторизацию — пропускаем вакансию")
                await self._dump_page_debug(page, "login_required")
                return ResponseStatus.AUTH_REQUIRED
            if kind == "already_responded":
                return ResponseStatus.ALREADY_RESPONDED

            _, sel, respond_button = state
            logger.info(f"✅ Кнопка отклика: {sel}")

            # --- Клик по кнопке отклика (ограниченный, с JS-fallback) ---
            logger.debug("🔬 [diag] кликаем по кнопке отклика...")
            clicked = await self._safe_click(
                respond_button, "«Откликнуться»", timeout=4000
            )
            if not clicked:
                logger.error("❌ Клик по кнопке отклика не удался")
                await self._dump_page_debug(page, "respond_click_failed")
                return ResponseStatus.FAILED
            logger.debug("🔬 [diag] клик завершён")

            # --- Ждём исход/модалку вместо фиксированного sleep(3) ---
            resume_state: dict = {}
            state = None
            for _ in range(3):
                state = await page_utils.poll_until(
                    lambda: self._detect_post_click_state(
                        page, resume_id, resume_state
                    ),
                    timeout=POST_CLICK_WAIT_SECONDS,
                    interval=POLL_INTERVAL_SECONDS,
                )
                if state is None:
                    break
                kind = state[0]
                if kind == "country":
                    country_result = await self._handle_other_country_modal(page)
                    logger.debug(f"🔬 [diag] 'другая страна': {country_result}")
                    if country_result == 'skipped':
                        return ResponseStatus.OTHER_COUNTRY
                    # 'proceed' — ждём следующий шаг после подтверждения модалки.
                    continue
                break

            if state is None:
                if await self._is_already_responded(page):
                    return ResponseStatus.ALREADY_RESPONDED
                if await self._has_success_marker(page):
                    return ResponseStatus.SUCCESS
                logger.warning("❌ Ни поля письма, ни признаков успеха")
                await self._dump_page_debug(page, "no_field_no_success")
                return ResponseStatus.OUTCOME_UNKNOWN

            kind = state[0]
            if kind == "test":
                await self._dump_page_debug(page, "test_modal")
                return ResponseStatus.TEST_REQUIRED
            if kind == "login":
                logger.warning("🔐 HH запросил авторизацию после клика")
                await self._dump_page_debug(page, "login_required_after_click")
                return ResponseStatus.AUTH_REQUIRED
            if kind == "attach":
                return await self._attach_cover_letter(page, message)
            if kind == "success":
                return ResponseStatus.SUCCESS
            if kind == "already":
                return ResponseStatus.ALREADY_RESPONDED
            if kind == "error":
                code = state[1]
                status = self._status_from_error_code(code) or ResponseStatus.FAILED
                logger.warning(f"❌ Ошибка отклика hh.ru: code={code!r} → {status}")
                if status == ResponseStatus.FAILED:
                    await self._dump_page_debug(page, "response_error")
                return status
            if kind == "letter_field":
                return await self._submit_letter(page, state[1], message)

            logger.warning(f"❓ Неизвестное состояние после клика: {kind}")
            return ResponseStatus.FAILED

        except Exception as e:
            if is_permanent_response_error(e):
                # Селектор/код: повтор не поможет — закрываем вакансию failed.
                logger.error(f"💥 Постоянная ошибка отклика на {vacancy_url}: {e}")
                return ResponseStatus.FAILED
            logger.error(f"💥 Ошибка при отклике на {vacancy_url}: {e}")
            # Не терминальный failed: пусть воркер повторит в пределах
            # MAX_RESPONSE_ATTEMPTS (pending → reclaim по TTL).
            raise TransientResponseError(str(e)) from e
        finally:
            if page is not None:
                await page.close()
