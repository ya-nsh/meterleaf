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
window, headerbar { background: #101419; color: #f3f6fa; font-family: Inter, "Ubuntu Sans", sans-serif; }
headerbar { border: none; box-shadow: none; padding: 5px 14px; }
headerbar button { color: #d6dee6; background: transparent; border: none; box-shadow: none; }
headerbar button:hover, headerbar button:checked { background: #303a44; }
label { font-variant-numeric: tabular-nums; }
.panel { background: #1b2129; border: 1px solid #2b333d; border-radius: 18px; padding: 19px 21px; }
.heading { font-size: 16px; font-weight: 600; }
.brand { font-size: 18px; font-weight: 700; margin-left: 5px; }
.value { font-size: 28px; font-weight: 700; }
.rate { font-size: 21px; font-weight: 600; }
.sub { color: #aebac8; font-size: 13px; }
.axis { color: #9aa9bb; font-size: 11px; }
.mint { color: #69e2b4; }
.blue { color: #96baff; }
.lilac { color: #c3abff; }
.live { font-size: 12px; font-weight: 600; padding: 5px 10px; border-radius: 12px;
        background: #17342e; color: #78e8bd; }
.pending { background: #423420; color: #ffcf82; }
separator { background: #323c46; min-width: 1px; min-height: 1px; }
"""

COLORS = {'mint': (.41, .89, .71), 'blue': (.59, .73, 1), 'lilac': (.76, .67, 1)}


def desktop(path):
    import cairo
    import math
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

    def title(name, icon, color):
        line = Gtk.Box(spacing=9)
        line.append(Gtk.Image(icon_name=icon, pixel_size=18, css_classes=[color]))
        line.append(label(name, 'heading'))
        return line

    class Capacity:
        def __init__(self, name, icon, accent):
            self.box = panel()
            self.color = COLORS[accent]
            self.fraction = 0
            self.percent = label('', 'heading ' + accent)
            self.percent.set_halign(Gtk.Align.CENTER)
            self.ring = Gtk.DrawingArea(content_width=80, content_height=80)
            self.ring.set_draw_func(self.draw)
            gauge = Gtk.Overlay(valign=Gtk.Align.CENTER)
            gauge.set_child(self.ring)
            gauge.add_overlay(self.percent)
            self.used = label('', 'value')
            self.detail = label()
            summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            summary.append(title(name, icon, accent))
            summary.append(self.used)
            summary.append(self.detail)
            self.box.append(row(summary, gauge))
            self.available = label('', 'heading ' + accent)
            self.box.append(Gtk.Separator())
            self.box.append(row(label('Available'), self.available))

        def draw(self, area, ctx, width, height):
            radius = min(width, height) / 2 - 5
            ctx.translate(width / 2, height / 2)
            ctx.set_line_width(7)
            ctx.set_source_rgb(.20, .24, .29)
            ctx.arc(0, 0, radius, 0, math.tau)
            ctx.stroke()
            if self.fraction:
                ctx.set_line_cap(cairo.LINE_CAP_ROUND)
                ctx.set_source_rgb(*self.color)
                ctx.arc(0, 0, radius, -math.pi/2, math.tau * self.fraction - math.pi/2)
                ctx.stroke()

        def update(self, data, key):
            total = data[key + '_total']
            used = data[key + '_used']
            self.fraction = used / total if total else 0
            self.percent.set_text(f'{self.fraction:.0%}' if total else '—')
            self.used.set_text(size(used))
            self.detail.set_text(f'used of {size(total)}')
            self.available.set_text(size(data[key + '_available']))
            self.ring.queue_draw()

    class Dashboard(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title='Meterleaf')
            self.set_default_size(700, -1)
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            header = Gtk.HeaderBar()
            header.set_title_widget(Gtk.Box())
            icon = Gtk.Image.new_from_file(str(Path(__file__).with_name('meterleaf.svg')))
            icon.set_pixel_size(28)
            header.pack_start(icon)
            header.pack_start(label('Meterleaf', 'brand'))
            self.status = label('', 'live')
            self.status.set_valign(Gtk.Align.CENTER)
            self.pause = Gtk.ToggleButton(icon_name='media-playback-pause-symbolic',
                                          tooltip_text='Pause updates')
            self.pause.connect('toggled', self.toggle)
            header.pack_end(self.pause)
            header.pack_end(self.status)
            self.set_titlebar(header)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14,
                           margin_start=20, margin_end=20, margin_bottom=18, margin_top=8)
            self.set_child(body)
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            memory_icon = 'memory-symbolic' if theme.has_icon('memory-symbolic') else 'media-flash-symbolic'
            self.ram = Capacity('Memory', memory_icon, 'mint')
            self.disk = Capacity('Storage', 'drive-harddisk-symbolic', 'blue')
            self.disk.box.set_tooltip_text(f'Filesystem containing {path}. Available space excludes reserved blocks.')
            cards = Gtk.Box(homogeneous=True, spacing=14)
            cards.append(self.ram.box)
            cards.append(self.disk.box)
            body.append(cards)

            self.history = deque(maxlen=60)
            self.cpu = label('', 'value lilac')
            self.stats = label()
            self.chart = Gtk.DrawingArea(content_height=108, hexpand=True, vexpand=True)
            self.chart.set_draw_func(self.draw, self.history, 'lilac', True)
            cpu_box = panel()
            cpu_box.append(row(title('CPU usage', 'utilities-system-monitor-symbolic', 'lilac'), self.cpu))
            plot = Gtk.Box(spacing=10)
            scale = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            for text, align in [('100%', 0), ('50%', .5), ('0%', 1)]:
                mark = label(text, 'axis')
                mark.set_xalign(1)
                mark.set_yalign(align)
                mark.set_vexpand(True)
                scale.append(mark)
            plot.append(scale)
            plot.append(self.chart)
            cpu_box.append(plot)
            cpu_box.append(row(label('Last 60 samples'), self.stats))
            body.append(cpu_box)

            network = panel()
            network.set_tooltip_text('All interfaces except loopback. Graphs scale independently. Virtual adapters can count traffic twice.')
            columns = Gtk.Box(spacing=20)
            self.transfer = {}
            labels = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            for key, name, color in [('rx', 'Download', 'mint'), ('tx', 'Upload', 'blue')]:
                if key == 'tx':
                    columns.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
                direction = 'down' if key == 'rx' else 'up'
                info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
                info.append(title(name, f'go-{direction}-symbolic', color))
                rate, total = label('', 'rate'), label()
                info.append(rate)
                info.append(total)
                samples = deque(maxlen=60)
                graph = Gtk.DrawingArea(content_width=85, content_height=44,
                                        valign=Gtk.Align.CENTER)
                graph.set_draw_func(self.draw, samples, color, False)
                self.transfer[key] = rate, total, samples, graph
                labels.add_widget(info)
                column = Gtk.Box(spacing=12)
                column.append(info)
                graph.set_hexpand(True)
                column.append(graph)
                column.set_hexpand(True)
                columns.append(column)
            network.append(columns)
            body.append(network)
            self.swap = label()
            self.boot = label()
            body.append(row(self.swap, self.boot))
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
                self.status.set_text('Paused')
                self.status.add_css_class('pending')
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
                self.status.set_text('Retrying…')
                self.status.add_css_class('pending')
                self.status.set_tooltip_text(str(exc))
                return True
            self.status.set_text('●  Live')
            self.status.remove_css_class('pending')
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
                average = sum(self.history) / len(self.history)
                self.stats.set_text(f'Average  {average:.1f}%     Peak  {max(self.history):.1f}%')
            for key, (rate, total, samples, graph) in self.transfer.items():
                current = activity[key + '_rate']
                rate.set_text('—' if current is None else size(current) + '/s')
                total.set_text(size(activity[key + '_bytes']) + ' total')
                if current is not None:
                    samples.append(current)
                    graph.queue_draw()
            return True

        @staticmethod
        def draw(area, ctx, width, height, samples, accent, fixed):
            top, bottom = 6, height - 6
            if fixed:
                ctx.set_line_width(1)
                ctx.set_source_rgb(.21, .25, .30)
                for i in range(5):
                    y = round(top + (bottom - top) * i / 4) + .5
                    ctx.move_to(0, y)
                    ctx.line_to(width, y)
                ctx.stroke()
            if not samples:
                return
            limit = 100 if fixed else max(1, max(samples))
            step = (width - 10) / (samples.maxlen - 1)
            start = width - 5 - step * (len(samples) - 1)
            color = COLORS[accent]
            for i, value in enumerate(samples):
                x, y = start + i * step, bottom - (bottom - top) * value / limit
                ctx.line_to(x, y)
            ctx.set_source_rgb(*color)
            ctx.set_line_width(2 if fixed else 1.5)
            ctx.set_line_join(cairo.LINE_JOIN_ROUND)
            ctx.stroke_preserve()
            ctx.line_to(x, bottom)
            ctx.line_to(start, bottom)
            gradient = cairo.LinearGradient(0, top, 0, bottom)
            gradient.add_color_stop_rgba(0, *color, .38)
            gradient.add_color_stop_rgba(1, *color, .02)
            ctx.set_source(gradient)
            ctx.fill()
            ctx.arc(x, y, 5 if fixed else 3, 0, math.tau)
            ctx.set_source_rgba(*color, .25)
            ctx.fill()
            ctx.arc(x, y, 3 if fixed else 1.5, 0, math.tau)
            ctx.set_source_rgb(*color)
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
