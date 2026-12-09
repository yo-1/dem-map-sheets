# DEM Map Sheets

QGIS 3.44〜3.99向けのDEM作成・統合・TerrainRGB XYZプラグイン。GPL-3.0-only。

現在の公開版：0.3.0。次期候補版は 0.3.1（未公開）。公開版の配布ZIPは GitHub Release v0.3.0（https://github.com/yo-1/dem-map-sheets/releases/tag/v0.3.0）に添付され、QGIS公式プラグインリポジトリでも公開されています。

操作説明は dem_map_sheets/README.md、検証状況は validation/TEST_RECORD.md を参照してください。

## NoData仕様（v0.3.1候補の仕様）

出力DEMのNoData値は設定可能になりました（パラメータ `OUTPUT_NODATA`／設定キー `output_nodata`、既定 -9999、Float32で正確に表せる有限値のみ）。入力側の欠測判定は入力自身の定義（バンドNoData、source_nodata、形式定義）のみで行い、値の推測はしません。NaN・±inf セルは欠測として扱われ、出力NoData値に変換されます。出力NoData値と一致する有効セルが入力にある場合は、そのセルが出力で欠測と誤認されるため、対象入力・衝突値・件数を示してエラーで停止します（警告のみで続行はしません）。詳細は dem_map_sheets/README_ja.md の「重要な注意」を参照してください。

合成データ検証は GitHub Actions（Synthetic DEM validation）で push／PR のたびに実行されており、GDAL 回転ラスタ等の回帰テスト（validation/test_gdal_edges.py）も含みます。Windows 実機での検証結果も validation/TEST_RECORD.md に記録しています。
