"""QGIS lifecycle fixture tests with a mocked qgis.core module.

These tests validate ownership logic only. They do not substitute for
running QGIS-dependent integration tests in a real QGIS environment.
"""
from pathlib import Path
import runpy
import sys
import types
import unittest
from unittest import mock

from dem_map_sheets.tests import qgis_test_runtime as runtime

qgis_test_application = runtime.qgis_test_application


class Application:
    instance = None
    initQgis = None
    exitQgis = None


class Window:
    def isWidgetType(self):
        return True


class QGISRuntimeFixtureTests(unittest.TestCase):
    def setUp(self):
        self._old_owned = runtime._owned_app
        self._old_failed = runtime._init_failed
        runtime._owned_app = None
        runtime._init_failed = False

    def tearDown(self):
        runtime._owned_app = self._old_owned
        runtime._init_failed = self._old_failed

    def _qgis_modules(self, application_class, *, iface=None, qt_instance=None):
        core = types.ModuleType("qgis.core")
        core.QgsApplication = application_class
        package = types.ModuleType("qgis")
        package.core = core
        package.utils = types.SimpleNamespace(iface=iface)
        pyqt = types.ModuleType("qgis.PyQt")
        return mock.patch.dict(sys.modules, {
            "qgis": package, "qgis.core": core, "qgis.PyQt": pyqt,
            "qgis.PyQt.QtCore": types.SimpleNamespace(
                QCoreApplication=types.SimpleNamespace(instance=lambda: qt_instance)),
            "qgis.PyQt.QtWidgets": types.SimpleNamespace(QWidget=Window),
        })

    def test_existing_desktop_instance_is_never_initialized_or_closed(self):
        existing = mock.Mock(spec=Application)
        cls = Application
        iface = mock.Mock()
        iface.mainWindow.return_value = Window()
        with mock.patch.object(cls, "instance", return_value=existing), self._qgis_modules(cls, iface=iface):
            with qgis_test_application() as app:
                self.assertIs(app, existing)
        existing.initQgis.assert_not_called()
        existing.exitQgis.assert_not_called()

    def test_unknown_application_or_invalid_desktop_is_rejected(self):
        existing = mock.Mock(spec=Application)
        deleted_window = mock.Mock(spec=Window)
        deleted_window.isWidgetType.side_effect = RuntimeError("deleted")
        for application, iface in (
            (existing, None),
            (existing, mock.Mock(**{"mainWindow.return_value": None})),
            (existing, mock.Mock(**{"mainWindow.return_value": deleted_window})),
            (object(), mock.Mock(**{"mainWindow.return_value": Window()})),
        ):
            with self.subTest(iface=iface), mock.patch.object(
                    Application, "instance", return_value=application), self._qgis_modules(Application, iface=iface):
                with self.assertRaisesRegex(RuntimeError, "Unknown or unavailable"):
                    with qgis_test_application():
                        self.fail("unconfirmed application was borrowed")
        self.assertIsNone(runtime._owned_app)

    def test_qt_only_process_does_not_create_qgis_application(self):
        cls = mock.Mock()
        cls.instance.return_value = None
        with self._qgis_modules(cls, qt_instance=object()):
            with self.assertRaisesRegex(RuntimeError, "existing Qt application"):
                with qgis_test_application():
                    self.fail("created a second application")
        cls.assert_not_called()

    def test_changed_owned_singleton_is_rejected(self):
        runtime._owned_app = mock.Mock()
        cls = mock.Mock()
        cls.instance.return_value = object()
        with self._qgis_modules(cls):
            with self.assertRaisesRegex(RuntimeError, "singleton changed"):
                with qgis_test_application():
                    self.fail("replaced a previously owned application")
        cls.assert_not_called()

    def test_processing_validation_rejects_missing_algorithm_before_invocation(self):
        cls = mock.Mock()
        registry = cls.processingRegistry.return_value
        registry.algorithmById.return_value = None
        processing = mock.Mock()
        osgeo = types.SimpleNamespace(gdal=mock.Mock())
        version = types.SimpleNamespace(VERSION="0.2.1-rc4")
        script = Path(__file__).resolve().parents[2] / "validation" / "qgis_processing_check.py"
        with self._qgis_modules(cls), mock.patch.dict(sys.modules, {
                "processing": processing, "osgeo": osgeo, "dem_map_sheets.version": version}):
            sys.modules["qgis.core"].Qgis = mock.Mock()
            with self.assertRaisesRegex(RuntimeError, "demmapsheets:create"):
                runpy.run_path(str(script))
        registry.algorithmById.assert_called_once_with("demmapsheets:create")
        processing.run.assert_not_called()

    def test_standalone_instance_is_kept_alive_and_reused(self):
        created = mock.Mock()
        cls = mock.Mock(return_value=created)
        cls.instance.return_value = None
        with self._qgis_modules(cls):
            with qgis_test_application() as app:
                self.assertIs(app, created)
                created.initQgis.assert_called_once_with()
                created.exitQgis.assert_not_called()
        cls.assert_called_once_with([], False)
        created.exitQgis.assert_not_called()
        self.assertIs(runtime._owned_app, created)
        cls.instance.return_value = created
        with self._qgis_modules(cls):
            with qgis_test_application() as app:
                self.assertIs(app, created)
        created.initQgis.assert_called_once_with()

    def test_owned_instance_stays_alive_on_test_exception(self):
        created = mock.Mock()
        cls = mock.Mock(return_value=created)
        cls.instance.return_value = None
        with self._qgis_modules(cls):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                with qgis_test_application():
                    raise RuntimeError("test failure")
        created.exitQgis.assert_not_called()

    def test_init_failure_blocks_reuse(self):
        created = mock.Mock()
        created.initQgis.side_effect = RuntimeError("init failed")
        cls = mock.Mock(return_value=created)
        cls.instance.return_value = None
        with self._qgis_modules(cls):
            with self.assertRaisesRegex(RuntimeError, "init failed"):
                with qgis_test_application():
                    pass
            with self.assertRaisesRegex(RuntimeError, "previously failed"):
                with qgis_test_application():
                    pass
        created.exitQgis.assert_not_called()


if __name__ == "__main__":
    unittest.main()
