"""HTTP layer: request validation and status codes only. Business logic lives in service.py."""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

import anyio
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .service import Service, ServiceError

REPLICA = os.environ.get("REPLICA_ID", "local")


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    line_id: str | None = Field(default=None, max_length=64)
    sku: str = Field(min_length=1, max_length=64)
    category: str = Field(default="", max_length=64)
    unit_price: int = Field(ge=0, le=100_000_000)
    qty: int = Field(ge=1, le=100)


class CartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_id: str | None = Field(default=None, max_length=64)
    branch_id: str | None = Field(default=None, max_length=64)
    ruleset_version: int | None = None       # preview on a specific (e.g. draft) version
    lines: list[LineIn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _unique_line_ids(self):
        ids = [ln.line_id or ln.sku for ln in self.lines]
        if len(set(ids)) != len(ids):
            raise ValueError("line ids must be unique (line_id defaults to sku)")
        return self


class RulesetIn(BaseModel):
    rules: list
    note: str = ""


class ReturnIn(BaseModel):
    line_id: str
    qty: int = Field(default=1, ge=1)


class OrderIn(BaseModel):
    quote_id: str


class SimulateIn(BaseModel):
    days: int = Field(default=7, ge=1, le=366)


def _respond(status: int, body) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers={"X-Replica": REPLICA})


async def _body(request: Request, model):
    try:
        raw = await request.body()
        return model.model_validate(json.loads(raw or b"{}"))
    except (ValueError, ValidationError) as e:   # JSONDecodeError and ValidationError are ValueErrors
        raise ServiceError(400, "bad_request", str(e)) from e


def _handler(fn):
    async def wrapped(request: Request):
        try:
            return await fn(request)
        except ServiceError as e:
            return _respond(e.status, {"error": e.code, "detail": e.detail})
    return wrapped


def _svc(request: Request) -> Service:
    return request.app.state.service


@_handler
async def create_ruleset(request):
    body = await _body(request, RulesetIn)
    return _respond(201, await run_in_threadpool(_svc(request).create_ruleset, body.rules, body.note))


@_handler
async def get_ruleset(request):
    return _respond(200, await run_in_threadpool(_svc(request).get_ruleset, int(request.path_params["v"])))


@_handler
async def publish(request):
    return _respond(200, await run_in_threadpool(_svc(request).publish, int(request.path_params["v"])))


@_handler
async def active(request):
    return _respond(200, await run_in_threadpool(_svc(request).active))


@_handler
async def simulate(request):
    body = await _body(request, SimulateIn)
    return _respond(200, await run_in_threadpool(_svc(request).simulate, int(request.path_params["v"]), body.days))


@_handler
async def create_quote(request):
    body = await _body(request, CartIn)
    cart = [{"line_id": ln.line_id or ln.sku, "sku": ln.sku, "category": ln.category,
             "unit_price": ln.unit_price, "qty": ln.qty} for ln in body.lines]
    result = await run_in_threadpool(_svc(request).quote, cart, body.customer_id, body.branch_id, body.ruleset_version)
    return _respond(201, result)


@_handler
async def get_quote(request):
    return _respond(200, await run_in_threadpool(_svc(request).get_quote, request.path_params["id"]))


@_handler
async def replay(request):
    return _respond(200, await run_in_threadpool(_svc(request).replay, request.path_params["id"]))


@_handler
async def create_order(request):
    body = await _body(request, OrderIn)
    order, created = await run_in_threadpool(_svc(request).redeem, body.quote_id)
    return _respond(201 if created else 200, order)


@_handler
async def get_order(request):
    return _respond(200, await run_in_threadpool(_svc(request).get_order, request.path_params["id"]))


@_handler
async def confirm(request):
    return _respond(200, await run_in_threadpool(_svc(request).confirm, request.path_params["id"]))


@_handler
async def cancel(request):
    return _respond(200, await run_in_threadpool(_svc(request).cancel, request.path_params["id"]))


@_handler
async def create_return(request):
    body = await _body(request, ReturnIn)
    return _respond(201, await run_in_threadpool(_svc(request).return_units, request.path_params["id"], body.line_id, body.qty))


async def health(request):
    return _respond(200, {"ok": True, "replica": REPLICA})


@asynccontextmanager
async def lifespan(app):
    from psycopg_pool import ConnectionPool   # imported here so the engine tests need no driver

    pool_max = int(os.environ.get("DB_POOL_MAX", "10"))
    pool = ConnectionPool(os.environ["DATABASE_URL"], min_size=2, max_size=pool_max, open=True)
    # Worker threads beyond the DB pool size only queue on the pool while fighting for the GIL.
    anyio.to_thread.current_default_thread_limiter().total_tokens = pool_max
    app.state.service = Service(pool, claim_hold_ms=int(os.environ.get("CLAIM_HOLD_MS", 15 * 60_000)),
                                quote_ttl_ms=int(os.environ.get("QUOTE_TTL_MS", 30 * 60_000)))
    try:
        yield
    finally:
        pool.close()


app = Starlette(lifespan=lifespan, routes=[
    Route("/healthz", health),
    Route("/rulesets", create_ruleset, methods=["POST"]),
    Route("/rulesets/active", active),
    Route("/rulesets/{v:int}", get_ruleset),
    Route("/rulesets/{v:int}/publish", publish, methods=["POST"]),
    Route("/rulesets/{v:int}/simulate", simulate, methods=["POST"]),
    Route("/quotes", create_quote, methods=["POST"]),
    Route("/quotes/{id}", get_quote),
    Route("/quotes/{id}/replay", replay),
    Route("/orders", create_order, methods=["POST"]),
    Route("/orders/{id}", get_order),
    Route("/orders/{id}/confirm", confirm, methods=["POST"]),
    Route("/orders/{id}/cancel", cancel, methods=["POST"]),
    Route("/orders/{id}/returns", create_return, methods=["POST"]),
])
