"""Exercise menu actions without touching the desktop session."""
import unittest
from unittest.mock import Mock, patch

try:
    from indicator import Indicator, Gio, V
except ImportError:
    Indicator = None


@unittest.skipIf(Indicator is None, 'PyGObject is optional on headless systems')
class IndicatorTests(unittest.TestCase):
    def setUp(self):
        self.window = w = Mock()
        w.get_visible.return_value = False
        w.pause.get_active.return_value = False
        w.failed = False
        w.temp_c = None
        w.gpus = []
        w.transfer = {'rx': [Mock()], 'tx': [Mock()]}
        for widget in (w.cpu, w.ram.percent, w.ram.available, w.disk.available,
                       w.transfer['rx'][0], w.transfer['tx'][0]):
            widget.get_text.return_value = '31%'
        self.bus = Mock()
        with patch.object(Gio, 'bus_watch_name_on_connection'):
            self.tray = Indicator(self.bus, w)

    def invoke(self, method, args):
        invocation = Mock()
        self.tray.call(self.bus, '', '', '', method, args, invocation)
        return invocation.return_value.call_args.args[0]

    def click(self, key):
        self.invoke('Event', V('(isvu)', (key, 'clicked', V('i', 0), 0)))

    def test_temperature(self):
        item = self.tray.properties['org.kde.StatusNotifierItem']
        self.assertEqual(item['XAyatanaLabel'].unpack(), 'RAM 31%')
        self.window.temp_c = 46.75
        self.tray.update()
        self.assertEqual(item['XAyatanaLabel'].unpack(), 'RAM 31%  ·  CPU 47°C')
        self.assertIn('46.8 °C', self.tray.items[2]['label'].unpack())
        self.window.temp_c = None
        self.tray.update()
        self.assertNotIn('°C', item['XAyatanaLabel'].unpack())

    def test_gpu_label_and_menu(self):
        self.window.gpus = [dict(name='First', usage_percent=30, temp_c=44),
                            dict(name='Second', usage_percent=0, temp_c=39)]
        self.tray.update()
        item = self.tray.properties['org.kde.StatusNotifierItem']
        self.assertEqual(item['XAyatanaLabel'].unpack(), 'RAM 31%  ·  GPU 30% 44°C')
        self.assertIn('Second', self.tray.items[10]['label'].unpack())
        self.window.gpus = []
        self.tray.update()
        self.assertFalse(self.tray.items[9]['visible'].unpack())

    def test_menu(self):
        _, root = self.invoke('GetLayout', V('(iias)', (0, -1, []))).unpack()
        self.assertEqual(root[2][0][1]['label'], 'Show dashboard')
        self.assertFalse(root[2][1][1]['enabled'])
        self.click(1)
        self.window.present.assert_called_once()
        self.window.get_visible.return_value = True
        self.invoke('SecondaryActivate', V('(ii)', (0, 0)))
        self.window.hide.assert_called_once()

    def test_pause_and_quit(self):
        self.click(7)
        self.window.pause.set_active.assert_called_once_with(True)
        self.window.pause.get_active.return_value = True
        self.tray.update()
        self.assertEqual(self.tray.items[7]['label'].unpack(), 'Resume monitoring')
        self.click(8)
        self.window.get_application.return_value.quit.assert_called_once()

    def test_watcher_restart(self):
        self.tray.appeared(self.bus, 'watcher', ':1.42')
        callback = self.bus.call.call_args.args[-1]
        self.tray.vanished()
        callback(self.bus, Mock())
        self.assertFalse(self.tray.ready)
        self.tray.appeared(self.bus, 'watcher', ':1.43')
        self.bus.call.call_args.args[-1](self.bus, Mock())
        self.assertTrue(self.tray.ready)
