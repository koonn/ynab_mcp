# ynab-mcp

[YNAB](https://www.ynab.com/)（You Need A Budget）の家計データを読み取る個人用MCPサーバー。Claude Desktop / Claude CodeからDaily/Weekly/Monthlyの支出振り返り・計画支援に使う。

書き込みは**予算の割り当て（Assigned）・目標（ターゲット）と、予定取引の削除だけ**で、確認つきの2段階、かつ `YNAB_ALLOW_WRITE=1` を設定したときだけ動く（下の「書き込み」）。取引の作成・編集・削除（予定取引の削除を除く）はできない。詳細な要件・設計は `docs/requirements.ja.md` / `docs/design.ja.md` を参照（日本語版が正）。

## セットアップ

```bash
uv sync
```

YNABのPersonal Access Token（[YNAB設定画面](https://app.ynab.com/settings/developer)で発行）をシェルの環境変数にexportする。リポジトリには一切書き込まない。

```bash
# ~/.zshrc 等に追記
export YNAB_API_TOKEN="your-personal-access-token"
```

任意の追加設定（省略可）:

| 環境変数 | 用途 | 既定値 |
|---|---|---|
| `YNAB_DEFAULT_BUDGET_ID` | Budgetが複数ある場合の既定budget_id | なし(単一Budgetなら自動解決) |
| `YNAB_MCP_CACHE_TTL` | プロセス内キャッシュのTTL(秒) | 300 |
| `YNAB_MCP_WEEK_START` | 週の開始曜日(0=月曜) | 0 |
| `YNAB_ALLOW_WRITE` | `1` のときだけ書き込みToolが動く | 未設定(無効) |
| `YNAB_MCP_WRITE_LOG` | 書き込みの記録ファイル | `~/.local/state/ynab-mcp/changes.jsonl` |

## 動作確認

```bash
uv run ruff check .
uv run pytest
uv run python -c "from ynab_mcp.server import mcp"   # importスモークテスト
```

## Claude Codeへの登録

このリポジトリの `.mcp.json` にプロジェクトスコープで登録済み。`ynab_mcp` ディレクトリで作業する際、Claude Codeが自動的にサーバーを認識する（初回は承認プロンプトが出る）。

## Claude Desktopへの登録

Claude Desktopの設定ファイル（`~/Library/Application Support/Claude/claude_desktop_config.json`）の `mcpServers` に以下を追加する。

```json
{
  "mcpServers": {
    "ynab": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/ynab_mcp", "ynab-mcp"],
      "env": { "YNAB_API_TOKEN": "${YNAB_API_TOKEN}", "YNAB_ALLOW_WRITE": "0" }
    }
  }
}
```

## 提供するTool

- `list_budgets` — Budget一覧
- `get_categories(budget_id?, month?)` — カテゴリのbudgeted/activity/balance(省略時は当月。`month`指定時はその月とReady to Assign)
- `list_accounts(budget_id?)` — 口座一覧と現在の残高
- `list_transactions(budget_id?, since_date?, until_date?, category_id?, type?)` — 取引明細
- `get_period_summary(period, budget_id?, date?)` — 期間別の支出実績+月次予算からの按分ペース(参考値)
- `list_scheduled_transactions(budget_id?)` — 予定取引の一覧（id・次の日付・頻度・金額・支払先・カテゴリ・口座・メモ）

### 書き込み（割り当て・目標・予定取引の削除・取引と予定取引の作成）

- `preview_assignments(month, changes, budget_id?)` — 指定月の割り当て変更をプレビューする。今の額 → 新しい額、Ready to Assign の変化（見込み）を返し、確認トークンを発行する。**書き込まない**
- `preview_targets(changes, budget_id?)` — カテゴリの目標変更をプレビューし、確認トークンを発行する。**書き込まない**
- `apply_budget_changes(confirmation_token)` — トークンの変更を書き込み、読み直した値を返す
- `preview_delete_scheduled_transaction(scheduled_transaction_id, budget_id?)` — 予定取引1件の削除をプレビューする。消す対象の全項目と確認トークンを返す。**消さない**
- `apply_delete_scheduled_transaction(confirmation_token)` — プレビューした予定取引を削除し、読み直して消えたことを確かめる。**元に戻せない**。割り当て・目標用のトークンでは使えない（逆も同じ）
- `preview_create_transaction(account, date, direction, amount, payee_name, category?, memo?, flag_color?, cleared?, approved?, budget_id?)` — 普通の取引（今日以前）の作成をプレビューする。解決済みの内容と確認トークンを返す。**書き込まない**
- `apply_create_transaction(confirmation_token)` — 取引を作成し、読み直して頼んだとおりか照合する
- `preview_create_scheduled_transaction(account, date, frequency, direction, amount, payee_name, category?, memo?, flag_color?, budget_id?)` — 予定取引（今日より後〜5年先。1回きり・繰り返し）の作成をプレビューする。**書き込まない**
- `apply_create_scheduled_transaction(confirmation_token)` — 予定取引を作成し、読み直して照合する

`changes` の例（食費から娯楽へ5,000円移す）:

```json
[{"category_id": "<食費のid>", "delta": -5000}, {"category_id": "<娯楽のid>", "delta": 5000}]
```

金額は `budgeted`（設定後の額）か `delta`（増減）で、通貨単位か `*_milliunits` のどちらか1つを指定する。

### 取引・予定取引の作成の使い方

- **金額と符号**: `amount` は円で**常に正の額**、`direction` は `expense`（支出）か `income`（収入）を**必ず明示**する。符号は `direction` だけで決まり（支出は YNAB には負で送る）、負の額・0 はエラー。プレビューの `to_create` に符号つきの金額が出るので、同意を得る前に確認する
- **口座・カテゴリ**: ID でも名前でも指定できる（カテゴリは `グループ/カテゴリ` も可）。名前が複数に当たるときはエラーで候補を返す。支払先は `payee_name`（無ければ YNAB 側で新規の支払先になる）
- **日付**: 取引は今日以前。未来の日付はエラーで「予定取引を使って」と返す。予定取引は今日より後〜5年先で、`frequency` は `never`（1回きり）/`daily`/`weekly`/`everyOtherWeek`/`twiceAMonth`/`every4Weeks`/`monthly`/`everyOtherMonth`/`every3Months`/`every4Months`/`twiceAYear`/`yearly`/`everyOtherYear`
- **既定値**: 取引は `cleared=uncleared`、`approved=true`。`import_id` は付けない
- **作成後の確認**: 作成後にキャッシュを使わず読み直して照合し、`confirmed`（true/false）・`status`（`confirmed`/`mismatch`/`unconfirmed`）・`discrepancies`（食い違い）・`created_id` を返す。`confirmed: false` のときは**未確認**。送信に失敗したときも含め、**自動では再送しない**（二重入力の防止）ので、`list_transactions` / `list_scheduled_transactions` で実際の状態を確かめてからやり直す。変更記録にも照合結果（`status`）が残る
- **対象外**: 振替（`transfer_account`）と分割（`subtransactions`）はプレビューでエラーになる。作成済みの取引・予定取引の編集も未対応

## 書き込み

方針: 当初は Read-only だったが、**毎月の割り当てを家計アシスタントと相談しながら埋めたい**という理由ができたので、割り当てと目標に限って書き込みを入れた（理由とガードレールの詳細は `docs/requirements.ja.md` 4.4）。のちに、解約したサブスクの予定取引が残って取引が自動で入るのを防ぐため、**予定取引の削除だけ**を同じガードレールで許可した（2026-12-03、`docs/requirements.ja.md` 4.5）。さらに、定期支払いや現金払いの入力を任せるため、**取引・予定取引の作成**（1件ずつ、振替・分割なし）を許可した（2026-12-04、4.6）。

ガードレール:

1. **有効にしたときだけ動く**。`YNAB_ALLOW_WRITE=1` が無いと、プレビューを含む書き込みToolはエラーを返す
2. **プレビュー → 適用の2段階**。適用には、プレビューで発行した確認トークン（1回限り・10分で失効）が要る
3. **古いプレビューで上書きしない**。プレビュー後に対象カテゴリの額・目標、またはその月の Ready to Assign が変わっていたら、何も書かずに止める（予定取引の削除は、対象の全項目が1つでも変わっていたら消さずに止める）
4. **適用後に読み直して**、反映された値を返す（作成は頼んだ内容との照合結果も返し、確認できなければ未確認と分かる状態で返す）
5. **記録を残す**。適用した変更（予定取引の削除は消す前の全項目、作成は頼んだ内容と読み直した実体・照合結果）を `~/.local/state/ynab-mcp/changes.jsonl`（`YNAB_MCP_WRITE_LOG` で変更可）に1行ずつ追記する。リポジトリの外なので、家計の実データがコミットされることはない

有効にする手順:

- Claude Code: シェルで `export YNAB_ALLOW_WRITE=1` してから Claude Code を起動する（`.mcp.json` が `${YNAB_ALLOW_WRITE:-0}` で引き継ぐ）。起動済みなら `/mcp` からサーバーを再接続する
- Claude Desktop: 設定ファイルの `env` で `"YNAB_ALLOW_WRITE": "1"` にして、Claude Desktop を再起動する

記録の確認:

```bash
tail -n 5 ~/.local/state/ynab-mcp/changes.jsonl
```

目標について API でできないこと: 目標の種類（目標残高・日付までの目標残高・毎月の積立など）を直接選ぶこと、`goal_day`（曜日・日）や Snooze の設定。`goal_frequency` を指定すると周期つきの「Needed for spending」目標に置き換わる。

## 提供するPrompt

- `daily_review` / `weekly_review` / `monthly_review` — 定型の振り返りプロンプト

## License

Apache License 2.0. 詳細は [LICENSE](./LICENSE) を参照。
