# QGIS-dependent test execution — Issue #31

## Scope

This runbook applies to DEM Map Sheets tests. It does not modify the product's DEM, mask, or NoData processing logic. A successful test discovery is **not** proof that QGIS-dependent tests ran.

## Runtime matrix

| Runtime | QGIS lifecycle | Allowed scope |
|---|---|---|
| Python without importable `qgis.core` | No QGIS initialization | QGIS-free tests; QGIS-dependent tests are skipped, not passed |
| Separate process with QGIS Python bindings | The shared fixture owns a newly created `QgsApplication` | Full suite only after verifying QGIS/Processing/GDAL are importable |
| Already-running QGIS Desktop / Dev Probe | Reuse `QgsApplication.instance()`; never initialize or exit it | Individual test module or focused test only |

An existing application is borrowed only when it is a QgsApplication
and a live QWidget is available from qgis.utils.iface.mainWindow().
Keep external standalone hosts and Qt-only sessions in separate processes.
A registry check for demmapsheets:create applies to the two Desktop
validation entry points. The common fixture does not configure Processing
or require any particular provider registration.

## Commands and reporting

In a separate process with the correct QGIS environment, run from the repository root. Set `PYTHONPATH` to the **parent directory of the `dem_map_sheets` package** (for an installed QGIS plugin, this is the `plugins` directory). On Windows, use the matching QGIS environment launcher (`python-qgis-ltr.bat`) rather than an unrelated Python interpreter. `tests` has no `__init__.py`: do **not** use `discover(..., top_level_dir='.')`; use `-s dem_map_sheets/tests` as below:

```sh
python -c "from qgis.core import Qgis; from osgeo import gdal; import sys; print('QGIS', Qgis.QGIS_VERSION, 'GDAL', gdal.VersionInfo('--version'), 'Python', sys.version)"
python -m unittest discover -s dem_map_sheets/tests -p test_qgis_init_guard.py -v
python -m unittest discover -s dem_map_sheets/tests -p test_algorithm_failure_record.py -v
python -m unittest discover -s dem_map_sheets/tests -p 'test_*.py' -v  # separate process only
```

Run the full suite in a **separate process**, using the repository's documented test command and its required dependencies. Do not repeatedly reload the full suite inside QGIS Desktop.

Record: execution location (Desktop or separate process), full command, QGIS/GDAL/Python versions, test count, pass/fail/error/skip counts, and logs. The three `test_algorithm_failure_record` tests **must actually execute** before being counted as passing; `QGIS is not available` means unverified.

## Known limitations

- The AST guard scans Python files under `dem_map_sheets/tests/` and `validation/`. It checks direct and qualified `QgsApplication(...)`, `initQgis()`, and `exitQgis()` calls, plus unambiguous constructor aliases imported from `qgis.core`. The only exempt file is `dem_map_sheets/tests/qgis_test_runtime.py`. Both push and pull request CI path filters include `validation/`.
- The alias check is conservative with conflicting bindings. Dynamic imports, indirect wrappers, and runtime resolution are outside the static check.
- Run `validation/qgis_processing_check.py` and `validation/qgis_settings_check.py` inside an already-running QGIS Desktop with the DEM Map Sheets plugin enabled and `demmapsheets:create` registered.
- The shared fixture was independently tested at code commit `b7e742755dd16a1dc6234dfaed52a792ed39c957` on Windows 11 / QGIS 3.44.15 Desktop and standalone, with repeated focused tests passing. Evidence: https://drive.google.com/file/d/16XrqHvhAFN1Dujkj_OpS_ZrnF_6LSzyt/view . This does not establish compatibility with all other QGIS versions.
- If `qgis.core` imports but Processing is unavailable, the focused test may error; do not reclassify it as a pass.
- A previously observed Desktop unresponsiveness after a later test-group reload has no established cause. It did not recur in the focused Windows validation; never run the entire suite inside Desktop.
