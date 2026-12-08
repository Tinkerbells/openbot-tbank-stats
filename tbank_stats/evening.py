from calendar import monthrange
from datetime import date
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .ledger import evening_operations
from .statement import StatementError

Money = Annotated[int, Field(strict=True, ge=0, le=10**12)]


class PlanModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CreditCard(PlanModel):
    updated_on: date
    debt_minor: Money
    minimum_due_minor: Money
    due_on: date | None

    @model_validator(mode='after')
    def validate_minimum(self):
        if self.minimum_due_minor > self.debt_minor:
            raise ValueError('minimum exceeds debt')
        if self.minimum_due_minor and self.due_on is None:
            raise ValueError('due date is required for a minimum payment')
        return self


class MonthlyPlan(PlanModel):
    month: Annotated[str, Field(pattern=r'^\d{4}-(0[1-9]|1[0-2])$')]
    expected_income_minor: Money
    credit_payment_target_minor: Money
    reserve_minor: Money


class Plan(PlanModel):
    monthly_budget: MonthlyPlan | None = None
    credit_card: CreditCard | None = None


def _load_plan(path: Path) -> Plan:
    try:
        return Plan.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return Plan()
    except OSError:
        raise StatementError('Не удалось прочитать файл финансового плана.') from None
    except ValidationError as error:
        fields = sorted({'.'.join(str(part) for part in item['loc']) or 'файл'
                         for item in error.errors(include_input=False)})
        raise StatementError('Проверьте значения в plan.json по образцу: ' + ', '.join(fields)) from None


def _credit_status(card: CreditCard, as_of: date) -> dict:
    status = card.model_dump(mode='json')
    status['snapshot_age_days'] = (as_of - card.updated_on).days
    status['days_until_due'] = (card.due_on - as_of).days if card.minimum_due_minor else None
    if status['snapshot_age_days'] < 0:
        raise StatementError('Дата обновления данных кредитки позже даты отчёта.')
    return status


def _budget_status(plan: MonthlyPlan, as_of: date, spent: int, confirmed: bool) -> dict:
    spending_ceiling = plan.expected_income_minor - plan.credit_payment_target_minor - plan.reserve_minor
    remaining = spending_ceiling - spent
    days = monthrange(as_of.year, as_of.month)[1] - as_of.day
    return {
        **plan.model_dump(), 'spending_ceiling_minor': spending_ceiling,
        'recorded_expenses_minor': spent, 'days_after_today': days,
        'remaining_minor': remaining if confirmed else None,
        'per_day_from_tomorrow_minor': max(0, remaining) // days if days and confirmed else None,
    }


def evening_report(db: Path, plan_path: Path, as_of: date) -> dict:
    operations = evening_operations(db, as_of)
    plan = _load_plan(plan_path)
    confirmed = operations['confirmed_month_to_date']
    month = plan.monthly_budget
    budget_is_current = month is not None and month.month == as_of.strftime('%Y-%m')
    card = _credit_status(plan.credit_card, as_of) if plan.credit_card else None
    budget = None
    if budget_is_current:
        spent = operations['month'].get('RUB', {}).get('expenses_minor', 0)
        budget = _budget_status(month, as_of, spent, confirmed)
    if card is not None and card['days_until_due'] is not None and card['days_until_due'] <= 3:
        action = 'verify_minimum_payment'
    elif not confirmed:
        action = 'refresh_bank_export'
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
    return {'as_of': as_of.isoformat(), **operations,
            'monthly_budget': budget, 'credit_card': card, 'next_action': action}
