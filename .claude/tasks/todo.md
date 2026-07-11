# TODO

## フェーズ1: ドキュメント作成（完了）

- [x] Full Disk Access付与後、`~/Documents/konnote/` へのアクセス再確認
- [x] Obsidian vaultの構造・命名規則・フロントマター慣習の確認
- [x] 汎用設計プレイブックノートをvault `Cards/` に作成
- [x] `開発 MOC` の「## 設計」セクションにプレイブックへのリンク追加
- [x] `docs/requirements.ja.md`（正）作成
- [x] `docs/requirements.en.md`（LLM入力用）作成
- [x] `docs/design.ja.md`（正）作成
- [x] `docs/design.en.md`（LLM入力用）作成

## フェーズ2: 実装（完了）

計画ファイル: `/Users/takahirokonno/.claude/plans/validated-squishing-waffle.md`

- [x] `uv init --package` でプロジェクト雛形作成、依存追加（mcp==1.28.1, httpx, pytest, ruff）
- [x] `.gitignore` 作成
- [x] `cache.py`（TTLキャッシュ）実装
- [x] `aggregations.py`（純粋関数群）実装
- [x] `tests/test_aggregations.py` 実装・pytest通過確認（32件全通過）
- [x] `config.py`（環境変数読み込み）実装
- [x] `client.py`（YNAB APIクライアント）実装
- [x] `server.py`（FastMCP + lifespan）実装
- [x] `tools.py`（4 MVP Tool）実装
- [x] `prompts.py`（daily/weekly/monthly）実装
- [x] `README.md` 作成
- [x] ルート `CLAUDE.md` 更新
- [x] `.mcp.json` 作成
- [x] 最終通し確認（ruff check / ruff format --check / pytest / importスモークテスト / 無効トークンでの401変換確認）すべて通過

## レビュー

- 実装完了。トークンなしで検証できる範囲（lint/フォーマット/32件のユニットテスト/importスモークテスト/Tool・Prompt登録確認/無効トークンでの401→人間向けメッセージ変換）はすべて確認済み。
- コミットはまだ行っていない（ユーザー判断待ち）。
- `.mcp.json`をリポジトリに追加済み（トークン実値は含まず`${YNAB_API_TOKEN}`展開のみ）。Claude Code再起動後に`/mcp`でサーバー認識を確認できる（トークン未設定でも接続自体は確認可能）。

## 次フェーズ（保留、実トークン入手後）

- [ ] 実トークンをシェル環境変数`YNAB_API_TOKEN`にexport
- [ ] Claude Codeで`/mcp`から再接続確認
- [ ] 実データでの疎通確認: list_budgets → get_categories → list_transactions → get_period_summary
- [ ] 必要ならClaude Desktop側にも登録（`README.md`のセットアップ手順を参照）
