# -*- coding: utf-8 -*-
"""Tests that a dialog never starts inside NVDA's pump cycle.

NVDA reads through its core pump, which is not re-entrant. A ShowModal that
starts inside a cycle opens a dialog that takes the keyboard and stays mute.
wx.CallAfter is no protection: api.processPendingEvents calls wx.Yield, and
that runs the queued calls in the middle of the cycle.

On 2026-12-19 and 2026-12-23 NVDA 2026.3.2 was in exactly that state for
minutes: WxWebView.event_gainFocus waits without a limit for the inner window
of an Edge web view, and in the update window of "Remote for Windows" Edge
could not start. Every NVDA+Shift+H opened a mute device menu, and devices
were switched in it.

This rebuilds the parts of NVDA that matter - event queue, pump, wx queue and
the endless wait - with a clock of its own, first shows that the old way hangs
in it, and then holds pump_guard to its promise. Needs neither NVDA nor wx.
"""
import ast
import io
import os
import sys
import types
from collections import deque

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


class Endless(BaseException):
    """The simulated wait did not end (BaseException: flushQueue catches the
    ordinary ones, as NVDA's does)."""


# Each block becomes a module of that name: pump_guard recognises NVDA by the
# module and function names on the call stack, so they have to be real.
CORE = '''
def Notify(nvda):
    nvda.pumping = True
    try:
        nvda.queueHandler.flushQueue(nvda.queueHandler.eventQueue)
    finally:
        nvda.pumping = False
'''
API = '''
def processPendingEvents(nvda):
    nvda.wx.Yield()
    nvda.queueHandler.flushQueue(nvda.queueHandler.eventQueue)
'''
WEB_VIEW = '''
class WxWebView:
    """The web view whose inner window never appears."""
    def __init__(self, nvda):
        self.nvda = nvda

    def event_gainFocus(self):
        turns = 0
        while not self.nvda.eventHandler.isPendingEvents('gainFocus'):
            turns += 1
            if turns > 2000:
                raise self.nvda.Endless()
            self.nvda.api.processPendingEvents(self.nvda)
'''
OTHER_WAIT = '''
def wait(nvda):
    """Some other code that never lets the cycle end."""
    for _turn in range(2000):
        nvda.api.processPendingEvents(nvda)
    raise nvda.Endless()
'''


def _module(name, source):
    module = types.ModuleType(name)
    exec(compile(source, name, 'exec'), module.__dict__)
    return module


class Plain:
    """An ordinary object with the focus."""
    def __init__(self, name):
        self.name = name
        self.focused = 0

    def event_gainFocus(self):
        self.focused += 1


class NVDA:
    Endless = Endless

    def __init__(self):
        self.pumping = False
        self.clock = 0
        self.spoken = []
        self.focus = Plain('desktop')
        self.foreground = Plain('window')
        self.core = _module('core', CORE)
        self.api = _module('api', API)
        self.api.getFocusObject = lambda: self.focus
        self.api.getForegroundObject = lambda: self.foreground
        self.web = _module('NVDAObjects.IAccessible.wx', WEB_VIEW)
        self.other = _module('someAddon', OTHER_WAIT)
        self._make_queue()
        self._make_wx()
        self.guard = self._load_guard()

    def _make_queue(self):
        queue = deque()

        def flushQueue(q):
            # As many as were waiting at the start, plus one.
            for _count in range(len(q) + 1):
                if q:
                    func, args = q.popleft()
                    func(*args)

        def queueFunction(q, func, *args):
            q.append((func, args))

        pending = []

        def queueEvent(name, obj):
            pending.append(name)

            def run():
                pending.remove(name)
                getattr(obj, 'event_' + name)()
            queueFunction(queue, run)

        self.queueHandler = types.SimpleNamespace(
            eventQueue=queue, flushQueue=flushQueue,
            queueFunction=queueFunction)
        self.eventHandler = types.SimpleNamespace(
            queueEvent=queueEvent,
            isPendingEvents=lambda name: name in pending)

    def _make_wx(self):
        after, later = deque(), []

        def Yield():
            self.clock += 10
            for entry in [e for e in later if e[0] <= self.clock]:
                later.remove(entry)
                entry[1](*entry[2])
            for _count in range(len(after)):
                func, args = after.popleft()
                func(*args)

        self.wx = types.SimpleNamespace(
            Yield=Yield,
            CallAfter=lambda func, *args: after.append((func, args)),
            CallLater=lambda ms, func, *args: later.append(
                (self.clock + ms, func, args)))

    def _load_guard(self):
        class Log:
            def debug(self, *a):
                pass
            info = warning = debug

        stubs = {
            'api': self.api, 'eventHandler': self.eventHandler,
            'queueHandler': self.queueHandler, 'wx': self.wx,
            'ui': types.SimpleNamespace(message=self.spoken.append),
            'addonHandler': types.SimpleNamespace(
                initTranslation=lambda: None),
            'logHandler': types.SimpleNamespace(log=Log()),
        }
        saved = {name: sys.modules.get(name) for name in stubs}
        sys.modules.update(stubs)
        try:
            path = os.path.join(BASE, 'pump_guard.py')
            source = io.open(path, encoding='utf-8').read()
            return _module('pump_guard', source)
        finally:
            for name, module in saved.items():
                if module is None:
                    del sys.modules[name]
                else:
                    sys.modules[name] = module

    def main_loop(self, turns=200):
        """wx's loop: outside the pump calls run, then a pump cycle."""
        for _turn in range(turns):
            self.wx.Yield()
            if self.queueHandler.eventQueue:
                self.core.Notify(self)


class Dialog:
    """Notes on every opening whether NVDA could read it."""
    def __init__(self, nvda):
        self.nvda = nvda
        self.readable = []

    def show(self):
        self.readable.append(not self.nvda.pumping)


def _run(nvda):
    try:
        nvda.main_loop()
    except Endless:
        return False
    return True


def test_the_rebuilt_hang():
    print('== the fault is rebuilt faithfully ==')
    nvda = NVDA()
    dialog = Dialog(nvda)
    nvda.eventHandler.queueEvent('gainFocus', nvda.web.WxWebView(nvda))
    nvda.queueHandler.queueFunction(
        nvda.queueHandler.eventQueue, nvda.wx.CallAfter, dialog.show)
    ended = _run(nvda)
    check('wx.CallAfter alone opens a mute dialog',
          dialog.readable == [False], dialog.readable)
    check('and the wait for the web view goes on', not ended)

    # The focus moving on does not end it either: that event is run inside
    # the wait, before the condition is looked at.
    nvda = NVDA()
    nvda.eventHandler.queueEvent('gainFocus', nvda.web.WxWebView(nvda))
    nvda.wx.CallLater(100, nvda.eventHandler.queueEvent, 'gainFocus',
                      nvda.focus)
    check('a changed focus does not end the wait', not _run(nvda)
          and nvda.focus.focused == 1, nvda.focus.focused)


def _press_key(nvda, dialog, prepare=None):
    """The script of NVDA+Shift+H, run while the wait is going on."""
    nvda.eventHandler.queueEvent('gainFocus', nvda.web.WxWebView(nvda))
    if prepare:
        prepare()
    nvda.wx.CallLater(200, lambda: nvda.queueHandler.queueFunction(
        nvda.queueHandler.eventQueue, nvda.wx.CallAfter,
        nvda.guard.run_outside_pump, dialog.show))
    return _run(nvda)


def test_the_guard():
    print('== the dialog opens where it can be read ==')
    nvda = NVDA()
    dialog = Dialog(nvda)
    nvda.wx.CallAfter(nvda.guard.run_outside_pump, dialog.show)
    nvda.wx.Yield()
    check('without a pump cycle it opens at once',
          dialog.readable == [True] and nvda.clock == 10, nvda.clock)

    nvda = NVDA()
    dialog = Dialog(nvda)
    ended = _press_key(nvda, dialog)
    check('the endless wait is ended', ended)
    check('the dialog opens once, and readable',
          dialog.readable == [True], dialog.readable)
    check('nothing else is said', not nvda.spoken, nvda.spoken)

    nvda = NVDA()
    dialog = Dialog(nvda)
    nvda.focus = nvda.web.WxWebView(nvda)
    ended = _press_key(nvda, dialog)
    check('with the web view still focused the wait does not start again',
          ended and dialog.readable == [True], dialog.readable)

    nvda = NVDA()
    dialog = Dialog(nvda)
    ended = _press_key(nvda, dialog, lambda: nvda.wx.CallLater(
        50, nvda.eventHandler.queueEvent, 'gainFocus',
        nvda.web.WxWebView(nvda)))
    check('two waits inside each other are both ended',
          ended and dialog.readable == [True], dialog.readable)

    nvda = NVDA()
    dialog = Dialog(nvda)

    def busy():
        # Other events keep arriving all the time, as from UIA.
        nvda.queueHandler.queueFunction(
            nvda.queueHandler.eventQueue, lambda: None)
        if nvda.clock < 1500:
            nvda.wx.CallLater(10, busy)
    ended = _press_key(nvda, dialog, busy)
    check('a busy event queue does not get in the way',
          ended and dialog.readable == [True], dialog.readable)


def test_it_gives_up_audibly():
    print('== a cycle that does not end is said, not opened into ==')
    nvda = NVDA()
    dialog = Dialog(nvda)
    nvda.wx.CallAfter(nvda.guard.run_outside_pump, dialog.show)
    nvda.queueHandler.queueFunction(
        nvda.queueHandler.eventQueue, nvda.other.wait, nvda)
    try:
        nvda.core.Notify(nvda)
    except Endless:
        pass
    check('no mute dialog is opened', dialog.readable == [], dialog.readable)
    check('and the reason is spoken once', len(nvda.spoken) == 1, nvda.spoken)


def _functions_that_open(sources):
    """Names of the functions a modal dialog can open from, also through
    another function."""
    calls = {}
    for tree in sources.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                calls.setdefault(node.name, set()).update(
                    getattr(c.func, 'attr', getattr(c.func, 'id', ''))
                    for c in ast.walk(node) if isinstance(c, ast.Call))
    modal = {'ShowModal', 'MessageBox', 'messageBox'}
    grown = True
    while grown:
        more = {name for name, called in calls.items()
                if name != '__init__' and called & modal} - modal
        grown = bool(more)
        modal |= more
    return modal


def test_no_other_file_opens_one_bare():
    print('== the other files as well ==')
    sources = {}
    for name in sorted(os.listdir(BASE)):
        if name.endswith('.py'):
            with io.open(os.path.join(BASE, name), encoding='utf-8') as f:
                sources[name] = ast.parse(f.read())
    modal = _functions_that_open(sources)
    bare, guarded = [], []
    for name, tree in sources.items():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(
                    node.func, 'attr', '') in ('CallAfter', 'CallLater')):
                continue
            names = {getattr(n, 'attr', getattr(n, 'id', ''))
                     for a in node.args for n in ast.walk(a)}
            if names & modal:
                (guarded if 'run_outside_pump' in names else bare).append(
                    f'{name}:{node.lineno}')
    check('every modal dialog behind wx.CallAfter uses the guard', not bare,
          bare)
    check('and the search does find them', len(guarded) >= 3, guarded)


def test_every_opener_uses_it():
    print('== every way into a dialog goes through the guard ==')
    path = os.path.join(BASE, '__init__.py')
    tree = ast.parse(io.open(path, encoding='utf-8').read())
    openers = {'_show_device_dialog', '_show_settings',
               '_ask_credential_reentry'}
    guarded, bare = set(), []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        names = {n.attr for a in node.args for n in ast.walk(a)
                 if isinstance(n, ast.Attribute)} & openers
        called = getattr(func, 'attr', getattr(func, 'id', ''))
        inner = [a.id for a in node.args if isinstance(a, ast.Name)]
        if names and called == 'CallAfter' and 'run_outside_pump' not in inner:
            bare.append(node.lineno)
        elif names and (called in ('run_outside_pump', 'show')
                        or 'run_outside_pump' in inner):
            guarded |= names
    check('no dialog is opened with wx.CallAfter alone', not bare, bare)
    check('device menu, settings and password question use the guard',
          guarded == openers, sorted(guarded))


def main():
    test_the_rebuilt_hang()
    test_the_guard()
    test_it_gives_up_audibly()
    test_every_opener_uses_it()
    test_no_other_file_opens_one_bare()
    print()
    if FAILED:
        print('FEHLGESCHLAGEN: ' + str(len(FAILED)) + ' -> ' + str(FAILED))
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
