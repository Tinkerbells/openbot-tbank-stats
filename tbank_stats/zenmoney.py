import asyncio
import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

MCP_URL = 'https://api.zenmoney.app/mcp'
TOKEN_FILE = Path.home() / '.openbot-tbank-stats' / 'zenmoney.token'
TRANSFER_CATEGORIES = {'перевод', 'переводы', 'перевод между счетами', 'внутренний перевод', 'transfers'}
DEADLINE = 30


class ZenMoneyError(RuntimeError):
    """ZenMoney MCP refused the request or returned an unusable answer."""


@dataclass(frozen=True)
class Transaction:
    day: str
    currency: str
    amount_minor: int
    category: str
    transfer: bool
    identity: str = ''


@dataclass(frozen=True)
class Snapshot:
    transactions: tuple[Transaction, ...]
    data_as_of: str | None
    main_currency: str


def load_token() -> str:
    token = os.environ.get('ZENMONEY_TOKEN', '').strip()
    if not token:
        try:
            token = TOKEN_FILE.read_text(encoding='utf-8').strip()
        except FileNotFoundError:
            raise ZenMoneyError(
                'Нет токена Дзен-мани. Отправьте /mcp_token боту @zenmoneybot и сохраните ответ '
                f'в {TOKEN_FILE} (права 600) или в переменную ZENMONEY_TOKEN.'
            ) from None
        except OSError:
            raise ZenMoneyError('Не удалось прочитать файл токена Дзен-мани.') from None
    if re.search(r'\s', token):
        raise ZenMoneyError('Токен Дзен-мани содержит пробелы или переводы строк. Сохраните только сам токен.')
    return token


def _unwrap(result: Any) -> Any:
    if getattr(result, 'isError', False):
        text = ' '.join(getattr(block, 'text', '') for block in result.content).strip()
        raise ZenMoneyError(text or 'Дзен-мани вернул ошибку без описания.')
    if getattr(result, 'structuredContent', None) is not None:
        return result.structuredContent
    for block in result.content:
        text = getattr(block, 'text', None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {'text': text}
    raise ZenMoneyError('Дзен-мани вернул пустой ответ.')


def _records(payload: Any, keys: tuple[str, ...]) -> list[dict]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in (*keys, 'data', 'result', 'items', 'results', 'rows'):
            nested = payload.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
            if isinstance(nested, dict):
                return _records(nested, keys)
    return []


def _date_args(schema: dict | None, start: date, end: date) -> dict[str, str]:
    properties = (schema or {}).get('properties', {})
    names = list(properties)

    def pick(*needles: str, avoid: tuple[str, ...] = ()) -> str | None:
        for name in names:
            low = name.lower()
            if any(needle in low for needle in needles) and not any(word in low for word in avoid):
                return name
        return None

    arguments: dict[str, str] = {}
    first = pick('from', 'start', 'since')
    last = pick('to', 'end', 'until', avoid=('from', 'start'))
    if first:
        arguments[first] = start.isoformat()
    if last:
        arguments[last] = end.isoformat()
    return arguments


def _day(value: Any) -> str | None:
    if isinstance(value, (int, float)) and value > 10**11:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date().isoformat()
    text = str(value or '').strip()
    match = re.match(r'^\d{4}-\d{2}-\d{2}', text)
    return match.group(0) if match else None


def _currency(value: Any) -> str | None:
    code = str(value or '').strip().upper()
    if code in {'RUR', '₽'}:
        return 'RUB'
    return code if re.fullmatch(r'[A-Z]{3}', code) else None


def _minor(value: Any) -> int | None:
    if value is None or value == '':
        return None
    try:
        amount = Decimal(str(value).replace(' ', '').replace('\u00a0', '').replace(',', '.'))
    except (InvalidOperation, ValueError):
        return None
    return int((amount * 100).to_integral_value())


def _title(value: Any, titles: dict[str, str]) -> str:
    if isinstance(value, dict):
        return str(value.get('title') or value.get('name') or '').strip()
    if isinstance(value, list):
        names = [name for name in (_title(item, titles) for item in value) if name]
        return ', '.join(names)
    text = str(value or '').strip()
    return titles.get(text, text)


def _category(raw: dict, titles: dict[str, str]) -> str:
    value = raw.get('category') or raw.get('tag') or raw.get('categoryName') or raw.get('tagName')
    category = ' '.join(_title(value, titles).split())
    return category if category and category.isprintable() else 'Без категории'


def _transaction(raw: dict, titles: dict[str, str], default_currency: str) -> Transaction | None:
    day = _day(raw.get('date') or raw.get('datetime') or raw.get('time'))
    if not day or raw.get('deleted'):
        return None
    currency = (_currency(raw.get('currency')) or _currency(raw.get('instrument'))
                or _currency(raw.get('outcomeCurrency')) or default_currency)
    outcome = _minor(raw.get('outcome'))
    income = _minor(raw.get('income'))
    if outcome is None and income is None:
        amount = _minor(raw.get('amount'))
        if amount is None:
            return None
        if raw.get('type') in {'expense', 'outcome'}:
            amount = -abs(amount)
        outcome, income = max(0, -amount), max(0, amount)
    outcome, income = abs(outcome or 0), abs(income or 0)
    amount = income - outcome
    if amount == 0:
        return None
    category = _category(raw, titles)
    transfer = bool(
        raw.get('transfer') or raw.get('transferId') or raw.get('isTransfer') or raw.get('counterTransfer')
        or str(raw.get('type', '')).lower() in {'transfer', 'перевод'}
        or category.casefold() in TRANSFER_CATEGORIES
        or (outcome and income and outcome == income and category == 'Без категории')
    )
    return Transaction(day, currency, amount, category, transfer)


def _sync_day(accounts: Any) -> str | None:
    days = []
    for account in _records(accounts, ('accounts',)):
        for key in ('lastSync', 'lastSyncAt', 'syncDate', 'syncedAt', 'updatedAt', 'balanceDate'):
            day = _day(account.get(key))
            if day:
                days.append(day)
                break
    return max(days) if days else None


def _session_error(error: BaseException) -> ZenMoneyError:
    text = str(error)
    if '401' in text:
        return ZenMoneyError('Дзен-мани отклонил токен. Получите новый через /mcp_token у @zenmoneybot.')
    if '403' in text:
        return ZenMoneyError('У аккаунта Дзен-мани нет активной подписки для MCP.')
    return ZenMoneyError('Не удалось подключиться к Дзен-мани. Проверьте интернет и подписку.')


async def fetch_snapshot(start: date, end: date, token: str | None = None) -> Snapshot:
    token = token or load_token()
    headers = {'Authorization': f'Bearer {token}'}
    try:
        async with streamablehttp_client(MCP_URL, headers=headers, timeout=DEADLINE) as (read, write, _):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), DEADLINE)
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                missing = {'list_transactions', 'list_accounts', 'list_categories'} - tools.keys()
                if missing:
                    raise ZenMoneyError('Дзен-мани не предоставил инструменты: ' + ', '.join(sorted(missing)))
                arguments = _date_args(tools['list_transactions'].inputSchema, start, end)
                transactions = _unwrap(await session.call_tool('list_transactions', arguments))
                accounts = _unwrap(await session.call_tool('list_accounts', {}))
                categories = _unwrap(await session.call_tool('list_categories', {}))
    except ZenMoneyError:
        raise
    except BaseException as error:
        if isinstance(error, (KeyboardInterrupt, SystemExit)):
            raise
        raise _session_error(error) from None
    titles = {}
    for category in _records(categories, ('categories', 'tags')):
        identifier = str(category.get('id') or '').strip()
        title = str(category.get('title') or category.get('name') or '').strip()
        if identifier and title:
            titles[identifier] = title
    default_currency = _currency(_records(accounts, ('accounts',))[0].get('instrument')
                                 if _records(accounts, ('accounts',)) else None) or 'RUB'
    days = []
    parsed = []
    for raw in _records(transactions, ('transactions',)):
        if (day := _day(raw.get('date'))) and start.isoformat() <= day <= end.isoformat():
            days.append(day)
        transaction = _transaction(raw, titles, default_currency)
        if transaction and start.isoformat() <= transaction.day <= end.isoformat():
            parsed.append(transaction)
    if days and not parsed:
        raise ZenMoneyError('Не удалось разобрать операции Дзен-мани. Запустите tbank-stats check.')
    return Snapshot(tuple(parsed), _sync_day(accounts), default_currency)


def describe_tools() -> dict:
    """Diagnostics: live tool schemas and a tiny sample, for `tbank-stats check`."""
    token = load_token()

    async def probe():
        headers = {'Authorization': f'Bearer {token}'}
        async with streamablehttp_client(MCP_URL, headers=headers, timeout=DEADLINE) as (read, write, _):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), DEADLINE)
                tools = await session.list_tools()
                sample = await session.call_tool('list_transactions', _date_args(
                    next((tool.inputSchema for tool in tools.tools if tool.name == 'list_transactions'), None),
                    date.today(), date.today()))
                return {
                    'tools': [{'name': tool.name, 'input': tool.inputSchema} for tool in tools.tools],
                    'sample': _unwrap(sample),
                }

    try:
        return asyncio.run(probe())
    except ZenMoneyError:
        raise
    except BaseException as error:
        raise _session_error(error) from None
