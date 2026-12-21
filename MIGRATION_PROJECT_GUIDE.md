# 移行プロジェクト作成・進行ガイド (`project.py`)

本ドキュメントは、複数の Notion エクスポート ZIP / サブツリーを日程を分けて安全に Confluence へ移行するための **プロジェクト作成からテスト移行・事前転送・本番最終切替（Notion 書き込み禁止運用を含む）・演習ロールバック** までの標準進行ガイドです。

---

## 1. 全体フローとフェーズ概要

```mermaid
flowchart LR
    P0["Phase 0<br/>プロジェクト作成<br/>グループ登録"] --> P1["Phase 1<br/>DBトリアージ<br/>重複タイトル確定"]
    P1 --> P2["Phase 2<br/>テスト移行<br/>パラメータシート充実"]
    P2 --> P3["Phase 3<br/>本番 事前転送<br/>(Notion通常利用可)"]
    P3 --> P4["Phase 4<br/>本番 最終切替<br/>(Notion書込禁止→差分→マーク)"]
    P4 -.->|"演習取り消し / 緊急切戻し"| P5["Rollback<br/>移行取り消し<br/>(必要時書込禁止解除)"]
```

| フェーズ | 主なコマンド | Notion 側の状態 | 目的 |
| :--- | :--- | :--- | :--- |
| **Phase 0: 準備** | `project.py init` / `add-group` | 通常利用 | プロジェクトフォルダ・`groups.csv`・ZIP配置先を作成 |
| **Phase 1: トリアージ・タイトル確定** | `project.py triage` / `finalize-titles` | 通常利用 | DB規模・移行方式を決定し、重複タイトル(無題等)のID付与対象をプロジェクト横断で確定 |
| **Phase 2: テスト移行** | `project.py run ... --env test --apply` | 通常利用 | エラー確認・所要時間計測・HTTP 413 DB特定・パラメータシート確定 |
| **Phase 3: 本番事前転送** | `project.py run ... --env prod --phase pre --apply` | 通常利用 | 事前に大部分を本番スペースへ転送し、スナップショットを記録 |
| **Phase 4: 本番最終切替** | `project.py run ... --env prod --phase final --apply` | **一般利用者 書き込み禁止** | 差分のみ転送＋Notion先頭へ移行済みコールアウト付与→Confluence切替 |
| **演習/切戻し** | `project.py rollback ... [--apply]` | 演習終了後に禁止解除 | テスト・本番演習の作成物／コールアウト／レジストリを安全に取り消し |
| **部分再移行 (`phase=pre` 微調整)** | `project.py redo-subtree ... [--apply]` | 通常利用 | 完了済みグループ内の一部サブツリーだけを削除→再移行→スナップショット同期 |

---

## 2. プロジェクトのディレクトリ構成

`project.py init <project_id>` を実行すると、`projects/<project_id>/` 配下に以下が自動生成されます。

```text
projects/<project_id>/
├── project.json                  # テスト/本番スペース、共通デフォルト、Notionマーク設定
├── groups.csv                    # 移行パラメータシート（グループ定義・予定日・テスト実績）
├── sources/
│   ├── pre/<group_id>/           # テスト移行・本番事前転送用のエクスポートZIP配置先
│   └── final/<group_id>/         # 本番最終転送用のエクスポートZIP配置先
├── triage/
│   ├── <group_id>_db_triage.csv    # グループ別DBトリアージ（移行方式・セル上限）
│   └── <group_id>_title_counts.json # グループ別ページ/DBタイトル出現集計
├── test/
│   ├── registry.json               # テスト環境共通レジストリ（全グループ共有）
│   ├── title_rules.json            # プロジェクト横断の重複タイトルIDサフィックス確定ルール
│   ├── checkpoints/                # グループ別中断再開チェックポイント
│   └── runs/                       # 実行マニフェスト・課題レポート履歴
└── prod/
    ├── registry.json               # 本番環境共通レジストリ（全グループ共有・クロスリンク解決）
    ├── title_rules.json            # 本番スペース向け重複タイトルIDサフィックス確定ルール
    ├── checkpoints/
    ├── snapshots/                # 事前転送スナップショット（最終差分比較の基準）
    ├── notion_marked.json        # Notionコールアウト付与台帳（block_id記録・ロールバック用）
    └── runs/                     # 実行マニフェスト（ロールバック時の削除対象リスト）
```

> **ポイント**: プロジェクトIDとグループIDを指定するだけで、スペースキー・親ページID・レジストリ・チェックポイント・トリアージCSV・ワーカー数等が自動展開されるため、長い CLI オプションを毎回入力する必要がありません。

---

## 3. Phase 0: プロジェクト作成とグループ登録

### 3.1 事前前提確認
- `.env` に Confluence 認証情報（`CONFLUENCE_URL` / `CONFLUENCE_API_URL` / `CONFLUENCE_USERNAME` / `CONFLUENCE_API_TOKEN` 等）が設定されていること。
- 本番最終移行で Notion 移行済みコールアウトを付与するため、`NOTION_TOKEN`（対象サブツリーに **編集・コンテンツ挿入権限** を持つインテグレーション）が設定されていること。

### 3.2 プロジェクトの初期化
```bash
python project.py init fy2026_mig \
  --test-space TESTSPACE \
  --prod-space PRODSPACE \
  --test-parent-id 111111111 \
  --prod-parent-id 222222222
```
必要に応じて `projects/fy2026_mig/project.json` を開き、`defaults`（`page_workers`、`max_db_create_cells` 等）や `notion_mark.callout_template` を調整します。

### 3.3 移行グループの登録（実施日・移行先が異なる単位ごとに登録）
グループごとに移行先の Confluence スペース（`--space` / `--test-space`）と親ページID（`--parent-id` / `--test-parent-id`）を指定できます。未指定の項目は `project.json` の環境デフォルト値が使われます（テスト環境で `--test-space` 未指定時に本番用 `--space` が使われることはありません）。

```bash
# 例: 複数ZIPディレクトリを使うグループ（営業部・7/10実施・固有スペース/親ページ指定）
python project.py add-group fy2026_mig grp_sales \
  --name "営業部" \
  --planned-date 2026-07-10 \
  --source-type zip_dir \
  --space SALES \
  --parent-id 333333333 \
  --test-space TEST_SALES \
  --test-parent-id 444444444

# 例: 単一ZIP＋サブツリー絞り込みを使うグループ（開発部・7/17実施）
python project.py add-group fy2026_mig grp_dev \
  --name "開発部" \
  --planned-date 2026-07-17 \
  --source-type zip \
  --pre-source sources/pre/grp_dev/dev_pre.zip \
  --final-source sources/final/grp_dev/dev_final.zip \
  --space DEV \
  --parent-id 555555555 \
  --subtree-ids "11112222333344445555666677778888"
```
登録後、事前取得した Notion エクスポート ZIP を `projects/fy2026_mig/sources/pre/<group_id>/` に配置します。

---

## 4. Phase 1〜2: DBトリアージとテスト移行（パラメータシート作成）

### 4.1 DBトリアージ CSV の出力と編集
```bash
# 規模が大きい場合は --enrich-skip-row-query、小規模独立DBを固定HTMLテーブル化したい場合は --auto-static-table を併用可能
python project.py triage fy2026_mig grp_sales [--enrich-skip-row-query] [--auto-static-table]
```
以下が出力されます：
- `projects/fy2026_mig/triage/grp_sales_db_triage.csv`: DB 移行方式トリアージ表
- `projects/fy2026_mig/triage/grp_sales_title_counts.json`: 通常ページ・DB・個別レコードのタイトル出現数集計（自動生成）

表計算ソフト等で `db_triage.csv` を開き、必要に応じて以下を調整します：
- `migration_mode`:
  - `static_table`: ネイティブ DB を作らず通常ページ上の HTML 標準テーブルとして移行（小規模・非参照の細かい DB を高速化したい場合に有効。`--auto-static-table` で自動セット可）
  - `csv_only`: 大規模 DB をネイティブ DB 化せず CSV 添付＋ダウンロードブロック運用にする場合に指定
  - `skip` / `consolidate`: 移行除外または同名 DB 統合
- `max_db_create_cells`: DB 個別にセル数上限を調整したい場合に数値を指定

#### 4.1.1 配置場所・親DB・タイトル条件による一括変更（`triage-set`）

`db_triage.csv` 単体には「どのサブツリー／親DBのレコード配下にあるか」の階層情報が含まれないため、アーカイブ配下の特定テンプレート由来 DB などを一括で `static_table` 等へ切り替えたい場合は `project.py triage-set`（または単体スクリプト `scripts/triage_set.py`）を使用します。Step 1 キャッシュがあれば ZIP の再展開をスキップして高速に判定できます。

```bash
# まず --apply なし (DRY-RUN) で対象 DB とパス一覧をプレビュー
python project.py triage-set fy2026_mig grp_sales \
  --subtree "アーカイブ" \
  --parent-db "案件管理DB" \
  --under-db-row \
  --title-exact "進捗確認" \
  --mode static_table

# 意図どおりであれば --apply を付けて db_triage.csv を書き換える
python project.py triage-set fy2026_mig grp_sales \
  --subtree "アーカイブ" \
  --parent-db "案件管理DB" \
  --under-db-row \
  --title-exact "進捗確認" \
  --mode static_table \
  --apply
```

主なフィルタ・オプション:
- `--subtree <タイトルまたはID>`: 指定サブツリー配下の DB に限定（複数指定で OR）
- `--path-contains <文字列>`: 祖先パスに指定文字列を含む DB に限定（複数指定で AND）
- `--parent-db <DB名またはID>` / `--under-db-row`: 指定親 DB 配下、さらに `database_row`（DB レコードページ）配下に配置された DB に限定
- `--title-exact` / `--title-contains` / `--title-regex`: DB タイトル条件で絞り込み
- `--max-rows` / `--max-cols` / `--exclude-referenced` / `--only-current-mode`: サイズや他ページ参照有無、現在の `migration_mode` による絞り込み
- 単体 CLI で直接 CSV を更新する場合:
  `python scripts/triage_set.py --zip-dir ./zips --db-triage reports/db_triage.csv --subtree "アーカイブ" --parent-db "案件管理DB" --under-db-row --title-exact "進捗確認" --mode static_table --apply`

### 4.2 重複タイトル（無題ページ・無題DB等）の ID サフィックス確定（プロジェクト横断）
全グループ分の `project.py triage` が出揃ったら（および `db_triage.csv` の `skip` / `consolidate` 編集後）、プロジェクト横断で重複タイトルを確定させます。

```bash
# テスト環境向け（移行先スペース単位で合算し、デフォルト 5 件以上重複したタイトルを対象に確定）
python project.py finalize-titles fy2026_mig --env test --threshold 5

# 本番事前転送前（本番スペース向けに確定）
python project.py finalize-titles fy2026_mig --env prod --threshold 5
```

**動作仕様・メリット：**
1. **スペース単位での横断合算**: 複数グループ（および `--auto-split` の全バッチ）を跨いで同一スペース内のページ・DB・`individual` DB 行のタイトル出現数を合算し、`skip`/`consolidate` 対象 DB は自動除外します（`_title_counts.json` 未生成グループでも既存 Step 1 キャッシュ `.pkl` があれば自動フォールバック集計）。
2. **閾値ベースの ID サフィックス事前確定**: 合計件数が閾値（既定 `5` 件）以上のタイトルは `<env>/title_rules.json` に確定保存され、`project.py run` 実行時に自動最新化・適用されます。
   - **最上位ページのサフィックス無し保持**: `無題` / `Untitled` 系を除く通常タイトルでは、同一スペース内で最も階層が浅い（`depth` 最小）1 件のみがサフィックス無しの素のタイトルを維持します（同深さ時は `database > page > database_row`、子孫数が多い方、グループ順の優先度で自動決定）。選ばれた代表は `<env>/title_rules.json` の `keep_unsuffixed` に出力され、必要に応じて `notion_id` を手動で差し替えることも可能です（手動編集後の `project.py run` では上書きされません）。
3. **連番検索と並列競合の解消**: Pass 1 開始前に該当ノードを一括で `タイトル (8桁NotionID)`（`[TEST] ` プレフィックスは先頭に維持、チェックポイント済みノードは変更しない）へ確定するため、Confluence への `(2)`〜 連番検索や並列ワーカー衝突・CQL 遅延による HTTP 400/409 リトライを防ぎます（想定外の衝突時も連番試行は最大 5 回で打ち切り、即 8 桁 ID サフィックスへ切替）。

### 4.3 テスト移行の実行と結果の自動記録
```bash
python project.py run fy2026_mig grp_sales --env test --apply-triage-suggestions --apply
```
テスト移行が完了すると、以下が自動的に `groups.csv` に記録されます：
- `last_test_at`（最終テスト日時）
- `last_test_elapsed_sec`（所要時間 → 本番作業ウィンドウの見積もりに利用）
- `last_test_nodes`（ノード数）
- `last_test_errors` / `last_test_warnings`（エラー・警告件数）
- `last_test_413_dbs`（HTTP 413 で自動縮小再作成された DB 名と行数）
- `--apply-triage-suggestions` を付けた場合、413 縮小が発生した DB の推奨注記を `db_triage.csv` にも自動追記

進捗とテスト実績はいつでも一覧確認できます：
```bash
python project.py status fy2026_mig
```
エラーが 0 件になり、DB パラメータと所要時間の見積もりが確定したら Phase 3 へ進みます。

---

## 5. Phase 3: 本番 事前転送（Notion 通常利用継続中）

本番切替の数日前〜前日に、事前取得した ZIP を使って本番スペースへ先行転送します。
この段階では **一般利用者は Notion を通常通り編集可能** です。

```bash
python project.py run fy2026_mig grp_sales --env prod --phase pre --apply
```

実行完了時の成果物：
- `prod/registry.json` に本番の Notion ID ↔ Confluence ID マッピングが蓄積される（別グループからのクロスリンク解決にも利用）。
- `prod/snapshots/grp_sales_pre_snapshot.json` に全ノード・DB行の `content_hash` スナップショットが保存される。
- `groups.csv` の `phase_status` が `pre_transferred` に更新される。

> **ヒント**: 事前転送を済ませておくことで、本番切替当日の転送対象が「事前転送以降に追加・変更された差分のみ」に絞られ、一般利用者への書き込み禁止時間を最小化できます。また、**`--phase pre` 自体も 2 回目以降の実行では前回のスナップショットとの差分のみを自動転送する** ため、最終切替の前に何度でも事前同期して `final` の差分を小さく保てます（全件を再転送したい場合のみ `--full` を指定します）。

### 5.1 2 回目以降の `--phase pre` を行う場合の ZIP 配置手順
`final` の差分を小さく保つために事前転送を複数回実行する場合は、**古い ZIP を残さず新しい ZIP へ置き換えてから** コマンドを再実行してください（前回の状態はすでに `prod/snapshots/<group_id>_pre_snapshot.json` に保存されているため、古い ZIP を削除しても差分判定には影響しません）。

1. **`source_type = zip_dir`（デフォルト）の場合**:
   - `sources/pre/<group_id>/` 配下の `*.zip` はすべて読み込まれるため、**既存の古い ZIP を削除（または別フォルダへ退避）してから、新しく取得した ZIP のみを配置** する。
2. **`source_type = zip` の場合**:
   - `groups.csv` の `pre_source_path` が指す ZIP ファイルを上書き配置する（または `pre_source_path` を新しい ZIP のパスへ更新する）。
3. 再度 `python project.py run <project_id> <group_id> --env prod --phase pre --apply` を実行する（前回の `pre_snapshot.json` との差分のみが転送され、スナップショットも最新化されます）。

### 5.2 大規模グループの自動サブツリー分割実行（`--auto-split`）
10,000 ページ規模など 1 つのグループが大きすぎる場合は、`--auto-split` を指定することで **1,000〜3,000 ページ規模のサブツリーバッチへ自動分割し、バッチ単位で進捗を保存しながら別プロセスで順次実行** できます（`--phase pre` / `--env test` 専用）。

```bash
# 1. 分割計画の事前確認（DRY-RUN）
python project.py run fy2026_mig grp_sales --env test --auto-split

# 2. 自動分割実行（途中停止・Ctrl+C時は同じコマンド再実行で未完了バッチから再開）
python project.py run fy2026_mig grp_sales --env test --auto-split --apply

# オプション例（分割幅調整・計画作り直し）
python project.py run fy2026_mig grp_sales --env prod --phase pre --auto-split --split-min-pages 1000 --split-max-pages 3000 --apply
python project.py run fy2026_mig grp_sales --env test --auto-split --reset-split --apply
```

- **分割と親子順の保証**: `max_pages`（既定 3,000）を超えるページは親本体（＋直下の葉ページ）を `--exclude-child-subtrees` で先に作成し、配下の子サブツリーを後続バッチへ分解して親 Confluence ID（`registry.json`）を引き継ぎます。DB の内部は分割されません。
- **進捗保存とレジューム**: 分割計画と各バッチの進捗は `<env>/runs/auto_split_progress_<env>_<group_id>_<phase>.json` に保存され、チェックポイントもバッチごとに分離されます（例: `*_pre_batch001.json`）。途中エラーや `Ctrl+C` で中断しても、同じコマンドを再実行すれば完了済みバッチをスキップし、中断バッチには `--resume` を自動付与して再開します。
- **`db_triage.csv` 連携・並び順調整**: `count_migratable_nodes` 基準で見積もりを行い、`consolidate` ペアが別バッチに分断される場合は事前に警告を表示します。全バッチ完了後は分割された親配下の並び順をベストエフォートで調整します（大きなサブツリー移動でエラーが出ても深追いせずスキップします）。
- **大規模実行時のログ・メモリ運用**: `migration.log` およびプロジェクト実行ログは `RotatingFileHandler`（20MB × 5 世代）で自動ローテーションされ、`.vscode/settings.json` で監視・検索から除外されています。実行中にログを確認する場合はエディタで開いたままにせず、別ターミナルで `tail -f migration.log` 等を利用してください。

---

## 6. Phase 4: 本番 最終切替（Notion 書き込み禁止の運用段取り）

最終転送（最終エクスポート取得 → 差分転送 → Notion 側への移行済みコールアウト付与）の実施中は、**対象サブツリーに対する一般利用者の書き込みを禁止** し、切替中の更新漏れ（スプリットブレイン）を防ぎます。

### 6.1 書き込み禁止設定の重要ルール（必読）

1. **一般利用者・チームグループの権限を「閲覧のみ（Can view）」に変更する**
   - 対象サブツリーの最上位ページ（またはチームスペース）の「共有（Share）」設定で、一般利用者／対象グループの権限を **「編集可能」→「閲覧のみ」** に変更します。
   - サブツリー配下の個別ページで権限が上書き（個別共有）されている場合は、事前に棚卸ししておきます。
2. **移行用インテグレーション（`NOTION_TOKEN`）の編集権限は必ず維持する**
   - コールアウト追記は Notion API（`NOTION_TOKEN`）経由で行うため、**コネクト済みの移行用インテグレーションの権限は絶対に外さないでください**（外すと HTTP 403 でコールアウト付与が失敗します）。
   - 移行実施担当者（管理者アカウント）のフルアクセス権限も維持します。
3. **「ページをロック（Lock page）」を併用する場合の注意**
   - 誤操作防止のためルートページ等でロックを併用しても構いませんが、**事前の演習時に「閲覧のみ＋（必要ならロック）」状態でインテグレーションからコールアウト追記が成功するか 1 ページで必ず検証** してください。

---

### 6.2 本番最終切替のタイムライン手順

#### Step 1: 事前告知（T-3営業日〜前日）
対象グループのユーザーへ以下を周知します：
- 本番切替日時と **Notion 書き込み禁止の開始時刻**（例: `7/10 18:00〜`）
- 書き込み禁止開始後は Notion 上で編集せず、切替完了アナウンス後に **Confluence 側を新しい正本として利用する** こと
- 切替完了の目安時刻（Phase 2 の `last_test_elapsed_sec` を参考に算出）

#### Step 2: Notion 対象サブツリーの書き込み禁止（T-0 開始）
1. 対象サブツリーのルートページを開き、一般利用者／グループの権限を **「閲覧のみ（Can view）」** に変更する。
2. 移行用インテグレーションが接続されたままであることを確認する。
3. （任意）チャット等で「これより `<グループ名>` の Notion を閲覧専用に切り替え、最終移行を開始します」と通知する。

#### Step 3: 最終エクスポート ZIP の取得・配置（または `--via-api` による ZIP 省略）
- **方法 A（ZIP 差分方式・全機能対応）**:
  1. **書き込み禁止に切り替えた後** に、Notion から対象サブツリーの最終エクスポート（HTML + サブページ含む）を取得する。
  2. 取得した ZIP を `projects/<project_id>/sources/final/<group_id>/` に配置する。
- **方法 B（`--via-api` 方式・再エクスポート待ち時間ゼロ）**:
  - 最終 ZIP を取得せず、`--via-api` オプションで Notion API の更新時刻ベース差分抽出を使用します（事前転送後に新規作成された DB がある場合は警告一覧に出力されるため、その DB を含むサブツリーのみ事後的に再エクスポートして個別移行します）。
  - **重要（`--since` の必須入力とフールプルーフ）**: 事前エクスポートを開始した正確な時刻は自動推定できないため、`--since <ISO時刻>`（例：`2026-07-09T09:50:00+09:00`）または `groups.csv` の `pre_exported_at` への**明示入力が必須**です。タイムゾーン未指定・未来時刻・事前スナップショット完了時刻 (`captured_at`) より後の時刻・30日超前の異常値はエラーで安全停止します。

#### Step 4: 差分ドライランで変更件数を確認
```bash
# ZIP 差分方式の場合（省略時はDRY-RUN）
python project.py run fy2026_mig grp_sales --env prod --phase final

# API 差分方式（最終ZIP不要・事前エクスポート開始時刻を明示指定）の場合（省略時はDRY-RUN）
python project.py run fy2026_mig grp_sales --env prod --phase final --via-api --since 2026-07-09T09:50:00+09:00
```
出力されるサマリ（`追加 / 更新 / 変更なし / 行差分DB / 新規DB(個別対応)`）を確認し、想定外の大規模変更がないかチェックします。

#### Step 5: 最終差分転送 ＋ Notion 移行済みコールアウト付与
```bash
# ZIP 差分方式の場合
python project.py run fy2026_mig grp_sales --env prod --phase final --apply

# API 差分方式（最終ZIP不要）の場合
python project.py run fy2026_mig grp_sales --env prod --phase final --via-api --since 2026-07-09T09:50:00+09:00 --apply
```
このコマンドにより以下が順次実行されます：
1. 変更のあった DB について、スキーマ変更がなければ Confluence Databases v2 API による **レコード単位の差分更新** を試行（スキーマ変更時等は安全にフォールバック）。
2. 新規・更新ノードを Confluence へ転送。
3. 対象 Notion ページへ移行済みマーク（Confluence URL リンク付き）を追記。
   - **タイトルは変更しません**。
   - 通常ページ：本文先頭に **移行済みコールアウト** を追記。
   - DB 本体：ブロック挿入ではなく **DB 説明欄（`description`）の先頭** に移行済み説明を追記（既存の DB 説明は保持、Confluence 側にラッパーページがある場合はラッパーページの URL をリンク先に設定）。
   - DB レコードページおよびその子・孫ページ：DB レコード以外（通常ページまたは別 DB）から参照がある場合のみ、本文先頭にコールアウトを付与。
   - 付与履歴（`callout_block_id` / 変更前 `prev_description`）は `prod/notion_marked.json` に記録され、ロールバック時に復元可能。
4. `groups.csv` の `phase_status` が `finalized` に更新される。

#### Step 6: 検収・動作確認
- Confluence 側：直前に Notion で編集されたページ・DB行が正しく反映されているか、主要ページのリンク切れがないかを確認。
- Notion 側：主要ページの先頭に「このページは Confluence へ移行済みです: `<Confluence URL>`」コールアウトが表示され、リンクから Confluence の該当ページへ遷移できることを確認。
- `prod/runs/<ts>_<group_id>_final_reports/migration_issues_*.md` に致命的エラーがないことを確認。

#### Step 7: 切替完了アナウンス（凍結維持）
- 対象ユーザーへ移行完了と Confluence の入口 URL をアナウンスする。
- **Notion 側の書き込み禁止（閲覧のみ）は解除せず、アーカイブ（参照専用）としてそのまま凍結維持** します。

---

## 7. 本番移行演習（リハーサル）と取り消し（Rollback）手順

本番前にリハーサルを行い、終了後にクリーンな状態へ戻すための手順です。

### 7.1 演習パターン A: Notion を触らずに Confluence 差分転送だけ演習する（推奨）
`--no-notion-mark` を付けると、Notion 側へコールアウトを書き込まないため、**Notion の更新時刻（`last_edited_time`）を一切変更せずに** 差分転送の演習を繰り返せます。

```bash
# 演習実行（Notion への書き込みなし）
python project.py run fy2026_mig grp_sales --env prod --phase final --no-notion-mark --apply

# 演習後の取り消し（まず DRY-RUN で対象確認）
python project.py rollback fy2026_mig grp_sales --env prod --phase final
# 問題なければ実行
python project.py rollback fy2026_mig grp_sales --env prod --phase final --apply
```

### 7.2 演習パターン B: 書き込み禁止＋Notion コールアウト付与まで一気通貫で演習する

> [!CAUTION]
> **コールアウトの付与・削除を含む練習移行は、必ず本番データとは分離された「練習用サブツリー（テスト複製ページ等）」のみで行ってください。**
> 本番サブツリーに対してコールアウト追記→ロールバックを実行すると、全対象ページの Notion 側 `last_edited_time` が書き換わるほか、API による更新時刻ベースの差分検出でも「更新あり」と誤判定される原因になります。本番サブツリー上でリハーサルする場合は必ず **パターン A（`--no-notion-mark`）** を使用してください。

本番と同じ手順を練習用サブツリーで検証する場合は、以下を行います：
1. 演習用サブツリーで一般利用者を「閲覧のみ」に変更。
2. `python project.py run <project_id> <group_id> --env prod --phase final --apply` を実行し、コールアウト追記まで確認。
3. 確認後、ロールバックを実行：
   ```bash
   # 1. DRY-RUN（削除される Confluence ページ数・Notion コールアウト数・レジストリ件数を確認）
   python project.py rollback fy2026_mig grp_sales --env prod --phase all

   # 2. 実実行（Notion コールアウト削除 → Confluence 子→親削除 → registry.json バックアップ＆除去 → groups.csv 復元）
   python project.py rollback fy2026_mig grp_sales --env prod --phase all --apply
   ```
4. ロールバック完了後、演習用サブツリーの Notion 書き込み禁止を解除する。

### 7.3 ロールバック後の再エクスポート要否について
- Notion API でコールアウトを追記→削除すると、Notion 側の `last_edited_time` は更新されます。
- ただし本ツールの差分判定（`compute_tree_delta`）は `last_edited_time` ではなく **コンテンツ内容の SHA-256 ハッシュ（`content_hash`）** で比較しているため、ロールバックでコールアウトが削除された後の再エクスポートであれば、誤って「変更あり」と判定されることはありません。
- **注意**: コールアウトが残った状態（ロールバック前）でエクスポートを取得するとコールアウト自体が HTML に含まれてしまうため、**再エクスポートは必ず `rollback --apply` 完了後に取得** してください。

### 7.4 一部サブツリーのみのやり直し (`redo-subtree`: `phase=pre` の微調整)
`--env prod --phase pre`（または `--env test`）の完了後に、設定やトリアージを見直した**一部サブツリーだけ**を安全にやり直す手順です。
グループ全体のやり直しと異なり、以下を一括で実行します：
1. `prod/registry.json` を `.bak_<timestamp>` として自動バックアップ
2. 対象サブツリー配下の Confluence ページ/DB を子→親順で削除し、他ページ上の参照を未展開ブロックへ差し戻し＋`registry.json` と全チェックポイント（`--auto-split` バッチ含む）から該当ノードを除去
3. `migrate.py --subtree-id ...` を対象サブツリーのみに対して再実行（ZIP 上の親ページを `registry.json` から自動引き当て、専用リトライチェックポイントを使用）
4. `pre_snapshot.json` をインプロセスで同期（`--no-snapshot-sync` で省略可）＋実行マニフェスト保存

```bash
# 1. まず DRY-RUN で削除対象・配置親・migrate.py 引数を確認（デフォルト DRY-RUN）
python project.py redo-subtree <project_id> <group_id> --env prod --subtree-id <SUBTREE_ID_OR_TITLE>

# 2. 問題なければ --apply を付けて実行（複数サブツリー指定も可）
python project.py redo-subtree <project_id> <group_id> --env prod --subtree-id <SUBTREE_ID_OR_TITLE> --apply

# ※ Confluence 側を手動削除済み等で削除工程を飛ばす場合
python project.py redo-subtree <project_id> <group_id> --env prod --subtree-id <SUBTREE_ID_OR_TITLE> --skip-rollback --apply
```

---

## 8. 本番切替当日チェックリスト（コピー用）

```markdown
### 本番切替チェックリスト: `<project_id>` / `<group_id>` (`YYYY-MM-DD`)

#### 事前準備（前日まで）
- [ ] `project.py status <project_id>` でテスト移行エラー 0 件・所要時間を確認済み
- [ ] `triage/<group_id>_db_triage.csv` の設定が確定済み
- [ ] 全グループの `triage` 完了後、`project.py finalize-titles <project_id> --env prod` で重複タイトル ID 付与ルール (`prod/title_rules.json`) を確定・確認済み
- [ ] `project.py run <project_id> <group_id> --env prod --phase pre --apply`（事前転送）完了済み
- [ ] `prod/snapshots/<group_id>_pre_snapshot.json` の生成を確認済み
- [ ] 対象ユーザーへ書き込み禁止開始時刻・切替スケジュールを告知済み

#### 切替実施（T-0）
- [ ] Notion 対象サブツリーの一般利用者権限を **閲覧のみ（Can view）** へ変更
- [ ] Notion 移行用インテグレーション（`NOTION_TOKEN`）の接続・編集権限が維持されていることを確認
- [ ] 書き込み禁止後に最終エクスポート ZIP を取得し `sources/final/<group_id>/` に配置
- [ ] `project.py run <project_id> <group_id> --env prod --phase final` で差分件数（DRY-RUN）を確認
- [ ] `project.py run <project_id> <group_id> --env prod --phase final --apply` を実行

#### 検収・完了
- [ ] `migration_issues_*.md` に致命的エラーがないことを確認
- [ ] Confluence 側で主要ページ・DB・最新編集内容の反映を確認
- [ ] Notion 側で主要ページの先頭コールアウトと Confluence URL 遷移を確認
- [ ] `project.py status <project_id>` で `phase_status = finalized` を確認
- [ ] 切替完了と Confluence 利用開始をユーザーへアナウンス（Notion は閲覧専用のまま凍結維持）

#### （緊急切戻し時のみ）
- [ ] `project.py rollback <project_id> <group_id> --env prod --phase final`（DRY-RUN 確認）
- [ ] `project.py rollback <project_id> <group_id> --env prod --phase final --apply`（取り消し実行）
- [ ] Notion 対象サブツリーの書き込み禁止を解除し、切り戻し完了をユーザーへ連絡
```
