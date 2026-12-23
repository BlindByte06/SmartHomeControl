# -*- coding: utf-8 -*-
"""Opens a modal dialog only where NVDA can go on reading it.

NVDA reads through its core pump, and the pump is not re-entrant. A dialog
whose ShowModal starts INSIDE a pump cycle therefore opens, takes the
keyboard - and stays silent until it is closed, because the cycle that would
read it waits for ShowModal to return.

wx.CallAfter alone does not prevent that. api.processPendingEvents calls
wx.Yield, and wx.Yield runs what CallAfter has queued - in the middle of the
cycle. Normally that lasts milliseconds, but NVDA 2026.3 has a loop that can
go on for minutes: WxWebView.event_gainFocus waits for the inner window of an
Edge web view, without a time limit. When Edge cannot start there, that
window never comes.

Seen on 2026-12-19 and 2026-12-23: "Remote for Windows" runs as a service
account, its update window shows the release notes in an Edge web view, and
Edge may not write to that account's folder. From then on every NVDA+Shift+H
opened a mute device menu ("Starting freeze recovery" in nvda.log, with
event_gainFocus of NVDAObjects.IAccessible.wx above our ShowModal) - and
devices were switched in it without a word.
"""

import sys

import api
import eventHandler
import queueHandler
import ui
import wx
import addonHandler
from logHandler import log

try:
    addonHandler.initTranslation()
except Exception as e:
    log.debug(f"initTranslation failed: {e}")
if "_" not in globals():  # fallback if initTranslation() fails
    def _(s):
        return s

# How often and how long to wait for the running pump cycle to end. A normal
# one is over before the first retry.
RETRY_MS = 50
MAX_ATTEMPTS = 40

_PUMP = ('core', 'Notify')
_WEB_VIEW_WAIT = ('NVDAObjects.IAccessible.wx', 'event_gainFocus')


def _callers():
    """(module, function) of every Python frame that led here."""
    found = set()
    frame = sys._getframe(1)
    while frame is not None:
        found.add((frame.f_globals.get('__name__'), frame.f_code.co_name))
        frame = frame.f_back
    return found


def _end_web_view_wait():
    """Makes NVDA's wait for the inner window of a web view give up.

    The wait ends as soon as a gainFocus event is pending - meant for the
    focus having moved on. It never sees one, though: processPendingEvents
    empties the event queue before the condition is checked again.

    flushQueue runs as many entries as were waiting when it started, plus
    one. So this function, itself an entry, adds two: the empty one takes the
    extra turn, and the focus event is still waiting when the loop looks.
    The event is an ordinary one for the object that has the focus anyway.
    """
    def add_focus_event():
        focus = api.getFocusObject()
        if any(cls.__module__ == _WEB_VIEW_WAIT[0]
               for cls in type(focus).__mro__):
            # The web view itself: its focus event would start the same
            # wait again.
            focus = api.getForegroundObject()
        if focus is None:
            return
        queueHandler.queueFunction(queueHandler.eventQueue, _nothing)
        eventHandler.queueEvent('gainFocus', focus)

    queueHandler.queueFunction(queueHandler.eventQueue, add_focus_event)


def _nothing():
    """Takes one turn of the event queue - see _end_web_view_wait."""


def run_outside_pump(func, _attempt=0):
    """Calls ``func`` (wx thread) as soon as no pump cycle is running.

    At once in the normal case. Inside a cycle it is tried again after
    RETRY_MS; the endless wait for a web view is ended. If the cycle still
    does not end, ``func`` is NOT called: a dialog that nobody can hear is
    worse than none.
    """
    callers = _callers()
    if _PUMP not in callers:
        if _attempt:
            log.info(f"Dialog opened after {_attempt} attempts, once NVDA's "
                     f"pump cycle had ended")
        func()
        return
    if _attempt >= MAX_ATTEMPTS:
        log.warning("Dialog not opened: NVDA's pump cycle does not end, the "
                    "dialog could not be read")
        # Translators: Spoken instead of opening a dialog of the add-on while
        # NVDA itself is stuck waiting for a window of another program - the
        # dialog would open, but NVDA could not read it.
        ui.message(_("NVDA is waiting for a window of another program and "
                     "could not read the dialog. Restarting NVDA helps."))
        return
    if _WEB_VIEW_WAIT in callers:
        if not _attempt:
            log.warning("NVDA is stuck waiting for the web view of another "
                        "program - ending that wait before a dialog opens")
        try:
            _end_web_view_wait()
        except Exception as e:
            log.debug(f"Could not end the wait for the web view: {e}")
    wx.CallLater(RETRY_MS, run_outside_pump, func, _attempt + 1)
