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
`nodata_collision_mode`（`stop`／`overwrite`／`skip`、Issue #67）は出力NoData衝突時の扱いの選択で、
`overwrite`／`skip` で続行した場合は `warnings` に `nodata_collision_overwritten`／
`nodata_collision_skipped` が入り、衝突の構造化記録が `nodata_value_collisions` に残る。
全NoData出力（`warnings` に `all_nodata_output`）でも `status=completed`・`qa_status=not_evaluated` のまま。

## completed のとき必須
`input_type, source_count, warnings, source_dems, merged_dem, target_crs, cell_size,
vertical_reference, vertical_conversion, output_nodata, work_retained`。
任意: `priority_selection, input_report, nodata_collision_mode, nodata_value_collisions, source_datum_label,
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

## 共有用 manifest（独立 schema_version 1）

共有ファイルは今回の実行の `shared/<run_id>/run_manifest.json` に確定します。
エンジンは内部記録の確定後、QGIS は XYZ を含む後処理と内部記録の確定後に作成します。
内部 `run.json`、エンジンの `run()` の戻り値、QGIS の `MANIFEST` の意味は従来どおりです。

- エンジンで参照を使用する場合は `run_with_publication()` の
  `(internal_record, reference)` を使います。成功した公開のみ参照を返します。
  処理が完了しても公開が失敗すると、警告を出して参照を `None` にします。
- QGIS の `SHARED_MANIFEST_REFERENCE` は今回の参照の JSON 文字列です。
  共有不可なら空文字列です。既存 `MANIFEST` は内部 `run.json` を示します。
- 参照のキーは `run_id`、`path`、`sha256`、`bytes` です。
  `run_id` は128ビット乱数由来の32桁小文字16進数です。共有ファイル内の
  `run_id` と参照は一致します。成果物の相対パスは世代フォルダーではなく
  実行ルートから解釈してください。
- 参照は当該処理結果または信頼できる提供者から取得してください。
  移送時は参照と成果物の相対配置を一緒に保ち、受け取り側で
  `verify_publication(実行ルート, 参照)` を呼び出して、世代・ハッシュ・サイズを照合します。
  この機能は共有 JSON と記載された成果物を、開いたファイルから検証します。
  ハッシュは提供者の認証には使えません。検証後に別の操作で成果物を開き直す場合は
  その操作で実体を再確認してください。
- 旧固定名の存在や JSON 内の `shareable=true`、ファイルの更新日時は、
  今回の実行の共有証跡になりません。旧固定名を検出すると削除せずに共有を拒否します。
  既存世代を再利用、上書き、自動削除しません。途中で残った世代も参照がなければ無効です。
  実行ルートはエンジンが排他的に作成するため、並行実行には別々の実行ルートが必要です。
- `status` は内部記録の最終状態です。失敗・取消の診断用 JSON には共有参照を発行せず、
  最小または未生成の内部記録からは共有 JSON を作りません。`qa_status` は
  `not_evaluated` です。失敗コードは `input_mask_revival`、`nodata_collision`、
  `input_not_found`、`post_process_failed`、`cancelled`、`unknown` の固定値です。
- 通常の結果フォルダーと同じアクセス権を継承します。新規世代内で同期した一時ファイルを
  確定し、既存の世代や公開名があれば拒否します。書込み・確定・内容照合に失敗した場合は
  共有参照を返さず、内部処理結果を保ちます。
- OSやファイルシステムを理由に共有を事前拒否しません。第三者による処理中の同時差替え、
  電源断後の耐久性、提供者の認証は保証範囲外です。
- 共有 JSON は許可リストで構築します。入力名、自由文、内部診断、PNG タイル、
  共有ファイル自身は成果物ハッシュ一覧に含めません。
- `warnings` は固定コードのみを許可リストで通します（`all_nodata_output`、
  `provenance_incomplete`、`nodata_collision_overwritten`、
  `nodata_collision_skipped`）。出力NoData衝突を `overwrite`／`skip` で続行した
  実行は、共有 JSON でも警告コードでクリーンな実行と区別できます。
  `shareable` は警告の有無によらず、完了実行では `true` のままです。
  警告コードの追加は値の追加のみのため、共有 JSON の `schema_version` は
  `1` のままです。

## 内部の入力診断（input_report.json）

入力診断は作業フォルダー内で一時保存を完了してから、直前の完全な JSON と置き換えます。
保存できない場合は警告を出し、元の処理結果・例外を保持します。
終端の保存が失敗して `status: running` が残っている場合、最新の確定結果として扱わず、
当該実行の内部 `run.json` と診断保存の警告を照合してください。
この入力診断の保存方式は内部 `run.json` のスキーマや状態の意味を変更しません。
