# app/hh_client/response_timing.py
"""Таймауты и интервалы опроса сценария отклика hh.ru."""

AUTH_WAIT_SECONDS = 5.0
PRE_RESPONSE_WAIT_SECONDS = 8.0
POST_CLICK_WAIT_SECONDS = 12.0
POLL_INTERVAL_SECONDS = 0.3
SUBMIT_OUTCOME_WAIT_SECONDS = 15.0
ATTACH_OUTCOME_WAIT_SECONDS = 10.0
# Ожидание появления поля письма после клика «Приложить письмо».
ATTACH_FIELD_WAIT_SECONDS = 8.0
# Короткое ожидание определённого состояния после reload (пост-клик верификация).
VERIFY_OUTCOME_WAIT_SECONDS = 3.0
