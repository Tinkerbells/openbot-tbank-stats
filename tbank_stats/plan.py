from datetime import date
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .zenmoney import ZenMoneyError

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


def load_plan(path: Path) -> Plan:
    try:
        return Plan.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return Plan()
    except OSError:
        raise ZenMoneyError('Не удалось прочитать файл финансового плана.') from None
    except ValidationError as error:
        fields = sorted({'.'.join(str(part) for part in item['loc']) or 'файл'
                         for item in error.errors(include_input=False)})
        raise ZenMoneyError('Проверьте значения в plan.json по образцу: ' + ', '.join(fields)) from None
