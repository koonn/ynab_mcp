# TODO

## 現在のフェーズ: ドキュメント作成

- [x] Full Disk Access付与後、`~/Documents/konnote/` へのアクセス再確認
- [x] Obsidian vaultの構造・命名規則・フロントマター慣習の確認
- [x] 汎用設計プレイブックノートをvault `Cards/` に作成
- [x] `開発 MOC` の「## 設計」セクションにプレイブックへのリンク追加
- [x] `docs/requirements.ja.md`（正）作成
- [x] `docs/requirements.en.md`（LLM入力用）作成
- [x] `docs/design.ja.md`（正）作成
- [x] `docs/design.en.md`（LLM入力用）作成

## レビュー

- ドキュメントフェーズ完了。プレイブックノート（vault）+ 要件/設計の日英4ファイル（`docs/`）を作成。
- vaultは obsidian-git により自動コミットされる。`ynab_mcp` リポジトリ側のコミットはユーザー判断待ち。
- 実装フェーズは次回以降。着手可否をユーザーに確認する。

## 次フェーズ: 実装（今回は保留、ドキュメント完成後に着手判断）

- [ ] `uv init` によるプロジェクト雛形作成（pyproject.toml + ruff + pytest）
- [ ] MVP Tool実装: `list_budgets` / `get_categories` / `list_transactions` / `get_period_summary`
- [ ] 集計・ペース計算ロジックのユニットテスト（モックデータ）
