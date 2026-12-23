# -*- coding: utf-8 -*-
"""Tests that no accelerator letter stands twice in one dialog.

A letter marked with "&" is reached with Alt+letter. Given to two controls
of one dialog, Windows no longer presses or enters anything: it only moves
the focus from one of them to the other. Alt+S in the settings did not save,
it wandered between "Save" and a field of the General tab - and in German
Alt+A had three owners.

Nobody sees that while writing a label, least of all in a translation: the
letters of a dialog are spread over several functions, and the German ones
are chosen in a .po file where the neighbours are not in sight. So it is
counted here, for the English source and for every catalogue under locale/.

What counts as one dialog: the labels of one function. In the settings the
tab pages are functions of their own; each of them is checked together with
the labels of the frame around them (tab names, Save), because those are
reachable from every page. Whether wx evaluates the "&" of a tab name is
not relied on either way - a letter given to a tab is simply not given to
anything else.

Labels that are never in one window at the same time may share a letter and
are listed in NEVER_TOGETHER: the two texts that take turns on one button
("Switch on", "Switch off"), and the buttons of two message boxes one
function shows one after the other.

Also checked here, as the other half of reaching a dialog from the
keyboard: that every question can be left with Escape. A native Windows box
with Yes and No but no Cancel button ignores Escape - measured on the filter
reset - and SetEscapeId does not reach it. Questions go through confirm() in
dialog_helpers.py, which offers OK and Cancel with their own labels. And that
Alt+letter reaches the buttons around a notebook while the focus is in one of
its pages (press_outer_mnemonic).

Reads the shipped source with ast; needs polib for the catalogues.
"""
import ast
import glob
import io
import os
import re
import types

BASE = os.environ.get(
    'SHC',
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), 'globalPlugins', 'SmartHomeControl'))
LOCALE = os.path.join(os.path.dirname(os.path.dirname(BASE)), 'locale')

FAILED = []

# The frame of the settings dialog; its letters hold on every tab page.
SETTINGS_FRAME = 'settings_panel.py::_create_ui'

# Texts that never share a window, per scope: within one group a shared
# letter is no conflict.
NEVER_TOGETHER = {
    'dialog_netatmo.py::_handle_netatmo_thermostat': [
        {'Use &default duration ({minutes} minutes)',
         'Use &default duration (as configured in the Netatmo app)'},
    ],
    'dialog_petlibro.py::_update_buttons': [
        {'Give &today', 'S&kip today'},
        {'Give &all meals today', 'Skip &all meals today'},
        {'Switch &off', 'Switch &on'},
    ],
    'dialog_vesync.py::_handle_vesync_reset_filter': [
        # Two message boxes, one after the other.
        {'&Next', '&Yes, reset'},
    ],
    'dialog_vesync.py::_confirm_start': [
        {'&Yes, start'}, {'&Cancel'},
    ],
    'settings_panel.py::on_connect_netatmo': [
        # A button of the message box and the label the connect button of
        # the tab carries afterwards.
        {'C&ontinue', 'Cancel Netatmo auth&orization'},
    ],
}

# Scopes whose labels are spread over more than one function.
MERGED = {
    # __init__ builds the buttons, _update_buttons relabels them.
    'dialog_petlibro.py::_update_buttons': None,
}


def check(name, cond, detail=''):
    print("  " + ('OK  ' if cond else 'FEHL') + "   " + name
          + (("  (" + str(detail) + ")") if detail else ''))
    if not cond:
        FAILED.append(name)


def accelerator(text):
    """The letter after the first single "&", lower case, or None."""
    match = re.search(r'&([^&\s])', text.replace('&&', ''))
    return match.group(1).lower() if match else None


def labels_by_function():
    """{"file.py::function": [msgid, ...]} for every text with an "&"."""
    scopes = {}
    for path in sorted(glob.glob(os.path.join(BASE, '*.py'))):
        src = io.open(path, encoding='utf-8').read()
        tree = ast.parse(src, path)
        functions = [n for n in ast.walk(tree)
                     if isinstance(n, ast.FunctionDef)]
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id == '_' and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, str)):
                continue
            text = call.args[0].value
            if accelerator(text) is None:
                continue
            # The innermost function the call stands in. Two classes of one
            # file can both have an __init__, hence the line in the key.
            owners = [f for f in functions
                      if f.lineno <= call.lineno <= f.end_lineno]
            if not owners:
                continue
            owner = max(owners, key=lambda f: f.lineno)
            key = f"{os.path.basename(path)}::{owner.name}"
            if owner.name == '__init__':
                key += f"@{owner.lineno}"
            scopes.setdefault(key, [])
            if text not in scopes[key]:
                scopes[key].append(text)
    return scopes


def conflicts(texts, translate, groups):
    """Letters with more than one owner among ``texts``."""
    def group_of(text):
        for index, group in enumerate(groups):
            if text in group:
                return index
        return None

    owners = {}
    for text in texts:
        letter = accelerator(translate(text))
        if letter is not None:
            owners.setdefault(letter, []).append(text)
    found = []
    for letter, members in sorted(owners.items()):
        # One owner per group of alternatives, plus every text outside one.
        distinct = set()
        for text in members:
            group = group_of(text)
            distinct.add(('group', group) if group is not None
                         else ('text', text))
        if len(distinct) > 1:
            found.append(
                f"Alt+{letter.upper()}: "
                + ' | '.join(translate(t) for t in members))
    return found


def check_language(name, scopes, translate):
    print(f'== {name} ==')
    frame = scopes.get(SETTINGS_FRAME, [])
    check('the frame of the settings was found', bool(frame),
          f'{len(frame)} labels')
    checked = 0
    for key in sorted(scopes):
        texts = list(scopes[key])
        if key.split('@')[0] in MERGED:
            continue
        scope_name = key.split('@')[0]
        if (key.startswith('settings_panel.py::_create_')
                and key != SETTINGS_FRAME):
            texts = frame + [t for t in texts if t not in frame]
        if scope_name == 'dialog_petlibro.py::__init__':
            # Only the dialog that owns the buttons _update_buttons relabels.
            relabelled = scopes.get('dialog_petlibro.py::_update_buttons', [])
            if any(t in texts for t in relabelled):
                texts = texts + [t for t in relabelled if t not in texts]
                scope_name = 'dialog_petlibro.py::_update_buttons'
        found = conflicts(texts, translate, NEVER_TOGETHER.get(scope_name, []))
        checked += 1
        check(f'{key}: every letter has one owner', not found,
              '; '.join(found))
    check('dialogs were checked', checked > 10, str(checked))


def _wx_names(node):
    """The wx constants named anywhere in an expression: wx.YES_NO -> YES_NO."""
    return {n.attr for n in ast.walk(node)
            if isinstance(n, ast.Attribute)
            and isinstance(n.value, ast.Name) and n.value.id == 'wx'}


def check_escape():
    """No question without a Cancel button, so that Escape answers it."""
    print('== Escape closes every question ==')
    found = []
    boxes = 0
    for path in sorted(glob.glob(os.path.join(BASE, '*.py'))):
        src = io.open(path, encoding='utf-8').read()
        for call in ast.walk(ast.parse(src, path)):
            if not (isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == 'MessageDialog'):
                continue
            boxes += 1
            style = [k.value for k in call.keywords if k.arg == 'style']
            style += call.args[3:4]
            names = set().union(*(_wx_names(s) for s in style)) if style else set()
            if 'YES_NO' in names and 'CANCEL' not in names:
                found.append(f"{os.path.basename(path)}:{call.lineno}")
    check('message boxes were found', boxes >= 2, str(boxes))
    check('no Yes/No box without Cancel', not found, ', '.join(found))

    helpers = io.open(os.path.join(BASE, 'dialog_helpers.py'),
                      encoding='utf-8').read()
    tree = ast.parse(helpers)
    confirm = next((f for f in ast.walk(tree)
                    if isinstance(f, ast.FunctionDef) and f.name == 'confirm'),
                   None)
    check('dialog_helpers.confirm exists', confirm is not None)
    if confirm is not None:
        names = _wx_names(confirm)
        check('confirm() offers OK and Cancel',
              {'OK', 'CANCEL'} <= names and 'YES_NO' not in names,
              str(sorted(names)))
        check('confirm() can preselect Cancel', 'CANCEL_DEFAULT' in names)
        check('confirm() is True only for OK',
              'ID_OK' in names and 'ID_YES' not in names)


def check_outer_letters():
    """Alt+letter reaches the buttons around a notebook from inside a page.

    In the device tree Alt+E and Alt+V did nothing: Windows looked for the
    letter only among the controls of the tab page. press_outer_mnemonic()
    in dialog_helpers.py looks for it among the controls around the
    notebook. Run here against a stand-in for wx with the device dialog's
    layout.
    """
    print('== Alt+letter from inside a tab page ==')
    src = io.open(os.path.join(BASE, 'dialog_helpers.py'),
                  encoding='utf-8').read()
    tree = ast.parse(src)
    wanted = ('mnemonic_of', 'press_outer_mnemonic')
    module = ast.Module(body=[n for n in tree.body
                              if isinstance(n, ast.FunctionDef)
                              and n.name in wanted], type_ignores=[])
    check('both helpers were found', len(module.body) == 2)
    if len(module.body) != 2:
        return

    posted = []
    state = {'focus': None}

    class Window:
        def __init__(self, parent=None, label='', shown=True, enabled=True):
            self.parent, self.label = parent, label
            self.shown, self.enabled = shown, enabled
            self.children = []
            if parent is not None:
                parent.children.append(self)

        def GetParent(self):
            return self.parent

        def GetChildren(self):
            return list(self.children)

        def GetLabel(self):
            return self.label

        def IsShown(self):
            return self.shown

        def IsEnabled(self):
            return self.enabled

        def AcceptsFocus(self):
            return True

        def SetFocus(self):
            state['focus'] = self

        def GetId(self):
            return id(self)

        def GetEventHandler(self):
            return self

    class Button(Window):
        pass

    class CheckBox(Window):
        value = False

        def GetValue(self):
            return self.value

        def SetValue(self, value):
            self.value = value

    class StaticText(Window):
        def AcceptsFocus(self):
            return False

    class TextCtrl(Window):
        pass

    class CommandEvent:
        def __init__(self, kind, ident):
            self.kind, self.ident = kind, ident

        def SetEventObject(self, obj):
            self.obj = obj

        def SetInt(self, value):
            self.int = value

    fake_wx = types.SimpleNamespace(
        Button=Button, CheckBox=CheckBox, StaticText=StaticText,
        CommandEvent=CommandEvent, wxEVT_BUTTON='button',
        wxEVT_CHECKBOX='checkbox',
        Window=types.SimpleNamespace(FindFocus=lambda: state['focus']),
        PostEvent=lambda handler, evt: posted.append((handler, evt)))
    env = {'wx': fake_wx}
    exec(compile(module, 'dialog_helpers.py', 'exec'), env)
    press, mnemonic_of = env['press_outer_mnemonic'], env['mnemonic_of']

    check('the letter after "&"', mnemonic_of('S&ettings') == 'e')
    check('"&&" is no letter', mnemonic_of('Fish && Chips') is None)
    check('no "&", no letter', mnemonic_of('Close (Esc)') is None)

    # The device dialog: notebook, status label and field, buttons.
    panel = Window()
    notebook = Window(panel)
    page = Window(notebook)
    Window(page, label='&Filter:')
    tree = Window(page)
    StaticText(panel, label='&Status:')
    status = TextCtrl(panel, label='Ready & waiting')
    history = Button(panel, label='&History (Ctrl+H)')
    settings = Button(panel, label='S&ettings')
    Button(panel, label='&Refresh (F5)', enabled=False)

    class Key:
        def __init__(self, letter, alt=True, ctrl=False):
            self.letter, self.alt, self.ctrl = letter, alt, ctrl

        def AltDown(self):
            return self.alt

        def ControlDown(self):
            return self.ctrl

        def GetUnicodeKey(self):
            return ord(self.letter.upper())

        def GetKeyCode(self):
            return ord(self.letter.upper())

    state['focus'] = tree
    used = press(Key('e'), notebook)
    check('Alt+E in the tree presses "Settings"',
          used and posted and posted[-1][0] is settings
          and posted[-1][1].kind == 'button')
    posted.clear()
    check('Alt+H presses "History"',
          press(Key('h'), notebook) and posted[-1][0] is history)
    posted.clear()
    check('Alt+S moves to the field after the label',
          press(Key('s'), notebook) and state['focus'] is status
          and not posted)
    state['focus'] = tree
    check('a greyed-out button is not pressed',
          press(Key('r'), notebook) and not posted)
    check('a letter of the page is left to Windows',
          not press(Key('f'), notebook) and not posted)
    check('the content of a field is no letter',
          not press(Key('w'), notebook))
    check('without Alt nothing happens',
          not press(Key('e', alt=False), notebook) and not posted)
    check('AltGr (Ctrl+Alt) is left to the field',
          not press(Key('e', ctrl=True), notebook) and not posted)
    state['focus'] = history
    check('outside the notebook Windows answers itself',
          not press(Key('e'), notebook) and not posted)

    for name, path in (('device dialog', 'device_dialog.py'),
                       ('settings', 'settings_panel.py')):
        text = io.open(os.path.join(BASE, path), encoding='utf-8').read()
        check(f'the {name} hands Alt+letter to press_outer_mnemonic',
              'press_outer_mnemonic(event, self.notebook)' in text)


def check_named_keys(languages):
    """A button of the device dialog names one key, not two.

    Measured in NVDA on 8 Dec 2026: "Search (Ctrl+F) button Alt+C" - the
    label named Ctrl+F and the "&" added Alt+C. The buttons that name a key
    in brackets carry no "&" now, and the key works anywhere in the dialog.
    The settings key is the letter the translated label names, so every
    catalogue must name a letter the dialog has not taken.
    """
    print('== one key per button ==')
    src = io.open(os.path.join(BASE, 'device_dialog.py'),
                  encoding='utf-8').read()
    named = sorted(set(re.findall(
        r'_\("([^"]*\((?:Ctrl\+[A-Z]|F\d+)\))"\)', src)))
    check('the buttons that name a key were found',
          {'Search (Ctrl+F)', 'Refresh (F5)', 'History (Ctrl+H)',
           'Platform status (Ctrl+P)', 'Settings (Ctrl+S)'} <= set(named),
          str(named))
    helpers_src = io.open(os.path.join(BASE, 'dialog_helpers.py'),
                          encoding='utf-8').read()
    tree = ast.parse(helpers_src)
    module = ast.Module(body=[n for n in tree.body
                              if isinstance(n, ast.FunctionDef)
                              and n.name in ('shortcut_in', 'ctrl_letter_in')],
                        type_ignores=[])
    env = {'re': re}
    exec(compile(module, 'dialog_helpers.py', 'exec'), env)
    ctrl_letter_in = env['ctrl_letter_in']
    taken = set('FHPTB')
    match = re.search(r"_TAKEN_CTRL_LETTERS = frozenset\('([A-Z]+)'\)", src)
    check('the dialog lists the letters it has taken',
          match is not None and set(match.group(1)) == taken,
          match.group(1) if match else 'missing')
    for lang, translate in languages:
        with_letter = [t for t in map(translate, named) if '&' in t.replace('&&', '')]
        check(f'{lang}: no button that names a key has an Alt letter',
              not with_letter, str(with_letter))
        label = translate('Settings (Ctrl+S)')
        letter = ctrl_letter_in(label)
        check(f'{lang}: the settings button names a free Ctrl letter',
              letter is not None and letter not in taken,
              f'{label!r} -> {letter}')


def main():
    check_escape()
    check_outer_letters()
    scopes = labels_by_function()
    check_language('English (source)', scopes, lambda text: text)
    languages = [('English (source)', lambda text: text)]

    try:
        import polib
    except ImportError:
        check('polib is installed (pip install polib)', False)
        polib = None
    if polib is not None:
        pattern = os.path.join(LOCALE, '*', 'LC_MESSAGES', 'nvda.po')
        for po_path in sorted(glob.glob(pattern)):
            lang = os.path.basename(os.path.dirname(os.path.dirname(po_path)))
            catalogue = {e.msgid: e.msgstr for e in polib.pofile(po_path)
                         if e.msgstr}
            check_language(
                f'{lang} (locale/{lang})', scopes,
                lambda text, c=catalogue: c.get(text, text))
            languages.append((f'{lang} (locale/{lang})',
                              lambda text, c=catalogue: c.get(text, text)))
    check_named_keys(languages)

    print()
    if FAILED:
        print('FEHLGESCHLAGEN: ' + str(len(FAILED)) + ' -> ' + str(FAILED))
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
