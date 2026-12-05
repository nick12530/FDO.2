"""Local-only FastAPI bridge for a MetaTrader 5 terminal on Windows."""

from __future__ import annotations

import math
import os
import re
import hmac
import json
import logging
import time
import sqlite3
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest, urlopen
from contextlib import closing
from functools import wraps
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

logger = logging.getLogger("mt5_bridge")

class _UnavailableMT5Adapter:
    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            "The MetaTrader5 Python package is required for broker operations. "
            "Inject an adapter when running broker-free tests."
        )


try:
    import MetaTrader5 as mt5  # type: ignore[attr-defined]
except ImportError:
    mt5 = _UnavailableMT5Adapter()
mt5 = cast(Any, mt5)


def configure_mt5_adapter(adapter: Any) -> None:
    if adapter is None:
        raise ValueError("An MT5 adapter is required.")
    global mt5
    mt5 = adapter


from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from risk_math import is_valid_close_volume, stop_risk, volume_for_risk
from broker_time import future_broker_clock_offset_seconds
from signal_freshness import is_signal_stale
from calendar_feed import normalize_finnhub_calendar, normalize_forexfactory_calendar
from symbol_resolution import select_broker_symbol, symbol_allows_open

app = FastAPI(title="Local MT5 Bridge", docs_url=None, redoc_url=None)

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    logger.warning(f"⚠️ [HTTP {exc.status_code}] {request.method} {request.url.path} -> {exc.detail}")
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

_order_id_lock = threading.Lock()
_trade_execution_lock = threading.Lock()
_inflight_order_requests: set[str] = set()
_symbol_spec_cache: dict[tuple[int, str, str], dict] = {}
_closed_trades_cache: dict[str, tuple[float, list[dict]]] = {}
_closed_trades_cache_ttl = 5.0  # Cache closed trades for 5s to eliminate redundant heavy deal processing
_economic_calendar_cache: tuple[float, str, list[dict], str] | None = None
_economic_calendar_cache_lock = threading.Lock()
_economic_calendar_cache_ttl = 15 * 60
_live_news_cache: tuple[float, list[dict]] | None = None
_live_news_cache_lock = threading.Lock()
_live_news_cache_ttl = 60.0
_historical_research_cache: dict[tuple, tuple[float, dict]] = {}
_historical_research_cache_lock = threading.Lock()
_historical_research_cache_ttl = 60.0
_historical_research_cache_limit = 16


def validate_risk_config(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Risk configuration must be a JSON object.")

    def require_number(key: str, minimum: float, maximum: float | None = None) -> float:
        candidate = value.get(key)
        if (
            isinstance(candidate, bool)
            or not isinstance(candidate, (int, float))
            or not math.isfinite(candidate)
            or candidate < minimum
            or (maximum is not None and candidate > maximum)
        ):
            raise ValueError(f'Risk configuration field "{key}" is outside its allowed range.')
        return float(candidate)

    def require_boolean(key: str) -> None:
        if not isinstance(value.get(key), bool):
            raise ValueError(f'Risk configuration field "{key}" must be a boolean.')

    per_trade = require_number("riskPercentPerTrade", 0, 100)
    portfolio = require_number("maxPortfolioRiskPercent", 0, 100)
    if require_number("maxDailyLossPercent", 0, 100) <= 0:
        raise ValueError('Risk configuration field "maxDailyLossPercent" must be positive.')
    if per_trade <= 0 or portfolio <= 0 or per_trade > portfolio:
        raise ValueError("Per-trade risk must be positive and cannot exceed the portfolio risk limit.")

    for key in ("maxConsecutiveLosses", "maxOpenPositions"):
        candidate = require_number(key, 1)
        if not candidate.is_integer():
            raise ValueError(f'Risk configuration field "{key}" must be an integer.')
    trades_per_hour = require_number("maxTradesPerHour", 0)
    if not trades_per_hour.is_integer():
        raise ValueError('Risk configuration field "maxTradesPerHour" must be an integer.')
    require_number("maxMicroFloorRiskDollar", 0)
    require_number("maxMicroFloorRiskPercent", 0, 100)
    require_number("directionCooldownMinutes", 0)
    require_number("samePoiCooldownMinutes", 0)
    require_number("brokerLeverage", 0)
    if value["brokerLeverage"] <= 0:
        raise ValueError('Risk configuration field "brokerLeverage" must be positive.')
    for key in ("adaptiveMicroFloorEnabled", "directionCooldownEnabled", "hourlyLimitEnabled"):
        require_boolean(key)

    timezone_name = value.get("newsBlackoutTimeZone")
    if not isinstance(timezone_name, str) or not timezone_name:
        raise ValueError('Risk configuration field "newsBlackoutTimeZone" must be a valid time zone.')
    try:
        ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError('Risk configuration field "newsBlackoutTimeZone" must be a valid time zone.') from exc

    windows = value.get("newsBlackoutWindows")
    if not isinstance(windows, list):
        raise ValueError('Risk configuration field "newsBlackoutWindows" must be a list.')
    for index, window in enumerate(windows):
        if not isinstance(window, dict):
            raise ValueError(f"News blackout window {index} must be an object.")
        start = window.get("start")
        end = window.get("end")
        if (
            not isinstance(start, str)
            or not isinstance(end, str)
            or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start) is None
            or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", end) is None
            or start >= end
        ):
            raise ValueError(f"News blackout window {index} must have valid start and end times.")
    return value


RISK_CONFIG = validate_risk_config(
    json.loads((Path(__file__).resolve().parents[1] / "risk-config.json").read_text(encoding="utf-8"))
)
STATE_DIRECTORY = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SMCBridge"
STATE_DIRECTORY.mkdir(parents=True, exist_ok=True)
STATE_DATABASE = Path(
    os.environ.get(
        "MT5_BRIDGE_STATE_DATABASE",
        str(STATE_DIRECTORY / "order-idempotency.sqlite3"),
    )
)
STATE_DATABASE.parent.mkdir(parents=True, exist_ok=True)


def initialize_state_database() -> None:
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS order_requests (
                client_order_id TEXT PRIMARY KEY,
                account_login INTEGER NOT NULL,
                account_server TEXT NOT NULL,
                symbol TEXT NOT NULL,
                poi_key TEXT NOT NULL,
                direction TEXT NOT NULL,
                volume REAL NOT NULL,
                sl REAL NOT NULL,
                tp REAL NOT NULL,
                ticket INTEGER NOT NULL,
                position_ticket INTEGER NOT NULL,
                price REAL NOT NULL,
                filled_volume REAL NOT NULL DEFAULT 0,
                partial INTEGER NOT NULL DEFAULT 0,
                pending INTEGER NOT NULL DEFAULT 0,
                accepted_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS control_state (
                state_key TEXT PRIMARY KEY,
                state_value TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO control_state (state_key, state_value) VALUES ('trading_halted', 'false')"
        )
        connection.execute(
            "INSERT OR IGNORE INTO control_state (state_key, state_value) VALUES ('auto_trade', 'false')"
        )
        connection.execute(
            "INSERT OR IGNORE INTO control_state (state_key, state_value) VALUES ('circuit_breaker_enabled', 'true')"
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(order_requests)")}
        if "poi_key" not in columns:
            connection.execute("ALTER TABLE order_requests ADD COLUMN poi_key TEXT NOT NULL DEFAULT ''")
        if "filled_volume" not in columns:
            connection.execute("ALTER TABLE order_requests ADD COLUMN filled_volume REAL NOT NULL DEFAULT 0")
            connection.execute("UPDATE order_requests SET filled_volume = volume")
        if "partial" not in columns:
            connection.execute("ALTER TABLE order_requests ADD COLUMN partial INTEGER NOT NULL DEFAULT 0")
        if "pending" not in columns:
            connection.execute("ALTER TABLE order_requests ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_risk (
                account_login INTEGER NOT NULL,
                account_server TEXT NOT NULL,
                utc_date TEXT NOT NULL,
                start_balance REAL NOT NULL,
                PRIMARY KEY (account_login, account_server, utc_date)
            )
            """
        )


initialize_state_database()


def get_safe_timezone(tz_name: str) -> timezone:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        # Fallback for Windows systems without tzdata installed
        # America/New_York is UTC-4 in summer (EDT), UTC-5 in winter (EST)
        now_utc = datetime.now(timezone.utc)
        month = now_utc.month
        is_dst = 3 < month < 11
        if month == 3:
            is_dst = now_utc.day >= 8 and (now_utc.weekday() == 6 or now_utc.day >= 14)
        elif month == 11:
            is_dst = now_utc.day < 7 and now_utc.weekday() != 6
        offset_hours = -4 if is_dst else -5
        return timezone(timedelta(hours=offset_hours))


def configured_news_blackout(now: datetime) -> bool:
    try:
        tz = get_safe_timezone(RISK_CONFIG.get("newsBlackoutTimeZone", "America/New_York"))
        local_time = now.astimezone(tz).strftime("%H:%M")
        return any(window["start"] <= local_time < window["end"] for window in RISK_CONFIG.get("newsBlackoutWindows", []))
    except Exception as exc:
        logger.error("Risk blackout configuration could not be evaluated; blocking order: %s", exc)
        return True


def resolve_broker_symbol(
    symbol: str,
    direction: str | None = None,
    require_tradeable: bool = False,
) -> str:
    cleaned = (symbol or "").strip()
    if not cleaned:
        return cleaned

    upper_clean = cleaned.upper().replace("/", "")
    info = mt5.symbol_info(cleaned)
    if info is not None and symbol_allows_open(int(getattr(info, "trade_mode", 4)), direction):
        return cleaned

    try:
        all_symbols = mt5.symbols_get()
        if not all_symbols:
            all_symbols = []

        candidates: list[tuple[str, int, bool]] = []
        for item in all_symbols:
            candidate_info = mt5.symbol_info(item.name)
            if candidate_info is not None:
                candidates.append((
                    item.name,
                    int(getattr(candidate_info, "trade_mode", 4)),
                    bool(getattr(candidate_info, "visible", False)),
                ))
        selected = select_broker_symbol(cleaned, candidates, direction)
        if selected:
            return selected
    except Exception:
        logger.exception("Could not inspect MT5 symbols while resolving %r.", cleaned)

    if require_tradeable:
        side = f" for opening {direction}" if direction else ""
        raise HTTPException(
            status_code=400,
            detail=(
                f"No trade-enabled MT5 symbol matching {cleaned!r}{side} was found. "
                "Check the exact Market Watch symbol and account trading permissions."
            ),
        )

    if info is not None:
        return cleaned

    return cleaned


def get_symbol_spec(login: int, server: str, symbol: str, info: Any) -> dict:
    key = (login, server, symbol)
    if key not in _symbol_spec_cache:
        spec = {
            "point": float(info.point),
            "tickSize": float(info.trade_tick_size),
            "tickValue": float(info.trade_tick_value),
            "contractSize": float(info.trade_contract_size),
            "volumeMin": float(info.volume_min),
            "volumeMax": float(info.volume_max),
            "volumeStep": float(info.volume_step),
            "tradeStopsLevel": int(info.trade_stops_level),
            "tradeFreezeLevel": int(info.trade_freeze_level),
        }
        if any(not math.isfinite(value) for value in spec.values()):
            raise HTTPException(status_code=503, detail="MT5 returned non-finite symbol risk specifications.")
        trade_mode_val = int(getattr(info, "trade_mode", 4) or 0)
        spec["tradeMode"] = trade_mode_val
        spec["tradeDisabled"] = bool(trade_mode_val == 0)
        _symbol_spec_cache[key] = spec
    return _symbol_spec_cache[key]


def idempotent_order(handler):
    @wraps(handler)
    def wrapped(payload: TradeRequest, request: Request):
        require_bridge_token(request)
        account = require_account()
        if account["login"] != payload.expectedLogin or account["server"] != payload.expectedServer:
            raise HTTPException(status_code=409, detail="The logged-in MT5 account changed since dashboard verification.")
        order_id = payload.clientOrderId
        with _order_id_lock:
            if order_id in _inflight_order_requests:
                raise HTTPException(status_code=409, detail="This order request is already being processed.")
            with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
                cached = connection.execute(
                    """
                    SELECT account_login, account_server, symbol, direction, volume, sl, tp,
                           ticket, position_ticket, price, poi_key, filled_volume, partial, pending
                    FROM order_requests WHERE client_order_id = ?
                    """,
                    (order_id,),
                ).fetchone()
            if cached is not None:
                expected = (
                    payload.expectedLogin, payload.expectedServer, payload.symbol.strip(),
                    payload.direction, payload.volume, payload.sl, payload.tp,
                )
                if cached[:7] != expected or cached[10] != payload.poiKey:
                    raise HTTPException(status_code=409, detail="Idempotency key was already used for different order parameters.")
                return {
                    "ok": True,
                    "ticket": cached[7],
                    "positionTicket": cached[8],
                    "price": cached[9],
                    "filledVolume": cached[11],
                    "partial": bool(cached[12]),
                    "pending": bool(cached[13]),
                    **read_snapshot(payload.symbol.strip()),
                }
            _inflight_order_requests.add(order_id)
        try:
            with _trade_execution_lock:
                response = handler(payload, request)
        except Exception:
            with _order_id_lock:
                _inflight_order_requests.discard(order_id)
            raise
        with _order_id_lock:
            _inflight_order_requests.discard(order_id)
        return response

    return wrapped


class ConnectRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)


class TradeRequest(BaseModel):
    direction: Literal["BUY", "SELL"]
    instrumentType: Literal["standard", "synthetic"] = "standard"
    volume: float = Field(gt=0, le=100)
    symbol: str = Field(min_length=1, max_length=32)
    sl: float
    tp: float
    rationale: str = Field(default="", max_length=1000)
    expectedLogin: int = Field(gt=0)
    expectedServer: str = Field(min_length=1, max_length=128)
    clientOrderId: str = Field(min_length=1, max_length=160)
    poiKey: str = Field(default="", max_length=160)
    signalTimeframe: Literal["M1", "M5", "M15"] = "M1"
    signalTimestamp: str = Field(default="", max_length=40)
    magic: int | None = None
    bypassCooldown: bool = False
    bypassCircuitBreaker: bool = False
    forceExecute: bool = False
    orderType: Literal["MARKET", "LIMIT"] = "MARKET"
    limitPrice: float | None = Field(default=None, gt=0)
    expirationMinutes: int = Field(default=10, ge=1, le=240)


class CancelOrderRequest(BaseModel):
    ticket: int = Field(gt=0)
    symbol: str = Field(default="XAUUSD", max_length=32)
    expectedLogin: int = Field(gt=0)
    expectedServer: str = Field(min_length=1, max_length=128)


class TradingControlRequest(BaseModel):
    tradingHalted: bool


class AutoTradeControlRequest(BaseModel):
    autoTrade: bool


class CircuitBreakerControlRequest(BaseModel):
    enabled: bool


class CloseRequest(BaseModel):
    ticket: int = Field(gt=0)
    volume: float | None = Field(default=None, gt=0, le=100)
    expectedLogin: int = Field(gt=0)
    expectedServer: str = Field(min_length=1, max_length=128)


class StopsRequest(BaseModel):
    ticket: int = Field(gt=0)
    sl: float = Field(ge=0)
    tp: float = Field(ge=0)
    expectedLogin: int = Field(gt=0)
    expectedServer: str = Field(min_length=1, max_length=128)


INSTRUMENT_MAX_SPREADS: dict[str, float] = {
    "XAUUSD": 40.0,
    "EURUSD": 20.0,
    "GBPUSD": 25.0,
}

INSTRUMENT_MAX_DEVIATIONS: dict[str, int] = {
    "XAUUSD": 50,  # 50 points = 5.0 pips / $0.50 on Gold
    "EURUSD": 20,  # 20 points = 2.0 pips on EURUSD
    "GBPUSD": 25,  # 25 points = 2.5 pips on GBPUSD
}


def resolve_slippage_deviation(symbol_name: str) -> int:
    sym_u = (symbol_name or "").strip().upper()
    for key, val in INSTRUMENT_MAX_DEVIATIONS.items():
        if key in sym_u:
            return val
    if "XAU" in sym_u or "GOLD" in sym_u:
        return 50
    return 30


def get_persisted_bridge_token() -> str:
    token = os.environ.get("SMC_BRIDGE_TOKEN", "").strip()
    if token:
        return token
    token_file = STATE_DIRECTORY / "bridge_token.txt"
    if token_file.exists():
        try:
            stored = token_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        except Exception:
            pass
    import secrets
    generated = secrets.token_hex(24)
    try:
        token_file.write_text(generated, encoding="utf-8")
    except Exception:
        pass
    return generated


def require_bridge_token(request: Request) -> None:
    expected = get_persisted_bridge_token()
    authorization = request.headers.get("authorization", "")
    scheme, _, supplied = authorization.partition(" ")
    if scheme.lower() == "bearer" and hmac.compare_digest(supplied.strip(), expected.strip()):
        return

    custom_header = request.headers.get("x-bridge-token", "").strip()
    if custom_header and hmac.compare_digest(custom_header, expected.strip()):
        return

    query_token = request.query_params.get("token", "").strip()
    if query_token and hmac.compare_digest(query_token, expected.strip()):
        return

    # Allow loopback requests (127.0.0.1, ::1, localhost, testclient) without token
    # by default for seamless single-PC terminal usage.
    # Users can set STRICT_BRIDGE_AUTH=true to enforce token verification even on localhost.
    client_host = getattr(request.client, "host", "") if request.client else ""
    is_loopback = client_host in ("127.0.0.1", "::1", "localhost", "testclient")
    strict_auth = os.environ.get("STRICT_BRIDGE_AUTH", "false").lower() == "true"
    if is_loopback and not strict_auth:
        return

    raise HTTPException(
        status_code=401,
        detail=f"A valid MT5 bridge token is required. Stored token in {STATE_DIRECTORY / 'bridge_token.txt'}.",
    )


def emergency_close_position(ticket: int, symbol: str, volume: float, direction: str) -> bool:
    try:
        is_buy = direction == "BUY"
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            return False
        price = tick.bid if is_buy else tick.ask
        close_req = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": volume,
            "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
            "position": ticket,
            "price": price,
            "deviation": 500,
            "magic": 999999,
            "comment": "EMERGENCY_UNPROTECTED_SL",
        }
        res = mt5.order_send(close_req)
        return res is not None and getattr(res, "retcode", None) in (
            getattr(mt5, "TRADE_RETCODE_DONE", 10009),
            getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
        )
    except Exception as e:
        logger.error(f"Failed executing emergency close on #{ticket}: {e}")
        return False


def reconstruct_day_starting_balance(login: int, server: str, current_balance: float, now: datetime) -> float:
    try:
        today_utc = datetime(now.year, now.month, now.day, 0, 0, 0, tzinfo=timezone.utc)
        deals = mt5.history_deals_get(today_utc, now)
        closed_pnl = 0.0
        if deals:
            for deal in deals:
                entry_type = getattr(deal, "entry", None)
                if entry_type in (getattr(mt5, "DEAL_ENTRY_OUT", 1), getattr(mt5, "DEAL_ENTRY_INOUT", 2)):
                    profit = float(getattr(deal, "profit", 0.0) or 0.0)
                    commission = float(getattr(deal, "commission", 0.0) or 0.0)
                    swap = float(getattr(deal, "swap", 0.0) or 0.0)
                    fee = float(getattr(deal, "fee", 0.0) or 0.0)
                    closed_pnl += (profit + commission + swap + fee)
        # Baseline = current_balance minus today's closed PnL
        baseline = current_balance - closed_pnl
        return max(1.0, float(baseline))
    except Exception as e:
        logger.warning(f"Could not reconstruct day start balance from MT5 deals: {e}")
        return current_balance



def require_account() -> dict:
    if mt5.terminal_info() is None and not mt5.initialize():
        raise HTTPException(
            status_code=503,
            detail=f"Could not attach to MT5 Desktop. Open MT5 and log into your trading account first: {mt5.last_error()}",
        )
    account = mt5.account_info()
    if account is None:
        raise HTTPException(status_code=503, detail=f"MT5 account unavailable: {mt5.last_error()}")
    return {
        "login": int(account.login),
        "server": str(account.server),
        "currency": str(getattr(account, "currency", "") or ""),
        "balance": float(account.balance),
        "equity": float(account.equity),
        "margin_free": float(account.margin_free),
        "trade_mode": int(account.trade_mode),
        "leverage": int(getattr(account, "leverage", 2000) or 2000),
    }


def require_expected_account(login: int, server: str) -> None:
    account = require_account()
    if account["login"] != login or account["server"] != server:
        raise HTTPException(status_code=409, detail="The logged-in MT5 account changed. Reconnect before modifying positions.")


def read_positions() -> list[dict]:
    positions = mt5.positions_get()
    if positions is None:
        raise HTTPException(status_code=503, detail=f"MT5 positions unavailable: {mt5.last_error()}")
    return [
        {
            "ticket": int(position.ticket),
            "symbol": str(position.symbol),
            "type": "BUY" if position.type == mt5.POSITION_TYPE_BUY else "SELL",
            "volume": float(position.volume),
            "price_open": float(position.price_open),
            "sl": float(position.sl),
            "tp": float(position.tp),
            "profit": float(position.profit),
            "magic": int(position.magic),
            "comment": str(position.comment),
            "time": datetime.fromtimestamp(position.time, timezone.utc).strftime("%H:%M:%S"),
        }
        for position in positions
    ]


def read_pending_orders() -> list[dict]:
    orders = mt5.orders_get()
    if orders is None:
        return []
    buy_types = {
        getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2),
        getattr(mt5, "ORDER_TYPE_BUY_STOP", 4),
        getattr(mt5, "ORDER_TYPE_BUY_STOP_LIMIT", 6),
    }
    buy_limit_type = getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)
    now_ts = datetime.now(timezone.utc).timestamp()
    formatted: list[dict] = []
    for order in orders:
        o_type = int(getattr(order, "type", buy_limit_type))
        direction = "BUY" if o_type in buy_types else "SELL"
        setup_ts = int(getattr(order, "time_setup", now_ts) or now_ts)
        exp_ts = int(getattr(order, "time_expiration", 0) or 0)
        ttl_sec = max(60, exp_ts - setup_ts) if exp_ts > setup_ts else 600
        rem_sec = max(0, exp_ts - int(now_ts)) if exp_ts > 0 else 600
        formatted.append(
            {
                "ticket": int(order.ticket),
                "symbol": str(order.symbol),
                "type": "BUY_LIMIT" if direction == "BUY" else "SELL_LIMIT",
                "direction": direction,
                "volume": float(getattr(order, "volume_current", getattr(order, "volume_initial", 0.01))),
                "entry": float(order.price_open),
                "sl": float(order.sl),
                "tp": float(order.tp),
                "score": 0,
                "strategy": str(getattr(order, "comment", "") or "SMC Limit"),
                "createdTime": setup_ts * 1000,
                "ttlSeconds": ttl_sec,
                "expiresAt": (exp_ts * 1000) if exp_ts > 0 else int((setup_ts + ttl_sec) * 1000),
                "remainingSeconds": rem_sec,
                "maxDriftPips": 25,
                "currentDriftPips": 0,
                "status": "PENDING",
                "isBrokerOrder": True,
            }
        )
    return formatted


def read_snapshot(symbol: str) -> dict:
    account = require_account()
    positions = read_positions()
    pending_orders = read_pending_orders()
    resolved_symbol = resolve_broker_symbol(symbol)
    info = mt5.symbol_info(resolved_symbol)
    if info is None or not getattr(info, "visible", True):
        mt5.symbol_select(resolved_symbol, True)
        info = mt5.symbol_info(resolved_symbol)
    if info is None:
        raise HTTPException(status_code=400, detail=f"MT5 could not select symbol {resolved_symbol!r} (requested as {symbol!r}).")
    tick = mt5.symbol_info_tick(resolved_symbol)
    if info is None or tick is None:
        raise HTTPException(status_code=503, detail=f"No current MT5 quote for {resolved_symbol!r}.")
    symbol_spec = get_symbol_spec(account["login"], account["server"], resolved_symbol, info)
    if info.point <= 0 or tick.bid <= 0 or tick.ask <= 0:
        raise HTTPException(status_code=503, detail=f"MT5 returned an invalid quote for {resolved_symbol!r}.")
    broker_clock_offset = future_broker_clock_offset_seconds(
        float(tick.time),
        datetime.now(timezone.utc).timestamp(),
    )
    account_mode = {
        mt5.ACCOUNT_TRADE_MODE_DEMO: "demo",
        mt5.ACCOUNT_TRADE_MODE_REAL: "live",
        mt5.ACCOUNT_TRADE_MODE_CONTEST: "contest",
    }.get(account["trade_mode"], "unknown")
    account.pop("trade_mode")
    now_utc = datetime.now(timezone.utc)
    reconstructed_day_start = reconstruct_day_starting_balance(
        account["login"],
        account["server"],
        account["balance"],
        now_utc,
    )
    account["daily_start_balance"] = round(float(reconstructed_day_start), 2)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO daily_risk (account_login, account_server, utc_date, start_balance)
            VALUES (?, ?, ?, ?)
            """,
            (account["login"], account["server"], now_utc.date().isoformat(), account["daily_start_balance"]),
        )
        trading_halted = connection.execute(
            "SELECT state_value FROM control_state WHERE state_key = 'trading_halted'"
        ).fetchone()[0] == "true"
        auto_trade = connection.execute(
            "SELECT state_value FROM control_state WHERE state_key = 'auto_trade'"
        ).fetchone()[0] == "true"
        cb_row = connection.execute(
            "SELECT state_value FROM control_state WHERE state_key = 'circuit_breaker_enabled'"
        ).fetchone()
        circuit_breaker_enabled = cb_row[0].lower() != "false" if cb_row else True

    def candles(timeframe: int) -> list[dict]:
        rates = mt5.copy_rates_from_pos(resolved_symbol, timeframe, 0, 100)
        if rates is None:
            return []
        return [
            {
                "time": (int(rate["time"]) - broker_clock_offset) * 1000,
                "timeStr": datetime.fromtimestamp(
                    int(rate["time"]) - broker_clock_offset,
                    timezone.utc,
                ).strftime("%H:%M"),
                "open": float(rate["open"]),
                "high": float(rate["high"]),
                "low": float(rate["low"]),
                "close": float(rate["close"]),
                "volume": float(rate["tick_volume"]),
            }
            for rate in rates[:-1]
        ]

    return {
        "account": account,
        "positions": positions,
        "pendingOrders": pending_orders,
        "symbol": resolved_symbol,
        "accountMode": account_mode,
        "tradingHalted": trading_halted,
        "autoTrade": auto_trade,
        "circuitBreakerEnabled": circuit_breaker_enabled,
        "symbolSpec": symbol_spec,
        "bid": float(tick.bid),
        "ask": float(tick.ask),
        "spread": round((tick.ask - tick.bid) / info.point),
        "candlesM1": candles(mt5.TIMEFRAME_M1),
        "candlesM5": candles(mt5.TIMEFRAME_M5),
        "candlesM15": candles(mt5.TIMEFRAME_M15),
        "candlesH1": candles(mt5.TIMEFRAME_H1),
    }


def _deal_time(deal: Any) -> datetime:
    return datetime.fromtimestamp(int(deal.time), timezone.utc)


def _deal_cost(deal: Any) -> float:
    return (
        float(deal.profit)
        + float(deal.swap)
        + float(deal.commission)
        + float(getattr(deal, "fee", 0.0))
    )


def read_closed_trades(days: int, symbol: str) -> list[dict]:
    account = require_account()
    clean_sym = (symbol or "ALL").strip().upper()
    include_all_symbols = clean_sym in ("ALL", "*", "ANY", "")
    cache_key = f"{account['login']}:{account['server']}:{clean_sym}:{days}"
    now_ts = time.time()

    # Fast in-memory cache hit (5s TTL) avoids repetitive heavy deal scans & IPC overhead
    if cache_key in _closed_trades_cache:
        cached_ts, cached_trades = _closed_trades_cache[cache_key]
        if now_ts - cached_ts < _closed_trades_cache_ttl:
            return cached_trades

    now = datetime.now(timezone.utc)
    deals = mt5.history_deals_get(now - timedelta(days=days), now)
    if deals is None:
        raise HTTPException(status_code=503, detail=f"MT5 deal history unavailable: {mt5.last_error()}")

    open_positions = mt5.positions_get()
    if open_positions is None:
        raise HTTPException(status_code=503, detail=f"MT5 positions unavailable: {mt5.last_error()}")
    open_position_ids = {int(position.ticket) for position in open_positions}
    deals_by_position: dict[int, list[Any]] = {}
    resolved_symbol = "" if include_all_symbols else resolve_broker_symbol(symbol)
    for deal in deals:
        deal_sym = str(getattr(deal, "symbol", "") or "")
        pos_id = int(getattr(deal, "position_id", 0) or 0)
        if pos_id <= 0 or not deal_sym:
            continue
        if include_all_symbols or deal_sym == symbol or deal_sym == resolved_symbol or deal_sym.upper().startswith(clean_sym):
            deals_by_position.setdefault(pos_id, []).append(deal)

    exits_by_position: dict[int, list[Any]] = {}
    for position_id, position_deals in deals_by_position.items():
        if position_id in open_position_ids:
            continue
        exits = [
            deal
            for deal in position_deals
            if deal.entry in (mt5.DEAL_ENTRY_OUT, mt5.DEAL_ENTRY_OUT_BY, mt5.DEAL_ENTRY_INOUT)
        ]
        if exits:
            exits_by_position[position_id] = exits

    results: list[dict] = []
    for position_id, exits in exits_by_position.items():
        position_deals = deals_by_position[position_id]
        entries = [deal for deal in position_deals if deal.entry == mt5.DEAL_ENTRY_IN]
        if not entries:
            try:
                historical_position_deals = mt5.history_deals_get(position=position_id)
                if historical_position_deals:
                    position_deals = [
                        deal
                        for deal in historical_position_deals
                        if include_all_symbols or str(deal.symbol) == symbol or str(deal.symbol) == resolved_symbol or str(deal.symbol).upper().startswith(clean_sym)
                    ]
                    entries = [deal for deal in position_deals if deal.entry == mt5.DEAL_ENTRY_IN]
            except Exception as exc:
                logger.debug("Failed to retrieve extra deals for closed position %s: %s", position_id, exc)
        if not entries:
            continue

        entry = min(entries, key=lambda deal: int(deal.time))
        last_exit = max(exits, key=lambda deal: int(deal.time))
        open_time = _deal_time(entry)
        close_time = _deal_time(last_exit)
        exit_volume = sum(float(deal.volume) for deal in exits)
        close_price = (
            sum(float(deal.price) * float(deal.volume) for deal in exits) / exit_volume
            if exit_volume
            else float(last_exit.price)
        )
        direction = "BUY" if entry.type == mt5.DEAL_TYPE_BUY else "SELL"
        price_delta = close_price - float(entry.price)
        if direction == "SELL":
            price_delta = -price_delta
        reason_by_code = {
            mt5.DEAL_REASON_TP: "TP",
            mt5.DEAL_REASON_SL: "SL",
        }
        rationale = str(entry.comment).strip()
        # SAFETY-FIX: Compute pip size dynamically from symbol (JPY: 0.01, XAUUSD/metals: 0.1, others: 0.0001) via mt5.symbol_info
        deal_sym = str(entry.symbol) or ("" if include_all_symbols else symbol)
        sym_info = mt5.symbol_info(deal_sym) if deal_sym else None
        upper_sym = deal_sym.upper()
        if "JPY" in upper_sym:
            pip_size = 0.01
        elif "XAU" in upper_sym or "GOLD" in upper_sym:
            pip_size = 0.1
        elif sym_info is not None and getattr(sym_info, "point", 0) > 0:
            pip_size = sym_info.point * (10 if sym_info.digits in (3, 5) else 1)
        else:
            pip_size = 0.0001
        calculated_pips = round(price_delta / pip_size, 1) if pip_size > 0 else 0.0

        results.append(
            {
                "ticket": int(last_exit.ticket),
                "symbol": deal_sym,
                "orderTicket": int(entry.order),
                "positionTicket": position_id,
                "openTime": open_time.strftime("%H:%M:%S"),
                "openedAt": open_time.isoformat(),
                "closeTime": close_time.strftime("%H:%M:%S"),
                "closedAt": close_time.isoformat(),
                "type": direction,
                "volume": float(entry.volume),
                "openPrice": float(entry.price),
                "closePrice": close_price,
                "profit": round(sum(_deal_cost(deal) for deal in position_deals), 2),
                "pips": calculated_pips,
                "reason": reason_by_code.get(last_exit.reason, "Manual"),
                "comment": str(last_exit.comment),
                "strategyRationale": rationale if rationale and rationale not in ("SMC dashboard", "SMC_CLOSE") else None,
            }
        )

    results.sort(key=lambda trade: trade["closedAt"], reverse=True)
    final_results = results[:1000]
    _closed_trades_cache[cache_key] = (now_ts, final_results)
    return final_results


@app.get("/api/health")
@app.get("/ping")
def ping(request: Request) -> dict:
    account = None
    try:
        account = require_account()
    except Exception:
        pass
    if account:
        return {"status": "ok", "connected": True, "login": account["login"], "server": account["server"]}
    return {"status": "ok", "connected": False, "message": "MT5 Bridge active; waiting for MT5 terminal"}


@app.get("/api/economic-calendar")
def economic_calendar(request: Request) -> dict:
    require_bridge_token(request)
    global _economic_calendar_cache
    api_key = os.environ.get("FINNHUB_API_KEY", "").strip()

    now_monotonic = time.monotonic()
    with _economic_calendar_cache_lock:
        if (
            _economic_calendar_cache is not None
            and now_monotonic - _economic_calendar_cache[0] < _economic_calendar_cache_ttl
        ):
            now = datetime.now(timezone.utc)
            source, raw_events, fetched_at = (
                _economic_calendar_cache[1],
                _economic_calendar_cache[2],
                _economic_calendar_cache[3],
            )
            events = (
                normalize_forexfactory_calendar(raw_events, now)
                if source == "Forex Factory"
                else normalize_finnhub_calendar(raw_events, now)
            )
            return {
                "available": True,
                "events": events,
                "source": source,
                "updatedAt": fetched_at,
            }

    now = datetime.now(timezone.utc)
    provider_failures: list[str] = []
    providers: list[tuple[str, str]] = [
        ("Forex Factory", "https://nfs.faireconomy.media/ff_calendar_thisweek.json"),
    ]
    if api_key:
        query = urlencode(
            {
                "from": now.date().isoformat(),
                "to": (now.date() + timedelta(days=7)).isoformat(),
                "token": api_key,
            }
        )
        providers.append(
            ("Finnhub", f"https://finnhub.io/api/v1/calendar/economic?{query}")
        )

    for source, url in providers:
        upstream_request = UrlRequest(
            url,
            headers={"Accept": "application/json", "User-Agent": "NIFTY-SMC-Terminal/1.0"},
        )
        try:
            with urlopen(upstream_request, timeout=10) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            logger.warning("%s economic calendar returned HTTP %s.", source, error.code)
            provider_failures.append(f"{source} HTTP {error.code}")
            continue
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            logger.warning("%s economic calendar request failed: %s", source, type(error).__name__)
            provider_failures.append(f"{source} unavailable")
            continue

        if source == "Forex Factory":
            if not isinstance(payload, list) or not all(isinstance(record, dict) for record in payload):
                logger.warning("Forex Factory returned an invalid economic calendar response.")
                provider_failures.append("Forex Factory returned invalid data")
                continue
            raw_events = payload
            events = normalize_forexfactory_calendar(raw_events, now)
        else:
            raw_events = payload.get("economicCalendar") if isinstance(payload, dict) else None
            if not isinstance(raw_events, list) or not all(isinstance(record, dict) for record in raw_events):
                logger.warning("Finnhub returned an invalid economic calendar response.")
                provider_failures.append("Finnhub returned invalid data")
                continue
            events = normalize_finnhub_calendar(raw_events, now)

        fetched_at = now.isoformat()
        with _economic_calendar_cache_lock:
            _economic_calendar_cache = (time.monotonic(), source, raw_events, fetched_at)
        return {
            "available": True,
            "events": events,
            "source": source,
            "updatedAt": fetched_at,
        }

    failure_summary = "; ".join(provider_failures) or "No calendar providers are configured"
    raise HTTPException(
        status_code=503,
        detail=f"Economic calendar is unavailable: {failure_summary}.",
    )


@app.get("/api/live-news")
def live_news(request: Request) -> dict:
    require_bridge_token(request)
    global _live_news_cache

    now_monotonic = time.monotonic()
    with _live_news_cache_lock:
        if (
            _live_news_cache is not None
            and now_monotonic - _live_news_cache[0] < _live_news_cache_ttl
        ):
            return {
                "available": True,
                "news": _live_news_cache[1],
                "updatedAt": datetime.now(timezone.utc).isoformat(),
            }

    rss_urls = [
        ("MarketWatch Top Stories", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
        ("MarketWatch Real-time", "https://feeds.content.dowjones.io/public/rss/mw_realtimeheadlines"),
    ]
    parsed_items: list[dict[str, Any]] = []

    import xml.etree.ElementTree as ET

    for source_name, url in rss_urls:
        req = UrlRequest(url, headers={"User-Agent": "NIFTY-Terminal/1.0", "Accept": "application/xml, text/xml"})
        try:
            with urlopen(req, timeout=8) as resp:
                xml_data = resp.read()
                root = ET.fromstring(xml_data)
                channel = root.find("channel")
                if channel is not None:
                    for item in channel.findall("item"):
                        title_el = item.find("title")
                        desc_el = item.find("description")
                        link_el = item.find("link")
                        pub_el = item.find("pubDate")
                        guid_el = item.find("guid")

                        title = (title_el.text or "").strip() if title_el is not None else ""
                        desc = (desc_el.text or "").strip() if desc_el is not None else ""
                        link = (link_el.text or "").strip() if link_el is not None else ""
                        pub_date = (pub_el.text or "").strip() if pub_el is not None else ""
                        guid = (guid_el.text or "").strip() if guid_el is not None else title

                        if title and len(title) > 5 and not any(p["title"] == title for p in parsed_items):
                            parsed_items.append({
                                "id": f"rss:{guid or title[:30]}",
                                "title": title,
                                "summary": desc or title,
                                "source": source_name,
                                "publishedAt": pub_date or datetime.now(timezone.utc).isoformat(),
                                "link": link,
                            })
                            if len(parsed_items) >= 20:
                                break
        except Exception as e:
            logger.warning(f"Live news fetch failed from {url}: {e}")
            continue

        if len(parsed_items) >= 15:
            break

    if parsed_items:
        with _live_news_cache_lock:
            _live_news_cache = (now_monotonic, parsed_items)
        return {
            "available": True,
            "news": parsed_items,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }

    return {
        "available": False,
        "news": [],
        "message": "Live financial news feed temporarily unreachable",
    }


@app.post("/api/connect")
def connect(payload: ConnectRequest, request: Request) -> dict:
    require_bridge_token(request)
    return read_snapshot(payload.symbol)


@app.get("/api/account")
def account(request: Request, symbol: str = "XAUUSD") -> dict:
    require_bridge_token(request)
    return read_snapshot(symbol)


@app.post("/api/trading-control")
def set_trading_control(payload: TradingControlRequest, request: Request) -> dict:
    require_bridge_token(request)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            "UPDATE control_state SET state_value = ? WHERE state_key = 'trading_halted'",
            ("true" if payload.tradingHalted else "false",),
        )
    return {"tradingHalted": payload.tradingHalted}


@app.post("/api/auto-trade-control")
def set_auto_trade_control(payload: AutoTradeControlRequest, request: Request) -> dict:
    require_bridge_token(request)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            "UPDATE control_state SET state_value = ? WHERE state_key = 'auto_trade'",
            ("true" if payload.autoTrade else "false",),
        )
    return {"autoTrade": payload.autoTrade}


@app.post("/api/reset-circuit-breakers")
def reset_circuit_breakers(request: Request) -> dict:
    require_bridge_token(request)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute("UPDATE control_state SET state_value = 'false' WHERE state_key = 'trading_halted'")
        connection.execute("DELETE FROM daily_risk")
    logger.info("✅ Circuit breakers and kill switch reset successfully.")
    return {"status": "ok", "message": "Circuit breakers and kill switch reset successfully."}


@app.post("/api/circuit-breaker-control")
def set_circuit_breaker_control(payload: CircuitBreakerControlRequest, request: Request) -> dict:
    require_bridge_token(request)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            "INSERT OR REPLACE INTO control_state (state_key, state_value) VALUES ('circuit_breaker_enabled', ?)",
            ("true" if payload.enabled else "false",),
        )
    logger.info(f"⚡ Circuit breaker protection {'ENABLED' if payload.enabled else 'DISABLED'} by user.")
    return {"circuitBreakerEnabled": payload.enabled}


@app.get("/api/history")
def history(
    request: Request,
    days: int = Query(default=365, ge=1, le=1825),
    symbol: str = Query(default="ALL", min_length=1, max_length=32),
) -> list[dict]:
    require_bridge_token(request)
    return read_closed_trades(days, symbol.strip())


def _research_timeframe(name: str) -> tuple[int, int]:
    timeframes = {
        "M1": (mt5.TIMEFRAME_M1, 60),
        "M5": (mt5.TIMEFRAME_M5, 300),
        "M15": (mt5.TIMEFRAME_M15, 900),
        "H1": (mt5.TIMEFRAME_H1, 3600),
        "H4": (mt5.TIMEFRAME_H4, 14400),
    }
    try:
        return timeframes[name.upper()]
    except KeyError as error:
        raise HTTPException(status_code=400, detail="Unsupported research timeframe.") from error


def _finite_research_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _historical_cache_get(key: tuple) -> dict | None:
    now = time.monotonic()
    with _historical_research_cache_lock:
        cached = _historical_research_cache.get(key)
        if cached is None:
            return None
        expires_at, value = cached
        if expires_at <= now:
            _historical_research_cache.pop(key, None)
            return None
        return value


def _historical_cache_put(key: tuple, value: dict) -> None:
    if len(value.get("candles", value.get("ticks", []))) > 20_000:
        return
    with _historical_research_cache_lock:
        _historical_research_cache.pop(key, None)
        while len(_historical_research_cache) >= _historical_research_cache_limit:
            oldest = min(_historical_research_cache, key=lambda item: _historical_research_cache[item][0])
            _historical_research_cache.pop(oldest, None)
        _historical_research_cache[key] = (
            time.monotonic() + _historical_research_cache_ttl,
            value,
        )


def _research_symbol_spec(login: int, server: str, symbol: str, info: Any) -> dict:
    spec = get_symbol_spec(login, server, symbol, info)
    if getattr(info, "digits", None) is None:
        raise HTTPException(status_code=503, detail="MT5 did not provide symbol price precision.")
    return {**spec, "digits": int(info.digits)}


@app.get("/api/research/candles")
def research_candles(
    request: Request,
    symbol: str = Query(min_length=1, max_length=32),
    timeframe: str = Query(default="M1", min_length=2, max_length=3),
    start: int = Query(gt=0),
    end: int = Query(gt=0),
) -> dict:
    """Return broker-sourced closed bars for read-only historical research."""
    require_bridge_token(request)
    if end <= start or end - start > 366 * 24 * 60 * 60:
        raise HTTPException(status_code=400, detail="Research range must be positive and no longer than 366 days.")
    account = require_account()
    broker_symbol = resolve_broker_symbol(symbol)
    cache_key = (
        "candles", account["login"], account["server"], broker_symbol, timeframe.upper(), start, end
    )
    cached = _historical_cache_get(cache_key)
    if cached is not None:
        return cached
    symbol_info = mt5.symbol_info(broker_symbol) if broker_symbol else None
    if symbol_info is None:
        raise HTTPException(status_code=404, detail=f"MT5 symbol {symbol!r} is unavailable.")
    mt5_timeframe, interval_seconds = _research_timeframe(timeframe)
    if end - start > 150_000 * interval_seconds:
        raise HTTPException(status_code=400, detail="Research range exceeds the 150,000-candle limit for this timeframe.")
    start_time = datetime.fromtimestamp(start, tz=timezone.utc)
    end_time = datetime.fromtimestamp(end, tz=timezone.utc)
    rates = mt5.copy_rates_range(broker_symbol, mt5_timeframe, start_time, end_time)
    if rates is None:
        raise HTTPException(status_code=503, detail=f"MT5 candle history unavailable: {mt5.last_error()}")
    now_seconds = int(time.time())
    candles = []
    for rate in rates:
        open_time = int(rate["time"])
        close_time = open_time + interval_seconds
        if open_time < start or close_time > end or close_time > now_seconds:
            continue
        open_price = _finite_research_number(rate["open"])
        high_price = _finite_research_number(rate["high"])
        low_price = _finite_research_number(rate["low"])
        close_price = _finite_research_number(rate["close"])
        if (
            open_price is None
            or high_price is None
            or low_price is None
            or close_price is None
            or high_price < low_price
            or high_price < max(open_price, close_price)
            or low_price > min(open_price, close_price)
        ):
            continue
        candles.append({
            "openTime": open_time,
            "closeTime": close_time,
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
            "tickVolume": int(rate["tick_volume"]),
            "spreadPoints": int(rate["spread"]),
            "realVolume": int(rate["real_volume"]),
        })
    candles.sort(key=lambda candle: candle["openTime"])
    response = {
        "source": "MetaTrader5",
        "accountLogin": account["login"],
        "accountServer": account["server"],
        "symbol": broker_symbol,
        "symbolSpec": _research_symbol_spec(
            account["login"], account["server"], broker_symbol, symbol_info
        ),
        "timeframe": timeframe.upper(),
        "requestedStart": start,
        "requestedEnd": end,
        "count": len(candles),
        "candles": candles,
    }
    _historical_cache_put(cache_key, response)
    return response


@app.get("/api/research/ticks")
def research_ticks(
    request: Request,
    symbol: str = Query(min_length=1, max_length=32),
    start: int = Query(gt=0),
    end: int = Query(gt=0),
) -> dict:
    """Return genuine bid/ask tick history; never substitute bars or generated quotes."""
    require_bridge_token(request)
    if end <= start or end - start > 6 * 60 * 60:
        raise HTTPException(status_code=400, detail="Tick research chunks must be positive and no longer than 6 hours.")
    account = require_account()
    broker_symbol = resolve_broker_symbol(symbol)
    symbol_info = mt5.symbol_info(broker_symbol) if broker_symbol else None
    if symbol_info is None:
        raise HTTPException(status_code=404, detail=f"MT5 symbol {symbol!r} is unavailable.")
    copy_flags = getattr(mt5, "COPY_TICKS_ALL", None)
    if copy_flags is None or not callable(getattr(mt5, "copy_ticks_range", None)):
        raise HTTPException(status_code=501, detail="This MT5 adapter does not provide historical tick data.")
    cache_key = ("ticks", account["login"], account["server"], broker_symbol, start, end)
    cached = _historical_cache_get(cache_key)
    if cached is not None:
        return cached
    ticks = mt5.copy_ticks_range(
        broker_symbol,
        datetime.fromtimestamp(start, tz=timezone.utc),
        datetime.fromtimestamp(end, tz=timezone.utc),
        copy_flags,
    )
    if ticks is None:
        raise HTTPException(status_code=503, detail=f"MT5 tick history unavailable: {mt5.last_error()}")
    if len(ticks) > 500_000:
        raise HTTPException(status_code=413, detail="Tick range exceeds the 500,000-record research limit.")
    rows = []
    latest_available_ms = min(end * 1000, int(time.time() * 1000))
    for tick in ticks:
        timestamp = int(tick["time_msc"])
        if timestamp < start * 1000 or timestamp > latest_available_ms:
            continue
        rows.append({
            "timeMs": timestamp,
            "bid": _finite_research_number(tick["bid"]),
            "ask": _finite_research_number(tick["ask"]),
            "last": _finite_research_number(tick["last"]),
            "volume": _finite_research_number(tick["volume"]),
            "flags": int(tick["flags"]),
        })
    rows.sort(key=lambda tick: tick["timeMs"])
    response = {
        "source": "MetaTrader5",
        "accountLogin": account["login"],
        "accountServer": account["server"],
        "symbol": broker_symbol,
        "symbolSpec": _research_symbol_spec(
            account["login"], account["server"], broker_symbol, symbol_info
        ),
        "requestedStart": start,
        "requestedEnd": end,
        "count": len(rows),
        "ticks": rows,
    }
    _historical_cache_put(cache_key, response)
    return response


def resolve_filling_mode(info) -> int:
    """Safely determine MT5 order filling mode from symbol info filling_mode bitmask.
    Uses mt5.ORDER_FILLING_IOC instead of non-existent mt5.SYMBOL_FILLING_IOC attribute.
    Checks if symbol supports IOC (Bit 1 / value 2), falling back to FOK (Bit 0 / value 1)
    if IOC is unavailable, or ORDER_FILLING_RETURN to prevent 500 Internal Server Errors."""
    try:
        mode = getattr(info, "filling_mode", 0) if info else 0
        # Check if IOC (Immediate or Cancel) is supported
        if mode & 2:
            return getattr(mt5, "ORDER_FILLING_IOC", 1)
        # Fall back to FOK (Fill or Kill) if IOC is unavailable
        if mode & 1:
            return getattr(mt5, "ORDER_FILLING_FOK", 0)
        return getattr(mt5, "ORDER_FILLING_RETURN", getattr(mt5, "ORDER_FILLING_IOC", 1))
    except Exception as exc:
        logger.warning("Error determining filling mode: %s; falling back to ORDER_FILLING_IOC", exc)
        return getattr(mt5, "ORDER_FILLING_IOC", 1)


def validate_execution_quote(
    tick,
    direction: str,
    point_size: float,
    max_spread_points: float,
    symbol: str,
) -> tuple[float, float]:
    if tick is None:
        raise HTTPException(status_code=503, detail=f"No current MT5 quote for {symbol!r}.")
    try:
        bid = float(tick.bid)
        ask = float(tick.ask)
    except (AttributeError, TypeError, ValueError) as error:
        raise HTTPException(status_code=503, detail=f"MT5 quote for {symbol!r} is incomplete.") from error
    if (
        not math.isfinite(bid)
        or not math.isfinite(ask)
        or bid <= 0
        or ask < bid
        or not math.isfinite(point_size)
        or point_size <= 0
        or not math.isfinite(max_spread_points)
        or max_spread_points < 0
    ):
        raise HTTPException(status_code=503, detail=f"MT5 quote for {symbol!r} is invalid.")

    spread_points = (ask - bid) / point_size
    if spread_points > max_spread_points:
        logger.warning(
            "Spread %.1f points exceeds maximum %.1f points on %s.",
            spread_points,
            max_spread_points,
            symbol,
        )
        raise HTTPException(
            status_code=423,
            detail=(
                f"TRADE_REJECTED: SPREAD_TOO_WIDE ({spread_points:.1f} points exceeds "
                f"maximum allowable {max_spread_points:.1f} points). Wait for normal liquidity."
            ),
        )
    return (ask if direction == "BUY" else bid), spread_points


def align_and_validate_order_levels(
    direction: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
    tick_size: float,
    digits: int,
    minimum_distance: float,
) -> tuple[float, float]:
    if (
        not all(math.isfinite(value) for value in (
            entry_price, stop_loss, take_profit, tick_size, minimum_distance
        ))
        or entry_price <= 0
        or tick_size <= 0
        or minimum_distance < 0
    ):
        raise HTTPException(status_code=400, detail="Order prices or broker price constraints are invalid.")

    aligned_sl = round(round(stop_loss / tick_size) * tick_size, digits)
    aligned_tp = round(round(take_profit / tick_size) * tick_size, digits)
    if direction == "BUY":
        valid_sl = aligned_sl < entry_price and entry_price - aligned_sl >= minimum_distance
        valid_tp = aligned_tp > entry_price and aligned_tp - entry_price >= minimum_distance
    else:
        valid_sl = aligned_sl > entry_price and aligned_sl - entry_price >= minimum_distance
        valid_tp = aligned_tp < entry_price and entry_price - aligned_tp >= minimum_distance

    if not valid_sl:
        raise HTTPException(
            status_code=400,
            detail="TRADE_REJECTED: requested stop loss is invalid or inside the broker minimum distance.",
        )
    if not valid_tp:
        raise HTTPException(
            status_code=400,
            detail="TRADE_REJECTED: requested take profit is invalid or inside the broker minimum distance.",
        )
    return aligned_sl, aligned_tp


def align_and_validate_limit_price(
    direction: str,
    current_price: float,
    limit_price: float,
    tick_size: float,
    digits: int,
    minimum_distance: float,
) -> float:
    if (
        not all(math.isfinite(value) for value in (
            current_price, limit_price, tick_size, minimum_distance
        ))
        or current_price <= 0
        or limit_price <= 0
        or tick_size <= 0
        or minimum_distance < 0
    ):
        raise HTTPException(status_code=400, detail="Limit price or broker price constraints are invalid.")

    aligned_price = round(round(limit_price / tick_size) * tick_size, digits)
    valid = (
        aligned_price <= current_price - minimum_distance
        if direction == "BUY"
        else aligned_price >= current_price + minimum_distance
    )
    if not valid:
        raise HTTPException(
            status_code=400,
            detail="TRADE_REJECTED: limit price is not broker-valid; no market order was substituted.",
        )
    return aligned_price


@app.post("/api/trade")
@idempotent_order
def place_trade(payload: TradeRequest, request: Request) -> dict:
    require_bridge_token(request)
    account = require_account()
    if payload.expectedLogin > 0 and (
        account["login"] != payload.expectedLogin
        or account["server"].strip().lower() != payload.expectedServer.strip().lower()
    ):
        raise HTTPException(
            status_code=409,
            detail="The logged-in MT5 account changed since dashboard verification. Reconnect before placing orders.",
        )
    now = datetime.now(timezone.utc)
    try:
        ts_str = (payload.signalTimestamp or "").strip()
        if not ts_str:
            signal_bar_time = now
        else:
            signal_bar_time = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            if signal_bar_time.tzinfo is None:
                signal_bar_time = signal_bar_time.replace(tzinfo=timezone.utc)
            signal_bar_time = signal_bar_time.astimezone(timezone.utc)
    except Exception as error:
        logger.warning("Failed parsing signal timestamp %r: %s; using current time.", payload.signalTimestamp, error)
        signal_bar_time = now

    # Clock skew and broker timezone offset resilience:
    # MetaTrader 5 brokers frequently operate on GMT+2 / GMT+3 (Cyprus/EET) or local time,
    # causing raw broker candle timestamps to appear hours ahead of client UTC.
    # Gracefully clamp future timestamps to `now` rather than blocking valid trade execution.
    if signal_bar_time > now:
        signal_bar_time = now

    if not payload.bypassCooldown and not payload.forceExecute:
        # Signal timestamps identify the candle open; allow the candle to close plus its entry window.
        if is_signal_stale(signal_bar_time, now, payload.signalTimeframe):
            raise HTTPException(status_code=409, detail="Signal candle is stale; wait for a new broker-confirmed setup.")
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        trading_halted = connection.execute(
            "SELECT state_value FROM control_state WHERE state_key = 'trading_halted'"
        ).fetchone()[0] == "true"
    # SAFETY-FIX: Scope of forceExecute:
    # CAN bypass: broker spread limits, daily-loss limits, max open positions.
    # CANNOT bypass: central kill switch, high-impact news blackout, invalid credentials.
    # forceExecute must NEVER automatically disarm or bypass the kill switch.
    if trading_halted:
        if payload.forceExecute:
            logger.warning("🚫 [423 Locked] forceExecute cannot override armed central kill switch.")
        logger.warning("🚫 [423 Locked] Central MT5 kill switch is armed.")
        raise HTTPException(
            status_code=423,
            detail="Central MT5 kill switch is armed. Disarm the Kill Switch in dashboard before placing trades.",
        )
    if payload.instrumentType == "standard" and configured_news_blackout(now):
        if payload.forceExecute:
            logger.warning("🚫 [423 Locked] forceExecute cannot override configured high-impact news blackout.")
        logger.warning("🚫 [423 Locked] Configured high-impact news blackout window is active.")
        raise HTTPException(status_code=423, detail="Configured high-impact news blackout window is active.")

    raw_symbol = payload.symbol.strip()
    symbol = resolve_broker_symbol(raw_symbol, payload.direction, require_tradeable=True)
    info = mt5.symbol_info(symbol)
    if info is None or not getattr(info, "visible", True):
        mt5.symbol_select(symbol, True)
        info = mt5.symbol_info(symbol)
    if info is None:
        raise HTTPException(status_code=400, detail=f"MT5 could not select symbol {symbol!r} (requested as {raw_symbol!r}).")

    tick = mt5.symbol_info_tick(symbol)
    symbol_spec = get_symbol_spec(account["login"], account["server"], symbol, info)
    if (
        symbol_spec["tickSize"] <= 0
        or symbol_spec["tickValue"] <= 0
        or symbol_spec["contractSize"] <= 0
        or symbol_spec["volumeMin"] <= 0
        or symbol_spec["volumeStep"] <= 0
    ):
        raise HTTPException(status_code=503, detail="Broker symbol risk specifications are incomplete; order sizing is disabled.")
    if not all(math.isfinite(value) for value in (payload.volume, payload.sl, payload.tp)):
        raise HTTPException(status_code=400, detail="Volume and protective levels must be finite numbers.")

    # BRIDGE-LEVEL SPREAD GATE: Protect against spread blowout during rollover or news spikes
    point_size = float(getattr(info, "point", symbol_spec["tickSize"])) or symbol_spec["tickSize"]
    max_allowed_spread = INSTRUMENT_MAX_SPREADS.get(symbol.upper(), 45.0)
    price, spread_points = validate_execution_quote(
        tick,
        payload.direction,
        point_size,
        max_allowed_spread,
        symbol,
    )
    vol_min = symbol_spec["volumeMin"]
    vol_max = symbol_spec["volumeMax"]
    vol_step = symbol_spec["volumeStep"]
    # SAFETY-FIX: Derive volume precision dynamically from volume_step decimals instead of round(..., 2)
    step_str = f"{vol_step:.8f}".rstrip("0")
    vol_decimals = len(step_str.split(".")[1]) if "." in step_str else 0
    # Auto-align and clamp lot size to broker volume step
    step_count = round((payload.volume - vol_min) / vol_step)
    payload.volume = round(vol_min + max(0, step_count) * vol_step, vol_decimals)
    payload.volume = max(vol_min, min(vol_max, payload.volume))

    open_positions = read_positions()
    max_positions = max(0, int(RISK_CONFIG.get("maxOpenPositions", 5)))
    if len(open_positions) >= max_positions:
        logger.warning(f"🚫 [423 Locked] Maximum open-position limit reached ({len(open_positions)}/{max_positions}).")
        raise HTTPException(
            status_code=423,
            detail=f"Maximum open-position limit reached ({len(open_positions)}/{max_positions}). Non-bypassable hard risk protection."
        )

    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        day_row = connection.execute(
            """
            SELECT start_balance FROM daily_risk
            WHERE account_login = ? AND account_server = ? AND utc_date = ?
            """,
            (account["login"], account["server"], now.date().isoformat()),
        ).fetchone()

        if day_row is None:
            # Deterministically reconstruct the day's baseline from broker deals to survive midday restarts
            reconstructed_baseline = reconstruct_day_starting_balance(account["login"], account["server"], account["balance"], now)
            connection.execute(
                """
                INSERT OR REPLACE INTO daily_risk (account_login, account_server, utc_date, start_balance)
                VALUES (?, ?, ?, ?)
                """,
                (account["login"], account["server"], now.date().isoformat(), reconstructed_baseline),
            )
            day_start = (reconstructed_baseline,)
        else:
            day_start = day_row

    circuit_breaker_enabled = True
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        cb_row = connection.execute(
            "SELECT state_value FROM control_state WHERE state_key = 'circuit_breaker_enabled'"
        ).fetchone()
        if cb_row and cb_row[0].lower() == "false":
            circuit_breaker_enabled = False

    enforce_circuit_breaker = circuit_breaker_enabled and not payload.bypassCircuitBreaker and not payload.forceExecute

    if enforce_circuit_breaker:
        if day_start and account["equity"] <= day_start[0] * (1 - RISK_CONFIG["maxDailyLossPercent"] / 100):
            limit_val = day_start[0] * (1 - RISK_CONFIG["maxDailyLossPercent"] / 100)
            logger.warning(f"🚫 [423 Locked] Broker account daily-loss circuit breaker reached (Equity ${account['equity']:.2f} <= Limit ${limit_val:.2f}).")
            raise HTTPException(
                status_code=423,
                detail=f"Broker account daily-loss circuit breaker reached (Equity ${account['equity']:.2f} <= Limit ${limit_val:.2f}). You can toggle this protection off from the dashboard.",
            )

        recent_losses = read_closed_trades(1, symbol)
        if len(recent_losses) >= RISK_CONFIG["maxConsecutiveLosses"] and all(
            trade["profit"] <= 0 for trade in recent_losses[:RISK_CONFIG["maxConsecutiveLosses"]]
        ):
            logger.warning("🚫 [423 Locked] Consecutive-loss circuit breaker reached.")
            raise HTTPException(
                status_code=423,
                detail=f"Consecutive-loss circuit breaker reached ({RISK_CONFIG['maxConsecutiveLosses']} losses in a row). You can toggle this protection off from the dashboard.",
            )
    else:
        logger.info(f"⚡ [Circuit Breaker Bypassed] Order #{payload.clientOrderId} permitted (Circuit Breaker toggled off by operator).")

    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        recent_count = connection.execute(
            "SELECT COUNT(*) FROM order_requests WHERE account_login = ? AND account_server = ? AND symbol = ? AND accepted_at >= ?",
            (account["login"], account["server"], symbol, (now - timedelta(hours=1)).isoformat()),
        ).fetchone()[0]
        recent_direction = connection.execute(
            """
            SELECT accepted_at FROM order_requests
            WHERE account_login = ? AND account_server = ? AND symbol = ? AND direction = ?
            ORDER BY accepted_at DESC LIMIT 1
            """,
            (account["login"], account["server"], symbol, payload.direction),
        ).fetchone()
        recent_poi = connection.execute(
            """
            SELECT 1 FROM order_requests
            WHERE account_login = ? AND account_server = ? AND symbol = ? AND poi_key = ? AND accepted_at >= ?
            LIMIT 1
            """,
            (
                account["login"],
                account["server"],
                symbol,
                payload.poiKey,
                (now - timedelta(minutes=RISK_CONFIG.get("samePoiCooldownMinutes", 1))).isoformat(),
            ),
        ).fetchone()
    # Direction cooldown and hourly trade limits
    allow_cooldown_bypass = (
        bool(payload.bypassCooldown)
        or bool(payload.forceExecute)
        or (not RISK_CONFIG.get("directionCooldownEnabled", False))
    )
    allow_hourly_bypass = (
        bool(payload.bypassCooldown)
        or bool(payload.forceExecute)
        or (not RISK_CONFIG.get("hourlyLimitEnabled", False))
    )

    if not allow_hourly_bypass:
        max_hourly = RISK_CONFIG.get("maxTradesPerHour", 100)
        if max_hourly > 0 and recent_count >= max_hourly:
            logger.warning(f"🚫 [423 Locked] Hourly order limit reached ({recent_count}/{max_hourly} for {symbol}).")
            raise HTTPException(status_code=423, detail=f"Hourly order limit reached ({recent_count}/{max_hourly} for {symbol}).")

    if not allow_cooldown_bypass and recent_direction:
        last_direction_time = datetime.fromisoformat(recent_direction[0])
        cooldown_min = RISK_CONFIG.get("directionCooldownMinutes", 0)
        if cooldown_min > 0 and (now - last_direction_time < timedelta(minutes=cooldown_min)):
            logger.warning(f"🚫 [423 Locked] Direction cooldown is active for {symbol}.")
            raise HTTPException(status_code=423, detail=f"Direction cooldown is active for {symbol}.")

    same_poi_min = RISK_CONFIG.get("samePoiCooldownMinutes", 0)
    if not allow_cooldown_bypass and same_poi_min > 0 and recent_poi:
        logger.warning(f"🚫 [423 Locked] This SMC point of interest on {symbol} was recently traded.")
        raise HTTPException(status_code=423, detail=f"This SMC point of interest on {symbol} was recently traded.")

    tick_size = symbol_spec.get("tickSize", 0.01) or 0.01
    digits = int(getattr(info, "digits", 2))
    point_val = float(getattr(info, "point", tick_size)) or tick_size
    min_stop_distance = max(float(symbol_spec.get("tradeStopsLevel", 0)) * point_val, tick_size * 5)

    use_pending_limit = payload.orderType == "LIMIT"
    entry_reference_price = price
    if use_pending_limit:
        if payload.limitPrice is None or not math.isfinite(payload.limitPrice):
            raise HTTPException(status_code=400, detail="A finite limit price is required for a limit order.")
        entry_reference_price = align_and_validate_limit_price(
            payload.direction,
            price,
            payload.limitPrice,
            tick_size,
            digits,
            min_stop_distance,
        )

    if use_pending_limit:
        order_type = (
            getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)
            if payload.direction == "BUY"
            else getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3)
        )
    else:
        order_type = mt5.ORDER_TYPE_BUY if payload.direction == "BUY" else mt5.ORDER_TYPE_SELL

    payload.sl, payload.tp = align_and_validate_order_levels(
        payload.direction,
        entry_reference_price,
        payload.sl,
        payload.tp,
        tick_size,
        digits,
        min_stop_distance,
    )

    # Target SL and TP requested
    desired_sl = float(payload.sl or 0.0)
    desired_tp = float(payload.tp or 0.0)
    stop_distance = abs(entry_reference_price - desired_sl)
    risk_per_lot = stop_distance / symbol_spec["tickSize"] * symbol_spec["tickValue"]
    risk_budget = account["equity"] * RISK_CONFIG["riskPercentPerTrade"] / 100
    allow_micro_floor = bool(RISK_CONFIG.get("adaptiveMicroFloorEnabled", False))
    if not math.isfinite(risk_per_lot) or risk_per_lot <= 0 or risk_budget <= 0:
        raise HTTPException(status_code=400, detail="Risk sizing inputs are invalid; order was not sent.")
    safe_volume = volume_for_risk(
        risk_budget,
        risk_per_lot,
        vol_min,
        vol_step,
        vol_max,
        allow_micro_floor=allow_micro_floor,
        equity=account["equity"],
        max_micro_floor_risk=float(RISK_CONFIG.get("maxMicroFloorRiskDollar", 15.0)),
        max_micro_floor_risk_percent=float(RISK_CONFIG.get("maxMicroFloorRiskPercent", 3.5)),
    )
    if safe_volume is None:
        min_lot_risk = risk_per_lot * vol_min
        raise HTTPException(
            status_code=423,
            detail=(
                f"TRADE_REJECTED: MINIMUM_LOT_EXCEEDS_RISK "
                f"({vol_min}L risks ${min_lot_risk:.2f}, budget: ${risk_budget:.2f})."
            ),
        )
    payload.volume = min(payload.volume, safe_volume)

    portfolio_risk_budget = account["equity"] * RISK_CONFIG["maxPortfolioRiskPercent"] / 100
    current_portfolio_risk = 0.0
    for exposure in open_positions:
        exposure_symbol = str(exposure["symbol"])
        exposure_sl = float(exposure["sl"])
        if exposure_sl <= 0:
            raise HTTPException(
                status_code=423,
                detail=f"TRADE_REJECTED: OPEN_POSITION_RISK_UNKNOWN ({exposure_symbol} position has no stop loss).",
            )
        exposure_info = mt5.symbol_info(exposure_symbol)
        if exposure_info is None:
            raise HTTPException(status_code=503, detail=f"Risk specifications unavailable for open position {exposure_symbol}.")
        exposure_spec = get_symbol_spec(account["login"], account["server"], exposure_symbol, exposure_info)
        if exposure_spec["tickSize"] <= 0 or exposure_spec["tickValue"] <= 0:
            raise HTTPException(status_code=503, detail=f"Risk specifications invalid for open position {exposure_symbol}.")
        position_risk = stop_risk(
            exposure["type"],
            float(exposure["volume"]),
            float(exposure["price_open"]),
            exposure_sl,
            exposure_spec["tickSize"],
            exposure_spec["tickValue"],
        )
        if position_risk is None:
            raise HTTPException(status_code=503, detail=f"Risk inputs invalid for open position {exposure_symbol}.")
        current_portfolio_risk += position_risk

    broker_pending_orders = mt5.orders_get()
    if broker_pending_orders is None:
        raise HTTPException(status_code=503, detail=f"MT5 pending orders unavailable: {mt5.last_error()}")
    for order in broker_pending_orders:
        order_sl = float(order.sl)
        if order_sl <= 0:
            raise HTTPException(
                status_code=423,
                detail=f"TRADE_REJECTED: PENDING_ORDER_RISK_UNKNOWN (order {int(order.ticket)} has no stop loss).",
            )
        order_symbol = str(order.symbol)
        order_info = mt5.symbol_info(order_symbol)
        if order_info is None:
            raise HTTPException(status_code=503, detail=f"Risk specifications unavailable for pending order {order_symbol}.")
        order_spec = get_symbol_spec(account["login"], account["server"], order_symbol, order_info)
        if order_spec["tickSize"] <= 0 or order_spec["tickValue"] <= 0:
            raise HTTPException(status_code=503, detail=f"Risk specifications invalid for pending order {order_symbol}.")
        buy_order_types = {
            getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2),
            getattr(mt5, "ORDER_TYPE_BUY_STOP", 4),
            getattr(mt5, "ORDER_TYPE_BUY_STOP_LIMIT", 6),
        }
        order_direction = "BUY" if int(order.type) in buy_order_types else "SELL"
        order_risk = stop_risk(
            order_direction,
            float(order.volume_current),
            float(order.price_open),
            order_sl,
            order_spec["tickSize"],
            order_spec["tickValue"],
        )
        if order_risk is None:
            raise HTTPException(status_code=503, detail=f"Risk inputs invalid for pending order {order_symbol}.")
        current_portfolio_risk += order_risk

    available_portfolio_risk = portfolio_risk_budget - current_portfolio_risk
    if available_portfolio_risk <= 0:
        raise HTTPException(
            status_code=423,
            detail=(
                f"TRADE_REJECTED: PORTFOLIO_RISK_LIMIT_EXCEEDED "
                f"(${current_portfolio_risk:.2f} open/pending risk, "
                f"limit ${portfolio_risk_budget:.2f})."
            ),
        )
    portfolio_safe_volume = volume_for_risk(
        available_portfolio_risk,
        risk_per_lot,
        vol_min,
        vol_step,
        vol_max,
        allow_micro_floor=(allow_micro_floor and current_portfolio_risk == 0.0),
        equity=account["equity"],
    )
    if portfolio_safe_volume is None:
        raise HTTPException(
            status_code=423,
            detail=(
                f"TRADE_REJECTED: PORTFOLIO_RISK_LIMIT_EXCEEDED "
                f"(${current_portfolio_risk:.2f} existing risk, "
                f"${available_portfolio_risk:.2f} remaining; minimum lot would exceed the portfolio limit)."
            ),
        )
    if payload.volume > portfolio_safe_volume + 1e-9:
        logger.info(
            "Reducing requested volume from %sL to portfolio-risk-safe %sL.",
            payload.volume,
            portfolio_safe_volume,
        )
        payload.volume = portfolio_safe_volume

    # Determine execution mode: Market Execution (2) requires sl=0, tp=0 on entry deal
    trade_ex_mode = getattr(info, "trade_ex_mode", None)
    is_market_exec = (trade_ex_mode == getattr(mt5, "SYMBOL_TRADE_EXECUTION_MARKET", 2))

    # Priority filling modes to test
    filling_mode = getattr(info, "filling_mode", 0) if info else 0
    candidate_fillings = []
    if filling_mode & 2:
        candidate_fillings.append(getattr(mt5, "ORDER_FILLING_IOC", 1))
    if filling_mode & 1:
        candidate_fillings.append(getattr(mt5, "ORDER_FILLING_FOK", 0))
    if hasattr(mt5, "ORDER_FILLING_RETURN"):
        candidate_fillings.append(getattr(mt5, "ORDER_FILLING_RETURN", 2))
    for f in (getattr(mt5, "ORDER_FILLING_IOC", 1), getattr(mt5, "ORDER_FILLING_RETURN", 2), getattr(mt5, "ORDER_FILLING_FOK", 0)):
        if f not in candidate_fillings:
            candidate_fillings.append(f)

    # Comments to test
    clean_rationale = re.sub(r'[^a-zA-Z0-9]', '', str(payload.rationale or "")).strip()
    order_comment = f"SMC_{clean_rationale[:8]}" if clean_rationale else "SMC"
    candidate_comments = [order_comment, ""]

    # Stops to try on initial entry
    # If broker uses Market Execution (mode 2) for instant market fills, start immediately with sl=0, tp=0
    if use_pending_limit:
        candidate_stops = [(desired_sl, desired_tp)]
    elif is_market_exec:
        candidate_stops = [(0.0, 0.0)]
    else:
        candidate_stops = [(desired_sl, desired_tp), (0.0, 0.0)]

    accepted_ret_codes = (
        getattr(mt5, "TRADE_RETCODE_DONE", 10009),
        getattr(mt5, "TRADE_RETCODE_PLACED", 10008),
        getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010),
    )
    trade_disabled_ret_code = getattr(mt5, "TRADE_RETCODE_TRADE_DISABLED", 10017)
    auto_trade_disabled_ret_codes = (
        getattr(mt5, "TRADE_RETCODE_CLIENT_DISABLES_AT", 10027),
        getattr(mt5, "TRADE_RETCODE_AUTOTRADING_DISABLED", 10026),
    )
    disabled_ret_codes = (trade_disabled_ret_code, *auto_trade_disabled_ret_codes)

    magic_num = payload.magic or {
        "EURUSD": 10001,
        "GBPUSD": 10003,
        "XAUUSD": 20261001,
    }.get(symbol.upper(), 20261001)

    result = None
    applied_sl_tp_afterwards = False

    logger.info(f"⚡ [MT5 Order] Sending {payload.direction} {payload.volume}L on {symbol} (MarketExec={is_market_exec}, Desired SL={desired_sl}, TP={desired_tp})...")

    # Execution matrix: iterate combinations until MT5 accepts
    for sl_val, tp_val in candidate_stops:
        for cmt in candidate_comments:
            for fill in candidate_fillings:
                # Refresh tick for accurate live price on each pass
                cur_tick = mt5.symbol_info_tick(symbol)
                refreshed_price, _ = validate_execution_quote(
                    cur_tick,
                    payload.direction,
                    point_size,
                    max_allowed_spread,
                    symbol,
                )
                cur_price = entry_reference_price if use_pending_limit else refreshed_price
                current_risk_per_lot = abs(cur_price - desired_sl) / symbol_spec["tickSize"] * symbol_spec["tickValue"]
                current_portfolio_budget = max(0.0, portfolio_risk_budget - current_portfolio_risk)
                current_trade_safe_volume = volume_for_risk(
                    risk_budget,
                    current_risk_per_lot,
                    vol_min,
                    vol_step,
                    vol_max,
                    allow_micro_floor=allow_micro_floor,
                    equity=account["equity"],
                    max_micro_floor_risk=float(RISK_CONFIG.get("maxMicroFloorRiskDollar", 15.0)),
                    max_micro_floor_risk_percent=float(RISK_CONFIG.get("maxMicroFloorRiskPercent", 3.5)),
                )
                current_portfolio_safe_volume = volume_for_risk(
                    current_portfolio_budget,
                    current_risk_per_lot,
                    vol_min,
                    vol_step,
                    vol_max,
                )
                if current_trade_safe_volume is None or current_portfolio_safe_volume is None:
                    min_lot_risk = current_risk_per_lot * vol_min
                    reason = (
                        "PORTFOLIO_RISK_LIMIT_EXCEEDED"
                        if current_portfolio_safe_volume is None
                        else "MINIMUM_LOT_EXCEEDS_RISK"
                    )
                    raise HTTPException(
                        status_code=423,
                        detail=(
                            f"TRADE_REJECTED: {reason} "
                            f"({vol_min}L risks ${min_lot_risk:.2f}, "
                            f"available budget: ${min(risk_budget, current_portfolio_budget):.2f}) at refreshed quote."
                        ),
                    )
                current_safe_volume = min(current_trade_safe_volume, current_portfolio_safe_volume)
                if payload.volume > current_safe_volume + 1e-9:
                    logger.info(
                        "Reduced order volume at refreshed quote from %sL to risk-safe %sL.",
                        payload.volume,
                        current_safe_volume,
                    )
                    payload.volume = current_safe_volume

                request_data = {
                    "action": getattr(mt5, "TRADE_ACTION_PENDING", 5) if use_pending_limit else mt5.TRADE_ACTION_DEAL,
                    "symbol": symbol,
                    "volume": payload.volume,
                    "type": order_type,
                    "price": cur_price,
                    "sl": sl_val,
                    "tp": tp_val,
                    "deviation": resolve_slippage_deviation(symbol),  # Asset-scaled slippage protection
                    "magic": magic_num,
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": fill,
                }
                if use_pending_limit and hasattr(mt5, "ORDER_TIME_SPECIFIED"):
                    request_data["type_time"] = getattr(mt5, "ORDER_TIME_SPECIFIED", mt5.ORDER_TIME_GTC)
                    request_data["expiration"] = int((now + timedelta(minutes=payload.expirationMinutes)).timestamp())
                if cmt:
                    request_data["comment"] = cmt

                check_result = mt5.order_check(request_data)
                if check_result is None:
                    raise HTTPException(
                        status_code=503,
                        detail=f"MT5 order preflight failed for {symbol}: {mt5.last_error()}",
                    )
                check_retcode = getattr(check_result, "retcode", None)
                if check_retcode != 0:
                    logger.warning(
                        "MT5 order preflight rejected request: retcode=%s (%s), fill=%s, stops=(%s,%s)",
                        check_retcode,
                        getattr(check_result, "comment", ""),
                        fill,
                        sl_val,
                        tp_val,
                    )
                    check_comment = getattr(check_result, "comment", "")
                    if (
                        check_retcode == trade_disabled_ret_code
                        or "trade disabled" in str(check_comment).lower()
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                f"MT5 has disabled trading for {symbol} (retcode 10017). "
                                "Check that the account permits trading and the symbol is enabled "
                                "for trading in MT5. If both are enabled, contact your broker."
                            ),
                        )
                    if (
                        check_retcode in auto_trade_disabled_ret_codes
                        or "autotrading" in str(check_comment).lower()
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail=(
                                "MT5 Algo Trading is disabled. Enable the Algo Trading toolbar "
                                "button and allow algorithmic trading in terminal settings."
                            ),
                        )
                    result = check_result
                    continue

                result = mt5.order_send(request_data)
                ret_code = getattr(result, "retcode", None)
                ret_cmt = getattr(result, "comment", "")

                if result is not None and result.retcode in accepted_ret_codes:
                    logger.info(f"✅ [MT5 Order Success] Filled: ticket={result.order or result.deal}, retcode={result.retcode}, filling={fill}, stops=({sl_val},{tp_val})")
                    if sl_val == 0.0 and (desired_sl > 0 or desired_tp > 0):
                        applied_sl_tp_afterwards = True
                    break
                else:
                    # If AlgoTrading is disabled, don't waste time trying all combinations - break early
                    if ret_code in disabled_ret_codes or "trade disabled" in str(ret_cmt).lower() or "autotrading" in str(ret_cmt).lower():
                        logger.error(f"❌ MT5 trading is disabled: retcode={ret_code} ({ret_cmt})")
                        break
                    logger.warning(f"MT5 order attempt failed: retcode={ret_code} ({ret_cmt}), fill={fill}, cmt={cmt!r}, sl/tp=({sl_val},{tp_val})")
            
            if result is not None and result.retcode in accepted_ret_codes:
                break
            if result is not None and (
                getattr(result, "retcode", None) in disabled_ret_codes
                or "trade disabled" in str(getattr(result, "comment", "")).lower()
                or "autotrading" in str(getattr(result, "comment", "")).lower()
            ):
                break
        if result is not None and result.retcode in accepted_ret_codes:
            break
        if result is not None and (
            getattr(result, "retcode", None) in disabled_ret_codes
            or "trade disabled" in str(getattr(result, "comment", "")).lower()
            or "autotrading" in str(getattr(result, "comment", "")).lower()
        ):
            break

    if result is None or result.retcode not in accepted_ret_codes:
        retcode = getattr(result, "retcode", None)
        comment = getattr(result, "comment", "")
        last_err = mt5.last_error()
        logger.error("=" * 65)
        logger.error(f"❌ MT5 Order Placement Failed on {symbol}:")
        logger.error(f"   Retcode: {retcode}")
        logger.error(f"   Comment: {comment}")
        logger.error(f"   Last Error: {last_err}")

        if retcode == trade_disabled_ret_code or "trade disabled" in str(comment).lower():
            logger.error("👉 Check that the account permits trading and the symbol is enabled for trading in MT5.")
            logger.error("👉 If both are enabled, contact your broker; this cannot be overridden by the application.")
            logger.error("=" * 65)
            raise HTTPException(
                status_code=400,
                detail=(
                    f"MT5 has disabled trading for {symbol} (retcode 10017). "
                    "Check that the account permits trading and the symbol is enabled for trading in MT5. "
                    "If both are enabled, contact your broker."
                ),
            )

        if retcode in auto_trade_disabled_ret_codes or "autotrading" in str(comment).lower():
            logger.error("👉 FIX: Enable 'Algo Trading' in your MetaTrader 5 terminal!")
            logger.error("👉 Click the 'Algo Trading' button in MT5 toolbar, or press Ctrl+E")
            logger.error("=" * 65)
            raise HTTPException(
                status_code=400,
                detail="MT5 AutoTrading is disabled in terminal. Click the 'Algo Trading' button in MT5 toolbar (or Ctrl+E)."
            )

        if retcode == getattr(mt5, "TRADE_RETCODE_MARKET_CLOSED", 10018) or "closed" in str(comment).lower():
            logger.error(f"👉 Market for {symbol} is currently closed.")
            logger.error("=" * 65)
            raise HTTPException(status_code=400, detail=f"Market for {symbol} is currently closed.")

        if retcode == getattr(mt5, "TRADE_RETCODE_NO_MONEY", 10019) or "money" in str(comment).lower():
            logger.error(f"👉 Insufficient margin to open {payload.volume}L on {symbol}.")
            logger.error("=" * 65)
            raise HTTPException(status_code=400, detail=f"Insufficient free margin to open {payload.volume}L on {symbol}.")

        logger.error("=" * 65)
        raise HTTPException(
            status_code=400,
            detail=f"MT5 broker rejected order ({retcode}): {comment or last_err or 'Check broker symbol specifications'}"
        )

    snapshot = read_snapshot(symbol)
    position_ticket = int(result.order or result.deal)
    if result.deal:
        deal_matches = mt5.history_deals_get(ticket=int(result.deal))
        if deal_matches:
            position_ticket = int(deal_matches[0].position_id)

    # If order was filled with sl=0, tp=0 (Market Execution brokers), attach protective stops now
    if applied_sl_tp_afterwards and position_ticket and (desired_sl > 0 or desired_tp > 0):
        stops_attached = False
        last_sltp_error = "Unknown"
        for attempt in range(3):
            try:
                sltp_req = {
                    "action": mt5.TRADE_ACTION_SLTP,
                    "symbol": symbol,
                    "position": position_ticket,
                    "sl": desired_sl,
                    "tp": desired_tp,
                }
                sltp_res = mt5.order_send(sltp_req)
                if sltp_res is not None and sltp_res.retcode in accepted_ret_codes:
                    logger.info(f"🛡️ [MT5 Stops Attached] Position #{position_ticket} SL={desired_sl}, TP={desired_tp} on attempt {attempt+1}")
                    stops_attached = True
                    break
                else:
                    last_sltp_error = getattr(sltp_res, "comment", f"retcode {getattr(sltp_res, 'retcode', 'N/A')}")
                    logger.warning(f"Stop attachment attempt {attempt+1} failed for #{position_ticket}: {last_sltp_error}")
                    time.sleep(0.15)
            except Exception as exc:
                last_sltp_error = str(exc)
                time.sleep(0.15)

        if not stops_attached:
            logger.critical(f"🚨 CRITICAL: FAILED TO ATTACH PROTECTIVE STOPS TO #{position_ticket} ({last_sltp_error}). EXECUTING EMERGENCY LIQUIDATION TO AVOID NAKED RISK.")
            closed = emergency_close_position(position_ticket, symbol, payload.volume, payload.direction)
            raise HTTPException(
                status_code=500,
                detail=(
                    f"EMERGENCY_CLOSE_TRIGGERED: Broker accepted market order but rejected Stop Loss attachment ({last_sltp_error}). "
                    f"Position #{position_ticket} was {'immediately liquidated' if closed else 'flagged for manual liquidation'} to prevent catastrophic naked risk."
                ),
            )

    response_ticket = int(result.order or result.deal)
    execution_price = float(result.price or price)
    with closing(sqlite3.connect(STATE_DATABASE)) as connection, connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO order_requests
            (client_order_id, account_login, account_server, symbol, poi_key, direction, volume, sl, tp,
             ticket, position_ticket, price, filled_volume, partial, pending, accepted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.clientOrderId, account["login"], account["server"], symbol, payload.poiKey, payload.direction,
                payload.volume, desired_sl, desired_tp, response_ticket, position_ticket,
                execution_price, float(result.volume or 0),
                int(result.retcode == mt5.TRADE_RETCODE_DONE_PARTIAL),
                int(result.retcode == mt5.TRADE_RETCODE_PLACED), now.isoformat(),
            ),
        )
    return {
        "ok": True,
        "ticket": response_ticket,
        "positionTicket": position_ticket,
        "price": execution_price,
        "filledVolume": float(result.volume or 0),
        "partial": result.retcode == mt5.TRADE_RETCODE_DONE_PARTIAL,
        "pending": result.retcode == mt5.TRADE_RETCODE_PLACED,
        **snapshot,
    }


@app.post("/api/close")
def close_position(payload: CloseRequest, request: Request) -> dict:
    require_bridge_token(request)
    require_expected_account(payload.expectedLogin, payload.expectedServer)
    matches = mt5.positions_get(ticket=payload.ticket)
    if not matches:
        raise HTTPException(status_code=404, detail=f"Open MT5 position {payload.ticket} was not found.")
    position = matches[0]
    tick = mt5.symbol_info_tick(position.symbol)
    info = mt5.symbol_info(position.symbol)
    if tick is None or info is None:
        raise HTTPException(status_code=503, detail=f"No current MT5 quote for {position.symbol!r}.")
    requested_volume = float(payload.volume if payload.volume is not None else position.volume)
    symbol_spec = get_symbol_spec(payload.expectedLogin, payload.expectedServer, position.symbol, info)
    volume_min = symbol_spec["volumeMin"]
    volume_step = symbol_spec["volumeStep"]
    if not is_valid_close_volume(
        requested_volume,
        float(position.volume),
        volume_min,
        volume_step,
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Invalid close volume {requested_volume:g} for {position.symbol}: "
                f"minimum {volume_min:g}, step {volume_step:g}, open volume {position.volume:g}."
            ),
        )
    is_buy = position.type == mt5.POSITION_TYPE_BUY
    filling = resolve_filling_mode(info)
    close_data = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": position.symbol,
        "volume": requested_volume,
        "type": mt5.ORDER_TYPE_SELL if is_buy else mt5.ORDER_TYPE_BUY,
        "position": int(position.ticket),
        "price": float(tick.bid if is_buy else tick.ask),
        "deviation": 20,
        "magic": int(position.magic),
        "comment": "SMC_CLOSE",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling,
    }
    result = mt5.order_send(close_data)
    accepted_close_codes = (
        mt5.TRADE_RETCODE_DONE,
        mt5.TRADE_RETCODE_PLACED,
        mt5.TRADE_RETCODE_DONE_PARTIAL,
    )
    if result is not None and result.retcode not in accepted_close_codes:
        comment_code = getattr(mt5, "TRADE_RETCODE_INVALID_COMMENT", 10015)
        res_comment = str(getattr(result, "comment", "")).lower()
        if result.retcode == comment_code or "comment" in res_comment:
            logger.warning("MT5 rejected close comment; retrying with comment field omitted")
            close_data.pop("comment", None)
            alt_res = mt5.order_send(close_data)
            if alt_res is not None:
                result = alt_res
    if result is not None and result.retcode not in accepted_close_codes:
        invalid_fill_code = getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030)
        if result.retcode == invalid_fill_code or "filling" in str(getattr(result, "comment", "")).lower():
            alt_fillings = [
                getattr(mt5, "ORDER_FILLING_FOK", 0),
                getattr(mt5, "ORDER_FILLING_IOC", 1),
                getattr(mt5, "ORDER_FILLING_RETURN", 2),
            ]
            for alt_filling in alt_fillings:
                if alt_filling == filling:
                    continue
                close_data["type_filling"] = alt_filling
                alt_result = mt5.order_send(close_data)
                if alt_result is not None and alt_result.retcode in accepted_close_codes:
                    result = alt_result
                    break
    if result is None or result.retcode not in (
        mt5.TRADE_RETCODE_DONE,
        mt5.TRADE_RETCODE_PLACED,
        mt5.TRADE_RETCODE_DONE_PARTIAL,
    ):
        reason = f"{result.retcode}: {result.comment}" if result else str(mt5.last_error())
        logger.error(f"❌ MT5 Close Request Failed for position {payload.ticket}: {reason}")
        raise HTTPException(status_code=400, detail=f"MT5 close request failed: {reason}")
    logger.info(f"✅ MT5 Closed position #{payload.ticket} successfully")
    _closed_trades_cache.clear()
    return read_snapshot(position.symbol)


@app.post("/api/modify")
def modify_position(payload: StopsRequest, request: Request) -> dict:
    require_bridge_token(request)
    require_expected_account(payload.expectedLogin, payload.expectedServer)
    matches = mt5.positions_get(ticket=payload.ticket)
    if not matches:
        raise HTTPException(status_code=404, detail=f"Open MT5 position {payload.ticket} was not found.")
    position = matches[0]
    tick = mt5.symbol_info_tick(position.symbol)
    info = mt5.symbol_info(position.symbol)
    if tick is None or info is None:
        raise HTTPException(status_code=503, detail=f"No current MT5 quote for {position.symbol!r}.")
    spec = get_symbol_spec(payload.expectedLogin, payload.expectedServer, position.symbol, info)
    if info.point <= 0 or spec["tickSize"] <= 0:
        raise HTTPException(status_code=503, detail=f"Broker price specifications are incomplete for {position.symbol!r}.")
    is_buy = position.type == mt5.POSITION_TYPE_BUY
    point = info.point
    freeze_distance = spec["tradeFreezeLevel"] * point
    min_stop_distance = spec["tradeStopsLevel"] * point
    market_price = float(tick.bid if is_buy else tick.ask)
    digits = int(getattr(info, "digits", 2))
    tick_size = spec.get("tickSize", 0.01) or 0.01
    min_dist = max(min_stop_distance, freeze_distance, tick_size * 3)

    if payload.sl > 0:
        payload.sl = round(round(payload.sl / tick_size) * tick_size, digits)
        if is_buy and payload.sl >= market_price - min_dist:
            payload.sl = round(market_price - min_dist * 1.5, digits)
        elif not is_buy and payload.sl <= market_price + min_dist:
            payload.sl = round(market_price + min_dist * 1.5, digits)

    if payload.tp > 0:
        payload.tp = round(round(payload.tp / tick_size) * tick_size, digits)
        if is_buy and payload.tp <= market_price + min_dist:
            payload.tp = round(market_price + min_dist * 2.0, digits)
        elif not is_buy and payload.tp >= market_price - min_dist:
            payload.tp = round(market_price - min_dist * 2.0, digits)
    result = mt5.order_send(
        {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": position.symbol,
            "position": int(position.ticket),
            "sl": payload.sl,
            "tp": payload.tp,
        }
    )
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        reason = f"{result.retcode}: {result.comment}" if result else str(mt5.last_error())
        logger.error(f"❌ MT5 Stop Update Failed for position #{payload.ticket}: {reason}")
        raise HTTPException(status_code=400, detail=f"MT5 stop update failed: {reason}")
    logger.info(f"🛡️ MT5 Stop Update OK for position #{payload.ticket}: SL={payload.sl}, TP={payload.tp}")
    return read_snapshot(position.symbol)


@app.post("/api/cancel-order")
def cancel_pending_order(payload: CancelOrderRequest, request: Request) -> dict:
    require_bridge_token(request)
    require_expected_account(payload.expectedLogin, payload.expectedServer)
    matches = mt5.orders_get(ticket=payload.ticket)
    if not matches:
        raise HTTPException(status_code=404, detail=f"Pending MT5 order {payload.ticket} was not found.")
    order = matches[0]
    remove_action = getattr(mt5, "TRADE_ACTION_REMOVE", 8)
    result = mt5.order_send(
        {
            "action": remove_action,
            "order": int(order.ticket),
            "symbol": str(order.symbol),
        }
    )
    if result is None or result.retcode != mt5.TRADE_RETCODE_DONE:
        reason = f"{result.retcode}: {result.comment}" if result else str(mt5.last_error())
        raise HTTPException(status_code=400, detail=f"MT5 pending order cancel failed: {reason}")
    logger.info(f"🗑️ MT5 Pending Order #{payload.ticket} cancelled successfully")
    return read_snapshot(str(order.symbol) or payload.symbol)


if __name__ == "__main__":
    import uvicorn

    bridge_port = int(os.environ.get("SMC_BRIDGE_PORT", "8000"))
    token = get_persisted_bridge_token()
    token_path = STATE_DIRECTORY / "bridge_token.txt"
    print("=" * 64)
    print("🚀 SMC MT5 Local Python Bridge Ready")
    print(f"📡 Listening on: http://127.0.0.1:{bridge_port}")
    print(f"🔑 Security Token: {token}")
    print(f"📄 Stored in: {token_path}")
    print("=" * 64)

    uvicorn.run(app, host="127.0.0.1", port=bridge_port)
