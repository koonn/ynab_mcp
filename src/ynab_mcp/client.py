from typing import Any

import httpx

from .cache import TTLCache
from .config import Settings

YNAB_BASE_URL = "https://api.ynab.com/v1"
# この応答なら要求は処理されていない。408・5xx などは反映されたかどうか分からないので含めない
REJECTED_STATUSES = frozenset({400, 401, 403, 404, 409, 422, 429})


WRITE_DISABLED_MESSAGE = (
    "書き込みは無効です。予算の割り当て・目標の変更、取引・予定取引の作成・修正・削除、"
    "支払先の名前変更をするには、"
    "環境変数 YNAB_ALLOW_WRITE=1 を設定してMCPサーバーを再起動してください。"
)


class YnabApiError(Exception):
    """人間向けメッセージに変換済みのYNAB APIエラー。

    rejected は、サーバーが要求を明らかに断った(何も反映していない)とき True。
    """

    def __init__(self, message: str, rejected: bool = False):
        super().__init__(message)
        self.rejected = rejected


class YnabNotFoundError(YnabApiError):
    """404(対象が存在しない。削除後の読み直しで「消えた」の判定にも使う)。"""


class YnabClient:
    def __init__(
        self,
        settings: Settings,
        cache: TTLCache | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings
        self._cache = cache or TTLCache(default_ttl=settings.cache_ttl_seconds)
        self._http = httpx.AsyncClient(
            base_url=YNAB_BASE_URL,
            headers={"Authorization": f"Bearer {settings.api_token}"},
            timeout=10.0,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get(
        self, path: str, params: dict[str, Any] | None = None, fresh: bool = False
    ) -> dict:
        """GETする。fresh=True ならキャッシュを読まずにAPIを叩く(結果はキャッシュに入れる)。"""
        cache_key = (path, tuple(sorted((params or {}).items())))
        if not fresh:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached
        data = await self._send("GET", path, params=params)
        self._cache.set(cache_key, data)
        return data

    async def _patch(self, path: str, body: dict) -> dict:
        """PATCHする。書き込みが有効なときだけ通す。成否にかかわらずキャッシュを捨てる。"""
        if not self._settings.allow_write:
            raise YnabApiError(WRITE_DISABLED_MESSAGE)
        try:
            return await self._send("PATCH", path, json=body)
        finally:
            self._cache.clear()

    async def _put(self, path: str, body: dict) -> dict:
        """PUTする。書き込みが有効なときだけ通す。成否にかかわらずキャッシュを捨てる。再送はしない。"""
        if not self._settings.allow_write:
            raise YnabApiError(WRITE_DISABLED_MESSAGE)
        try:
            return await self._send("PUT", path, json=body)
        finally:
            self._cache.clear()

    async def _post(self, path: str, body: dict) -> dict:
        """POSTする。書き込みが有効なときだけ通す。成否にかかわらずキャッシュを捨てる。

        再送はしない(送ったか不明な失敗を自動で繰り返すと二重入力になる)。
        """
        if not self._settings.allow_write:
            raise YnabApiError(WRITE_DISABLED_MESSAGE)
        try:
            return await self._send("POST", path, json=body)
        finally:
            self._cache.clear()

    async def _delete(self, path: str) -> dict:
        """DELETEする。書き込みが有効なときだけ通す。成否にかかわらずキャッシュを捨てる。"""
        if not self._settings.allow_write:
            raise YnabApiError(WRITE_DISABLED_MESSAGE)
        try:
            return await self._send("DELETE", path)
        finally:
            self._cache.clear()

    async def _send(self, method: str, path: str, **kwargs: Any) -> dict:
        try:
            resp = await self._http.request(method, path, **kwargs)
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            error = self._translate_error(e)
            error.rejected = e.response.status_code in REJECTED_STATUSES
            raise error from e
        except httpx.HTTPError as e:
            detail = str(e)
            # ヘッダーの不備などは、例外の文に Authorization の値(鍵)がそのまま入る。
            if not (
                isinstance(e, httpx.LocalProtocolError)
                or "Bearer" in detail
                or self._settings.api_token in detail
            ):
                raise YnabApiError(f"YNAB APIへの接続に失敗しました: {detail}") from e
            error_name = type(e).__name__
        else:
            return resp.json()["data"]
        # except の外で投げ、元の例外を __cause__ / __context__ に残さない。
        raise YnabApiError(f"YNAB APIへの接続に失敗しました ({error_name})。")

    @staticmethod
    def _translate_error(e: httpx.HTTPStatusError) -> YnabApiError:
        status = e.response.status_code
        if status == 401:
            return YnabApiError(
                "YNAB APIトークンが無効か期限切れです。YNAB_API_TOKEN を確認してください。"
            )
        if status == 429:
            return YnabApiError(
                "YNAB APIのレート制限(200/時)に達しました。しばらく時間を置く必要があります。"
            )
        if status == 400:
            try:
                detail = e.response.json()["error"]["detail"]
            except (ValueError, KeyError, TypeError):
                detail = e.response.text[:200]
            return YnabApiError(f"YNAB APIが変更を受け付けませんでした: {detail}")
        if status == 404:
            return YnabNotFoundError("指定した budget_id / リソースが見つかりません。")
        return YnabApiError(f"YNAB APIエラー (status={status}): {e.response.text[:200]}")

    async def list_budgets(self) -> list[dict]:
        return (await self._get("/budgets"))["budgets"]

    async def get_categories(self, budget_id: str, fresh: bool = False) -> list[dict]:
        return (await self._get(f"/budgets/{budget_id}/categories", fresh=fresh))["category_groups"]

    async def get_month(self, budget_id: str, month: str, fresh: bool = False) -> dict:
        return (await self._get(f"/budgets/{budget_id}/months/{month}", fresh=fresh))["month"]

    async def update_month_category(
        self, budget_id: str, month: str, category_id: str, budgeted_milliunits: int
    ) -> dict:
        """指定月・カテゴリの Assigned(budgeted) を設定する。API が受け付けるのは budgeted だけ。"""
        path = f"/budgets/{budget_id}/months/{month}/categories/{category_id}"
        body = {"category": {"budgeted": budgeted_milliunits}}
        return (await self._patch(path, body))["category"]

    async def update_category(self, budget_id: str, category_id: str, fields: dict) -> dict:
        """カテゴリの目標(goal_*)などを更新する。fields はそのまま category に入れる。"""
        path = f"/budgets/{budget_id}/categories/{category_id}"
        return (await self._patch(path, {"category": fields}))["category"]

    async def list_accounts(self, budget_id: str, fresh: bool = False) -> list[dict]:
        return (await self._get(f"/budgets/{budget_id}/accounts", fresh=fresh))["accounts"]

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

    async def list_scheduled_transactions(self, budget_id: str, fresh: bool = False) -> list[dict]:
        """予定取引の一覧。削除済みは除く。"""
        data = await self._get(f"/budgets/{budget_id}/scheduled_transactions", fresh=fresh)
        return [t for t in data["scheduled_transactions"] if not t.get("deleted")]

    async def delete_scheduled_transaction(
        self, budget_id: str, scheduled_transaction_id: str
    ) -> dict:
        """予定取引を1件削除する(元に戻せない)。"""
        path = f"/budgets/{budget_id}/scheduled_transactions/{scheduled_transaction_id}"
        return (await self._delete(path))["scheduled_transaction"]

    async def create_transaction(self, budget_id: str, transaction: dict) -> dict:
        """取引を1件作る。応答の data(transaction_ids / transaction など)をそのまま返す。"""
        return await self._post(f"/budgets/{budget_id}/transactions", {"transaction": transaction})

    async def get_transaction(self, budget_id: str, transaction_id: str) -> dict:
        """取引を1件、キャッシュを使わずに読む(作成の確認用)。"""
        path = f"/budgets/{budget_id}/transactions/{transaction_id}"
        return (await self._get(path, fresh=True))["transaction"]

    async def create_scheduled_transaction(self, budget_id: str, scheduled: dict) -> dict:
        """予定取引を1件作る。応答の data(scheduled_transaction)をそのまま返す。"""
        path = f"/budgets/{budget_id}/scheduled_transactions"
        return await self._post(path, {"scheduled_transaction": scheduled})

    async def get_scheduled_transaction(
        self, budget_id: str, scheduled_transaction_id: str
    ) -> dict:
        """予定取引を1件、キャッシュを使わずに読む(作成の確認用)。"""
        path = f"/budgets/{budget_id}/scheduled_transactions/{scheduled_transaction_id}"
        return (await self._get(path, fresh=True))["scheduled_transaction"]

    async def update_transaction(
        self, budget_id: str, transaction_id: str, transaction: dict
    ) -> dict:
        """取引を1件更新する(PUT)。transaction は送る項目をすべて含めること(部分更新ではない)。"""
        path = f"/budgets/{budget_id}/transactions/{transaction_id}"
        return (await self._put(path, {"transaction": transaction}))["transaction"]

    async def delete_transaction(self, budget_id: str, transaction_id: str) -> dict:
        """取引を1件削除する(元に戻せない)。"""
        path = f"/budgets/{budget_id}/transactions/{transaction_id}"
        return (await self._delete(path))["transaction"]

    async def find_transaction(self, budget_id: str, transaction_id: str) -> dict | None:
        """取引を1件、キャッシュを使わずに読む。無ければ(404)None。"""
        try:
            return await self.get_transaction(budget_id, transaction_id)
        except YnabNotFoundError:
            return None

    async def update_scheduled_transaction(
        self, budget_id: str, scheduled_transaction_id: str, scheduled: dict
    ) -> dict:
        """予定取引を1件更新する(PUT)。scheduled は送る項目をすべて含めること。"""
        path = f"/budgets/{budget_id}/scheduled_transactions/{scheduled_transaction_id}"
        return (await self._put(path, {"scheduled_transaction": scheduled}))[
            "scheduled_transaction"
        ]

    async def find_scheduled_transaction(
        self, budget_id: str, scheduled_transaction_id: str
    ) -> dict | None:
        """予定取引を1件、キャッシュを使わずに読む。無ければ(404)None。"""
        try:
            return await self.get_scheduled_transaction(budget_id, scheduled_transaction_id)
        except YnabNotFoundError:
            return None

    async def list_payees(self, budget_id: str, fresh: bool = False) -> list[dict]:
        """支払先の一覧。削除済みは除く。"""
        data = await self._get(f"/budgets/{budget_id}/payees", fresh=fresh)
        return [p for p in data["payees"] if not p.get("deleted")]

    async def update_payee(self, budget_id: str, payee_id: str, fields: dict) -> dict:
        """支払先を更新する(PATCH)。fields はそのまま payee に入れる。"""
        path = f"/budgets/{budget_id}/payees/{payee_id}"
        return (await self._patch(path, {"payee": fields}))["payee"]
