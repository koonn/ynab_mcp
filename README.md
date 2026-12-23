# ynab-mcp

[YNAB](https://www.ynab.com/)（You Need A Budget）の家計データを読み取る個人用MCPサーバー。Claude Desktop / Claude CodeからDaily/Weekly/Monthlyの支出振り返り・計画支援に使う。

書き込みは**予算の割り当て（Assigned）・目標（ターゲット）、予定取引の削除、取引・予定取引の作成、取引・予定取引の修正、取引の削除、支払先の名前変更だけ**で、確認つきの2段階、かつ `YNAB_ALLOW_WRITE=1` を設定したときだけ動く（下の「書き込み」）。カテゴリ・口座の変更、振替・分割の作成や修正はできない。詳細な要件・設計は `docs/requirements.ja.md` / `docs/design.ja.md` を参照。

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
- `list_payees(budget_id?, name?)` — 支払先の一覧（削除済みを除く。`name` で部分一致の絞り込み。振替の支払先は `is_transfer`）
- `list_transactions(budget_id?, since_date?, until_date?, category_id?, type?)` — 取引明細
- `get_period_summary(period, budget_id?, date?)` — 期間別の支出実績+月次予算からの按分ペース(参考値)
- `list_scheduled_transactions(budget_id?)` — 予定取引の一覧（id・次の日付・頻度・金額・支払先・カテゴリ・口座・メモ）

### 書き込み（割り当て・目標・予定取引の削除・取引と予定取引の作成・修正・削除・支払先の改名）

- `preview_assignments(month, changes, budget_id?)` — 指定月の割り当て変更をプレビューする。今の額 → 新しい額、Ready to Assign の変化（見込み）を返し、確認トークンを発行する。**書き込まない**
- `preview_targets(changes, budget_id?)` — カテゴリの目標変更をプレビューし、確認トークンを発行する。**書き込まない**。目標額 0 は目標の解除（クレジットカード支払いの完済目標を除く）で、プレビューに `effect: 目標を解除する` と出る。0 と周期・期日などの同時指定はエラー
- `apply_budget_changes(confirmation_token)` — トークンの変更を書き込み、読み直して照合する（1件ごとの結果は `changes` の `status`）
- `preview_delete_scheduled_transaction(scheduled_transaction_id, budget_id?)` — 予定取引1件の削除をプレビューする。消す対象の全項目と確認トークンを返す。**消さない**
- `apply_delete_scheduled_transaction(confirmation_token)` — プレビューした予定取引を削除し、1件を読み直して消えた（404 か、`id` が一致して `deleted: true`）と確かめられたときだけ `applied: true` を返す。それ以外は `applied: false`・`status: unconfirmed`（`unconfirmed_reason` が `still_present` か `reread_failed`）で、**再送せず** YNAB の画面か読み直しで確かめる。**元に戻せない**。割り当て・目標用のトークンでは使えない（逆も同じ）
- `preview_create_transaction(account, date, direction, amount, payee_name, category?, memo?, flag_color?, cleared?, approved?, budget_id?)` — 普通の取引（今日以前）の作成をプレビューする。解決済みの内容と確認トークンを返す。**書き込まない**
- `apply_create_transaction(confirmation_token)` — 取引を作成し、読み直して頼んだとおりか照合する
- `preview_create_scheduled_transaction(account, date, frequency, direction, amount, payee_name, category?, memo?, flag_color?, budget_id?)` — 予定取引（今日より後〜5年先。1回きり・繰り返し）の作成をプレビューする。**書き込まない**
- `apply_create_scheduled_transaction(confirmation_token)` — 予定取引を作成し、読み直して照合する
- `preview_update_transaction(transaction_id, date?, direction?, amount?, account?, category?, payee?, memo?, flag_color?, clear_flag?, cleared?, approved?, budget_id?)` — 1件の取引の修正。項目ごとに「変える前→変えた後」を返す。指定しない項目は変えない
- `apply_update_transaction(confirmation_token)` — 修正を書き、読み直して照合する
- `preview_update_scheduled_transaction(scheduled_transaction_id, date?, frequency?, direction?, amount?, account?, category?, payee?, memo?, flag_color?, clear_flag?, budget_id?)` / `apply_update_scheduled_transaction(confirmation_token)` — 予定取引の修正（同上）
- `preview_delete_transaction(transaction_id, budget_id?)` / `apply_delete_transaction(confirmation_token)` — 取引1件の削除。プレビューで全項目を見せ、適用後に読み直して消えたことを確かめる。**元に戻せない**
- `preview_rename_payee(payee, new_name, budget_id?)` / `apply_rename_payee(confirmation_token)` — 支払先の名前変更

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
- **作成後の確認**: 作成後にキャッシュを使わず読み直して照合し、下の「適用の結果の読み方」の項目と `created_id` を返す。**自動では再送しない**（二重入力の防止）ので、`applied: false` のときは `list_transactions` / `list_scheduled_transactions` で実際の状態を確かめるまで送り直さない
- **対象外**: 振替（`transfer_account`）と分割（`subtransactions`）はプレビューでエラーになる。作成済みの取引・予定取引の修正は別の Tool（下の「修正・削除・改名の使い方」）

### 修正・削除・改名の使い方

- **指定した項目だけ変える**: 指定しない項目は今のまま（送信は今の値で埋めた全項目なので、他の項目は壊れない）。指定した値が今と同じ項目は変更に数えず、全部同じならエラー。金額を変えるときは `amount`（円・常に正）と `direction` を両方指定する。`memo` は空文字でメモを消し、旗は `flag_color` で付け替え・`clear_flag=true` で外す
- **口座・カテゴリ・支払先**: ID でも名前でも指定できる。名前が複数に当たるときはエラーで候補を返して止まる。支払先が既存に無い名前なら新しい支払先として作られる（プレビューの `warnings` に出る）
- **日付**: 取引は今日以前（未来はエラー）。予定取引は今日より後〜5年先。次の日付が今日以前の予定取引は、`date` を指定しないと更新できない
- **対象外**: 振替・分割の取引・予定取引の修正はプレビューでエラー（取引の削除は警告つきで可）。照合済み（reconciled）の取引の `cleared` は変えられない
- **適用の確認**: 直前にキャッシュを使わず読み直し、対象・変更後に使う口座/カテゴリ/支払先がプレビュー時から変わっていたら何も書かずに止める。書いた後に読み直して頼んだとおりか（変えない項目も含めて）照合し、下の「適用の結果の読み方」の項目を返す。自動で再送しない
- **支払先の改名**: 振替の支払先（`Transfer : ...`）は不可。新しい名前が別の支払先と同じ（大文字小文字は区別されない）・YNAB 予約の名前で始まる場合はエラー

### 適用の結果の読み方

`apply_*`（予定取引の削除を含む）は、読み直して頼んだとおりと確かめられたときだけ `applied: true`・`status: confirmed` を返す。それ以外は `applied: false` で、例外にせず次の `status` を返す（予定取引の削除は上の説明のとおり）。

- `mismatch` — 読み直すと頼んだ内容と違う。何が違うかは `discrepancies`
- `unconfirmed` — 反映されたかどうか確かめられない（読み直せない・読み直しの中身が対象を示さない・対象のカテゴリや照合に要る欄が無い・予定取引で `date_first` だけが指定日）。理由は `send_error` / `reread_error`
- `send_failed` — YNAB が要求を断った（400 など）。反映されていない
- `not_sent` — `apply_budget_changes` で、前の失敗のため送っていない

`apply_budget_changes` は `changes` の1件ごとにこの `status` を持つ。

- 取引の作成・修正では、支払先名の大文字・小文字だけの違いは反映済み（YNAB が既存の支払先を使う）。付いた名前は `applied_payee_name`
- 予定取引の修正は、次回日（`date_next`）が指定日（指定しなければプレビューのときの値）のときだけ反映済み
- 取引を確かめるときは、`list_transactions` に `since_date`（警告に出る日付）を指定する。省くと直近1年分しか出ない
- 途中で取り消した場合は結果が返らず `result` の行も無い。変更記録の `before_send` の行があるものが送ったもの（結果は未確認）、`planned_category_ids` にあって行が無いものが送っていないもの
どの場合も自動で再送しない。**YNAB の画面か読み直しで状態を確かめるまで、送り直さない。**

## 書き込み

方針: 当初は Read-only だったが、**毎月の割り当てを家計アシスタントと相談しながら埋めたい**という理由ができたので、割り当てと目標に限って書き込みを入れた（理由とガードレールの詳細は `docs/requirements.ja.md` 4.4）。のちに、解約したサブスクの予定取引が残って取引が自動で入るのを防ぐため、**予定取引の削除だけ**を同じガードレールで許可した（2026-12-03、`docs/requirements.ja.md` 4.5）。さらに、定期支払いや現金払いの入力を任せるため、**取引・予定取引の作成**（1件ずつ、振替・分割なし）を許可した（2026-12-04、4.6）。

ガードレール:

1. **有効にしたときだけ動く**。`YNAB_ALLOW_WRITE=1` が無いと、プレビューを含む書き込みToolはエラーを返す
2. **プレビュー → 適用の2段階**。適用には、プレビューで発行した確認トークン（1回限り・10分で失効）が要る
3. **古いプレビューで上書きしない**。（取引・予定取引の修正・取引の削除・支払先の改名は、対象の全項目が1つでも変わっていたら何も書かずに止める）プレビュー後に対象カテゴリの額・目標、またはその月の Ready to Assign が変わっていたら、何も書かずに止める（予定取引の削除は、対象の全項目が1つでも変わっていたら消さずに止める）
4. **適用後に読み直して照合し**、頼んだとおりと確かめられたときだけ適用済みと返す（上の「適用の結果の読み方」）
5. **記録を残す**。送る直前（`stage: before_send`）と読み直し後（`stage: result`）の2行を `~/.local/state/ynab-mcp/changes.jsonl`（`YNAB_MCP_WRITE_LOG` で変更可）に追記し、試行ごとの `attempt_id` で対にする（`apply_budget_changes` は全カテゴリが同じ `attempt_id` で、`category_id` で対にする）。`result` の行が無ければ未確認。送る前の行が書けなければ送らない。予定取引の削除は消す前の全項目、修正・取引の削除は変更前の全項目が残り、`response_deleted` は応答の `deleted` が真偽値のときだけ入る（予定取引の削除では、そうでなければ `response_note` に残る）。リポジトリの外なので、家計の実データがコミットされることはない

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
