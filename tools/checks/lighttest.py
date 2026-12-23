# -*- coding: utf-8 -*-
"""Tests what the add-on believes about a lamp's white/colour mode.

The mode is not simply readable: the lamp lags behind a change, so a mode
set from the add-on is cached and consulted BEFORE the lamp's own capacity
value. That part is deliberate.

What it cost: the cache never expired. A mode remembered from an earlier
action outranked the device for good, so a change made anywhere else - at
the lamp, in the Meross app, by a scene - never became visible. An MSL450
switched on while in white mode was announced as being in colour mode,
because a colour had been chosen here at some point.

The cache therefore has a window now, and these checks hold it to it.

Past the window the lamp's capacity decides - which meross_iot never
stores. A lamp in warm white (temperature 0, the value this add-on sends)
was shown in colour mode with its last colour after every NVDA start (live
test of 2026-12-18). The add-on keeps the capacity itself now; the checks
feed it the digest the lamp really sent.

Lifts the functions out of the source with ast, so it needs neither NVDA
nor an account nor the meross_iot library.
"""
import ast
import asyncio
import io
import os

BASE = os.environ.get(
    'SHC',
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), 'globalPlugins', 'SmartHomeControl'))

FAILED = []


def check(name, cond, detail=''):
    print("  " + ('OK  ' if cond else 'FEHL') + "   " + name
          + (("  (" + str(detail) + ")") if detail else ''))
    if not cond:
        FAILED.append(name)


def load_cache_functions(src):
    """The two cache functions plus the module state they need."""
    tree = ast.parse(src)
    wanted_names = {'_LIGHT_MODE_CACHE', '_light_lock', 'LIGHT_MODE_WINDOW'}
    wanted_funcs = {'get_light_mode', 'set_light_mode_cache'}
    pieces = []
    for node in tree.body:
        if (isinstance(node, ast.Assign) and node.targets
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in wanted_names):
            pieces.append(node)
        elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
            pieces.append(node)
    module = ast.Module(body=pieces, type_ignores=[])
    # One dict for globals and locals: the functions look their lock and
    # their cache up as globals, so splitting the two hides them.
    env = {'threading': __import__('threading'), 'time': __import__('time')}
    exec(compile(module, 'meross_devices.py', 'exec'), env)
    return env


def test_the_window(src):
    print('== a remembered light mode expires ==')
    env = load_cache_functions(src)
    for name in ('get_light_mode', 'set_light_mode_cache', 'LIGHT_MODE_WINDOW'):
        if name not in env:
            check(name + ' was found', False)
            return
    get = env['get_light_mode']
    put = env['set_light_mode_cache']
    window = env['LIGHT_MODE_WINDOW']

    check('an unknown lamp has no remembered mode', get('nobody') is None)

    put('lamp', 'white')
    check('a mode just set is returned', get('lamp') == 'white')
    put('lamp', 'rgb')
    check('and the newest one wins', get('lamp') == 'rgb')

    # The window is what the whole file is about: outside it the lamp's own
    # report has to win, or a white set at the lamp itself stays invisible.
    check('outside the window it is forgotten',
          get('lamp', window=-1) is None)
    check('inside the window it still counts',
          get('lamp', window=window) == 'rgb')

    # Long enough to cover a Meross poll (30 s foreground, 45 s background),
    # short enough that a change made elsewhere shows up while the user is
    # still looking at the tree.
    check('the window outlasts a poll interval', window >= 45, window)
    check('and does not last for ever', window <= 300, window)


def test_the_lamp_can_still_be_heard(src):
    print('== the lamp itself is still consulted ==')
    tree = ast.parse(src)
    func = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == 'is_in_rgb_mode':
            func = node
            break
    if func is None:
        check('is_in_rgb_mode was found', False)
        return
    body = ast.get_source_segment(src, func) or ''
    # If the caches were the only sources, nothing set outside the add-on
    # could ever be seen. The capacity value is the lamp's own statement.
    check('the capacity value is read', '_capacity' in body)
    check('the caches are consulted too',
          'get_light_mode' in body and '_light_mode' in body)
    check('the cached mode is asked for with the window',
          'get_light_mode(self.uuid)' in body, 'no explicit window override')

    # The local cache is cleared on every status refresh; the global one
    # expires. Neither may outlive the lamp.
    update = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == '_update_status':
            seg = ast.get_source_segment(src, node) or ''
            if '_light_mode' in seg:
                update = seg
                break
    check('a status refresh drops the local cache',
          update is not None and 'self._light_mode = None' in update)


class _Log:
    def debug(self, *a, **k):
        pass
    info = warning = debug


class _LightInfo:
    """meross_iot's LightInfo as far as is_in_rgb_mode looks at it."""
    def __init__(self):
        self._rgb = None
        self._temperature = None
        self._luminance = None
        self._capacity = None


class _Namespace:
    CONTROL_LIGHT = 'Appliance.Control.Light'
    SYSTEM_ALL = 'Appliance.System.All'


def _fake_mixin():
    """Handlers that do what meross_iot's LightMixin does: rgb, luminance
    and temperature are taken over, the capacity is not."""
    class LightMixin:
        def __init__(self):
            self._channel_light_status = {}

        def _take(self, light):
            info = self._channel_light_status.setdefault(
                light.get('channel', 0), _LightInfo())
            rgb = light.get('rgb')
            if rgb is not None:
                info._rgb = ((rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255)
            if light.get('temperature') is not None:
                info._temperature = light['temperature']
            if light.get('luminance') is not None:
                info._luminance = light['luminance']

        async def async_handle_push_notification(self, namespace, data):
            if namespace == _Namespace.CONTROL_LIGHT:
                self._take(data['light'])
            return True

        async def async_handle_update(self, namespace, data):
            if namespace == _Namespace.SYSTEM_ALL:
                self._take(data['all']['digest']['light'])
            return True
    return LightMixin


def _lift(src, names, assigns=()):
    tree = ast.parse(src)
    pieces, seen = [], set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.FunctionDef) and node.name in names
                and node.name not in seen):
            pieces.append(node)
            seen.add(node.name)
    for node in tree.body:
        if (isinstance(node, ast.Assign) and node.targets
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in assigns):
            pieces.insert(0, node)
    env = {'log': _Log(), 'get_light_mode': lambda uuid: None}
    exec(compile(ast.Module(body=pieces, type_ignores=[]),
                 'meross_devices.py', 'exec'), env)
    return env, seen


# What a mirror lamp (msl320cpr) sent in the live test of 2026-12-18 while it
# was in warm white: the digest at login, unchanged in every poll.
DIGEST_WARM_WHITE = {'all': {'digest': {'light': {
    'capacity': 6, 'channel': 0, 'rgb': 16744448, 'temperature': 0,
    'luminance': 50, 'transform': 0}}}}


def test_the_capacity_is_kept(src):
    print('== the lamp\'s capacity is kept ==')
    env, seen = _lift(src, {'store_light_capacity', '_patch_light_capacity',
                            'is_in_rgb_mode'}, assigns={'_LIGHT_MODE_BITS'})
    for name in ('store_light_capacity', '_patch_light_capacity',
                 'is_in_rgb_mode'):
        if name not in seen:
            check(name + ' was found', False)
            return

    mixin = _fake_mixin()
    real_push = mixin.async_handle_push_notification
    env['_patch_light_capacity'](mixin, _Namespace)
    env['_patch_light_capacity'](mixin, _Namespace)   # a reload
    check('a second install wraps the real handler, not the first patch',
          mixin._shc_light_originals[0] is real_push)

    lamp = mixin()
    # With keywords, as meross_iot's other mixins call it through super().
    asyncio.run(lamp.async_handle_update(namespace=_Namespace.SYSTEM_ALL,
                                         data=DIGEST_WARM_WHITE))
    info = lamp._channel_light_status[0]
    check('the digest\'s capacity is stored', info._capacity == 6,
          info._capacity)

    class Wrapper:
        is_light = True
        type = 'msl320cpr'
        uuid = 'lamp'
        name = 'spiegel See'
        _light_mode = None
        _device = lamp

        def get_color_temperature(self, channel=0):
            return info._temperature

        def get_rgb_color(self, channel=0):
            return info._rgb

    is_rgb = env['is_in_rgb_mode']
    check('warm white with an old colour stored is white, not colour',
          is_rgb(Wrapper()) is False)

    asyncio.run(lamp.async_handle_push_notification(
        namespace=_Namespace.CONTROL_LIGHT,
        data={'light': {'capacity': 5, 'channel': 0, 'rgb': 255}}))
    check('a push to colour mode turns it to colour',
          is_rgb(Wrapper()) is True)

    asyncio.run(lamp.async_handle_push_notification(
        namespace=_Namespace.CONTROL_LIGHT,
        data={'light': {'capacity': 4, 'channel': 0, 'luminance': 70}}))
    check('a brightness-only push leaves the mode alone',
          info._capacity == 5, info._capacity)

    # A change made here: the lamp may not push, so the add-on's own
    # action is written in as the capacity too, or the capacity from
    # before the change decides once the window is over.
    tree = ast.parse(src)
    setter = None
    loader = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            if node.name == 'set_light_mode' and setter is None:
                setter = ast.get_source_segment(src, node) or ''
            elif node.name == 'load_meross':
                loader = ast.get_source_segment(src, node) or ''
    check('set_light_mode writes the capacity too',
          setter is not None and 'store_light_capacity' in setter)
    check('loading meross_iot installs the patch',
          loader is not None and '_patch_light_capacity()' in loader)


def main():
    src = io.open(os.path.join(BASE, 'meross_devices.py'),
                  encoding='utf-8').read()
    test_the_window(src)
    test_the_lamp_can_still_be_heard(src)
    test_the_capacity_is_kept(src)
    print()
    if FAILED:
        print('FEHLGESCHLAGEN: ' + str(len(FAILED)) + ' -> ' + str(FAILED))
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
