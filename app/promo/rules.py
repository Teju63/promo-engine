"""Rule schema (what marketing publishes as JSON) and its compiled, indexed form (what the engine reads).

A rule set is validated once, compiled once, and cached forever per version: rule sets are
immutable after creation, so a compiled version can never go stale.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

ITEM_KINDS = ("percent_off", "fixed_off", "buy_x_get_y", "bundle_price")
PER_UNIT_KINDS = ("percent_off", "fixed_off")


class TargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skus: list[str] = []
    categories: list[str] = []

    @model_validator(mode="after")
    def _non_empty(self):
        if not self.skus and not self.categories:
            raise ValueError("target needs at least one sku or category")
        return self


class ConditionsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nth_visit_in_month: int | None = Field(default=None, ge=1, le=100)


class LimitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    once_per_customer_days: int = Field(ge=1, le=366)


class _RuleBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    name: str = ""
    priority: int = 0
    group: str | None = None
    max_applications: int | None = Field(default=None, ge=1)
    conditions: ConditionsIn | None = None
    limit: LimitIn | None = None


def _percent_to_bp(v: float) -> int:
    bp = round(v * 100)
    if abs(bp - v * 100) > 1e-6 or not 0 < bp <= 10_000:
        raise ValueError("percent must be in (0, 100] with at most 2 decimals")
    return bp


class PercentOffIn(_RuleBase):
    type: Literal["percent_off"]
    target: TargetIn
    percent: float

    @field_validator("percent")
    @classmethod
    def _p(cls, v):
        _percent_to_bp(v)
        return v


class FixedOffIn(_RuleBase):
    type: Literal["fixed_off"]
    target: TargetIn
    amount: int = Field(gt=0)


class QtyTargetIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: TargetIn
    qty: int = Field(ge=1, le=6)


class BuyXGetYIn(_RuleBase):
    type: Literal["buy_x_get_y"]
    buy: QtyTargetIn
    get: QtyTargetIn


class BundlePriceIn(_RuleBase):
    type: Literal["bundle_price"]
    components: list[QtyTargetIn] = Field(min_length=1, max_length=4)
    bundle_price: int = Field(ge=0)


class OrderThresholdIn(_RuleBase):
    type: Literal["order_threshold"]
    min_subtotal: int = Field(ge=0)
    percent: float | None = None
    amount: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _one_effect(self):
        if (self.percent is None) == (self.amount is None):
            raise ValueError("order_threshold needs exactly one of percent or amount")
        if self.percent is not None:
            _percent_to_bp(self.percent)
        return self


RuleIn = Annotated[
    Union[PercentOffIn, FixedOffIn, BuyXGetYIn, BundlePriceIn, OrderThresholdIn],
    Field(discriminator="type"),
]
_RULES_ADAPTER = TypeAdapter(list[RuleIn])


# ---------------------------------------------------------------- compiled form


@dataclass(frozen=True)
class Target:
    skus: frozenset
    categories: frozenset

    def matches(self, sku: str, category: str) -> bool:
        return sku in self.skus or category in self.categories


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    priority: int
    group: str | None
    max_apps: int | None
    nth_visit: int | None
    limit_days: int | None
    target: Target | None = None            # percent_off / fixed_off
    percent_bp: int | None = None           # percent_off / order_threshold
    amount: int | None = None               # fixed_off / order_threshold
    buy: tuple | None = None                # (Target, qty)
    get: tuple | None = None                # (Target, qty)
    components: tuple = ()                  # ((Target, qty), ...)
    bundle_price: int | None = None
    min_subtotal: int | None = None

    @property
    def pref_key(self) -> tuple:
        """Canonical preference: higher priority first, then lower rule id. Used for every tie-break."""
        return (-self.priority, self.id)


@dataclass
class RuleSet:
    version: int
    rules: tuple[Rule, ...]
    by_sku: dict = field(default_factory=dict)        # sku -> [rule index]
    by_category: dict = field(default_factory=dict)   # category -> [rule index]
    order_rules: tuple = ()                           # indices of order_threshold rules

    def relevant(self, lines) -> list[Rule]:
        """Only rules that can touch this cart. 500 rules in the set, a handful evaluated."""
        idx = set(self.order_rules)
        for ln in lines:
            idx.update(self.by_sku.get(ln.sku, ()))
            idx.update(self.by_category.get(ln.category, ()))
        return sorted((self.rules[i] for i in idx), key=lambda r: r.pref_key)


def _target(t: TargetIn) -> Target:
    return Target(frozenset(t.skus), frozenset(t.categories))


def _compile_rule(r) -> Rule:
    common = dict(
        id=r.id, kind=r.type, priority=r.priority, group=r.group,
        max_apps=r.max_applications,
        nth_visit=r.conditions.nth_visit_in_month if r.conditions else None,
        limit_days=r.limit.once_per_customer_days if r.limit else None,
    )
    if r.type == "percent_off":
        return Rule(**common, target=_target(r.target), percent_bp=_percent_to_bp(r.percent))
    if r.type == "fixed_off":
        return Rule(**common, target=_target(r.target), amount=r.amount)
    if r.type == "buy_x_get_y":
        return Rule(**common, buy=(_target(r.buy.target), r.buy.qty), get=(_target(r.get.target), r.get.qty))
    if r.type == "bundle_price":
        comps = tuple((_target(c.target), c.qty) for c in r.components)
        return Rule(**common, components=comps, bundle_price=r.bundle_price)
    return Rule(**common, min_subtotal=r.min_subtotal,
                percent_bp=_percent_to_bp(r.percent) if r.percent is not None else None,
                amount=r.amount)


def validate_rules(raw: list) -> list:
    """Raises pydantic.ValidationError (or ValueError) on bad input. Returns parsed models."""
    parsed = _RULES_ADAPTER.validate_python(raw)
    ids = [r.id for r in parsed]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(f"duplicate rule ids: {dupes}")
    return parsed


def compile_ruleset(version: int, raw: list) -> RuleSet:
    rules = tuple(_compile_rule(r) for r in validate_rules(raw))
    rs = RuleSet(version=version, rules=rules)
    order_rules = []
    for i, r in enumerate(rules):
        if r.kind == "order_threshold":
            order_rules.append(i)
            continue
        targets = [r.target] if r.target else [t for t, _ in ([r.buy, r.get] if r.buy else r.components)]
        for t in targets:
            for s in t.skus:
                rs.by_sku.setdefault(s, []).append(i)
            for c in t.categories:
                rs.by_category.setdefault(c, []).append(i)
    rs.order_rules = tuple(order_rules)
    return rs
