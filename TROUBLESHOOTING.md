# トラブルシューティング・リカバリ手順書

移行・差分転送・保守作業で発生しやすい事象と、リポジトリ内のリカバリ／診断スクリプトの使い分けをまとめた手順書です。

> **基本原則**: ほとんどのスクリプトはデフォルトで **DRY-RUN（確認のみ）** で動作します。必ず DRY-RUN の出力内容を確認してから `--apply` を付けて実行してください。また、本番操作前は `registry.json` / `checkpoint.json` / `pre_snapshot.json` のバックアップ（`cleanup_*` 系は `.bak_<タイムスタンプ>` を自動作成）を確認してください。

---

## 1. 症状別クイック早見表

| 症状・やりたいこと | 使うツール |
| --- | --- |
| `--via-api` 差分転送で新規作成したページ／DB（特に最上位配置・重複作成等）を取り消してやり直したい | [cleanup_via_api_registry.py](scripts/cleanup_via_api_registry.py) |
| ZIP 差分転送で新規作成したページ／DB を取り消してやり直したい | [cleanup_zip_delta_registry.py](scripts/cleanup_zip_delta_registry.py) |
| 特定のサブツリー（ページまたはDB）を Confluence ごと削除して再移行し、旧ID→新IDの参照も張り替えたい | `project.py redo-subtree` |
| Confluence 上のページ／DB 配下のサブツリーだけを深さ優先（子→親）で一括削除したい | [delete_confluence_subtree.py](scripts/delete_confluence_subtree.py) |
| 移行済みサブツリー内の取り残しページ・DB行ページ漏れ・プロパティ漏れを検出／復旧したい | [recover_subtree_gaps.py](scripts/recover_subtree_gaps.py) |
| 別スペース宛リンクの `ri:space-key` 欠落を修復したい | [repair_cross_space_links.py](scripts/repair_cross_space_links.py) |
| 旧バージョンで移行した Linked DB ビューのソースDBズレを検出／差し替えたい | [repair_linked_db_view_sources.py](scripts/repair_linked_db_view_sources.py) |
| 分割ZIPエクスポートに取り込み漏れや親のないフォルダがないか検査したい | [verify_split_zip_coverage.py](scripts/verify_split_zip_coverage.py) |
| `db_triage.csv` の `migration_mode`（例: `static_table`）を条件指定で一括変更したい | [triage_set.py](scripts/triage_set.py) |
| 後回しにした Notion 移行済みマーク付与を実行／停止／再開／並行数変更したい | `project.py mark-notion` |
| `auto-split` ジョブの完了を待ってから次グループを起動したい | [wait_split_jobs.py](scripts/wait_split_jobs.py) |
| CSV/DB の規模（行数・列数・セル数・バイト数）を事前調査したい | [analyze_db_csvs.py](scripts/analyze_db_csvs.py) |
| Confluence API で `HTTP 410 GoneException` / `401 Unauthorized` が出る | [6. API・認証・トークン関連](#6-api認証トークン関連http-410--401--403) |

---

## 2. 差分転送のやり直し・クリーンアップ

### 2.1 `--via-api` 差分転送で新規作成した要素の取り消し

対象グループの最新 `*_via_api.log` と `run_manifest.json` から **新規作成されたノードのみ**（更新ノードは除外）を抽出し、`registry.json` / `checkpoint.json` / `pre_snapshot.json` から削除します。`--delete-confluence` を付けると Confluence 側も API v2 で削除します（`__wrapper` / `__details` 等の付随ページ→本体の順、`static_table` / `csv_only` は `page` として削除）。削除に失敗した ID はレジストリに保持されます。

```bash
# DRY-RUN（確認のみ）
.venv/bin/python scripts/cleanup_via_api_registry.py <project_id> <group_id> --env prod --phase final

# Confluence 側も含めて削除（最上位配置の DB のみ絞り込む例）
.venv/bin/python scripts/cleanup_via_api_registry.py <project_id> <group_id> \
  --env prod --phase final --types db --only-top-level --delete-confluence --apply

# 特定 Notion ID のみ削除 / ログを明示指定
.venv/bin/python scripts/cleanup_via_api_registry.py <project_id> <group_id> \
  --env prod --phase final --only-id <notion_id> --log-path <path_to_via_api.log> --apply
```

主なオプション: `--base-dir` / `--env {test,prod}` / `--phase {pre,final,all}` / `--log-path` / `--manifest-path` / `--types all|db|page` / `--only-top-level` / `--only-id`（複数指定可） / `--delete-confluence` / `--no-checkpoint` / `--no-snapshot` / `--apply`

> **注意**: `--delete-confluence --apply` には `.env` の Classic 認証情報（`CONFLUENCE_URL` / `CONFLUENCE_USERNAME` / `CONFLUENCE_API_TOKEN`）が必要です。

---

### 2.2 ZIP 差分転送で新規作成した要素の取り消し

最新の `*_delta_report.md` と同一実行タイムスタンプの `run_manifest.json` を自動ペアリングして参照します（より新しい `--via-api` 実行があっても誤って拾いません）。

```bash
# DRY-RUN（確認のみ）
.venv/bin/python scripts/cleanup_zip_delta_registry.py <project_id> <group_id> --env prod --phase final

# Confluence 側も含めて削除
.venv/bin/python scripts/cleanup_zip_delta_registry.py <project_id> <group_id> \
  --env prod --phase final --delete-confluence --apply

# DB のみ・最上位配置のみに絞って削除
.venv/bin/python scripts/cleanup_zip_delta_registry.py <project_id> <group_id> \
  --env prod --phase final --types db --only-top-level --delete-confluence --apply
```

主なオプション: `--base-dir` / `--env {test,prod}` / `--phase {pre,final,all}` / `--report-path` / `--manifest-path` / `--types all|db|page` / `--only-top-level` / `--only-id`（複数指定可） / `--delete-confluence` / `--no-checkpoint` / `--no-snapshot` / `--apply`

---

### 2.3 ZIP 差分転送で DB 後処理が失敗したとき

`project.py run` の既存DB維持モードでは、既存DB本体は `migrate.py` 側で意図的にスキップ（再作成回避）し、完了後の後処理（`apply_zip_db_delta_without_recreate()`）で差分CSV添付・詳細ページ／子ページ集約を更新します。

後処理で例外が発生した場合（v2 フォールバック導入後は稀ですが、ネットワーク障害等）は以下が実行されます。

- 失敗した DB は `delta_report.md` の「取得・作成・更新に失敗した項目」および `run_manifest.json`（`errors_count`）に記録されます。
- 1件失敗しても後続 DB の処理と `registry.json` 保存は継続されます。
- **`pre_snapshot.json` の更新、`pre_transferred` / `finalized` へのステータス更新、Notion マーク付与はスキップされ、終了コード `1` で異常終了します。**
- 原因解消後、そのまま同じコマンドを再実行すれば失敗分の差分が再検出されます。

---

## 3. サブツリー単位の再移行・削除・漏れ復旧

### 3.1 サブツリーを再移行する（`project.py redo-subtree`）

指定したページ／DB配下を削除→レジストリ除去→再移行→スナップショット同期まで一括で行い、**旧 Confluence ID → 新 Confluence ID の参照も自動で検索・張り替え**します。`--subtree-id` には Notion ID、Confluence ページ/DB ID、または一意なタイトルを指定できます（カンマ区切り・複数指定可）。

```bash
# DRY-RUN（確認のみ）
.venv/bin/python project.py redo-subtree <project_id> <group_id> \
  --env prod --phase pre --subtree-id <notion_id_or_confluence_id>

# 実行（すでに手動削除済みなら --skip-rollback を追加）
.venv/bin/python project.py redo-subtree <project_id> <group_id> \
  --env prod --phase pre --subtree-id <notion_id_or_confluence_id> --apply
```

- 集約詳細ページ（`XXX - 詳細ページ一覧`）を誤削除して親が見つからない場合も、元の DB ID または集約ページ ID を `--subtree-id` に指定して再移行できます。
- 削除済みで Confluence 上にない場合は `--skip-rollback` を付けます。
- 既存DBの `static_table` 自動判定を使いたい場合は `--auto-static-table`（上限は `--static-table-max-rows` / `--static-table-max-cols`）を指定できます。

### 3.2 Confluence サブツリーのみを深さ優先で削除する

レジストリを触らずに Confluence 側の孤立ツリーだけを削除したい場合に使います（v2 `direct-children` 優先、子→親の帰りがけ順で削除）。

```bash
# DRY-RUN（削除順の確認）
.venv/bin/python scripts/delete_confluence_subtree.py <confluence_page_or_db_id>

# ルート自身は残して配下のみ削除する例
.venv/bin/python scripts/delete_confluence_subtree.py <confluence_page_or_db_id> --keep-root --apply
```

オプション: `--keep-root` / `--apply` / `--url` / `--user` / `--token`（未指定時は `.env` の `CONFLUENCE_URL` / `CONFLUENCE_USERNAME` / `CONFLUENCE_API_TOKEN` を参照）

### 3.3 サブツリー内の取り残し・プロパティ漏れを復旧する

```bash
# DRY-RUN（レポート出力付き）
.venv/bin/python scripts/recover_subtree_gaps.py \
  --zip-dir <zip_dir> \
  --registry projects/<project_id>/prod/registry.json \
  --subtree-id <notion_id_or_title> \
  --output-json reports/subtree_gaps.json

# 復旧実行
.venv/bin/python scripts/recover_subtree_gaps.py \
  --zip-dir <zip_dir> \
  --registry projects/<project_id>/prod/registry.json \
  --subtree-id <notion_id_or_title> \
  --apply
```

---

## 4. リンク・DB ビューの事後修復

### 4.1 別スペース宛リンクの `ri:space-key` 欠落を修復する

```bash
# DRY-RUN（全スペース横断調査）
.venv/bin/python scripts/repair_cross_space_links.py \
  --registry projects/<project_id>/prod/registry.json \
  --output-json reports/cross_space_repair.json \
  --output-md reports/cross_space_repair.md

# 1ページのみで検証適用
.venv/bin/python scripts/repair_cross_space_links.py \
  --registry projects/<project_id>/prod/registry.json \
  --page-id <confluence_page_id> --apply

# 本番適用（チェックポイントで中断・再開可能）
.venv/bin/python scripts/repair_cross_space_links.py \
  --registry projects/<project_id>/prod/registry.json \
  --source-space <SPACE_KEY> --workers 4 \
  --checkpoint reports/cross_space_repair_cp.json --apply
```

高速化したい場合は `--only-from-resolved` を付けます。

### 4.2 Linked DB ビューのソースDBズレを検出・修復する

Notion Views API の `data_source_id -> database_id` 確定処理導入前に移行済みのグループで、`native-embed:database` マクロの参照先がズレていないか確認・差し替えできます。

```bash
# DRY-RUN（Markdown レポート出力）
.venv/bin/python scripts/repair_linked_db_view_sources.py <project_id> <group_id> --env prod --phase pre

# 修正を適用
.venv/bin/python scripts/repair_linked_db_view_sources.py <project_id> <group_id> --env prod --phase pre --apply
```

オプション: `--zip`（複数指定可） / `--api-cache` / `--space-key` / `--workers`（既定: 4） / `--report` / `--apply`

---

## 5. 事前診断・トリアージ・運用補助

### 5.1 分割ZIPの取り込み漏れ・親なしフォルダ検査

```bash
.venv/bin/python scripts/verify_split_zip_coverage.py \
  --zip-dir <zip_dir> --root "<ルートページ名 or Notion ID/URL>" \
  --json-out reports/split_zip_coverage.json
```

### 5.2 DB CSV の規模分析 / `db_triage.csv` の一括変更

```bash
# DB規模調査
.venv/bin/python scripts/analyze_db_csvs.py --help

# 条件指定で migration_mode を一括変更（DRY-RUN → --apply）
.venv/bin/python scripts/triage_set.py \
  --zip-dir <zip_dir> \
  --db-triage projects/<project_id>/triage/<group_id>_db_triage.csv \
  --under-db-row --max-rows 80 --max-cols 12 --exclude-referenced \
  --mode static_table --apply
```

> **注意**: `triage` コマンドを再実行すると `triage/<group_id>_db_triage.csv` は上書きされます。手動で `skip` / `consolidate` / `individual` 等に変更した行がある場合は、再実行前にバックアップして差分を戻してください。

### 5.3 Notion 移行済みマーク付与の後回し実行・再開

`final` 転送から Notion マーク付与を切り離して実行できます（一時的なネットワーク断の待機リトライ対応、Ctrl+C 等で停止後に同じコマンドで未付与分のみ再開可能）。

```bash
# DRY-RUN（対象件数・推定所要時間の確認）
.venv/bin/python project.py mark-notion <project_id> <group_id> --env prod --workers 2

# 実行（並行数を調整する場合は --workers を変更して再開）
.venv/bin/python project.py mark-notion <project_id> <group_id> --env prod --workers 2 --apply

# 全保留キューをまとめて実行
.venv/bin/python project.py mark-notion <project_id> --env prod --all-pending --apply
```

### 5.4 `auto-split` ジョブの完了待ち

```bash
.venv/bin/python scripts/wait_split_jobs.py <project_id> <group_id_1> <group_id_2> --env prod --interval 30 --fail-on-failed
```

---

## 6. API・認証・トークン関連（HTTP 410 / 401 / 403）

### 6.1 `HTTP 410 GoneException`（v1 エンドポイント廃止）

Atlassian による Confluence Cloud REST API v1 の廃止により、`GET /rest/api/space/{key}` / `GET /rest/api/content` / `POST /rest/api/content` / `PUT /rest/api/content/{id}` 等が `410` を返すようになっています。

[src/importer.py](src/importer.py) の `ConfluenceClient` は、`401 / 403 / 410` を検知すると以下を **自動で REST API v2 に切り替えてプロセス内でキャッシュ** します。

- `get_space_id()` → `GET /api/v2/spaces?keys=...`
- `get_page_by_id()` → `GET /api/v2/pages/{id}`
- `get_page_by_title()` → `GET /api/v2/pages?space-id=...&title=...`
- `create_page()` → `POST /api/v2/pages`
- `update_page()` → `PUT /api/v2/pages/{id}`（`parentId` 起因の `400` 時は `parentId` なしで1回自動リトライ）
- `create_comment()` → `POST /api/v2/footer-comments`
- `get_page_attachments()` → `GET /api/v2/pages/{id}/attachments`
- `get_page_property()` / `_upsert_page_property()` → `/api/v2/pages/{id}/properties`
- `get_direct_child_pages()` → `GET /api/v2/pages/{id}/direct-children`

### 6.2 Scoped API トークンで必要なスコープ

`CONFLUENCE_SCOPED_API_TOKEN` を使う場合は以下を付与してください。

- **Granular スコープ（v2 API）**
  - `read:space:confluence`
  - `read:page:confluence` / `write:page:confluence` / `delete:page:confluence`
  - `read:database:confluence` / `write:database:confluence` / `delete:database:confluence`
  - `read:attachment:confluence` / `write:attachment:confluence` / `delete:attachment:confluence`
  - `write:comment:confluence`
  - `read:hierarchical-content:confluence`
  - （任意）`read:folder:confluence`
- **Classic スコープ（v2 代替がない残存 v1 API 用）**
  - `read:confluence-content.all`（CQL検索・DBタイトル検索・`text ~` 検索）
  - `write:confluence-content`（添付アップロード・ラベル付与・ページ並び替え）
  - `read:confluence-space.summary`
  - `read:confluence-user`（`get_current_user` / `search_users`）

添付アップロード（`upload_attachment()`）・ラベル付与（`add_labels()`）・ユーザー取得（`get_current_user()`）が `401 Unauthorized; scope does not match` になる場合は、上記 Classic スコープが不足しています。

### 6.3 `HTTP 403`（`cannot access Confluence`） / `404`（v2）

API トークンの期限切れ・失効、または検証アカウントの Confluence 製品アクセス権喪失／サイトの休眠が疑われます。`.env` の `CONFLUENCE_API_TOKEN` / `CONFLUENCE_SCOPED_API_TOKEN` を再発行して更新してください。
