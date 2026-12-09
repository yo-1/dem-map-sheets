from io import BytesIO, StringIO, TextIOWrapper
import unittest
from unittest.mock import Mock, patch

from dem_map_sheets.engine.progress import warn_processing


class WarningFallbackTests(unittest.TestCase):
    def test_feedback_failure_writes_original_warning_to_stderr(self):
        feedback = Mock()
        feedback.pushWarning.side_effect = RuntimeError('unavailable')
        stderr = StringIO()
        with patch('dem_map_sheets.engine.progress.sys.stderr', stderr):
            warn_processing(feedback, '診断警告')
        feedback.pushWarning.assert_called_once_with('診断警告')
        self.assertEqual(stderr.getvalue(), '診断警告\n')

    def test_console_encoding_failure_uses_ascii_fallback(self):
        raw = BytesIO()
        stderr = TextIOWrapper(raw, encoding='ascii', newline='\n', write_through=True)
        with patch('dem_map_sheets.engine.progress.sys.stderr', stderr):
            warn_processing(None, '診断警告', fallback='Could not save input_report.json.')
        self.assertEqual(raw.getvalue(), b'Could not save input_report.json.\n')

    def test_closed_console_does_not_raise_a_new_error(self):
        stderr = StringIO()
        stderr.close()
        with patch('dem_map_sheets.engine.progress.sys.stderr', stderr):
            warn_processing(None, '診断警告')
