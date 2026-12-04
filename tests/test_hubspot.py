import httpx
import pytest

from app.hubspot import HubSpotClient, HubSpotError


def deal(i):
    return {"id": str(i), "properties": {"dealname": f"d{i}", "dealstage": "qualifiedtobuy"}}


def test_follows_pagination():
    pages = {
        None: {"results": [deal(1), deal(2)], "paging": {"next": {"after": "abc"}}},
        "abc": {"results": [deal(3)]},
    }

    def handler(request: httpx.Request):
        assert request.headers["Authorization"] == "Bearer t"
        return httpx.Response(200, json=pages[request.url.params.get("after")])

    client = HubSpotClient("t", http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert [d["id"] for d in client.iter_deals()] == ["1", "2", "3"]


def test_backs_off_on_rate_limit_then_succeeds():
    responses = [
        httpx.Response(429, headers={"Retry-After": "1"}),
        httpx.Response(503),
        httpx.Response(200, json={"results": [deal(1)]}),
    ]
    waits = []
    client = HubSpotClient(
        "t",
        http=httpx.Client(transport=httpx.MockTransport(lambda r: responses.pop(0))),
        sleep=waits.append,
    )
    assert len(list(client.iter_deals())) == 1
    assert waits == [1.0, 2.0]  # Retry-After honoured, then exponential


def test_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, text="bad token")

    client = HubSpotClient("t", http=httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(HubSpotError, match="401"):
        list(client.iter_deals())
    assert len(calls) == 1
