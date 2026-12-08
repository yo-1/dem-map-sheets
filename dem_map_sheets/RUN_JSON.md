# run.json 仕様（schema_version 1）

機械可読な定義は `schema/run.schema.json`（JSON Schema 2020-12）。

## 共通キー（全 run.json に必須）
| キー | 型 | 説明 |
|---|---|---|
| `schema_version` | integer | 現在 `1`。キーが無い run.json は旧形式（0 相当） |
| `qa_status` | string | 常に `"not_evaluated"`。納品合否の自動判定は行わない |
| `status` | string | `completed` / `failed` / `cancelled`（従来どおり） |
| `merge_priority` | string | `last` / `first` / `auto` |

`status` は処理の終了状態、`qa_status` は品質評価の状態で、互いに独立。
全NoData出力（`warnings` に `all_nodata_output`）でも `status=completed`・`qa_status=not_evaluated` のまま。

## completed のとき必須
`input_type, source_count, warnings, source_dems, merged_dem, target_crs, cell_size,
vertical_reference, vertical_conversion, output_nodata, work_retained`。
任意: `priority_selection, input_report, nodata_value_collisions, source_datum_label,
proj_epsg_version, terrainrgb_xyz`。

## failed / cancelled のとき
必須: `error`。任意: `failure_detail, work_dir, work_retained, work_removed_bytes,
work_retained_bytes, outputs_present`。
（algorithm 層の補正経路では最小形 `status, error, merge_priority` のみとなる場合がある。）

## 互換規則
- 既存キー・値は変更しない。追加のみ。読み手は未知キーを無視すること。
- `schema_version` を上げるのは既存キーの意味・型を変える場合のみ。

## provenance（来歴。Issue #16 PR-3）
`provenance` は completed では必須、failed/cancelled では任意（最小形の補正経路では無い場合がある）。

| キー | 説明 |
|---|---|
| `status` | `complete`（全ハッシュ取得）/ `incomplete`（一部取得不能）/ `partial`（失敗・中断のため未計算）/ `skipped`（`record_hashes=False`） |
| `hash_algorithm` | `sha256` |
| `inputs[]` | `index`, `name`（basename のみ）, `bytes`, `sha256`, `sha256_status`（`ok`/`error`/`not_computed`）, `error`（例外種別のみ） |
| `outputs[]` | `path`（run ディレクトリからの相対）, `bytes`, `sha256`, `sha256_status`, `error` |
| `environment` | 取得できた版のみ: `python, plugin, gdal, proj, numpy, qgis, pdal, commit`。取得不能な項目はキーごと省略 |

### 挙動
- **成功時のみ**ハッシュを計算。入力は処理完了後（成功確定時）に計算するため、処理中に入力が差し替えられた場合は処理時の内容と一致しない可能性がある。
- **ハッシュ失敗**（読取エラー・ファイル消失等）は run を失敗にしない。該当ファイルは `sha256=null`・`sha256_status=error`・`error=<例外種別>`、`provenance.status=incomplete`、`warnings` に `provenance_incomplete`。
- **失敗・中断時**はハッシュを計算しない（`partial`）。入力は名前・サイズのみ。生成済み出力は従来の `outputs_present`（パスとサイズ）で確認する。
- **キャンセル**はハッシュ計算中も尊重し、`status=cancelled` で記録する。
- **`record_hashes=false`**（設定キー）で省略可能（`skipped`）。サイズは記録する。
- **漏えい対策**: 入力は basename のみ（同名は `index` で区別）、出力は相対パス。環境変数値・ホスト名・ユーザー名・実行ファイルのパスは記録しない。PDAL は `pdal --version` の出力から `pdal X.Y.Z` の行だけを抽出して記録する（Windows の先頭罫線等は無視。特定できなければ `pdal` キーを省略）。

### `complete` の意味（重要）
`provenance.status=complete` は、**記録対象の範囲内で**全ハッシュが取得できたことだけを意味する。LEM/TFW 等の同梱ファイル、ZIP 展開物、TerrainRGB タイル本体は対象外のため、**納品物一式の完全照合ではない**。納品判定（`qa_status`）とも無関係である。
`run()` 後に追加される成果物（TerrainRGB の `xyz.json`）のハッシュに失敗した場合も、`provenance.status=incomplete` と `warnings` の `provenance_incomplete` を記録する。

### 初版の制約
- 対象は discover 後の主入力ファイルのみ。LEM と TFW 等の同梱ファイル、ZIP の展開物は対象外（ZIP は ZIP 自体）。
- TerrainRGB はタイル本体をハッシュせず `xyz.json` のみ。
- `run.json` 自身のハッシュは含めない。`commit` は `build_info.json` がある場合のみ。


## 共有用 run_manifest.json（独立 schema_version 1）

処理エンジンは内部記録の確定後に生成します。QGIS では XYZ を含む後処理を
終え、最終状態の内部記録を確定してから原子的に公開します。共有用 JSON は
許可した項目だけで新たに構築し、内部 run.json のキーと意味は従来どおりです。

- status は内部記録の最終状態です。completed のとき shareable は true、
  failed または cancelled のとき false です。qa_status は not_evaluated で、
  shareable が true でも納品品質の合格判定は行いません。
- 最小限の失敗記録、内部記録が存在しない場合、または安全に公開できない場合は
  共有用ファイルを生成しません。公開処理の失敗は警告し、処理状態を変更しません。
- failure_code は成功時 null、それ以外は input_mask_revival、nodata_collision、
  input_not_found、post_process_failed、cancelled、unknown の固定値です。
- 数値、固定列挙値、検証済み版・EPSG、既知の出力名とハッシュ・サイズのみを
  共有します。入力名、エラー本文、診断、PNG タイルは共有用 JSON に含みません。
  ハッシュを記録しない設定では、ハッシュ付き成果物一覧は空になります。
- 共有用ファイル自身はハッシュ対象外です。共有には今回の処理が確定した
  run_manifest.json を使用してください。
