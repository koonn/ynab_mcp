import os
from dataclasses import dataclass


class ConfigError(Exception):
    """設定不備を人間向けメッセージで表すエラー。"""


@dataclass(frozen=True)
class Settings:
    api_token: str
    default_budget_id: str | None
    cache_ttl_seconds: int
    week_start: int


def load_settings() -> Settings:
    api_token = os.environ.get("YNAB_API_TOKEN")
    if not api_token:
        raise ConfigError(
            "環境変数 YNAB_API_TOKEN が設定されていません。"
            "YNABのPersonal Access Tokenをexportしてください。"
        )
    return Settings(
        api_token=api_token,
        default_budget_id=os.environ.get("YNAB_DEFAULT_BUDGET_ID") or None,
        cache_ttl_seconds=int(os.environ.get("YNAB_MCP_CACHE_TTL", "300")),
        week_start=int(os.environ.get("YNAB_MCP_WEEK_START", "0")),
    )
