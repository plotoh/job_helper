#!/usr/bin/env python3
with open('docs/DEPLOY.md', 'r', encoding='utf-8') as f:
    content = f.read()

old = '    Ожидается `0006_parsing_log_drift`.\n\n## Что делает миграция `0006_parsing_log_drift`'
new = '''    Ожидается `0007_migrate_auth_to_auth_required`.

## Что делает миграция `0007_migrate_auth_to_auth_required`

Мигрирует старые значения `error_type='auth'` в `error_type='auth_required'`
в таблице `response_errors` для единого канонического enum `error_type`:
`network`, `auth_required`, `layout_drift`, `response_failed`, `unconfirmed`, `exception`.
Старые записи с `auth` обновляются; новые записи используют `auth_required`.
`downgrade` выполняет обратное преобразование `auth_required` -> `auth`.

## Что делает миграция `0006_parsing_log_drift`'''

if old in content:
    content = content.replace(old, new)
    with open('docs/DEPLOY.md', 'w', encoding='utf-8') as f:
        f.write(content)
    print('Updated successfully')
else:
    print('Pattern not found')
    # Let's find what's actually there
    idx = content.find('Ожидается')
    if idx >= 0:
        print(repr(content[idx:idx+100]))
