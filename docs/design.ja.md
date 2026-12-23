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
│   ├── tools.py           # 読み取りToolの実装（client + aggregations を束ねる）
│   ├── writes.py          # 書き込みの計画・照合・確認トークン・記録（HTTPなしの部品）
│   ├── apply_flow.py      # 適用の共通部品（送る前の記録・1回だけ送信・読み直し・結果の記録）
│   ├── write_tools.py     # 書き込みTool（preview_* / apply_budget_changes / 予定取引の削除）
│   ├── create_plans.py    # 取引・予定取引の作成の純粋な部品（口座・カテゴリの解決、検証、読み直しの照合）
│   ├── create_tools.py    # 取引・予定取引の作成Tool（preview_create_* / apply_create_*）
│   ├── edit_plans.py      # 取引・予定取引の修正・取引の削除・支払先の改名の純粋な部品（前→後の差分、送信本体、控え、照合）
│   ├── edit_tools.py      # 修正・削除・改名Tool（preview_update_* / preview_delete_transaction / preview_rename_payee と各 apply_*）
│   └── prompts.py         # daily/weekly/monthly の定型Prompt定義
└── tests/
    ├── test_aggregations.py   # 集計・ペース計算のユニットテスト（モックデータ）
    ├── test_tools.py          # Tool出力の組み立てのテスト（偽のクライアント）
    ├── test_writes.py         # 書き込みの計画・照合・トークンの純粋なテスト
    ├── test_write_tools.py    # 書き込みToolのテスト（httpx.MockTransport で YNAB を偽装）
    ├── test_create_tools.py   # 作成Toolのテスト（同上。読み直しの食い違い・未確認の戻り値と記録も確かめる）
    └── test_edit_tools.py     # 修正・削除・改名Toolのテスト（同上。前→後・変えない項目・消えなかった場合も確かめる）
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
- 注: YNAB API は `since_date` と `until_date` の両方を持つが、このサーバーは `until_date` を API に渡さず、上限日でのフィルタは **サーバー側で実施**する。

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

### 4.6 書き込み Tool（割り当て・目標）

要件は `requirements.ja.md` の 4.4。方針を変えた理由もそこに書いた。

#### 流れ

```
preview_assignments / preview_targets ──▶ 確認トークン ──(ユーザーが同意)──▶ apply_budget_changes
   GET(キャッシュを使わない)                  (プロセス内・1回限り・10分)       GET で照合 → 記録 → PATCH → GET で読み直し → 記録
```

- **書き込みの有効化**: `YNAB_ALLOW_WRITE=1` のときだけ動く（`"1"` 以外は無効）。Tool の入口（プレビュー・適用の両方）と、`client.py` の `_patch` の2箇所で確かめる。後者は Tool を経由しない呼び出しへの保険。
- **使う API**:
  - 割り当て: `PATCH /budgets/{budget_id}/months/{month}/categories/{category_id}`、本文 `{"category": {"budgeted": <milliunits>}}`。API が受け付けるのは `budgeted` だけ。
  - 目標: `PATCH /budgets/{budget_id}/categories/{category_id}`、本文 `{"category": {goal_target, goal_target_date, goal_needs_whole_amount, goal_frequency}}`（指定した項目だけ送る）。`goal_target: null` で目標を外す。
  - 公式の OpenAPI 仕様（v1.92.0 時点）はパスを `/plans/{plan_id}/...` と書いているが、既存の読み取りと同じく旧パス `/budgets/...` を使う（2026-12-01 に実データの GET で動くことを確認）。
- **API でできないこと**（目標）: 目標の種類のうち `TB`（目標残高）・`TBD`（日付までに目標残高）・`MF`（毎月の積立）・`DEBT` は直接選べない。`goal_frequency` を指定すると周期つきの `NEED` 目標に置き換わり、指定しなければ既存の目標の種類のまま額・日付だけが変わる（目標が無いカテゴリに `goal_target` だけ送ると月次の `NEED` が作られる。Credit Card Payment カテゴリでは `MF`、ローン口座のカテゴリでは `DEBT`）。`goal_day`（曜日・日）や「Snooze」も設定できない。Credit Card Payment カテゴリとローン口座のカテゴリには `goal_frequency` / `goal_needs_whole_amount` が使えない。これらは YNAB 側の制約で、Tool は API のエラー（400）をそのまま日本語で返す。

#### `preview_assignments`

- 入力: `month`、`changes: [{category_id, budgeted | budgeted_milliunits | delta | delta_milliunits}]`（金額はどれか1つ）、`budget_id?`
  - `budgeted` は設定後の額、`delta` は今の額からの増減。増減を受けるのは、移動額の足し引きを LLM にさせないため（要件 5.2）。
- 出力: `{confirmation_token, expires_in_seconds, kind, budget_id, month, changes: [{category_id, category_name, category_group_name, before, after, difference}], ready_to_assign: {before, after, difference}, warnings, note}`。金額はすべて `*_milliunits` と換算値の両方。
- Ready to Assign の新しい値は `今の Ready to Assign − Σ(新しい額 − 今の額)` で出す見込み値。`warnings` には割り当てがマイナスになるカテゴリを載せる（YNAB は許すが、意図しないことが多い）。
- 同じカテゴリの重複・存在しない/削除済みのカテゴリ・金額の指定が0個か2個以上はエラー。

#### `preview_targets`

- 入力: `changes: [{category_id, goal_target | goal_target_milliunits, goal_target_date?, goal_needs_whole_amount?, goal_frequency?, clear_target?}]`、`budget_id?`
- 出力: `{confirmation_token, ..., changes: [{category_id, category_name, category_group_name, before: {goal_type, goal_target, goal_target_date, goal_needs_whole_amount, goal_cadence, goal_cadence_frequency, goal_day}, requested: {送る項目}}]}`
- API の制約のうち手元で分かるもの（負の目標額、`goal_frequency` に `goal_target` が無い、`yearly` に日付が無い、`weekly` に日付がある、`clear_target` と他の項目の同時指定、解除になる目標額 0 と他の目標の設定の同時指定）は、プレビューの時点で弾く。解除になる 0 だけの指定は、出力の `changes` に `effect: "目標を解除する"` を付ける（判定は `writes.zero_removes`。クレジットカード支払いの `TBD` への 0 と、同カテゴリへの期日つきの 0 は目標額として扱う）。

#### `apply_budget_changes`

1. トークンを取り出す（取り出した時点で使用済み。照合で止まった場合も再利用できない）。
2. 記録ファイルに追記できることを確かめる（記録できないなら書かない）。
3. キャッシュを使わずに読み直し、プレビュー時の控えと照合する。控えは、割り当てなら対象カテゴリの `budgeted` とその月の `to_be_budgeted`、目標なら対象カテゴリの `goal_*` 7項目。1つでも違えば、何も書かずに「変わった項目」を添えてエラーを返す。
4. 1件ずつ「`before_send` の行を書く → PATCH」を行う。失敗したら残りは送らない（YNAB API に複数カテゴリをまとめて書くトランザクションは無い）。1件目の行が書けなければ例外で止め、2件目以降で書けなければ例外にせず残りを `not_sent` にする。
5. キャッシュを使わずに1回読み直し、1件ごとに照合して `result` の行を書く（詳しくは 4.9）。割り当ては `budgeted`（月の応答は `month` の一致と `to_be_budgeted` も見る）、目標は送った項目。`goal_frequency` は読み直しでは `goal_type: NEED` と `goal_cadence`（月 1・週 2・年 13）、`goal_cadence_frequency: 1` で照合し、目標の解除（`goal_target` に `null` か 0 を送る。クレジットカード支払いの `TBD` への 0 は除く。カテゴリはグループ名 `Credit Card Payments` で見分ける）は `goal_type` が `null` で `goal_target` が `null` か 0 なら一致とする（`goal_*` の返り方は実機未確認。違う形で返る場合は `mismatch` になる）。

- Ready to Assign の変化を照合に含めるのは、別の割り当てや収入の取引で変わっていると、プレビューで見せた「Ready to Assign がどうなるか」が嘘になるため。収入が入っただけでも止まるが、プレビューし直せば済む。

#### 確認トークン

- `secrets.token_urlsafe(16)`。プロセス内の辞書（`server.py` の `AppContext.pending`）にだけ持ち、永続化しない。サーバーを再起動すると失効する。
- トークンの発行は「ユーザーが同意した」ことの証明にはならない。同意を取るのはクライアント側 LLM の役目で、Tool の説明文と出力の `note` で「ユーザーに見せて同意を得てから適用する」と指示する。この仕組みが防ぐのは、**プレビューを経ない書き込み**と**古いプレビューでの上書き**。

#### 記録ファイル

- 既定 `~/.local/state/ynab-mcp/changes.jsonl`（`YNAB_MCP_WRITE_LOG` で変更可）。リポジトリの外に置く（家計の実データを誤ってコミットしないため）。
- JSON Lines。1回の送信につき `stage: before_send` と `stage: result` の2行（4.9）。共通の項目は `applied_at`（ローカル時刻・タイムゾーンつき）, `attempt_id`, `stage`, `status`, `kind`, `budget_id`。割り当て・目標はさらに `month`（目標は `null`）, `category_id`, `category_name`, `planned_category_ids`。割り当ては `before_milliunits` / `after_milliunits`、目標は `before`（`goal_*` 7項目）/ `after`（送った項目）。1回の `apply_budget_changes` の行は同じ `attempt_id` で、`category_id` で対にする。送らなかったカテゴリは `status: not_sent` の `result` の行だけが残る。
- 追記のみ。ローテーションはしない（個人利用で1行は数百バイト）。

### 4.7 予定取引の削除 Tool

要件は `requirements.ja.md` の 4.5（2026-12-03 のオーナー決定）。割り当て・目標と同じ確認トークンの保管庫（`PendingStore`）を使うが、種類（`kind="scheduled_delete"`）で分ける。

- `list_scheduled_transactions(budget_id?)`（読み取り）: `GET /budgets/{budget_id}/scheduled_transactions`。削除済みは除く。出力は `[{id, date_first, date_next, frequency, account_name, payee_name, category_name, amount, amount_milliunits, memo, is_split}]`。金額の符号は YNAB の生のまま（支出はマイナス）。
- `preview_delete_scheduled_transaction(scheduled_transaction_id, budget_id?)`: キャッシュを使わず一覧を読み、対象の全項目（`SCHEDULED_FIELDS` と分割）を控えて確認トークンを発行する。出力は `{confirmation_token, expires_in_seconds, kind, budget_id, scheduled_transaction, irreversible: true, note}`。対象が無い・削除済みならエラー。
- `apply_delete_scheduled_transaction(confirmation_token)`:
  1. トークンを取り出す。種類が `scheduled_delete` 以外なら、**トークンを消費せずに**断る（`apply_budget_changes` も同様に `scheduled_delete` を断る）。
  2. 記録ファイルに追記できることを確かめる。
  3. キャッシュを使わずに一覧を読み直し、プレビュー時の控え（全項目）と照合する。1項目でも違う・すでに消えているなら何も消さずに止める。
  4. 消す対象の全項目を `stage: "before_send"`・`status: "unconfirmed"` で変更記録に追記する（`kind: "scheduled_transaction_delete"`、`target_id`、試行ごとの `attempt_id`、`scheduled_transaction` に全項目と分割）。書けなければ送らない。
  5. `DELETE /budgets/{budget_id}/scheduled_transactions/{id}`。送るのは1回だけ。応答の `deleted` は真偽値のときだけ `response_deleted` に入れる（消えた証拠にしない）。それ以外（応答が辞書でない場合を含む）は `response_deleted` を `null` にして `response_note` に固定の文を入れ、外から来た値は持ち回らない。戻り値に入れる対象の表示は、送る前に作る。送信の例外（時間切れなど結果不明を含む）は `send_error` に入れて 6 へ進む。
  6. 1件取得（`GET .../scheduled_transactions/{id}`、キャッシュなし）で読み直す。404 か、`id` が対象と一致し `deleted` が真偽値の `true` の応答だけが `status: "confirmed"`（`applied: true`、対象は `deleted`）。それ以外は `applied: false`・`status: "unconfirmed"`（対象は `target`、`warning` で再送しないことを伝える）で、`unconfirmed_reason` は `still_present` か `reread_failed`（通信エラー・時間切れ・429・5xx・読めない応答。200 で中身が `null`・辞書でない・`id` が違うか無い・`deleted` が真偽値でない場合を含む）。
  7. 結果を `stage: "result"` の行（`status`、`unconfirmed_reason`、`response_deleted`、`response_note`、`send_error`、`reread_error` と、4 と同じ `attempt_id`）として追記する。どんな例外で失敗しても結果は返し、`log_error` に載せる。記録と戻り値の、UTF-8 にできない文字（対になっていないサロゲート）は `\udXXX` の表記に置き換える。以前の版の記録は `stage` も `status` も無い1行で、結果は分からない。
- 書き込みの有効化は割り当て・目標と同じく Tool の入口と `client.py` の `_delete` の2箇所で確かめる。`_delete` も成否にかかわらずキャッシュを全部捨てる。
- YNAB の API に予定取引の復元は無いため、元に戻せない。だから記録に手で作り直せるだけの項目を残す。

### 4.8 取引・予定取引の修正、取引の削除、支払先の改名 Tool

要件は `requirements.ja.md` の 4.7（2026-12-04 のオーナー決定）。確認トークンの保管庫（`PendingStore`）は共通で、種類は `transaction_update` / `scheduled_update` / `transaction_delete` / `payee_rename`。

- **API**: `PUT /transactions/{id}`・`PUT /scheduled_transactions/{id}`（どちらも部分更新ではなく置き換え）、`DELETE /transactions/{id}`、`GET /payees`、`PATCH /payees/{id}`。`client.py` に `_put` と、404 を `YnabNotFoundError` にする変換、`find_transaction` / `find_scheduled_transaction`（キャッシュなし・404 なら `None`）を足した。
- **読み取り**: `list_payees(budget_id?, name?)`。出力は `[{id, name, hidden, is_transfer}]`。`name` は NFKC・大文字小文字を無視した部分一致。
- **preview**（`edit_plans.plan_*`）: 対象と、口座・カテゴリ・支払先の一覧をキャッシュなしで読み、指定した項目だけを解決して「前→後」（`changes`）を作る。送信本体は今の値で埋めた全項目（置き換えで他の項目が消えないように）。出力は `{confirmation_token, expires_in_seconds, kind, budget_id, target_id, changes, before, after, warnings, note}`。金額の `changes` は milliunits と通貨と direction の両方。
- **控え（snapshot）**: 対象の全項目（`transaction_state` / `scheduled_state`、分割を含む）と、変更後に使う口座・カテゴリ・支払先の名前（口座は閉鎖の有無も）。支払先の改名は、対象の状態と「新しい名前を使っている別の支払先の id」。
- **apply**: ①トークンを種類つきで取り出す（違う種類は消費せず断る）②記録先へ追記できることを確かめる ③キャッシュなしで読み直して控えと照合（1項目でも違えば何も書かず中止）④`before_send` の行を書いて、PUT/DELETE/PATCH を1回だけ送る ⑤キャッシュなしで読み直し、期待値（変えない項目は前の値）と照合 ⑥`result` の行を書き、結果を返す（4.9）。取引の削除は、読み直しが 404、または `id` が一致して `deleted` が真偽値の `true` なら `confirmed`、`false` なら `mismatch`。
- **予定取引の date**: API 仕様は `date_first` を初回日、`date_next` を次回日と定義するが、PUT の `date` がどちらに反映されるかは書いていない（実機未確認）。日付を指定した修正は `date_next` の一致だけを `confirmed` とし、`date_first` だけが一致して他に違いが無ければ `unconfirmed`。結果と記録に読み直した `date_first` / `date_next` を入れる。`date` を指定しないときは今の `date_next` を送り、読み直しでも同じであることを照合する。次の日付が今日以前なら、YNAB が受け付けないので `date` の指定を求めてエラーにする。
- **振替・分割**: 修正は対象外。取引の削除は警告（振替は相手側も消える）つきで可。
- **書き込みの有効化**は Tool の入口と `client.py` の `_put` / `_delete` / `_patch` の2箇所。どれも成否にかかわらずキャッシュを全部捨てる。

### 4.9 適用の共通の流れ（`apply_flow.py`）

要件は `requirements.ja.md` の 4.8。予定取引の削除（4.7）は先に同じ考え方で実装済みで、流れはそのまま（共有するのは文字の置き換え `utf8_safe` だけ）。

1. `before_send` の行（`status: unconfirmed`、`attempt_id`）を書く。書けなければ例外になり、送らない。
2. 送る。1回だけ。例外は捕まえて `send_error` にする。`YnabApiError.rejected`（400・401・403・404・409・422・429）なら `send_failed` として読み直さない。それ以外の失敗は反映されたかもしれないので読み直す。
3. 読み直す。中身の `id` が対象と一致しないもの（`null`・別の id・id 無し）は確かめた扱いにしない。どんな例外も `unconfirmed` にして `reread_error` に入れる。対象のカテゴリが無い、照合に要る欄が無い（`require_fields`）、金額が int64 の整数でない（`require_amount`）も同じ（欄があって `null` なら値として照合する）。支払先名は、取引の作成・修正だけ大文字・小文字を無視する（`same_payee_name`）。取引の作成・修正・削除の `warning` には `since_date` を入れる（`since_date_hint`）。作成は、応答に作成された id が無ければ読み直せないので `unconfirmed`。
4. `result` の行（`status`、`discrepancies`、`send_error`、`reread_error`、`actual`）を書く。書けなくても結果を返し、`log_error` に載せる。

取り消しやプロセスの停止（`Exception` でない中断）では結果を返せず、`result` の行も残らない。`before_send` の行があるカテゴリは送った（結果は未確認）、`planned_category_ids` にあって行が無いカテゴリは送っていない。

戻り値の共通の項目: `applied` = `confirmed` =（`status == "confirmed"`）、`status`、`discrepancies`、`attempt_id`、`send_error`、`reread_error`、confirmed でなければ `warning`。`apply_budget_changes` は `changes` の1件ごとにも `applied` / `status` / `discrepancies` / `send_error` / `reread_error` を持ち、全体の `status` は `unconfirmed` → `mismatch` → `send_failed` → `not_sent` → `confirmed` の順で最初に当てはまるもの。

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
- 書き込みのプレビュー・照合・読み直しはキャッシュを読まない（`fresh=True`。結果はキャッシュに入れる）。古い値を「今の額」として見せないため。
- PATCH の後は、成否にかかわらずキャッシュを全部捨てる。読み取り Tool が書き込み前の値を返さないため。

## 7. エラーハンドリング（`client.py`）

| API応答 | 変換後メッセージ（人間向け） |
|---|---|
| 401 | 「YNAB APIトークンが無効か期限切れです。`YNAB_API_TOKEN` を確認してください。」 |
| 429 | 「YNAB APIのレート制限（200/時）に達しました。しばらく時間を置く必要があります。」（書き込みの再試行を勧める文にしない。適用の `warning` にも入るため） |
| 400 | 「YNAB APIが変更を受け付けませんでした: <APIの detail>」（書き込みの検証エラー） |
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

### 書き込みの設定

| 環境変数 | 用途 | 既定値 |
|---|---|---|
| `YNAB_ALLOW_WRITE` | `1` のときだけ書き込み Tool が動く | 未設定（無効） |
| `YNAB_MCP_WRITE_LOG` | 書き込みの記録ファイル | `~/.local/state/ynab-mcp/changes.jsonl` |

- 環境変数は MCP サーバーの起動時に引き継がれるので、変えたらクライアント側で MCP サーバーを再接続（再起動）する。

### Claude Desktop

- 設定ファイルの `mcpServers` に同様のエントリを追加（実値はシェル環境変数から）。
- 実値の `YNAB_API_TOKEN` は各自 `~/.zshrc` 等で `export` する。

## 9. テスト方針

- `tests/test_aggregations.py` で、期間レンジ決定・実績集計・按分ペース計算・`month` の正規化を **モックデータ**で検証する。
- `tests/test_tools.py` で、Tool の出力の組み立て（絞り込み・グループ構造・後方互換）を **偽のクライアント**で検証する。
- `tests/test_writes.py` で、書き込みの計画づくり（金額の指定・重複・存在しないカテゴリ・目標の組み合わせ）、照合、確認トークンの失効と使い切りを検証する。
- `tests/test_write_tools.py` で、`httpx.MockTransport` に偽の YNAB を立て、`YnabClient` ごと通して検証する: プレビューは書かない／適用して読み直す／記録が残る／値や Ready to Assign が変わっていたら書かない／トークンの再利用不可／途中失敗の報告／書き込み無効時はプレビュー・適用・クライアント直呼びのどれもエラー。
- `tests/test_edit_tools.py` で、同じく `httpx.MockTransport` の偽 YNAB に対し、プレビューが書かない／前→後の差分／指定しない項目が保たれる／振替・分割・未来日付・名前の曖昧さ・予約名の拒否／トークンの1回限り・期限・種類の取り違え（消費しない）／読み直しの食い違い・読めない・消えなかった場合の戻り値と変更記録／送信失敗は再送しない、を検証する。
- `tests/test_apply_outcomes.py` で、予定取引の削除を除くすべての適用を同じ壊し方にかける: 送信の時間切れ・5xx・読めない応答・断り、直後の中断、読み直しの失敗・`null`・別の id・id 無し、記録の失敗、複数カテゴリの途中失敗。
- 実際の YNAB への書き込みは自動テストでは行わない。MCP登録は手動確認。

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
| Write機能（当初） | 誤操作ガードレール設計がスコープを超える → 対象外。**のちに割り当てと目標に限って導入**（理由は要件 4.4） |
| 書き込みを1段で行う（確認なし） | LLM が相談の途中で書いてしまう・古い値に上書きする → プレビューと適用の2段階 |
| 確認トークンにプレビュー内容のハッシュを使う（状態を持たない） | 期限・使い切りを表せない → プロセス内の保管庫 |
| 書き込みの記録をリポジトリ内に置く | 家計の実データを誤ってコミットしうる → `~/.local/state/` |
| 取引の作成・編集・削除（当初） | 当初の目的（月の割り当てを一緒に埋める）に要らない → 対象外。**のちに作成（要件 4.6）と、修正・削除・支払先の改名（要件 4.7）を導入** |
| 修正を差分だけ送る（部分更新） | YNAB の PUT は置き換えで、送らない項目が消えうる → 今の値で埋めた全項目を送り、変えない項目は読み直しで保たれていることまで照合 |
| 予定取引の削除を `apply_budget_changes` に混ぜる | 割り当てのトークンで削除できてしまう・逆も起きる → 別 Tool・別の種類のトークン |
| CI・カバレッジ整備 | 個人用小規模ツールにオーバースペック → ロジックのみユニットテスト |
| bilingual単一ファイル | 役割分担（ja=正 / en=LLM入力）を明確化 → 言語別ファイル |

> この設計プロジェクトの汎用的な判断軸は、Obsidian vault の [[個人用Read-only MCPサーバーの設計プレイブック]] に抽象化して切り出してある。
