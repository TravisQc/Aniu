"""Normalize individual-stock and Stock Connect money-flow time series."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from backend.stock_api.public.contracts import (
    ConnectMoneyFlowRequest,
    StockMoneyFlowHistoryRequest,
    StockMoneyFlowIntradayRequest,
)
from backend.stock_api.public.errors import NoStockData, UpstreamUnavailable
from backend.stock_api.public.normalizers.common import (
    JsonRecord,
    NormalizedData,
    as_record,
    canonical_symbol,
    find_rows,
    first_number,
    first_text,
    number,
    require_items,
    sampled,
    split_line,
    text,
)


def normalize_stock_money_flow(
    provider: Literal["eastmoney", "sina"],
    raw: object,
    request: StockMoneyFlowHistoryRequest | StockMoneyFlowIntradayRequest,
) -> NormalizedData:
    root = as_record(raw) or {}
    data = as_record(root.get("data"))
    kline_rows: list[object] | None = None
    if provider == "eastmoney":
        if data is None:
            raise UpstreamUnavailable("资金流响应缺少 data。")
        candidate_rows = data.get("klines")
        if not isinstance(candidate_rows, list):
            raise UpstreamUnavailable("资金流响应缺少 klines。")
        kline_rows = candidate_rows
    elif data is not None:
        candidate_rows = data.get("klines")
        if isinstance(candidate_rows, list):
            kline_rows = candidate_rows
    items: list[dict[str, object]]
    was_sampled = False
    if kline_rows is not None:
        items = [item for line in kline_rows if (item := _money_line(line))]
        if isinstance(request, StockMoneyFlowHistoryRequest):
            start = (request.page - 1) * request.limit
            items = items[start : start + request.limit]
        else:
            values, was_sampled = sampled(items, request.limit)
            items = values
    else:
        rows = find_rows(raw) or []
        sina_items = [_sina_money_item(row) for row in rows]
        items = [item for item in sina_items if item is not None]
        if isinstance(request, StockMoneyFlowHistoryRequest):
            items = items[: request.limit]
    require_items(items, "资金流")
    data_out: dict[str, object] = {
        "symbol": request.symbol,
        "items": items,
    }
    if isinstance(request, StockMoneyFlowHistoryRequest):
        data_out.update({"page": request.page, "limit": request.limit})
    else:
        data_out.update({"sampled": was_sampled})
    return NormalizedData(
        data_out,
        degraded=provider == "sina",
        warnings=(
            ("新浪资金流分类口径可能与东方财富不同。",) if provider == "sina" else ()
        ),
    )


def normalize_tencent_stock_money_flow_intraday(
    raw: object, request: StockMoneyFlowIntradayRequest
) -> NormalizedData:
    root = as_record(raw) or {}
    data = as_record(root.get("data")) or {}
    trend = as_record(data.get("todayFundTrend")) or {}
    rows = trend.get("minList")
    if not isinstance(rows, list) or not rows:
        raise NoStockData("腾讯未返回个股分时资金流。")
    if canonical_symbol(trend.get("stockCode")) != request.symbol:
        raise UpstreamUnavailable("腾讯分时资金流响应标的与请求不符。")

    items_by_time: dict[str, dict[str, object]] = {}
    for value in rows:
        row = as_record(value) or {}
        main = number(row.get("MainNetInflow"))
        stamp = text(row.get("time"))
        if main is None or len(stamp) != 12:
            continue
        try:
            timestamp = datetime.strptime(stamp, "%Y%m%d%H%M").isoformat(
                sep=" ", timespec="minutes"
            )
        except ValueError:
            continue
        items_by_time[timestamp] = {
            "time": timestamp,
            "main_net_inflow": main,
            "small_net_inflow": number(row.get("SmallNetInflow")),
            "medium_net_inflow": number(row.get("NormalNetInflow")),
            "large_net_inflow": number(row.get("BigNetInflow")),
            "super_large_net_inflow": number(row.get("SuperNetInflow")),
            "main_net_ratio": None,
            "small_net_ratio": None,
            "medium_net_ratio": None,
            "large_net_ratio": None,
            "super_large_net_ratio": None,
            "close": number(row.get("Price")),
            "change_percent": None,
        }
    items = [items_by_time[stamp] for stamp in sorted(items_by_time)]
    require_items(items, "个股分时资金流")
    values, was_sampled = sampled(items, request.limit)
    return NormalizedData(
        {"symbol": request.symbol, "items": values, "sampled": was_sampled},
        degraded=True,
        warnings=("腾讯资金流分类口径可能与东方财富不同。",),
    )


def normalize_connect_flow(
    raw: object, request: ConnectMoneyFlowRequest
) -> NormalizedData:
    root = as_record(raw) or {}
    data = as_record(root.get("data"))
    if data is None:
        raise UpstreamUnavailable("沪深港通资金流响应缺少 data。")
    northbound = _connect_rows(data.get("s2n"), data.get("s2nDate"))
    southbound = _connect_rows(data.get("n2s"), data.get("n2sDate"))
    expected = {
        "northbound": request.direction in {"all", "northbound"},
        "southbound": request.direction in {"all", "southbound"},
    }
    available = {
        "northbound": bool(northbound),
        "southbound": bool(southbound),
    }
    if not any(expected[key] and available[key] for key in expected):
        raise NoStockData("请求方向没有可用的沪深港通资金流。")
    unavailable = [
        key for key, wanted in expected.items() if wanted and not available[key]
    ]
    payload: dict[str, object] = {
        "direction": request.direction,
        "amount_currency": "CNY",
        "unavailable_directions": unavailable,
    }
    if expected["northbound"]:
        payload["northbound"] = (
            northbound[-request.limit :] if available["northbound"] else []
        )
    if expected["southbound"]:
        payload["southbound"] = (
            southbound[-request.limit :] if available["southbound"] else []
        )
    return NormalizedData(
        payload,
        degraded=bool(unavailable),
        warnings=(
            (f"沪深港通分钟净流入暂缺方向：{'、'.join(unavailable)}。",)
            if unavailable
            else ()
        ),
    )


def _money_line(value: object) -> dict[str, object] | None:
    fields = split_line(value, ",")
    if not fields or not text(fields[0]):
        return None
    return {
        "time": text(fields[0]),
        "main_net_inflow": number(fields[1]) if len(fields) > 1 else None,
        "small_net_inflow": number(fields[2]) if len(fields) > 2 else None,
        "medium_net_inflow": number(fields[3]) if len(fields) > 3 else None,
        "large_net_inflow": number(fields[4]) if len(fields) > 4 else None,
        "super_large_net_inflow": number(fields[5]) if len(fields) > 5 else None,
        "main_net_ratio": number(fields[6]) if len(fields) > 6 else None,
        "small_net_ratio": number(fields[7]) if len(fields) > 7 else None,
        "medium_net_ratio": number(fields[8]) if len(fields) > 8 else None,
        "large_net_ratio": number(fields[9]) if len(fields) > 9 else None,
        "super_large_net_ratio": number(fields[10]) if len(fields) > 10 else None,
        "close": number(fields[11]) if len(fields) > 11 else None,
        "change_percent": number(fields[12]) if len(fields) > 12 else None,
    }


def _sina_money_item(row: JsonRecord) -> dict[str, object] | None:
    time = first_text(row, "date", "day", "opendate", "ticktime")
    if not time:
        return None
    return {
        "time": time,
        "main_net_inflow": first_number(row, "main_net_inflow", "netamount", "r0_net"),
        "large_net_inflow": first_number(row, "large_net_inflow", "r1_net"),
        "medium_net_inflow": first_number(row, "medium_net_inflow", "r2_net"),
        "small_net_inflow": first_number(row, "small_net_inflow", "r3_net"),
        "close": first_number(row, "close", "trade"),
        "change_percent": first_number(row, "change_percent", "changeratio"),
    }


def _connect_rows(value: object, source_date: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, object]] = []
    for line in value:
        fields = split_line(line, ",")
        if len(fields) < 6 or ":" not in text(fields[0]):
            continue
        shanghai = number(fields[1])
        shenzhen = number(fields[3])
        total = number(fields[5])
        if shanghai is None and shenzhen is None and total is None:
            continue
        rows.append(
            {
                "date": text(source_date) or None,
                "time": text(fields[0]),
                "shanghai_leg_net_inflow": None
                if shanghai is None
                else shanghai * 10_000,
                "shenzhen_leg_net_inflow": None
                if shenzhen is None
                else shenzhen * 10_000,
                "total_net_inflow": None if total is None else total * 10_000,
            }
        )
    return rows


__all__ = [
    "normalize_connect_flow",
    "normalize_stock_money_flow",
    "normalize_tencent_stock_money_flow_intraday",
]
