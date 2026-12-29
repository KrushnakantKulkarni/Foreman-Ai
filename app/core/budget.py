"""Durable admission at configured local prices. Historical usage is independent."""
import asyncio
import json
import logging
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.config import settings
from app.core.demo_access import require_demo_access
from app.db.models import BudgetReservation, FeatureFlag, User
from app.db.session import AsyncSessionLocal
from app.documents.ingestion import cleanup_resource, require_resource_capacity
from app.llm.pricing import PRICING_TABLE


logger = logging.getLogger(__name__)


class BudgetError(HTTPException):
    def __init__(self, code: str, status: int = 503):
        super().__init__(status, detail={"code": code})


class BudgetCleanupUnconfirmed(BudgetError):
    def __init__(self):
        super().__init__("budget_reservation_uncertain")


@dataclass(frozen=True)
class PaidOperation:
    user_id: UUID
    operation_id: UUID
    kind: str
    index: int = 0


_operation = ContextVar("paid_operation", default=None)


@contextmanager
def paid_stage(user_id, operation_id, kind):
    token = _operation.set(PaidOperation(user_id, operation_id, kind))
    try:
        yield
    finally:
        _operation.reset(token)


def current_operation(*kinds):
    operation = _operation.get()
    if operation is None or operation.kind not in kinds:
        raise BudgetError("budget_unavailable")
    return operation


def chat_counts(provider, model, payload):
    if type(payload) is not dict or payload.get("model") != model:
        return None
    usage = payload.get("usage")
    if type(usage) is not dict:
        return None
    if provider == "anthropic":
        if payload.get("service_tier") is not None or usage.get("service_tier") not in (None, "standard"):
            return None
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
        # Additional usage categories need their own approved pricing.
        if usage.keys() - {"input_tokens", "output_tokens", "cache_creation_input_tokens",
                           "cache_read_input_tokens", "service_tier", "cache_creation",
                           "inference_geo", "output_tokens_details", "speed"}:
            return None
        if usage.get("inference_geo", "global") != "global" or usage.get("speed", "standard") != "standard":
            return None
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            if key in usage and not (valid_count(usage[key]) and usage[key] == 0):
                return None
        if "cache_creation" in usage:
            cache = usage["cache_creation"]
            if (type(cache) is not dict
                    or cache.keys() != {"ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens"}
                    or any(not valid_count(count) or count != 0 for count in cache.values())
                    or "cache_creation_input_tokens" not in usage):
                return None
        if "output_tokens_details" in usage:
            details = usage["output_tokens_details"]
            if type(details) is not dict or details.keys() != {"thinking_tokens"}:
                return None
            thinking = details["thinking_tokens"]
            # Thinking is already included in the billed output total.
            if not valid_count(thinking) or not valid_count(outputs) or thinking > outputs:
                return None
    elif provider == "openai":
        if payload.get("service_tier") not in (None, "default"):
            return None
        inputs, outputs = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if usage.keys() - {"prompt_tokens", "completion_tokens", "total_tokens"}:
            return None
        total = usage.get("total_tokens")
        if not all(valid_count(n) for n in (inputs, outputs, total)) or total != inputs + outputs:
            return None
    else:
        return None
    return (inputs, outputs) if valid_count(inputs) and inputs > 0 and valid_count(outputs) else None


async def dispatch_chat(resource, provider, params):
    operation = current_operation("chat", "synthesis")
    params = {**params, "max_tokens": min(params["max_tokens"], 1000)}
    # Use one token per serialized UTF-8 byte plus an allowance for provider framing.
    try:
        envelope = json.dumps(params, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError):
        raise BudgetError("budget_unavailable") from None
    if len(envelope) > 65536:
        raise BudgetError("provider_request_too_large", 422)
    identity = await reserve(operation, provider, params["model"], len(envelope) + 256, params["max_tokens"])
    require_resource_capacity()
    raw = await resource.with_raw_response.create(**params)
    try:
        evidence = raw.http_response.json()
    except ValueError:
        evidence = None
    await settle(operation, identity, chat_counts(provider, params["model"], evidence))
    return await raw.parse() if provider == "anthropic" else raw.parse()


def price_snapshot(provider: str, model: str) -> dict:
    rates = PRICING_TABLE.get((provider, model)) if type(provider) is str and type(model) is str else None
    if rates is None:
        raise BudgetError("budget_pricing_unavailable")
    snapshot = {"input": str(rates[0]), "output": str(rates[1])}
    if (provider, model) == ("anthropic", "claude-haiku-5-5"):
        snapshot.update(high_input="0.0005", high_output="0.0025", threshold=100_000)
    return snapshot


def valid_count(value):
    return type(value) is int and 0 <= value <= 2**63 - 1


def microusd(prices, inputs, outputs, *, estimate=False) -> int:
    if not valid_count(inputs) or not valid_count(outputs):
        raise ValueError("Invalid token count")
    high = "threshold" in prices and (estimate or inputs > prices["threshold"])
    prefix = "high_" if high else ""
    amount = (Decimal(prices[prefix + "input"]) * inputs
              + Decimal(prices[prefix + "output"]) * outputs) * 1000
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


@asynccontextmanager
async def _transaction():
    session = AsyncSessionLocal()
    try:
        async with asyncio.timeout(10):
            await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            # shortcut: serialize the initial 50-user deployment, revisit on measured contention.
            try:
                flag = await session.scalar(select(FeatureFlag).where(
                    FeatureFlag.name == "INVOKES_ENABLED").with_for_update())
            except SQLAlchemyError:
                raise BudgetError("feature_flags_unavailable") from None
            if flag is None:
                raise BudgetError("feature_flags_unavailable")
            yield session, flag
            try:
                await session.commit()
            except (Exception, asyncio.CancelledError):
                raise BudgetError("budget_reservation_uncertain") from None
    except IntegrityError:
        raise BudgetError("budget_reservation_uncertain") from None
    except (SQLAlchemyError, TimeoutError):
        raise BudgetError("budget_unavailable") from None
    finally:
        await cleanup_resource(session.close, "budget session", timeout=10, error=BudgetCleanupUnconfirmed())


async def reserve(operation: PaidOperation, provider: str, model: str, inputs: int, outputs: int) -> UUID:
    require_resource_capacity()
    if (not isinstance(operation, PaidOperation) or not isinstance(operation.user_id, UUID)
            or not isinstance(operation.operation_id, UUID)
            or operation.kind not in ("chat", "synthesis", "query", "document")
            or not valid_count(operation.index) or operation.index > 2**31 - 1):
        raise BudgetError("budget_unavailable")
    prices = price_snapshot(provider, model)
    embedding = operation.kind in {"query", "document"}
    if (model == "text-embedding-3-small") != embedding:
        raise BudgetError("budget_pricing_unavailable")
    if (not valid_count(inputs) or inputs == 0 or not valid_count(outputs)
            or (outputs == 0) != embedding):
        raise BudgetError("budget_unavailable")
    amount = microusd(prices, inputs, outputs, estimate=True)
    async with _transaction() as (session, flag):
        if not flag.enabled:
            raise BudgetError("invokes_disabled")
        owner = await session.scalar(select(User.is_owner).where(
            User.id == operation.user_id).with_for_update(read=True))
        await require_demo_access(session, operation.user_id)
        day = await session.scalar(text("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date"))
        ledger = BudgetReservation
        prior = await session.scalar(select(ledger.id).where(
            ledger.user_id == operation.user_id, ledger.operation_id == operation.operation_id,
            or_(ledger.status != "settled",
                (ledger.operation_kind == operation.kind) & (ledger.operation_index == operation.index))
        ).limit(1))
        if prior is not None:
            raise BudgetError("budget_reservation_uncertain")
        exposure = func.coalesce(ledger.settled_microusd, ledger.reserved_microusd)
        user_total, global_total = (await session.execute(select(
            func.sum(exposure).filter(ledger.user_id == operation.user_id),
            func.sum(exposure),
        ).where(ledger.budget_date == day))).one()
        limit = settings.owner_daily_budget_microusd if owner else settings.demo_daily_budget_microusd
        if not limit or (user_total or 0) + amount > limit:
            raise BudgetError("user_budget_exceeded", 429)
        if not settings.platform_daily_budget_microusd or (global_total or 0) + amount > settings.platform_daily_budget_microusd:
            raise BudgetError("platform_budget_exceeded", 429)
        row = ledger(user_id=operation.user_id, operation_id=operation.operation_id,
                     operation_kind=operation.kind, operation_index=operation.index,
                     provider=provider, model=model, budget_date=day, reserved_microusd=amount,
                     pricing_snapshot=prices, status="reserved")
        session.add(row)
        await session.flush()
        identity = row.id
    return identity


async def settle(operation: PaidOperation, identity: UUID, counts: tuple[int, int] | None) -> str:
    async with _transaction() as (session, flag):
        row = await session.scalar(select(BudgetReservation).where(
            BudgetReservation.id == identity, BudgetReservation.user_id == operation.user_id,
            BudgetReservation.operation_id == operation.operation_id,
            BudgetReservation.operation_kind == operation.kind,
            BudgetReservation.operation_index == operation.index,
        ).with_for_update())
        if row is None:
            raise BudgetError("budget_reservation_uncertain")
        if row.status == "reserved":
            if (type(counts) not in (tuple, list) or len(counts) != 2
                    or not all(valid_count(n) for n in counts)
                    or counts[0] == 0
                    or (operation.kind in {"query", "document"} and counts[1] != 0)):
                row.status = "uncertain"
            else:
                amount = microusd(row.pricing_snapshot, *counts)
                row.settled_microusd = amount
                row.settled_at = func.clock_timestamp()
                row.status = "settled"
                if amount > row.reserved_microusd:
                    row.status = "overrun"
                    flag.enabled = False
                    logger.error("Financial reservation overrun; paid admission suspended")
        status = row.status
    return status
