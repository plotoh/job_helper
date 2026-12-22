"""Ручной сброс предохранителя дрейфа (selector_breaker).

Использование:
  python -m scripts.reset_selector_breaker --subsystem parsing --selector <name> --note "..." --confirm YES
  python -m scripts.reset_selector_breaker --subsystem response --all --note "..." --confirm YES

Сброс закрывает open-запись с аудитом (reset_at/reset_by/reset_note).
"""
from __future__ import annotations

import argparse
import asyncio
import getpass

from app.db.database import AsyncSessionLocal
from app.db.repositories.selector_breaker_repo import SelectorBreakerRepository


async def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--subsystem", choices=["parsing", "response"], required=True)
    parser.add_argument("--selector", help="Селектор для сброса")
    parser.add_argument("--all", action="store_true", help="Сбросить все open для подсистемы")
    parser.add_argument("--note", required=True, help="Причина/контекст ручного сброса")
    parser.add_argument("--confirm", required=True, help="Введите YES для подтверждения")
    parser.add_argument("--by", default=None, help="Кто сбрасывает (по умолчанию текущий пользователь)")
    args = parser.parse_args()

    if args.confirm != "YES":
        print("Отменено: требуется --confirm YES")
        return 2
    if not args.all and not args.selector:
        print("Укажите --selector или --all")
        return 2

    reset_by = args.by or getpass.getuser()
    async with AsyncSessionLocal() as session:
        repo = SelectorBreakerRepository(session)
        rows = await repo.reset_open(
            subsystem=args.subsystem,
            selector=args.selector,
            reset_by=reset_by,
            reset_note=args.note,
        )
    if not rows:
        print("Открытых предохранителей не найдено")
        return 1
    for row in rows:
        print(
            f"Сброшен breaker id={row.id} subsystem={row.subsystem} "
            f"selector={row.selector} by={row.reset_by}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
