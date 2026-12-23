# app/web/schemas.py
"""Pydantic-модели запросов веб-API."""
from typing import Optional

from pydantic import BaseModel


class PauseRequest(BaseModel):
    duration_minutes: Optional[int] = None


class AccountCreate(BaseModel):
    id: int
    tg_username: str
    resume_id: str
    is_enabled: bool = True
    proxy_server: Optional[str] = None
    proxy_username: Optional[str] = None
    proxy_password: Optional[str] = None
    work_start_hour: Optional[int] = None
    work_start_minute: Optional[int] = None
    work_end_hour: Optional[int] = None
    work_end_minute: Optional[int] = None
    pause_count: Optional[int] = None
    pause_min_minutes: Optional[int] = None
    pause_max_minutes: Optional[int] = None
    min_gap_minutes: Optional[int] = None
    daily_limit_min: Optional[int] = None
    daily_limit_max: Optional[int] = None


class AccountUpdate(AccountCreate):
    id: int


class AccountSettingsUpdate(BaseModel):
    resume_id: str
    daily_limit: int


class SearchFilterCreate(BaseModel):
    name: str
    url: str
    is_active: bool = False


class SearchFilterUpdate(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    is_active: bool = False


class AccountAllocationSettingIn(BaseModel):
    account_id: int
    daily_limit: Optional[int] = None


class AllocationSettingsSaveRequest(BaseModel):
    secondary_allocation_percent: int
    tertiary_allocation_percent: int
    reserve_ttl_days: int
    accounts: list[AccountAllocationSettingIn] = []
    comment: Optional[str] = None
    actor: Optional[str] = None
