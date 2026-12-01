import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WRITE_LOG = Path("~/.local/state/ynab-mcp/changes.jsonl").expanduser()


class ConfigError(Exception):
    """設定不備を人間向けメッセージで表すエラー。"""


@dataclass(frozen=True)
class Settings:
    api_token: str
    default_budget_id: str | None
    cache_ttl_seconds: int
    week_start: int
    allow_write: bool = False
    write_log_path: Path = DEFAULT_WRITE_LOG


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
        allow_write=os.environ.get("YNAB_ALLOW_WRITE") == "1",
        write_log_path=Path(os.environ.get("YNAB_MCP_WRITE_LOG") or DEFAULT_WRITE_LOG).expanduser(),
    )
