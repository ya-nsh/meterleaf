"""Searchable, bounded local logs and read-only process tables."""
from collections import deque
from datetime import datetime

from gi.repository import Gtk, Pango
from eventlog import export_csv
from journal import Journal
from processes import ProcessSampler

VERTICAL = Gtk.Orientation.VERTICAL


def text(value, style='sub', width=0):
    field = Gtk.Label(label=value, xalign=0, css_classes=style.split())
    if width:
        field.set_size_request(width, -1)
        field.set_ellipsize(Pango.EllipsizeMode.END)
        field.set_max_width_chars(1)
        field.set_tooltip_text(value)
    return field


def event_row(record, compact=False):
    clock, level, source, message = record
    line = Gtk.Box(spacing=12, css_classes=['entryline'])
    line.append(text(clock, 'mono', 78))
    line.append(text('●  ' + level, level.lower(), 90))
    line.append(text(source, 'strong', 106))
    detail = text(message, 'sub')
    detail.set_hexpand(True)
    if compact:
        detail.set_ellipsize(Pango.EllipsizeMode.END)
        detail.set_max_width_chars(1)
        detail.set_tooltip_text(message)
    else:
        detail.set_wrap(True)
        detail.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        detail.set_selectable(True)
    line.append(detail)
    return line


def record(entry, compact=False):
    message = entry.preview if compact and entry.preview else entry.message
    return entry.time, entry.level, entry.source, message


def clear(box):
    while box.get_first_child():
        box.remove(box.get_first_child())


def dropdown(values):
    return Gtk.DropDown.new_from_strings(values)


class Table(Gtk.Box):
    """Page results so that even a busy journal has a bounded widget cost."""
    page_size = 40

    def __init__(self, name, prompt, choices):
        super().__init__(orientation=VERTICAL, spacing=14, css_classes=['page'])
        self.page = 0
        self.title = text(name, 'headline')
        self.title.set_hexpand(True)
        self.top = Gtk.Box(spacing=12)
        self.top.append(self.title)
        self.append(self.top)
        self.toolbar = Gtk.Box(spacing=10)
        self.search = Gtk.SearchEntry(hexpand=True)
        self.search.set_property('placeholder-text', prompt)
        self.toolbar.append(self.search)
        self.choice = dropdown(choices)
        self.toolbar.append(self.choice)
        self.append(self.toolbar)
        self.columns = Gtk.Box(spacing=12, css_classes=['columnhead'])
        self.append(self.columns)
        self.rows = Gtk.Box(orientation=VERTICAL)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, child=self.rows,
                                         hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(self.scroll)
        footer = Gtk.Box(spacing=10)
        self.count = text('')
        self.count.set_hexpand(True)
        footer.append(self.count)
        self.prev = Gtk.Button(icon_name='go-previous-symbolic', tooltip_text='Previous page')
        self.next = Gtk.Button(icon_name='go-next-symbolic', tooltip_text='Next page')
        for button, delta in [(self.prev, -1), (self.next, 1)]:
            button.connect('clicked', self.move, delta)
            footer.append(button)
        self.append(footer)
        self.choice.connect('notify::selected', self.reset)
        self.search.connect('search-changed', self.reset)

    def move(self, _, delta):
        self.page += delta
        self.scroll.get_vadjustment().set_value(0)
        self.refresh()

    def reset(self, *_):
        self.page = 0
        self.scroll.get_vadjustment().set_value(0)
        self.refresh()

    def display(self, items, render, empty):
        self.page = min(self.page, max(0, (len(items) - 1) // self.page_size))
        start = self.page * self.page_size
        end = min(len(items), start + self.page_size)
        self.count.set_text(f'{start + 1}–{end} of {len(items)}' if items else '0 matches')
        self.prev.set_sensitive(start > 0)
        self.next.set_sensitive(end < len(items))
        clear(self.rows)
        if not items:
            self.rows.append(text(empty, 'empty'))
        for item in items[start:end]:
            self.rows.append(render(item))


class Logs(Table):
    def __init__(self, log):
        super().__init__('Activity log', 'Search messages or sources…',
                         ['All levels', 'Info', 'Warning', 'Error'])
        self.log = log
        self.journal = None
        self.system = deque(maxlen=1000)
        self.source = dropdown(['Meterleaf', 'System journal'])
        self.toolbar.prepend(self.source)
        self.source.connect('notify::selected', self.switch)
        self.export = Gtk.Button(label='Export CSV', css_classes=['primary'])
        self.export.connect('clicked', self.save)
        self.top.append(self.export)
        for name, width in [('Time', 78), ('Level', 90), ('Source', 106), ('Message', 0)]:
            self.columns.append(text(name, 'axis', width))
        self.last = None
        self.refresh()

    def switch(self, *_):
        if self.source.get_selected() and self.journal is None:
            self.journal = Journal()
            self.journal.start()
        self.reset()

    def poll(self):
        if self.journal:
            self.system.extendleft(self.journal.drain())
        items = self.system if self.source.get_selected() else self.log.entries
        newest = items[0] if items else None
        if newest is not self.last:
            self.refresh()

    def refresh(self):
        system = self.source.get_selected()
        items = self.system if system else self.log.entries
        self.last = items[0] if items else None
        query = self.search.get_text().strip().casefold()
        level = self.choice.get_selected_item().get_string()
        raw = list(items) if system else [record(e) for e in items]
        indices = [i for i, row in enumerate(raw) if (level == 'All levels' or row[1] == level)
                   and query in ' '.join(row).casefold()]
        self.filtered = [] if system else [items[i] for i in indices]
        self.export.set_visible(not system)
        self.export.set_sensitive(bool(self.filtered))
        self.display([raw[i] for i in indices], event_row,
                     'Waiting for journal warnings or errors…' if system and not raw
                     else 'No matching events. Try another filter.')

    def save(self, *_):
        dialog = Gtk.FileChooserNative.new('Save filtered Meterleaf events', self.get_root(),
                                           Gtk.FileChooserAction.SAVE, 'Save', 'Cancel')
        dialog.set_current_name(datetime.now().strftime('meterleaf-%Y%m%d-%H%M%S.csv'))
        entries = self.filtered

        def finish(chooser, response):
            if response == Gtk.ResponseType.ACCEPT:
                try:
                    path = chooser.get_file().get_path()
                    if not path:
                        raise OSError('Choose a local folder')
                    export_csv(path, entries)
                    self.log.add('Info', 'Export', f'Saved {len(entries)} events')
                except OSError as exc:
                    self.log.add('Error', 'Export', exc.strerror or 'Could not save local file')
                self.reset()
            chooser.destroy()
            self.dialog = None

        dialog.connect('response', finish)
        self.dialog = dialog
        dialog.show()


class Processes(Table):
    def __init__(self, formatter):
        super().__init__('Processes', 'Search by name or PID…',
                         ['Most memory', 'Most CPU', 'Name', 'PID'])
        self.formatter = formatter
        self.sampler = ProcessSampler()
        self.items = []
        self.top.append(text('CPU is measured per core'))
        self.columns.append(self.line(['Process', 'PID', 'State', 'CPU', 'Memory'], True))

    def reset_sampler(self):
        self.sampler = ProcessSampler()

    def line(self, values, heading=False):
        box = Gtk.Box(spacing=12, hexpand=True, css_classes=[] if heading else ['entryline'])
        for i, (value, width) in enumerate(zip(values, [1, 84, 126, 95, 112])):
            field = text(value, 'axis' if heading else ['strong','mono','sub','mint','blue'][i], width)
            field.set_hexpand(i == 0)
            box.append(field)
        return box

    def poll(self):
        self.items = self.sampler.sample()
        self.refresh()

    def refresh(self):
        key = self.choice.get_selected()
        query = self.search.get_text().strip().casefold()
        result = [p for p in self.items if query in p['name'].casefold() or query in str(p['pid'])]
        result.sort(key=[lambda p: -p['rss'], lambda p: -p['cpu'] if p['cpu'] is not None else 1,
                         lambda p: p['name'].casefold(), lambda p: p['pid']][key])
        self.display(result, lambda p: self.line([
            p['name'], str(p['pid']), p['state'],
            '—' if p['cpu'] is None else f"{p['cpu']:.1f}%", self.formatter(p['rss'])
        ]), 'No matching processes')
