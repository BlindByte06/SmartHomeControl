# -*- coding: utf-8 -*-
"""Shared helper functions for the device dialog and its platform mixins."""

import re

import tones
import wx
from .constants import VESYNC_PURIFIER_LEVEL_LABELS_3


def _beep(beep_const):
    """Plays a (frequency, duration) tuple as audio feedback.

    Always on the wx main thread: the worker threads of the cloud actions
    beep too, and NVDA plays its tones from the main thread - it does not
    say that tones.beep may be called from anywhere else. From another
    thread the tone is handed over with wx.CallAfter.
    """
    frequency, duration = beep_const[0], beep_const[1]
    is_main_thread = getattr(wx, 'IsMainThread', None)
    if is_main_thread is not None and not is_main_thread():
        wx.CallAfter(tones.beep, frequency, duration)
        return
    tones.beep(frequency, duration)


def confirm(parent, message, title, ok_label, cancel_label,
            icon=None, cancel_default=True):
    """Asks a safety question; True only for an explicit confirmation.

    OK and Cancel with their own labels, never Yes and No: Windows draws a
    native box, and one with Yes and No but no Cancel button ignores Escape -
    measured on the filter reset, Escape did nothing and the question stayed
    open. SetEscapeId belongs to wx's own dialogs and does not reach the
    native box. With a Cancel button Escape answers "Cancel", as in every
    other dialog of the add-on.

    cancel_default preselects Cancel, so a hasty Enter does not confirm.
    icon defaults to the question mark; it is looked up here rather than in
    the signature so that importing this module needs no wx constants.
    """
    style = wx.OK | wx.CANCEL | (wx.ICON_QUESTION if icon is None else icon)
    if cancel_default:
        style |= wx.CANCEL_DEFAULT
    dlg = wx.MessageDialog(parent, message, title, style)
    try:
        dlg.SetOKCancelLabels(ok_label, cancel_label)
        return dlg.ShowModal() == wx.ID_OK
    finally:
        dlg.Destroy()


class _NotebookAccessible(getattr(wx, 'Accessible', object)):
    """Names a notebook after the page it shows.

    NVDA announces the tab control itself whenever the focus enters it - on
    opening the device menu, on coming back from a sub-dialog, in the
    settings - and the pages are skipped. The control has no name of its
    own (SetName does not reach MSAA, and a name given to the pages is never
    asked for), so all that was heard was a bare "tab". Everything but the
    control's own name is left to the standard implementation.
    """

    def __init__(self, notebook):
        super().__init__(notebook)
        self._notebook = notebook

    def GetName(self, childId):
        if childId == 0:
            try:
                # On the tabs themselves the selected tab says the same
                # straight after: "General tab control, General tab,
                # selected" in the settings. The name is only for the
                # focus inside a page, where no tab is read.
                if wx.Window.FindFocus() is self._notebook:
                    return (wx.ACC_NOT_IMPLEMENTED, "")
                index = self._notebook.GetSelection()
                if index != wx.NOT_FOUND:
                    title = self._notebook.GetPageText(index).replace("&", "")
                    return (wx.ACC_OK, title)
            except RuntimeError:
                pass  # notebook already destroyed
        return (wx.ACC_NOT_IMPLEMENTED, "")


def name_notebook(notebook):
    """Lets NVDA announce a notebook by the title of its current page.

    "All devices tab control" instead of a bare "tab control". Measured with
    NVDA's developer info: the object announced is the '_wx_SysTabCtl32'
    itself with an empty name; wx.Panel pages do not appear at all.
    """
    if not hasattr(wx, 'Accessible'):
        return
    accessible = _NotebookAccessible(notebook)
    notebook.SetAccessible(accessible)
    # Kept with the notebook as well, so the Python side lives as long as it.
    notebook._shc_accessible = accessible


def mnemonic_of(label):
    """The letter after the first single "&" of a label, lower case, or None."""
    text = (label or "").replace("&&", "")
    pos = text.find("&")
    if pos < 0 or pos + 1 >= len(text) or text[pos + 1].isspace():
        return None
    return text[pos + 1].lower()


def shortcut_in(label):
    """The key a label names in brackets at its end, or None.

    "Strg+E" from "Einstellungen (Strg+E)". The buttons of the device dialog
    name their key that way, and a translation names it in its own words.
    """
    match = re.search(r"\(([^()]+)\)\s*$", label or "")
    return match.group(1).strip() if match else None


def ctrl_letter_in(label):
    """The letter of a "Ctrl+X" a label names at its end, upper case, or None.

    The key that opens the settings from the device dialog is the one its
    translated label names - Ctrl+S under "Settings", Strg+E under
    "Einstellungen" - so it is read from the label rather than fixed here.
    """
    key = shortcut_in(label)
    if not key or len(key) < 3 or key[-2] != "+":
        return None
    letter = key[-1]
    if not ("a" <= letter.lower() <= "z"):
        return None
    return letter.upper()


def with_settings_key(text, shortcut):
    """A key list with its "{settings}" line filled in.

    The F1 help of the device dialog lists one key per line, and the key of
    the settings is the one the translated button names. Without one - a
    translation that named no usable key - that line is left out rather than
    read as "-: settings".
    """
    if shortcut:
        return text.replace("{settings}", shortcut)
    return "\n".join(line for line in text.split("\n")
                     if "{settings}" not in line)


def press_outer_mnemonic(event, notebook):
    """Alt+letter for a control around a notebook while the focus is inside it.

    The device dialog: in the tree, Alt+E (settings) and Alt+V (history) did
    nothing, from the status field next to the same buttons they worked.
    Those buttons name a Ctrl key now; Alt+S for the status field is what
    still comes this way.
    Windows looks for the letter among the controls of the notebook page
    that holds the focus, finds none there and does not look further. So
    the letters of the controls around the notebook are looked up here,
    from the EVT_CHAR_HOOK of the dialog, before Windows gets the key.

    A letter that belongs to the page itself is left alone (returns False):
    Windows finds that one. Returns True when the key was used.
    """
    if not event.AltDown() or event.ControlDown():
        return False
    code = event.GetUnicodeKey() or event.GetKeyCode()
    if not 32 < code < 0x110000:
        return False
    letter = chr(code).lower()
    focus = wx.Window.FindFocus()
    inside = False
    while focus is not None:
        if focus is notebook:
            inside = True
            break
        focus = focus.GetParent()
    if not inside:
        return False
    siblings = list(notebook.GetParent().GetChildren())
    for index, control in enumerate(siblings):
        if control is notebook or not control.IsShown():
            continue
        if not isinstance(control, (wx.Button, wx.CheckBox, wx.StaticText)):
            # Fields carry their content as label, not a mnemonic.
            continue
        if mnemonic_of(control.GetLabel()) != letter:
            continue
        if isinstance(control, wx.StaticText):
            # A label: the field that follows it takes the focus.
            for target in siblings[index + 1:]:
                if (target.IsShown() and target.IsEnabled()
                        and target.AcceptsFocus()):
                    target.SetFocus()
                    return True
            return False
        if not control.IsEnabled():
            # A greyed-out button: the key does nothing, as in Windows.
            return True
        if isinstance(control, wx.CheckBox):
            control.SetFocus()
            control.SetValue(not control.GetValue())
            command = wx.CommandEvent(wx.wxEVT_CHECKBOX, control.GetId())
            command.SetInt(int(control.GetValue()))
        else:
            command = wx.CommandEvent(wx.wxEVT_BUTTON, control.GetId())
        command.SetEventObject(control)
        wx.PostEvent(control.GetEventHandler(), command)
        return True
    return False


def _vesync_purifier_level_label(level, fan_levels):
    """Returns the display text for a fan level.

    For Core 200S/300S (3 levels) the plain-text label is appended as
    well (e.g. "1 (Low)"). For models with 4 or 5 levels there is no
    unambiguous wording in the Levoit app, so we only show the number.
    """
    if level is None:
        return "?"
    if fan_levels and len(fan_levels) == 3 and level in VESYNC_PURIFIER_LEVEL_LABELS_3:
        return f"{level} ({VESYNC_PURIFIER_LEVEL_LABELS_3[level]})"
    return str(level)
