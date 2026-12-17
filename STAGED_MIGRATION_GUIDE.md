# サブツリー分割・段階的移行ガイド（`--subtree-id` + `--exclude-child-subtrees` + `--registry`）

大規模な Notion エクスポート ZIP を一度に移行せず、**トップページ＋直下の末端ページ → 子サブツリーA → 子サブツリーB → …** の順に複数回へ分けて安全に移行・検証するための手順書です。

---

## 1. 使用する主要オプション

| オプション | 役割 |
| :--- | :--- |
| `--zip <PATH>` / `--zip-dir <DIR>` | 移行対象の Notion HTML エクスポート ZIP（またはディレクトリ）を指定 |
| `--subtree-id <ID_OR_TITLE ...>` | ZIP 内の特定ページ／DB（Notion UUID または一意なタイトル）をルートとしてサブツリーを抽出（**複数指定可**：スペース区切り・カンマ区切り・複数回指定に対応） |
| `--exclude-child-subtrees` | 指定したルートノード本体と**直下の末端ページ（子を持たずDBでもないページ）**をまとめて移行し、配下の子サブツリーおよびDBのみを除外（初回実行用） |
| `--only-unmigrated` | `--registry` 等に記録済みの移行済みノードをスキップし、**未移行の残り要素のみを一括移行** |
| `--confluence-parent-id <CONF_ID>` | Confluence 上の親ページ ID を指定（**省略時は ZIP 上の親ノードから `--registry` または Confluence タイトル一致で自動設定**） |
| `--registry <PATH>` | 双方向移行レジストリ JSON（例: `reports/registry.json`）。移行済みノードと未解決参照を蓄積し、後続実行で過去ページを自動更新 |
| `--aggregate-row-subpages` | DB レコード（`database_row`）直下の小規模な子ページを親レコード／詳細ページへ折りたたみ集約（DB 定義を含む子ページは独立維持） |
| `--row-subpage-max-blocks <N>` | 集約対象とするレコード子ページサブツリーの最大ブロック数（デフォルト: `50`） |
| `--step1-cache <PATH>` | Step 1（ZIP 解析結果）のキャッシュ保存先（未指定時は ZIP と同じフォルダに自動保存・次回以降再利用） |
| `--refresh-step1-cache` / `--no-step1-cache` | Step 1 キャッシュの再構築、またはキャッシュの無効化 |
| `--fallback-db-view-table` | （任意）未移行の外部 DB ビューをプレースホルダーではなく標準テーブルとして出力したい場合のみ指定（※指定時は事後リンク置換の対象外） |

---

## 2. 全体フロー

```mermaid
flowchart LR
    S0["事前確認<br/>plan_tree.py で ID 把握"] --> S1["Step 1: トップ＋末端ページ移行<br/>--subtree-id TOP_ID<br/>--exclude-child-subtrees<br/>--registry reg.json"]
    S1 --> S2["Step 2: サブツリー A 移行<br/>--subtree-id SUB_A_ID<br/>--confluence-parent-id TOP_CONF_ID<br/>--registry reg.json"]
    S2 --> S3["Step 3+: サブツリー B, C... 移行<br/>--subtree-id SUB_B_ID<br/>--confluence-parent-id TOP_CONF_ID<br/>--registry reg.json"]
    S3 --> Check["reg.json の<br/>unresolved_references を確認"]
```

---

## 3. 事前準備：移行対象 ID の確認

`plan_tree.py` を `--fast-tree` 付きで実行し、トップページと第1階層の各サブツリーの Notion ID（`notion_id`）を一覧化します。

```bash
.venv/bin/python plan_tree.py --zip export.zip --fast-tree --output-dir reports/tree_plan
```

`reports/tree_plan/pages.csv` から以下を控えます：
- **トップページの `notion_id`**（例: `00001111222233334444555566667777`）
- **分割移行する各サブツリーの `notion_id`**（例: `aaaa...`, `bbbb...`, `cccc...`）

---

## 4. 段階的移行の実行手順

### Step 1: トップページ本体＋直下の末端ページをまとめて移行する

最初に `--subtree-id` にトップページ ID を指定し、`--exclude-child-subtrees` で配下の子サブツリー（子ページを持つブランチやDB）だけを除外して、**トップページ本体と直下の末端ページ**をまとめて移行します。  
これにより、末端ページごとにサブツリー実行を繰り返す手間を省けます。同時に `--registry reports/registry.json` を指定することで、除外された子サブツリー／DBへの参照が「未解決マーカー」と `unresolved_references` に記録されます。

```bash
# まず --dry-run で対象（トップページ＋直下の末端ページのみ）を確認
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id 00001111222233334444555566667777 \
  --exclude-child-subtrees \
  --dry-run

# 本実行（新しいツリーとして作成する場合は --new-tree を併用、既存親配下なら --confluence-parent-id を指定）
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id 00001111222233334444555566667777 \
  --exclude-child-subtrees \
  --registry reports/registry.json
```

実行完了後、作成されたトップページの **Confluence ページ ID**（例: `123456789`）を確認します。

```bash
python3 -c '
import json
reg = json.load(open("reports/registry.json"))
print(reg["nodes"]["00001111222233334444555566667777"]["confluence_id"])
'
```

---

### Step 2: 最初のサブツリー（サブツリー A）を移行する

同じ `--registry reports/registry.json` を指定してサブツリー A を移行します。`--confluence-parent-id` は省略しても **ZIP 上の親ノード（Step 1 で移行したトップページ）をレジストリまたは Confluence タイトル一致で自動検索してデフォルト設定**します（明示的に別親へ配置したい場合のみ `--confluence-parent-id` を指定してください）。

```bash
# まず --dry-run で件数・集約内訳・自動設定される親ページを確認
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id aaaa1111222233334444555566667777 \
  --registry reports/registry.json \
  --aggregate-row-subpages \
  --dry-run

# 本実行（--confluence-parent-id 省略で自動的にトップページ配下へ配置）
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id aaaa1111222233334444555566667777 \
  --aggregate-row-subpages \
  --registry reports/registry.json
```

この実行完了時に、ツールは自動的に以下を行います：
1. **順方向解決**: サブツリー A からトップページ（既移行）へのリンクを、レジストリの情報を使って即座に `<ac:link>` として解決。
2. **逆方向自動更新（方式A）**: Step 1 でトップページ側に出力されていた「サブツリー A への未解決マーカー」を検出し、Step 1 の ZIP を再指定することなく Confluence API 経由でトップページを自動更新して正規リンク／DBスマートリンクへ置換。

---

### Step 3 以降: 残りのサブツリー（サブツリー B, C...）を順次移行する

同様に、同じ `--registry reports/registry.json` を指定して残りのサブツリーを順次移行します（親ページは ZIP から自動設定されます）。

```bash
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id bbbb1111222233334444555566667777 \
  --aggregate-row-subpages \
  --registry reports/registry.json
```

- サブツリー B が **サブツリー A 内の DB のリンクドビュー（Board / Gallery / Group by など）** を参照している場合：
  - レジストリ上のサブツリー A の DB（`confluence_id`）に対して不足ビューを動的作成し、`?savedViewId=...` 付きで埋め込みます。
- サブツリー A が **サブツリー B 内のページや DB** を参照していて未解決だった場合：
  - サブツリー B の移行完了時に、サブツリー A の該当 Confluence ページが自動的に事後更新されます。

> [!TIP]
> さらに細かい単位（第2階層の特定ページ配下など）に分割したい場合も、親となる Confluence ページの ID を `--confluence-parent-id` に指定すれば同じ手順で入れ子配置できます。

### 複数のサブツリーを 1 回のコマンドでまとめて移行する

`--subtree-id` には複数の ID／タイトルを同時に指定できます（スペース区切り・カンマ区切り・オプションの複数回指定のいずれにも対応）。

```bash
# スペース区切りで複数指定
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id aaaa1111222233334444555566667777 bbbb1111222233334444555566667777 \
  --aggregate-row-subpages \
  --registry reports/registry.json

# カンマ区切りや複数回指定も可能
.venv/bin/python migrate.py \
  --zip export.zip \
  --subtree-id aaaa1111222233334444555566667777,bbbb1111222233334444555566667777 \
  --registry reports/registry.json
```

- 仮想コンテナページは Confluence 上に作成されず、各サブツリーのルートがそれぞれの ZIP 上の親ノード（または `--confluence-parent-id`）配下へ直接作成されます。
- 指定した ID 同士に親子関係（片方がもう片方の配下）がある場合は自動で親側へ統合され、重複移行を防ぎます。
- 複数サブツリー間の相互リンク・リレーションも同一の Pass 2 で一括解決されます。
- `--enrich-via-api` を併用した場合、API 補完対象も `--subtree-id`（および `--exclude-child-subtrees`）で絞られた範囲のみに限定され、スコープ別の API 補完キャッシュ（`.notion_mig_step1_enriched_cache_*.pkl`）も自動で再利用されます。

### 残りの未移行要素をすべて一括移行したい場合（`--only-unmigrated`）

個別に `--subtree-id` を指定する代わりに、**まだ移行されていない残りのサブツリー／ページを 1 回のコマンドでまとめて移行**することも可能です：

```bash
# まず --dry-run で「未移行の残り件数」だけが表示されることを確認
.venv/bin/python migrate.py \
  --zip export.zip \
  --registry reports/registry.json \
  --only-unmigrated \
  --aggregate-row-subpages \
  --dry-run

# 本実行（移行済みノードはスキップし、未移行要素のみを既存親ページ配下へ作成＋過去ページの未解決リンクも自動解決）
.venv/bin/python migrate.py \
  --zip export.zip \
  --registry reports/registry.json \
  --only-unmigrated \
  --aggregate-row-subpages
```

※ 特定のサブツリー配下だけに絞って未移行分を補完したい場合は `--subtree-id <ID>` と併用することもできます。

---

## 5. 完了確認とチェックポイント

全サブツリーの移行が完了したら、`reports/registry.json` 内の未解決参照（`unresolved_references`）が残っていないか確認します。

```bash
python3 -c '
import json
reg = json.load(open("reports/registry.json"))
print("移行済みノード数:", len(reg.get("nodes", {})))
print("事後解決済み参照数:", len(reg.get("resolved_references", [])))
print("未解決参照数:", len(reg.get("unresolved_references", [])))
for ref in reg.get("unresolved_references", []):
    print(" -", ref.get("ref_type"), ref.get("source_title"), "->", ref.get("target_raw_title") or ref.get("target_notion_id"))
'
```

### 運用上の注意
- **`project.py` を利用する場合の自動分割（`--auto-split`）**:
  - `project.py run <project_id> <group_id> --env test|prod --phase pre --auto-split` を使うと、手動で `--subtree-id` やバッチ別 `--checkpoint` を管理しなくても、1,000〜3,000 ページ単位のサブツリーバッチへ自動分割・進捗保存・レジューム実行できます（詳細は `MIGRATION_PROJECT_GUIDE.md` 参照）。
- **タイトル接頭辞（`--title-prefix`）やチェックポイント（`--checkpoint`）**:
  - 各サブツリー実行ごとに処理対象が異なるため、`--checkpoint` を使う場合はサブツリーごとに別ファイル（例: `reports/cp_sub_a.json`, `reports/cp_sub_b.json`）を指定してください。
  - `--registry` は全実行で**同一のファイルパス**（例: `reports/registry.json`）を指定し続けてください。
- **事後更新を機能させるための設定**:
  - デフォルト（`--fallback-db-view-table` なし）で実行してください。テーブルフォールバックを有効にした箇所は静的テーブルに変換されるため、後続実行での DB スマートリンク自動置換の対象になりません。

---

## 6. サブツリーの移行取り消し（ロールバック：`--rollback-subtree`）

特定のサブツリーだけを削除してやり直したい場合は、`--rollback-subtree <ID_OR_TITLE>` と `--registry` を指定します。

```bash
# まず --dry-run で削除対象ページ/DBと復元対象ページを確認
.venv/bin/python migrate.py \
  --zip export.zip \
  --rollback-subtree aaaa1111222233334444555566667777 \
  --registry reports/registry.json \
  --dry-run

# 本実行（削除には nonscope トークン CONFLUENCE_USERNAME / CONFLUENCE_API_TOKEN を使用）
.venv/bin/python migrate.py \
  --zip export.zip \
  --rollback-subtree aaaa1111222233334444555566667777 \
  --registry reports/registry.json
```

実行すると以下が自動で行われます：
1. `nonscope` トークン（`CONFLUENCE_USERNAME` / `CONFLUENCE_API_TOKEN`）を使って、対象サブツリー配下の作成済みページ・データベース・`__details`・`__subpages` を Confluence 上から削除します。
2. 他の残存ページ（トップページ等）上で対象サブツリーへ解決済みだったリンク／DBビューを、**未展開ブロック（`unresolved-start:...`〜`unresolved-end:...` マーカー付き）へ復元**します。
3. `reports/registry.json` から削除済みノードを除外し、復元した参照を `unresolved_references` へ戻すため、後から同じサブツリーを再移行すれば再び自動連結されます。
