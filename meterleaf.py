#!/usr/bin/env python3
"""Meterleaf desktop dashboard and headless snapshot command."""
import argparse
from collections import deque
import json
from pathlib import Path
import sys
import time

from activity import Sampler
from metrics import snapshot


def size(value):
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if value < 1024 or unit == 'PiB':
            return f'{value:.0f} B' if unit == 'B' else f'{value:.1f} {unit}'
        value /= 1024


def uptime(seconds):
    hours, minutes = divmod(seconds // 60, 60)
    days, hours = divmod(hours, 24)
    return (f'{days}d ' if days else '') + f'{hours}h {minutes}m'


CSS = b"""
window, headerbar { background: #101819; color: #eff6f4; }
headerbar { border: none; box-shadow: none; padding: 4px 10px; }
headerbar button { color: #eff6f4; background: #243234; border: none; }
headerbar button:hover { background: #354447; }
label { font-variant-numeric: tabular-nums; }
.panel { background: #1b2729; border: 1px solid #2b383a; border-radius: 16px; padding: 18px; }
.heading { font-size: 16px; font-weight: bold; }
.value { font-size: 29px; font-weight: bold; }
.sub { color: #b2c3c3; font-size: 13px; }
.mint { color: #77e4b6; }
.blue { color: #91beff; }
progressbar trough, progressbar progress { min-height: 8px; border-radius: 5px; border: none; }
progressbar trough { background: #354447; }
.mint progress { background: #77e4b6; }
.blue progress { background: #91beff; }
"""


def desktop(path):
    import gi
    gi.require_version('Gtk', '4.0')
    from gi.repository import Gtk, GLib, Gdk

    def label(text='', style='sub'):
        return Gtk.Label(label=text, xalign=0, css_classes=style.split())

    def row(left, right):
        box = Gtk.Box(spacing=12)
        left.set_hexpand(True)
        box.append(left)
        box.append(right)
        return box

    def panel():
        return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                       css_classes=['panel'])

    class Capacity:
        def __init__(self, name, accent):
            self.box = panel()
            self.percent = label('', accent + ' heading')
            self.used = label('', 'value')
            self.bar = Gtk.ProgressBar(css_classes=[accent])
            self.detail = label()
            self.box.append(row(label(name, 'heading'), self.percent))
            for widget in (self.used, self.bar, self.detail):
                self.box.append(widget)

        def update(self, data, key):
            total = data[key + '_total']
            used = data[key + '_used']
            fraction = used / total if total else 0
            self.percent.set_text(f'{fraction:.0%}' if total else '—')
            self.used.set_text(size(used))
            self.bar.set_fraction(fraction)
            self.detail.set_text(f"{size(data[key + '_available'])} available of {size(total)}")

    class Dashboard(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title='Meterleaf')
            self.set_default_size(620, -1)
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            header = Gtk.HeaderBar()
            header.set_title_widget(label('Meterleaf', 'heading'))
            icon = Gtk.Image.new_from_file(str(Path(__file__).with_name('meterleaf.svg')))
            icon.set_pixel_size(28)
            header.pack_start(icon)
            self.pause = Gtk.ToggleButton(icon_name='media-playback-pause-symbolic',
                                          tooltip_text='Pause updates')
            self.pause.connect('toggled', self.toggle)
            header.pack_end(self.pause)
            self.set_titlebar(header)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                           margin_start=20, margin_end=20, margin_bottom=18, margin_top=8)
            self.set_child(body)
            self.ram = Capacity('Memory used', 'mint')
            self.disk = Capacity('Storage used', 'blue')
            self.disk.box.set_tooltip_text(f'Filesystem containing {path}. Available space excludes reserved blocks.')
            cards = Gtk.Box(homogeneous=True, spacing=14)
            cards.append(self.ram.box)
            cards.append(self.disk.box)
            body.append(cards)

            self.history = deque(maxlen=60)
            self.cpu = label('', 'heading mint')
            self.chart = Gtk.DrawingArea(content_height=84)
            self.chart.set_draw_func(self.draw)
            cpu_box = panel()
            cpu_box.append(row(label('CPU usage', 'heading'), self.cpu))
            cpu_box.append(self.chart)
            self.swap = label()
            cpu_box.append(row(label('Last 60 samples'), self.swap))
            body.append(cpu_box)

            network = panel()
            network.append(row(label('Network', 'heading'), label('Interface totals')))
            network.set_tooltip_text('All interfaces except loopback. Virtual adapters can count traffic twice.')
            self.transfer = {}
            for key, title, color in [('rx', '↓  Download', 'mint'), ('tx', '↑  Upload', 'blue')]:
                rate, total = label('', 'heading'), label()
                self.transfer[key] = rate, total
                name = label(title, color)
                name.set_width_chars(14)
                line = Gtk.Box(spacing=12)
                line.append(name)
                line.append(row(rate, total))
                line.set_hexpand(True)
                network.append(line)
            body.append(network)
            self.status = label('', 'mint')
            self.boot = label()
            body.append(row(self.status, self.boot))
            self.sampler = Sampler()
            self.tick()
            self.timer = GLib.timeout_add(1000, self.tick)
            self.connect('close-request', self.close_timer)

        def close_timer(self, *_):
            GLib.source_remove(self.timer)
            return False

        def toggle(self, button):
            paused = button.get_active()
            button.set_icon_name('media-playback-start-symbolic' if paused else 'media-playback-pause-symbolic')
            button.set_tooltip_text('Resume updates' if paused else 'Pause updates')
            if paused:
                self.status.set_text('Ⅱ  Paused')
            else:
                self.sampler = Sampler()
                self.tick()

        def tick(self):
            if self.pause.get_active():
                return True
            try:
                data = snapshot(path)
                activity = self.sampler.sample()
            except (OSError, RuntimeError, ValueError) as exc:
                self.status.set_text('Update failed · retrying')
                self.status.set_tooltip_text(str(exc))
                return True
            self.status.set_text('●  Live  ·  1 s')
            self.status.set_tooltip_text(None)
            self.ram.update(data, 'ram')
            self.disk.update(data, 'disk')
            self.boot.set_text('Uptime  ' + uptime(data['uptime_seconds']))
            self.swap.set_text(f"Swap  {size(data['swap_used'])} / {size(data['swap_total'])}"
                               if data['swap_total'] else 'Swap disabled')
            cpu = activity['cpu_percent']
            self.cpu.set_text('—' if cpu is None else f'{cpu:.1f}%')
            if cpu is not None:
                self.history.append(cpu)
                self.chart.queue_draw()
            for key, (rate, total) in self.transfer.items():
                current = activity[key + '_rate']
                rate.set_text('—' if current is None else size(current) + '/s')
                total.set_text(size(activity[key + '_bytes']))
            return True

        def draw(self, area, ctx, width, height):
            ctx.set_line_width(1)
            ctx.set_source_rgb(.21, .28, .29)
            for i in range(5):
                y = .5 + (height - 1) * i / 4
                ctx.move_to(0, y)
                ctx.line_to(width, y)
            ctx.stroke()
            if not self.history:
                return
            step = (width - 4) / (self.history.maxlen - 1)
            start = width - 2 - step * (len(self.history) - 1)
            for i, value in enumerate(self.history):
                x, y = start + i * step, 3 + (height - 6) * (1 - value / 100)
                ctx.line_to(x, y)
            ctx.set_source_rgb(.47, .89, .71)
            ctx.set_line_width(2)
            ctx.stroke_preserve()
            ctx.line_to(x, height)
            ctx.line_to(start, height)
            ctx.set_source_rgba(.47, .89, .71, .14)
            ctx.fill()
            ctx.arc(x, y, 2.5, 0, 6.284)
            ctx.set_source_rgb(.47, .89, .71)
            ctx.fill()

    def activate(app):
        window = app.get_active_window() or Dashboard(app)
        window.present()

    app = Gtk.Application()
    app.connect('activate', activate)
    return app.run([])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', default='/', help='measure the filesystem containing PATH')
    parser.add_argument('--json', action='store_true', help='print one sample without GTK')
    args = parser.parse_args()
    try:
        if args.json:
            sampler = Sampler()
            sampler.sample()
            time.sleep(.5)
            print(json.dumps({**snapshot(args.path), **sampler.sample()}, indent=2))
            return 0
        snapshot(args.path)
        return desktop(args.path)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        parser.exit(1, f'meterleaf: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
