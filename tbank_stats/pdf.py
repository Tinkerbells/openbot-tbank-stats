import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pdfplumber

from .zenmoney import Transaction, ZenMoneyError

PERIOD = re.compile(r'за период с (\d{2}\.\d{2}\.\d{4}) по (\d{2}\.\d{2}\.\d{4})')
GENERATED = re.compile(r'(\d{4})_(\d{2})_(\d{2})_(\d{2})_(\d{2})_(\d{2})')
DATE_LINE = re.compile(
    r'^(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?\s+'
    r'(\d{2}\.\d{2}\.\d{4})(?:\s+(\d{2}:\d{2}))?\s+'
    r'([-+]?\d[\d\s\u00a0]*[.,]\d{2})\s*₽?\s+'
    r'([-+]?\d[\d\s\u00a0]*[.,]\d{2})\s*₽?\s+(.*)$')
TIME_LINE = re.compile(r'^(\d{2}:\d{2})\s+(\d{2}:\d{2})(?:\s+(.*))?$')
SKIP = re.compile(r'^(₽|Дата|операции списания|АО «ТБанк»|АКЦИОНЕРНОЕ|РОССИЯ,|ТЕЛ\.|Исх\.|Справка о|Адрес|О продукте|Дата заключения|Номер договора|Номер лицевого|Сумма доступного)', re.I)
OWN_TRANSFER = ('перевод себе', 'внутренний перевод', 'перевод с договора', 'перевод между счетами',
                'снятие наличных', 'внесение наличных')


@dataclass(frozen=True)
class Statement:
    start: datetime
    end: datetime
    generated_at: datetime
    transactions: tuple[Transaction, ...]


def _minor(text: str) -> int:
    value = text.replace('\u00a0', '').replace(' ', '').replace(',', '.')
    whole, _, fraction = value.lstrip('+-').partition('.')
    magnitude = int(whole) * 100 + int(fraction.ljust(2, '0')[:2])
    return -magnitude if value.startswith('-') else magnitude


def _day(value: str) -> str:
    return datetime.strptime(value, '%d.%m.%Y').date().isoformat()


def _record(date: str, generated: datetime, amount: str, tail: str, description: list[str]) -> Transaction:
    card = ''
    match = re.search(r'\s(\d{4}|—)\s*$', tail)
    if match:
        card = '' if match.group(1) == '—' else match.group(1)
        tail = tail[:match.start()]
    text = ' '.join([tail, *description]).strip()
    text = re.sub(r'\s+', ' ', text).strip(' .;')
    merchant = re.sub(r'^Оплата в\s+', '', text, flags=re.I) or 'Без описания'
    merchant = merchant[:80]
    lowered = text.casefold()
    transfer = any(lowered.startswith(word) for word in OWN_TRANSFER)
    day = _day(date)
    identity = f'{day}|{_minor(amount)}|{card}|{text}'
    return Transaction(day, 'RUB', _minor(amount), merchant, transfer, identity)


def parse_text(text: str, generated: datetime) -> tuple[Transaction, ...]:
    transactions: list[Transaction] = []
    current: dict | None = None
    continuation: list[str] = []

    def flush() -> None:
        if current is not None and current.get('amount') is not None:
            transactions.append(_record(current['date'], generated, current['amount'],
                                        current['tail'], continuation))

    for raw in text.splitlines():
        line = ' '.join(raw.split())
        if not line:
            continue
        if line.startswith('Пополнения:'):
            flush()
            current = None
            break
        found = DATE_LINE.match(line)
        if found:
            flush()
            current = {'date': found.group(1), 'amount': found.group(6), 'tail': found.group(7)}
            continuation = []
            continue
        if current is None:
            continue
        clock = TIME_LINE.match(line)
        if clock:
            if clock.group(3):
                continuation.append(clock.group(3))
            continue
        if SKIP.match(line):
            continue
        continuation.append(line)
    flush()
    return tuple(transactions)


def read_pdf(path: Path) -> Statement:
    try:
        with pdfplumber.open(path) as pdf:
            pages = [page.extract_text() or '' for page in pdf.pages]
    except Exception:
        raise ZenMoneyError('Не удалось открыть PDF. Нужна выписка Т-Банка с текстовым слоем, не скан.') from None
    text = '\n'.join(pages)
    period = PERIOD.search(text)
    if not period:
        raise ZenMoneyError('Это не «Справка о движении средств» Т-Банка: не найден период выписки.')
    start = datetime.strptime(period.group(1), '%d.%m.%Y')
    end = datetime.strptime(period.group(2), '%d.%m.%Y')
    generated = end
    names = GENERATED.search(path.name)
    if names:
        generated = datetime(*map(int, names.groups()))
    transactions = parse_text(text, generated)
    if not transactions:
        raise ZenMoneyError('В PDF не найдено ни одной операции. Проверьте, что это справка о движении средств.')
    return Statement(start, end, generated, tuple(transactions))
