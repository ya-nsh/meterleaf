from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from metrics import cpu_temperature


class TemperatureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def sensor(self, directory, **fields):
        folder = self.root / directory
        folder.mkdir(parents=True, exist_ok=True)
        for key, value in fields.items():
            (folder / key).write_text(str(value))

    def test_control_over_chiplet(self):
        self.sensor('hwmon/hwmon4', name='k10temp', temp1_label='Tctl',
                    temp1_input=45375, temp3_label='Tccd1', temp3_input=48250)
        self.assertEqual(cpu_temperature(self.root), 45.375)

    def test_hottest_package(self):
        for i in (1, 2):
            self.sensor(f'hwmon/hwmon{i}', name='coretemp', temp1_label=f'Package id {i}',
                        temp1_input=41000+i*1000, temp2_label='Core 2', temp2_input=60000)
        self.assertEqual(cpu_temperature(self.root), 43)

    def test_fallback(self):
        self.sensor('thermal/thermal_zone0', type='acpitz', temp=30000)
        self.sensor('hwmon/hwmon1', name='amdgpu', temp1_label='Tctl', temp1_input=45000)
        self.assertIsNone(cpu_temperature(self.root))
        self.sensor('thermal/thermal_zone1', type='cpu-thermal', temp=52200)
        self.assertEqual(cpu_temperature(self.root), 52.2)
        for invalid in ['invalid', 999000]:
            self.sensor('thermal/thermal_zone1', temp=invalid)
            self.assertIsNone(cpu_temperature(self.root))
