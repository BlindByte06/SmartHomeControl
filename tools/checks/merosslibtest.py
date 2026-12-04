# -*- coding: utf-8 -*-
"""Testet die Meross-Anbindung gegen die mitgelieferte meross_iot.

Die anderen Pruefungen arbeiten mit Attrappen, und eine Attrappe antwortet
genau das, was der Test von ihr erwartet. In dieser Luecke lebten zwei
Fehler, bis zur Version 26.10.2:

* Der Wassersensor fragte ``is_triggered`` ab. Das gibt es in keiner Version
  von meross_iot - der Zustand heisst dort ``is_leaking``. Ein Leck wurde nie
  angesagt, nie in die Chronik geschrieben, und der Geraetebaum zeigte
  "kein Wasser". wateralarmtest.py bemerkte es nicht: seine Attrappe
  lieferte ``is_water_detected`` selbst.
* Nach dem ersten Abruf zeigte jeder Sensor eines Hubs auf den HUB. Alle
  tragen dessen uuid, und die Suche nach uuid liefert den Hub zuerst. Ein
  MS100 las danach den ersten Sensor des Hubs statt sich selbst.

Dazu, was ein Abruf die Cloud kostet: meross_iot setzt eine Geraeteklasse aus
Mixins zusammen, und jedes mit eigenem ``async_update`` schickt eine
Nachricht mehr. Gezaehlt wurde immer eine.

Geladen wird meross_iot aus lib/, ohne C-Erweiterungen (die Variablen
*_NO_EXTENSIONS) - so laeuft es auf jedem Python, auch auf dem 3.11 des
Workflows, fuer das lib/ keine passenden .pyd hat. Weder NVDA noch ein Konto
noch das Netz werden gebraucht: der Manager ist eine Attrappe, die Geraete
und ihre Klassen sind die echten.
"""
import asyncio
import importlib
import os
import sys
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BASE = os.environ.get(
    'SHC', os.path.join(ROOT, 'globalPlugins', 'SmartHomeControl'))
LIB = os.path.join(ROOT, 'lib')

FAILED = []


def check(name, cond, detail=''):
    print(f"  {'OK  ' if cond else 'FEHL'}   {name}" + (f'  ({detail})' if detail else ''))
    if not cond:
        FAILED.append(name)


def load():
    """meross_iot aus lib/, das Add-on mit den NVDA-Modulen als Attrappen."""
    for var in ('AIOHTTP_NO_EXTENSIONS', 'MULTIDICT_NO_EXTENSIONS',
                'YARL_NO_EXTENSIONS', 'FROZENLIST_NO_EXTENSIONS',
                'PROPCACHE_NO_EXTENSIONS'):
        os.environ[var] = '1'
    # Die reinen Python-Quellen liegen in beiden Architekturordnern; welcher
    # es ist, spielt ohne Erweiterungen keine Rolle.
    for arch in ('cp313-amd64', 'cp311-win32'):
        path = os.path.join(LIB, '_arch', arch)
        if os.path.isdir(path):
            sys.path.append(path)
            break
    sys.path.append(LIB)

    class _Log:
        def __getattr__(self, name):
            return lambda *a, **k: None

    log_mod = types.ModuleType('logHandler')
    log_mod.log = _Log()
    sys.modules['logHandler'] = log_mod
    addon_mod = types.ModuleType('addonHandler')
    addon_mod.initTranslation = lambda: None
    sys.modules['addonHandler'] = addon_mod
    pkg = types.ModuleType('shc')
    pkg.__path__ = [BASE]
    sys.modules['shc'] = pkg
    devices = importlib.import_module('shc.meross_devices')
    if not devices.load_meross():
        raise SystemExit('meross_iot aus lib/ laesst sich nicht laden')
    api = importlib.import_module('shc.meross_api')
    return devices, api


class Manager:
    """Die Registry des Managers - so viel, wie die Geraete brauchen."""

    def __init__(self):
        self.devs = []

    def find_devices(self, device_uuids=None, **kwargs):
        return [d for d in self.devs
                if device_uuids is None or d.uuid in device_uuids]


def build(cls_name, abilities, base, uuid, manager, **kwargs):
    """Eine Geraeteklasse, wie meross_iot sie aus den Faehigkeiten baut."""
    from meross_iot.device_factory import _build_cached_type
    cls = _build_cached_type(cls_name, abilities, base)
    return cls(device_uuid=uuid, manager=manager, domain='x', port=1,
               dev_name=kwargs.get('name', uuid),
               device_type=kwargs.get('type', 'mss310'), channels=[])


def count_messages(device, answers):
    """Zaehlt, was ein async_update() an die Cloud schickt."""
    sent = []

    async def execute(method, namespace, payload, timeout=None, **kwargs):
        sent.append(namespace)
        return answers.get(namespace, {})

    device._execute_command = execute
    asyncio.run(device.async_update())
    return sent


def test_water(md):
    from meross_iot.controller.subdevice import Ms405Sensor
    from meross_iot.controller.device import HubDevice
    from meross_iot.model.enums import Namespace
    print('== Der Wassersensor liest den Zustand, den meross_iot fuehrt ==')
    manager = Manager()
    hub = HubDevice(device_uuid='HUB', manager=manager, domain='x', port=1,
                    dev_name='Hub', device_type='msh300', channels=[])
    manager.devs.append(hub)
    leak = Ms405Sensor('HUB', 'w1', manager, subDeviceType='ms405',
                       subDeviceName='Bad')
    wrapper = md.MerossDevice(leak)
    check('ein Wassersensor', wrapper.is_water_sensor)
    check('ohne Meldung: unbekannt, nicht "trocken"',
          wrapper.is_water_detected() is None,
          repr(wrapper.is_water_detected()))

    def report(wet, ts):
        asyncio.run(leak.async_handle_subdevice_notification(
            Namespace.HUB_SENSOR_ALL,
            {'id': 'w1', 'online': {'status': 1},
             'waterLeak': {'latestWaterLeak': 1 if wet else 0,
                           'latestSampleTime': ts}}))

    now = int(time.time())
    report(True, now)
    check('meross_iot fuehrt das Leck unter is_leaking', leak.is_leaking is True)
    check('das Add-on sieht das Leck', wrapper.is_water_detected() is True,
          repr(wrapper.is_water_detected()))
    report(False, now + 60)
    check('und wieder trocken', wrapper.is_water_detected() is False,
          repr(wrapper.is_water_detected()))


def make_api(api_mod):
    """MerossAPI ohne Anmeldung, mit eigener Ereignisschleife."""
    api = object.__new__(api_mod.MerossAPI)
    api._running = True
    api._msg_budget = {}
    api._budget_lock = threading.Lock()
    api._last_metrics_fetch = {}
    api._on_throttle_callback = None
    api._last_throttle_notify = 0.0
    api.loop = asyncio.new_event_loop()
    threading.Thread(target=api.loop.run_forever, daemon=True).start()
    return api


def test_hub_group(md, api_mod):
    from meross_iot.controller.subdevice import Ms100Sensor, Ms405Sensor
    from meross_iot.controller.device import HubDevice
    from meross_iot.model.enums import Namespace
    print('== Jeder Sensor am Hub behaelt nach dem Abruf sein eigenes Objekt ==')
    manager = Manager()
    hub = build('msh300:test', {
        Namespace.SYSTEM_ALL.value: {},
        Namespace.HUB_SENSOR_ALL.value: {},
        Namespace.HUB_SUBDEVICELIST.value: {},
    }, HubDevice, 'HUB', manager, name='Hub', type='msh300')
    manager.devs.append(hub)
    leak = Ms405Sensor('HUB', 'w1', manager, subDeviceType='ms405',
                       subDeviceName='Bad')
    cellar = Ms100Sensor('HUB', 't1', manager, subDeviceType='ms100',
                         subDeviceName='Keller')
    attic = Ms100Sensor('HUB', 't2', manager, subDeviceType='ms100',
                        subDeviceName='Dach')
    for sub in (leak, cellar, attic):
        manager.devs.append(sub)
        hub.register_subdevice(sub)

    # Was der Hub auf HUB_SENSOR_ALL antwortet - fuer alle drei Sensoren.
    sensor_all = {'all': [
        {'id': 'w1', 'online': {'status': 1},
         'waterLeak': {'latestWaterLeak': 1,
                       'latestSampleTime': int(time.time())}},
        {'id': 't1', 'online': {'status': 1},
         'temperature': {'latest': 185}, 'humidity': {'latest': 610}},
        {'id': 't2', 'online': {'status': 1},
         'temperature': {'latest': 231}, 'humidity': {'latest': 420}},
    ]}
    answers = {Namespace.SYSTEM_ALL: {'all': {}},
               Namespace.HUB_SENSOR_ALL: sensor_all}
    sent = []

    async def execute(method, namespace, payload, timeout=None, **kwargs):
        sent.append(namespace)
        return answers.get(namespace, {})

    hub._execute_command = execute
    asyncio.run(hub.async_update())
    sent.clear()

    w_hub, w_leak, w_cellar, w_attic = (
        md.MerossDevice(d) for d in (hub, leak, cellar, attic))
    before = (w_cellar.get_temperature(), w_attic.get_temperature())
    check('vor dem Abruf: jeder Sensor seine Temperatur', before == (18.5, 23.1),
          str(before))

    api = make_api(api_mod)
    api.manager = manager
    # Die Reihenfolge ist Absicht: ein Sensor vor dem Hub. Vertreter der
    # Gruppe soll trotzdem der Hub sein.
    group = [w_cellar, w_hub, w_leak, w_attic]
    api.update_device_status(group)

    pairs = ((w_hub, hub), (w_leak, leak), (w_cellar, cellar), (w_attic, attic))
    check('kein Sensor zeigt danach auf den Hub',
          all(w._device is obj for w, obj in pairs),
          str([type(w._device).__name__ for w, _obj in pairs]))
    after = (w_cellar.get_temperature(), w_attic.get_temperature())
    check('nach dem Abruf: weiter jeder seine eigene', after == (18.5, 23.1),
          str(after))
    check('das Leck bleibt sichtbar', w_leak.is_water_detected() is True,
          repr(w_leak.is_water_detected()))
    # Die Batterieabfrage laeuft daneben, mit eigenem Takt und eigener
    # Buchung (_poll_hub_batteries).
    updates = [n for n in sent if n != Namespace.HUB_BATTERY]
    expected = api_mod._update_cost(hub)
    check('der Hub wird pro Abruf einmal gefragt, nicht zweimal',
          len(updates) == expected == 2, f'{len(updates)} Nachrichten: {updates}')
    tokens = api._msg_budget.get('HUB', {}).get('tokens')
    check('und das Budget zaehlt, was gesendet wurde',
          tokens is not None and abs(
              tokens - (api_mod.MEROSS_BUDGET_BURST - len(sent))) < 0.1,
          f'{tokens}')

    print('== Ein uebernommener Sensor kommt zurueck, wenn sein Hub ihn nennt ==')
    # Bei einer Neuanmeldung, bei der der Hub schwieg, wird der Sensor aus
    # der alten Liste uebernommen und als offline markiert. Er blieb das bis
    # zur naechsten Anmeldung, auch wenn der Hub ihn laengst wieder meldete.
    stale = md.MerossDevice(attic)
    old_object = object()
    stale._device = old_object
    stale.is_offline = True
    api._msg_budget.clear()
    api.update_device_status([w_hub, w_cellar, w_leak, stale])
    check('wieder online', stale.is_offline is False)
    check('mit dem Objekt der neuen Sitzung', stale._device is attic,
          type(stale._device).__name__)
    report = api.last_update_report
    check('und nicht zusaetzlich als neu gemeldet',
          not report.get('discovered'), str(report.get('discovered')))
    api.loop.call_soon_threadsafe(api.loop.stop)


def test_cost(api_mod):
    from meross_iot.controller.device import BaseDevice
    from meross_iot.model.enums import Namespace
    print('== Was ein Abruf kostet, steht in der Klasse ==')
    manager = Manager()
    plain = build('mss210:test', {
        Namespace.SYSTEM_ALL.value: {},
        Namespace.CONTROL_TOGGLEX.value: {},
    }, BaseDevice, 'P1', manager)
    runtime = build('mss310:test', {
        Namespace.SYSTEM_ALL.value: {},
        Namespace.SYSTEM_RUNTIME.value: {},
        Namespace.CONTROL_TOGGLEX.value: {},
    }, BaseDevice, 'P2', manager)
    answers = {Namespace.SYSTEM_ALL: {'all': {}},
               Namespace.SYSTEM_RUNTIME: {'runtime': {}}}
    for device, label in ((plain, 'Steckdose ohne Runtime'),
                          (runtime, 'Steckdose mit Runtime')):
        sent = count_messages(device, answers)
        cost = api_mod._update_cost(device)
        check(f'{label}: {len(sent)} Nachricht(en), so viele werden gezaehlt',
              cost == len(sent), f'gezaehlt {cost}, gesendet {sent}')
    check('mit Runtime sind es zwei - gezaehlt wurde frueher eine',
          api_mod._update_cost(runtime) == 2)


def test_switching_charged(api_mod):
    print('== Schalten kostet das Budget wie jede andere Nachricht ==')
    api = make_api(api_mod)

    class Plug:
        uuid = 'P9'
        name = 'Lampe'
        type = 'mss210'

        async def async_turn_on(self, channel=0):
            return None

        async def async_turn_off(self, channel=0):
            return None

    manager = Manager()
    manager.devs.append(Plug())
    api.manager = manager
    api.set_device_state('P9', True)
    tokens = api._msg_budget.get('P9', {}).get('tokens')
    check('ein Schaltbefehl zieht eine Nachricht ab',
          tokens is not None
          and abs(tokens - (api_mod.MEROSS_BUDGET_BURST - 1)) < 0.1, f'{tokens}')
    for _i in range(3 * api_mod.MEROSS_BUDGET_BURST):
        api._charge_budget('P9', 1)
    check('der Benutzer wird nie abgewiesen, das Budget geht nur ins Minus',
          api._msg_budget['P9']['tokens'] >= -api_mod.MEROSS_BUDGET_BURST - 0.1,
          f"{api._msg_budget['P9']['tokens']}")
    check('und die Abfragen warten dann',
          not api._consume_budget('P9', 1, reserve=api_mod.MEROSS_BUDGET_RESERVE))
    api.loop.call_soon_threadsafe(api.loop.stop)


def test_outlet_push(api_mod):
    print('== Eine fremd geschaltete Steckdose wird als Steckdose gemeldet ==')
    # Der Kanal ging bei der Weitergabe verloren; die Chronik schrieb die
    # Schaltung unter die ganze Leiste.
    api = object.__new__(api_mod.MerossAPI)
    api._device_state_cache = {}
    api._wrapped_devices_lock = threading.Lock()
    api.manager = None
    heard = []

    class Outlet:
        def __init__(self, index, name):
            self.channel_index = index
            self.name = name

        def mark_push_update(self, state):
            pass

    class Strip:
        uuid = 'S1'
        name = 'Garten'
        is_multi_channel = True

        def get_channels(self):
            return [Outlet(1, 'Garten: Pumpe'), Outlet(2, 'Garten: Licht')]

    api._wrapped_devices = [Strip()]
    api._on_device_state_changed_callback = (
        lambda *args: heard.append(args))
    target = types.SimpleNamespace(uuid='S1', name='Garten')
    api._process_toggle_notification(
        'S1', {'togglex': [{'channel': 2, 'onoff': 1}]}, [target])
    check('eine Meldung', len(heard) == 1, str(heard))
    check('mit Name und Nummer der Steckdose',
          heard and heard[0][0] == 'Garten: Licht' and heard[0][4] == 2,
          str(heard))


def test_strip_first_push(api_mod):
    print('== Der erste Push einer Leiste meldet nur die geschaltete Steckdose ==')
    # NVDA-Log vom 18.11.2026, 16:35: Ein Timer schaltete "Garten
    # Beleuchtung" ein. Die Leiste schickt im Push JEDE Steckdose mit, der
    # Vergleichsspeicher war seit der Anmeldung leer - angesagt und als
    # "extern" in den Verlauf geschrieben wurde auch "Huettenbeleuchtung:
    # aus", die seit dem Vorabend aus war.
    api = object.__new__(api_mod.MerossAPI)
    api._device_state_cache = {}
    api._wrapped_devices_lock = threading.Lock()
    api.manager = None
    heard = []

    class Outlet:
        def __init__(self, index, name, on):
            self.channel_index = index
            self.name = name
            self.is_on = on

        def mark_push_update(self, state):
            self.is_on = bool(state)

    outlets = [Outlet(1, 'Garten: Beleuchtung', False),
               Outlet(2, 'Garten: Huette', False)]

    class Strip:
        uuid = 'S2'
        name = 'Garten'
        is_multi_channel = True
        is_offline = False

        def get_channels(self):
            return outlets

    api._wrapped_devices = [Strip()]
    api._on_device_state_changed_callback = (
        lambda *args: heard.append(args))
    target = types.SimpleNamespace(uuid='S2', name='Garten')

    def push(first, second):
        api._process_toggle_notification('S2', {'togglex': [
            {'channel': 0, 'onoff': 1},
            {'channel': 1, 'onoff': first},
            {'channel': 2, 'onoff': second}]}, [target])

    push(1, 0)
    check('eine Meldung, nicht zwei', len(heard) == 1, str(heard))
    check('fuer die geschaltete Steckdose',
          heard and heard[0][0] == 'Garten: Beleuchtung' and heard[0][1] is True,
          str(heard))
    heard.clear()
    # Ein verpasster Push (MQTT verband neu): der Abruf zeigt die Huette an,
    # der naechste Push meldet sie wieder aus. Das ist eine Aenderung - der
    # alte Vergleich mit dem letzten Push hielt "aus == aus" fuer keine.
    outlets[1].is_on = True
    push(1, 0)
    check('nach einem verpassten Push: die Aenderung wird gemeldet',
          len(heard) == 1 and heard[0][0] == 'Garten: Huette'
          and heard[0][1] is False, str(heard))


def test_offline_after_sign_in(md):
    from meross_iot.controller.device import BaseDevice
    from meross_iot.model.enums import OnlineStatus
    print('== Ein Geraet, das nach der Anmeldung offline geht, heisst offline ==')
    # is_offline war ein festes False: nur der Platzhalter eines bei der
    # Anmeldung fehlenden Geraets setzte es. Ein Stecker, der spaeter die
    # Verbindung verlor, stand als "Aus" im Menue und bot "einschalten" an.
    manager = Manager()
    plug = BaseDevice(device_uuid='P1', manager=manager, domain='x', port=1,
                      dev_name='Lampe', device_type='mss110', channels=[])
    wrapper = md.MerossDevice(plug)
    plug._online = OnlineStatus.ONLINE
    check('online gemeldet: nicht offline', wrapper.is_offline is False)
    plug._online = OnlineStatus.OFFLINE
    check('offline gemeldet: offline', wrapper.is_offline is True)
    plug._online = OnlineStatus.UNKNOWN
    check('unbekannt (MQTT verbindet neu): nicht offline',
          wrapper.is_offline is False)
    plug._online = OnlineStatus.ONLINE
    check('wieder online: von selbst zurueck', wrapper.is_offline is False)
    wrapper.is_offline = True
    check('markiert bleibt markiert, was auch gemeldet wird',
          wrapper.is_offline is True and wrapper._marked_offline is True)
    wrapper.is_offline = False
    check('und die Markierung laesst sich aufheben', wrapper.is_offline is False)

    # Die Aktualisierung des offenen Menues schreibt die Statuszeile neu. Sie
    # kannte nur An und Aus und machte aus "Status: offline" ein "Status: Aus".
    here = os.path.dirname(os.path.abspath(md.__file__))
    with open(os.path.join(here, 'device_dialog.py'), encoding='utf-8') as f:
        src = f.read()
    start = src.index('def _get_updated_info_text')
    body = src[start:src.index('\n    def ', start + 10)]
    check('die Live-Aktualisierung schreibt "Status: offline"',
          '_("Status: offline")' in body and "is_offline" in body)
    start = src.index('def _update_channel_tree_item_data')
    body = src[start:src.index('\n    def ', start + 10)]
    check('auch fuer eine einzelne Steckdose',
          "is_offline" in body and '_("Offline")' in body)

    # Nach dem Schalten einer Steckdose einer Leiste blieb die Statuszeile
    # des Geraets darueber bis zum naechsten Abruf beim alten Stand.
    start = src.index('def _after_toggle_ok')
    body = src[start:src.index('\n    def ', start + 10)]
    outlet = body[body.index('if channel:'):body.index("'is_light'")]
    check('nach dem Schalten einer Steckdose: die Zeile des Geraets folgt',
          '_update_device_tree_item_data(device_item, device)' in outlet)
    check('und die Steckdose wird an Ort und Stelle aktualisiert',
          '_update_channel_tree_item_data(parent, channel)' in outlet
          and 'return' in outlet)

    # Expand() nach DeleteChildren loest das Aufklapp-Ereignis aus, und das
    # baute die Zeilen ein zweites Mal: die danach ausgewaehlte Zeile gab es
    # nicht mehr, der Fokus stand auf der Statuszeile.
    start = src.index('def _rebuild_meross_children')
    body = src[start:src.index('\n    def ', start + 10)]
    check('der Neuaufbau sperrt das Aufklapp-Ereignis',
          body.index('_rebuilding_children = True')
          < body.index('self.tree.Expand(node)')
          < body.index('_rebuilding_children = False'))
    start = src.index('def _on_item_expanding')
    body = src[start:src.index('\n    def ', start + 10)]
    check('und das Ereignis achtet darauf',
          "'_rebuilding_children'" in body
          and body.index('_rebuilding_children') < body.index('GetItemData'))


def test_revival(md, api_mod):
    from meross_iot.controller.device import BaseDevice
    from meross_iot.model.enums import Namespace, OnlineStatus
    print('== Ein Geraet, das beim Start offline war, kommt zurueck ==')
    # NVDA-Log vom 12.11.2026: zwoelf Geraete meldeten sich im Lauf des
    # Tages an, und das Menue zeigte sie bis zum naechsten Start als offline.
    # Ihr Platzhalter (MerossOfflineDevice) wird von jedem Abruf
    # uebersprungen; erst ein echter Wrapper an seiner Stelle wird wieder
    # abgefragt.
    manager = Manager()
    info = types.SimpleNamespace(
        uuid='K1', dev_name='Kaffee', device_type='mss210',
        online_status=OnlineStatus.OFFLINE, channels=[])
    stand_in = md.MerossOfflineDevice(info)
    check('der Platzhalter ist als offline markiert',
          stand_in.is_offline is True and stand_in._marked_offline is True)
    api = make_api(api_mod)
    api.manager = manager

    def revived():
        api.update_device_status([stand_in])
        return api.last_update_report.get('revived') or []

    check('nicht in der Registry: nichts kommt zurueck', not revived())
    real = build('mss210:revive', {
        Namespace.SYSTEM_ALL.value: {},
        Namespace.CONTROL_TOGGLEX.value: {},
    }, BaseDevice, 'K1', manager, name='Kaffee', type='mss210')
    manager.devs.append(real)
    real._online = OnlineStatus.OFFLINE
    check('in der Registry, aber offline: nichts kommt zurueck', not revived())
    real._online = OnlineStatus.UNKNOWN
    check('unbekannt (MQTT verbindet neu): nichts kommt zurueck',
          not revived())
    real._online = OnlineStatus.ONLINE

    # meross_iot nimmt ein Geraet auf, ohne seinen Zustand zu lesen. Ein
    # Wrapper darauf zeigte "Aus" bis zum naechsten Abruf, und meross_iot
    # schrieb fuer jedes zurueckgekehrte Geraet einen ERROR ins Log.
    sent = []

    async def silent(method, namespace, payload, timeout=None, **kwargs):
        sent.append(namespace)
        raise asyncio.TimeoutError()

    real._execute_command = silent
    check('online, antwortet aber nicht: der Platzhalter bleibt',
          not revived() and sent, str(sent))
    check('meross_iot hat dabei noch keinen Zustand',
          real.last_full_update_timestamp is None)
    sent.clear()
    api._msg_budget.clear()

    async def answer(method, namespace, payload, timeout=None, **kwargs):
        sent.append(namespace)
        return {'all': {'digest': {'togglex': [{'channel': 0, 'onoff': 1}]}}}

    real._execute_command = answer
    back = revived()
    check('online in der Registry: ein echter Wrapper kommt zurueck',
          len(back) == 1 and back[0]._device is real
          and not isinstance(back[0], md.MerossOfflineDevice)
          and back[0].is_offline is False, str(back))
    check('mit der Kennung des Platzhalters (Favoriten, Verlauf)',
          back and back[0].unique_id == stand_in.unique_id)
    check('vorher einmal gefragt: der Zustand ist der des Geraets',
          real.last_full_update_timestamp is not None
          and back and back[0].is_on is True,
          f'{sent}, is_on={back[0].is_on if back else None!r}')
    tokens = api._msg_budget.get('K1', {}).get('tokens')
    check('und die Frage zaehlt im Budget',
          tokens is not None and abs(
              tokens - (api_mod.MEROSS_BUDGET_BURST
                        - api_mod._update_cost(real))) < 0.1, f'{tokens}')
    api.loop.call_soon_threadsafe(api.loop.stop)

    print('== Der zurueckgekehrte Wrapper ersetzt den Platzhalter ==')
    # _swap_revived_meross steht im Scheduler, der wx und ui einbindet:
    # beide als leere Module, und _ wie unter NVDA als eingebaute Funktion.
    import builtins
    for name in ('wx', 'ui', 'tones', 'config', 'gui'):
        sys.modules.setdefault(name, types.ModuleType(name))
    if not hasattr(builtins, '_'):
        builtins._ = lambda text: text
    scheduler = importlib.import_module('shc.scheduler')
    handed = []
    other = types.SimpleNamespace(unique_id='N1', is_netatmo=True,
                                  is_offline=True)
    online = md.MerossDevice(build('mss210:online', {
        Namespace.SYSTEM_ALL.value: {},
    }, BaseDevice, 'P7', manager, name='Lampe', type='mss210'))
    plugin = types.SimpleNamespace(
        devices=[online, stand_in, other],
        _devices_lock=threading.Lock(),
        api=types.SimpleNamespace(set_wrapped_devices=handed.append))
    swap = scheduler._SchedulerMixin._swap_revived_meross
    check('ohne Rueckkehrer: nichts geaendert',
          swap(plugin, [], [stand_in]) is None
          and plugin.devices[1] is stand_in)
    caller = [stand_in, online]
    result = swap(plugin, back, caller)
    check('in der Geraeteliste steht der echte Wrapper',
          plugin.devices[1] is back[0], str(plugin.devices))
    check('die anderen bleiben, wo sie waren',
          plugin.devices[0] is online and plugin.devices[2] is other)
    check('auch in der Liste des Aufrufers (Aktualisieren im Menue)',
          result == [back[0], online], str(result))
    check('und das Push-Routing bekommt die neue Meross-Liste',
          handed and handed[-1] == [online, back[0]], str(handed))
    check('ohne Liste des Aufrufers: True',
          swap(plugin, back) is True)


class Broker:
    """Ein MQTT-Server auf 127.0.0.1, der gerade genug versteht.

    CONNECT, SUBSCRIBE und PINGREQ werden beantwortet; was der Client
    schickt, steht in ``packets``, und ``closed`` sagt, ob er die Verbindung
    beendet hat.
    """

    def __init__(self):
        import socket
        self.server = socket.socket()
        self.server.bind(('127.0.0.1', 0))
        self.server.listen(1)
        self.port = self.server.getsockname()[1]
        self.packets = []
        self.closed = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _read(self, conn, n):
        data = b''
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def _serve(self):
        conn, _addr = self.server.accept()
        try:
            while True:
                kind = self._read(conn, 1)[0] & 0xF0
                length, shift = 0, 0
                while True:
                    byte = self._read(conn, 1)[0]
                    length |= (byte & 0x7F) << shift
                    shift += 7
                    if not byte & 0x80:
                        break
                body = self._read(conn, length)
                self.packets.append(kind)
                if kind == 0x10:    # CONNECT
                    conn.sendall(b'\x20\x02\x00\x00')
                elif kind == 0x80:  # SUBSCRIBE: zwei Themen, QoS 1
                    conn.sendall(b'\x90\x04' + body[:2] + b'\x01\x01')
                elif kind == 0xC0:  # PINGREQ
                    conn.sendall(b'\xd0\x00')
                elif kind == 0xE0:  # DISCONNECT
                    break
        except (EOFError, OSError):
            pass
        finally:
            conn.close()
            self.server.close()
            self.closed.set()


class Recorder:
    """Faengt die Log-Zeilen des Add-ons auf."""

    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda msg, *a, **k: self.lines.append((level, str(msg)))


def test_logout_closes_mqtt(api_mod):
    import logging
    import paho.mqtt.client as mqtt
    from meross_iot.manager import MerossManager
    print('== Abmelden schliesst die MQTT-Verbindung ==')
    # NVDA-Log vom 03.12.2026, nach NVDA+Strg+F3: "Manager close error:
    # 'MerossManager' object has no attribute 'async_close'". NVDA hielt
    # danach zwei Verbindungen zu mqtt-eu-4.meross.com, die vom Start und die
    # vom Neuladen. Jede Abmeldung liess ihre offen, bis NVDA endete.
    broker = Broker()
    api = make_api(api_mod)
    api.http_client = None
    api.loop_thread = None

    async def make_manager():
        creds = types.SimpleNamespace(user_id='u1', key='k1')
        return MerossManager(
            http_client=types.SimpleNamespace(cloud_credentials=creds),
            auto_discovery_on_connection=False)

    manager = api._run_async(make_manager(), timeout=5)
    api.manager = manager
    # Der echte Weg von meross_iot zum Client, nur ohne TLS - der Server
    # hier hat kein Zertifikat.
    tls = mqtt.Client.tls_set_context
    mqtt.Client.tls_set_context = lambda self, context=None: None
    try:
        client = api._run_async(manager._async_get_create_mqtt_client(
            '127.0.0.1', broker.port), timeout=5)
    finally:
        mqtt.Client.tls_set_context = tls
    manager.register_push_notification_handler_coroutine(
        api._async_push_notification_handler)
    api._push_handler_registered = True
    thread = getattr(client, '_thread', None)
    check('meross_iot fuehrt seine Clients in _mqtt_clients',
          list(getattr(manager, '_mqtt_clients', {}).values()) == [client])
    check('paho fuehrt seinen Netz-Thread in _thread',
          thread is not None and thread.is_alive(), repr(thread))
    check('verbunden und abonniert', 0x80 in broker.packets,
          str(broker.packets))

    thread_errors = []
    hook = threading.excepthook
    threading.excepthook = thread_errors.append
    errors = []

    class Errors(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                errors.append(record.getMessage())

    handler = Errors()
    logging.getLogger('meross_iot').addHandler(handler)
    recorder = Recorder()
    log, api_mod.log = api_mod.log, recorder
    try:
        api._cleanup()
        broker.closed.wait(3)
    finally:
        api_mod.log = log
        threading.excepthook = hook
        logging.getLogger('meross_iot').removeHandler(handler)
    check('der Server bekommt ein DISCONNECT', 0xE0 in broker.packets,
          str(broker.packets))
    check('und die Verbindung ist zu', broker.closed.is_set())
    check('der paho-Thread ist beendet',
          thread is not None and not thread.is_alive())
    check('ohne Fehler im paho-Thread', not thread_errors,
          str(thread_errors))
    check('ohne "Manager close error"',
          not any('close error' in line for _lvl, line in recorder.lines),
          str(recorder.lines))
    check('der Push-Handler ist abgemeldet',
          api._async_push_notification_handler not in manager._push_coros)
    check('ohne ERROR von meross_iot', not errors, str(errors))

    print('== Abmelden nach einer Anmeldung, die vor dem Push-Handler '
          'scheiterte ==')
    # meross_iot schreibt einen ERROR, wenn ein Handler abgemeldet wird, der
    # nie angemeldet war - und ein ERROR spielt unter NVDA den Fehlerton.
    api = make_api(api_mod)
    api.http_client = None
    api.loop_thread = None
    api.manager = api._run_async(make_manager(), timeout=5)
    api._push_handler_registered = False
    errors.clear()
    logging.getLogger('meross_iot').addHandler(handler)
    try:
        api._cleanup()
    finally:
        logging.getLogger('meross_iot').removeHandler(handler)
    check('kein ERROR von meross_iot', not errors, str(errors))


def main():
    md, api_mod = load()
    test_water(md)
    test_offline_after_sign_in(md)
    test_hub_group(md, api_mod)
    test_cost(api_mod)
    test_switching_charged(api_mod)
    test_outlet_push(api_mod)
    test_strip_first_push(api_mod)
    test_revival(md, api_mod)
    test_logout_closes_mqtt(api_mod)
    print()
    if FAILED:
        print('FEHLGESCHLAGEN:')
        for name in FAILED:
            print('  -', name)
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    sys.exit(main())
