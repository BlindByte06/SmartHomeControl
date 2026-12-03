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

Reads the shipped source with ast; needs polib for the catalogues.
"""
import ast
import glob
import io
import os
import re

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


def main():
    scopes = labels_by_function()
    check_language('English (source)', scopes, lambda text: text)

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

    print()
    if FAILED:
        print('FEHLGESCHLAGEN: ' + str(len(FAILED)) + ' -> ' + str(FAILED))
        return 1
    print('GESAMT: ALLE TESTS OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
