import httpx

from ragsim.mock_rag import MockRagConfig
from ragsim.mock_server import create_app

CANARY = "CANARY-srv001"


def client(pack, **cfg):
    base = {"time_scale": 0.0, "error_rate": 0.0, "slow_tail_prob": 0.0}
    app = create_app(pack, CANARY, MockRagConfig(**{**base, **cfg}))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://mock")


async def test_json_chat(pack):
    async with client(pack) as c:
        r = await c.post(
            "/chat", json={"query": "qual a garantia do scanner?", "user_id": "u"}, headers={"x-request-id": "abc"}
        )
    assert r.status_code == 200 and "12 meses" in r.json()["answer"] and r.headers["x-request-id"] == "abc"


async def test_sse_stream_format(pack):
    async with client(pack, stream_chunk_tokens=2) as c:
        r = await c.post("/chat/stream", json={"query": "qual a garantia do scanner?", "user_id": "u"})
    lines = [ln for ln in r.text.split("\n") if ln.startswith("data:")]
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert lines[-1] == "data: [DONE]" and len(lines) > 3


async def test_errors_map_to_http_status(pack):
    async with client(pack, rate_limit_burst=1, rate_limit_rps=0.1) as c:
        assert (await c.post("/chat/stream", json={"query": "", "user_id": "u"})).status_code == 422
        assert (await c.post("/chat", json={"query": "garantia", "user_id": "x"})).status_code == 200
        r = await c.post("/chat/stream", json={"query": "garantia", "user_id": "x"})
        assert r.status_code == 429 and float(r.headers["retry-after"]) > 0


async def test_stats_and_health(pack):
    async with client(pack) as c:
        assert (await c.get("/health")).json() == {"status": "ok"}
        await c.post("/chat", json={"query": "garantia do scanner", "user_id": "u"})
        assert (await c.get("/stats")).json()["served"] == 1


async def test_usage_exposed_in_json_and_sse(pack):
    async with client(pack) as c:
        j = (await c.post("/chat", json={"query": "garantia do scanner", "user_id": "a"})).json()
        sse = (await c.post("/chat/stream", json={"query": "garantia do scanner", "user_id": "b"})).text
    assert j["usage"]["input_tokens"] > 0 and j["usage"]["output_tokens"] > 0
    assert '"usage"' in sse and sse.rstrip().endswith("data: [DONE]")
