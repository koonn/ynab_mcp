"""API トークンが、エラーの文などに出ないことを確かめる(鍵はすべて架空)。"""

import asyncio
import socket
import traceback

import httpx
import pytest

from ynab_mcp.client import YnabApiError, YnabClient
from ynab_mcp.config import ConfigError, Settings, load_settings


def _settings(api_token: str) -> Settings:
    return Settings(api_token=api_token, default_budget_id=None, cache_ttl_seconds=0, week_start=0)


def _send_error(client: YnabClient) -> YnabApiError:
    async def run() -> None:
        try:
            await client.list_budgets()
        finally:
            await client.aclose()

    with pytest.raises(YnabApiError) as info:
        asyncio.run(run())
    return info.value


def _everything(error: BaseException) -> str:
    """利用者や記録に届きうる文(例外の連鎖を含む)。"""
    chain = []
    current: BaseException | None = error
    while current is not None:
        chain.append(f"{current} {current!r}")
        current = current.__cause__ or current.__context__
    return "".join(chain + traceback.format_exception(error))


@pytest.mark.parametrize("raw", ["dummy-token\n", "  dummy-token  ", "\r\n\tdummy-token\r\n"])
def test_surrounding_whitespace_is_stripped(monkeypatch, raw):
    monkeypatch.setenv("YNAB_API_TOKEN", raw)

    assert load_settings().api_token == "dummy-token"


def test_whitespace_only_token_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv("YNAB_API_TOKEN", " \n")

    with pytest.raises(ConfigError, match="設定されていません"):
        load_settings()


@pytest.mark.parametrize(
    "raw",
    ["dummy\ntoken", "dummy\r\ntoken", "dummy\ttoken", "dummy\x01token", "dummy\x7ftoken",
     "dummyあtoken"],
)  # fmt: skip
def test_unsendable_token_is_rejected_without_showing_it(monkeypatch, raw):
    monkeypatch.setenv("YNAB_API_TOKEN", raw)

    with pytest.raises(ConfigError) as info:
        load_settings()

    text = _everything(info.value)
    assert "dummy" not in text
    assert "あ" not in str(info.value)


def test_header_error_from_real_transport_hides_token():
    # ヘッダーの検査は実際の送信経路でだけ走るので、接続を受けるだけの手元のソケットを使う。
    with socket.create_server(("127.0.0.1", 0)) as server:
        client = YnabClient(_settings("dummy-token\n"))
        client._http.base_url = f"http://127.0.0.1:{server.getsockname()[1]}"
        error = _send_error(client)

    text = _everything(error)
    assert "dummy-token" not in text
    assert "Bearer" not in text
    assert "LocalProtocolError" in str(error)


@pytest.mark.parametrize("leaked", ["Bearer dummy-token", "dummy-token"])
def test_transport_error_mentioning_token_is_hidden(leaked):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom: {leaked}", request=request)

    client = YnabClient(_settings("dummy-token"), transport=httpx.MockTransport(handler))

    text = _everything(_send_error(client))
    assert "dummy-token" not in text
    assert "Bearer" not in text


def test_ordinary_transport_error_keeps_detail():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed", request=request)

    client = YnabClient(_settings("dummy-token"), transport=httpx.MockTransport(handler))
    error = _send_error(client)

    assert "name resolution failed" in str(error)
    assert isinstance(error.__cause__, httpx.ConnectError)
