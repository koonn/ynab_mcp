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
    # 貼り付けや `$(cat ...)` で付く前後の空白・改行は取り除いて使う。
    api_token = os.environ.get("YNAB_API_TOKEN", "").strip()
    if not api_token:
        raise ConfigError(
            "環境変数 YNAB_API_TOKEN が設定されていません。"
            "YNABのPersonal Access Tokenをexportしてください。"
        )
    if not all(" " <= ch <= "~" for ch in api_token):
        # HTTPヘッダーに載らない値。エラー文に鍵の値は入れない。
        raise ConfigError(
            "環境変数 YNAB_API_TOKEN に、途中の改行・制御文字・ASCII以外の文字が含まれています。"
            "Personal Access Tokenを入れ直してください。"
        )
    return Settings(
        api_token=api_token,
        default_budget_id=os.environ.get("YNAB_DEFAULT_BUDGET_ID") or None,
        cache_ttl_seconds=int(os.environ.get("YNAB_MCP_CACHE_TTL", "300")),
        week_start=int(os.environ.get("YNAB_MCP_WEEK_START", "0")),
        allow_write=os.environ.get("YNAB_ALLOW_WRITE") == "1",
        write_log_path=Path(os.environ.get("YNAB_MCP_WRITE_LOG") or DEFAULT_WRITE_LOG).expanduser(),
    )
