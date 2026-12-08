from calendar import monthrange
from datetime import date
from pathlib import Path

from .plan import CreditCard, MonthlyPlan, Plan, load_plan
from .zenmoney import Snapshot, ZenMoneyError


def totals(snapshot: Snapshot, start: date, end: date, top: int) -> dict:
    totals: dict[str, dict] = {}
    for operation in snapshot.transactions:
        if not start.isoformat() <= operation.day <= end.isoformat():
            continue
        entry = totals.setdefault(operation.currency, {
            'expenses_minor': 0, 'income_minor': 0, 'transfers_out_minor': 0,
            'transfers_in_minor': 0, 'operation_count': 0, 'top_categories': [],
        })
        entry['operation_count'] += 1
        outgoing, incoming = max(0, -operation.amount_minor), max(0, operation.amount_minor)
        if operation.transfer:
            entry['transfers_out_minor'] += outgoing
            entry['transfers_in_minor'] += incoming
            continue
        entry['expenses_minor'] += outgoing
        entry['income_minor'] += incoming
        if outgoing:
            entry['top_categories'].append({'category': operation.category, 'expenses_minor': outgoing})
    for entry in totals.values():
        merged: dict[str, int] = {}
        for category in entry['top_categories']:
            merged[category['category']] = merged.get(category['category'], 0) + category['expenses_minor']
        entry['top_categories'] = [{'category': name, 'expenses_minor': amount}
                                   for name, amount in sorted(merged.items(), key=lambda pair: (-pair[1], pair[0]))]
        del entry['top_categories'][top:]
        entry['net_minor'] = entry['income_minor'] - entry['expenses_minor']
    return totals


def summary(snapshot: Snapshot, start: date, end: date, top: int = 10) -> dict:
    return {'start': start.isoformat(), 'end': end.isoformat(), 'source': 'zenmoney',
            'data_as_of': snapshot.data_as_of, 'main_currency': snapshot.main_currency,
            'currencies': totals(snapshot, start, end, top)}


def _credit_status(card: CreditCard, as_of: date) -> dict:
    status = card.model_dump(mode='json')
    status['snapshot_age_days'] = (as_of - card.updated_on).days
    status['days_until_due'] = (card.due_on - as_of).days if card.minimum_due_minor else None
    if status['snapshot_age_days'] < 0:
        raise ZenMoneyError('Дата обновления данных кредитки позже даты отчёта.')
    return status


def _budget_status(plan: MonthlyPlan, as_of: date, spent: int, fresh: bool) -> dict:
    ceiling = plan.expected_income_minor - plan.credit_payment_target_minor - plan.reserve_minor
    remaining = ceiling - spent
    days = monthrange(as_of.year, as_of.month)[1] - as_of.day
    return {
        **plan.model_dump(), 'spending_ceiling_minor': ceiling,
        'recorded_expenses_minor': spent, 'days_after_today': days,
        'remaining_minor': remaining if fresh else None,
        'per_day_from_tomorrow_minor': max(0, remaining) // days if days and fresh else None,
    }


def evening(snapshot: Snapshot, plan_path: Path, as_of: date) -> dict:
    plan: Plan = load_plan(plan_path)
    today = as_of.isoformat()
    fresh = snapshot.data_as_of is not None and snapshot.data_as_of >= today
    month = plan.monthly_budget
    card = _credit_status(plan.credit_card, as_of) if plan.credit_card else None
    budget = None
    if month is not None and month.month == as_of.strftime('%Y-%m'):
        spent = totals(snapshot, as_of.replace(day=1), as_of, 3).get('RUB', {}).get('expenses_minor', 0)
        budget = _budget_status(month, as_of, spent, fresh)
    if card is not None and card['days_until_due'] is not None and card['days_until_due'] <= 3:
        action = 'verify_minimum_payment'
    elif not fresh:
        action = 'refresh_zenmoney_sync'
    elif card is None:
        action = 'record_credit_card_snapshot'
    elif budget is None:
        action = 'set_current_month_budget'
    elif budget['remaining_minor'] < 0:
        action = 'review_nonessential_spending'
    elif card['minimum_due_minor'] and card['due_on'][:7] == month.month and (
            card['minimum_due_minor'] > budget['credit_payment_target_minor']):
        action = 'reserve_required_minimum'
    elif card['debt_minor']:
        action = 'review_credit_payment_target'
    else:
        action = 'stay_within_planned_ceiling'
    return {
        'as_of': today, 'source': 'zenmoney', 'data_as_of': snapshot.data_as_of,
        'confirmed_today': fresh, 'main_currency': snapshot.main_currency,
        'today': totals(snapshot, as_of, as_of, 3),
        'month': totals(snapshot, as_of.replace(day=1), as_of, 3),
        'monthly_budget': budget, 'credit_card': card, 'next_action': action,
    }
