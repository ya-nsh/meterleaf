"""StatusNotifierItem and a flat D-Bus menu for GTK 4 desktops."""
from pathlib import Path

from gpu import readings

from gi.repository import Gio, GLib

V = GLib.Variant
WATCHER = 'org.kde.StatusNotifierWatcher'
ITEM = 'org.kde.StatusNotifierItem'
MENU = 'com.canonical.dbusmenu'
ITEM_PATH = '/StatusNotifierItem'
MENU_PATH = '/MeterleafMenu'
LABEL_GUIDE = 'RAM 100%  ·  CPU 100°C  ·  GPU 100% 100°C'

XML = f"""<node>
<interface name="{ITEM}">
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="Category" type="s" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <property name="XAyatanaLabel" type="s" access="read"/>
  <property name="XAyatanaLabelGuide" type="s" access="read"/>
  <method name="Activate"><arg type="i"/><arg type="i"/></method>
  <method name="SecondaryActivate"><arg type="i"/><arg type="i"/></method>
  <method name="Scroll"><arg type="i"/><arg type="s"/></method>
  <signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
</interface>
<interface name="{MENU}">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
    <arg type="i"/><arg type="i"/><arg type="as"/>
    <arg type="u" direction="out"/><arg type="(ia{{sv}}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
    <arg type="ai"/><arg type="as"/><arg type="a(ia{{sv}})" direction="out"/>
  </method>
  <method name="GetProperty">
    <arg type="i"/><arg type="s"/><arg type="v" direction="out"/>
  </method>
  <method name="AboutToShow"><arg type="i"/><arg type="b" direction="out"/></method>
  <method name="Event"><arg type="i"/><arg type="s"/><arg type="v"/><arg type="u"/></method>
  <signal name="ItemsPropertiesUpdated"><arg type="a(ia{{sv}})"/><arg type="a(ias)"/></signal>
</interface>
</node>"""


class Indicator:
    def __init__(self, bus, window):
        self.bus = bus
        self.window = window
        self.ready = False
        self.owner = None
        self.properties = {
            ITEM: {'Id': V('s', 'meterleaf'), 'Title': V('s', 'Meterleaf'),
                   'Category': V('s', 'SystemServices'), 'Status': V('s', 'Active'),
                   'IconName': V('s', str(Path(__file__).resolve().with_name('meterleaf.svg'))),
                   'Menu': V('o', MENU_PATH), 'ItemIsMenu': V('b', False),
                   'XAyatanaLabel': V('s', ''), 'XAyatanaLabelGuide': V('s', LABEL_GUIDE)},
            MENU: {'Version': V('u', 4), 'TextDirection': V('s', 'ltr'),
                   'Status': V('s', 'normal'), 'IconThemePath': V('as', [])}}
        self.actions = {1: self.toggle, 7: self.pause, 8: window.get_application().quit}
        self.items = {0: {'children-display': V('s', 'submenu')}}
        for i in (1, 2, 9, 10, 3, 4, 5, 6, 7, 8):
            self.items[i] = {'type': V('s', 'separator')} if i == 6 else {
                'enabled': V('b', i in self.actions), 'visible': V('b', True)}
        self.items[8]['label'] = V('s', 'Quit Meterleaf')
        self.update()
        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.objects = [bus.register_object(path, self.node.lookup_interface(interface),
                                            self.call, self.get_property, None)
                        for path, interface in [(ITEM_PATH, ITEM), (MENU_PATH, MENU)]]
        self.watch = Gio.bus_watch_name_on_connection(
            bus, WATCHER, Gio.BusNameWatcherFlags.NONE, self.appeared, self.vanished)
        window.connect('notify::visible', lambda *_: self.update())

    def appeared(self, bus, name, owner):
        self.owner = owner

        def registered(connection, result):
            try:
                connection.call_finish(result)
            except GLib.Error:
                if self.owner == owner:
                    self.window.present()
            else:
                if self.owner == owner:
                    self.ready = True

        bus.call(owner, '/StatusNotifierWatcher', WATCHER, 'RegisterStatusNotifierItem',
                 V('(s)', (ITEM_PATH,)), None, Gio.DBusCallFlags.NONE, 5000, None, registered)

    def vanished(self, *_):
        self.owner = None
        self.ready = False

    def close(self):
        Gio.bus_unwatch_name(self.watch)
        for obj in self.objects:
            self.bus.unregister_object(obj)

    def get_property(self, bus, sender, path, interface, name):
        return self.properties[interface].get(name)

    def toggle(self):
        if self.window.get_visible():
            self.window.hide()
        else:
            self.window.present()

    def pause(self):
        button = self.window.pause
        button.set_active(not button.get_active())

    def update(self):
        w = self.window
        paused = w.pause.get_active()
        label = 'Paused' if paused else 'Retrying' if w.failed else 'RAM ' + w.ram.percent.get_text()
        cpu = 'CPU    ' + w.cpu.get_text()
        if w.temp_c is not None:
            cpu += f'    ·    {w.temp_c:.1f} °C'
            if not paused and not w.failed:
                label += f'  ·  CPU {w.temp_c:.0f}°C'
        if w.gpus and not paused and not w.failed:
            usage, temp = readings(w.gpus[0])
            label += f'  ·  GPU {usage} {temp}'
        item = self.properties[ITEM]
        if item['XAyatanaLabel'].unpack() != label:
            item['XAyatanaLabel'] = V('s', label)
            self.bus.emit_signal(None, ITEM_PATH, 'org.freedesktop.DBus.Properties',
                                 'PropertiesChanged', V('(sa{sv}as)', (
                                     ITEM, {'XAyatanaLabel': item['XAyatanaLabel']}, [])))
            self.bus.emit_signal(None, ITEM_PATH, ITEM, 'XAyatanaNewLabel',
                                 V('(ss)', (label, LABEL_GUIDE)))
        labels = {
            1: 'Hide dashboard' if w.get_visible() else 'Show dashboard',
            2: cpu,
            3: 'RAM    ' + w.ram.available.get_text(),
            4: 'Storage    ' + w.disk.available.get_text(),
            5: '↓  ' + w.transfer['rx'][0].get_text() + '      ↑  ' + w.transfer['tx'][0].get_text(),
            7: 'Resume monitoring' if paused else 'Pause monitoring'}
        changes = []
        for index, key in enumerate((9, 10)):
            visible = V('b', index < len(w.gpus))
            if self.items[key]['visible'] != visible:
                self.items[key]['visible'] = visible
                changes.append((key, {'visible': visible}))
            if visible.unpack():
                gpu = w.gpus[index]
                usage, temp = readings(gpu)
                labels[key] = f"{gpu['name']}    {usage}  ·  {temp}"
        for key, value in labels.items():
            prop = V('s', value)
            if self.items[key].get('label') != prop:
                self.items[key]['label'] = prop
                changes.append((key, {'label': prop}))
        if changes and self.ready:
            self.bus.emit_signal(None, MENU_PATH, MENU, 'ItemsPropertiesUpdated',
                                 V('(a(ia{sv})a(ias))', (changes, [])))

    def call(self, bus, sender, path, interface, method, params, invocation):
        args = params.unpack()
        result = None
        action = None
        if method in ('Activate', 'SecondaryActivate'):
            action = self.toggle
        elif method == 'AboutToShow':
            result = V('(b)', (False,))
        elif method == 'GetLayout':
            parent, depth, _ = args
            children = [V('(ia{sv}av)', (key, props, []))
                        for key, props in self.items.items() if key and not parent and depth]
            result = V('(u(ia{sv}av))', (1, (parent, self.items.get(parent, {}), children)))
        elif method == 'GetGroupProperties':
            ids, _ = args
            result = V('(a(ia{sv}))', ([(i, self.items[i]) for i in ids or self.items
                                          if i in self.items],))
        elif method == 'GetProperty':
            key, name = args
            result = V('(v)', (self.items.get(key, {}).get(name, V('s', '')),))
        elif method == 'Event' and args[1] == 'clicked':
            action = self.actions.get(args[0])
        invocation.return_value(result)
        if action:
            action()
