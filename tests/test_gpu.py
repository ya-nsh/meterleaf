import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

from gpu import gpu_snapshot, readings


@patch('gpu.shutil.which', return_value='/usr/bin/nvidia-smi')
class GpuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for i, vendor in enumerate(['0x1002', '0x10de']):
            dev = self.root / f'0000:0{i}:00.0'
            dev.mkdir()
            (dev / 'vendor').write_text(vendor)
            (dev / 'boot_vga').write_text(str(i))
            card = self.root / f'card{i}'
            card.mkdir()
            (card / 'device').symlink_to(dev)
        amd = self.root / 'card0/device'
        (amd / 'gpu_busy_percent').write_text('0')
        hw = amd / 'hwmon/hwmon2'
        hw.mkdir(parents=True)
        (hw / 'temp1_input').write_text('40750')

    def test_primary_first_and_zero(self, _):
        output = '00000000:01:00.0, NVIDIA Test, 33, 50\n'
        with patch('gpu.subprocess.run', return_value=Mock(stdout=output)):
            primary, integrated = gpu_snapshot(self.root)
        self.assertEqual(readings(primary), ('33%', '50°C'))
        self.assertEqual(integrated['temp_c'], 40.75)
        self.assertEqual(readings(integrated), ('0%', '41°C'))

    def test_timeout_keeps_devices_distinct(self, _):
        with patch('gpu.subprocess.run', side_effect=subprocess.TimeoutExpired('test', 2)):
            primary, integrated = gpu_snapshot(self.root)
        self.assertEqual(readings(primary), ('—', '—'))
        self.assertEqual(integrated['name'], 'AMD Radeon')

    def test_unsupported_sensor(self, _):
        output = '00000000:01:00.0, Test, [N/A], 43\n'
        with patch('gpu.subprocess.run', return_value=Mock(stdout=output)):
            self.assertEqual(readings(gpu_snapshot(self.root)[0]), ('—', '43°C'))
