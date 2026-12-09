import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dem_map_sheets.engine import diagnostic_save


class DiagnosticSaveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / 'work'
        self.root.mkdir()
        self.identity = diagnostic_save.directory_identity(self.root)
        self.target = self.root / 'input_report.json'

    def save(self, status):
        diagnostic_save.save_snapshot(self.root, self.identity, {'status': status})

    def test_completed_snapshot_replaces_running(self):
        self.save('running')
        self.save('completed')
        self.assertEqual(json.loads(self.target.read_bytes()), {'status': 'completed'})
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_replace_failure_preserves_existing_snapshot(self):
        self.save('running')
        before = self.target.read_bytes()
        with patch.object(diagnostic_save.os, 'replace', side_effect=PermissionError('denied')):
            with self.assertRaisesRegex(PermissionError, 'denied'):
                self.save('failed')
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(list(self.root.iterdir()), [self.target])

    def test_replaced_directory_is_never_used(self):
        self.save('running')
        previous = self.root.rename(self.parent / 'previous')
        self.root.mkdir()
        self.target.write_bytes(b'existing external data')
        with self.assertRaises(OSError):
            self.save('failed')
        self.assertEqual(self.target.read_bytes(), b'existing external data')
        self.assertEqual(json.loads((previous / self.target.name).read_bytes()), {'status': 'running'})
