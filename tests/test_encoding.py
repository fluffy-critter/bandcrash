"""Regression tests for failed FFmpeg conversions."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bandcrash.encoding import FFmpeg


class ConversionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / 'input.wav'
        self.source.touch()
        self.output = self.source.with_suffix('.flac')
        self.encoder = FFmpeg('ffmpeg')

    def test_failure_before_output_reports_stderr(self):
        failure = subprocess.CalledProcessError(1, 'ffmpeg', stderr=b'Unknown encoder')
        with patch('bandcrash.encoding.subprocess.run', side_effect=failure):
            with self.assertRaisesRegex(RuntimeError, 'Unknown encoder'):
                self.encoder.convert(str(self.source), str(self.output), [])
        self.assertFalse(self.output.exists())

    def test_failed_retry_keeps_previous_output(self):
        self.output.write_bytes(b'previous')
        os.utime(self.output, (1, 1))

        def fail_after_write(command, **kwargs):
            Path(command[-1]).write_bytes(b'partial')
            raise subprocess.CalledProcessError(1, command, stderr=b'Conversion failed')

        with patch('bandcrash.encoding.subprocess.run', side_effect=fail_after_write):
            with self.assertRaises(RuntimeError):
                self.encoder.convert(str(self.source), str(self.output), [])
        self.assertEqual(self.output.read_bytes(), b'previous')
        self.assertEqual(set(self.source.parent.iterdir()), {self.source, self.output})
