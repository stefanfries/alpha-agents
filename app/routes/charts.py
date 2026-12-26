import calendar
import json
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.chart_data import (
    _compute_adx,
    _compute_ema,
    _compute_regression_segment,
    _compute_signal_markers,
    _compute_sma,
    _compute_supertrend,
    _compute_trend_indicator_snapshots,
)
from app.config import settings
from app.db import executions_collection
from app.models.market import Ticker
from app.policies.trend_detection import (
    TrendDetectionPolicyConfig,
    build_trend_indicator_series,
)
from app.tools.finhub import FinHubTool
from app.tools.retry import retry_call
from app.tools.yfinance import YFinanceTool


router = APIRouter(prefix="/{qs_id}/executions/{execution_id}/charts")
templates = Jinja2Templates(directory="app/templates")
_NO_ID = {"_id": 0}


@router.get("/screening/{ticker}", response_class=HTMLResponse)
async def chart_screening(
    qs_id: str,
    execution_id: str,
    ticker: str,
    signals: int = Query(default=1),
    regressions: int = Query(default=0),
) -> HTMLResponse:
    execution = await executions_collection().find_one(
        {"execution_id": execution_id}, _NO_ID
    )
    scr_cfg: dict[str, Any] = {
        "policy_tsi_new_min": settings.screening.policy_tsi_new_min,
        "policy_tsi_break_max": settings.screening.policy_tsi_break_max,
    }
    if execution:
        scr_cfg.update(execution.get("config_overrides", {}).get("screening", {}))
    policy_cfg = TrendDetectionPolicyConfig.from_mapping(scr_cfg)
    try:
        t = Ticker(symbol=ticker)
        async with YFinanceTool() as yf:
            bars_map = await yf.fetch_ohlcv_batch([t], lookback_days=1460)
    except Exception as exc:
        return HTMLResponse(f"<p class='text-danger small mt-2'>Chart error: {exc}</p>")

    bars = bars_map.get(ticker, [])
    if not bars:
        return HTMLResponse(
            f"<p class='text-muted text-center small mt-4'>No data for {ticker}</p>"
        )

    dates = [b.date.isoformat() for b in bars]
    closes = [float(b.close) for b in bars]
    ohlcv = [
        {
            "time": d,
            "open": float(b.open),
            "high": float(b.high),
            "low": float(b.low),
            "close": float(b.close),
        }
        for d, b in zip(dates, bars)
    ]
    adx_data, plus_di, minus_di = _compute_adx(bars)
    trend_series = build_trend_indicator_series(bars, policy_cfg)
    supertrend_data = _compute_supertrend(bars)
    trend_indicators = _compute_trend_indicator_snapshots(
        bars, policy_cfg, trend_series, supertrend_data
    )
    signal_markers = (
        _compute_signal_markers(bars, policy_cfg, trend_series) if signals != 0 else []
    )
    show_regressions = regressions != 0
    chart_data = json.dumps(
        {
            "ticker": ticker,
            "ohlcv": ohlcv,
            "ema20": _compute_ema(closes, dates, 20),
            "ema50": _compute_ema(closes, dates, 50),
            "sma200": _compute_sma(closes, dates, 200),
            "tq_reg20": _compute_regression_segment(closes, dates, 20)
            if show_regressions
            else [],
            "tq_reg60": _compute_regression_segment(closes, dates, 60)
            if show_regressions
            else [],
            "adx": adx_data,
            "plus_di": plus_di,
            "minus_di": minus_di,
            "supertrend": supertrend_data,
            "trend_indicators": trend_indicators,
            "tsi_new_min": policy_cfg.policy_tsi_new_min,
            "tsi_break_max": policy_cfg.policy_tsi_break_max,
            "min_adx": policy_cfg.min_adx,
            "signal_markers": signal_markers,
        }
    )
    regression_buttons = ""
    if show_regressions:
        regression_buttons = (
            "<button class='btn btn-outline-secondary active' data-indicator='tq_reg20'>TQ-20 LR</button>"
            "<button class='btn btn-outline-secondary active' data-indicator='tq_reg60'>TQ-60 LR</button>"
        )
    return HTMLResponse(
        f"<div class='d-flex flex-column gap-1' data-chart='{chart_data}'>"
        f"  <div class='d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1'>"
        f"    <span class='small fw-semibold'>{ticker}</span>"
        f"    <div class='d-flex gap-1 flex-wrap'>"
        f"      <div class='btn-group btn-group-sm'>"
        f"        <button class='btn btn-outline-secondary' data-range='3M'>3M</button>"
        f"        <button class='btn btn-outline-secondary' data-range='6M'>6M</button>"
        f"        <button class='btn btn-outline-secondary active' data-range='1Y'>1Y</button>"
        f"        <button class='btn btn-outline-secondary' data-range='3Y'>3Y</button>"
        f"      </div>"
        f"      <div class='btn-group btn-group-sm'>"
        f"        <button class='btn btn-outline-secondary active' data-indicator='ema20'>EMA 20</button>"
        f"        <button class='btn btn-outline-secondary' data-indicator='ema50'>EMA 50</button>"
        f"        <button class='btn btn-outline-secondary' data-indicator='sma200'>SMA 200</button>"
        f"        {regression_buttons}"
        f"        <button class='btn btn-outline-secondary' data-indicator='supertrend'>SuperTrend</button>"
        f"        <button class='btn btn-outline-secondary active' data-indicator='adx'>ADX</button>"
        f"      </div>"
        f"    </div>"
        f"  </div>"
        f"  <div class='lw-price' style='height:380px'></div>"
        f"  <div class='lw-adx' style='height:120px'></div>"
        f"</div>"
    )


@router.get("/warrant_selection/{ticker}", response_class=HTMLResponse)
async def chart_warrant(
    qs_id: str,
    execution_id: str,
    ticker: str,
    strike: float | None = None,
    maturity: str | None = None,
    chart_symbol: str | None = None,
) -> HTMLResponse:
    # `chart_symbol` overrides the underlying charted (e.g. an ADR's warrants are
    # written on the EUR-listed stock); it keeps candles in the strike currency.
    execution = await executions_collection().find_one(
        {"execution_id": execution_id}, _NO_ID
    )
    scr_cfg: dict[str, Any] = {
        "policy_tsi_new_min": settings.screening.policy_tsi_new_min,
        "policy_tsi_break_max": settings.screening.policy_tsi_break_max,
    }
    if execution:
        scr_cfg.update(execution.get("config_overrides", {}).get("screening", {}))
    policy_cfg = TrendDetectionPolicyConfig.from_mapping(scr_cfg)

    plot_symbol = chart_symbol or ticker
    try:
        t = Ticker(symbol=plot_symbol)
        async with YFinanceTool() as yf:
            bars_map = await yf.fetch_ohlcv_batch([t], lookback_days=1460)
    except Exception as exc:
        return HTMLResponse(f"<p class='text-danger small mt-2'>Chart error: {exc}</p>")

    bars = bars_map.get(plot_symbol, [])
    if not bars:
        return HTMLResponse(
            f"<p class='text-muted text-center small mt-4'>No data for {plot_symbol}</p>"
        )

    dates = [b.date.isoformat() for b in bars]
    closes = [float(b.close) for b in bars]
    ohlcv = [
        {
            "time": d,
            "open": float(b.open),
            "high": float(b.high),
            "low": float(b.low),
            "close": float(b.close),
        }
        for d, b in zip(dates, bars)
    ]
    trend_series = build_trend_indicator_series(bars, policy_cfg)
    supertrend_data = _compute_supertrend(bars)
    trend_indicators = _compute_trend_indicator_snapshots(
        bars, policy_cfg, trend_series, supertrend_data
    )
    signal_markers = _compute_signal_markers(bars, policy_cfg, trend_series)
    chart_data = json.dumps(
        {
            "ticker": plot_symbol,
            "ohlcv": ohlcv,
            "ema20": _compute_ema(closes, dates, 20),
            "ema50": _compute_ema(closes, dates, 50),
            "sma200": _compute_sma(closes, dates, 200),
            "supertrend": supertrend_data,
            "trend_indicators": trend_indicators,
            "tsi_new_min": policy_cfg.policy_tsi_new_min,
            "tsi_break_max": policy_cfg.policy_tsi_break_max,
            "adx": [],
            "plus_di": [],
            "minus_di": [],
            "signal_markers": signal_markers,
            "strike": strike,
            "maturity": maturity,
        }
    )
    return HTMLResponse(
        f"<div class='d-flex flex-column gap-1' data-chart='{chart_data}'>"
        f"  <div class='d-flex justify-content-between align-items-center flex-wrap gap-1 mb-1'>"
        f"    <span class='small fw-semibold'>{plot_symbol}"
        + (f" — strike <strong>{strike:.2f}</strong>" if strike else "")
        + (f" — expires <strong>{maturity}</strong>" if maturity else "")
        + "</span>"
        "    <div class='btn-group btn-group-sm'>"
        "      <button class='btn btn-outline-secondary' data-range='3M'>3M</button>"
        "      <button class='btn btn-outline-secondary' data-range='6M'>6M</button>"
        "      <button class='btn btn-outline-secondary active' data-range='1Y'>1Y</button>"
        "      <button class='btn btn-outline-secondary' data-range='3Y'>3Y</button>"
        "    </div>"
        "  </div>"
        "  <div class='lw-price' style='height:340px'></div>"
        "</div>"
    )


@router.get("/warrant_price/{identifier}", response_class=HTMLResponse)
async def chart_warrant_price(
    qs_id: str,
    execution_id: str,
    identifier: str,
    range_name: Annotated[Literal["3M", "4W", "2W"], Query(alias="range")] = "3M",
) -> HTMLResponse:
    market_timezone = ZoneInfo("Europe/Berlin")
    end = datetime.now(market_timezone).replace(tzinfo=None)
    if range_name == "3M":
        month = (end.month - 4) % 12 + 1
        year = end.year - (end.month <= 3)
        start = end.replace(
            year=year,
            month=month,
            day=min(end.day, calendar.monthrange(year, month)[1]),
        )
    else:
        start = end - timedelta(days=14 if range_name == "2W" else 28)
    interval = "hour" if range_name == "2W" else "day"
    chart_data = None
    history: dict[str, Any] = {}
    message = ""
    try:
        async with FinHubTool() as finhub:
            history = await retry_call(
                finhub.get_history_data,
                identifier,
                "preferred_id_notation_life_trading",
                start=start,
                end=end,
                interval=interval,
            )
        candles = {}
        for bar in history.get("data", []):
            timestamp = datetime.fromisoformat(bar["datetime"])
            if interval == "hour":
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=market_timezone)
                time = int(timestamp.timestamp())
            else:
                time = timestamp.date().isoformat()
            candles[time] = {
                "time": time,
                **{key: float(bar[key]) for key in ("open", "high", "low", "close")},
            }
        if candles:
            chart_data = {
                "ohlcv": [candles[key] for key in sorted(candles)],
                "ema20": [],
                "ema50": [],
                "sma200": [],
                "intraday": interval == "hour",
                "fit_content": True,
                "price_precision": 4,
            }
        else:
            message = "No traded-price history available for this period."
    except Exception:
        message = "Warrant history unavailable. Select a period to retry."
    return HTMLResponse(
        templates.get_template("partials/warrant_price_chart.html").render(
            identifier=identifier,
            history=history,
            chart_data=chart_data,
            range_name=range_name,
            message=message,
        )
    )


@router.get("/portfolio", response_class=HTMLResponse)
async def chart_portfolio(qs_id: str, execution_id: str) -> HTMLResponse:
    return HTMLResponse(
        "<p class='text-muted'>Portfolio weight chart — not yet implemented</p>"
    )


@router.get("/risk", response_class=HTMLResponse)
async def chart_risk(qs_id: str, execution_id: str) -> HTMLResponse:
    return HTMLResponse(
        "<p class='text-muted'>Risk weight chart — not yet implemented</p>"
    )
