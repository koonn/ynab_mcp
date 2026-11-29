from typing import Any

import httpx

from .cache import TTLCache
from .config import Settings

YNAB_BASE_URL = "https://api.ynab.com/v1"


class YnabApiError(Exception):
    """人間向けメッセージに変換済みのYNAB APIエラー。"""


class YnabClient:
    def __init__(self, settings: Settings, cache: TTLCache | None = None):
        self._settings = settings
        self._cache = cache or TTLCache(default_ttl=settings.cache_ttl_seconds)
        self._http = httpx.AsyncClient(
            base_url=YNAB_BASE_URL,
            headers={"Authorization": f"Bearer {settings.api_token}"},
            timeout=10.0,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        cache_key = (path, tuple(sorted((params or {}).items())))
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            resp = await self._http.get(path, params=params)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise self._translate_error(e) from e
        except httpx.HTTPError as e:
            raise YnabApiError(f"YNAB APIへの接続に失敗しました: {e}") from e
        data = resp.json()["data"]
        self._cache.set(cache_key, data)
        return data

    @staticmethod
    def _translate_error(e: httpx.HTTPStatusError) -> YnabApiError:
        status = e.response.status_code
        if status == 401:
            return YnabApiError(
                "YNAB APIトークンが無効か期限切れです。YNAB_API_TOKEN を確認してください。"
            )
        if status == 429:
            return YnabApiError(
                "YNAB APIのレート制限(200/時)に達しました。しばらく待って再試行してください。"
            )
        if status == 404:
            return YnabApiError("指定した budget_id / リソースが見つかりません。")
        return YnabApiError(f"YNAB APIエラー (status={status}): {e.response.text[:200]}")

    async def list_budgets(self) -> list[dict]:
        return (await self._get("/budgets"))["budgets"]

    async def get_categories(self, budget_id: str) -> list[dict]:
        return (await self._get(f"/budgets/{budget_id}/categories"))["category_groups"]

    async def get_month(self, budget_id: str, month: str) -> dict:
        return (await self._get(f"/budgets/{budget_id}/months/{month}"))["month"]

    async def list_accounts(self, budget_id: str) -> list[dict]:
        return (await self._get(f"/budgets/{budget_id}/accounts"))["accounts"]

    async def list_transactions(
        self, budget_id: str, since_date: str | None = None, transaction_type: str | None = None
    ) -> list[dict]:
        params: dict[str, Any] = {}
        if since_date:
            params["since_date"] = since_date
        if transaction_type:
            params["type"] = transaction_type
        return (await self._get(f"/budgets/{budget_id}/transactions", params=params or None))[
            "transactions"
        ]
