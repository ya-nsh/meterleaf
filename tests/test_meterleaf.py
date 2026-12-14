import json
from pathlib import Path
import subprocess
import sys
import unittest

from meterleaf import size, uptime


class DashboardTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(size(0), '0 B')
        self.assertEqual(size(1024), '1.0 KiB')
        self.assertEqual(size(3 * 1024**3 // 2), '1.5 GiB')
        self.assertEqual(uptime(90061), '1d 1h 1m')

    def test_headless(self):
        app = Path(__file__).resolve().parents[1] / 'meterleaf.py'
        output = subprocess.check_output([sys.executable, '-S', str(app), '--json',
                                          '--path', str(app.parent)], timeout=10)
        data = json.loads(output)
        self.assertGreater(data['disk_total'], 0)
        self.assertLessEqual(0, data['cpu_percent'])
        self.assertLessEqual(data['cpu_percent'], 100)
        self.assertGreaterEqual(data['rx_rate'], 0)
        self.assertEqual(data['ram_total'], data['ram_available'] + data['ram_used'])
