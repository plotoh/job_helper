# app/hh_client/hh_response.py
"""Фасад сервиса отклика на вакансию.

Детекторы состояний вынесены в `response_states`, действия — в
`response_actions`, исключения и классификация ошибок — в `response_errors`,
отладочные дампы — в `debug_dump`, селекторы — в пакет `selectors`.
"""
import asyncio
import logging

from playwright.async_api import BrowserContext

from app.hh_client import debug_dump, page_utils, response_actions, response_states
from app.hh_client.error_types import ResponseErrorType
from app.hh_client.interfaces import IResponseService
from app.hh_client.layout_drift import RESPONSE_LAYOUT_DRIFT_DEFAULT_DETAILS
from app.hh_client.response_errors import (
    AuthUndeterminedError,
    TransientResponseError,
    is_permanent_response_error,
    status_from_error_code,
)
from app.hh_client.response_result import ResponseResult
from app.hh_client.response_status import ResponseStatus
from app.hh_client.response_timing import (
    ATTACH_OUTCOME_WAIT_SECONDS,
    AUTH_WAIT_SECONDS,
    POLL_INTERVAL_SECONDS,
    POST_CLICK_WAIT_SECONDS,
    PRE_RESPONSE_WAIT_SECONDS,
    SUBMIT_OUTCOME_WAIT_SECONDS,
)
from app.hh_client.selectors.response import (
    ALREADY_RESPONDED_ERROR_CODES,
    ALREADY_RESPONDED_SELECTORS,
    ALREADY_RESPONDED_TEXT_PATTERNS,
    ARCHIVED_SELECTORS,
    ARCHIVED_TEXT_PATTERNS,
    ATTACH_LETTER_SELECTOR,
    ATTACH_LETTER_SELECTORS,
    ERROR_CODE_SELECTOR,
    ERROR_NOTIFICATION_SELECTORS,
    GUEST_FORM_FALLBACK_MARKERS,
    GUEST_MARKERS,
    IFRAME_SELECTOR,
    LETTER_FIELD_SELECTORS,
    LOGGED_IN_DOM_FALLBACK_MARKERS,
    LOGGED_IN_MARKERS,
    LOGIN_FORM_SELECTORS,
    OTHER_COUNTRY_CANCEL_SELECTORS,
    OTHER_COUNTRY_CONFIRM_SELECTORS,
    OTHER_COUNTRY_MODAL_SELECTORS,
    RESPOND_BUTTON_SELECTORS,
    RESUME_NAME_RADIO_SELECTOR,
    RESUME_SELECTOR,
    SUBMIT_POPUP_SELECTORS,
    SUCCESS_SELECTORS,
    SUCCESS_TEXT_PATTERNS,
    TEST_ERROR_CODES,
    TEST_INDICATORS,
)

logger = logging.getLogger(__name__)

__all__ = [
    "HHResponseService",
    "TransientResponseError",
    "AuthUndeterminedError",
    "is_permanent_response_error",
    "GUEST_MARKERS",
    "GUEST_FORM_FALLBACK_MARKERS",
    "LOGIN_FORM_SELECTORS",
    "LOGGED_IN_MARKERS",
    "LOGGED_IN_DOM_FALLBACK_MARKERS",
    "RESPOND_BUTTON_SELECTORS",
    "ATTACH_LETTER_SELECTOR",
    "ATTACH_LETTER_SELECTORS",
    "TEST_INDICATORS",
    "ERROR_CODE_SELECTOR",
    "TEST_ERROR_CODES",
    "ALREADY_RESPONDED_ERROR_CODES",
    "LETTER_FIELD_SELECTORS",
    "SUBMIT_POPUP_SELECTORS",
    "SUCCESS_SELECTORS",
    "SUCCESS_TEXT_PATTERNS",
    "ERROR_NOTIFICATION_SELECTORS",
    "ALREADY_RESPONDED_SELECTORS",
    "ALREADY_RESPONDED_TEXT_PATTERNS",
    "ARCHIVED_SELECTORS",
    "ARCHIVED_TEXT_PATTERNS",
    "OTHER_COUNTRY_MODAL_SELECTORS",
    "OTHER_COUNTRY_CONFIRM_SELECTORS",
    "OTHER_COUNTRY_CANCEL_SELECTORS",
    "IFRAME_SELECTOR",
    "RESUME_SELECTOR",
    "RESUME_NAME_RADIO_SELECTOR",
    "AUTH_WAIT_SECONDS",
    "PRE_RESPONSE_WAIT_SECONDS",
    "POST_CLICK_WAIT_SECONDS",
    "SUBMIT_OUTCOME_WAIT_SECONDS",
    "ATTACH_OUTCOME_WAIT_SECONDS",
    "POLL_INTERVAL_SECONDS",
]


class HHResponseService(IResponseService):
    _last_debug_screenshot: str | None = None
    _last_error_details: str = ""

    # ---------- Служебные ----------

    async def _handle_dialogs(self, page):
        await page_utils.handle_dialogs(page)

    async def _close_overlays(self, page):
        await response_actions.close_overlays(page)

    async def _probe_auth_state(self, page) -> bool | None:
        return await response_states.probe_auth_state(page)

    async def _is_logged_in(self, page, timeout: float = 0.0) -> bool | None:
        return await response_states.is_logged_in(page, timeout=timeout)

    async def _safe_click(
            self,
            locator,
            label: str = "element",
            timeout: int = page_utils.DEFAULT_CLICK_TIMEOUT_MS,
    ) -> bool:
        """Ограниченный клик с JS-fallback (см. page_utils.safe_click)."""
        return await page_utils.safe_click(locator, label, timeout=timeout)

    async def _dump_page_debug(self, page, tag: str):
        if hasattr(debug_dump, "last_dump_result"):
            debug_dump.last_dump_result = None
        screenshot_path = await debug_dump.dump_page_debug(page, tag, screenshot=True)
        if screenshot_path:
            self._last_debug_screenshot = screenshot_path
        dump_result = getattr(debug_dump, "last_dump_result", None)
        if dump_result is not None and getattr(dump_result, "artifacts", None):
            self._last_artifacts = list(dump_result.artifacts)

    # ---------- Детекторы ----------

    async def _has_visible_text_pattern(self, page, pattern: str) -> bool:
        return await response_states.has_visible_text_pattern(page, pattern)

    async def _find_attach_button(self, page):
        return await response_states.find_attach_button(page)

    async def _is_already_responded(self, page) -> bool:
        return await response_states.is_already_responded(page)

    async def _get_error_code(self, page) -> str | None:
        return await response_states.get_error_code(page)

    @staticmethod
    def _status_from_error_code(code: str | None) -> ResponseStatus | None:
        return status_from_error_code(code)

    async def _has_error_notification(self, page) -> bool:
        return await response_states.has_error_notification(page)

    async def _is_test_modal(self, page) -> bool:
        return await response_states.is_test_modal(page)

    async def _is_other_country_modal(self, page) -> bool:
        return await response_states.is_other_country_modal(page)

    async def _is_vacancy_archived(self, page) -> bool:
        return await response_states.is_vacancy_archived(page)

    async def _is_login_required(self, page) -> bool:
        return await response_states.is_login_required(page)

    async def _has_success_marker(self, page) -> bool:
        return await response_states.has_success_marker(page)

    async def _has_response_without_letter_marker(self, page) -> bool:
        return await response_states.has_response_without_letter_marker(page)

    async def _find_letter_field(self, page_or_frame):
        return await response_states.find_letter_field(page_or_frame)

    async def _check_iframe(self, page):
        return await response_states.check_iframe(page)

    async def _locate_letter_field(self, page):
        return await response_states.locate_letter_field(self, page)

    async def _fill_letter_field(self, letter_field, message: str) -> None:
        await response_actions.fill_letter_field(letter_field, message)

    # ---------- Обработка модалки «другая страна» ----------

    async def _handle_other_country_modal(self, page) -> str:
        return await response_actions.handle_other_country_modal(self, page)

    # ---------- Поиск кнопок ----------

    async def _find_submit_button(self, page, timeout: float = 3.0):
        return await response_actions.find_submit_button(page, timeout=timeout)

    # ---------- Прикладывание письма ----------

    async def _wait_for_attach_outcome(self, page):
        return await response_actions.wait_for_attach_outcome(self, page)

    async def _attach_cover_letter(self, page, message: str) -> ResponseStatus:
        return await response_actions.attach_cover_letter(self, page, message)

    async def _attach_and_verify(self, page, message: str) -> ResponseStatus:
        """Приложить письмо и подтвердить исход перезагрузкой страницы.

        Провал прикладывания (FAILED) и TEST_REQUIRED/AUTH_REQUIRED не
        переклассифицируются. SUCCESS/UNCONFIRMED (и легаси OUTCOME_UNKNOWN)
        подтверждаем фактическим состоянием вакансии после reload. Провал
        прикладывания никогда не превращается в WO_SOPROVOD: если после
        подтверждённого submit reload показал «без письма», это FAILED;
        неопределённость остаётся UNCONFIRMED.
        """
        status = await self._attach_cover_letter(page, message)
        if status not in (
            ResponseStatus.SUCCESS,
            ResponseStatus.UNCONFIRMED,
            ResponseStatus.OUTCOME_UNKNOWN,
        ):
            return status
        preserved = (
            status
            if status in (ResponseStatus.SUCCESS, ResponseStatus.UNCONFIRMED)
            else None
        )
        verified = await self._verify_and_dump(
            page,
            "unconfirmed_after_attach",
            preserved_status=preserved,
        )
        if status == ResponseStatus.SUCCESS and verified == ResponseStatus.WO_SOPROVOD:
            # Письмо не приложилось: это не успех с письмом и не wo_soprovod.
            return ResponseStatus.FAILED
        return verified

    # ---------- Основной метод ----------

    async def respond_to_vacancy(
            self, vacancy_url: str, resume_id: str, message: str, context: BrowserContext
    ) -> ResponseResult:
        """Отклик на вакансию. Возвращает статус вместе с контекстом попытки."""
        self._last_debug_screenshot = None
        self._last_error_details = ""
        self._last_artifacts = None
        try:
            raw = await self._respond_to_vacancy(vacancy_url, resume_id, message, context)
        except AuthUndeterminedError as e:
            logger.error("❓ Авторизация не определена: %s", e)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                error_type=ResponseErrorType.AUTH_UNKNOWN.value,
                details=str(e),
                transient=True,
                screenshot=self._last_debug_screenshot,
                artifacts=self._last_artifacts,
            )
        except TransientResponseError as e:
            logger.error("❌ Транзиентный сбой отклика: %s", e)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                error_type=ResponseErrorType.EXCEPTION.value,
                details=str(e),
                transient=True,
                screenshot=self._last_debug_screenshot,
                artifacts=self._last_artifacts,
            )
        try:
            status = ResponseStatus(raw)
        except ValueError:
            logger.error("❌ Неизвестный статус отклика: %r", raw)
            return ResponseResult(
                status=ResponseStatus.FAILED,
                raw_status=raw,
                error_type=ResponseErrorType.UNKNOWN_STATUS.value,
                details=f"unknown status: {raw!r}",
                screenshot=self._last_debug_screenshot,
                artifacts=self._last_artifacts,
            )
        if status == ResponseStatus.LAYOUT_DRIFT:
            return ResponseResult(
                status=status,
                error_type=ResponseErrorType.LAYOUT_DRIFT.value,
                details=(
                    self._last_error_details
                    or RESPONSE_LAYOUT_DRIFT_DEFAULT_DETAILS
                ),
                screenshot=self._last_debug_screenshot,
                artifacts=self._last_artifacts,
            )
        return ResponseResult(
            status=status,
            screenshot=self._last_debug_screenshot,
            artifacts=self._last_artifacts,
        )

    async def _detect_pre_response_state(self, page):
        return await response_states.detect_pre_response_state(self, page)

    async def _select_resume_if_needed(self, page, resume_id: str) -> bool:
        return await response_actions.select_resume_if_needed(self, page, resume_id)

    async def _detect_post_click_state(
            self, page, resume_id: str | None = None,
            resume_state: dict | None = None
    ):
        return await response_states.detect_post_click_state(
            self, page, resume_id, resume_state
        )

    async def _verify_post_click_outcome(self, page) -> ResponseStatus:
        return await response_states.verify_post_click_outcome(self, page)

    async def _verify_and_dump(
        self,
        page,
        dump_tag: str,
        *,
        preserved_status: ResponseStatus | None = None,
    ) -> ResponseStatus:
        """Верифицировать исход reload'ом; при UNCONFIRMED сохранить дамп.

        preserved_status — исход, уже полученный до перезагрузки:
        - ALREADY_RESPONDED после reload не понижает его (маркер мог не
          отрисоваться);
        - UNCONFIRMED может подтвердиться reload'ом до SUCCESS, но не
          превращается в WO_SOPROVOD;
        - подтверждённый WO_SOPROVOD не превращается в SUCCESS (например,
          если reload показал кнопку «Приложить письмо»).
        """
        verified = await self._verify_post_click_outcome(page)
        if preserved_status is not None:
            if verified == ResponseStatus.ALREADY_RESPONDED:
                logger.info(
                    "✅ Сохранён исход %s после reload "
                    "(на странице только already_responded)",
                    preserved_status,
                )
                verified = preserved_status
            elif (
                preserved_status == ResponseStatus.UNCONFIRMED
                and verified == ResponseStatus.WO_SOPROVOD
            ):
                verified = ResponseStatus.UNCONFIRMED
            elif (
                preserved_status == ResponseStatus.WO_SOPROVOD
                and verified == ResponseStatus.SUCCESS
            ):
                verified = ResponseStatus.WO_SOPROVOD
        if verified == ResponseStatus.UNCONFIRMED:
            await self._dump_page_debug(page, dump_tag)
        return verified

    async def _wait_for_submit_outcome(self, page):
        return await response_actions.wait_for_submit_outcome(self, page)

    async def _submit_letter(
            self, page, letter_field, message: str
    ) -> ResponseStatus:
        return await response_actions.submit_letter(self, page, letter_field, message)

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
                # неподтверждённым откликом — вакансия и квота сгорят. Поэтому
                # это транзиентный сбой: один повтор, затем failed, а серия из 3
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
                logger.error(
                    "🧩 Дрейф вёрстки: кнопка отклика не найдена (%s)",
                    vacancy_url,
                )
                self._last_error_details = (
                    "дрейф вёрстки: кнопка отклика не найдена"
                )
                await self._dump_page_debug(page, "layout_drift_no_respond_button")
                return ResponseStatus.LAYOUT_DRIFT

            kind = state[0]
            if kind == "wo_soprovod":
                logger.info("✅ Отклик без письма уже подтверждён hh.ru")
                return ResponseStatus.WO_SOPROVOD
            if kind == "attach":
                logger.debug("🔬 [diag] есть кнопка 'Приложить' → _attach_and_verify")
                return await self._attach_and_verify(page, message)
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
                # Ни попапа, ни маркера — проверяем фактическое состояние
                # вакансии перезагрузкой; неопределённость не считаем успехом.
                logger.info("🔎 Проверяем фактическое состояние после клика")
                return await self._verify_and_dump(
                    page, "unconfirmed_after_click"
                )

            kind = state[0]
            if kind == "test":
                await self._dump_page_debug(page, "test_modal")
                return ResponseStatus.TEST_REQUIRED
            if kind == "login":
                logger.warning("🔐 HH запросил авторизацию после клика")
                await self._dump_page_debug(page, "login_required_after_click")
                return ResponseStatus.AUTH_REQUIRED
            if kind == "attach":
                return await self._attach_and_verify(page, message)
            if kind == "success":
                # Маркер на текущей странице — ещё не подтверждение:
                # перезагружаем и проверяем фактическое состояние вакансии.
                return await self._verify_and_dump(
                    page,
                    "success_not_verified",
                    preserved_status=ResponseStatus.SUCCESS,
                )
            if kind == "wo_soprovod":
                # Явное подтверждение hh.ru, что отклик ушёл без письма:
                # подтверждаем reload'ом и не теряем при already_responded.
                return await self._verify_and_dump(
                    page,
                    "wo_soprovod_not_verified",
                    preserved_status=ResponseStatus.WO_SOPROVOD,
                )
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
                status = await self._submit_letter(page, state[1], message)
                if status in (
                    ResponseStatus.SUCCESS,
                    ResponseStatus.OUTCOME_UNKNOWN,
                ):
                    preserved = (
                        ResponseStatus.SUCCESS
                        if status == ResponseStatus.SUCCESS
                        else None
                    )
                    verified = await self._verify_and_dump(
                        page,
                        "unconfirmed_after_submit",
                        preserved_status=preserved,
                    )
                    if verified == ResponseStatus.WO_SOPROVOD:
                        # Письмо не ушло вместе с откликом — не успех с письмом
                        # и не wo_soprovod (это провал прикладывания письма).
                        return ResponseStatus.FAILED
                    return verified
                return status

            logger.warning(f"❓ Неизвестное состояние после клика: {kind}")
            return ResponseStatus.FAILED

        except Exception as e:
            if is_permanent_response_error(e):
                # Локатор не найден: это дрейф вёрстки, а не failed-попытка.
                logger.error(
                    "🧩 Дрейф вёрстки при отклике на %s: %s", vacancy_url, e
                )
                self._last_error_details = f"дрейф вёрстки: {e}"
                if page is not None:
                    await self._dump_page_debug(page, "response_layout_drift")
                return ResponseStatus.LAYOUT_DRIFT
            logger.error(f"💥 Ошибка при отклике на {vacancy_url}: {e}")
            # Не терминальный failed: пусть воркер повторит в пределах
            # MAX_RESPONSE_ATTEMPTS (pending → reclaim по TTL).
            raise TransientResponseError(str(e)) from e
        finally:
            if page is not None:
                await page.close()
