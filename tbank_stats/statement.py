import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

MAX_BYTES = 16 * 1024 * 1024
COLUMNS = {
    'дата операции', 'статус', 'сумма операции', 'валюта операции',
    'сумма платежа', 'валюта платежа', 'категория', 'описание',
}
TRANSFER_CATEGORIES = {'перевод', 'переводы', 'перевод между счетами', 'внутренний перевод'}
SPACE = str.maketrans('', '', ' \u00a0\u202f')


class StatementError(ValueError):
    """The bank export could not be read without losing information."""


@dataclass(frozen=True)
class Operation:
    fingerprint: bytes
    day: str
    currency: str
    amount: int
    category: str
    transfer: bool


def _minor_units(value: str) -> int:
    value = value.strip().translate(SPACE).replace('−', '-').replace(',', '.')
    if not re.fullmatch(r'[+-]?[0-9]{1,10}(?:\.[0-9]{1,2})?', value):
        raise ValueError('некорректная сумма')
    whole, _, fraction = value.lstrip('+-').partition('.')
    magnitude = int(whole) * 100 + int(fraction.ljust(2, '0'))
    return -magnitude if value.startswith('-') else magnitude


def _timestamp(value: str) -> datetime:
    date, *time = value.split()
    if not time:
        return datetime.strptime(date, '%d.%m.%Y')
    if len(time) != 1:
        raise ValueError('некорректная дата операции')
    fmt = '%d.%m.%Y %H:%M:%S' if time[0].count(':') == 2 else '%d.%m.%Y %H:%M'
    return datetime.strptime(f'{date} {time[0]}', fmt)


def _currency(value: str) -> str:
    code = value.strip().upper()
    if code in {'RUR', '₽'}:
        return 'RUB'
    if not re.fullmatch(r'[A-Z]{3}', code):
        raise ValueError('некорректная валюта')
    return code


def _reader(text: str):
    stream = io.StringIO(text, newline='')
    for delimiter in (';', ','):
        stream.seek(0)
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        try:
            header = next((row for row in reader if any(cell.strip() for cell in row)), [])
        except csv.Error:
            continue
        columns = [' '.join(cell.casefold().split()) for cell in header]
        if COLUMNS <= set(columns) and len(columns) == len(set(columns)):
            return reader, columns
    raise StatementError('Не найдены колонки Т-Банка. Нужен CSV из раздела «Операции» для физлиц.')


def read_statement(path: Path) -> Iterator[Operation | None]:
    """Yield operations; None is a skipped non-OK or zero-value row."""
    with path.open('rb') as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise StatementError('Файл больше 16 МиБ. Выгрузите меньший период.')
    try:
        text = data.decode('utf-8-sig')
    except UnicodeDecodeError:
        if data.startswith(b'\xef\xbb\xbf'):
            raise StatementError('Повреждён CSV в кодировке UTF-8.') from None
        try:
            text = data.decode('cp1251')
        except UnicodeDecodeError:
            raise StatementError('Нужен CSV в UTF-8 или Windows-1251.') from None
    reader, columns = _reader(text)
    try:
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            if len(row) != len(columns):
                raise StatementError(f'Строка {reader.line_num}: не совпадает число колонок.')
            record = dict(zip(columns, row))
            if record['статус'].strip().upper() != 'OK':
                yield None
                continue
            try:
                yield _operation(record)
            except (ValueError, IndexError):
                raise StatementError(
                    f'Строка {reader.line_num}: неверная дата, сумма, валюта или категория.'
                ) from None
    except csv.Error:
        raise StatementError(f'Строка {reader.line_num}: повреждена структура CSV.') from None


def _operation(record: dict[str, str]) -> Operation | None:
    amount = _minor_units(record['сумма платежа'])
    if amount == 0:
        return None
    timestamp = _timestamp(record['дата операции'])
    currency = _currency(record['валюта платежа'])
    category = ' '.join(record['категория'].split()) or 'Без категории'
    if len(category) > 120 or not category.isprintable():
        raise ValueError('invalid category')
    identity = (
        timestamp.isoformat(), amount, currency, record.get('номер карты', '').strip(),
        _minor_units(record['сумма операции']), _currency(record['валюта операции']),
        ' '.join(record['описание'].split()),
    )
    digest = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).digest()
    return Operation(digest, timestamp.date().isoformat(), currency, amount, category,
                     category.casefold() in TRANSFER_CATEGORIES)
