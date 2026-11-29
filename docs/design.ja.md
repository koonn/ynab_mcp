# YNAB MCP サーバー 設計書

> この文書が「正」。英語版 `design.en.md` はLLM入力用のスナップショットであり、内容が食い違う場合は本書を優先する。要件は `docs/requirements.ja.md` を参照。

## 1. アーキテクチャ概要

```
┌─────────────────┐   stdio (JSON-RPC)   ┌──────────────────┐   HTTPS   ┌──────────┐
│ Claude Desktop  │ ───────────────────▶ │  ynab-mcp        │ ────────▶ │ YNAB API │
│ / Claude Code   │ ◀─────────────────── │  (サブプロセス)   │ ◀──────── │          │
└─────────────────┘   構造化JSON          └──────────────────┘           └──────────┘
                                              │
                                    プロセス内メモリキャッシュ (TTL)
```

- クライアントがサーバーを **サブプロセスとして起動**し、stdio 上の JSON-RPC で通信する（常駐デーモンではない）。
- サーバーは YNAB API を HTTPS で叩き、結果を集計・整形して構造化JSONで返す。
- 認証トークンは環境変数 `YNAB_API_TOKEN` から取得する。

## 2. 技術スタック

| 項目 | 選択 |
|---|---|
| 言語 | Python |
| パッケージ管理 | `uv` + `pyproject.toml` |
| Lint/Format | `ruff` |
| テスト | `pytest` |
| MCP実装 | Python 用 MCP SDK（`mcp` パッケージ） |
| HTTPクライアント | `httpx`（同期/非同期いずれか、SDKに合わせる） |
| コマンド | `[project.scripts]` で `ynab-mcp` を定義 |

## 3. モジュール構成（案）

```
ynab_mcp/
├── pyproject.toml
├── README.md
├── docs/
│   ├── requirements.ja.md / requirements.en.md
│   └── design.ja.md / design.en.md
├── src/ynab_mcp/
│   ├── __init__.py
│   ├── server.py          # MCPサーバー起点。Tool/Prompt登録、stdio起動
│   ├── config.py          # 環境変数（YNAB_API_TOKEN）読み込み、既定budget_id等
│   ├── client.py          # YNAB APIクライアント（HTTP + キャッシュ + エラー変換）
│   ├── cache.py           # プロセス内メモリTTLキャッシュ
│   ├── aggregations.py    # 期間集計・按分ペース計算（純粋関数、テスト対象）
│   ├── tools.py           # 各Toolの実装（client + aggregations を束ねる）
│   └── prompts.py         # daily/weekly/monthly の定型Prompt定義
└── tests/
    ├── test_aggregations.py   # 集計・ペース計算のユニットテスト（モックデータ）
    └── test_tools.py          # Tool出力の組み立てのテスト（偽のクライアント）
```

- **`aggregations.py` を純粋関数に切り出す**のが設計上の要点。テストは API通信やキャッシュから独立させる。

## 4. Tool インターフェース設計

すべての Tool は構造化JSONを返す。金額は YNAB の慣習に従い **milliunits（1000分の1通貨単位）** で扱い、返却時に通貨単位へ換算した値も併記する。

### 4.1 `list_budgets`

- 入力: なし
- 出力: `[{ "id": str, "name": str, "last_modified_on": str, "currency": {...} }, ...]`

### 4.2 `get_categories`

- 入力: `budget_id?: str`, `month?: str(YYYY-MM または YYYY-MM-01)`
- 出力（`month` 省略時）: カテゴリグループ → カテゴリの階層（配列）。各カテゴリに当月の `budgeted` / `activity` / `balance`（milliunits と換算値の両方）を含む。非表示・削除済みは除く。
- 出力（`month` 指定時）: `{ "month": "YYYY-MM-01", "to_be_budgeted_milliunits": int, "to_be_budgeted": <換算値>, "category_groups": [...] }`。`to_be_budgeted` は Ready to Assign。`category_groups` は省略時の配列と同じ構造で、各カテゴリに `hidden` が加わる。
  - 省略時の形を変えないため（後方互換）、月全体の値を持つ指定時だけ dict で包む。
  - `GET /budgets/{budget_id}/months/{month}` のカテゴリは平らな配列なので、グループ名と並びは `/categories` から引いて組み直す。
  - **非表示カテゴリは、その月に金額があれば含める**。過去月の集計から落とすと YNAB アプリの数字と合わなくなるため。削除済みは除く。
  - 突合の注意: 返るカテゴリの `activity` 合計には `Inflow: Ready to Assign`（収入）が含まれるが、YNAB の月単位の `activity` には含まれない。比べるときはこのカテゴリを除く。

### 4.3 `list_transactions`

- 入力: `budget_id?: str`, `since_date?: str(YYYY-MM-DD)`, `until_date?: str`, `category_id?: str`, `type?: "uncategorized"|"unapproved"`
- 出力: 取引明細の配列（日付・口座名 `account_name`・payee・カテゴリ・金額・メモ等）。深掘り用の生データ。
- 注: YNAB API は `since_date` を持つが `until_date` は持たないため、上限日でのフィルタは **サーバー側で実施**する。

### 4.4 `get_period_summary`

- 入力: `budget_id?: str`, `period: "daily"|"weekly"|"monthly"`, `date?: str(YYYY-MM-DD, 省略時は当日)`
- 出力:
  ```json
  {
    "period": "weekly",
    "range": { "start": "2026-07-06", "end": "2026-07-12" },
    "actual": { "total_spent": <換算値>, "by_category": [ ... ] },
    "pace": {
      "monthly_budget": <換算値>,
      "prorated_target": <換算値>,
      "note": "月次予算からの按分による参考値。YNABに週次/日次予算は存在しない。"
    }
  }
  ```

### 4.5 `list_accounts`

- 入力: `budget_id?: str`
- 出力: `[{ "id", "name", "type"（creditCard 等）, "on_budget", "closed", "balance", "cleared_balance", "uncleared_balance" }]`。残高 3 種は milliunits（`*_milliunits`）と換算値の両方。
- `GET /budgets/{budget_id}/accounts` を使う。削除済みは除き、閉鎖済みは `closed: true` で含める。
- 符号は YNAB の生のまま（クレジットカードの未払いはマイナス）。残高は現在値のみで、過去時点の残高は API から取れない。

## 5. 集計ロジック（`aggregations.py`）

### 5.1 期間レンジの決定

- `daily`: 指定日の 00:00–23:59。
- `weekly`: 指定日を含む週（週の開始曜日は設定で固定。既定は月曜）。
- `monthly`: 指定日の属する暦月。

### 5.2 実績集計

- 対象期間内の取引を合算。カテゴリ別内訳も生成。
- 送金（transfer）や除外すべき取引の扱いは実装時に確定（初期は支出カテゴリのみ合算）。

### 5.3 按分ペース指標

- 月次予算（当該カテゴリ群の `budgeted` 合計）を基準に、期間長に応じて按分:
  - `daily`: `月予算 ÷ 当月日数`
  - `weekly`: `月予算 ÷ 当月日数 × 対象期間の日数`
  - `monthly`: 月予算そのもの
- **参考値**であることを `note` で明示する。

## 6. キャッシュ設計（`cache.py`）

- キー: エンドポイント + パラメータ。値: レスポンス。TTL: 数分（設定で調整可、既定300秒程度）。
- プロセス内の辞書ベース。プロセス終了で消える。永続化しない。
- 目的はレート制限（200/h）緩和と対話中の連続クエリ高速化。

## 7. エラーハンドリング（`client.py`）

| API応答 | 変換後メッセージ（人間向け） |
|---|---|
| 401 | 「YNAB APIトークンが無効か期限切れです。`YNAB_API_TOKEN` を確認してください。」 |
| 429 | 「YNAB APIのレート制限（200/時）に達しました。しばらく待って再試行してください。」 |
| 404 | 「指定した budget_id / リソースが見つかりません。」 |
| その他 | ステータスコードと概要を含む汎用メッセージ |

## 8. 設定・クライアント登録

### Claude Code (`.mcp.json`)

```json
{
  "mcpServers": {
    "ynab": {
      "command": "uv",
      "args": ["run", "ynab-mcp"],
      "env": { "YNAB_API_TOKEN": "${YNAB_API_TOKEN}" }
    }
  }
}
```

### Claude Desktop

- 設定ファイルの `mcpServers` に同様のエントリを追加（実値はシェル環境変数から）。
- 実値の `YNAB_API_TOKEN` は各自 `~/.zshrc` 等で `export` する。

## 9. テスト方針

- `tests/test_aggregations.py` で、期間レンジ決定・実績集計・按分ペース計算・`month` の正規化を **モックデータ**で検証する。
- `tests/test_tools.py` で、Tool の出力の組み立て（絞り込み・グループ構造・後方互換）を **偽のクライアント**で検証する。
- API通信・キャッシュ・MCP登録は自動テスト対象外（手動確認）。

## 付録: 捨てた選択肢と理由

| 捨てた選択肢 | 理由 |
|---|---|
| OAuth認証 | 個人専用・配布なし。認可フロー/リフレッシュのコストに見合わない → PAT |
| `.env` でのトークン管理 | 誤コミットリスク。クライアント設定の `env` 注入を採用 |
| 単一Budget固定設計 | 将来の複数Budget切替が明確。コスト増がないため最初から `budget_id` を持たせる |
| Resources中心 | パラメータ付きクエリが中心で Tools が適する |
| 生データのみ返す設計 | 金額計算のLLM任せは取りこぼしリスク → ハイブリッド |
| サーバー集計のみ（生データToolなし） | 自由な深掘りに対応できない → ハイブリッド |
| 週次/日次で実績のみ表示 | 「このペースで大丈夫か」が分からず計画目的を満たさない → 按分ペース指標を追加 |
| delta request + 永続キャッシュ | レート制限到達が稀でコストに見合わない → インメモリのみ |
| サーバー側でMarkdown整形 | クライアントごとに欲しい形式が異なる → 構造化JSON |
| Write機能 | 誤操作ガードレール設計がスコープを超える → 対象外 |
| CI・カバレッジ整備 | 個人用小規模ツールにオーバースペック → ロジックのみユニットテスト |
| bilingual単一ファイル | 役割分担（ja=正 / en=LLM入力）を明確化 → 言語別ファイル |

> この設計プロジェクトの汎用的な判断軸は、Obsidian vault の [[個人用Read-only MCPサーバーの設計プレイブック]] に抽象化して切り出してある。
