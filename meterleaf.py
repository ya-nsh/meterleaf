#!/usr/bin/env python3
"""Meterleaf desktop dashboard and headless snapshot command."""
import argparse
from collections import deque
import json
from pathlib import Path
import sys
import time

from activity import Sampler
from gpu import gpu_snapshot, readings
from metrics import cpu_temperature, snapshot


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
window, headerbar { background: #0f1319; color: #f2f5fc; font-family: Inter, "Ubuntu Sans", sans-serif; font-size: 14px; }
headerbar { border-bottom: 1px solid #29313b; box-shadow: none; padding: 7px 15px; }
button, entry, dropdown button { color: #e0e6ee; background: #242d39; border: none; box-shadow: none; border-radius: 8px; padding: 6px 12px; }
headerbar button { background: transparent; }
button:hover, button:checked, dropdown button:hover { background: #303c49; }
popover contents, popover listview, popover row { background: #202834; color: #e3ebf4; }
popover row:hover, popover row:selected { background: #354455; }
button:disabled { opacity: .46; }
button.primary { background: #79e6bc; color: #102b25; font-weight: 600; }
button.primary:hover { background: #9af7d5; }
button.linkbutton { color: #7ce6be; background: transparent; padding: 0 4px; font-size: 13px; }
button.linkbutton:hover { background: #253a39; }
.switch { background: #171e27; border: 1px solid #29333e; padding: 3px; border-radius: 11px; }
.switch button { background: transparent; color: #aab6c6; font-weight: 600; padding: 4px 15px; }
.switch button:hover { color: white; }
.switch button:checked { color: #96f2cd; background: #24403c; }
.range button { padding: 1px 8px; font-size: 12px; min-height: 22px; min-width: 24px; }
label { font-variant-numeric: tabular-nums; }
.page { padding: 20px 24px; }
.panel { background: #191f28; border: 1px solid #2b3441; border-radius: 16px; padding: 16px 19px; }
progressbar trough, progressbar progress { min-height: 5px; min-width: 0; margin: 0; border-radius: 4px; border: none; }
progressbar trough { background: #333e4a; }
progressbar progress { background: #74e6ba; }
.heading { font-size: 15px; font-weight: 600; }
.brand { font-size: 19px; font-weight: 700; margin-left: 5px; }
.headline { font-size: 23px; font-weight: 700; }
.value { font-size: 25px; font-weight: 700; }
.hero { font-size: 36px; font-weight: 700; }
.rate { font-size: 22px; font-weight: 600; }
.sub { color: #b0bece; font-size: 13px; }
.strong { font-size: 13px; font-weight: 600; }
.mono { font-family: monospace; color: #aebcd1; font-size: 13px; }
.axis { color: #94a6bc; font-size: 12px; }
.mint, .info { color: #74e6ba; }
.blue { color: #92bdff; }
.lilac { color: #bea8ff; }
.warning { color: #ffca71; }
.error { color: #ff9095; }
.live { font-size: 12px; font-weight: 600; padding: 5px 10px; border-radius: 12px; background: #17342e; color: #78e8bd; }
.pending { background: #423420; color: #ffcf82; }
separator { background: #323c46; min-width: 1px; min-height: 1px; }
.entryline { padding: 9px 0; border-top: 1px solid #2a3340; font-size: 13px; }
.entryline:hover { background: #222b37; }
.empty { padding: 24px; color: #b0bece; }
.columnhead { padding-top: 10px; }
"""

COLORS = {'mint': (.41, .89, .71), 'blue': (.59, .73, 1), 'lilac': (.76, .67, 1)}


def desktop(path, tray=False):
    from concurrent.futures import ThreadPoolExecutor
    import cairo
    import math
    import gi
    gi.require_version('Gtk', '4.0')
    from gi.repository import Gtk, GLib, Gdk, Pango

    from indicator import Indicator
    from views import Logs, Processes, clear, event_row, record
    from eventlog import EventLog

    def selector(names, callback, small=False):
        group = Gtk.Box(css_classes=['switch', 'range'] if small else ['switch'],
                        valign=Gtk.Align.CENTER)
        first = None
        for index, name in enumerate(names):
            button = Gtk.ToggleButton(label=name)
            if first:
                button.set_group(first)
            else:
                first = button
                first.set_active(True)
            button.connect('toggled', lambda btn, i=index: callback(i) if btn.get_active() else None)
            group.append(button)
        return group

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
            self.available = label('', 'strong ' + accent)
            summary.append(self.available)
            content = row(summary, gauge)
            content.set_valign(Gtk.Align.CENTER)
            content.set_vexpand(True)
            self.box.append(content)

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
            self.available.set_text(size(data[key + '_available']) + ' available')
            self.ring.queue_draw()

    class Dashboard(Gtk.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title='Meterleaf')
            self.set_default_size(1010, 850)
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            header = Gtk.HeaderBar()
            self.nav = selector(['Overview', 'Processes', 'Logs'], self.navigate)
            header.set_title_widget(self.nav)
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
            self.log = EventLog()
            self.log.add('Info', 'Monitor', 'Session started · sampling every second')
            self.failed = False
            self.latest = None
            self.stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
            self.set_child(self.stack)
            self.logs = Logs(self.log)
            self.processes = Processes(size)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, css_classes=['page'])
            self.stack.add_named(Gtk.ScrolledWindow(child=body, min_content_width=720), 'Overview')
            self.stack.add_named(self.processes, 'Processes')
            self.stack.add_named(self.logs, 'Logs')
            self.boot = label()
            self.swap = label()
            details = Gtk.Box(spacing=18)
            details.append(self.swap)
            details.append(self.boot)
            body.append(row(label('System overview', 'headline'), details))
            top = Gtk.Box(spacing=14)
            body.append(top)
            self.history = deque(maxlen=900)
            self.window_size = 60
            self.temp_c = None
            self.temperature = label('—', 'heading warning')
            self.temperature.set_tooltip_text('CPU temperature reported by Linux')
            self.cpu = label('—', 'hero')
            self.stats = label()
            self.chart = Gtk.DrawingArea(content_height=108, hexpand=True, vexpand=True)
            self.chart.set_draw_func(self.draw, self.history, 'mint', True)
            cpu_box = panel()
            cpu_box.set_hexpand(True)
            self.range = selector(['1m', '5m', '15m'], self.set_range, True)
            cpu_title = title('CPU usage', 'utilities-system-monitor-symbolic', 'mint')
            cpu_title.append(self.temperature)
            cpu_box.append(row(cpu_title, self.range))
            cpu_box.append(row(self.cpu, self.stats))
            plot = Gtk.Box(spacing=10)
            scale = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            for value, align in [('100%', 0), ('50%', .5), ('0%', 1)]:
                mark = label(value, 'axis')
                mark.set_xalign(1)
                mark.set_yalign(align)
                mark.set_vexpand(True)
                scale.append(mark)
            plot.append(scale)
            plot.append(self.chart)
            cpu_box.append(plot)
            self.span = label('', 'axis')
            cpu_box.append(row(self.span, label('Latest', 'axis')))
            top.append(cpu_box)
            cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, homogeneous=True, spacing=14)
            cards.set_size_request(328, -1)
            theme = Gtk.IconTheme.get_for_display(self.get_display())
            icon_name = 'memory-symbolic' if theme.has_icon('memory-symbolic') else 'media-flash-symbolic'
            self.ram = Capacity('Memory', icon_name, 'blue')
            self.disk = Capacity('Storage', 'drive-harddisk-symbolic', 'lilac')
            self.disk.box.set_tooltip_text(f'Filesystem containing {path}. Available space excludes reserved blocks.')
            cards.append(self.ram.box)
            cards.append(self.disk.box)
            cards.set_hexpand(False)
            top.append(cards)

            self.gpus = []
            self.gpu_widgets = []
            self.gpu_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                                     css_classes=['panel'], visible=False)
            body.append(self.gpu_panel)
            self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='gpu')
            self.gpu_task = None
            self.closing = False

            network = Gtk.Box(spacing=14, homogeneous=True)
            network.set_tooltip_text('Last 60 samples, independently scaled. Virtual adapters can count traffic twice.')
            self.transfer = {}
            for key, name, color in [('rx', 'Download', 'blue'), ('tx', 'Upload', 'lilac')]:
                direction = 'down' if key == 'rx' else 'up'
                info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
                info.append(title(name, f'go-{direction}-symbolic', color))
                rate, total = label('—', 'rate'), label()
                info.append(rate)
                info.append(total)
                samples = deque(maxlen=60)
                graph = Gtk.DrawingArea(content_width=90, content_height=60,
                                        valign=Gtk.Align.CENTER, hexpand=True)
                graph.set_draw_func(self.draw, samples, color, False)
                self.transfer[key] = rate, total, samples, graph
                column = Gtk.Box(spacing=20, css_classes=['panel'])
                info.set_size_request(160, -1)
                column.append(info)
                column.append(graph)
                network.append(column)
            body.append(network)
            recent = panel()
            more = Gtk.Button(label='View all logs  →', css_classes=['linkbutton'])
            more.connect('clicked', self.show_recent)
            recent.append(row(title('Recent activity', 'view-list-symbolic', 'mint'), more))
            self.preview = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            recent.append(self.preview)
            body.append(recent)
            self.indicator = None
            self.sampler = Sampler()
            self.tick()
            self.timer = GLib.timeout_add(1000, self.tick)
            self.connect('close-request', self.close_requested)
            app.connect('shutdown', self.shutdown)
            if path == '/' and app.get_dbus_connection():
                self.indicator = Indicator(app.get_dbus_connection(), self)
                if tray:
                    GLib.timeout_add_seconds(12, self.check_host)

        def check_host(self):
            if not self.indicator.ready:
                self.present()
            return False

        def close_requested(self, *_):
            if self.indicator and self.indicator.ready:
                self.hide()
                return True
            return False

        def show_recent(self, *_):
            self.logs.source.set_selected(0)
            self.logs.choice.set_selected(0)
            self.logs.search.set_text('')
            self.logs.reset()
            self.nav.get_last_child().set_active(True)

        def navigate(self, index):
            self.stack.set_visible_child_name(['Overview', 'Processes', 'Logs'][index])
            if index == 1 and not self.pause.get_active():
                self.processes.reset_sampler()
                self.read_processes()
            self.events()

        def read_processes(self):
            try:
                self.processes.poll()
            except OSError as exc:
                self.log.add('Error', 'Processes', exc.strerror or 'Cannot read process list')

        def events(self):
            if self.latest is not self.log.entries[0]:
                self.latest = self.log.entries[0]
                clear(self.preview)
                for entry in list(self.log.entries)[:3]:
                    self.preview.append(event_row(record(entry, compact=True), True))
            if self.stack.get_visible_child_name() == 'Logs':
                self.logs.poll()

        def set_range(self, index):
            self.window_size = [60, 300, 900][index]
            self.update_chart()

        def update_chart(self):
            samples = list(self.history)[-self.window_size:]
            self.span.set_text(f'{len(samples)} of {self.window_size} samples')
            if samples:
                average = sum(samples) / len(samples)
                self.stats.set_text(f'Avg  {average:.1f}%     Peak  {max(samples):.1f}%')
            self.chart.queue_draw()

        def update_gpus(self, task):
            if self.closing or self.pause.get_active() or task is not self.gpu_task:
                return False
            self.gpu_task = None
            try:
                self.gpus = task.result()
            except OSError:
                self.gpus = []
            if len(self.gpu_widgets) != len(self.gpus):
                clear(self.gpu_panel)
                self.gpu_widgets.clear()
                for _ in self.gpus:
                    line = Gtk.Box(spacing=16)
                    name = label('', 'strong')
                    name.set_ellipsize(Pango.EllipsizeMode.END)
                    name.set_size_request(230, -1)
                    bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
                    load = label('', 'heading mint')
                    heat = label('', 'heading warning')
                    for field in [load, heat]:
                        field.set_width_chars(6)
                        field.set_xalign(1)
                    for widget in [name, bar, load, heat]:
                        line.append(widget)
                    self.gpu_panel.append(line)
                    self.gpu_widgets.append((name, bar, load, heat))
            self.gpu_panel.set_visible(bool(self.gpus))
            for gpu, (name, bar, load, heat) in zip(self.gpus, self.gpu_widgets):
                name.set_text(gpu['name'])
                name.set_tooltip_text(gpu['name'])
                usage, temp = readings(gpu)
                load.set_text(usage)
                heat.set_text(temp)
                bar.set_fraction((gpu['usage_percent'] or 0) / 100)
                bar.set_sensitive(gpu['usage_percent'] is not None)
            if self.indicator:
                self.indicator.update()
            return False

        def shutdown(self, *_):
            self.closing = True
            self.worker.shutdown(wait=False, cancel_futures=True)
            if self.indicator:
                self.indicator.close()
            GLib.source_remove(self.timer)
            if self.logs.journal:
                self.logs.journal.stop()
            return False

        def toggle(self, button):
            paused = button.get_active()
            button.set_icon_name('media-playback-start-symbolic' if paused else 'media-playback-pause-symbolic')
            button.set_tooltip_text('Resume updates' if paused else 'Pause updates')
            self.log.add('Info', 'Monitor', 'Sampling paused' if paused else 'Sampling resumed')
            self.events()
            if paused:
                self.status.set_text('Paused')
                self.status.add_css_class('pending')
                if self.indicator:
                    self.indicator.update()
            else:
                self.sampler = Sampler()
                self.processes.reset_sampler()
                self.tick()

        def tick(self):
            if self.pause.get_active():
                return True
            if self.gpu_task is None or self.gpu_task.done():
                self.gpu_task = self.worker.submit(gpu_snapshot)
                self.gpu_task.add_done_callback(lambda task: GLib.idle_add(self.update_gpus, task))
            try:
                data = snapshot(path)
                activity = self.sampler.sample()
            except (OSError, RuntimeError, ValueError) as exc:
                if not self.failed:
                    self.log.add('Error', 'Monitor', f'Sampling failed · {exc}')
                    self.failed = True
                self.events()
                self.status.set_text('Retrying…')
                self.status.add_css_class('pending')
                self.status.set_tooltip_text(str(exc))
                if self.indicator:
                    self.indicator.update()
                return True
            if self.failed:
                self.log.add('Info', 'Monitor', 'Sampling recovered')
                self.failed = False
            if self.get_visible() and self.stack.get_visible_child_name() == 'Processes':
                self.read_processes()
            if activity['cpu_percent'] is not None:
                self.log.observe({**data, **activity})
            self.events()
            self.status.set_text('●  Live')
            self.status.remove_css_class('pending')
            self.status.set_tooltip_text(None)
            self.temp_c = cpu_temperature()
            self.temperature.set_text('' if self.temp_c is None else f'{self.temp_c:.1f} °C')
            self.temperature.set_visible(self.temp_c is not None)
            self.ram.update(data, 'ram')
            self.disk.update(data, 'disk')
            self.boot.set_text('Uptime  ' + uptime(data['uptime_seconds']))
            self.swap.set_text(f"Swap  {size(data['swap_used'])} / {size(data['swap_total'])}"
                               if data['swap_total'] else 'Swap disabled')
            cpu = activity['cpu_percent']
            self.cpu.set_text('—' if cpu is None else f'{cpu:.1f}%')
            if cpu is not None:
                self.history.append(cpu)
            self.update_chart()
            for key, (rate, total, samples, graph) in self.transfer.items():
                current = activity[key + '_rate']
                rate.set_text('—' if current is None else size(current) + '/s')
                total.set_text(size(activity[key + '_bytes']) + ' total')
                if current is not None:
                    samples.append(current)
                    graph.queue_draw()
            if self.indicator:
                self.indicator.update()
            return True

        def draw(self, area, ctx, width, height, samples, accent, fixed):
            count = self.window_size if fixed else samples.maxlen
            samples = list(samples)[-count:]
            top, bottom = 6, height - 6
            if fixed:
                ctx.set_line_width(1)
                ctx.set_source_rgb(.21, .25, .30)
                for i in range(5):
                    y = round(top + (bottom - top) * i / 4) + .5
                    ctx.move_to(0, y)
                    ctx.line_to(width, y)
                ctx.stroke()
                ctx.set_dash([2, 5])
                for i in range(1, 6):
                    ctx.move_to(width*i/6, top)
                    ctx.line_to(width*i/6, bottom)
                ctx.stroke()
                ctx.set_dash([])
            if not samples:
                return
            limit = 100 if fixed else max(1, max(samples))
            step = (width - 10) / (count - 1)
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
        window = app.get_active_window()
        if window:
            window.present()
            return
        window = Dashboard(app)
        if not tray or not window.indicator:
            window.present()

    app = Gtk.Application(application_id='io.github.ya_nsh.Meterleaf' if path == '/' else None)
    app.set_accels_for_action('app.quit', ['<Control>q'])
    from gi.repository import Gio
    quit_action = Gio.SimpleAction.new('quit', None)
    quit_action.connect('activate', lambda *_: app.quit())
    app.add_action(quit_action)
    app.connect('activate', activate)
    return app.run([])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', default='/', help='measure the filesystem containing PATH')
    parser.add_argument('--tray', action='store_true', help='start in the status bar on supported desktops')
    parser.add_argument('--json', action='store_true', help='print one sample without GTK')
    args = parser.parse_args()
    try:
        if args.json:
            sampler = Sampler()
            sampler.sample()
            time.sleep(.5)
            print(json.dumps({**snapshot(args.path), **sampler.sample(),
                              'cpu_temp_c': cpu_temperature(), 'gpus': gpu_snapshot()}, indent=2))
            return 0
        snapshot(args.path)
        return desktop(args.path, args.tray)
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        parser.exit(1, f'meterleaf: {exc}\n')


if __name__ == '__main__':
    sys.exit(main())
