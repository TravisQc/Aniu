from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import cast

import httpx
import pytest

from backend.stock_api.public.contracts import (
    ConnectMoneyFlowRequest,
    IndexKlineRequest,
    IntradayRequest,
    KlineRequest,
    QuoteSnapshotRequest,
    SectorRankingRequest,
    StockMoneyFlowIntradayRequest,
    StockReportsRequest,
)
from backend.stock_api.public.errors import UpstreamUnavailable
from backend.stock_api.public.router import PublicStockRouter
from backend.stock_api.public.service import (
    StockMarketDataService,
    _ttl_seconds,
    bound_agent_result,
)


def serialized(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@dataclass
class FakeRouter:
    result: dict[str, object]
    calls: int = 0

    async def execute(self, *_: object, **__: object) -> dict[str, object]:
        self.calls += 1
        return self.result


@dataclass
class BlockingRouter:
    result: dict[str, object]
    calls: int = 0
    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def execute(self, *_: object, **__: object) -> dict[str, object]:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return self.result


def test_ttl_uses_request_period_and_domain() -> None:
    assert _ttl_seconds(IndexKlineRequest("000001.SH", period="1m")) == 5
    assert _ttl_seconds(KlineRequest("600519.SH", period="1m")) == 10
    assert _ttl_seconds(KlineRequest("600519.SH", period="5m")) == 10
    assert _ttl_seconds(KlineRequest("600519.SH", period="day")) == 60
    assert _ttl_seconds(KlineRequest("600519.SH", period="week")) == 60
    assert _ttl_seconds(QuoteSnapshotRequest(("600519.SH",))) == 3


@pytest.mark.asyncio
async def test_five_day_intraday_uses_tencent_and_keeps_session_order() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "qt.gtimg.cn":
            return httpx.Response(200, text="")
        assert request.url.host == "web.ifzq.gtimg.cn"
        assert request.url.path == "/appstock/app/day/query"
        assert request.url.params["code"] == "sz002164"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "sz002164": {
                        "data": [
                            {"date": "20261209", "data": ["0930 12 1 1200"]},
                            {
                                "date": "20261208",
                                "data": ["0930 10 2 2000", "0931 11 3 3100"],
                            },
                        ]
                    }
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = StockMarketDataService.create(http_client=client)
        result = await service.execute(IntradayRequest("002164", days=5))

    assert result["meta"]["source"] == "tencent"
    assert "近五日分时仅返回 2 个交易日。" in result["meta"]["warnings"]
    points = result["data"]["points"]
    assert [point["time"] for point in points] == [
        "2026-12-08 09:30",
        "2026-12-08 09:31",
        "2026-12-09 09:30",
    ]
    assert [point["cumulative_volume_shares"] for point in points] == [200, 300, 100]
    assert [point["cumulative_amount"] for point in points] == [2000, 3100, 1200]


@pytest.mark.parametrize("sina_available", [True, False])
@pytest.mark.asyncio
async def test_recent_unadjusted_stock_minute_uses_sina_and_eastmoney(
    sina_available: bool,
) -> None:
    hosts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.host == "quotes.sina.cn":
            assert (
                request.url.path
                == "/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
            )
            assert request.url.params["scale"] == "1"
            assert request.url.params["symbol"] == "sz002164"
            if not sina_available:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json=[
                    {
                        "day": "2026-12-09 09:31",
                        "open": "10",
                        "high": "11",
                        "low": "9",
                        "close": "10.5",
                        "volume": "1200",
                        "amount": "12400",
                    }
                ],
            )
        assert request.url.host == "push2his.eastmoney.com"
        assert request.url.path == "/api/qt/stock/trends2/get"
        assert request.url.params["secid"] == "0.002164"
        assert request.url.params["ndays"] == "5"
        return httpx.Response(
            200,
            json={
                "rc": 0,
                "data": {"trends": ["2026-12-09 09:31,10,10.5,11,9,12,12400,10"]},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = StockMarketDataService.create(http_client=client)
        result = await service.execute(
            KlineRequest("002164.SZ", period="1m", adjust="none")
        )

    bars = cast(dict[str, object], result["data"])["bars"]
    assert bars == [
        {
            "time": "2026-12-09 09:31",
            "open": 10,
            "high": 11,
            "low": 9,
            "close": 10.5,
            "volume_shares": 1200,
            "amount": 12400,
        }
    ]
    meta = cast(dict[str, object], result["meta"])
    if sina_available:
        assert meta["source"] == "sina"
        assert meta["fallback_used"] is False
        assert hosts == ["quotes.sina.cn"]
    else:
        assert meta["source"] == "eastmoney"
        assert meta["fallback_used"] is True
        assert hosts == ["quotes.sina.cn", "quotes.sina.cn", "push2his.eastmoney.com"]


@pytest.mark.parametrize(("period", "scale"), [("5m", "5"), ("15m", "15")])
@pytest.mark.asyncio
async def test_minute_qfq_falls_back_to_sina_factors_by_trading_day(
    period, scale
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host.endswith(".eastmoney.com"):
            raise httpx.RemoteProtocolError("Disconnected", request=request)
        if request.url.host == "money.finance.sina.com.cn":
            assert request.url.params["scale"] == scale
            return httpx.Response(
                200,
                json=[
                    {
                        "day": "2026-12-08 15:00:00",
                        "open": "10",
                        "high": "12",
                        "low": "8",
                        "close": "11",
                        "volume": "300",
                    },
                    {
                        "day": "2026-12-09 09:45:00",
                        "open": "6",
                        "high": "7",
                        "low": "5",
                        "close": "6.5",
                        "volume": "400",
                    },
                ],
            )
        assert request.url.host == "finance.sina.com.cn"
        assert request.url.path == "/realstock/company/sz002164/qfq.js"
        return httpx.Response(
            200,
            text=(
                'var sz002164qfq={"data":[{"d":"2026-12-09","f":"1.0"},'
                '{"d":"1900-01-01","f":"2.0"}]};\nvar anotherValue=1;'
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = StockMarketDataService.create(http_client=client)
        result = await service.execute(KlineRequest("002164", period=period, limit=2))

    assert result["meta"]["source"] == "sina"
    assert result["meta"]["fallback_used"] is True
    assert result["data"]["adjust"] == "qfq"
    first, last = result["data"]["bars"]
    assert [first[k] for k in ("open", "high", "low", "close")] == [5, 6, 4, 5.5]
    assert first["volume_shares"] == 300
    assert last["close"] == 6.5 and last["volume_shares"] == 400


@pytest.mark.parametrize("duplicate_last_board", [False, True])
@pytest.mark.asyncio
async def test_concept_change_ranking_paginates_the_full_tencent_universe(
    duplicate_last_board: bool,
) -> None:
    offsets: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host.endswith(".eastmoney.com"):
            return httpx.Response(503)
        assert request.url.host == "proxy.finance.qq.com"
        assert request.url.params["board_type"] == "gn"
        assert request.url.params["sort_type"] == "price"
        assert request.url.params["count"] == "100"
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        rows = [
            {
                "code": f"board-{index}",
                "name": f"Board {index}",
                "zxj": 10_000 - index,
                "zdf": index,
            }
            for index in range(offset, min(offset + 100, 101))
        ]
        if duplicate_last_board and offset == 100:
            rows[0]["code"] = "board-0"
        return httpx.Response(
            200, json={"code": 0, "data": {"total": 101, "rank_list": rows}}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = StockMarketDataService.create(http_client=client)
        query = SectorRankingRequest(sector_type="concept", page=2, limit=2)
        if duplicate_last_board:
            with pytest.raises(UpstreamUnavailable, match="分页标识缺失或重复"):
                await service.execute(query)
        else:
            result = await service.execute(query)
            assert result["meta"]["source"] == "tencent"
            assert result["meta"]["fallback_used"] is True
            assert [row["id"] for row in result["data"]["items"]] == [
                "board-98",
                "board-97",
            ]
    assert offsets == [0, 100]


@pytest.mark.asyncio
async def test_stock_intraday_money_flow_falls_back_to_tencent_minutes() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host.endswith(".eastmoney.com"):
            return httpx.Response(200, json={"rc": 0, "data": {"klines": []}})
        assert request.url.host == "proxy.finance.qq.com"
        assert request.url.path == "/cgi/cgi-bin/fundflow/hsfundtab"
        assert request.url.params["code"] == "sh600519"
        assert request.url.params["type"] == "todayFundTrend"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "todayFundTrend": {
                        "stockCode": "sh600519",
                        "minList": [
                            {
                                "time": "202612090931",
                                "Price": "1502.00",
                                "MainNetInflow": "-20",
                                "SuperNetInflow": "-11",
                                "BigNetInflow": "-9",
                                "NormalNetInflow": "18",
                                "SmallNetInflow": "2",
                            },
                            {"time": "202612090930", "MainNetInflow": "0"},
                        ],
                    }
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service = StockMarketDataService.create(http_client=client)
        result = await service.execute(StockMoneyFlowIntradayRequest("600519", limit=2))

    assert result["meta"]["source"] == "tencent"
    assert result["meta"]["fallback_used"] is True
    first, last = result["data"]["items"]
    assert first["time"] == "2026-12-09 09:30" and first["main_net_inflow"] == 0
    assert last["time"] == "2026-12-09 09:31" and last["close"] == 1502
    assert [
        last[k]
        for k in (
            "main_net_inflow",
            "super_large_net_inflow",
            "large_net_inflow",
            "medium_net_inflow",
            "small_net_inflow",
        )
    ] == [-20, -11, -9, 18, 2]
    assert last["main_net_ratio"] is None


@pytest.mark.asyncio
async def test_service_cache_keeps_complete_result_and_agent_bound_copy() -> None:
    result = {
        "data": {
            "quotes": [
                {
                    "symbol": "600519.SH",
                    "name": "贵州茅台" + ("x" * 1_500),
                    "price": 1_600,
                }
                for _ in range(60)
            ]
        },
        "meta": {"source": "eastmoney", "warnings": []},
    }
    router = FakeRouter(result)
    service = StockMarketDataService(cast(PublicStockRouter, router))
    request = QuoteSnapshotRequest(("600519.SH",))

    complete = await service.execute(request)
    assert serialized(complete) > 64_000
    assert (
        len(cast(list[object], cast(dict[str, object], complete["data"])["quotes"]))
        == 60
    )
    bounded = bound_agent_result(complete, request)

    assert serialized(bounded) <= 64_000
    assert cast(dict[str, object], bounded["meta"])["output_truncated"] is True
    assert cast(dict[str, object], complete["meta"]).get("output_truncated") is None
    assert (
        len(cast(list[object], cast(dict[str, object], complete["data"])["quotes"]))
        == 60
    )

    bounded["meta"] = {"changed": True}
    cached = await service.execute(request)
    assert router.calls == 1
    assert cast(dict[str, object], cached["meta"]).get("changed") is None
    assert (
        len(cast(list[object], cast(dict[str, object], cached["data"])["quotes"])) == 60
    )


@pytest.mark.asyncio
async def test_service_single_flights_concurrent_same_request() -> None:
    router = BlockingRouter({"data": {"value": 1}, "meta": {}})
    service = StockMarketDataService(cast(PublicStockRouter, router))
    request = QuoteSnapshotRequest(("600519.SH",))

    first = asyncio.create_task(service.execute(request))
    await router.started.wait()
    second = asyncio.create_task(service.execute(request))
    await asyncio.sleep(0)
    router.release.set()

    results = await asyncio.gather(first, second)

    assert router.calls == 1
    assert results[0] == results[1]


@pytest.mark.asyncio
async def test_agent_bound_result_samples_series_and_keeps_identity() -> None:
    bars = [
        {
            "time": str(index),
            "open": 1,
            "high": 2,
            "low": 0,
            "close": 1,
            "note": "x" * 500,
        }
        for index in range(300)
    ]
    request = KlineRequest("600519.SH", limit=300)
    result = {
        "data": {"symbol": request.symbol, "bars": bars},
        "meta": {"source": "eastmoney", "warnings": []},
    }
    bounded = bound_agent_result(result, request)
    returned = cast(
        list[dict[str, object]], cast(dict[str, object], bounded["data"])["bars"]
    )
    assert serialized(bounded) <= 64_000
    assert returned[0]["time"] == "0"
    assert returned[-1]["time"] == "299"
    assert cast(dict[str, object], bounded["data"])["sampled"] is True
    assert cast(dict[str, object], bounded["meta"])["original_count"] == 300


@pytest.mark.asyncio
async def test_agent_bound_result_keeps_both_connect_directions() -> None:
    rows = [{"date": str(index), "amount": "x" * 500} for index in range(120)]
    request = ConnectMoneyFlowRequest(direction="all", limit=120)
    result = {
        "data": {
            "direction": "all",
            "northbound": rows.copy(),
            "southbound": rows.copy(),
        },
        "meta": {"source": "eastmoney", "warnings": []},
    }
    bounded = bound_agent_result(result, request)
    data = cast(dict[str, object], bounded["data"])
    assert serialized(bounded) <= 64_000
    assert data["northbound"]
    assert data["southbound"]
    meta = cast(dict[str, object], bounded["meta"])
    assert meta["original_counts"] == {"northbound": 120, "southbound": 120}


def test_agent_bound_result_shrinks_full_report_without_mutating_source() -> None:
    request = StockReportsRequest("600519.SH", content="full", report_id="RPT_1")
    result = {
        "data": {
            "report": {"report_id": "RPT_1", "found": True, "content": "x" * 70_000}
        },
        "meta": {"source": "eastmoney", "warnings": []},
    }
    bounded = bound_agent_result(result, request)
    content = cast(
        dict[str, object], cast(dict[str, object], bounded["data"])["report"]
    )["content"]
    assert serialized(bounded) <= 64_000
    assert len(cast(str, content)) == 2_000
    assert (
        len(
            cast(
                str,
                cast(
                    dict[str, object], cast(dict[str, object], result["data"])["report"]
                )["content"],
            )
        )
        == 70_000
    )
