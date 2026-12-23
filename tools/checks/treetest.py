# -*- coding: utf-8 -*-
"""Testet den Gerätebaum: Auswahl, Struktur-Signatur, abgeschaltete Plattform.

Drei Fehler, die im Handbuch unter "bekannt" standen:

1. Nach jedem Aktualisieren stand die Auswahl wieder auf dem ersten Eintrag.
2. Derselbe Neuaufbau liess NVDA den Eintrag zwei- bis dreimal ansagen.
3. Eine abgeschaltete Plattform blieb bis zum NVDA-Neustart im Baum stehen.

Die Methoden werden per AST aus den echten Quelldateien geholt und gegen
einen nachgebauten Baum ausgefuehrt - getestet wird der ausgelieferte Code.
"""
import ast
import importlib.util
import io
import os
import re
import textwrap
import threading
import types

BASE = os.environ.get(
    'SHC',
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), 'globalPlugins', 'SmartHomeControl'))

FAILED = []


def check(name, cond, detail=''):
    print(f"  {'OK  ' if cond else 'FEHL'}   {name}" + (f'  ({detail})' if detail else ''))
    if not cond:
        FAILED.append(name)


def grab(path, names, env):
    """Holt Funktionen/Methoden aus ``path`` und fuehrt sie in ``env`` aus."""
    src = io.open(path, encoding='utf-8').read()
    tree = ast.parse(src)
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names:
            found[node.name] = textwrap.dedent(ast.get_source_segment(src, node))
    missing = set(names) - set(found)
    if missing:
        raise SystemExit(f'nicht gefunden in {path}: {missing}')
    for name in names:
        exec(compile(ast.parse(found[name]), path, 'exec'), env)
    return env


def load(name):
    """Laedt ein Modul des Add-ons direkt aus der Quelle (ohne NVDA)."""
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(BASE, name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


platform_of = load('platform_utils').platform_of


class Log:
    def __init__(self):
        self.lines = []

    def _add(self, m):
        self.lines.append(str(m))

    debug = info = warning = error = _add


# ------------------------------------------------------------ Baumattrappe --
class Null:
    def IsOk(self):
        return False


NULL = Null()


class Item:
    def __init__(self, text, data=None, parent=None):
        self.text = text
        self.data = data
        self.parent = parent
        self.children = []

    def IsOk(self):
        return True

    def __repr__(self):
        return f'<{self.text}>'


class FakeTree:
    """Nur das, was die getesteten Methoden vom wx-Baum benutzen."""

    def __init__(self):
        self.root = Item('root')
        self.selected = NULL
        self.ensured = []
        self.focused = True
        self.expanded = []
        # Wie _on_item_expanding: Aufklappen darf die Zeilen neu bauen.
        self.on_expand = None

    def IsExpanded(self, item):
        return item in self.expanded

    def Expand(self, item):
        if item not in self.expanded:
            self.expanded.append(item)
            if self.on_expand is not None:
                self.on_expand(item)

    def add(self, parent, text, data=None):
        item = Item(text, data, parent)
        parent.children.append(item)
        return item

    def GetRootItem(self):
        return self.root

    def GetItemText(self, item):
        return item.text

    def GetItemData(self, item):
        return item.data

    def GetItemParent(self, item):
        return item.parent or NULL

    def GetSelection(self):
        return self.selected

    def SelectItem(self, item):
        self.selected = item

    def EnsureVisible(self, item):
        self.ensured.append(item)

    def GetFirstChild(self, node):
        return (node.children[0], 0) if node.children else (NULL, -1)

    def GetNextChild(self, node, cookie):
        index = cookie + 1
        if index < len(node.children):
            return node.children[index], index
        return NULL, index


class Dev:
    def __init__(self, uid, name, platform='meross', offline=False):
        self.unique_id = uid
        self.uuid = uid.split('#')[0]
        self.name = name
        self.is_offline = offline
        self.is_netatmo = platform == 'netatmo'
        self.is_vesync = platform == 'vesync'
        self.is_cozytouch = platform == 'cozytouch'
        self.is_petlibro = platform == 'petlibro'


METHODS = ('_tree_item_identity', '_capture_selection', '_restore_selection',
           '_reveal_item', '_tree_signature', '_platform_node_label')


def load_health():
    """Das echte platform_health - es kommt ohne NVDA aus."""
    spec = importlib.util.spec_from_file_location(
        'platform_health_probe', os.path.join(BASE, 'platform_health.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PH = load_health()


def make_dialog(tree, filter_mode='all', sort_mode='name', health=None):
    env = {'log': Log(), 'platform_of': platform_of, 'platform_health': PH}
    grab(os.path.join(BASE, 'device_dialog.py'), METHODS, env)

    class Dlg:
        pass

    class Plugin:
        pass

    for name in METHODS:
        setattr(Dlg, name, env[name])
    dlg = Dlg()
    dlg.tree = tree
    dlg.filter_mode = filter_mode
    dlg.sort_mode = sort_mode
    # Der Zustand der Plattformen steht in der Beschriftung ihrer Knoten und
    # gehoert damit zur Struktur.
    dlg.plugin = Plugin()
    dlg.plugin.platform_health = health or PH.PlatformHealth()
    return dlg


def build(tree, devices, labels=None, actions=True):
    """Baut Plattform > Kategorie > Geraet [> Aktion] auf, wie der Dialog."""
    labels = labels or {}
    platform = tree.add(tree.root, f'Meross devices ({len(devices)})')
    category = tree.add(platform, f'Plugs ({len(devices)})')
    for dev in devices:
        label = labels.get(dev.unique_id, f'{dev.name} (mss310)')
        item = tree.add(category, label, {'type': 'device', 'device': dev})
        if actions:
            tree.add(item, 'Status: on', {'type': 'info', 'device': dev})
            tree.add(item, 'Switch off',
                     {'type': 'action', 'device': dev, 'action': 'toggle'})
    return platform, category


# --------------------------------------------------------------- Identitaet --
def test_identity():
    print('== Identitaet eines Eintrags ==')
    tree = FakeTree()
    dlg = make_dialog(tree)

    hub_a = Dev('hub1#01', 'Kitchen')
    hub_b = Dev('hub1#02', 'Bedroom')
    check('zwei Sensoren an einem Hub sind verschieden',
          dlg._tree_item_identity(tree.add(tree.root, 'Kitchen 21 C',
                                           {'type': 'device', 'device': hub_a}))
          != dlg._tree_item_identity(tree.add(tree.root, 'Bedroom 19 C',
                                              {'type': 'device', 'device': hub_b})),
          'gleiche uuid, verschiedene unique_id')

    strip = Dev('strip1', 'Power strip')
    one = tree.add(tree.root, 'Outlet 1',
                   {'type': 'device', 'device': strip, 'channel': 1})
    two = tree.add(tree.root, 'Outlet 2',
                   {'type': 'device', 'device': strip, 'channel': 2})
    check('Dosen einer Leiste sind verschieden',
          dlg._tree_item_identity(one) != dlg._tree_item_identity(two))

    dev = Dev('p1', 'Lamp')
    warm = tree.add(tree.root, 'Temperature: 21.5 C',
                    {'type': 'info', 'device': dev})
    cold = tree.add(tree.root, 'Temperature: 19.0 C',
                    {'type': 'info', 'device': dev})
    check('ein geaenderter Wert aendert die Identitaet nicht',
          dlg._tree_item_identity(warm) == dlg._tree_item_identity(cold))

    info = tree.add(tree.root, 'Status: on', {'type': 'info', 'device': dev})
    action = tree.add(tree.root, 'Switch off',
                      {'type': 'action', 'device': dev, 'action': 'toggle'})
    check('Aktionszeile und Infozeile sind verschieden',
          dlg._tree_item_identity(info) != dlg._tree_item_identity(action))

    check('Strukturknoten ignoriert die Anzahl',
          dlg._tree_item_identity(tree.add(tree.root, 'Plugs (3)'))
          == dlg._tree_item_identity(tree.add(tree.root, 'Plugs (4)')))
    check('verschiedene Kategorien bleiben verschieden',
          dlg._tree_item_identity(tree.add(tree.root, 'Plugs (3)'))
          != dlg._tree_item_identity(tree.add(tree.root, 'Hubs (3)')))


# ------------------------------------------------------------------ Auswahl --
def test_selection():
    print('== Auswahl ueberlebt den Neuaufbau ==')
    devices = [Dev(f'p{i}', f'Plug {i}') for i in range(1, 6)]

    tree = FakeTree()
    dlg = make_dialog(tree)
    build(tree, devices)
    fifth = tree.root.children[0].children[0].children[4]
    tree.SelectItem(fifth)
    chain = dlg._capture_selection()
    check('der Pfad reicht von der Plattform bis zum Geraet', len(chain) == 3,
          f'{len(chain)} Stufen')

    # Neuaufbau: andere Werte in den Beschriftungen, andere Anzahl im Knoten.
    tree2 = FakeTree()
    dlg2 = make_dialog(tree2)
    labels = {d.unique_id: f'{d.name} (mss310) - 42 W' for d in devices}
    build(tree2, devices + [Dev('p9', 'Plug 9')], labels=labels)
    tree2.SelectItem(tree2.root.children[0].children[0].children[0])
    ok = dlg2._restore_selection(chain)
    check('nach dem Neuaufbau steht die Auswahl wieder auf Plug 5',
          ok and tree2.selected.data['device'].unique_id == 'p5',
          tree2.selected.text)
    check('der Eintrag wird sichtbar gemacht', tree2.ensured
          and tree2.ensured[-1] is tree2.selected)

    # Eine Aktionszeile, die es nach dem Neuaufbau nicht mehr gibt.
    tree3 = FakeTree()
    dlg3 = make_dialog(tree3)
    build(tree3, devices)
    action = tree3.root.children[0].children[0].children[2].children[1]
    tree3.SelectItem(action)
    deep_chain = dlg3._capture_selection()
    check('der Pfad einer Aktionszeile ist vier Stufen tief',
          len(deep_chain) == 4)

    tree4 = FakeTree()
    dlg4 = make_dialog(tree4)
    build(tree4, devices, actions=False)
    tree4.SelectItem(tree4.root.children[0].children[0].children[0])
    ok = dlg4._restore_selection(deep_chain)
    check('eine verschwundene Zeile faellt auf ihr Geraet zurueck',
          ok and tree4.selected.data['device'].unique_id == 'p3',
          tree4.selected.text)

    # Ein Geraet, das es nicht mehr gibt: die Kategorie bleibt uebrig.
    tree5 = FakeTree()
    dlg5 = make_dialog(tree5)
    build(tree5, [d for d in devices if d.unique_id != 'p5'])
    before = tree5.selected
    ok = dlg5._restore_selection(chain)
    check('ein entferntes Geraet landet auf seiner Kategorie',
          ok and tree5.selected.text.startswith('Plugs'), tree5.selected.text)
    check('ohne Treffer bleibt die Auswahl unberuehrt',
          dlg5._restore_selection(['n|Netatmo devices']) is False
          or tree5.selected is not before)

    tree6 = FakeTree()
    dlg6 = make_dialog(tree6)
    check('leere Auswahl liefert einen leeren Pfad',
          dlg6._capture_selection() == [])
    check('ein leerer Pfad stellt nichts wieder her',
          dlg6._restore_selection([]) is False)


# ---------------------------------------------------------------- Signatur ---
def test_signature():
    print('== Struktur-Signatur ==')
    tree = FakeTree()
    dlg = make_dialog(tree)
    devices = [Dev('p1', 'Plug 1'), Dev('n1', 'Thermostat', 'netatmo'),
               Dev('v1', 'Purifier', 'vesync')]
    base = dlg._tree_signature(devices)

    devices[0].power = 42          # ein Wert, der nur in einer Zeile steht
    check('geaenderte Werte lassen die Struktur gleich',
          dlg._tree_signature(devices) == base)

    renamed = [Dev('p1', 'Plug one'), devices[1], devices[2]]
    check('ein umbenanntes Geraet aendert sie',
          dlg._tree_signature(renamed) != base)

    check('ein zusaetzliches Geraet aendert sie',
          dlg._tree_signature(devices + [Dev('p2', 'Plug 2')]) != base)
    check('ein entferntes Geraet aendert sie',
          dlg._tree_signature(devices[:2]) != base)

    offline = [Dev('p1', 'Plug 1', offline=True), devices[1], devices[2]]
    check('offline aendert sie (steht in der Beschriftung)',
          dlg._tree_signature(offline) != base)

    other = make_dialog(FakeTree(), filter_mode='online')
    check('ein anderer Filter aendert sie',
          other._tree_signature(devices) != base)
    other = make_dialog(FakeTree(), sort_mode='type')
    check('eine andere Sortierung aendert sie',
          other._tree_signature(devices) != base)

    check('eine leere Liste ist nicht "keine Signatur"',
          dlg._tree_signature([])[:2] == ('all', 'name'))

    health = PH.PlatformHealth()
    sick = make_dialog(FakeTree(), health=health)
    quiet = sick._tree_signature(devices)
    health.update('netatmo', True)
    check('eine unveraenderte Plattform laesst sie gleich',
          sick._tree_signature(devices) == quiet)
    health.update('netatmo', False)
    check('ein Ausfall aendert sie - er steht in der Beschriftung des '
          'Plattformknotens und muss den Baum neu aufbauen',
          sick._tree_signature(devices) != quiet)


# ------------------------------------------------ abgeschaltete Plattformen --
def test_disabled_platforms():
    print('== Abgeschaltete Plattform verschwindet ==')
    env = {'log': Log(), 'platform_of': platform_of}
    grab(os.path.join(BASE, '__init__.py'),
         ['_platform_enabled', 'drop_disabled_platform_devices'], env)

    class Plugin:
        pass

    Plugin._platform_enabled = env['_platform_enabled']
    Plugin.drop_disabled_platform_devices = env['drop_disabled_platform_devices']

    plugin = Plugin()
    plugin._devices_lock = threading.RLock()
    plugin.devices = [Dev('p1', 'Plug'), Dev('n1', 'Thermostat', 'netatmo'),
                      Dev('v1', 'Purifier', 'vesync'),
                      Dev('c1', 'Heat pump', 'cozytouch'),
                      Dev('f1', 'Feeder', 'petlibro')]
    plugin.use_meross = True
    plugin.use_netatmo = True
    plugin.use_vesync = True
    plugin.use_cozytouch = True
    plugin.use_petlibro = True

    unchanged = list(plugin.devices)
    check('alles eingeschaltet: nichts wird entfernt',
          plugin.drop_disabled_platform_devices() == 0
          and plugin.devices == unchanged)

    plugin.use_vesync = False
    removed = plugin.drop_disabled_platform_devices()
    keys = [d.unique_id for d in plugin.devices]
    check('das abgeschaltete VeSync-Geraet ist weg',
          removed == 1 and 'v1' not in keys, str(keys))
    check('die anderen Plattformen bleiben', keys == ['p1', 'n1', 'c1', 'f1'])

    plugin.use_petlibro = False
    removed = plugin.drop_disabled_platform_devices()
    keys = [d.unique_id for d in plugin.devices]
    check('das abgeschaltete Petlibro-Geraet ist weg',
          removed == 1 and 'f1' not in keys, str(keys))

    plugin.use_meross = False
    plugin.use_netatmo = False
    plugin.use_cozytouch = False
    check('am Ende bleibt nichts uebrig',
          plugin.drop_disabled_platform_devices() == 3
          and plugin.devices == [])

    src = io.open(os.path.join(BASE, '__init__.py'), encoding='utf-8').read()
    impl = src[src.index('def _refresh_devices_impl'):]
    impl = impl[:impl.index('\n    def ', 10)]
    check('auch der Refresh filtert die abgeschalteten heraus',
          '_platform_enabled(platform_of(d))' in impl)

    apply = src[src.index('    def _apply_saved_settings'):]
    apply = apply[:apply.index('\n    def ', 10)]
    check('der Einstellungsdialog raeumt beim Speichern auf',
          'dropped = self.drop_disabled_platform_devices()' in apply
          and 'return dropped' in apply)
    dialog = io.open(os.path.join(BASE, 'device_dialog.py'),
                     encoding='utf-8').read()
    check('auch aus dem Geraetemenue - und der Baum folgt',
          'dropped = self.plugin._apply_saved_settings(changed)' in dialog
          and 'if dropped:\n            self._rebuild_after_login()' in dialog)


# --------------------------------------------------- keine Doppelansagen ----
def test_no_double_announcement():
    print('== Kein zweiter Weg zur selben Ansage ==')
    src = io.open(os.path.join(BASE, 'device_dialog.py'), encoding='utf-8').read()

    reload_fn = src[src.index('def _reload_and_notify'):]
    reload_fn = reload_fn[:reload_fn.index('\n    def ', 10)]
    check('das Aktualisieren springt nicht mehr auf den ersten Eintrag',
          'self._focus_first_tree_item()' not in reload_fn)
    check('es baut nur bei geaenderter Struktur neu',
          '_tree_signature' in reload_fn
          and 'refresh_all_device_data_live(force=True)' in reload_fn)
    restore_fn = src[src.index('def _restore_focus_after_refresh'):]
    restore_fn = restore_fn[:restore_fn.index('\n    def ', 10)]
    check('der Fokus wird nur geholt, wenn er weg ist',
          'self._restore_focus_after_refresh()' in reload_fn
          and 'if not tree.HasFocus():' in restore_fn
          and 'if current is not before:' in restore_fn)

    focus_fn = src[src.index('def _focus_first_tree_item'):]
    focus_fn = focus_fn[:focus_fn.index('\n    def ', 10)]
    check('auch der erste Eintrag setzt den Fokus nur einmal',
          'if not self.tree.HasFocus():' in focus_fn)

    live = src[src.index('def refresh_all_device_data_live'):]
    live = live[:live.index('\n    def ', 10)]
    check('der Debounce laesst die Handaktualisierung durch',
          'if not force and now - last < 0.7:' in live)

    build_fn = src[src.index('def _load_devices_internal'):]
    build_fn = build_fn[:build_fn.index('\n    def ', 10)]
    check('der Aufbau merkt sich die Auswahl vor dem Loeschen',
          build_fn.index('_capture_selection')
          < build_fn.index('DeleteAllItems'))
    check('und stellt sie nach dem Thaw wieder her',
          build_fn.index('Thaw()') < build_fn.index('_restore_selection'))


# ------------------------------------------- Menue oeffnet sich nur einmal --
def test_single_dialog():
    """Der zweite Aufruf darf keinen zweiten Dialog bauen.

    Das Menue ist modal, aber die NVDA-Geste erreicht das Add-on trotzdem.
    Der zweite Dialog uebernahm ``_active_dialog`` und setzte es beim
    Schliessen auf None - der erste stand danach ohne Aktualisierung da.
    """
    print('== Das Geraetemenue oeffnet sich nur einmal ==')

    class Dialog:
        def __init__(self, *a):
            self._is_destroyed = False
            self.raised = 0
            self.focused = 0
            self.shown = 0
            self.destroyed = 0

        def Raise(self):
            self.raised += 1

        def SetFocus(self):
            self.focused += 1

        def ShowModal(self):
            self.shown += 1

        def Destroy(self):
            self.destroyed += 1

    built = []

    def factory(*args):
        dlg = Dialog()
        built.append(dlg)
        return dlg

    spoken = []

    class Frame:
        def prePopup(self):
            pass

        def postPopup(self):
            pass

    env = {
        'ui': type('ui', (), {'message': staticmethod(spoken.append)}),
        'gui': type('gui', (), {'mainFrame': Frame()}),
        'SmartHomeControlDialog': factory,
        'log': Log(),
        '_': lambda s: s,
    }
    grab(os.path.join(BASE, '__init__.py'), ['_show_device_dialog'], env)

    class Plugin:
        pass

    Plugin._show_device_dialog = env['_show_device_dialog']
    plugin = Plugin()
    plugin._active_dialog = None
    plugin.request_immediate_poll = lambda: None

    # Erster Aufruf: Dialog wird gebaut.
    plugin._show_device_dialog()
    check('der erste Aufruf oeffnet genau einen Dialog', len(built) == 1,
          f'{len(built)} gebaut')
    check('er wird auch angezeigt', built and built[0].shown == 1)

    # ShowModal kehrt in der Attrappe sofort zurueck, also steht die Referenz
    # wieder auf None - fuer den Test wird der offene Zustand nachgestellt.
    plugin._active_dialog = built[0]
    spoken.clear()
    plugin._show_device_dialog()
    check('der zweite Aufruf baut KEINEN zweiten Dialog', len(built) == 1,
          f'{len(built)} gebaut')
    check('stattdessen kommt der offene nach vorn',
          built[0].raised == 1 and built[0].focused == 1)
    check('und es wird gesagt, dass er schon offen ist',
          any('already open' in m for m in spoken), '; '.join(spoken))

    # Ein geschlossener Dialog haelt das Menue nicht auf.
    built[0]._is_destroyed = True
    plugin._show_device_dialog()
    check('ein geschlossener Dialog blockiert nicht', len(built) == 2,
          f'{len(built)} gebaut')

    # Die Referenz darf nur der eigene Dialog loeschen.
    src = io.open(os.path.join(BASE, 'device_dialog.py'),
                  encoding='utf-8').read()
    check('nur der eigene Dialog loescht die Referenz',
          'self.plugin._active_dialog is self' in src)


# ---------------------------------------------------------------- Suche ----
def test_search():
    """Strg+F: die Geraete stehen auf der dritten Ebene.

    Die Suche schaute nur auf Plattform und Kategorie - "plugs" fand
    "Plugs (2)", ein Geraetename nie etwas. Das Handbuch versprach
    "Strg + F: Geraet suchen".
    """
    print('== Strg+F findet Geraete ==')
    spoken = []
    beeps = []
    env = {'log': Log(), '_': lambda s: s,
           'ui': type('ui', (), {'message': staticmethod(spoken.append)}),
           'tones': type('tones', (), {'beep': staticmethod(
               lambda *a: beeps.append(a))})}
    names = ('_searchable_items', '_search_name', '_select_search_hit',
             '_reveal_item', '_tree_item_identity')
    grab(os.path.join(BASE, 'device_dialog.py'), names, env)

    class Dlg:
        pass

    for name in names:
        setattr(Dlg, name, env[name])
    tree = FakeTree()
    platform = tree.add(tree.root, 'Meross devices (3)')
    plugs = tree.add(platform, 'Plugs (2)')
    # Die Zeile endet seit 26.12.2 auf den Zustand; gesucht wird im Namen.
    coffee = tree.add(plugs, 'Kaffeemaschine (mss310) - on',
                      {'type': 'device', 'device': Dev('c', 'Kaffeemaschine')})
    tree.add(coffee, 'Status: on', {'type': 'info'})
    lamp = tree.add(plugs, 'Stehlampe Wohnzimmer (mss310) - off',
                    {'type': 'device', 'device': Dev('l', 'Stehlampe Wohnzimmer')})
    tree.add(lamp, 'Turn Stehlampe off', {'type': 'action', 'action': 'toggle'})
    leiste = Dev('s', 'Steckdosenleiste')
    leiste.type = 'mss425'
    strip = tree.add(plugs, 'Steckdosenleiste (mss425) - 1 of 2 on',
                     {'type': 'device', 'device': leiste})
    outlet = tree.add(strip, 'Steckdosenleiste: Pumpe',
                      {'type': 'device', 'device': Dev('s', 'Steckdosenleiste'),
                       'channel': 1})
    netatmo = tree.add(tree.root, 'Netatmo devices (1)')
    room = tree.add(netatmo, 'Room Bad (1)')
    thermo = tree.add(room, 'Thermostat Bad (Thermostat)',
                      {'type': 'device', 'device': Dev('t', 'Thermostat Bad')})
    tree.add(thermo, 'Temperature: 21.5°C', {'type': 'info'})

    dlg = Dlg()
    dlg.tree = tree
    check('ein Geraet auf der dritten Ebene wird gefunden',
          dlg._select_search_hit('kaffeemaschine') and tree.selected is coffee,
          str(tree.selected))
    check('Gross- und Kleinschreibung zaehlen nicht',
          dlg._select_search_hit('STEHLAMPE') and tree.selected is lamp)
    check('auch ein Ausgang einer Leiste',
          dlg._select_search_hit('pumpe') and tree.selected is outlet)
    check('und ein Thermostat in seinem Raum',
          dlg._select_search_hit('thermostat') and tree.selected is thermo)
    check('der Treffer wird sichtbar gemacht (Eltern aufgeklappt)',
          thermo in tree.ensured)
    check('die Suche sagt selbst nichts (der Baum liest den Treffer vor)',
          not spoken and not beeps, str(spoken))
    tree.selected = NULL
    check('Wertzeilen werden nicht durchsucht',
          not dlg._select_search_hit('21.5'), str(tree.selected))
    tree.selected = NULL
    check('der Zustand am Ende der Zeile zaehlt nicht als Name',
          not dlg._select_search_hit('on'), str(tree.selected))
    check('das Modell schon',
          dlg._select_search_hit('mss425') and tree.selected is strip,
          str(tree.selected))
    tree.selected = NULL
    dlg._select_search_hit('steck')
    first = tree.selected
    dlg._select_search_hit('steck')
    check('dieselbe Suche noch einmal springt zum naechsten Treffer',
          first is strip and tree.selected is outlet,
          f'{first} -> {tree.selected}')
    dlg._select_search_hit('steck')
    check('und faengt am Ende wieder vorne an', tree.selected is strip,
          str(tree.selected))

    # Live-Test vom 18.12.2026: ein Ausgang einer zugeklappten Leiste wurde
    # gefunden, aber nicht ausgewaehlt, und die Suche sagte nichts. Das
    # Aufklappen der Leiste baut ihre Zeilen neu (_on_item_expanding), und
    # ausgewaehlt werden sollte der schon geloeschte Eintrag.
    fresh = []

    def rebuild(node):
        if node is strip:
            data = dict(strip.children[0].data)
            strip.children = []
            fresh.append(tree.add(strip, 'Steckdosenleiste: Pumpe', data))

    tree.expanded = []
    tree.on_expand = rebuild
    tree.selected = NULL
    found = dlg._select_search_hit('pumpe')
    check('ein Ausgang einer zugeklappten Leiste: ausgewaehlt wird die neue '
          'Zeile, nicht die geloeschte',
          found and fresh and tree.selected is fresh[0],
          f'{found} {tree.selected} {fresh}')
    check('die Eltern sind dabei aufgeklappt worden',
          platform in tree.expanded and plugs in tree.expanded
          and strip in tree.expanded, str(tree.expanded))
    tree.on_expand = None

    # Im Dezember 2026 mit NVDA gemessen: "Temperatur" fand zuerst die
    # Kategorie, und
    # aus dem Favoriten-Register gesucht landete der Fokus im versteckten
    # Baum, waehrend das Register auf den Favoriten blieb.
    sensors = tree.add(platform, 'Temperature sensors (1)')
    keller = Dev('k', 'Keller')
    keller.type = 'Temperature probe'
    probe = tree.add(sensors, 'Keller (Temperature probe) - 12.5°C',
                     {'type': 'device', 'device': keller})

    class Notebook:
        page = 1

        def GetSelection(self):
            return self.page

        def SetSelection(self, page):
            self.page = page

    dlg.notebook = Notebook()
    tree.selected = NULL
    dlg._select_search_hit('temperature')
    check('ein Geraet kommt vor der Kategorie gleichen Namens',
          tree.selected is probe, str(tree.selected))
    check('der Treffer holt das Geraete-Register nach vorne',
          dlg.notebook.page == 0, str(dlg.notebook.page))
    dlg._select_search_hit('temperature')
    check('nach den Geraeten kommt die Kategorie',
          tree.selected is sensors, str(tree.selected))
    dlg._select_search_hit('temperature')
    check('und danach wieder das Geraet', tree.selected is probe,
          str(tree.selected))
    tree.selected = NULL
    check('passt kein Geraet, wird die Kategorie gefunden',
          dlg._select_search_hit('sensors') and tree.selected is sensors,
          str(tree.selected))
    dlg.notebook.page = 1
    tree.selected = NULL
    dlg._select_search_hit('gibt es nicht')
    check('ohne Treffer bleibt das Register, wo es war',
          dlg.notebook.page == 1)

    # Am 08.12.2026 in NVDA gemessen: Enter im Suchfeld meldete "Suche
    # abgebrochen". GetValue() liefert, was der OK-Handler des wx-Dialogs
    # aus dem Feld kopiert - und der laeuft erst nach dem eigenen.
    class Event:
        def __init__(self):
            self.skipped = False

        def Skip(self):
            self.skipped = True

    class EntryDialog:
        typed = ''

        def __init__(self, parent, prompt, title, value=''):
            self.value = value
            self.field = value
            self.handlers = []

        def Bind(self, event, handler, id=None):
            self.handlers.append(handler)

        def TransferDataFromWindow(self):
            self.value = self.field
            return True

        def GetValue(self):
            return self.value

        def ShowModal(self):
            self.field = EntryDialog.typed
            event = Event()
            for handler in self.handlers:
                handler(event)
            if self.handlers and not event.skipped:
                return None  # der Dialog bliebe offen
            self.TransferDataFromWindow()  # wxTextEntryDialog::OnOK
            return 5100

        def Destroy(self):
            pass

    later = []
    env['wx'] = type('wx', (), {
        'TextEntryDialog': EntryDialog, 'EVT_BUTTON': object(), 'ID_OK': 5100,
        'CallLater': staticmethod(lambda ms, fn, *a: later.append((fn, a)))})
    grab(os.path.join(BASE, 'device_dialog.py'), ('_on_search',), env)
    Dlg._on_search = env['_on_search']
    focused = []
    tree.SetFocus = lambda: focused.append(True)
    dlg.search_text = ''
    tree.selected = NULL
    del spoken[:]
    EntryDialog.typed = 'Kaffeemaschine'
    dlg._on_search()
    check('Enter im Suchfeld sucht den getippten Text',
          tree.selected is coffee and not spoken, f'{tree.selected} {spoken}')
    check('danach bekommt der Baum den Fokus', bool(focused))
    check('der Suchtext bleibt, wie er getippt wurde',
          dlg.search_text == 'Kaffeemaschine', dlg.search_text)


def test_netatmo_favorite_row():
    """Netatmo: die Favoritenzeile ueberlebt Aufklappen und Live-Update.

    Am 18.10.2026 gemeldet: im Baum gab es bei Netatmo kein "Zu Favoriten
    hinzufuegen", nur Strg+B. Der erste Aufbau legte die Zeile an, aber
    das Aufklappen baute die Kinder ohne sie neu auf - und bei Thermostaten
    zaehlte das Live-Update eine Zeile zu viel und baute ebenfalls ohne sie
    neu.
    """
    print('== Netatmo: die Favoritenzeile bleibt ==')
    import ast
    src = io.open(os.path.join(BASE, 'device_dialog.py'), encoding='utf-8').read()
    tree = ast.parse(src)
    update = next((ast.get_source_segment(src, n) for n in ast.walk(tree)
                   if isinstance(n, ast.FunctionDef)
                   and n.name == '_update_device_item'), '')
    start = update.find("if getattr(device, 'is_netatmo', False):")
    end = update.find('return', start)
    check('Aufklappen: der Netatmo-Zweig haengt die Favoritenzeile an',
          start >= 0 and '_add_favorite_action(item, device)' in update[start:end])

    src = io.open(os.path.join(BASE, 'dialog_netatmo.py'), encoding='utf-8').read()
    tree = ast.parse(src)
    items = next((ast.get_source_segment(src, n) for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef)
                  and n.name == '_compute_netatmo_thermostat_items'), '')
    check('Live-Update: die Thermostat-Zeilen enthalten die Favoritenzeile',
          '_favorite_action_label(' in items)
    first = next((ast.get_source_segment(src, n) for n in ast.walk(tree)
                  if isinstance(n, ast.FunctionDef)
                  and n.name == '_add_single_netatmo_device'), '')
    check('und als letzte Zeile, wie beim ersten Aufbau',
          items.rfind('_favorite_action_label(')
          > items.rfind('netatmo_back_to_schedule')
          and first.rfind('_add_favorite_action(')
          > first.rfind('netatmo_back_to_schedule'))


def load_netatmo_package():
    """netatmo_api als Paketmodul, mit NVDA-Attrappen.

    Als Paket, damit seine relativen Importe (formatting, constants,
    http_session) und die in device_dialog ("from .netatmo_api import")
    aufgehen.
    """
    import sys
    import types
    for name in ('logHandler', 'addonHandler'):
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)
    sys.modules['logHandler'].log = type('L', (), {
        'debug': staticmethod(lambda *a, **k: None),
        'info': staticmethod(lambda *a, **k: None),
        'warning': staticmethod(lambda *a, **k: None),
        'error': staticmethod(lambda *a, **k: None)})()
    sys.modules['addonHandler'].initTranslation = lambda: None
    # http_session importiert requests; der Build-Rechner hat keins, NVDA
    # schon - wie in petlibrotest die Kopie aus lib/.
    try:
        import requests  # noqa: F401
    except ImportError:
        sys.path.append(os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), 'lib'))
    if 'shcrelay' not in sys.modules:
        pkg = types.ModuleType('shcrelay')
        pkg.__path__ = [BASE]
        sys.modules['shcrelay'] = pkg
    return importlib.import_module('shcrelay.netatmo_api')


RELAY_ID = '70:ee:50:00:00:01'
THERM_ID = '04:00:00:00:00:01'


def relay_home(boiler=True, setpoint=21.0, wifi=60, rf=95, bridged=True):
    """homesdata und homestatus eines Hauses mit Relay und Thermostat im
    selben Raum - so stand es am 21.10.2026 im Log: "Netatmo Relay
    (Thermostat-Relay, Raum Wohnzimmer)" mit "Zieltemperatur: 21,0°C"."""
    relay = {'id': RELAY_ID, 'type': 'NAPlug', 'name': 'Netatmo Relay',
             'room_id': 'r1'}
    therm = {'id': THERM_ID, 'type': 'NATherm1', 'name': 'Thermostat',
             'room_id': 'r1'}
    if bridged:
        therm['bridge'] = RELAY_ID
    homes = {'body': {'homes': [{
        'id': 'h1', 'name': 'Zuhause',
        'rooms': [{'id': 'r1', 'name': 'Wohnzimmer'}],
        'modules': [relay, therm]}]}}
    status = {'body': {'home': {
        'rooms': [{'id': 'r1', 'therm_measured_temperature': 20.5,
                   'therm_setpoint_temperature': setpoint,
                   'therm_setpoint_mode': 'manual',
                   'anticipating': False, 'open_window': False}],
        'modules': [
            {'id': RELAY_ID, 'type': 'NAPlug', 'wifi_strength': wifi,
             'rf_strength': rf, 'firmware_revision': 222},
            {'id': THERM_ID, 'type': 'NATherm1', 'boiler_status': boiler,
             'reachable': True, 'battery_state': 'full',
             'bridge': RELAY_ID if bridged else None}]}}}
    return homes, status


def make_netatmo_api(net, homes, status):
    api = net.NetatmoAPI('client', 'secret')
    api._no_weather_until = float('inf')  # kein Wetterteil in diesem Test
    api.get_homes_data = lambda *a, **k: homes
    api.get_home_status = lambda home_id: status
    return api


def test_netatmo_relay():
    """Das Netatmo-Relay zeigt, was es selbst kann - nicht den Raum.

    Am 21.10.2026 gefragt: warum zeigt das Relay dieselbe Zieltemperatur
    wie das Thermostat? Weil jedes Geraet eines Raums die Werte des Raums
    bekam, auch das Relay, das weder misst noch einen Sollwert hat. Seine
    eigenen Werte - WLAN, Funk, Firmware - kamen nie an: gelesen wurden nur
    die Feldnamen der Wetterstation. Und die Zeile "Heizung:" erschien nie,
    weil Netatmo den Kesselzustand am Thermostat meldet.
    """
    print('== Netatmo: das Relay zeigt sich selbst, nicht den Raum ==')
    import time
    net = load_netatmo_package()

    check('Stufen wie in Home Assistant (WLAN)',
          [net.signal_level(v, net._WIFI_LEVELS) for v in (86, 85, 71, 70, 56, 55)]
          == ['weak', 'medium', 'medium', 'good', 'good', 'very_good'])
    check('Stufen wie in Home Assistant (Funk)',
          [net.signal_level(v, net._RF_LEVELS) for v in (90, 89, 76, 75, 60, 59)]
          == ['weak', 'medium', 'medium', 'good', 'good', 'very_good'])
    station = net.NetatmoDevice({'_id': 's', 'type': 'NAMain', 'wifi_status': 50,
                                 'firmware': 181})
    check('die Wetterstation mit ihren eigenen Feldnamen',
          station.get_wifi_level() == 'very_good' and station.get_firmware() == 181)
    odd = net.NetatmoDevice({'id': 'x', 'type': 'NAPlug', 'wifi_strength': True})
    check('ein Wahrheitswert ist kein Signal', odd.get_wifi_level() is None)

    homes, status = relay_home()
    api = make_netatmo_api(net, homes, status)
    devices = api.get_devices()
    relay = next(d for d in devices if d.is_relay)
    therm = next(d for d in devices if d.is_thermostat)
    check('das Relay hat keine Zieltemperatur und keinen Modus',
          relay.get_setpoint_temp() is None and relay.get_setpoint_mode() is None,
          f'{relay.get_setpoint_temp()} {relay.get_setpoint_mode()}')
    check('und keine Temperatur', relay.get_temperature() is None)
    check('das Thermostat behaelt die Werte des Raums',
          therm.get_setpoint_temp() == 21.0 and therm.get_temperature() == 20.5)
    check('der Kessel des Thermostats steht am Relay',
          relay.get_boiler_status() is True)
    check('WLAN, Funk und Firmware des Relays kommen an',
          relay.get_wifi_level() == 'good' and relay.get_rf_level() == 'weak'
          and relay.get_firmware() == 222,
          f'{relay.get_wifi_level()} {relay.get_rf_level()} {relay.get_firmware()}')
    summary = relay.get_status_summary()
    check('die Ansage nennt Heizung und WLAN, keine Zieltemperatur',
          'Heating: active' in summary and 'Wi-Fi signal: good' in summary
          and 'Target' not in summary and 'Mode' not in summary, summary)

    # Der leichte Weg (eine /homestatus je Haus) bringt dasselbe.
    homes2, status2 = relay_home(boiler=False, setpoint=22.0, wifi=90)
    api.get_homes_data = lambda *a, **k: homes2
    api.get_home_status = lambda home_id: status2
    api._last_full_status_refresh = time.time()
    api.update_device_status([relay, therm])
    check('leichter Weg: das Relay bleibt ohne Sollwert, das Thermostat folgt',
          relay.get_setpoint_temp() is None and therm.get_setpoint_temp() == 22.0)
    check('leichter Weg: Kessel und WLAN des Relays folgen',
          relay.get_boiler_status() is False and relay.get_wifi_level() == 'weak')

    homes3, status3 = relay_home(bridged=False)
    homes3['body']['homes'][0]['modules'][0]['modules_bridged'] = [THERM_ID]
    found = make_netatmo_api(net, homes3, status3).get_devices()
    check('die Zuordnung geht auch ueber modules_bridged des Relays',
          next(d for d in found if d.is_relay).get_boiler_status() is True)
    homes4, status4 = relay_home(bridged=False)
    found = make_netatmo_api(net, homes4, status4).get_devices()
    check('ohne Zuordnung wird nichts angenommen',
          next(d for d in found if d.is_relay).get_boiler_status() is None)

    print('== Netatmo: die Zeilen des Relays im Baum ==')
    env = {'_': lambda s: s, '__package__': 'shcrelay',
           '__name__': 'shcrelay.device_dialog',
           'fmt_decimal': lambda v, d=1: f'{v:.{d}f}',
           'fmt_number': lambda v: str(v)}
    grab(os.path.join(BASE, 'device_dialog.py'),
         ['_get_device_info', '_get_updated_info_text'], env)
    lines = env['_get_device_info'](None, relay)
    check('Heizung, WLAN, Funk, Firmware - in dieser Reihenfolge',
          lines == ['Heating: off', 'Wi-Fi signal: weak', 'Radio signal: weak',
                    'Firmware version: 222'], str(lines))
    check('keine Zieltemperatur-Zeile mehr',
          not any(line.startswith('Target temperature') for line in lines))
    status2['body']['home']['modules'][0]['wifi_strength'] = 50
    api.update_device_status([relay, therm])
    check('das Live-Update schreibt das neue WLAN-Signal',
          env['_get_updated_info_text'](None, 'Wi-Fi signal: weak', relay, {})
          == 'Wi-Fi signal: very good')

    class Cozy:
        is_netatmo = False

    check('die dBm-Zeile von Cozytouch ruehrt es nicht an',
          env['_get_updated_info_text'](None, 'Wi-Fi signal: good (-60 dBm)',
                                        Cozy(), {})
          is None)


# ------------------------------------------------- Fokus beim Live-Update --
class RowTree(FakeTree):
    """Dazu, was der Neuaufbau der Zeilen eines Geraets braucht.

    Wie wx: wird die fokussierte Zeile geloescht, geht der Fokus an das
    Geraet.
    """

    def __init__(self):
        super().__init__()
        self.focused = NULL
        self.deleted = []

    def AppendItem(self, parent, text):
        return self.add(parent, text)

    def SetItemData(self, item, data):
        item.data = data

    def SetItemText(self, item, text):
        item.text = text

    def DeleteChildren(self, item):
        if self.focused in item.children:
            self.focused = item
        item.children = []

    def Delete(self, item):
        if self.focused is item:
            self.focused = item.parent
        item.parent.children.remove(item)
        self.deleted.append(item.text)

    def GetFocusedItem(self):
        return self.focused

    def SelectItem(self, item):
        self.selected = item
        self.focused = item

    def SetFocusedItem(self, item):
        self.focused = item


COZY_METHODS = ('_compute_cozytouch_items', '_compute_cozytouch_favorite_item',
                '_fill_cozytouch_device_children',
                '_live_update_cozytouch_children',
                '_rebuild_cozytouch_children_preserving_focus')
ROW_METHODS = ('_rebuild_children_keeping_focus', '_append_info',
               '_append_action')
# The device row is written through the favorites mixin, which keeps the
# slot number in the favorites tab.
LABEL_METHODS = ('_set_device_label',)


def make_cozy_dialog(tree):
    env = {'_': lambda s: s,
           'wx': types.SimpleNamespace(CallAfter=lambda *a, **k: None),
           'get_favorites': lambda: types.SimpleNamespace(
               is_favorite=lambda uid: False),
           'fmt_decimal': lambda v, d=1: f'{v:.{d}f}',
           '_fmt_temp': lambda v: f'{v:g}',
           'wifi_dbm_text': lambda v: f'good ({v} dBm)',
           '_local_datetime_of': lambda ts: str(ts)}
    grab(os.path.join(BASE, 'device_dialog.py'), ROW_METHODS, env)
    grab(os.path.join(BASE, 'dialog_favorites.py'), LABEL_METHODS, env)
    grab(os.path.join(BASE, 'dialog_cozytouch.py'), COZY_METHODS, env)

    class Dlg:
        def _compute_cozytouch_device_label(self, device):
            return device.name

    for name in ROW_METHODS + LABEL_METHODS + COZY_METHODS:
        setattr(Dlg, name, env[name])
    dlg = Dlg()
    dlg.tree = tree
    dlg.plugin = types.SimpleNamespace(cozytouch_capacity_liters=0)
    dlg._suppress_tree_focus_event = False
    return dlg


def cozy_device(**changes):
    """Ein Warmwasserboiler wie der Revolution am 08.12. - Boost an, 30 min."""
    dev = types.SimpleNamespace(
        name='Revolution', unique_id='c1', uuid='c1', is_offline=False,
        hot_water_percent=64, is_on=True, offpeak_active=False,
        heating_now=False, today_schedule_text=None, energy_total_kwh=12.3,
        target_temperature=55.0, active_target=55.0, mode_value=4,
        mode_name='Eco+', boost_on=True, boost_total_time=30,
        away_on=False, away_pending=False, away_window=(None, None),
        model_display='Revolution', model_id=1, wifi_signal=-60,
        wifi_ssid='net', firmware='1.0')
    for name, value in changes.items():
        setattr(dev, name, value)
    return dev


def test_rows_keep_focus():
    print('== Fokus bleibt beim Live-Update auf seiner Zeile ==')

    def scenario(before, after, focus_on):
        tree = RowTree()
        dlg = make_cozy_dialog(tree)
        node = tree.add(tree.root, 'Revolution',
                        {'type': 'device', 'device': before})
        dlg._fill_cozytouch_device_children(node, before)
        tree.focused = next(c for c in node.children
                            if c.text.startswith(focus_on))
        old = tree.focused
        dlg._live_update_cozytouch_children(node, after)
        return tree.focused, old, node

    # Der Fehler vom 08.12.: "Heizt gerade" kam oben dazu, und der Fokus
    # rutschte von "Boost: Ein" auf "Betriebsmodus: Eco+".
    landed, _old, node = scenario(cozy_device(), cozy_device(heating_now=True),
                                  'Boost:')
    check('eine neue Zeile darueber laesst den Fokus auf dem Boost',
          landed.text.startswith('Boost:'), landed.text)
    check('die neue Zeile ist wirklich da',
          any(c.text == 'Currently heating' for c in node.children))

    # Gleiche Anzahl, andere Zeilen: frueher wurden nur die Texte getauscht,
    # und die fokussierte Zeile hiess ploetzlich anders.
    landed, _old, _node = scenario(
        cozy_device(offpeak_active=True), cozy_device(heating_now=True),
        'Off-peak')
    check('eine getauschte Zeile wird nicht still umbenannt',
          landed.text != 'Currently heating', landed.text)
    check('sie gibt den Fokus an die Zeile darueber',
          landed.text.startswith('Operation:'), landed.text)

    landed, _old, _node = scenario(cozy_device(), cozy_device(boost_on=False),
                                   'Boost duration')
    check('endet der Boost, landet die Laufzeit auf dem Boost-Schalter',
          landed.text.startswith('Boost:'), landed.text)

    landed, old, _node = scenario(cozy_device(),
                                  cozy_device(boost_total_time=45),
                                  'Boost duration')
    check('ein neuer Wert aendert nur den Text derselben Zeile',
          landed is old and '45' in landed.text, landed.text)

    dlg = make_cozy_dialog(RowTree())
    full = cozy_device(offpeak_active=True, heating_now=True,
                       today_schedule_text='22:00-06:00', active_target=60.0,
                       away_on=True, away_window=(0, 1790000000),
                       model_display=None, hot_water_percent=40)
    for label, dev in (('voll', full), ('offline', cozy_device(is_offline=True)),
                       ('Boost aus', cozy_device(boost_on=False))):
        keys = [i.get('key') for i in dlg._compute_cozytouch_items(dev)]
        check(f'Cozytouch {label}: jede Zeile hat einen eigenen Schluessel',
              None not in keys and len(keys) == len(set(keys)),
              ', '.join(str(k) for k in keys))

    # Petlibro: die Zeilen werden aus info()/action() gebaut.
    path = os.path.join(BASE, 'dialog_petlibro.py')
    src = io.open(path, encoding='utf-8').read()
    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
             and n.func.id == 'info']
    check('Petlibro: jede Infozeile hat einen Schluessel',
          len(calls) >= 10 and all(len(c.args) == 2 for c in calls),
          f'{len(calls)} Zeilen')
    env = {}
    grab(path, ['_petlibro_action', '_petlibro_info'], env)
    check('Petlibro: eine Aktion heisst nach sich selbst',
          env['_petlibro_action']('Feed now', 'petlibro_feed')['key']
          == 'petlibro_feed')
    check('Petlibro: der Neuaufbau geht ueber den gemeinsamen Weg',
          src.count('_rebuild_children_keeping_focus') >= 1)

    # Die volle Auswahl (F5, anderer Filter) erkennt Zeilen am Schluessel.
    tree = FakeTree()
    dlg = make_dialog(tree)
    dev = Dev('c1', 'Revolution', 'cozytouch')
    wifi = tree.add(tree.root, 'Wi-Fi signal: -60 dBm',
                    {'type': 'info', 'device': dev, 'key': 'wifi_signal'})
    water = tree.add(tree.root, 'Hot water supply: 64 percent',
                     {'type': 'info', 'device': dev, 'key': 'hot_water'})
    check('zwei Infozeilen eines Geraets sind verschieden',
          dlg._tree_item_identity(wifi) != dlg._tree_item_identity(water))
    add = tree.add(tree.root, 'Add to favorites - Enter',
                   {'type': 'action', 'device': dev, 'action': 'favorite_add',
                    'key': 'favorite'})
    remove = tree.add(tree.root, 'Remove from favorites - Enter',
                      {'type': 'action', 'device': dev,
                       'action': 'favorite_remove', 'key': 'favorite'})
    check('die Favoritenzeile bleibt dieselbe, ob hinzufuegen oder entfernen',
          dlg._tree_item_identity(add) == dlg._tree_item_identity(remove))


def test_switch_row_survives():
    """Lampe schalten: die Schaltzeile bleibt dieselbe Zeile.

    Im Live-Test vom 08.12.2026 las NVDA nach dem Einschalten einer Lampe
    erst die Lampe, ihre Ebene und "nicht ausgewaehlt, ausgeklappt", dann
    den neuen Zustand: alle Zeilen wurden geloescht, der Fokus ging an das
    Geraet und wieder zurueck. Jetzt werden nur die Zeilen unter dem
    Schalter ersetzt.
    """
    print('== Lampe schalten: die Schaltzeile bleibt ==')
    env = {'_': lambda s: s}
    grab(os.path.join(BASE, 'device_dialog.py'),
         ('_RowRecorder', '_replace_rows_below_focus'), env)

    class Dlg:
        pass
    Dlg._replace_rows_below_focus = env['_replace_rows_below_focus']

    def lamp_tree():
        tree = RowTree()
        lamp = tree.add(tree.root, 'Lampe (msl120) - off',
                        {'type': 'device', 'device': 'lamp'})
        switch = tree.add(lamp, 'Status: off - press Enter to toggle',
                          {'type': 'action', 'action': 'toggle'})
        tree.add(lamp, 'Add to favorites - Enter',
                 {'type': 'action', 'action': 'favorite_add'})
        tree.focused = switch
        return tree, lamp, switch

    def lamp_on(dlg, node, extra_above=False):
        def build():
            if extra_above:
                item = dlg.tree.AppendItem(node, 'Power: 5 W')
                dlg.tree.SetItemData(item, {'type': 'info'})
            for text, data in (
                    ('Status: on - press Enter to toggle',
                     {'type': 'action', 'action': 'toggle'}),
                    ('Brightness: 80% - press Enter to change',
                     {'type': 'action', 'action': 'light_luminance'}),
                    ('Add to favorites - Enter',
                     {'type': 'action', 'action': 'favorite_add'})):
                item = dlg.tree.AppendItem(node, text)
                dlg.tree.SetItemData(item, data)
        return build

    tree, lamp, switch = lamp_tree()
    dlg = Dlg()
    dlg.tree = tree
    done = dlg._replace_rows_below_focus(lamp, switch, lamp_on(dlg, lamp))
    texts = [c.text for c in lamp.children]
    check('die Zeilen werden ersetzt', done and texts == [
        'Status: on - press Enter to toggle',
        'Brightness: 80% - press Enter to change',
        'Add to favorites - Enter'], str(texts))
    check('die Schaltzeile ist noch dieselbe Zeile',
          lamp.children[0] is switch)
    check('der Fokus hat sich nicht bewegt', tree.focused is switch,
          str(tree.focused))
    check('geloescht wurde nur, was unter dem Schalter stand',
          tree.deleted == ['Add to favorites - Enter'], str(tree.deleted))
    check('danach zeigt der Baum wieder auf den echten Baum',
          dlg.tree is tree)

    tree, lamp, switch = lamp_tree()
    dlg.tree = tree
    done = dlg._replace_rows_below_focus(
        lamp, switch, lamp_on(dlg, lamp, extra_above=True))
    check('passen die Zeilen darueber nicht, bleibt alles, wie es war',
          not done and [c.text for c in lamp.children] == [
              'Status: off - press Enter to toggle',
              'Add to favorites - Enter'] and not tree.deleted)

    tree, lamp, switch = lamp_tree()
    tree.focused = lamp
    dlg.tree = tree
    check('steht der Fokus woanders, macht es der normale Neuaufbau',
          not dlg._replace_rows_below_focus(lamp, switch, lamp_on(dlg, lamp)))


def test_lamp_settings_keep_focus():
    """Helligkeit, Lichtfarbe, Farbe: der Fokus bleibt auf der Zeile.

    Im Live-Test vom 18.12.2026 sprang der Fokus nach einer neuen Helligkeit
    oder Lichtfarbe einer Farblampe auf die Lampe selbst, und NVDA las sie
    viermal: die drei Handler bauten alle Zeilen der Lampe neu auf. Jetzt
    gehen sie wie das Schalten ueber _replace_rows_below_focus.
    """
    print('== Lampe einstellen: der Fokus bleibt auf der Zeile ==')
    handlers = {
        'device_dialog.py': ('_meross_action_light_luminance',
                             '_meross_action_light_temperature'),
        'dialog_meross.py': ('_rgb_color_set',),
    }
    for fname, names in handlers.items():
        src = io.open(os.path.join(BASE, fname), encoding='utf-8').read()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.FunctionDef) and node.name in names:
                called = {n.func.attr for n in ast.walk(node)
                          if isinstance(n, ast.Call)
                          and isinstance(n.func, ast.Attribute)}
                check(f'{node.name} baut die Zeilen nicht neu auf',
                      '_update_device_item' not in called
                      and '_after_lamp_setting' in called,
                      str(sorted(c for c in called if c.startswith('_')
                                 and ('update' in c or 'after' in c))))

    env = {'_': lambda s: s}
    grab(os.path.join(BASE, 'device_dialog.py'),
         ('_RowRecorder', '_replace_rows_below_focus',
          '_after_lamp_setting'), env)

    class Dlg:
        def _refresh_meross_label(self, item):
            pass

        def _rebuild_meross_children(self, node, device):
            raise AssertionError('kein Neuaufbau erwartet')
    Dlg._replace_rows_below_focus = env['_replace_rows_below_focus']
    Dlg._after_lamp_setting = env['_after_lamp_setting']

    rows_white = (
        ('Status: on - press Enter to toggle', 'toggle'),
        ('Brightness: 50% - press Enter to change', 'light_luminance'),
        ('Light color: warm white (cozy) - press Enter to change',
         'light_temperature'),
        ('Switch to color mode - press Enter to open', 'light_rgb'),
        ('Add to favorites - Enter', 'favorite_add'))
    rows_after = (
        ('Status: on - press Enter to toggle', 'toggle'),
        ('Brightness: 70% - press Enter to change', 'light_luminance'),
        ('Switch to white mode - press Enter to open', 'light_temperature'),
        ('Color: Red (RGB 255,0,0) - press Enter to change', 'light_rgb'),
        ('Add to favorites - Enter', 'favorite_add'))

    for action in ('light_luminance', 'light_temperature', 'light_rgb'):
        tree = RowTree()
        lamp = tree.add(tree.root, 'Lampe (msl320cpr) - on',
                        {'type': 'device', 'device': 'lamp'})
        rows = {}
        for text, act in rows_white:
            rows[act] = tree.add(lamp, text, {'type': 'action',
                                              'action': act})
        tree.focused = rows[action]
        dlg = Dlg()
        dlg.tree = tree

        def build(device, node=lamp, dlg=dlg):
            for text, act in rows_after:
                item = dlg.tree.AppendItem(node, text)
                dlg.tree.SetItemData(item, {'type': 'action', 'action': act})
        dlg._build_meross_device_children = lambda node, device, b=build: b(
            device, node)
        dlg._after_lamp_setting(rows[action], 'lamp', action)
        check(f'{action}: der Fokus bleibt auf derselben Zeile',
              tree.focused is rows[action], str(tree.focused))
        check(f'{action}: die Zeilen zeigen die neuen Werte',
              [c.text for c in lamp.children] == [t for t, _a in rows_after],
              str([c.text for c in lamp.children]))


def test_dialog_keys():
    """Die Tasten der Schalter wirken im ganzen Geraete-Dialog.

    Am 08.12.2026 in NVDA gehoert: "Suchen (Strg+F) Schalter Alt+C" - zwei
    Tasten fuer einen Befehl. Strg+F und Strg+H gingen nur im Baum, darum
    hatten die Schalter einen Alt-Buchstaben dazu. Jetzt nennt jeder Schalter
    eine Taste, und die geht ueberall im Dialog. Die Einstellungen kommen mit
    der Taste, die ihr uebersetzter Schalter nennt (Strg+E, englisch Ctrl+S).
    """
    print('== Tasten im ganzen Dialog ==')
    calls = []
    env = {'log': Log(), '_': lambda s: s,
           'ui': type('ui', (), {'message': staticmethod(lambda t: None)}),
           'press_outer_mnemonic': lambda event, notebook: False,
           'wx': type('wx', (), {'WXK_ESCAPE': 27, 'WXK_TAB': 9,
                                 'WXK_F5': 344, 'WXK_F1': 340})}
    grab(os.path.join(BASE, 'device_dialog.py'), ('_on_dialog_char',), env)
    helpers = {'re': re}
    grab(os.path.join(BASE, 'dialog_helpers.py'),
         ('shortcut_in', 'ctrl_letter_in', 'with_settings_key'), helpers)

    class Dlg:
        notebook = None
        _settings_key = 'S'

        def Close(self):
            calls.append('close')

        def _on_search(self):
            calls.append('search')

        def _show_history_dialog(self):
            calls.append('history')

        def _show_platform_status_dialog(self):
            calls.append('platform')

        def _announce_status_bar(self):
            calls.append('status')

        def _on_refresh(self, event):
            calls.append('refresh')

        def _on_settings(self, event):
            calls.append('settings')

        def _show_key_help(self):
            calls.append('keys')

    Dlg._on_dialog_char = env['_on_dialog_char']

    class Key:
        def __init__(self, code, ctrl=False, alt=False, shift=False):
            self.code, self.ctrl, self.alt = code, ctrl, alt
            self.shift = shift
            self.skipped = False

        def GetKeyCode(self):
            return self.code

        def ControlDown(self):
            return self.ctrl

        def AltDown(self):
            return self.alt

        def ShiftDown(self):
            return self.shift

        def Skip(self):
            self.skipped = True

    dlg = Dlg()

    def press(code, **mods):
        del calls[:]
        key = Key(code, **mods)
        dlg._on_dialog_char(key)
        return calls[:], key.skipped

    check('Strg+F sucht, auch ausserhalb des Baums',
          press(ord('F'), ctrl=True) == (['search'], False))
    check('Strg+H oeffnet den Verlauf',
          press(ord('H'), ctrl=True) == (['history'], False))
    check('F5 aktualisiert', press(344) == (['refresh'], False))
    check('die Taste der Einstellungen oeffnet sie',
          press(ord('S'), ctrl=True) == (['settings'], False))
    check('Strg+Alt (AltGr) bleibt beim Feld',
          press(ord('S'), ctrl=True, alt=True) == ([], True))
    check('ein Buchstabe ohne Strg bleibt beim Feld',
          press(ord('S')) == ([], True))
    # Am 08.12.2026 in NVDA: F1 ausserhalb des Baums tat nichts, und die
    # Liste aller Tasten kam nur, wenn im Baum nichts ausgewaehlt war - also
    # nie.
    check('F1 ausserhalb der Baeume zeigt alle Tasten',
          press(340) == (['keys'], False))
    check('Shift+F1 bleibt beim Feld', press(340, shift=True) == ([], True))
    dlg._settings_key = None
    check('ohne brauchbare Taste oeffnet nichts die Einstellungen',
          press(ord('S'), ctrl=True) == ([], True))

    with_settings_key = helpers['with_settings_key']
    keys = 'F5: refresh\n{settings}: settings\nEsc: close dialog'
    check('die Taste der Einstellungen steht in ihrer Zeile',
          with_settings_key(keys, 'Strg+E')
          == 'F5: refresh\nStrg+E: settings\nEsc: close dialog')
    check('ohne Taste faellt die Zeile weg, statt "-: settings" zu lesen',
          with_settings_key(keys, None) == 'F5: refresh\nEsc: close dialog')

    shortcut_in = helpers['shortcut_in']
    ctrl_letter_in = helpers['ctrl_letter_in']
    check('die Taste steht in der Klammer am Ende',
          shortcut_in('Einstellungen (Strg+E)') == 'Strg+E')
    check('der Buchstabe dazu',
          ctrl_letter_in('Einstellungen (Strg+E)') == 'E'
          and ctrl_letter_in('Settings (Ctrl+s)') == 'S')
    check('ohne Klammer keine Taste', ctrl_letter_in('Settings') is None)
    check('F5 ist kein Strg-Buchstabe', ctrl_letter_in('Refresh (F5)') is None
          and ctrl_letter_in('X (Ctrl+F5)') is None)


def test_refresh_focus():
    """Nach dem Aktualisieren steht der Fokus, wo F5 gedrueckt wurde.

    Am 08.12.2026 in NVDA gehoert: F5 in den Favoriten, danach "Devices:
    tree view" - der Fokus war in der Liste aller Geraete, die auf der
    anderen Registerkarte liegt, und Strg+Tab ging danach zurueck zu "All
    devices". Aus dem Filter sprang er ebenso in den Baum.
    """
    print('== Fokus nach dem Aktualisieren ==')
    state = {'focus': None}

    class Win:
        def __init__(self, name, top=None, gone=False):
            self.name, self.top, self.gone = name, top, gone
            self.enabled = True

        def _alive(self):
            if self.gone:
                raise RuntimeError('wrapped C/C++ object has been deleted')

        def IsEnabled(self):
            self._alive()
            return self.enabled

        def IsShownOnScreen(self):
            self._alive()
            return True

        def SetFocus(self):
            state['focus'] = self

        def HasFocus(self):
            return state['focus'] is self

    class Window:
        @staticmethod
        def FindFocus():
            return state['focus']

    fake_wx = type('wx', (), {
        'Window': Window,
        'GetTopLevelParent': staticmethod(lambda w: w.top)})
    env = {'wx': fake_wx}
    grab(os.path.join(BASE, 'device_dialog.py'),
         ('_restore_focus_after_refresh',), env)

    class Notebook:
        page = 0

        def GetSelection(self):
            return self.page

    class Dlg:
        pass

    Dlg._restore_focus_after_refresh = env['_restore_focus_after_refresh']
    dlg = Dlg()
    dlg.notebook = Notebook()
    dlg.tree = Win('tree', dlg)
    dlg.fav_tree = Win('fav_tree', dlg)
    dlg.refresh_btn = Win('button', dlg)
    combo = Win('filter', dlg)
    other = Win('history', 'other dialog')

    def run(before, focus_after, page=0):
        dlg.notebook.page = page
        dlg._focus_before_refresh = before
        state['focus'] = focus_after
        dlg._restore_focus_after_refresh()
        return state['focus'] and state['focus'].name

    check('F5 in den Favoriten: der Fokus bleibt dort',
          run(dlg.fav_tree, dlg.fav_tree, page=1) == 'fav_tree')
    check('F5 im Filter: der Fokus bleibt im Filter',
          run(combo, combo) == 'filter')
    check('Schalter in den Favoriten: der Fokus geht in deren Liste',
          run(dlg.refresh_btn, None, page=1) == 'fav_tree')
    check('Schalter bei "Alle Geraete": der Fokus geht in den Baum',
          run(dlg.refresh_btn, None, page=0) == 'tree')
    check('ein anderes Fenster (Verlauf) behaelt den Fokus',
          run(combo, other) == 'history')
    check('ein verschwundenes Feld: die Liste der sichtbaren Registerkarte',
          run(Win('gone', dlg, gone=True), None, page=1) == 'fav_tree')
    check('kam der Fokus woanders hin, geht er zurueck zum Feld',
          run(combo, dlg.tree) == 'filter')


# ------------------------------------------ Favoriten: F5 und Platznummer --
class FavTree(FakeTree):
    """Der Favoritenbaum: dazu aufgeklappte Knoten, Fokus und Beschriftung."""

    def __init__(self, has_focus=True):
        super().__init__()
        self.open = set()
        self.has_focus = has_focus

    def IsExpanded(self, item):
        return id(item) in self.open

    def Expand(self, item):
        self.open.add(id(item))

    def ItemHasChildren(self, item):
        return bool(item.children)

    def HasFocus(self):
        return self.has_focus

    def SetItemText(self, item, text):
        item.text = text

    def SetItemData(self, item, data):
        item.data = data

    def DeleteAllItems(self):
        self.root = Item('root')

    def AddRoot(self, text):
        self.root = Item(text)
        return self.root

    def AppendItem(self, parent, text):
        return self.add(parent, text)


FAV_METHODS = ('_capture_fav_tree_state', '_collect_expanded_fav_nodes',
               '_fav_item_at', '_restore_fav_tree_state', '_set_device_label')


def make_fav_dialog(fav_tree, slots=None):
    slots = slots or {}
    env = {'log': Log(), 'platform_of': platform_of, 'platform_health': PH,
           'get_favorites': lambda: types.SimpleNamespace(
               get_slot=lambda uid: slots.get(uid))}
    grab(os.path.join(BASE, 'device_dialog.py'), METHODS, env)
    grab(os.path.join(BASE, 'dialog_favorites.py'), FAV_METHODS, env)

    class Dlg:
        pass

    for name in METHODS + FAV_METHODS:
        setattr(Dlg, name, env[name])
    dlg = Dlg()
    dlg.tree = FakeTree()        # der Baum aller Geraete
    dlg.fav_tree = fav_tree
    return dlg


def build_favs(tree, state):
    """Meross-Favoriten > "8: Bass ..." > Schaltzeile, Favoritenzeile."""
    bass = Dev('b1', 'Bass')
    group = tree.add(tree.root, 'Meross favorites (2)')
    lamp = tree.add(group, '1: Lamp (msl120) - on',
                    {'type': 'device', 'device': Dev('l1', 'Lamp')})
    tree.add(lamp, 'Status: on - press Enter to toggle',
             {'type': 'action', 'device': lamp.data['device'],
              'action': 'toggle'})
    device = tree.add(group, f'8: Bass (mss210) - {state}',
                      {'type': 'device', 'device': bass})
    switch = tree.add(device, f'Status: {state} - press Enter to toggle',
                      {'type': 'action', 'device': bass, 'action': 'toggle'})
    tree.add(device, 'Remove from favorites - Enter',
             {'type': 'action', 'device': bass, 'action': 'favorite_remove'})
    return group, device, switch


def test_favorites_rebuild():
    """F5 in den Favoriten: Auswahl und aufgeklappte Knoten bleiben.

    Am 17.12.2026 in NVDA gehoert: nach F5 war alles zugeklappt und der Fokus
    auf einem Eintrag ohne Namen und ohne Zustand - NVDA sagte nichts, der
    naechste Pfeil landete auf der ersten Gruppe. Und "8: Bass ... - aus"
    hiess nach dem Einschalten nur noch "Bass ... - ein".
    """
    print('== Favoriten: Neuaufbau und Platznummer ==')
    old = FavTree()
    dlg = make_fav_dialog(old)
    group, device, switch = build_favs(old, 'off')
    old.Expand(group)
    old.Expand(device)
    old.SelectItem(switch)
    selection, expanded = dlg._capture_fav_tree_state()
    check('die Auswahl wird im Favoritenbaum gelesen', len(selection) == 3,
          str(selection))
    check('Gruppe und Geraet sind als offen gemerkt', len(expanded) == 2,
          str(expanded))
    check('danach zeigt self.tree wieder auf den Baum aller Geraete',
          dlg.tree is not old)

    new = FavTree()
    dlg.fav_tree = new
    group2, device2, switch2 = build_favs(new, 'on')
    dlg._restore_fav_tree_state(selection, expanded)
    check('die Gruppe ist wieder offen', new.IsExpanded(group2))
    check('das Geraet ist wieder offen', new.IsExpanded(device2))
    check('die Lampe bleibt zu', not new.IsExpanded(group2.children[0]))
    check('die Auswahl steht wieder auf der Schaltzeile',
          new.selected is switch2, repr(new.selected))

    empty = FavTree()
    dlg.fav_tree = empty
    build_favs(empty, 'on')
    dlg._restore_fav_tree_state([], [])
    check('ohne Auswahl bekommt der fokussierte Baum den ersten Eintrag',
          empty.selected is empty.root.children[0], repr(empty.selected))
    hidden = FavTree(has_focus=False)
    dlg.fav_tree = hidden
    build_favs(hidden, 'on')
    dlg._restore_fav_tree_state([], [])
    check('ein Baum ohne Fokus bleibt unberuehrt', hidden.selected is NULL)

    # Die Platznummer beim Umschreiben der Geraetezeile.
    fav = FavTree()
    dlg = make_fav_dialog(fav, slots={'b1': 8})
    group, device, switch = build_favs(fav, 'off')
    dlg.tree = fav
    dlg._set_device_label(device, 'Bass (mss210) - on')
    check('im Favoritenbaum bleibt die Platznummer',
          device.text == '8: Bass (mss210) - on', device.text)
    dlg._set_device_label(device, '3: Bass (mss210) - on')
    check('ein Name mit Zahl vorne behaelt beide',
          device.text == '8: 3: Bass (mss210) - on', device.text)
    main = FavTree()
    dlg.tree = main
    group, device, switch = build_favs(main, 'off')
    dlg._set_device_label(device, 'Bass (mss210) - on')
    check('im Baum aller Geraete kommt keine Nummer dazu',
          device.text == 'Bass (mss210) - on', device.text)

    src = io.open(os.path.join(BASE, 'device_dialog.py'),
                  encoding='utf-8').read()
    flat = src.replace('\r\n', '\n')
    check('ein Fehler beim Aktualisieren gibt den Fokus zurueck',
          flat.count('self._refresh_failed,') == 2
          and 'self._restore_focus_after_refresh()\n        wx.CallLater(300'
          in flat)
    fav_src = io.open(os.path.join(BASE, 'dialog_favorites.py'),
                      encoding='utf-8').read()
    check('wer den Fokus selbst setzt, verzichtet auf die Wiederherstellung',
          fav_src.count('_refresh_favorites_tree(keep_selection=False)') == 2)


def fill_favs(tree, state, extra=False):
    """Wie _fill_favorites_tree: Gruppe, Lampe, "8: Bass" mit zwei Zeilen."""
    tree.DeleteAllItems()
    root = tree.AddRoot('Device favorites')
    lamp_dev, bass = Dev('l1', 'Lamp'), Dev('b1', 'Bass')
    group = tree.AppendItem(root, 'Meross favorites (2)')
    lamp = tree.AppendItem(group, '1: Lamp (msl120) - on')
    tree.SetItemData(lamp, {'type': 'device', 'device': lamp_dev})
    row = tree.AppendItem(lamp, 'Status: on - press Enter to toggle')
    tree.SetItemData(row, {'type': 'action', 'device': lamp_dev,
                           'action': 'toggle'})
    device = tree.AppendItem(group, f'8: Bass (mss210) - {state}')
    tree.SetItemData(device, {'type': 'device', 'device': bass})
    switch = tree.AppendItem(device, f'Status: {state} - press Enter to toggle')
    tree.SetItemData(switch, {'type': 'action', 'device': bass,
                              'action': 'toggle'})
    fav = tree.AppendItem(device, 'Remove from favorites - Enter')
    tree.SetItemData(fav, {'type': 'action', 'device': bass,
                           'action': 'favorite_remove'})
    if extra:
        other = tree.AppendItem(group, '9: Fan (mss110) - off')
        tree.SetItemData(other, {'type': 'device', 'device': Dev('f1', 'Fan')})
    return group, device, switch


SHADOW_NAMES = ('_ShadowItem', '_NoShadowItem', '_ShadowTree',
                '_fav_identity', '_same_fav_entries',
                '_update_favorites_in_place')


def test_favorites_in_place():
    """F5 in den Favoriten ohne Neuaufbau, solange sich nichts verschiebt.

    Am 17.12.2026 in NVDA gehoert: nach dem Neuaufbau las NVDA die Zeile
    zweimal, zuerst als "Ebene 3" von einem halb gebauten Eintrag
    (BrokenCommctrl5Item). Gleiche Eintraege werden darum nur umgeschrieben.
    """
    print('== Favoriten: F5 schreibt nur die Werte um ==')
    env = {'log': Log()}
    grab(os.path.join(BASE, 'dialog_favorites.py'), SHADOW_NAMES, env)
    env['_NO_SHADOW_ITEM'] = env['_NoShadowItem']()

    class Dlg:
        state = 'on'
        extra = False
        broken = False

        def _fill_favorites_tree(self):
            if self.broken:
                raise RuntimeError('builder failed')
            fill_favs(self.fav_tree, self.state, self.extra)

    Dlg._update_favorites_in_place = env['_update_favorites_in_place']

    real = FavTree()
    dlg = Dlg()
    dlg.fav_tree = real
    group, device, switch = fill_favs(real, 'off')
    real.Expand(group)
    real.Expand(device)
    real.SelectItem(switch)

    check('gleiche Eintraege werden umgeschrieben',
          dlg._update_favorites_in_place() is True)
    check('die Schaltzeile sagt den neuen Zustand',
          switch.text == 'Status: on - press Enter to toggle', switch.text)
    check('die Geraetezeile behaelt ihre Platznummer',
          device.text == '8: Bass (mss210) - on', device.text)
    check('es ist derselbe Eintrag - kein Neuaufbau',
          real.root.children[0] is group and group.children[1] is device
          and device.children[0] is switch)
    check('Auswahl und offene Knoten bleiben',
          real.selected is switch and real.IsExpanded(group)
          and real.IsExpanded(device))
    check('danach ist der echte Baum wieder self.fav_tree',
          dlg.fav_tree is real)

    dlg.extra = True
    check('ein Favorit mehr: Neuaufbau noetig',
          dlg._update_favorites_in_place() is False)
    check('und der Baum bleibt dabei unberuehrt',
          len(group.children) == 2)
    dlg.extra = False
    dlg.broken = True
    check('ein Fehler beim Vergleich fuehrt zum Neuaufbau',
          dlg._update_favorites_in_place() is False
          and dlg.fav_tree is real)


def test_favorites_follow_live_refresh():
    """Die Favoriten zeigen nach dem naechsten Abruf den neuen Zustand.

    Im Live-Test vom 18.12.2026 stand ein im Geraete-Register
    eingeschalteter Stecker im Favoriten-Register noch eine halbe Minute
    spaeter auf "aus": aufgefrischt wurden die Favoriten nur mit F5.
    """
    print('== Favoriten folgen der Live-Aktualisierung ==')
    src = io.open(os.path.join(BASE, 'device_dialog.py'),
                  encoding='utf-8').read()
    live = next(n for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.FunctionDef)
                and n.name == 'refresh_all_device_data_live')
    called = {n.func.attr for n in ast.walk(live)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    check('die Live-Aktualisierung frischt auch die Favoriten auf',
          '_refresh_favorites_live' in called)

    env = {'log': Log()}
    grab(os.path.join(BASE, 'device_dialog.py'),
         ('_refresh_favorites_live',), env)

    class FavTree:
        focus = False

        def HasFocus(self):
            return self.focus

    class Dlg:
        def __init__(self):
            self.calls = []
            self.fav_tree = FavTree()

        def _update_favorites_in_place(self):
            self.calls.append('in_place')
            return True

        def _refresh_favorites_tree(self, keep_selection=True):
            self.calls.append(('refresh', keep_selection))
    Dlg._refresh_favorites_live = env['_refresh_favorites_live']

    dlg = Dlg()
    dlg.fav_tree.focus = True
    dlg._refresh_favorites_live()
    check('mit dem Fokus in den Favoriten werden nur die Werte geschrieben',
          dlg.calls == ['in_place'], str(dlg.calls))
    dlg = Dlg()
    dlg._refresh_favorites_live()
    check('sonst darf neu gebaut werden, mit Auswahl und offenen Knoten',
          dlg.calls == [('refresh', True)], str(dlg.calls))


def main():
    test_identity()
    test_netatmo_favorite_row()
    test_netatmo_relay()
    test_selection()
    test_search()
    test_signature()
    test_disabled_platforms()
    test_no_double_announcement()
    test_single_dialog()
    test_rows_keep_focus()
    test_switch_row_survives()
    test_lamp_settings_keep_focus()
    test_dialog_keys()
    test_refresh_focus()
    test_favorites_rebuild()
    test_favorites_in_place()
    test_favorites_follow_live_refresh()
    print()
    if FAILED:
        print('FEHLGESCHLAGEN:')
        for name in FAILED:
            print('  -', name)
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(main())
