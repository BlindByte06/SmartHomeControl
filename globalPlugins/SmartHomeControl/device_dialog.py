# -*- coding: utf-8 -*-
"""
Smart Home Control - Device dialog
Dialog with a hierarchical tree view for managing smart home devices (Meross, Netatmo)

"""

import wx
import ui
import threading
import tones
import time
import api
import eventHandler
from logHandler import log as _nvda_log

import addonHandler
try:
    addonHandler.initTranslation()
except Exception as e:
    _nvda_log.debug(f"initTranslation failed: {e}")
if "_" not in globals():  # fallback if initTranslation() fails
    # Without this fallback `_` stays undefined and the first `_()` call
    # raises a NameError mid-dialog instead of at import time.
    def _(s):
        return s

from .constants import (
    DIFFUSER_MODE_NAMES, MEROSS_WHITE_PRESET_NAMES,
    BEEP_ON, BEEP_OFF, BEEP_ERROR, BEEP_LOADING,
)


from .history import get_history
from .formatting import fmt_decimal, fmt_number
from .errors import log_failure
from .meross_devices import get_subdevice_battery

# Use the NVDA log instead of python-logging so all messages end up uniformly
# in the NVDA log (otherwise they may not show up at all depending on the NVDA
# config).
log = _nvda_log

from .dialog_helpers import (_beep, ctrl_letter_in, name_notebook,
                             press_outer_mnemonic, shortcut_in)
from .platform_utils import split_by_platform, platform_of, PLATFORM_LABELS
from . import platform_health
from .dialog_netatmo import _NetatmoDialogMixin
from .dialog_vesync import _VeSyncDialogMixin
from .dialog_meross import _MerossDialogMixin
from .dialog_cozytouch import _CozytouchDialogMixin
from .dialog_petlibro import _PetlibroDialogMixin
from .dialog_help import _ContextHelpMixin
from .dialog_favorites import _FavoritesTreeMixin
from .dialog_history import HistoryDialog  # noqa: F401 (re-export, used below)
from .dialog_platform_status import PlatformStatusDialog


class _RowRecorder:
    """Stands in for the tree while a row builder runs.

    The builders append straight to ``self.tree``. Swapped in for it, this
    keeps the ``[text, data]`` of every row the builder would have added to
    ``node`` instead of adding it - see _replace_rows_below_focus. Anything
    nested deeper (the outlets of a power strip) marks the recording as
    unusable; every other call goes to the real tree.
    """

    def __init__(self, tree, node):
        self._tree = tree
        self._node = node
        self.rows = []
        self.nested = False

    def AppendItem(self, parent, text, *args, **kwargs):
        if parent != self._node:
            self.nested = True
        self.rows.append([text, None])
        return len(self.rows) - 1

    def SetItemData(self, item, data):
        if isinstance(item, int) and 0 <= item < len(self.rows):
            self.rows[item][1] = data
        else:
            self.nested = True

    def SetItemHasChildren(self, *args, **kwargs):
        self.nested = True

    def Collapse(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return getattr(self._tree, name)


class SmartHomeControlDialog(_NetatmoDialogMixin, _VeSyncDialogMixin, _MerossDialogMixin,
                         _CozytouchDialogMixin, _PetlibroDialogMixin,
                         _ContextHelpMixin, _FavoritesTreeMixin,
                         wx.Dialog):
    """Dialog for managing smart home devices with a TreeCtrl"""

    # Ctrl+letter keys the dialog has taken (search, history, platform
    # status, status line, favorite). The settings key comes from the
    # translated label of its button and must not be one of them.
    _TAKEN_CTRL_LETTERS = frozenset('FHPTB')

    def __init__(self, parent, plugin):
        super(SmartHomeControlDialog, self).__init__(
            parent,
            # Translators: Title of the main window with the device overview.
            title=_("Smart home devices"),
            size=(800, 600)  # larger for the status line
        )
        
        self.plugin = plugin
        self.filter_mode = "all"  # filter: all, online, offline, plugs, lights, sensors
        self.sort_mode = "name"  # sort order: name, type, status
        self.last_update_time = None
        self.search_text = ""
        self.last_announced_device = None  # for shorter follow-up announcements
        self._loading_beep_timer = None  # timer for the loading beep
        self._is_destroyed = False  # flag for safe closing while loading
        self._suppress_tree_focus_event = False  # prevents duplicate NVDA announcements on live updates
        # Blocks tree rebuilds while a child dialog (mode selection,
        # confirmation dialog, ...) is open. Otherwise a background refresh
        # running in parallel can rebuild the tree items underneath the active
        # modal dialog, which crashes NVDA's gainFocus with
        # 'BrokenCommctrl5Item' errors and briefly freezes the tree (see the
        # NVDA_LOG analysis).
        self._suppress_live_updates = False
        # Filter warning banner state (see _update_filter_warning_banner).
        self._last_filter_warning_text = None
        self._filter_warning_announced = False
        # What the tree was last built from (see _tree_signature). None means
        # "nothing built yet" - then a refresh always rebuilds.
        self._last_tree_signature = None
        self._create_ui()
        
        # Bind EVT_CLOSE for clean teardown
        self.Bind(wx.EVT_CLOSE, self._on_dialog_close)
        self.CenterOnScreen()
    
    def _create_ui(self):
        """Builds the user interface"""
        panel = wx.Panel(self)
        main_sizer = wx.BoxSizer(wx.VERTICAL)
        
        # Dialog-wide ESC handler
        self.Bind(wx.EVT_CHAR_HOOK, self._on_dialog_char)

        # ---- Filter warning banner (at the very top) ----
        # Only becomes visible and focusable when at least one VeSync purifier
        # reaches the filter warning threshold. Deliberately created AND
        # inserted BEFORE the notebook so it is both visually at the top and
        # first in the tab order. A wx.TextCtrl (not StaticText) because NVDA
        # only reads StaticText with the review cursor - a focusable field is
        # read while tabbing. Read-only and multiline, see _READ_ONLY_LINE.
        self.filter_warning_bar = wx.TextCtrl(
            panel, value="", style=self._READ_ONLY_LINE)
        self.filter_warning_bar.SetBackgroundColour(panel.GetBackgroundColour())
        self.filter_warning_bar.SetForegroundColour(wx.RED)
        self.filter_warning_bar.SetMinSize(
            (-1, self.filter_warning_bar.GetCharHeight() + 8))
        # Translators: Accessible name of the filter warning field at the top
        # of the dialog.
        self.filter_warning_bar.SetName(_("Filter warning"))
        self.filter_warning_bar.Hide()
        main_sizer.Add(self.filter_warning_bar, 0, wx.ALL | wx.EXPAND, 5)

        # ---- Notebook with two tabs: devices + device favorites ----
        self.notebook = wx.Notebook(panel)
        # Translators: Accessible name for the tab switching control in the
        # device dialog.
        self.notebook.SetName(_("View"))

        # ========== Tab 1: devices ==========
        devices_page = wx.Panel(self.notebook)
        devices_sizer = wx.BoxSizer(wx.VERTICAL)

        # Toolbar for filter/sort order
        toolbar_sizer = wx.BoxSizer(wx.HORIZONTAL)

        # Filter with accessible name and help text
        # Translators: Label for the filter selection in the device overview.
        filter_label = wx.StaticText(devices_page, label=_("&Filter:"))
        toolbar_sizer.Add(filter_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        self.filter_choice = wx.Choice(devices_page, choices=[
            # Translators: Filter option: show all devices.
            _("All"),
            # Translators: Filter option: show only online devices.
            _("Online only"),
            # Translators: Filter option: show only offline devices.
            _("Offline only"),
            # Translators: Filter option: only smart plugs.
            _("Plugs only"),
            # Translators: Filter option: only smart lamps.
            _("Lamps only"),
            # Translators: Filter option: only sensors (temperature, water,
            # etc.).
            _("Sensors only"),
        ])
        self.filter_choice.SetSelection(0)
        self.filter_choice.Bind(wx.EVT_CHOICE, self._on_filter_changed)
        self.filter_choice.SetName(_("Filter"))
        # Translators: Tooltip for the filter control.
        self.filter_choice.SetToolTip(_("Filter device list by type or status"))
        toolbar_sizer.Add(self.filter_choice, 0, wx.ALL, 5)

        # Sort order with accessible name and help text
        # Translators: Label for the sort selection in the device overview.
        sort_label = wx.StaticText(devices_page, label=_("S&ort order:"))
        toolbar_sizer.Add(sort_label, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 5)

        self.sort_choice = wx.Choice(devices_page, choices=[
            # Translators: Sort option: alphabetically by device name.
            _("By name"),
            # Translators: Sort option: grouped by device type.
            _("By type"),
            # Translators: Sort option: by on/off or online status.
            _("By status"),
        ])
        self.sort_choice.SetSelection(0)
        self.sort_choice.Bind(wx.EVT_CHOICE, self._on_sort_changed)
        # Translators: Accessible name of the sort order combo box in the
        # device menu.
        self.sort_choice.SetName(_("Sort order"))
        # Translators: Tooltip for the sort control.
        self.sort_choice.SetToolTip(_("Change device order"))
        toolbar_sizer.Add(self.sort_choice, 0, wx.ALL, 5)

        devices_sizer.Add(toolbar_sizer, 0, wx.ALL | wx.EXPAND, 0)

        # Tree view with accessible name
        # Translators: Label above the device tree.
        tree_label = wx.StaticText(devices_page, label=_("&Devices:"))
        devices_sizer.Add(tree_label, 0, wx.ALL, 5)

        self.tree = wx.TreeCtrl(
            devices_page,
            style=wx.TR_DEFAULT_STYLE | wx.TR_HIDE_ROOT | wx.TR_SINGLE
        )
        self.tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_item_activated)
        self.tree.Bind(wx.EVT_CHAR_HOOK, self._on_tree_char)
        self.tree.Bind(wx.EVT_TREE_ITEM_EXPANDING, self._on_item_expanding)
        # Translators: Accessible name of the device tree in the device menu.
        self.tree.SetName(_("Device list"))
        # Translators: Tooltip with the most important shortcuts for the device
        # list.
        self.tree.SetToolTip(_(
            "Enter/Space: execute action, arrow keys: navigate, F1: context "
            "help, F5: refresh, Ctrl+F: search, 1-9: jump to category, "
            "letters: quick search"
        ))
        devices_sizer.Add(self.tree, 1, wx.ALL | wx.EXPAND, 5)

        devices_page.SetSizer(devices_sizer)
        # Translators: Name of the first tab in the device dialog (& marks the
        # accelerator).
        self.notebook.AddPage(devices_page, _("All devices"))

        # ========== Tab 2: device favorites ==========
        fav_page = wx.Panel(self.notebook)
        fav_sizer = wx.BoxSizer(wx.VERTICAL)

        # The label right before the tree is what NVDA names it by. The hint
        # stood there and the tree was called "Ctrl+B on a device ..."; it
        # now comes after the tree.
        # Translators: Label above the favorites tree.
        fav_label = wx.StaticText(fav_page, label=_("Favorites:"))
        fav_sizer.Add(fav_label, 0, wx.ALL, 5)

        self.fav_tree = wx.TreeCtrl(
            fav_page,
            style=wx.TR_DEFAULT_STYLE | wx.TR_HIDE_ROOT | wx.TR_SINGLE
        )
        self.fav_tree.Bind(wx.EVT_TREE_ITEM_ACTIVATED, self._on_fav_item_activated)
        self.fav_tree.Bind(wx.EVT_CHAR_HOOK, self._on_fav_tree_char)
        self.fav_tree.SetName(_("Device favorites"))
        # Translators: Tooltip of the favorites list with keyboard shortcuts.
        self.fav_tree.SetToolTip(_(
            "Enter/Space: execute action, arrow keys: navigate, F1: help, F5: "
            "refresh, Ctrl+B: remove favorite"
        ))
        fav_sizer.Add(self.fav_tree, 1, wx.ALL | wx.EXPAND, 5)

        # Translators: Hint below the favorites tree about keyboard usage.
        # "All devices" is the name of the first tab.
        fav_hint = wx.StaticText(fav_page, label=_(
            "Ctrl+B on a device in the \"All devices\" tab: add or remove a "
            "favorite"
        ))
        fav_sizer.Add(fav_hint, 0, wx.ALL, 5)

        fav_page.SetSizer(fav_sizer)
        # Translators: Name of the second tab in the device dialog.
        self.notebook.AddPage(fav_page, _("Device favorites"))
        name_notebook(self.notebook)

        # Pick the start tab from the setting (0 = devices, 1 = favorites).
        if getattr(self.plugin, 'start_tab', 'devices') == 'favorites':
            self.notebook.SetSelection(1)

        main_sizer.Add(self.notebook, 1, wx.ALL | wx.EXPAND, 5)
        
        # ---- Status line (outside the notebook) ----
        # A read-only MULTILINE field (see _READ_ONLY_LINE). NVDA only reads
        # wx.StaticText with the review cursor, and a single-line read-only
        # field is left out of the tab order by wx.
        status_sizer = wx.BoxSizer(wx.HORIZONTAL)
        # Translators: Label before the status display at the bottom of the
        # dialog.
        status_label = wx.StaticText(panel, label=_("&Status:"))
        status_sizer.Add(status_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)

        # Translators: Initial text of the status display.
        self.status_bar = wx.TextCtrl(
            panel,
            value=_("Loading devices..."),
            style=self._READ_ONLY_LINE,
        )
        self.status_bar.SetBackgroundColour(panel.GetBackgroundColour())
        self.status_bar.SetMinSize((-1, self.status_bar.GetCharHeight() + 8))
        # Accessible name; some screen readers use the label of the preceding
        # StaticText, but the duplication does no harm.
        # Translators: Accessible name of the status bar in the device menu.
        self.status_bar.SetName(_("Status"))
        status_sizer.Add(self.status_bar, 1, wx.ALIGN_CENTER_VERTICAL)

        main_sizer.Add(status_sizer, 0, wx.ALL | wx.EXPAND, 5)

        # ---- Buttons ----
        button_sizer = wx.BoxSizer(wx.HORIZONTAL)

        # The buttons below carry the key in brackets and no "&": a button
        # with both read out two keys for one command ("Search (Ctrl+F)
        # button Alt+C"). The keys work anywhere in the dialog
        # (_on_dialog_char).
        # Translators: Button for opening the device search (shortcut in
        # parentheses).
        search_btn = wx.Button(panel, label=_("Search (Ctrl+F)"))
        # Translators: Accessible name of the search button in the device menu.
        search_btn.SetName(_("Find devices"))
        search_btn.Bind(wx.EVT_BUTTON, lambda e: self._on_search())
        button_sizer.Add(search_btn, 0, wx.ALL, 5)

        # Translators: Button for reloading the device status.
        self.refresh_btn = wx.Button(panel, label=_("Refresh (F5)"))
        # Translators: Accessible name of the refresh button in the device
        # menu.
        self.refresh_btn.SetName(_("Refresh devices"))
        self.refresh_btn.Bind(wx.EVT_BUTTON, self._on_refresh)
        button_sizer.Add(self.refresh_btn, 0, wx.ALL, 5)

        # Translators: Button opens the history of all switch actions and
        # sensor values.
        history_btn = wx.Button(panel, label=_("History (Ctrl+H)"))
        # Translators: Accessible name of the history button in the device
        # menu.
        history_btn.SetName(_("Open history"))
        history_btn.Bind(wx.EVT_BUTTON, lambda e: self._show_history_dialog())
        # Translators: Tooltip of the history button.
        history_btn.SetToolTip(_("Shows the history of all switch actions and "
                                 "sensor readings"))
        button_sizer.Add(history_btn, 0, wx.ALL, 5)

        # Translators: Button opens the list of platform faults and the
        # devices that did not answer.
        status_btn = wx.Button(panel, label=_("Platform status (Ctrl+P)"))
        # Translators: Accessible name of the platform status button.
        status_btn.SetName(_("Open the platform status"))
        status_btn.Bind(wx.EVT_BUTTON,
                        lambda e: self._show_platform_status_dialog())
        # Translators: Tooltip of the platform status button.
        status_btn.SetToolTip(_("Shows which platforms had a fault and which "
                                "devices did not answer"))
        button_sizer.Add(status_btn, 0, wx.ALL, 5)

        # Translators: Button opens the settings dialog (Smart Home). The
        # letter after "Ctrl+" IS the key: choose one that suits the
        # translated word (German: "Einstellungen (Strg+E)"). Not F, H, P, T
        # or B - the dialog uses those already.
        settings_label = _("Settings (Ctrl+S)")
        letter = ctrl_letter_in(settings_label)
        if letter is None or letter in self._TAKEN_CTRL_LETTERS:
            log.warning(f"Settings button names no usable key: {settings_label!r}")
            letter = None
        self._settings_key = letter
        self._settings_shortcut = shortcut_in(settings_label) if letter else None
        settings_btn = wx.Button(panel, label=settings_label)
        # Translators: Accessible name of the settings button in the device
        # menu.
        settings_btn.SetName(_("Open settings"))
        settings_btn.Bind(wx.EVT_BUTTON, self._on_settings)
        button_sizer.Add(settings_btn, 0, wx.ALL, 5)

        # Translators: Button for closing the device dialog.
        close_btn = wx.Button(panel, wx.ID_CLOSE, label=_("Close (Esc)"))
        # Translators: Accessible name of the close button in the device menu.
        close_btn.SetName(_("Close dialog"))
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.Close())
        button_sizer.Add(close_btn, 0, wx.ALL, 5)
        
        main_sizer.Add(button_sizer, 0, wx.ALL | wx.CENTER, 5)
        
        panel.SetSizer(main_sizer)
        
        # PERFORMANCE: check whether the cache is fresh for an immediate
        # display
        cache_fresh = self.plugin.is_cache_fresh() if hasattr(self.plugin, 'is_cache_fresh') else False
        
        if cache_fresh and self.plugin.devices:
            # IMMEDIATE display from the cache - no loading needed!
            log.debug(f"Dialog: showing {len(self.plugin.devices)} cached devices immediately")
            self._populate_tree(self.plugin.devices)
            self._focus_first_tree_item()
        else:
            # The dialog initially shows "Loading..." in the tree
            self._show_loading_state()
            # Load the devices asynchronously (does not block the UI thread!)
            wx.CallAfter(self._load_devices_async)
        
        # The ESC key for closing is handled in _on_tree_char

    # Style of the two one-line text fields that only show something (filter
    # warning, status line). They used to be editable fields whose EVT_CHAR
    # handler swallowed every key - which blocks typing, but the arrow keys,
    # Home/End and Ctrl+C go through the same event, so the text could be
    # heard once on focus and neither be read character by character nor be
    # copied. Read-only does what was meant. Multiline because wx leaves a
    # single-line read-only field out of the tab order; the notes in the
    # settings and the detail view of the history are built the same way.
    _READ_ONLY_LINE = (wx.BORDER_NONE | wx.TE_READONLY | wx.TE_MULTILINE
                       | wx.TE_NO_VSCROLL)

    def _set_status_text(self, text, announce=False):
        """Sets the text of the status line.

        The status field is a read-only wx.TextCtrl (see _READ_ONLY_LINE),
        focusable and read by NVDA as an edit field. SetValue does NOT
        trigger an automatic NVDA speech event. For important status changes (login
        phases, errors, "Refreshing...") announce=True should be set - then
        an additional ui.message() happens.

        Args:
            text: new status line text
            announce: True -> additionally announce via NVDA speech
        """
        try:
            self.status_bar.SetValue(text or "")
        except Exception:
            return
        if announce and text:
            try:
                ui.message(text)
            except Exception as e:
                log.debug(f"Ignored error in _set_status_text: {e}")

    def _get_status_text(self):
        """Current status line text."""
        try:
            return self.status_bar.GetValue()
        except Exception:
            return ""

    def _show_loading_state(self):
        """Shows the loading state in the tree (immediately, without blocking)"""
        self.tree.DeleteAllItems()
        # Translators: Root node label of the device tree.
        root = self.tree.AddRoot(_("Devices"))
        # Translators: Placeholder entry while the device list is loading.
        loading_item = self.tree.AppendItem(root, _("Loading devices..."))
        self.tree.SetItemData(loading_item, {'type': 'loading'})
        # Note: with TR_HIDE_ROOT the root's children are shown automatically,
        # Expand(root) must NOT be called!
        # Translators: Status line text while the connection is being
        # established. No separate ui.message - the ui.message below is
        # enough.
        self._set_status_text(_("Connecting..."))
        # Short announcement (its own phrase - the status line shows
        # "Connecting...")
        ui.message(_("Loading devices..."))
        # Start the periodic loading beep (every 1 second)
        self._start_loading_beep()

    def _start_loading_beep(self):
        """Starts the periodic beep while loading"""
        self._stop_loading_beep()  # make sure no old timer is running
        self._loading_beep_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_loading_beep, self._loading_beep_timer)
        self._loading_beep_timer.Start(1000)  # every 1000ms = 1 second
        # Play the first beep immediately
        _beep(BEEP_LOADING)

    def _stop_loading_beep(self):
        """Stops the loading beep timer"""
        if self._loading_beep_timer:
            self._loading_beep_timer.Stop()
            self._loading_beep_timer = None

    def _on_loading_beep(self, event):
        """Timer event: plays the loading beep"""
        _beep(BEEP_LOADING)


    def _show_modal_safely(self, dlg):
        """Shows a child dialog modally and blocks tree rebuilds meanwhile.

        Used for all modal child dialogs whose appearance could collide with
        a running background refresh. During the modal, live updates of the
        main tree are suppressed so NVDA does not end up in the
        'BrokenCommctrl5Item' state (see the log analysis: mode selection +
        parallel refresh => tree corruption / freeze).
        """
        previous = getattr(self, '_suppress_live_updates', False)
        self._suppress_live_updates = True
        try:
            return dlg.ShowModal()
        finally:
            self._suppress_live_updates = previous


    def _append_info(self, parent_node, device, text, key=None):
        """Helper: appends an info line

        ``key`` identifies the line across a rebuild, independently of its
        position. Lines that appear and disappear with the device state
        need one, otherwise the focus is restored onto whatever ended up at
        the old index (see _rebuild_vesync_children_preserving_focus).
        """
        item = self.tree.AppendItem(parent_node, text)
        self.tree.SetItemData(item, {
            'type': 'info', 'device': device, 'key': key
        })
        return item

    def _append_action(self, parent_node, device, text, action, key=None):
        """Helper: appends an action (``key`` as in _append_info)"""
        item = self.tree.AppendItem(parent_node, text)
        self.tree.SetItemData(item, {
            'type': 'action', 'device': device, 'action': action, 'key': key
        })
        return item

    def _rebuild_children_keeping_focus(self, device_item, label, refill):
        """Rebuilds the rows of one device and puts the focus back on its row.

        ``label`` is the device node's new text, ``refill`` appends the new
        rows. VeSync, Cozytouch and Petlibro come here when their live update
        finds rows that appeared or disappeared.

        The focus is restored by the row's ``key`` where it carries one, and
        only otherwise by position. Position alone moved the reader onto a
        different row whenever a row above it came or went: a water heater
        that starts heating gains "Currently heating" near the top, and the
        focus slid from "Boost: On" onto "Operating mode" - one Enter away
        from changing the wrong setting. On an air fryer the end of a
        programme moved it from the temperature onto "Cannot be operated
        yet", at the very moment the news was that the food was done.

        When the row really is gone, the search walks back up the old order
        to the nearest row that survived. Up rather than down on purpose: the
        rows above are the ones the vanished row belonged to, so the boost
        duration hands over to the boost switch and the fryer's temperature
        to the programme state - not to the favorites entry.
        """
        focused_item = self.tree.GetFocusedItem()
        focused_index = -1
        focused_key = None
        old_keys = []
        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            old_keys.append((self.tree.GetItemData(child) or {}).get('key'))
            if focused_item.IsOk() and child == focused_item:
                focused_index = len(old_keys) - 1
                focused_key = old_keys[-1]
            child, cookie = self.tree.GetNextChild(device_item, cookie)

        self._set_device_label(device_item, label)
        self.tree.DeleteChildren(device_item)
        refill()

        if focused_index < 0:
            return
        children = []
        by_key = {}
        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            children.append(child)
            key = (self.tree.GetItemData(child) or {}).get('key')
            if key is not None:
                by_key.setdefault(key, child)
            child, cookie = self.tree.GetNextChild(device_item, cookie)

        target = by_key.get(focused_key)
        if target is None:
            # The row is gone: the nearest one above it that survived.
            for key in reversed(old_keys[:focused_index]):
                if key is not None and key in by_key:
                    target = by_key[key]
                    break
        if target is None and focused_index < len(children):
            # Rows without a key (purifiers, fans) keep the old behaviour.
            target = children[focused_index]
        if target is None and children:
            target = children[-1]
        if target is None or not target.IsOk():
            return
        if self.tree.GetFocusedItem() == target:
            # Already where it belongs. Selecting it again would fire a focus
            # event for no movement, and the screen reader would read the
            # row out once more.
            return
        self._suppress_tree_focus_event = True
        try:
            self.tree.SelectItem(target)
            # SelectItem moves the focus in a single-selection tree, so a
            # SetFocusedItem after it fired a SECOND focus event for the same
            # row: after a programme ended, NVDA announced "Programme state:
            # standby" twice, eight milliseconds apart. Only nudge the focus
            # if selecting did not already take it there.
            if self.tree.GetFocusedItem() != target:
                self.tree.SetFocusedItem(target)
        finally:
            wx.CallAfter(setattr, self, '_suppress_tree_focus_event', False)

    def _on_dialog_close(self, event):
        """Handler for closing the dialog - safe teardown"""
        # Set the flag to stop background threads
        self._is_destroyed = True
        # Stop the timer to prevent access to a destroyed window
        self._stop_loading_beep()
        # Clear the dialog reference in the plugin
        if hasattr(self.plugin, '_active_dialog') and self.plugin._active_dialog is self:
            self.plugin._active_dialog = None
        # Forward the event (closes the dialog)
        event.Skip()
    
    def _safe_call_after(self, func, *args, **kwargs):
        """
        Thread-safe wx.CallAfter wrapper that checks whether the dialog still exists.
        Prevents crashes when the dialog is closed during background loading.
        """
        if not self._is_destroyed:
            if args or kwargs:
                wx.CallAfter(lambda: func(*args, **kwargs) if not self._is_destroyed else None)
            else:
                wx.CallAfter(lambda: func() if not self._is_destroyed else None)

    def _on_tree(self, tree, func, *args):
        """Runs ``func`` with ``self.tree`` set to ``tree`` (on the wx thread).

        The handlers work on ``self.tree``, and an action started in the
        favourites tab sets it to the favourites tree only for as long as
        _on_fav_item_activated runs. The answer of the cloud comes later, when
        ``self.tree`` is the device tree again - and the callback then handed
        an item of the favourites tree to the other control. NVDA crashed when
        the menu was closed afterwards (nvda-old.log of 2026-10-17, 22:40:13,
        after switching a plug from the favourites tab). The runners note the
        tree when the action starts and run their callbacks through here.
        """
        previous, self.tree = self.tree, tree
        try:
            return func(*args)
        finally:
            self.tree = previous
            # The action has reported back - the tree may be rebuilt again.
            self._action_started_at = 0

    # How long a started action holds back tree rebuilds at most. Longer than
    # the slowest action (a Petlibro feeding waits 30 s for its record, a
    # Cozytouch time program reads back for several days in a row), short
    # enough that a lost callback does not freeze the tree for good.
    _ACTION_CALLBACK_WAIT = 180

    def _action_callback_pending(self):
        """True while a started action has not reported back yet.

        Its callback still holds the tree item the action was started from.
        A live update or a refresh that rebuilt those rows in the meantime
        left that item pointing at a deleted tree entry.
        """
        started = getattr(self, '_action_started_at', 0)
        return bool(started) and (time.time() - started) < self._ACTION_CALLBACK_WAIT

    def _begin_cloud_action(self):
        """Guard for background cloud actions: only one at a time.

        The switch/mode actions run on a thread (see _execute_action) so the
        wx thread - and with it NVDA - does not freeze during cloud calls
        taking up to 10-25 s. The guard keeps a second Enter press from
        starting another action in parallel and tree rebuilds from
        overlapping.
        """
        if getattr(self, '_cloud_action_running', False):
            # Translators: Message when an action is triggered while the
            # previous one is still running.
            ui.message(_("Please wait - the previous action is still running"))
            return False
        self._cloud_action_running = True
        self._action_started_at = time.time()
        return True

    def _run_cloud_call(self, context, call, on_done, on_error=None,
                        worker_done=None):
        """Runs a blocking cloud call off the wx thread - one at a time.

        VeSync, the Netatmo thermostat and the Meross lamps used to call the
        cloud right here on the wx thread: a VeSync command waits up to 12
        seconds and once more after a network error, a Netatmo one 30 seconds
        and two more after a 503, a Meross lamp up to 120. All that time
        NVDA itself stood still - no speech, no key - which is the worst way
        to fail for someone who cannot see that the program is merely busy.

        ``call`` runs on a worker thread. On success ``worker_done(result)``
        runs there as well - for what must happen even if the dialog is
        closed meanwhile, the history above all - and then ``on_done(result)``
        on the wx thread. On a failure the error tone sounds and
        ``on_error(exception)`` runs on the wx thread; without one, the
        failure is announced in general words.

        Returns False when another action is still running.
        """
        if not self._begin_cloud_action():
            return False
        # See _on_tree: the callbacks belong to the tree the action came from.
        tree = self.tree

        def task():
            try:
                result = call()
            except Exception as e:
                self._cloud_action_running = False
                _beep(BEEP_ERROR)
                log_failure(context, e)
                if on_error is not None:
                    self._safe_call_after(self._on_tree, tree, on_error, e)
                else:
                    self._safe_call_after(
                        self._on_tree, tree, ui.message,
                        self._format_network_error(str(e)))
                return
            self._cloud_action_running = False
            if worker_done is not None:
                try:
                    worker_done(result)
                except Exception as e:
                    log.debug(f"{context}: bookkeeping after success failed: {e}")
            self._safe_call_after(self._on_tree, tree, on_done, result)

        threading.Thread(target=task, daemon=True).start()
        return True

    def _load_devices_async(self):
        """Loads the devices in the background without freezing the UI"""

        def background_load():
            try:
                # Check whether the dialog was already closed
                if self._is_destroyed:
                    return
                    
                # OPTIMIZED: use the central plugin cache for immediate
                # loading. Check whether cached devices exist and are still
                # fresh
                cache_valid = self.plugin.is_cache_fresh() if hasattr(self.plugin, 'is_cache_fresh') else (
                    self.plugin.devices and 
                    self.last_update_time and 
                    (time.time() - self.last_update_time) < 30
                )
                
                if cache_valid and self.plugin.devices:
                    # Use the cache - super fast! (NO network call)
                    log.debug(f"Dialog: cache fresh - showing {len(self.plugin.devices)} devices immediately")
                    self._safe_call_after(self._populate_tree_from_cache)
                else:
                    # Load fresh data (status update only, no full discovery)
                    self._safe_call_after(self._set_status_text, _("Loading "
                                                                   "devices..."))
                    
                    # Check again before the network call
                    if self._is_destroyed:
                        return
                        
                    devices = self.plugin.refresh_devices()
                    self.last_update_time = time.time()
                    self._safe_call_after(self._populate_tree, devices)
                    
            except Exception as e:
                log_failure("Loading the device list failed", e)
                if not self._is_destroyed:
                    self._safe_call_after(self._show_error_state, str(e))
        
        threading.Thread(target=background_load, daemon=True).start()
    
    def _populate_tree_from_cache(self):
        """Quickly fills the tree from the cache"""
        # Stop the loading beep (if still active)
        self._stop_loading_beep()
        # Use the timestamp from the plugin cache
        if hasattr(self.plugin, '_last_refresh_time') and self.plugin._last_refresh_time > 0:
            self.last_update_time = self.plugin._last_refresh_time
        self._populate_tree(self.plugin.devices)
        # Translators: Message when opening the dialog with cached data.
        ui.message(_("{count} devices loaded from cache").format(count=len(self.plugin.devices)))
    
    def refresh_all_device_data_live(self, force=False):
        """
        Updates ALL device data in the tree view after a background refresh.

        This method is called by the background refresh thread while the
        dialog is open. It updates all dynamic values:
        - on/off status
        - power (watts)
        - temperature/humidity
        - brightness, color, color temperature
        - Netatmo thermostat: target temperature, heating mode, device label

        If the focused element changed, NVDA is notified.

        Args:
            force: skips the debounce below. Set by the manual refresh, which
                is a user action and must not be swallowed by a background
                tick that happened to arrive a moment earlier.
        """
        if self._is_destroyed:
            return

        # If a child dialog (mode selection, confirmation, ...) is open
        # modally, we postpone the live update. Otherwise recreating the tree
        # children would break NVDA's focus tracking on the main dialog behind
        # it (BrokenCommctrl5Item / "level 0").
        if getattr(self, '_suppress_live_updates', False):
            log.debug("Live update skipped: a child dialog is active")
            return

        # Nor while an action waits for the cloud: its callback rebuilds the
        # rows of its device itself, from the item it was started on, and a
        # rebuild in between would leave that item pointing at a deleted
        # entry. The next poll brings the update.
        if self._action_callback_pending():
            log.debug("Live update skipped: an action has not reported back yet")
            return

        # Debounce: the polling scheduler can trigger this method in quick
        # succession via wx.CallAfter (e.g. the forced immediate poll on
        # opening plus a regular tick). If they arrive close together, two tree
        # walks would run back to back, which is harmless with the incremental
        # update but costs NVDA unnecessary CPU time. Hence ~0.7 s debounce.
        now = time.time()
        last = getattr(self, '_last_live_refresh_ts', 0)
        if not force and now - last < 0.7:
            log.debug("Live update debounced (too soon after the previous refresh)")
            return
        self._last_live_refresh_ts = now

        try:
            root = self.tree.GetRootItem()
            if not root.IsOk():
                return

            # Remember the focused element for change detection
            focused_item = self.tree.GetFocusedItem()
            focused_old_text = self.tree.GetItemText(focused_item) if focused_item.IsOk() else ""

            # Walk platform nodes > categories > devices (3-level hierarchy)
            platform, p_cookie = self.tree.GetFirstChild(root)
            while platform.IsOk():
                category, c_cookie = self.tree.GetFirstChild(platform)
                while category.IsOk():
                    device_item, d_cookie = self.tree.GetFirstChild(category)
                    while device_item.IsOk():
                        data = self.tree.GetItemData(device_item)
                        if data and data.get('type') == 'device':
                            device = data.get('device')
                            if device:
                                self._update_device_tree_item_data(device_item, device)
                                self._refresh_meross_label(device_item)
                                # Netatmo thermostat: update the device label
                                # (mode in the name)
                                if getattr(device, 'is_netatmo', False) and getattr(device, 'is_thermostat', False):
                                    new_label = self._get_netatmo_device_label(device)
                                    current_label = self.tree.GetItemText(device_item)
                                    if new_label != current_label:
                                        self.tree.SetItemText(device_item, new_label)
                        device_item, d_cookie = self.tree.GetNextChild(category, d_cookie)
                    category, c_cookie = self.tree.GetNextChild(platform, c_cookie)
                platform, p_cookie = self.tree.GetNextChild(root, p_cookie)
            
            # Note: no additional ui.message() here! The change is already
            # reported to NVDA via SelectItem in
            # _rebuild_netatmo_thermostat_children. This eliminated a duplicate
            # announcement.
            new_focused_item = self.tree.GetFocusedItem()
            if new_focused_item.IsOk():
                focused_new_text = self.tree.GetItemText(new_focused_item)
                if focused_old_text and focused_new_text != focused_old_text:
                    log.debug(f"Live update: focused item changed: '{focused_old_text}' -> '{focused_new_text}'")

            self._refresh_favorites_live()

            # Update the status line - use _update_status_bar for a consistent
            # format
            self.last_update_time = time.time()
            self._update_status_bar()
            # Reconcile the filter warning banner with fresh filter_life values
            # (only announces on a new/changed warning).
            self._update_filter_warning_banner()

        except Exception as e:
            log.debug(f"Live refresh failed: {e}")

    def _refresh_favorites_live(self):
        """Brings the favorites tab up to the state the poll just delivered.

        Only F5 used to refresh it: a plug switched in the devices tab was
        still "off" in the favorites half a minute later (live test of
        2026-12-18), and since 26.12.2 the row itself says so. While the
        focus is in the favorites tree only the values are written, which
        moves nothing; otherwise the tree may be rebuilt, which nobody
        hears.
        """
        fav_tree = getattr(self, 'fav_tree', None)
        if fav_tree is None:
            return
        try:
            if fav_tree.HasFocus():
                self._update_favorites_in_place()
            else:
                self._refresh_favorites_tree()
        except Exception as e:
            log.debug(f"Live refresh of the favorites failed: {e}")

    def _update_device_tree_item_data(self, device_item, device):
        """
        Updates all dynamic data of a device in the tree view.

        Args:
            device_item: TreeItemId of the device
            device: MerossDevice object with current data
        """
        # Netatmo thermostats: incremental update analogous to Meross/VeSync.
        # Avoids the DeleteChildren/AppendItem in the standard refresh, which
        # caused flickering on the braille display and re-speaking of the
        # focused item on every 30 s tick. Structural changes (e.g. "open
        # window" appears) still trigger a one-time full rebuild.
        if getattr(device, 'is_netatmo', False) and getattr(device, 'is_thermostat', False):
            self._live_update_netatmo_thermostat_children(device_item, device)
            return

        # VeSync devices: incremental update analogous to Meross. NO
        # DeleteChildren/AppendItem is executed as long as the item structure
        # stays unchanged - only changed texts are updated via SetItemText.
        # This avoids the BrokenCommctrl5Item flickering and NVDA constantly
        # re-speaking the focused item on every 5 s fast poll.
        if getattr(device, 'is_vesync', False):
            self._live_update_vesync_children(device_item, device)
            return

        # Cozytouch devices: incremental update analogous to VeSync.
        if getattr(device, 'is_cozytouch', False):
            self._live_update_cozytouch_children(device_item, device)
            return

        # Petlibro devices: the same, from their own mixin.
        if getattr(device, 'is_petlibro', False):
            self._live_update_petlibro_children(device_item, device)
            return

        # Meross hubs: their info lines (Status: Online/Offline, connected
        # sensor count, and the per-sensor lines incl. battery) are recomputed
        # by _get_device_info, not by the generic on/off logic. Refresh them in
        # place so the battery value appears once the background poll delivered
        # it - without DeleteChildren flicker.
        if getattr(device, 'is_hub', False):
            self._live_update_hub_children(device_item, device)
            return

        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            current_text = self.tree.GetItemText(child)
            
            if child_data:
                info_type = child_data.get('type')
                
                # Update the info lines
                if info_type == 'info':
                    new_text = self._get_updated_info_text(current_text, device, child_data)
                    if new_text and new_text != current_text:
                        self.tree.SetItemText(child, new_text)
                
                # Update the toggle action
                elif info_type == 'action' and child_data.get('action') == 'toggle':
                    channel = child_data.get('channel')
                    if channel:
                        is_on = channel.is_on
                    else:
                        is_on = device.is_on if hasattr(device, 'is_on') else False
                    new_label = self._toggle_row_text(is_on)
                    if new_label != current_text:
                        self.tree.SetItemText(child, new_label)
                
                # Update the brightness action
                elif info_type == 'action' and child_data.get('action') == 'light_luminance':
                    if hasattr(device, 'get_luminance'):
                        luminance = device.get_luminance()
                        if luminance is not None:
                            new_text = _("Brightness: {value}% - press Enter "
                                         "to change").format(value=luminance)
                            if new_text != current_text:
                                self.tree.SetItemText(child, new_text)
                
                # Netatmo thermostat: update the target temperature
                elif info_type == 'action' and child_data.get('action') == 'netatmo_thermostat':
                    setpoint = device.get_setpoint_temp() if hasattr(device, 'get_setpoint_temp') else None
                    end_time = device.get_setpoint_end_time() if hasattr(device, 'get_setpoint_end_time') else None
                    new_text = self._format_setpoint_text(setpoint, end_time)
                    if new_text != current_text:
                        self.tree.SetItemText(child, new_text)
                
                # Netatmo thermostat: update the heating mode
                elif info_type == 'action' and child_data.get('action') == 'netatmo_therm_mode':
                    mode_text = self._get_netatmo_mode_text(device)
                    new_text = _("Heating mode: {mode} - press Enter to change").format(mode=mode_text)
                    if new_text != current_text:
                        self.tree.SetItemText(child, new_text)
                
                # Recursively for sub-elements (channels, etc.)
                if child_data.get('type') == 'device' and child_data.get('channel'):
                    channel = child_data.get('channel')
                    self._update_channel_tree_item_data(child, channel)

            child, cookie = self.tree.GetNextChild(device_item, cookie)

    def _live_update_hub_children(self, device_item, device):
        """Incrementally refreshes a hub's info lines without DeleteChildren.

        A hub's children are info lines (Status, connected-sensor count, one
        line per sensor with online status, model and battery) plus the
        favorite action. We recompute the info lines via _get_device_info and
        write them in place with SetItemText, so the battery value shows up as
        soon as the background poll delivered it - without the flicker/re-speak
        that DeleteChildren would cause. If the number of info lines changed
        (e.g. a sensor was added/removed), fall back to a full rebuild.
        """
        try:
            new_lines = self._get_device_info(device)

            info_children = []
            child, cookie = self.tree.GetFirstChild(device_item)
            while child.IsOk():
                cdata = self.tree.GetItemData(child)
                if cdata and cdata.get('type') == 'info':
                    info_children.append(child)
                child, cookie = self.tree.GetNextChild(device_item, cookie)

            if len(info_children) == len(new_lines):
                # Same structure: update only the changed texts in place.
                for item, text in zip(info_children, new_lines):
                    if self.tree.GetItemText(item) != text:
                        self.tree.SetItemText(item, text)
            else:
                # Structure changed: rebuild fully (keeps status cache).
                self._update_device_item(device_item, {'device': device}, skip_status_update=True)
        except Exception as e:
            log.debug(f"Ignored error in _live_update_hub_children: {e}")

    def _get_updated_info_text(self, current_text, device, child_data):
        """
        Determines the updated text for an info line.

        Args:
            current_text: current text of the tree item
            device: MerossDevice object
            child_data: data of the tree item

        Returns:
            updated text, or None if unchanged
        """
        # Status line
        # Translators: Beginning of the "Status:" line in the device tree. The
        # line is found again by this text when its value is refreshed, so it
        # has to be translated exactly like the line itself.
        if current_text.startswith(_("Status:")):
            # Hubs and sensors do NOT have an on/off status: a hub shows
            # "Status: Online/Offline" and a water sensor "Status: Kein Wasser".
            # The generic is_on logic below would wrongly turn those into
            # "Status: Aus". Those lines are refreshed by their own paths
            # (hub: _live_update_hub_children; sensors: rebuild on expand).
            if getattr(device, 'is_hub', False) or getattr(device, 'is_sensor', False):
                return None
            # An offline device has no on/off either. "Status: offline"
            # begins like every status line, so this refresh used to turn it
            # into "Status: Off" a few seconds after the node was opened -
            # the same texts as _build_meross_device_children writes.
            offline = bool(getattr(device, 'is_offline', False))
            if hasattr(device, 'is_multi_channel') and device.is_multi_channel:
                channels = device.get_channels() if hasattr(device, 'get_channels') else []
                if channels:
                    def _ch_label(ch):
                        return getattr(ch, 'outlet_label', None) or ch.name
                    if offline:
                        channel_stati = [f"{_ch_label(ch)}: {_('offline')}" for ch in channels]
                    else:
                        channel_stati = [f"{_ch_label(ch)}: {_('on') if ch.is_on else _('off')}" for ch in channels]
                    return _("Status: {status}").format(status=", ".join(channel_stati))
            elif offline:
                return _("Status: offline")
            else:
                is_on = device.is_on if hasattr(device, 'is_on') else False
                # Translators: Line in the device tree: whether the device is
                # switched on. It has to keep the beginning it is found by.
                return _("Status: {status}").format(status=_("on") if is_on else _("off"))
        
        # Power line
        # Translators: Beginning of the "Power:" line in the device tree. The
        # line is found again by this text when its value is refreshed, so it
        # has to be translated exactly like the line itself.
        if current_text.startswith(_("Power:")):
            if hasattr(device, 'get_power'):
                power = device.get_power()
                if power is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Power:" in
                    # the help have to be translated the same way.
                    return _("Power: {value} W").format(value=fmt_number(power))

        # Consumption lines (today / last 7 days) - replace the placeholder
        # or refresh values once the background fetch filled the cache.
        # Translators: Beginning of the "Consumption today:" line in the device
        # tree. The line is found again by this text when its value is
        # refreshed, so it has to be translated exactly like the line itself.
        if (current_text.startswith(_("Consumption today:"))
                # Translators: Beginning of the consumption line in the device
                # tree. F1 finds its help by this text, so it has to read the
                # same in both places.
                or current_text.startswith(_("Consumption last 7 days:"))):
            api = getattr(self.plugin, 'api', None)
            if api and hasattr(api, 'peek_daily_consumption'):
                data = api.peek_daily_consumption(device.uuid)
                if data:
                    kwh_today, kwh_week = api.summarize_daily_consumption(data)
                    if current_text.startswith(_("Consumption today:")):
                        return _("Consumption today: {kwh} kWh").format(
                            kwh=fmt_decimal(kwh_today, 2))
                    return _("Consumption last 7 days: {kwh} kWh").format(
                        kwh=fmt_decimal(kwh_week, 2))
            return None
        
        # Temperature line
        # Translators: Beginning of the "Temperature:" line in the device tree.
        # The line is found again by this text when its value is refreshed, so
        # it has to be translated exactly like the line itself.
        if current_text.startswith(_("Temperature:")):
            if hasattr(device, 'get_temperature'):
                temp = device.get_temperature()
                if temp is not None:
                    return _("Temperature: {temp}°C").format(temp=fmt_decimal(temp, 1))
        
        # Humidity line
        # Translators: Beginning of the "Humidity:" line in the device tree.
        # The line is found again by this text when its value is refreshed, so
        # it has to be translated exactly like the line itself.
        if current_text.startswith(_("Humidity:")):
            if hasattr(device, 'get_humidity'):
                humidity = device.get_humidity()
                if humidity is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Humidity:"
                    # in the help have to be translated the same way.
                    return _("Humidity: {humidity}%").format(humidity=fmt_number(humidity))
        
        # Brightness line (as info, not as an action)
        # Translators: Beginning of the "Brightness:" line in the device tree.
        # The line is found again by this text when its value is refreshed, so
        # it has to be translated exactly like the line itself.
        if current_text.startswith(_("Brightness:")) and "Enter" not in current_text:
            if hasattr(device, 'get_luminance'):
                luminance = device.get_luminance()
                if luminance is not None:
                    # Translators: Line in the device tree: the brightness of a
                    # lamp. It has to keep the beginning it is found by.
                    return _("Brightness: {value}%").format(value=luminance)
        
        # Color temperature line
        # Translators: Beginning of the "Color temperature:" line in the device
        # tree. The line is found again by this text when its value is
        # refreshed, so it has to be translated exactly like the line itself.
        if current_text.startswith(_("Color temperature:")):
            if hasattr(device, 'get_color_temperature'):
                temp = device.get_color_temperature()
                if temp is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Color
                    # temperature:" in the help have to be translated the same
                    # way.
                    return _("Color temperature: {value}K").format(value=temp)
        
        # RGB color line
        # Translators: Beginning of the "Color:" line in the device tree. The
        # line is found again by this text when its value is refreshed, so it
        # has to be translated exactly like the line itself.
        if current_text.startswith(_("Color:")) or current_text.startswith("RGB:"):
            if hasattr(device, 'get_rgb'):
                rgb = device.get_rgb()
                if rgb:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Color:" in
                    # the help have to be translated the same way.
                    return _("Color: R={r}, G={g}, B={b}").format(r=rgb[0], g=rgb[1], b=rgb[2])
        
        # Netatmo: heating status (boiler)
        # Translators: Beginning of the "Heating:" line in the device tree. The
        # line is found again by this text when its value is refreshed, so it
        # has to be translated exactly like the line itself.
        if current_text.startswith(_("Heating:")):
            boiler = device.get_boiler_status() if hasattr(device, 'get_boiler_status') else None
            if boiler is not None:
                return _("Heating: active") if boiler else _("Heating: off")

        # Netatmo relay: Wi-Fi and radio signal. Cozytouch and Petlibro have
        # a "Wi-Fi signal:" line in dBm too, refreshed by their own paths.
        if getattr(device, 'is_netatmo', False):
            from .netatmo_api import signal_level_text
            # Translators: Beginning of the "Wi-Fi signal:" line in the device
            # tree. The line is found again by this text when its value is
            # refreshed, so it has to be translated exactly like the line
            # itself.
            if current_text.startswith(_("Wi-Fi signal:")):
                level = device.get_wifi_level()
                if level is not None:
                    return _("Wi-Fi signal: {level}").format(
                        level=signal_level_text(level))
            # Translators: Beginning of the "Radio signal:" line in the device
            # tree. The line is found again by this text when its value is
            # refreshed, so it has to be translated exactly like the line
            # itself.
            if current_text.startswith(_("Radio signal:")):
                level = device.get_rf_level()
                if level is not None:
                    return _("Radio signal: {level}").format(
                        level=signal_level_text(level))

        # Netatmo: pre-heating (anticipation)
        # Translators: Beginning of the "Pre-heating:" line in the device tree.
        # The line is found again by this text when its value is refreshed, so
        # it has to be translated exactly like the line itself.
        if current_text.startswith(_("Pre-heating:")):
            anticipating = device.is_anticipating() if hasattr(device, 'is_anticipating') else None
            if anticipating:
                return _("Pre-heating: active")
            return None  # remove the item when no longer active
        
        # Netatmo: open window
        # Translators: Beginning of the "Open window:" line in the device tree.
        # The line is found again by this text when its value is refreshed, so
        # it has to be translated exactly like the line itself.
        if current_text.startswith(_("Open window:")):
            open_window = device.is_open_window() if hasattr(device, 'is_open_window') else None
            if open_window:
                return _("Open window: detected (heating paused)")
            return None  # remove the item when no longer active
        
        # Netatmo: next schedule change
        # Translators: Beginning of the "Next schedule change:" line in the
        # device tree. The line is found again by this text when its value is
        # refreshed, so it has to be translated exactly like the line itself.
        if current_text.startswith(_("Next schedule change:")):
            next_change = device.get_next_schedule_change() if hasattr(device, 'get_next_schedule_change') else None
            if next_change and next_change.get('time'):
                try:
                    change_time_str = time.strftime("%H:%M", time.localtime(next_change['time']))
                    nc_zone = next_change.get('zone_name', '')
                    nc_temp = next_change.get('temp')
                    if nc_temp is not None:
                        # Translators: Line in the device tree. F1 finds its
                        # help by the beginning of this text, so it and the
                        # "Next schedule change:" in the help have to be
                        # translated the same way.
                        return _("Next schedule change: {zone} ({temp}°C) "
                                 "at {time}").format(zone=nc_zone, temp=fmt_decimal(nc_temp, 1), time=change_time_str)
                    else:
                        return _("Next schedule change: {zone} at {time}").format(zone=nc_zone, time=change_time_str)
                except Exception as e:
                    log.debug(f"Ignored error in _get_updated_info_text: {e}")
            return None
        
        # Netatmo: battery
        # Translators: Beginning of the "Battery:" line in the device tree. The
        # line is found again by this text when its value is refreshed, so it
        # has to be translated exactly like the line itself.
        if current_text.startswith(_("Battery:")):
            battery = device.get_battery_percent() if hasattr(device, 'get_battery_percent') else None
            if battery is not None:
                return _("Battery: {value}%").format(value=battery)
        
        return None
    
    def _update_channel_tree_item_data(self, channel_item, channel):
        """
        Updates the data of a channel entry.

        Args:
            channel_item: TreeItemId of the channel
            channel: MerossChannel object
        """
        child, cookie = self.tree.GetFirstChild(channel_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            current_text = self.tree.GetItemText(child)
            
            if child_data and child_data.get('type') == 'info':
                if current_text.startswith(_("Status:")):
                    is_on = channel.is_on if hasattr(channel, 'is_on') else False
                    # Offline first, as in _build_meross_device_children.
                    if getattr(channel, 'is_offline', False):
                        status = _("offline")
                    else:
                        status = _("on") if is_on else _("off")
                    new_text = _("Status: {status}").format(status=status)
                    if new_text != current_text:
                        self.tree.SetItemText(child, new_text)
            
            if child_data and child_data.get('type') == 'action' and child_data.get('action') == 'toggle':
                is_on = channel.is_on if hasattr(channel, 'is_on') else False
                new_label = self._toggle_row_text(is_on)
                if new_label != current_text:
                    self.tree.SetItemText(child, new_label)
            
            child, cookie = self.tree.GetNextChild(channel_item, cookie)

    def update_device_status_live(self, device_uuid, new_state, channel_name=None):
        """
        Updates the status of a device in the tree view LIVE (on external changes).

        This method is called when a device is switched via Alexa, the Meross
        app or other external sources. It updates the status directly in the
        open dialog so NVDA notices the change immediately.

        Args:
            device_uuid: UUID of the changed device
            new_state: True = switched on, False = switched off
            channel_name: optional - name of the channel for multi-channel devices
        """
        # Safety check: dialog still active?
        if self._is_destroyed:
            return
            
        try:
            # Find the device in the tree and update the status text
            root = self.tree.GetRootItem()
            if not root.IsOk():
                return
            
            # Walk platform nodes > categories > devices (3-level hierarchy)
            platform, p_cookie = self.tree.GetFirstChild(root)
            while platform.IsOk():
                category, c_cookie = self.tree.GetFirstChild(platform)
                while category.IsOk():
                    device_item, d_cookie = self.tree.GetFirstChild(category)
                    while device_item.IsOk():
                        data = self.tree.GetItemData(device_item)
                        if data and data.get('type') == 'device':
                            device = data.get('device')
                            if device and device.uuid == device_uuid:
                                # Device found! For multi-channel: also update
                                # the channel status in the main device
                                if hasattr(device, 'is_multi_channel') and device.is_multi_channel:
                                    self._update_multi_channel_status(device_item, device, channel_name, new_state)
                                else:
                                    # Normal device: update the status child
                                    # node
                                    self._update_status_child(device_item, new_state)
                                log.debug(f"Live update: {device.name} -> {'on' if new_state else 'off'}")
                                return
                        device_item, d_cookie = self.tree.GetNextChild(category, d_cookie)
                    category, c_cookie = self.tree.GetNextChild(platform, c_cookie)
                platform, p_cookie = self.tree.GetNextChild(root, p_cookie)
                
        except Exception as e:
            log.debug(f"Live update failed: {e}")
    
    def _update_multi_channel_status(self, device_item, device, channel_name, new_state):
        """
        Updates the status of a multi-channel device and its channels.

        Args:
            device_item: TreeItemId of the main device
            device: MerossDevice object
            channel_name: name of the changed channel (if known)
            new_state: True = on, False = off
        """
        # Update the status text in the main device
        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            
            # Update the status line on the main device
            if child_data and child_data.get('type') == 'info':
                current_text = self.tree.GetItemText(child)
                if current_text.startswith(_("Status:")):
                    # Fetch the current status of all channels
                    channels = device.get_channels() if hasattr(device, 'get_channels') else []
                    if channels:
                        # The short outlet label, as the line is built.
                        channel_stati = [
                            f"{getattr(ch, 'outlet_label', None) or ch.name}: "
                            f"{_('on') if ch.is_on else _('off')}"
                            for ch in channels]
                        new_status = _("Status: {status}").format(status=", ".join(channel_stati))
                        self.tree.SetItemText(child, new_status)
            
            # Update the channel sub-entry
            if child_data and child_data.get('type') == 'device':
                ch = child_data.get('channel')
                if ch and channel_name and ch.name == channel_name:
                    # Channel found - update its sub-entries
                    self._update_channel_children(child, ch, new_state)
            
            child, cookie = self.tree.GetNextChild(device_item, cookie)
        self._refresh_meross_label(device_item)
    
    def _update_channel_children(self, channel_item, channel, new_state):
        """
        Updates the child nodes of a channel entry.

        Args:
            channel_item: TreeItemId of the channel
            channel: MerossChannel object
            new_state: True = on, False = off
        """
        child, cookie = self.tree.GetFirstChild(channel_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            current_text = self.tree.GetItemText(child)
            
            # Update the status entry
            if child_data and child_data.get('type') == 'info' and current_text.startswith(_("Status:")):
                new_text = _("Status: {status}").format(status=_("on") if new_state else _("off"))
                self.tree.SetItemText(child, new_text)
            
            # Update the toggle action
            if child_data and child_data.get('type') == 'action' and child_data.get('action') == 'toggle':
                label = self._toggle_row_text(new_state)
                self.tree.SetItemText(child, label)
            
            child, cookie = self.tree.GetNextChild(channel_item, cookie)
    
    def _update_status_child(self, device_item, new_state):
        """
        Updates the on/off of a device entry in the tree view.

        A switchable device has no status info line any more - its
        "Status: on - press Enter to toggle" row is the toggle action (see
        _build_meross_device_children) - so the state is written to the
        device and the toggle row in any case, and to a read-only status
        line only where there is one.

        Args:
            device_item: TreeItemId of the device
            new_state: True = on, False = off
        """
        device_data = self.tree.GetItemData(device_item)
        if device_data and device_data.get('device'):
            device_data['device']._is_on = new_state
        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            if child_data and child_data.get('type') == 'info':
                current_text = self.tree.GetItemText(child)
                if current_text.startswith(_("Status:")):
                    new_text = _("Status: {status}").format(status=_("on") if new_state else _("off"))
                    self.tree.SetItemText(child, new_text)
                    break
            child, cookie = self.tree.GetNextChild(device_item, cookie)
        self._update_toggle_action_text(device_item, new_state)
        self._refresh_meross_label(device_item)

    @staticmethod
    def _toggle_row_text(is_on):
        """The on/off row of a Meross device or outlet and of a VeSync
        purifier or fan: state and switch in one, like Boost, light and away
        mode."""
        if is_on:
            # Translators: Combined info+action label in the device tree: the
            # device or outlet is on, Enter switches it. F1 finds its help by
            # the beginning "Status:".
            return _("Status: on - press Enter to toggle")
        # Translators: As above, for a device or outlet that is off.
        return _("Status: off - press Enter to toggle")

    def _update_toggle_action_text(self, device_item, new_state):
        """Updates the label of the toggle entry"""
        child, cookie = self.tree.GetFirstChild(device_item)
        while child.IsOk():
            child_data = self.tree.GetItemData(child)
            if child_data and child_data.get('type') == 'action' and child_data.get('action') == 'toggle':
                channel = child_data.get('channel')
                label = self._toggle_row_text(new_state)
                self.tree.SetItemText(child, label)
                if channel:
                    channel._is_on = new_state
                return
            child, cookie = self.tree.GetNextChild(device_item, cookie)
    
    @staticmethod
    def _format_network_error(error_msg):
        """Converts technical error messages into user-friendly texts"""
        msg_lower = error_msg.lower()
        
        # DNS resolution / network outage
        if any(s in msg_lower for s in [
            'failed to resolve', 'getaddrinfo failed', 'name resolution',
            'nodename nor servname', 'dns',
        ]):
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("No internet connection - DNS resolution failed")
        
        # Connection refused / unreachable
        if any(s in msg_lower for s in [
            'connection refused', 'winerror 10061',
            'no route to host', 'nicht erreichbar', 'winerror 10065',
            'network is unreachable', 'winerror 10051',
        ]):
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("No internet connection - server unreachable")
        
        # Connection aborted / reset
        if any(s in msg_lower for s in [
            'connection reset', 'connection aborted', 'broken pipe',
            'winerror 10054', 'winerror 10053',
        ]):
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("Connection interrupted")
        
        # Max retries / general connection problems
        if 'max retries exceeded' in msg_lower:
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("No internet connection - server not responding")
        
        # Timeout
        if 'timeout' in msg_lower or 'zeitüberschreitung' in msg_lower:
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("Timeout - please try again")
        
        # Event loop / internal errors
        if 'event loop' in msg_lower:
            # Translators: Network error in plain words, spoken and shown in
            # the status line.
            return _("Internal connection error - please try again")
        
        # Not logged in
        if 'nicht angemeldet' in msg_lower or 'not logged' in msg_lower:
            # Translators: Network error in plain words, shown when no platform
            # is signed in.
            return _("Not logged in - please check settings")
        
        # Fallback: shorten the original message
        # Translators: Short error line in the status bar of the device menu.
        return _("Error: {msg}").format(msg=error_msg[:50])
    
    def _show_error_state(self, error_msg):
        """Shows the error state in the tree"""
        # Stop the loading beep on error
        self._stop_loading_beep()
        self.tree.DeleteAllItems()
        root = self.tree.AddRoot(_("Devices"))
        
        # Phrase network errors in a user-friendly way
        user_msg = self._format_network_error(error_msg)
        
        error_item = self.tree.AppendItem(root, user_msg)
        self.tree.SetItemData(error_item, {'type': 'error'})
        # Translators: Hint in the device tree how the user can retry after an
        # error.
        retry_item = self.tree.AppendItem(root, _("Press F5 to retry"))
        self.tree.SetItemData(retry_item, {'type': 'info'})
        # With TR_HIDE_ROOT children become visible automatically
        self._set_status_text(user_msg[:40])
        _beep(BEEP_ERROR)
        ui.message(user_msg)
    
    def _populate_tree(self, devices):
        """Fills the tree with devices (fast, without API calls)"""
        # Stop the loading beep - loading finished!
        self._stop_loading_beep()
        self._load_devices_internal(devices)
        self._focus_first_tree_item()
        
        # IMPROVEMENT 6: update the dialog title with the device count
        self._update_dialog_title()
        
        online = sum(1 for d in devices if not (hasattr(d, 'is_offline') and d.is_offline))
        # Translators: Message after loading the device list.
        ui.message(_("{count} devices loaded, {online} online").format(count=len(devices), online=online))

        # Set the filter warning banner at the very top (without immediate
        # speech - it would run before the dialog is shown and be swallowed by
        # the focus event). On the very first fill the announcement happens
        # delayed, once the dialog is open and the focus announcement has
        # faded.
        self._update_filter_warning_banner(speak=False)
        if self._last_filter_warning_text and not self._filter_warning_announced:
            try:
                wx.CallLater(800, self._announce_filter_warning_on_open)
            except Exception as e:
                log.debug(f"Ignored error in _populate_tree: {e}")

        # Load the favorites tree delayed (does not block the display).
        # Recording readings no longer hangs off here: it used to run on
        # every rebuild of the list, and the 15-minute lock lived on the
        # dialog instance, which is new on every opening. Opening the menu
        # five times gave five identical snapshots per device. Recording now
        # happens in the background scheduler (_log_sensor_measurements),
        # filtered to real changes - only that makes it a history rather
        # than a log of menu openings.
        wx.CallAfter(self._refresh_favorites_tree)

    def _announce_device_action(self, device_name, new_state, is_first_mention=False):
        """
        Optimized speech output for device actions - ALWAYS with a colon

        Args:
            device_name: name of the device
            new_state: True = on, False = off
            is_first_mention: no longer used (kept for compatibility)
        """
        # Phonetic replacements
        device_name = device_name.replace("WLAN", "W-LAN")
        
        # ALWAYS a uniform announcement with a colon
        # Translators: Announcement of an external switch state change.
        ui.message(_("{name}: {status}").format(
            name=device_name, status=_("on") if new_state else _("off")))
    
    def _announce_status_bar(self):
        """Announces the current status of the status line (Ctrl+T)

        In addition to the absolute time, the RELATIVE age of the last
        refresh is announced ("X seconds ago"). The absolute time alone makes
        the refresh rate hard to hear - with the relative value the user can
        directly verify that the open dialog refreshes at least every ~15 s.
        """
        # First update the status line with the current timestamp
        self._update_status_bar()
        # Then announce it - with the age of the refresh, which the field
        # itself leaves out (see _compose_status_text).
        status_text = self._get_status_text()
        if status_text:
            if self.plugin.devices:
                status_text = self._compose_status_text(with_age=True)
            ui.message(status_text)
            _beep(BEEP_OFF)  # short confirmation tone (600 Hz)
        else:
            # Translators: Announced when the status line is empty.
            ui.message(_("No status available"))

    def _update_filter_warning_banner(self, announce=False, speak=True):
        """Shows/hides the filter warning banner at the top of the dialog.

        Visible (and focusable) as soon as at least one VeSync purifier
        reaches the filter warning threshold set in the settings. The warning
        is announced when it newly appears or changes - or when
        ``announce=True``.

        Args:
            announce: forces the speech output (in addition to the change detection).
            speak: if False, the banner is only updated visually and the text
                remembered, but NOTHING is spoken. Used on the first fill
                because the announcement would otherwise run during dialog
                construction (before showing) and be swallowed by the focus
                event - the announcement then happens delayed via
                _announce_filter_warning_on_open().
        """
        if self._is_destroyed:
            return
        try:
            warnings = (self.plugin.get_vesync_filter_warnings()
                        if hasattr(self.plugin, 'get_vesync_filter_warnings') else [])
        except Exception as e:
            log.debug(f"Could not determine the filter warnings: {e}")
            return
        try:
            if warnings:
                # Translators: One purifier in the filter warning at the top of
                # the device menu: name and remaining filter life.
                parts = [_("{name} {pct}%").format(name=n, pct=p) for n, p in warnings]
                # Translators: Warning banner at the top of the dialog:
                # affected purifiers and remaining filter life. Prompt to
                # replace the filter.
                text = _("Replace filter: {list}").format(list=", ".join(parts))
                changed = (text != self._last_filter_warning_text)
                self.filter_warning_bar.SetValue(text)
                if not self.filter_warning_bar.IsShown():
                    self.filter_warning_bar.Show()
                    self.Layout()
                if speak and (announce or changed):
                    ui.message(text)
                    self._filter_warning_announced = True
                self._last_filter_warning_text = text
            else:
                if self.filter_warning_bar.IsShown():
                    self.filter_warning_bar.Hide()
                    self.Layout()
                self._last_filter_warning_text = None
        except RuntimeError:
            # The dialog was destroyed in the meantime
            pass

    def _announce_filter_warning_on_open(self):
        """Announces the filter warning delayed after the dialog opens.

        Called via wx.CallLater AFTER the dialog was shown and the focus
        announcement of the first tree element has faded. A ui.message issued
        directly while filling would otherwise be overwritten by the focus
        event of the TreeCtrl and would not be audible.
        """
        if self._is_destroyed or self._filter_warning_announced:
            return
        if self._last_filter_warning_text:
            try:
                ui.message(self._last_filter_warning_text)
                self._filter_warning_announced = True
            except Exception as e:
                log.debug(f"Ignored error in _announce_filter_warning_on_open: {e}")
    
    def _on_dialog_char(self, event):
        """Handles keyboard events at dialog level (ESC to close, Ctrl+T for status, Ctrl+Tab for tab switching)"""
        keycode = event.GetKeyCode()
        
        # ESC: close the dialog
        if keycode == wx.WXK_ESCAPE:
            self.Close()
            return

        # Alt+letter for the buttons below the notebook while the focus is
        # in the tree: Windows did not find them from there.
        if press_outer_mnemonic(event, self.notebook):
            return
        
        # Ctrl+Tab / Ctrl+Shift+Tab: switch tabs
        if keycode == wx.WXK_TAB and event.ControlDown():
            current = self.notebook.GetSelection()
            total = self.notebook.GetPageCount()
            if event.ShiftDown():
                new_page = (current - 1) % total
            else:
                new_page = (current + 1) % total
            self.notebook.SetSelection(new_page)
            page_name = self.notebook.GetPageText(new_page)
            # Set the focus to the tree in the new tab
            if new_page == 0:
                self.tree.SetFocus()
            elif new_page == 1:
                self.fav_tree.SetFocus()
            ui.message(page_name)
            return
        
        # Ctrl+P: platform status (also outside the tree)
        if event.ControlDown() and keycode == ord('P'):
            self._show_platform_status_dialog()
            return

        # The keys the buttons name work from anywhere in the dialog. They
        # used to work in the tree only, so the buttons carried an Alt letter
        # besides. Not with Alt: Ctrl+Alt is AltGr on a German keyboard.
        if (keycode == wx.WXK_F5 and not event.ControlDown()
                and not event.AltDown()):
            self._on_refresh(None)
            return
        if event.ControlDown() and not event.AltDown():
            if keycode == ord('F'):
                self._on_search()
                return
            if keycode == ord('H'):
                self._show_history_dialog()
                return
            settings_key = getattr(self, '_settings_key', None)
            if settings_key and keycode == ord(settings_key):
                self._on_settings(None)
                return

        # Ctrl+T: announce the status (also outside the tree)
        if event.ControlDown() and keycode == ord('T'):
            self._announce_status_bar()
            return

        # F1 outside the trees: every key of the dialog. The trees handle F1
        # themselves, with help for the selected entry.
        if (keycode == wx.WXK_F1 and not event.ControlDown()
                and not event.AltDown() and not event.ShiftDown()):
            self._show_key_help()
            return

        # Pass on other keys
        event.Skip()
    
    def _on_tree_char(self, event):
        """Handles keyboard events in the tree"""
        keycode = event.GetKeyCode()
        
        # ESC: close the dialog (also handled by _on_dialog_char)
        if keycode == wx.WXK_ESCAPE:
            self.Close()
            return
        
        # F5: refresh
        if keycode == wx.WXK_F5:
            self._on_refresh(None)
            return
        
        # Ctrl+F: search
        if event.ControlDown() and keycode == ord('F'):
            self._on_search()
            return
        
        # Ctrl+H: show the history
        if event.ControlDown() and keycode == ord('H'):
            self._show_history_dialog()
            return
        
        # Ctrl+P: platform status
        if event.ControlDown() and keycode == ord('P'):
            self._show_platform_status_dialog()
            return

        # Ctrl+B: add/remove the current device to/from the favorites
        if event.ControlDown() and keycode == ord('B'):
            self._toggle_favorite_for_selected()
            return
        
        # Ctrl+T: announce the status
        if event.ControlDown() and keycode == ord('T'):
            self._announce_status_bar()
            return
        
        # Number keys 1-9: jump to a category
        if ord('1') <= keycode <= ord('9'):
            category_index = keycode - ord('1')  # 0-based
            self._jump_to_category(category_index)
            return
        
        # IMPROVEMENT 3: Space for a quick toggle (like Enter)
        if keycode == wx.WXK_SPACE:
            item = self.tree.GetSelection()
            if item.IsOk():
                # Simulate an item activation
                evt = wx.TreeEvent(wx.wxEVT_TREE_ITEM_ACTIVATED, self.tree, item)
                self._on_item_activated(evt)
            return
        
        # IMPROVEMENT 4: quick letter navigation (a-z)
        if ord('A') <= keycode <= ord('Z') or ord('a') <= keycode <= ord('z'):
            if not event.ControlDown() and not event.AltDown():
                char = chr(keycode).lower()
                self._quick_navigate_by_letter(char)
                return
        
        # F1: context-sensitive help
        if keycode == wx.WXK_F1:
            self._show_context_help()
            return
        
        event.Skip()
    
    def _on_filter_changed(self, event):
        """The filter was changed"""
        selection = self.filter_choice.GetSelection()
        filter_map = {0: "all", 1: "online", 2: "offline", 3: "plugs", 4: "lights", 5: "sensors"}
        self.filter_mode = filter_map.get(selection, "all")
        
        self._after_view_choice()

    def _on_sort_changed(self, event):
        """The sort order was changed"""
        selection = self.sort_choice.GetSelection()
        sort_map = {0: "name", 1: "type", 2: "status"}
        self.sort_mode = sort_map.get(selection, "name")
        
        self._after_view_choice()

    def _after_view_choice(self):
        """Rebuilds the tree after a new filter or sort order.

        The focus STAYS in the selection field. It used to jump to the first
        tree entry: every arrow key in the field is a selection, so the
        options could not be listened to one after the other - from "All" to
        "Sensors only" took five trips back from the tree. Nothing is spoken
        here either: NVDA reads the new value of the field by itself, and
        "Filter: ..." on top said it a second time. The tone says the tree
        behind it has followed.
        """
        self._load_devices(force_refresh=False)
        # A selection the new view no longer holds is not restored; without
        # one, tabbing into the tree would land on nothing.
        try:
            if not self.tree.GetSelection().IsOk():
                root = self.tree.GetRootItem()
                if root.IsOk():
                    first_item = self.tree.GetFirstChild(root)[0]
                    if first_item.IsOk():
                        self.tree.SelectItem(first_item)
        except Exception as e:
            log.debug(f"Ignored error in _after_view_choice: {e}")
        tones.beep(600, 30)

    def _focus_first_tree_item(self):
        """Sets the focus to the first entry in the tree.

        SetFocus only when the tree does not already have it. A focus event
        makes NVDA read the entry a second time, on top of the selection -
        one of the reasons a single refresh was announced twice and three
        times.
        """
        root = self.tree.GetRootItem()
        if root.IsOk():
            first_item = self.tree.GetFirstChild(root)[0]
            if first_item.IsOk():
                self.tree.SelectItem(first_item)
                if not self.tree.HasFocus():
                    self.tree.SetFocus()

    def _tree_item_identity(self, item):
        """A name for a tree entry that survives a rebuild.

        Not the label: it carries the values ("Temperature: 21.5 C") and the
        counts ("Plugs (3)"), so it changes exactly when the identity has not.
        Devices are recognised by ``unique_id`` - not by ``uuid``, because
        every sensor of a Meross hub carries the hub's uuid - plus channel and
        action, which is what tells the outlets of one power strip apart.
        A row that carries a ``key`` is named by it instead of its action:
        without it every info row of a device had the same name, and the
        selection on "Wi-Fi signal" came back on the first info row.
        Structural nodes carry no data at all; for them the label up to the
        count is the only identity there is.
        """
        try:
            data = self.tree.GetItemData(item)
        except Exception:
            return None
        if isinstance(data, dict):
            device = data.get('device')
            if device is not None:
                key = (getattr(device, 'unique_id', None)
                       or getattr(device, 'uuid', ''))
                return '|'.join(('d', str(data.get('type', '')), str(key),
                                 str(data.get('channel', '')),
                                 str(data.get('key')
                                     or data.get('action') or '')))
        try:
            text = self.tree.GetItemText(item)
        except Exception:
            return None
        return 'n|' + text.rsplit('(', 1)[0].strip()

    def _capture_selection(self):
        """The path from the root down to the selected entry, as identities."""
        try:
            item = self.tree.GetSelection()
            root = self.tree.GetRootItem()
        except Exception:
            return []
        if not item or not item.IsOk():
            return []
        chain = []
        while item.IsOk() and item != root:
            chain.append(self._tree_item_identity(item))
            item = self.tree.GetItemParent(item)
        chain.reverse()
        return chain

    def _restore_selection(self, chain):
        """Selects the entry ``chain`` names again, as deeply as it still exists.

        A rebuild used to leave the selection on the first entry: whoever
        stood at the fifth device started over at the top after every refresh.
        The path is followed as far as it is still there, so a device whose
        children changed lands on the device itself rather than nowhere.
        """
        if not chain:
            return False
        node = self.tree.GetRootItem()
        if not node.IsOk():
            return False
        target = None
        for wanted in chain:
            if wanted is None:
                break
            child, cookie = self.tree.GetFirstChild(node)
            match = None
            while child.IsOk():
                if self._tree_item_identity(child) == wanted:
                    match = child
                    break
                child, cookie = self.tree.GetNextChild(node, cookie)
            if match is None:
                break
            target = match
            node = match
        if target is None:
            return False
        try:
            # After a rebuild the category the entry sits in is collapsed
            # again; _reveal_item opens it without losing the entry.
            target = self._reveal_item(target)
            if target is None:
                return False
            self.tree.EnsureVisible(target)
            self.tree.SelectItem(target)
        except Exception as e:
            log.debug(f"Restoring the selection failed: {e}")
            return False
        return True

    def _reveal_item(self, item):
        """Expands the entries above ``item``; returns it, or what replaced it.

        Expanding a Meross device rebuilds its rows (_on_item_expanding), the
        outlets of a power strip included. EnsureVisible on an entry under a
        collapsed device therefore deleted the very entry it was asked to
        show, and the SelectItem after it pointed at nothing: the search
        found an outlet and left the focus where it was, without a word
        (live test of 2026-12-18). So the parents are expanded one at a time
        from the top, and below each the entry is looked up again by its
        identity. Returns the deepest entry of the path that is still there,
        or None.
        """
        root = self.tree.GetRootItem()
        chain = []
        node = item
        while node.IsOk() and node != root:
            chain.append(self._tree_item_identity(node))
            node = self.tree.GetItemParent(node)
        chain.reverse()
        node, found = root, None
        for wanted in chain:
            if node != root and not self.tree.IsExpanded(node):
                self.tree.Expand(node)
            match = None
            child, cookie = self.tree.GetFirstChild(node)
            while child.IsOk():
                if self._tree_item_identity(child) == wanted:
                    match = child
                    break
                child, cookie = self.tree.GetNextChild(node, cookie)
            if match is None:
                break
            node = found = match
        return found

    def _platform_node_label(self, platform, base):
        """Appends the state of a platform to its node in the device tree.

        An announcement is gone the moment it has been spoken. This line is
        where it can be looked up: it is passed on the way to every device of
        that platform, and says what is wrong and since when - nothing more,
        because it is read out every single time.
        """
        health = getattr(self.plugin, 'platform_health', None)
        if health is None:
            return base
        entry = health.get(platform)
        extra = [text for text in (platform_health.status_suffix(entry),
                                   platform_health.values_age_suffix(entry))
                 if text]
        if not extra:
            return base
        return base + " - " + " - ".join(extra)

    def _tree_signature(self, devices):
        """What the STRUCTURE of the tree is made of - not the values in it.

        Everything a rebuild would arrange differently: which devices exist,
        their platform, their name and their offline state (it stands in the
        label and decides the filter), plus filter and sort order. The values
        are deliberately absent: they are written into the existing entries.
        """
        parts = [str(self.filter_mode), str(self.sort_mode)]
        # The state of a platform stands in its node, so a platform falling
        # over changes the labels and has to rebuild. It changes on a
        # transition only, not on every poll.
        health = getattr(self.plugin, 'platform_health', None)
        if health is not None:
            for name in ('meross', 'netatmo', 'vesync', 'cozytouch',
                         'petlibro'):
                parts.append(self._platform_node_label(name, ''))
        for d in devices or []:
            parts.append('|'.join((
                platform_of(d),
                str(getattr(d, 'unique_id', None) or getattr(d, 'uuid', '')),
                str(getattr(d, 'name', '')),
                '1' if getattr(d, 'is_offline', False) else '0',
            )))
        return tuple(parts)
    
    def _on_search(self):
        """Opens the search dialog.

        The hit is selected from the OK button, while the dialog is still
        open. Closing it then hands the focus back to the tree on the hit
        itself, and the screen reader reads that one row. Searching after
        the dialog had closed made it read the row the search started from
        first, then "Found: ...".

        The text keeps the case it was typed in: it comes back as the
        default of the next search, and "kitchen" in place of the "Kitchen"
        just typed reads like a different word on a braille display.
        """
        # Translators: Prompt and title of the device search dialog.
        dlg = wx.TextEntryDialog(self, _("Enter device name:"), _("Find "
                                                                    "device"), self.search_text)
        result = {}

        def on_ok(event):
            # GetValue() answers what the dialog's own OK handler copies out
            # of the field, and that handler runs after this one: without
            # the transfer the first search saw an empty text and reported
            # "Search cancelled".
            dlg.TransferDataFromWindow()
            text = dlg.GetValue().strip()
            result['text'] = text
            if text:
                result['hit'] = self._select_search_hit(text)
            event.Skip()

        dlg.Bind(wx.EVT_BUTTON, on_ok, id=wx.ID_OK)
        confirmed = dlg.ShowModal() == wx.ID_OK
        dlg.Destroy()
        if not confirmed:
            return
        self.search_text = result.get('text', '')
        if not self.search_text:
            # Translators: Message when the search is cancelled.
            ui.message(_("Search cancelled"))
            return
        if result.get('hit'):
            try:
                self.tree.SetFocus()
            except Exception as e:
                log.debug(f"Ignored error in _on_search: {e}")
            return
        # After the focus has come back, or its announcement cuts this off.
        wx.CallLater(300, self._say_not_found, self.search_text)

    def _say_not_found(self, search_text):
        if self._is_destroyed:
            return
        tones.beep(200, 100)  # error tone
        # Translators: Message when the search found no match.
        ui.message(_("'{text}' not found").format(text=search_text))
    
    def _searchable_items(self):
        """Every entry the search looks at, in tree order.

        Platforms, categories, devices and the outlets of a power strip - the
        entries that name something. The info and action lines below a
        device are left out: "Temperature" would otherwise match every
        sensor's value line before it reached a single device name.

        The devices sit on the third level (platform > category > device).
        The search used to look at the first two only, so it found
        "Plugs (3)" but never a device.
        """
        items = []

        def collect(parent):
            child, cookie = self.tree.GetFirstChild(parent)
            while child.IsOk():
                data = self.tree.GetItemData(child)
                kind = data.get('type') if isinstance(data, dict) else None
                if kind in (None, 'device'):
                    items.append(child)
                    collect(child)
                child, cookie = self.tree.GetNextChild(parent, cookie)

        root = self.tree.GetRootItem()
        if root.IsOk():
            collect(root)
        return items

    def _search_name(self, entry):
        """What the search compares an entry with.

        For a device its name and model, not the row: the row of a Meross
        device ends in its state now, and searching for "on" would have
        found every device that is switched on.
        """
        data = self.tree.GetItemData(entry)
        if isinstance(data, dict) and data.get('type') == 'device':
            owner = data.get('channel') or data.get('device')
            name = getattr(owner, 'name', None)
            if name:
                # The model as the row shows it, so "mss310" still finds
                # every plug of that model.
                try:
                    model = (owner.get_type_display()
                             if hasattr(owner, 'get_type_display')
                             else getattr(owner, 'type', ''))
                except Exception:
                    model = getattr(owner, 'type', '')
                return f"{name} {model or ''}".casefold()
        return self.tree.GetItemText(entry).casefold()

    def _select_search_hit(self, search_text):
        """Selects the next entry whose name contains ``search_text``.

        Devices come first: "Temperature" used to land on the category of
        the temperature sensors before it reached a single device. Searching
        for the same text again moves on to the next match - through the
        devices, then the platforms and categories - and wraps around.

        The devices tab comes to the front. Searched from the favorites tab,
        the focus used to go into the tree of the hidden tab while the
        favorites stayed on screen.
        """
        wanted = (search_text or "").casefold()
        items = self._searchable_items()

        def is_device(entry):
            data = self.tree.GetItemData(entry)
            return isinstance(data, dict) and data.get('type') == 'device'

        hits = [entry for entry in items if wanted
                and wanted in self._search_name(entry)]
        devices = [entry for entry in hits if is_device(entry)]
        ordered = devices + [entry for entry in hits if not is_device(entry)]
        item = None
        if ordered:
            current = self.tree.GetSelection()
            if current.IsOk() and current in ordered:
                item = ordered[(ordered.index(current) + 1) % len(ordered)]
            else:
                # From anywhere else: the next device after the selection,
                # in tree order.
                position = (items.index(current)
                            if current.IsOk() and current in items else -1)
                group = devices or ordered
                after = [entry for entry in group
                         if items.index(entry) > position]
                item = (after or group)[0]
        if item is None:
            return False
        notebook = getattr(self, 'notebook', None)
        if notebook is not None and notebook.GetSelection() != 0:
            notebook.SetSelection(0)
        # Opens the platform, the category and, for an outlet, the power
        # strip the entry sits in. No focus here: the search dialog still has
        # it, and the caller gives it to the tree once the dialog has closed.
        item = self._reveal_item(item)
        if item is None:
            return False
        self.tree.EnsureVisible(item)
        self.tree.SelectItem(item)
        return True
    
    def _jump_to_category(self, index):
        """Jumps to the category with the given index (0-based)"""
        root = self.tree.GetRootItem()
        item = self.tree.GetFirstChild(root)[0]
        
        current_index = 0
        while item.IsOk():
            if current_index == index:
                self.tree.SelectItem(item)
                self.tree.EnsureVisible(item)
                self.tree.Expand(item)
                # Translators: Announcement when jumping to a category via a
                # number key.
                ui.message(_("Category {number}: {name}").format(
                    number=index + 1, name=self.tree.GetItemText(item)))
                return
            current_index += 1
            item = self.tree.GetNextSibling(item)
        
        tones.beep(200, 100)  # error tone
        # Translators: Message when the chosen category number does not exist.
        ui.message(_("Category {number} does not exist").format(number=index + 1))
    
    def _quick_navigate_by_letter(self, char):
        """
        IMPROVEMENT 4: quick letter navigation in the tree
        Jumps to the next element that starts with the letter
        """
        root = self.tree.GetRootItem()
        if not root.IsOk():
            return
        
        # Determine the current selection
        current = self.tree.GetSelection()
        start_from_beginning = not current.IsOk()
        
        # Collect all visible items
        visible_items = []
        
        def collect_visible_items(parent):
            """Collects all visible items recursively"""
            item, cookie = self.tree.GetFirstChild(parent)
            while item.IsOk():
                visible_items.append(item)
                # If expanded, also add the children
                if self.tree.IsExpanded(item):
                    collect_visible_items(item)
                item, cookie = self.tree.GetNextChild(parent, cookie)
        
        collect_visible_items(root)
        
        if not visible_items:
            return
        
        # Find the start position
        start_idx = 0
        if not start_from_beginning and current.IsOk():
            try:
                start_idx = visible_items.index(current) + 1
            except ValueError:
                start_idx = 0
        
        # Search from the start position (with wraparound)
        for i in range(len(visible_items)):
            idx = (start_idx + i) % len(visible_items)
            item = visible_items[idx]
            text = self.tree.GetItemText(item).lower()
            
            # Check whether the text starts with the letter (ignore
            # emojis/symbols at the beginning). Remove leading special
            # characters
            clean_text = text.strip()
            
            if clean_text.startswith(char):
                self.tree.SelectItem(item)
                self.tree.EnsureVisible(item)
                # Short announcement of the found element
                tones.beep(600, 20)
                return
        
        # Not found
        tones.beep(200, 50)
    
    def _update_dialog_title(self):
        """
        IMPROVEMENT 6: updates the dialog title with the device count
        """
        if not self.plugin.devices:
            self.SetTitle(_("Smart home devices"))
            return
        
        total = len(self.plugin.devices)
        online = sum(1 for d in self.plugin.devices if not (hasattr(d, 'is_offline') and d.is_offline))
        
        # Translators: Window title with online counter.
        self.SetTitle(_("Smart home devices ({online}/{total} online)").format(online=online, total=total))
    
    def _last_refresh(self):
        """When the device data was last refreshed (dialog or plugin cache)."""
        update_time = self.last_update_time
        if not update_time and hasattr(self.plugin, '_last_refresh_time') and self.plugin._last_refresh_time > 0:
            update_time = self.plugin._last_refresh_time
        return update_time

    def _compose_status_text(self, with_age=False):
        """The status line: counts, last refresh, platforms in trouble.

        The parts are joined with "; " - a reader says that as a pause,
        while the "|" it used before was read out as a character.
        ``with_age`` adds how long ago the refresh was, for Ctrl+T: appended
        as " - last updated 8 seconds ago" it said "updated" twice.
        """
        online = sum(1 for d in self.plugin.devices if not (hasattr(d, 'is_offline') and d.is_offline))
        offline = len(self.plugin.devices) - online
        update_time = self._last_refresh()

        if update_time:
            # Absolute time (HH:MM:SS) in the permanently visible field. With
            # the dialog open, the polling scheduler regularly calls
            # refresh_all_device_data_live and sets last_update_time to "now";
            # a relative display running permanently in the field would
            # therefore be constantly outdated. The relative "X sec ago" is
            # available on demand in the Ctrl+T announcement instead
            # (_announce_status_bar).
            clock = time.strftime("%H:%M:%S", time.localtime(update_time))
            age = max(0, int(time.time() - update_time))
            if not with_age:
                # Translators: Part of the status line: time of the last
                # refresh in HH:MM:SS format.
                when = _("updated {time}").format(time=clock)
            elif age == 1:
                # Translators: Part of the Ctrl+T announcement: time of the
                # last refresh, one second ago.
                when = _("updated {time}, 1 second ago").format(time=clock)
            else:
                # Translators: Part of the Ctrl+T announcement: time of the
                # last refresh and how many seconds ago that was.
                when = _("updated {time}, {sec} seconds ago").format(
                    time=clock, sec=age)
        else:
            # Translators: Status line hint while no refresh has happened yet.
            when = _("not yet updated")

        # Translators: Part of the status line: how many devices answer.
        parts = [_("{online} online, {offline} offline").format(
            online=online, offline=offline), when]

        # Which platform the numbers really come from. Without it a line
        # saying "12 online, updated 11:47" reads exactly the same whether
        # every cloud answered or one of them has been silent since eleven.
        summary = platform_health.summary_text(
            getattr(self.plugin, 'platform_health', None),
            [name for name in ('meross', 'netatmo', 'vesync', 'cozytouch',
                               'petlibro')
             if getattr(self.plugin, f"use_{name}", False)],
            PLATFORM_LABELS)
        if summary:
            parts.append(summary)
        return "; ".join(parts)

    def _update_status_bar(self, announce=False):
        """
        Updates the status line

        Args:
            announce: if True, the status is announced via ui.message (live region)
        """
        if not self.plugin.devices:
            # Translators: Status line text when no devices have been loaded
            # yet.
            status_text = _("No devices loaded")
            self._set_status_text(status_text)
            if announce:
                ui.message(status_text)
            return

        online = sum(1 for d in self.plugin.devices if not (hasattr(d, 'is_offline') and d.is_offline))
        offline = len(self.plugin.devices) - online
        status_text = self._compose_status_text()
        self._set_status_text(status_text)

        # IMPROVEMENT 2: live region - automatic announcement on important
        # changes
        if announce:
            # Translators: Short live announcement of the device online status.
            ui.message(_("{online} devices online, {offline} offline").format(
                online=online, offline=offline,
            ))
        
        # If the status line is focused, announce the current value
        if self.status_bar.HasFocus():
            # Send a VALUE_CHANGE event so NVDA notices the change
            wx.CallAfter(lambda: eventHandler.queueEvent("valueChange", api.getFocusObject()))
        
        # IMPROVEMENT 6: update the dialog title
        self._update_dialog_title()
    
    
    
    def _meross_subdevice_online(self, subdev, hub_is_online):
        """Determines whether a hub subdevice (sensor) is online.

        meross_iot only maintains an online flag for subdevice types it has a
        dedicated class for (MS100, MS400/MS405, MTS100). Unmapped types
        such as the MS130 fall back to the base GenericSubDevice, whose
        online_status is never updated (and may even raise). For those the
        library value is meaningless, so we inherit the hub's status: a sensor
        paired to an online hub and delivering data is online.
        """
        online_val = None
        try:
            online = getattr(subdev, 'online_status', None)
            online_val = getattr(online, 'value', None)
        except Exception as e:
            log.debug(f"Ignored error while reading the online status: {e}")
            online_val = None
        if online_val == 1:      # OnlineStatus.ONLINE
            return True
        if online_val == 2:      # OnlineStatus.OFFLINE (from a tracking class)
            return False
        # 0 / -1 / None / error: library does not track this type -> use hub.
        return hub_is_online

    def _format_hub_subdevice_line(self, subdev, hub_is_online=True):
        """Builds a one-line description of a hub subdevice (sensor).

        Format: 'Name: Online, MS130, Batterie: 100%'. The online status,
        model type and battery level are each shown when available; missing
        parts fall back to a readable placeholder so the layout stays stable
        for screen reader users.
        """
        # Name
        # Translators: Stand-in name for a sensor on a Meross hub that reports
        # no name of its own.
        name = getattr(subdev, 'name', None) or _("Sensor")

        # Online status (inherits the hub status for untracked types like MS130)
        # Translators: State of a single sensor on a Meross hub.
        status_text = _("Online") if self._meross_subdevice_online(subdev, hub_is_online) else _("Offline")

        # Model type (e.g. MS130)
        type_str = getattr(subdev, 'type', None)
        type_text = type_str.upper() if type_str else _("unknown")

        # Battery (from the background-polled cache)
        battery = None
        try:
            battery = get_subdevice_battery(getattr(subdev, 'subdevice_id', None))
        except Exception as e:
            log.debug(f"Ignored error while reading the battery level: {e}")
        # Translators: Battery level of a hub sensor. {value} = percentage.
        # The placeholder is shown until the first background battery poll
        # has completed (battery is fetched separately and cached).
        battery_text = (_("Battery: {value}%").format(value=battery)
                        if battery is not None else _("Battery: checking"))

        # Translators: One line per hub sensor. {name} = sensor name,
        # {status} = Online/Offline, {type} = model (e.g. MS130),
        # {battery} = battery text.
        return _("{name}: {status}, {type}, {battery}").format(
            name=name, status=status_text, type=type_text, battery=battery_text)

    def _get_device_info(self, device):
        """Returns status info for a device"""
        # Netatmo devices
        # Translators: The following texts are status lines in the device tree.
        # The prefixes (e.g. "Temperatur:") must match the startswith checks of
        # the F1 context help, hence consistently via _().
        if getattr(device, 'is_netatmo', False):
            # Offline check first
            if hasattr(device, 'is_offline') and device.is_offline:
                info = [_("Status: offline")]
                battery = device.get_battery_percent() if hasattr(device, 'get_battery_percent') else None
                if battery is not None:
                    info.append(_("Battery: {percent}%").format(percent=battery))
                return info

            info = []
            temp = device.get_temperature()
            humidity = device.get_humidity()
            co2 = device.get_co2()
            noise = device.get_noise()
            pressure = device.get_pressure()
            rain = device.get_rain()
            wind = device.get_wind_strength()

            if temp is not None:
                info.append(_("Temperature: {temp}°C").format(temp=fmt_decimal(temp, 1)))
            if humidity is not None:
                info.append(_("Humidity: {humidity}%").format(humidity=fmt_number(humidity)))
            if co2 is not None:
                info.append(f"CO₂: {co2} ppm")
            if noise is not None:
                # Translators: Line in the device tree: the noise level
                # measured by the Netatmo indoor module.
                info.append(_("Noise level: {noise} dB").format(noise=noise))
            if pressure is not None:
                info.append(_("Air pressure: {pressure} mbar").format(pressure=fmt_decimal(pressure, 1)))
            if rain is not None:
                info.append(_("Rain: {rain} mm").format(rain=fmt_number(rain)))
            if wind is not None:
                info.append(_("Wind: {wind} km/h").format(wind=fmt_number(wind)))

            # Only for non-thermostats: setpoint/mode as pure info (thermostats
            # show these as interactive action items)
            if not getattr(device, 'is_thermostat', False):
                setpoint = device.get_setpoint_temp()
                if setpoint is not None:
                    info.append(_("Target temperature: {temp}°C").format(temp=fmt_decimal(setpoint, 1)))

            # NAPlug (relay): what it does and how it is connected - the
            # boiler it switches, Wi-Fi to the cloud, radio to the thermostat.
            # It has no target temperature of its own; the one it showed was
            # the room's (see get_devices in netatmo_api).
            if getattr(device, 'is_relay', False):
                from .netatmo_api import signal_level_text
                boiler = device.get_boiler_status() if hasattr(device, 'get_boiler_status') else None
                if boiler is not None:
                    info.append(_("Heating: {status}").format(
                        status=_("active") if boiler else _("off")))
                wifi = device.get_wifi_level()
                if wifi is not None:
                    # Translators: Line in the device tree: Wi-Fi signal of a
                    # Netatmo device. {level} = weak, medium, good or very
                    # good. F1 finds its help by the beginning of this text.
                    info.append(_("Wi-Fi signal: {level}").format(
                        level=signal_level_text(wifi)))
                radio = device.get_rf_level()
                if radio is not None:
                    # Translators: Line in the device tree: radio signal of a
                    # Netatmo device. {level} = weak, medium, good or very
                    # good. F1 finds its help by the beginning of this text.
                    info.append(_("Radio signal: {level}").format(
                        level=signal_level_text(radio)))
                firmware = device.get_firmware()
                if firmware is not None:
                    # Translators: Firmware version of the device.
                    info.append(_("Firmware version: {version}").format(
                        version=firmware))

            # Battery
            battery = device.get_battery_percent() if hasattr(device, 'get_battery_percent') else None
            if battery is not None:
                info.append(_("Battery: {percent}%").format(percent=battery))

            return info if info else [_("Status: connected")]

        # Handle offline devices first
        if hasattr(device, 'is_offline') and device.is_offline:
            return [_("Status: offline")]
        
        type_lower = device.type.lower()
        
        # Temperature sensor (MS100, MS130)
        if device.is_temperature_sensor:
            temp = device.get_temperature()
            humidity = device.get_humidity()

            info = []
            if temp is not None:
                info.append(_("Temperature: {temp}°C").format(temp=fmt_decimal(temp, 1)))
            if humidity is not None:
                info.append(_("Humidity: {humidity}%").format(humidity=fmt_number(humidity)))

            # Translators: Line in the device tree. F1 finds its help by the
            # beginning of this text, so it and the "Status:" in the help have
            # to be translated the same way.
            return info if info else [_("Status: no data")]

        # Water sensor (MS400, MS405)
        elif device.is_water_sensor:
            # None (no state reported yet) reads as "no water" as well: "no
            # data" is what an unreachable temperature sensor shows, and a
            # leak sensor would sound offline. The state is there from the
            # sign-in on - every hub update brings it.
            alarm = device.is_water_detected()
            # Translators: Line in the device tree. F1 finds its help by the
            # beginning of this text, so it and the "Status:" in the help have
            # to be translated the same way.
            return [_("Status: WATER ALARM")] if alarm else [_("Status: no "
                                                               "water")]
        
        # Hub (MSH300, MSH450)
        elif "msh" in type_lower:
            info = []
            try:
                # Check the online status. online_status is an OnlineStatus
                # enum where ONLINE == value 1; bool() of the enum would be
                # truthy even for OFFLINE(2), so compare the value explicitly.
                is_online = False  # default
                raw_online = getattr(device._device, 'online_status', None)
                online_val = getattr(raw_online, 'value', None)
                if online_val is not None:
                    is_online = (online_val == 1)
                elif hasattr(device._device, '_online'):
                    is_online = (getattr(getattr(device._device, '_online', None), 'value', None) == 1)

                # Translators: Line in the device tree. F1 finds its help by
                # the beginning of this text, so it and the "Status:" in the
                # help have to be translated the same way.
                info.append(_("Status: online") if is_online else _("Status: "
                                                                    "offline"))

                # Show the connected sensors: first the count, then one line per
                # sensor with name, online status, model type and battery level.
                try:
                    if hasattr(device._device, 'get_subdevices'):
                        subdevices = list(device._device.get_subdevices()) if callable(device._device.get_subdevices) else []
                        if subdevices:
                            info.append(_("Connected sensors: {count}").format(count=len(subdevices)))
                            for subdev in subdevices:
                                info.append(self._format_hub_subdevice_line(subdev, is_online))
                except Exception as e:
                    log.debug(f"Ignored error in _get_device_info: {e}")
            except Exception:
                # Translators: Line in the device tree. F1 finds its help by
                # the beginning of this text, so it and the "Status:" in the
                # help have to be translated the same way.
                info.append(_("Status: unknown"))

            return info

        # Normal devices (plugs, lamps, LED strips)
        else:
            info = [_("Status: on") if device.is_on else _("Status: off")]

            # Power consumption for MSS310/MSS315 (with voltage and amperage).
            # NOTE: lamp-specific info is now added as interactive elements
            if device.has_power_meter:
                power = device.get_power()
                voltage = device.get_voltage()
                current = device.get_current()

                if power is not None:
                    info.append(_("Power: {power} W").format(power=fmt_number(power)))
                if voltage is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Voltage:"
                    # in the help have to be translated the same way.
                    info.append(_("Voltage: {voltage} V").format(voltage=fmt_number(voltage)))
                if current is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Amperage:"
                    # in the help have to be translated the same way.
                    info.append(_("Amperage: {current} A").format(current=fmt_number(current)))

                # Consumption today + last 7 days from the device counter
                # (consumptionX). Displayed from the cache ONLY - the actual
                # fetch runs in the background and is gentle on the cloud via
                # a 15-minute cache (no budget spent on dialog refreshes).
                info.extend(self._consumption_info_lines(device))

            return info

    def _consumption_info_lines(self, device):
        """Builds the consumption rows (today / last 7 days) of a metering
        outlet. Reads the cache only; if it is missing, ONE background fetch
        is started and a placeholder is shown until the live update replaces
        it."""
        api = getattr(self.plugin, 'api', None)
        if not api or not hasattr(api, 'peek_daily_consumption'):
            return []
        data = api.peek_daily_consumption(device.uuid)
        if data:
            kwh_today, kwh_week = api.summarize_daily_consumption(data)
            return [
                # Translators: Today's consumption from the device meter.
                _("Consumption today: {kwh} kWh").format(
                    kwh=fmt_decimal(kwh_today, 2)),
                # Translators: Last 7 days' consumption from the device meter.
                _("Consumption last 7 days: {kwh} kWh").format(
                    kwh=fmt_decimal(kwh_week, 2)),
            ]
        # Nothing cached yet: start the fetch in the background (once per
        # device and dialog session) and show a placeholder.
        if not hasattr(self, '_consumption_fetch_started'):
            self._consumption_fetch_started = set()
        if device.uuid not in self._consumption_fetch_started:
            self._consumption_fetch_started.add(device.uuid)

            def fetch(uuid=device.uuid):
                try:
                    if api.get_daily_consumption(uuid):
                        self._safe_call_after(self.refresh_all_device_data_live)
                except Exception as e:
                    log.debug(f"Consumption fetch failed: {e}")
            threading.Thread(target=fetch, daemon=True).start()
        return [
            # Translators: Placeholder while the consumption data is fetched.
            _("Consumption today: fetching..."),
            # Translators: Placeholder while the consumption data is fetched.
            _("Consumption last 7 days: fetching..."),
        ]
    
    def _load_devices(self, force_refresh=False):
        """Rebuilds the tree from the cached devices - WITHOUT a cloud call.

        Runs on the wx main thread (filter and sort handlers), so it must
        never poll: refresh_devices() used to run right here whenever the
        device list was empty, and froze NVDA for a whole cloud round on
        exactly those setups that have nothing to show yet. A refresh that is
        really needed goes to _load_devices_async(), which threads it and
        reports progress.

        Args:
            force_refresh: True = fetch in the background instead of using
                the cache
        """
        if force_refresh or not self.plugin.devices:
            self._load_devices_async()
            return
        try:
            self._load_devices_internal(self.plugin.devices)
            self._refresh_favorites_tree()

        except Exception as e:
            _beep(BEEP_ERROR)  # long error tone
            # Translators: Error dialog when loading the device list.
            wx.MessageBox(
                _("Error while loading: {error}").format(error=e),
                _("Error"),
                wx.OK | wx.ICON_ERROR
            )
    
    def _load_devices_internal(self, devices):
        """
        Internal method: fills the tree with devices (WITHOUT API calls!)
        Structure: platform main nodes > categories > devices

        Args:
            devices: list of MerossDevice objects
        """
        # Where the selection stood, and what the tree is being built
        # from. Both BEFORE the filter below reassigns ``devices`` - the
        # signature has to be comparable with the one the caller computes
        # from the unfiltered list.
        previous_selection = self._capture_selection()
        self._last_tree_signature = self._tree_signature(devices)
        # Freeze prevents repaints during the tree construction (performance)
        self.tree.Freeze()
        self.tree.DeleteAllItems()
        # Translators: Invisible root node of the device tree.
        root = self.tree.AddRoot(_("Devices"))
        
        try:
            # Apply the filter
            if self.filter_mode == "online":
                devices = [d for d in devices if not (hasattr(d, 'is_offline') and d.is_offline)]
            elif self.filter_mode == "offline":
                devices = [d for d in devices if hasattr(d, 'is_offline') and d.is_offline]
            elif self.filter_mode == "plugs":
                devices = [d for d in devices if getattr(d, 'is_plug', False)]
            elif self.filter_mode == "lights":
                devices = [d for d in devices if getattr(d, 'is_light', False)]
            elif self.filter_mode == "sensors":
                devices = [d for d in devices if getattr(d, 'is_sensor', False) or getattr(d, 'is_netatmo', False)]

            # Split by platform (central mapping)
            by_platform = split_by_platform(devices)
            meross_devices = by_platform['meross']
            netatmo_devices = by_platform['netatmo']
            vesync_devices = by_platform['vesync']
            cozytouch_devices = by_platform['cozytouch']
            petlibro_devices = by_platform['petlibro']
            
            # ---- Meross main node ----
            if meross_devices:
                # Translators: Platform main node. Brand name, do not
                # translate.
                meross_root = self.tree.AppendItem(root, self._platform_node_label(
                    'meross', _("Meross devices "
                                "({count})").format(count=len(meross_devices))))
                self.tree.SetItemData(meross_root, None)
                
                # Group Meross devices by type
                # Translators: Category names in the device tree.
                meross_groups = {
                    _("Plugs"): [],
                    _("Lamps and LED strips"): [],
                    _("Diffuser"): [],
                    _("Temperature sensors"): [],
                    _("Water sensors"): [],
                    _("Hubs"): [],
                    _("Other devices"): []
                }

                for device in meross_devices:
                    type_lower = device.type.lower()
                    if device.is_temperature_sensor:
                        meross_groups[_("Temperature sensors")].append(device)
                    elif device.is_water_sensor:
                        meross_groups[_("Water sensors")].append(device)
                    elif "msh" in type_lower:
                        meross_groups[_("Hubs")].append(device)
                    elif device.is_plug:
                        meross_groups[_("Plugs")].append(device)
                    elif device.is_light:
                        meross_groups[_("Lamps and LED strips")].append(device)
                    elif device.is_diffuser:
                        meross_groups[_("Diffuser")].append(device)
                    else:
                        meross_groups[_("Other devices")].append(device)
                
                # Apply the sort order
                for group_devices in meross_groups.values():
                    self._sort_device_list(group_devices)
                
                # Create the categories under the Meross main node
                for group_name, group_devices in meross_groups.items():
                    if not group_devices:
                        continue
                    cat = self.tree.AppendItem(meross_root, f"{group_name} ({len(group_devices)})")
                    self.tree.SetItemData(cat, None)
                    self._add_meross_devices_to_category(cat, group_devices)
                    self.tree.Collapse(cat)
                
                # The Meross main node stays collapsed (the user expands it if
                # needed)
            
            # ---- Netatmo main node ----
            if netatmo_devices:
                # Translators: Platform main node. Brand name, do not
                # translate.
                netatmo_root = self.tree.AppendItem(root, self._platform_node_label(
                    'netatmo', _("Netatmo devices "
                                 "({count})").format(count=len(netatmo_devices))))
                self.tree.SetItemData(netatmo_root, None)
                
                # Group Netatmo devices by type
                # Translators: Category names in the device tree.
                netatmo_groups = {
                    _("Weather stations"): [],
                    _("Thermostats"): [],
                    _("Gateways"): [],
                    _("Indoor air"): [],
                    _("Other devices"): []
                }

                # Heating devices (thermostats/valves) are grouped by room
                # if Netatmo provides a room name. Devices without a room
                # stay in the catch-all "thermostats" category.
                room_groups = {}
                for device in netatmo_devices:
                    dev_type = getattr(device, 'device_type', '')
                    if dev_type == 'thermostat':
                        room = getattr(device, 'room_name', '') or ''
                        if room:
                            # Translators: Room category in the device tree.
                            # {room} = room name from the Netatmo app.
                            key = _("Room {room}").format(room=room)
                            room_groups.setdefault(key, []).append(device)
                        else:
                            netatmo_groups[_("Thermostats")].append(device)
                    elif dev_type == 'gateway':
                        netatmo_groups[_("Gateways")].append(device)
                    elif dev_type == 'aircare':
                        netatmo_groups[_("Indoor air")].append(device)
                    elif dev_type == 'weather':
                        netatmo_groups[_("Weather stations")].append(device)
                    else:
                        netatmo_groups[_("Other devices")].append(device)

                # Insert the room categories alphabetically right after
                # the weather stations (before the catch-all category).
                if room_groups:
                    merged = {_("Weather stations"): netatmo_groups.pop(_("Weather "
                                                                         "stations"))}
                    for key in sorted(room_groups):
                        merged[key] = room_groups[key]
                    merged.update(netatmo_groups)
                    netatmo_groups = merged
                
                # Apply the sort order
                for group_devices in netatmo_groups.values():
                    self._sort_device_list(group_devices)
                
                # Create the categories under the Netatmo main node
                for group_name, group_devices in netatmo_groups.items():
                    if not group_devices:
                        continue
                    cat = self.tree.AppendItem(netatmo_root, f"{group_name} ({len(group_devices)})")
                    self.tree.SetItemData(cat, None)
                    self._add_netatmo_devices_to_category(cat, group_devices)
                    self.tree.Collapse(cat)
                
                # The Netatmo main node stays collapsed (the user expands it if
                # needed)

            # ---- VeSync main node ----
            if vesync_devices:
                # Translators: Platform main node. Brand name, do not
                # translate.
                vesync_root = self.tree.AppendItem(root, self._platform_node_label(
                    'vesync', _("VeSync devices "
                                "({count})").format(count=len(vesync_devices))))
                self.tree.SetItemData(vesync_root, None)

                # Group VeSync devices by type (air purifiers / fans)
                # Translators: Category names in the device tree.
                vesync_groups = {
                    _("Air purifiers"): [],
                    _("Fans"): [],
                    _("Other devices"): [],
                }
                for device in vesync_devices:
                    cls_name = type(device).__name__
                    if cls_name == 'VeSyncPurifier':
                        vesync_groups[_("Air purifiers")].append(device)
                    elif cls_name == 'VeSyncTowerFan':
                        vesync_groups[_("Fans")].append(device)
                    else:
                        vesync_groups[_("Other devices")].append(device)

                # Apply the sort order
                for group_devices in vesync_groups.values():
                    self._sort_device_list(group_devices)

                for group_name, group_devices in vesync_groups.items():
                    if not group_devices:
                        continue
                    cat = self.tree.AppendItem(vesync_root, f"{group_name} ({len(group_devices)})")
                    self.tree.SetItemData(cat, None)
                    self._add_vesync_devices_to_category(cat, group_devices)
                    self.tree.Collapse(cat)

            # ---- Cozytouch main node (Atlantic / Austria Email) ----
            if cozytouch_devices:
                # Translators: Platform main node. Brand name, do not
                # translate; the parenthesis marks the platform as
                # experimental.
                cozytouch_root = self.tree.AppendItem(root, self._platform_node_label(
                    'cozytouch', _("Cozytouch "
                                   "devices, "
                                   "experimental "
                                   "({count})").format(count=len(cozytouch_devices))))
                self.tree.SetItemData(cozytouch_root, None)
                self._sort_device_list(cozytouch_devices)
                # Translators: Category name in the device tree.
                cat = self.tree.AppendItem(
                    cozytouch_root, _("Hot water heat pumps ({count})").format(count=len(cozytouch_devices)))
                self.tree.SetItemData(cat, None)
                self._add_cozytouch_devices_to_category(cat, cozytouch_devices)
                self.tree.Collapse(cat)

            # ---- Petlibro main node (feeders and water fountains) ----
            if petlibro_devices:
                # Translators: Platform main node. Brand name, do not
                # translate; the parenthesis marks the platform as
                # experimental.
                petlibro_root = self.tree.AppendItem(root, self._platform_node_label(
                    'petlibro', _("Petlibro devices, experimental "
                                  "({count})").format(count=len(petlibro_devices))))
                self.tree.SetItemData(petlibro_root, None)
                # Translators: Category names in the device tree.
                petlibro_groups = {
                    _("Feeders"): [],
                    _("Water fountains"): [],
                    _("Other devices"): [],
                }
                for device in petlibro_devices:
                    if getattr(device, 'is_feeder', False):
                        petlibro_groups[_("Feeders")].append(device)
                    elif getattr(device, 'is_fountain', False):
                        petlibro_groups[_("Water fountains")].append(device)
                    else:
                        petlibro_groups[_("Other devices")].append(device)
                for group_name, group_devices in petlibro_groups.items():
                    if not group_devices:
                        continue
                    self._sort_device_list(group_devices)
                    cat = self.tree.AppendItem(
                        petlibro_root, f"{group_name} ({len(group_devices)})")
                    self.tree.SetItemData(cat, None)
                    self._add_petlibro_devices_to_category(cat, group_devices)
                    self.tree.Collapse(cat)

            # If no devices are present
            if not meross_devices and not netatmo_devices and not vesync_devices \
                    and not cozytouch_devices and not petlibro_devices:
                # Translators: Entry when no devices are present/after
                # filtering.
                empty_item = self.tree.AppendItem(root, _("No devices found"))
                self.tree.SetItemData(empty_item, {'type': 'info'})
            
            # Update the status line
            self._update_status_bar()
                
        except Exception as e:
            log.error(f"Filling the tree failed: {e}")
            _beep(BEEP_ERROR)
        finally:
            self.tree.Thaw()
        # After Thaw, so the restored selection reaches the screen reader as
        # an event of its own and not from inside the frozen rebuild.
        self._restore_selection(previous_selection)
    
    def _sort_device_list(self, device_list):
        """Sorts a device list based on the current sort mode"""
        if self.sort_mode == "name":
            device_list.sort(key=lambda d: d.name.lower())
        elif self.sort_mode == "type":
            device_list.sort(key=lambda d: d.type.lower())
        elif self.sort_mode == "status":
            device_list.sort(key=lambda d: (
                hasattr(d, 'is_offline') and d.is_offline,
                d.name.lower()
            ))


    # Favorites helper methods
    # ----------------------------------------------------------
    def _show_history_dialog(self):
        """Shows the history dialog (accessible for screen readers)"""
        dlg = HistoryDialog(self, self.plugin)
        dlg.ShowModal()
        dlg.Destroy()

    def _show_platform_status_dialog(self):
        """Shows what had a fault and which devices did not answer.

        The announcement of a fault is gone once it has been spoken; this is
        where it can be looked up afterwards.
        """
        dlg = PlatformStatusDialog(self, self.plugin)
        dlg.ShowModal()
        dlg.Destroy()
    
    def _on_item_activated(self, event):
        """Called when Enter is pressed on an element"""
        item = event.GetItem()
        if not item.IsOk():
            return
        
        data = self.tree.GetItemData(item)
        
        # Category or device: expand/collapse
        if data is None or data.get('type') == 'device':
            if self.tree.ItemHasChildren(item):
                if self.tree.IsExpanded(item):
                    self.tree.Collapse(item)
                else:
                    # Expand() normally raises EVT_TREE_ITEM_EXPANDING, and
                    # _on_item_expanding refreshes the rows - with the
                    # platform checks this spot used to skip. The rows are
                    # only refreshed here when that event did not come, so
                    # they are not rebuilt twice.
                    self._expanding_handled = False
                    self.tree.Expand(item)
                    if (data and data.get('type') == 'device'
                            and not self._expanding_handled):
                        self._update_device_item(item, data)
        
        # Info: do nothing
        elif data.get('type') == 'info':
            pass
        
        # Action: execute
        elif data.get('type') == 'action':
            self._execute_action(item, data)
    
    def _on_item_expanding(self, event):
        """Called when an element is expanded"""
        item = event.GetItem()
        if not item.IsOk():
            return
        # The rows are being built right now - see _rebuild_meross_children.
        if getattr(self, '_rebuilding_children', False):
            return

        data = self.tree.GetItemData(item)

        # For devices: update the status (lazy loading)
        if data and data.get('type') == 'device':
            # Seen by _on_item_activated, which then does not refresh again.
            self._expanding_handled = True
            device = data.get('device')
            # VeSync devices: the children are already built completely by
            # _fill_vesync_device_children when the tree is filled. The generic
            # _update_device_item path would delete them and replace them with
            # a simple status+toggle pair, making the user wait for the
            # complete device list until the next background refresh. Hence
            # skip here.
            if getattr(device, 'is_vesync', False):
                return
            # Cozytouch devices: the children come completely from the mixin
            # (_fill_cozytouch_device_children). The generic
            # _update_device_item path does not know them and would
            # additionally call device._update_status(), which does not exist
            # for Cozytouch.
            if getattr(device, 'is_cozytouch', False):
                return
            # Petlibro likewise: its children come from its own mixin.
            if getattr(device, 'is_petlibro', False):
                return
            channel = data.get('channel')
            is_off = bool(hasattr(device, 'is_offline') and device.is_offline)
            if is_off:
                # Offline devices: no status refresh (it only costs time).
                # A channel node is still filled so it can be expanded and
                # shows "status: offline" instead of staying empty.
                if channel is not None:
                    self.tree.DeleteChildren(item)
                    self._build_meross_device_children(item, device, channel)
                return
            self._update_device_item(item, data)
    
    def _build_meross_device_children(self, node, device, channel=None, is_favorite_view=False):
        """Single source of truth for the child nodes of a Meross device.

        Builds the info/action rows under a device node (or a channel node) plus
        the favorite action. The CALLER is responsible for clearing existing
        children (DeleteChildren) and for refreshing the device status
        beforehand; this method only reads the already-current cached state and
        never performs network I/O.

        Used by the initial tree build (_add_single_meross_device), the
        expand/refresh path (_update_device_item) and the toggle/diffuser action
        handlers, so all of them stay consistent (this consolidation also fixes
        the favorite entry that previously vanished after a rebuild).

        Returns a dict mapping action name -> tree item (e.g. 'toggle',
        'diffuser_light') so callers can re-select a specific row afterwards.
        """
        action_items = {}
        offline = bool(hasattr(device, 'is_offline') and device.is_offline)

        # ---- Channel node (one output of a multi-channel device) ----
        if channel:
            # State and switch in one row ("Status: on - press Enter to
            # toggle"), as Boost, light and away mode always were. Read-only
            # where nothing can be switched: offline, or a garage door or a
            # roller shutter (see meross_devices._is_opener).
            if not offline and not getattr(channel, 'is_opener', False):
                action_item = self.tree.AppendItem(
                    node, self._toggle_row_text(channel.is_on))
                self.tree.SetItemData(action_item, {'type': 'action', 'device': device, 'channel': channel, 'action': 'toggle'})
                action_items['toggle'] = action_item
            else:
                status = _("offline") if offline else (_("on") if channel.is_on else _("off"))
                info_item = self.tree.AppendItem(node, _("Status: {status}").format(status=status))
                self.tree.SetItemData(info_item, {'type': 'info', 'device': device, 'channel': channel})

            # Power consumption for power-meter channels (with voltage/amperage)
            if channel.has_power_meter:
                power = channel.get_power()
                if power is not None:
                    power_item = self.tree.AppendItem(node, _("Power: {value} "
                                                              "W").format(value=fmt_number(power)))
                    self.tree.SetItemData(power_item, {'type': 'info', 'device': device, 'channel': channel})
                voltage = channel.get_voltage() if hasattr(channel, 'get_voltage') else None
                if voltage is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Voltage:"
                    # in the help have to be translated the same way.
                    voltage_item = self.tree.AppendItem(node, _("Voltage: "
                                                                "{value} V").format(value=fmt_number(voltage)))
                    self.tree.SetItemData(voltage_item, {'type': 'info', 'device': device, 'channel': channel})
                current = channel.get_current() if hasattr(channel, 'get_current') else None
                if current is not None:
                    # Translators: Line in the device tree. F1 finds its help
                    # by the beginning of this text, so it and the "Amperage:"
                    # in the help have to be translated the same way.
                    current_item = self.tree.AppendItem(node, _("Amperage: "
                                                                "{value} A").format(value=fmt_number(current)))
                    self.tree.SetItemData(current_item, {'type': 'info', 'device': device, 'channel': channel})

            # A single outlet can be a favorite too - on power strips
            # that is the interesting case ("pump" instead of "all outlets
            # at once"). The channel brings everything needed: its own
            # unique_id (parent_uuid_chN) through which plugin.toggle_device
            # hits the right outlet.
            self._add_favorite_action(node, channel, is_favorite_view)
            return action_items

        # ---- Device node ----
        channels = device.get_channels() if hasattr(device, 'get_channels') else []

        if channels:
            # Multi-channel device: combined status + expandable channel nodes.
            # The combined status only needs the short outlet label (the
            # parent device is the tree node above it).
            def _ch_label(ch):
                return getattr(ch, 'outlet_label', None) or ch.name
            if offline:
                channel_stati = [f"{_ch_label(ch)}: {_('offline')}" for ch in channels]
            else:
                channel_stati = [f"{_ch_label(ch)}: {_('on') if ch.is_on else _('off')}" for ch in channels]
            status_item = self.tree.AppendItem(node, _("Status: {status}").format(status=", ".join(channel_stati)))
            self.tree.SetItemData(status_item, {'type': 'info', 'device': device})

            for ch in channels:
                # The channel node carries the full name ("garden: outlet
                # 1") without an extra "channel:" prefix - self-explanatory.
                channel_item = self.tree.AppendItem(node, ch.name)
                self.tree.SetItemData(channel_item, {'type': 'device', 'device': device, 'channel': ch})
                self.tree.SetItemHasChildren(channel_item, True)  # lazy: filled on expand
                self.tree.Collapse(channel_item)

            self._add_favorite_action(node, device, is_favorite_view)
            return action_items

        # Normal single device: diffuser vs. everything else
        if device.is_diffuser:
            if offline:
                status_text = _("Status: offline")
            else:
                spray_mode = device.get_diffuser_spray_mode()
                status_text = _("Status: {status}").format(status=spray_mode)
            info_item = self.tree.AppendItem(node, status_text)
            self.tree.SetItemData(info_item, {'type': 'info', 'device': device})

            if not offline:
                action_light = self.tree.AppendItem(node, _("Light spray"))
                self.tree.SetItemData(action_light, {'type': 'action', 'device': device, 'action': 'diffuser_light'})
                action_items['diffuser_light'] = action_light

                action_strong = self.tree.AppendItem(node, _("Strong spray"))
                self.tree.SetItemData(action_strong, {'type': 'action', 'device': device, 'action': 'diffuser_strong'})
                action_items['diffuser_strong'] = action_strong

                action_off = self.tree.AppendItem(node, _("Spray off"))
                self.tree.SetItemData(action_off, {'type': 'action', 'device': device, 'action': 'diffuser_off'})
                action_items['diffuser_off'] = action_off
        else:
            # NORMAL DEVICES (plugs, lamps, sensors, hubs)
            # Switchable: online, not a sensor or hub, not a garage door or
            # roller shutter. Its "Status: on" line becomes the switch itself
            # ("Status: on - press Enter to toggle") instead of an info line
            # with a "Turn ... off" row of its own further down.
            switchable = (not device.is_sensor and not getattr(device, 'is_hub', False)
                          and not getattr(device, 'is_opener', False) and not offline)
            on_off_lines = (_("Status: on"), _("Status: off"))
            for info_line in self._get_device_info(device):
                if switchable and 'toggle' not in action_items and info_line in on_off_lines:
                    action_item = self.tree.AppendItem(
                        node, self._toggle_row_text(device.is_on))
                    self.tree.SetItemData(action_item, {'type': 'action', 'device': device, 'action': 'toggle'})
                    action_items['toggle'] = action_item
                    continue
                info_item = self.tree.AppendItem(node, info_line)
                self.tree.SetItemData(info_item, {'type': 'info', 'device': device})

            if switchable:
                if 'toggle' not in action_items:
                    # No "Status: on/off" line to stand in for - switchable
                    # all the same.
                    action_item = self.tree.AppendItem(
                        node, self._toggle_row_text(device.is_on))
                    self.tree.SetItemData(action_item, {'type': 'action', 'device': device, 'action': 'toggle'})
                    action_items['toggle'] = action_item

                # LAMP ACTIONS: brightness, color temperature, RGB (lamp on only)
                if device.is_light and device.is_on:
                    if device.supports_luminance():
                        luminance = device.get_luminance()
                        if luminance is not None:
                            # Translators: Line in the device tree: brightness
                            # of a lamp. Enter opens the input dialog, hence
                            # the hint in the text itself.
                            lum_text = _("Brightness: {value}% - press Enter "
                                         "to change").format(value=luminance)
                        else:
                            # Translators: Line in the device tree for a lamp
                            # whose brightness is not known yet. Enter opens
                            # the input dialog.
                            lum_text = _("Set brightness - press Enter to open")
                        brightness_item = self.tree.AppendItem(node, lum_text)
                        self.tree.SetItemData(brightness_item, {'type': 'action', 'device': device, 'action': 'light_luminance'})
                        action_items['light_luminance'] = brightness_item

                    if device.supports_temperature():
                        temp = device.get_color_temperature()
                        is_in_rgb = device.is_in_rgb_mode() if hasattr(device, 'is_in_rgb_mode') else None
                        if not is_in_rgb:
                            # 0 is warm white: it is what this add-on sends
                            # for it (meross_api.set_light_white). With
                            # "> 0" the row said "Set light color" right
                            # after warm white had been chosen.
                            if temp is not None and temp >= 0:
                                if temp <= 33:
                                    # Translators: Line in the device tree: the
                                    # light colour set. Enter opens the
                                    # selection.
                                    temp_text = _("Light color: warm white "
                                                  "(cozy) - press Enter to "
                                                  "change")
                                elif temp <= 66:
                                    # Translators: Line in the device tree: the
                                    # light colour set. Enter opens the
                                    # selection.
                                    temp_text = _("Light color: daylight "
                                                  "(neutral) - press Enter to "
                                                  "change")
                                else:
                                    # Translators: Line in the device tree: the
                                    # light colour set. Enter opens the
                                    # selection.
                                    temp_text = _("Light color: cool white "
                                                  "(bright) - press Enter to "
                                                  "change")
                            else:
                                # Translators: Line in the device tree for a
                                # lamp in colour mode: Enter switches to white.
                                temp_text = _("Set light color (white) - "
                                              "press Enter to open")
                            temp_item = self.tree.AppendItem(node, temp_text)
                            self.tree.SetItemData(temp_item, {'type': 'action', 'device': device, 'action': 'light_temperature'})
                            action_items['light_temperature'] = temp_item
                        else:
                            # Translators: Line in the device tree: Enter puts
                            # the lamp into white mode.
                            temp_text = _("Switch to white mode - press Enter "
                                          "to open")
                            temp_item = self.tree.AppendItem(node, temp_text)
                            self.tree.SetItemData(temp_item, {'type': 'action', 'device': device, 'action': 'light_temperature'})
                            action_items['light_temperature'] = temp_item

                    if device.supports_rgb():
                        is_in_rgb = device.is_in_rgb_mode() if hasattr(device, 'is_in_rgb_mode') else None
                        if is_in_rgb:
                            rgb = device.get_rgb_color()
                            if rgb is not None:
                                color_name = self._get_color_name_from_rgb(rgb)
                                if color_name:
                                    # Translators: Line in the device tree: the
                                    # colour set, by name and by RGB value.
                                    # Enter opens the colour picker.
                                    rgb_text = _("Color: {color} (RGB "
                                                 "{r},{g},{b}) - press Enter "
                                                 "to change").format(color=color_name, r=rgb[0], g=rgb[1], b=rgb[2])
                                else:
                                    # Translators: Line in the device tree: the
                                    # colour set as an RGB value, where no name
                                    # fits. Enter opens the colour picker.
                                    rgb_text = _("Color: RGB({r}, {g}, {b}) - "
                                                 "press Enter to change").format(r=rgb[0], g=rgb[1], b=rgb[2])
                            else:
                                # Translators: Line in the device tree for a
                                # lamp with no colour set yet. Enter opens the
                                # colour picker.
                                rgb_text = _("Set color - press Enter to open")
                        else:
                            # Translators: Line in the device tree for a lamp
                            # in white mode: Enter switches to colour.
                            rgb_text = _("Switch to color mode - press Enter "
                                         "to open")
                        rgb_item = self.tree.AppendItem(node, rgb_text)
                        self.tree.SetItemData(rgb_item, {'type': 'action', 'device': device, 'action': 'light_rgb'})
                        action_items['light_rgb'] = rgb_item

        # Favorite action as the last child on the device node.
        self._add_favorite_action(node, device, is_favorite_view)
        return action_items

    def _prefetch_netatmo_schedules(self, home_id):
        """Fills the heating schedule cache in the background.

        Called when nothing was cached while a thermostat was expanded. The
        tree deliberately gets NO later update: renaming an entry while the
        arrow keys are already on it confuses more than it helps - NVDA would
        announce the row again. The name is there on the next expand.

        At most one fetch at a time; a failure has no consequences.
        """
        if getattr(self, '_schedule_prefetch_running', False):
            return
        netatmo_api = self.plugin.netatmo_api
        if not netatmo_api:
            return
        self._schedule_prefetch_running = True

        def task():
            try:
                netatmo_api.get_schedules(home_id)
            except Exception as e:
                log.debug(f"Could not preload the heating schedules: {e}")
            finally:
                self._schedule_prefetch_running = False

        threading.Thread(target=task, daemon=True).start()

    def _update_device_item(self, item, data, skip_status_update=False):
        """Updates the status of a single device

        Args:
            item: the tree entry
            data: data of the device/channel
            skip_status_update: if True, _update_status() is not called
                               (useful when the cache should be kept)
        """
        device = data.get('device')
        channel = data.get('channel')
        
        # Petlibro builds its own rows. The generic path below would replace
        # them with Meross rows (on/off toggle) - for a feeder that is not
        # just wrong, it is a switch that must not exist.
        if getattr(device, 'is_petlibro', False):
            self._live_update_petlibro_children(item, device)
            return

        # VeSync and Cozytouch the same way: their mixins build and keep their
        # rows, and the live update brings the values. The generic path below
        # asked the cloud on the wx thread instead (device._update_status() -
        # up to two timeouts of 12 or 15 seconds, with NVDA standing still)
        # and then replaced the rows with Meross ones. Enter or Space on a
        # collapsed device node came here, past the checks of
        # _on_item_expanding.
        if getattr(device, 'is_vesync', False):
            self._live_update_vesync_children(item, device)
            return
        if getattr(device, 'is_cozytouch', False):
            self._live_update_cozytouch_children(item, device)
            return

        # Do not update offline devices
        if hasattr(device, 'is_offline') and device.is_offline:
            return
        
        try:
            # Update the status (only when not skipped)
            if not skip_status_update:
                if channel:
                    channel._update_status()
                else:
                    device._update_status()
            
            # Update the tree entries
            self.tree.DeleteChildren(item)
            
            # --- Netatmo devices: their own path (no toggle!) ---
            if getattr(device, 'is_netatmo', False):
                # Info items
                info_lines = self._get_device_info(device)
                for info_line in info_lines:
                    info_item = self.tree.AppendItem(item, info_line)
                    self.tree.SetItemData(info_item, {'type': 'info', 'device': device})
                
                # Thermostat actions (NATherm1, NRV)
                if getattr(device, 'is_thermostat', False):
                    # Show the boiler status
                    boiler = device.get_boiler_status() if hasattr(device, 'get_boiler_status') else None
                    if boiler is not None:
                        boiler_text = _("Heating: active") if boiler else _("Heating: "
                                                                           "off")
                        boiler_item = self.tree.AppendItem(item, boiler_text)
                        self.tree.SetItemData(boiler_item, {'type': 'info', 'device': device})
                    
                    # Show pre-heating (anticipation)
                    anticipating = device.is_anticipating() if hasattr(device, 'is_anticipating') else None
                    if anticipating:
                        antic_item = self.tree.AppendItem(item, _("Pre-heating: "
                                                                  "active"))
                        self.tree.SetItemData(antic_item, {'type': 'info', 'device': device})
                    
                    # Show the open window
                    open_window = device.is_open_window() if hasattr(device, 'is_open_window') else None
                    if open_window:
                        ow_item = self.tree.AppendItem(item, _("Open window: "
                                                               "detected "
                                                               "(heating "
                                                               "paused)"))
                        self.tree.SetItemData(ow_item, {'type': 'info', 'device': device})
                    
                    # Show the next schedule change (schedule mode only)
                    next_change = device.get_next_schedule_change() if hasattr(device, 'get_next_schedule_change') else None
                    if next_change and next_change.get('time'):
                        try:
                            change_time_str = time.strftime("%H:%M", time.localtime(next_change['time']))
                            nc_zone = next_change.get('zone_name', '')
                            nc_temp = next_change.get('temp')
                            if nc_temp is not None:
                                nc_text = _("Next schedule change: {zone} "
                                            "({temp}°C) at {time}").format(zone=nc_zone, temp=fmt_decimal(nc_temp, 1), time=change_time_str)
                            else:
                                nc_text = _("Next schedule change: {zone} at "
                                            "{time}").format(zone=nc_zone, time=change_time_str)
                            nc_item = self.tree.AppendItem(item, nc_text)
                            self.tree.SetItemData(nc_item, {'type': 'info', 'device': device})
                        except Exception as e:
                            log.debug(f"Ignored error in _update_device_item: {e}")
                    
                    setpoint = device.get_setpoint_temp()
                    end_time = device.get_setpoint_end_time() if hasattr(device, 'get_setpoint_end_time') else None
                    sp_text = self._format_setpoint_text(setpoint, end_time)
                    sp_item = self.tree.AppendItem(item, sp_text)
                    self.tree.SetItemData(sp_item, {'type': 'action', 'device': device, 'action': 'netatmo_thermostat'})
                    
                    mode_text = self._get_netatmo_mode_text(device)
                    hm_item = self.tree.AppendItem(item, _("Heating mode: "
                                                           "{mode} - press "
                                                           "Enter to change").format(mode=mode_text))
                    self.tree.SetItemData(hm_item, {'type': 'action', 'device': device, 'action': 'netatmo_therm_mode'})
                    
                    # Switch the heating schedule (with the active schedule
                    # name).
                    #
                    # IMPORTANT: never issue a network request here. This
                    # method runs on the wx main thread from the tree's
                    # expand event. get_schedules() used to go straight to
                    # the Netatmo API - with two retries and a 30 s timeout
                    # behind it. When Netatmo answered 503 (it happens, their
                    # servers), the dialog froze for about 7 seconds, and up
                    # to 97 on a hanging connection. A frozen window without
                    # feedback is the nastiest way to fail for screen reader
                    # users.
                    #
                    # Now: from the cache only (cached_only). If it is empty
                    # it gets filled in the background and the row is
                    # labelled on the next expand.
                    sched_label = _("Switch heating schedule")
                    try:
                        netatmo_api = self.plugin.netatmo_api
                        home_id = getattr(device, 'home_id', '')
                        if netatmo_api and home_id:
                            schedules = netatmo_api.get_schedules(
                                home_id, cached_only=True)
                            for sched in schedules:
                                if sched.get('selected', False):
                                    # Translators: Line in the device tree: the
                                    # active heating schedule of a Netatmo
                                    # thermostat. Enter switches to another
                                    # one.
                                    sched_label = _("Heating schedule: {schedule} - press "
                                                    "Enter to change").format(schedule=sched['name'])
                                    break
                            else:
                                self._prefetch_netatmo_schedules(home_id)
                    except Exception as e:
                        log.debug(f"Ignored error in _update_device_item: {e}")
                    sched_item = self.tree.AppendItem(item, sched_label)
                    self.tree.SetItemData(sched_item, {'type': 'action', 'device': device, 'action': 'netatmo_switch_schedule'})
                    
                    current_mode = device.get_setpoint_mode() if hasattr(device, 'get_setpoint_mode') else None
                    if current_mode and current_mode != 'schedule':
                        back_item = self.tree.AppendItem(item, _("Back to "
                                                                 "schedule - "
                                                                 "press Enter "
                                                                 "to activate"))
                        self.tree.SetItemData(back_item, {'type': 'action', 'device': device, 'action': 'netatmo_back_to_schedule'})

                # The favorites row, as in the first build. This path runs on
                # every expand and used to end without it, so the row was
                # gone the moment it could have been seen - Ctrl+B was the
                # only way to make a Netatmo device a favorite.
                self._add_favorite_action(item, device)

                # No toggle for Netatmo devices (thermostats, gateways, etc.)
                return
            
            # All Meross device/channel rows are built by the shared builder so
            # the expand/refresh path stays identical to the initial build and
            # the action handlers.
            self._build_meross_device_children(item, device, channel)
        except Exception as e:
            log.debug(f"Failed to update {device.name}: {e}")
    
    # Action type -> method name of the handler (VeSync/Cozytouch/Netatmo). As
    # a name mapping (instead of bound methods) so the table can be defined at
    # class level.
    _ACTION_HANDLERS = {
        'vesync_toggle': '_handle_vesync_toggle',
        'vesync_mode': '_handle_vesync_mode',
        'vesync_fan_speed': '_handle_vesync_fan_speed',
        'vesync_oscillation': '_handle_vesync_oscillation',
        'vesync_mute': '_handle_vesync_mute',
        'vesync_display': '_handle_vesync_display',
        'vesync_child_lock': '_handle_vesync_child_lock',
        'vesync_nightlight': '_handle_vesync_nightlight',
        'vesync_auto_preference': '_handle_vesync_auto_preference',
        'vesync_reset_filter': '_handle_vesync_reset_filter',
        'vesync_end_cook': '_handle_vesync_end_cook',
        'vesync_start_cook': '_handle_vesync_start_cook',
        'vesync_set_cook_temp': '_handle_vesync_set_cook_temp',
        'vesync_set_cook_time': '_handle_vesync_set_cook_time',
        'cozytouch_temp': '_handle_cozytouch_temp',
        'cozytouch_mode': '_handle_cozytouch_mode',
        'cozytouch_boost': '_handle_cozytouch_boost',
        'cozytouch_boost_time': '_handle_cozytouch_boost_time',
        'cozytouch_toggle': '_handle_cozytouch_toggle',
        'cozytouch_away': '_handle_cozytouch_away',
        'cozytouch_schedule': '_handle_cozytouch_schedule',
        'petlibro_feed': '_handle_petlibro_feed',
        'petlibro_plan': '_handle_petlibro_plan_switch',
        'petlibro_meals': '_handle_petlibro_meals',
        'petlibro_desiccant': '_handle_petlibro_desiccant',
        'petlibro_filter': '_handle_petlibro_filter',
        'petlibro_cleaning': '_handle_petlibro_cleaning',
        'petlibro_water_mode': '_handle_petlibro_water_mode',
        'petlibro_low_water': '_handle_petlibro_low_water',
        'petlibro_flow_duration': '_handle_petlibro_flow_duration',
        'petlibro_light': '_handle_petlibro_light',
        'petlibro_drinks': '_handle_petlibro_drinks',
        'netatmo_thermostat': '_handle_netatmo_thermostat',
        'netatmo_therm_mode': '_handle_netatmo_therm_mode',
        'netatmo_switch_schedule': '_handle_netatmo_switch_schedule',
        'netatmo_back_to_schedule': '_handle_netatmo_back_to_schedule',
    }

    def _after_toggle_ok(self, item, device, channel, device_name, new_state):
        """UI part after a successful switch (runs on the wx thread)."""
        # Optimized speech output
        is_first = self.last_announced_device != device_name
        self._announce_device_action(device_name, new_state, is_first)

        # Rebuild the children via the shared builder (info + toggle +
        # lamp actions + favorite) and re-select the toggle row.
        parent = self.tree.GetItemParent(item)
        if not parent.IsOk():
            return
        if channel:
            # One outlet: its status line and its switch row are rewritten
            # in place. Rebuilding the three rows made NVDA read the status
            # line, the outlet and the status line again after every
            # switch, and left the focus on the status line instead of the
            # switch row (nvda.log of 2026-11-14, 12:11:17).
            self._update_channel_tree_item_data(parent, channel)
            # The device above lists all its outlets in one status line.
            # Nothing rewrote it here, so it went on saying "Off" for the
            # outlet just switched on until the next poll came - seven
            # seconds in the same log.
            device_item = self.tree.GetItemParent(parent)
            data = (self.tree.GetItemData(device_item)
                    if device_item.IsOk() else None)
            if (data and data.get('type') == 'device'
                    and data.get('device') is device
                    and not data.get('channel')):
                self._update_device_tree_item_data(device_item, device)
                self._refresh_meross_label(device_item)
            return
        self._refresh_meross_label(parent)
        if not getattr(device, 'is_light', False):
            # A plug keeps its rows, whatever its state: in place as well.
            self._update_device_tree_item_data(parent, device)
            return
        # A lamp gains and loses rows with its state (brightness, colour).
        # The rows below the switch are replaced and the switch itself stays:
        # deleting it as well sent the focus up to the lamp and back down,
        # and NVDA read the lamp, its level and "not selected, expanded"
        # before the new state.
        if self._replace_rows_below_focus(
                parent, item,
                lambda: self._build_meross_device_children(parent, device)):
            return
        action_items = self._rebuild_meross_children(parent, device)
        sel = action_items.get('toggle')
        if sel:
            self.tree.SelectItem(sel)

    def _after_lamp_setting(self, item, device, action):
        """Brings a lamp's rows up to date after its brightness or colour changed.

        The focus stays on the row the change was made from, as after
        switching. These handlers used to rebuild every row of the lamp, so
        the focus fell back to the lamp itself and NVDA read it four times
        after a new brightness (live test of 2026-12-18, a colour lamp). The
        rows keep their kind across white and colour mode, so they can be
        rewritten in place.
        """
        parent = self.tree.GetItemParent(item)
        if not parent.IsOk():
            return
        self._refresh_meross_label(parent)
        if self._replace_rows_below_focus(
                parent, item,
                lambda: self._build_meross_device_children(parent, device)):
            return
        focused = self.tree.GetFocusedItem()
        was_inside = (focused.IsOk()
                      and self.tree.GetItemParent(focused) == parent)
        action_items = self._rebuild_meross_children(parent, device)
        sel = action_items.get(action)
        if sel and was_inside:
            self.tree.SelectItem(sel)

    def _replace_rows_below_focus(self, node, focused, build):
        """Brings the rows under ``node`` up to date without deleting ``focused``.

        ``build`` is a row builder that appends to ``node``; it runs against a
        recorder instead of the tree, so nothing is added yet. If the rows
        down to the focused one line up with the new ones - same kind, same
        action - they are rewritten in place, the rows below it are deleted
        and the new ones appended. Nothing above or at the focus is deleted,
        so the screen reader hears no focus change at all.

        Returns False, having changed nothing, when the rows do not line up
        or the focus is elsewhere; the caller then rebuilds the usual way.
        """
        if not focused or not focused.IsOk() or self.tree.GetFocusedItem() != focused:
            return False
        if self.tree.GetItemParent(focused) != node:
            return False
        old = []
        child, cookie = self.tree.GetFirstChild(node)
        while child.IsOk():
            old.append(child)
            child, cookie = self.tree.GetNextChild(node, cookie)
        index = old.index(focused) if focused in old else -1
        if index < 0:
            return False

        recorder = _RowRecorder(self.tree, node)
        tree = self.tree
        self.tree = recorder
        try:
            build()
        finally:
            self.tree = tree
        rows = recorder.rows
        if recorder.nested or len(rows) <= index:
            return False

        def identity(data):
            data = data or {}
            return (data.get('type'), data.get('action'), data.get('key'))

        for k in range(index + 1):
            if identity(self.tree.GetItemData(old[k])) != identity(rows[k][1]):
                return False

        for k in range(index + 1):
            text, data = rows[k]
            if self.tree.GetItemText(old[k]) != text:
                self.tree.SetItemText(old[k], text)
            self.tree.SetItemData(old[k], data)
        for item in old[index + 1:]:
            self.tree.Delete(item)
        for text, data in rows[index + 1:]:
            new_item = self.tree.AppendItem(node, text)
            self.tree.SetItemData(new_item, data)
        return True

    def _rebuild_meross_children(self, node, device, channel=None):
        """Deletes and rebuilds the rows under ``node``; returns them.

        Expand() on a node that has just lost its rows raises
        EVT_TREE_ITEM_EXPANDING, and _on_item_expanding then built the rows
        a second time. The items returned by the first build were deleted by
        that, so the SelectItem that followed pointed at nothing: after
        every switch the focus sat on the status line instead of the switch
        row, and NVDA read three rows on the way there (nvda.log of
        2026-11-13: "Status: On", the device, "Status: On" again).
        """
        self._rebuilding_children = True
        try:
            self.tree.DeleteChildren(node)
            action_items = self._build_meross_device_children(
                node, device, channel)
            self.tree.Expand(node)
        finally:
            self._rebuilding_children = False
        return action_items

    def _after_diffuser_mode_set(self, item, device, action, mode_name):
        """UI part after a successful diffuser mode change (wx thread)."""
        # Translators: Confirmation after a diffuser mode change.
        ui.message(_("{name}: {mode}").format(name=device.name, mode=mode_name))

        # Rebuild the children via the shared builder (status + spray
        # actions + favorite) and re-select the executed action.
        parent = self.tree.GetItemParent(item)
        if not parent.IsOk():
            return
        action_items = self._rebuild_meross_children(parent, device)
        sel = action_items.get(action) or action_items.get('diffuser_light')
        if sel:
            self.tree.SelectItem(sel)

    def _execute_action(self, item, data):
        """Executes an action"""
        device = data.get('device')
        channel = data.get('channel')
        action = data.get('action')
        
        # Favorite actions (no offline check needed)
        if action in ('favorite_add', 'favorite_remove'):
            self._execute_favorite_action(item, data)
            return
        
        # Check whether the device is offline
        if hasattr(device, 'is_offline') and device.is_offline:
            tones.beep(300, 100)  # error tone
            # Translators: Message when the device is offline.
            ui.message(_("{name}: offline").format(name=device.name))
            return
        
        # Platform handlers via a dispatch table instead of a long if/elif
        # cascade: one entry per action type keeps _execute_action flat and
        # makes adding new actions a one-line change.
        handler = self._ACTION_HANDLERS.get(action)
        if handler:
            getattr(self, handler)(device, item)
            return

        # The Meross actions, each in a method of its own (see
        # _MEROSS_ACTIONS). They stood here as one cascade of four hundred
        # lines.
        meross = self._MEROSS_ACTIONS.get(action)
        if meross:
            getattr(self, meross)(item, device, channel, action)

    # Meross actions -> method. Unlike the handlers above they also need
    # the outlet (``channel``) and, for the diffuser, the action itself.
    _MEROSS_ACTIONS = {
        'diffuser_light': '_meross_action_diffuser',
        'diffuser_strong': '_meross_action_diffuser',
        'diffuser_off': '_meross_action_diffuser',
        'toggle': '_meross_action_toggle',
        'light_temperature': '_meross_action_light_temperature',
        'light_luminance': '_meross_action_light_luminance',
        'light_rgb': '_meross_action_light_rgb',
    }

    def _meross_action_diffuser(self, item, device, channel, action):
        """Sets the spray mode of a diffuser.

        The cloud call runs on a thread (Meross timeout up to 10 s), UI
        feedback via _safe_call_after - the same pattern as
        _favorite_toggle (__init__.py). Beeps are thread-safe and stay in
        the thread as immediate feedback.
        """
        if not self._begin_cloud_action():
            return
        mode_name = DIFFUSER_MODE_NAMES.get(action, action)
        # See _on_tree: the callback belongs to the tree it came from.
        tree = self.tree

        def diffuser_task():
            try:
                # Set the spray mode via meross_api
                self.plugin.set_diffuser_mode(device.uuid, action)
                # Update the status
                device._update_status()
            except Exception as e:
                _beep(BEEP_ERROR)
                log_failure("Failed to set the diffuser mode", e)
                # Translators: Error message on a diffuser mode change.
                self._safe_call_after(
                    self._on_tree, tree, ui.message,
                    _("{name}: error while setting").format(name=device.name))
                return
            finally:
                self._cloud_action_running = False
            # History entry: see plugin.set_diffuser_mode()
            _beep(BEEP_ON)
            self._safe_call_after(
                self._on_tree, tree, self._after_diffuser_mode_set,
                item, device, action, mode_name)

        threading.Thread(target=diffuser_task, daemon=True).start()
        return

    def _meross_action_toggle(self, item, device, channel, action):
        """Switches a Meross device or one outlet of it on or off."""
        # For a channel: use the channel UUID and channel status
        if channel:
            device_uuid = channel.uuid  # format: "parent_uuid_chX"
            device_name = channel.name
        else:
            device_uuid = device.uuid
            device_name = device.name

        if not self._begin_cloud_action():
            return
        # See _on_tree: the callbacks belong to the tree they came from.
        tree = self.tree

        # The cloud call runs on a thread (Meross up to 10 s, VeSync
        # up to ~25 s including the retry) - on the wx thread the dialog
        # and NVDA froze while switching. Error announcements go back to
        # the UI thread via _safe_call_after; beeps are thread-safe.
        def toggle_task():
            try:
                # Execute the toggle - the status is only updated AFTER
                # success
                self.plugin.toggle_device(device_uuid)

                # Read the new state from the authoritative device object:
                # toggle_device switched relative to the REAL current
                # status and already updated the object. The former
                # ``not old_state`` from the tree would be wrong if the
                # state was changed externally between display and click.
                new_state = channel.is_on if channel else device.is_on

                # Now update the local status (AFTER a successful toggle)
                if channel:
                    channel._is_on = new_state
                    # For channels: also call _update_status() for correct
                    # diffuser support
                    channel._update_status()
                else:
                    device._is_on = new_state
                    # For devices: call _update_status() to read the spray
                    # mode correctly
                    device._update_status()

            except TimeoutError as e:
                _beep(BEEP_ERROR)
                log.warning(f"Timeout while switching {device_name}: {e}")
                # Check whether the device is unreachable (most common
                # case on timeout)
                error_msg = str(e).lower()
                if ("nicht erreichbar" in error_msg
                        or "unreachable" in error_msg
                        or "offline" in error_msg):
                    # Translators: Error message when the device is
                    # unreachable.
                    msg = _("{name}: unreachable").format(name=device_name)
                else:
                    # Translators: Error message on timeout.
                    msg = _("{name}: timeout").format(name=device_name)
                self._safe_call_after(self._on_tree, tree, ui.message, msg)
                # Do NOT change the status on error!
                return

            except (ConnectionError, OSError) as e:
                _beep(BEEP_ERROR)
                log.warning(f"Connection error while switching {device_name}: {e}")
                # Check for a general network outage (DNS, no route)
                err_str = str(e).lower()
                if any(s in err_str for s in ['resolve', 'getaddrinfo', 'dns', 'no route', '10065', '10051']):
                    # Translators: Error message when there is no internet
                    # connection.
                    msg = _("{name}: no internet connection").format(name=device_name)
                else:
                    # Translators: Error message on a general connection
                    # error.
                    msg = _("{name}: connection error").format(name=device_name)
                self._safe_call_after(self._on_tree, tree, ui.message, msg)
                # Do NOT change the status on error!
                return

            except RuntimeError as e:
                # Offline devices raise RuntimeError
                _beep(BEEP_ERROR)
                log.warning(f"RuntimeError while switching {device_name}: {e}")
                error_msg = str(e).lower()
                if "event loop" in error_msg:
                    # Translators: Message when the connection is being
                    # re-established.
                    msg = _("{name}: reconnecting").format(name=device_name)
                elif ("offline" in error_msg
                        or "nicht erreichbar" in error_msg
                        or "unreachable" in error_msg):
                    # Translators: Error message when the device is
                    # unreachable.
                    msg = _("{name}: unreachable").format(name=device_name)
                else:
                    # Translators: Generic error message with detail text.
                    msg = _("{name}: error - {error}").format(name=device_name, error=str(e)[:40])
                self._safe_call_after(self._on_tree, tree, ui.message, msg)
                # Do NOT change the status on error!
                return

            except Exception as e:
                _beep(BEEP_ERROR)
                # No exc_info: could leak tokens/headers in the stack
                # trace.
                log_failure(f"Failed to switch {device_name}", e)
                # Translators: Error message when switching a device
                # on/off fails (e.g. cloud unreachable, device offline).
                self._safe_call_after(
                    self._on_tree, tree, ui.message,
                    _("{name}: switching error").format(name=device_name))
                # Do NOT change the status on error!
                return

            finally:
                self._cloud_action_running = False

            # Short message + sound
            _beep(BEEP_ON if new_state else BEEP_OFF)

            # The history entry is written in plugin.toggle_device(),
            # the shared bottleneck of dialog AND favorites gestures.
            # Here it would be a duplicate and still miss the gestures.
            self._safe_call_after(
                self._on_tree, tree, self._after_toggle_ok,
                item, device, channel, device_name, new_state)

        threading.Thread(target=toggle_task, daemon=True).start()

    def _meross_action_light_temperature(self, item, device, channel, action):
        """Asks for a colour temperature and sets it."""
        try:
            # Fetch the current color temperature
            temp = device.get_color_temperature()

            # Extended selection with descriptions for screen readers
            # Translators: Choices for the light color (with description).
            choices = [
                _("Warm white - cozy, warm light like candlelight "
                  "(approx. 2700K)"),
                _("Daylight - neutral, natural light for working (approx. "
                  "4000K)"),
                _("Cool white - bright, bluish light for concentration "
                  "(approx. 6500K)"),
            ]

            # Help text with the current value
            # Translators: Help text in the light color dialog.
            help_text = _("Choose a light color for {name}.").format(name=device.name) + "\n"
            # In colour mode the lamp still remembers its last white, but
            # that is not what it shows: no "Current setting" then.
            in_rgb = (device.is_in_rgb_mode()
                      if hasattr(device, 'is_in_rgb_mode') else None)
            if temp is not None and not in_rgb:
                if temp <= 33:
                    # Translators: Current light color in the help text.
                    help_text += _("Current setting: warm white") + "\n"
                elif temp <= 66:
                    # Translators: Spoken in the dialog that sets the light
                    # colour: what is set at the moment.
                    help_text += _("Current setting: daylight") + "\n"
                else:
                    # Translators: Spoken in the dialog that sets the light
                    # colour: what is set at the moment.
                    help_text += _("Current setting: cool white") + "\n"
            # Translators: Usage hint in the light color dialog.
            help_text += _("Navigate with arrow keys, Enter to confirm.")

            dlg = wx.SingleChoiceDialog(
                self, 
                help_text, 
                # Translators: Title of the light color dialog.
                _("Color temperature for {name}").format(name=device.name),
                choices
            )

            # Preselection based on the current value
            if temp is not None:
                if temp <= 33:
                    dlg.SetSelection(0)
                elif temp <= 66:
                    dlg.SetSelection(1)
                else:
                    dlg.SetSelection(2)

            if dlg.ShowModal() == wx.ID_OK:
                selection = dlg.GetSelection()
                mode_map = {0: 'warm', 1: 'daylight', 2: 'cool'}
                name_map = {i: MEROSS_WHITE_PRESET_NAMES[k]
                            for i, k in mode_map.items()}
                temp_map = {0: 0, 1: 50, 2: 100}  # temperature values for the cache

                mode_key = mode_map[selection]
                mode_name = name_map[selection]
                temp_value = temp_map[selection]

                def white_set(_result):
                    # Set the mode to white and cache the temperature (for
                    # a correct display)
                    if hasattr(device, 'set_light_mode'):
                        device.set_light_mode('white', temperature=temp_value)
                    else:
                        if hasattr(device, '_light_mode'):
                            device._light_mode = 'white'
                        if hasattr(device, '_cached_temperature'):
                            device._cached_temperature = temp_value
                        if hasattr(device, '_cached_rgb'):
                            device._cached_rgb = None
                    _beep(BEEP_ON)
                    # Translators: Confirmation after a light color change.
                    ui.message(_("{name}: {mode} set").format(name=device.name, mode=mode_name))
                    try:
                        self._after_lamp_setting(item, device, action)
                    except Exception as e:
                        log.debug(f"Failed to refresh the tree: {e}")

                def white_failed(error):
                    if isinstance(error, TimeoutError):
                        # Translators: Error message on timeout.
                        ui.message(_("{name}: timeout").format(name=device.name))
                    else:
                        # Translators: Error message when setting the color
                        # temperature.
                        ui.message(_("{name}: color temperature cannot be set").format(name=device.name))

                # Off the wx thread: a lamp that does not answer kept
                # NVDA itself frozen for up to two minutes.
                self._run_cloud_call(
                    "Meross light colour",
                    lambda: self.plugin.api.set_light_white(
                        uuid=device.uuid, white_type=mode_key),
                    white_set, on_error=white_failed,
                    # Preset key, not its label - "Light color changed"
                    # already names what happened.
                    worker_done=lambda _r: get_history().log_action(
                        device, 'light_temperature', str(mode_key)))

            dlg.Destroy()

        except Exception as e:
            _beep(BEEP_ERROR)
            log_failure("Failed to open the colour temperature dialog", e)
            # Translators: Error message when opening a sub-dialog.
            ui.message(_("{name}: error opening the dialog").format(name=device.name))

    def _meross_action_light_luminance(self, item, device, channel, action):
        """Asks for a brightness and sets it."""
        try:
            # Fetch the current value for the preselection
            current_luminance = device.get_luminance()
            default_value = str(current_luminance) if current_luminance is not None else "50"

            # Detailed help text for screen readers
            # Translators: Help texts in the brightness dialog.
            help_text = _("Enter the brightness for {name}.").format(name=device.name) + "\n"
            # Translators: Explanation in the dialog that sets the
            # brightness.
            help_text += _("Value between 1 and 100 (maximum "
                           "brightness).") + "\n"
            if current_luminance is not None:
                # Translators: Shown in the dialog that sets the
                # brightness: the value set at the moment.
                help_text += _("Current brightness: {value}%").format(value=current_luminance)

            dlg = wx.TextEntryDialog(
                self, 
                help_text, 
                # Translators: Title of the brightness dialog.
                _("Brightness for {name}").format(name=device.name),
                default_value
            )

            if dlg.ShowModal() == wx.ID_OK:
                try:
                    input_value = dlg.GetValue().strip()

                    # Remove a percent sign if present
                    input_value = input_value.replace('%', '').strip()

                    luminance = int(input_value)
                    # Not 0: the dialog promised "0 (off)", but a colour
                    # lamp given 0 stayed on and reported 100% (live test
                    # of 2026-12-18). Off is the switch row's job.
                    if not (1 <= luminance <= 100):
                        tones.beep(300, 100)
                        # Translators: Error message for a brightness value
                        # out of range.
                        ui.message(_("Invalid value: {value}. Allowed: 1 "
                                     "to 100.").format(value=luminance))
                        dlg.Destroy()
                        return

                    def brightness_set(_result):
                        _beep(BEEP_ON)
                        # Translators: Confirmation after a brightness
                        # change.
                        ui.message(_("{name}: brightness set to {percent}%").format(
                            name=device.name, percent=luminance))
                        try:
                            self._after_lamp_setting(item, device, action)
                        except Exception as e:
                            log.debug(f"Failed to refresh the tree: {e}")

                    def brightness_failed(error):
                        if isinstance(error, TimeoutError):
                            # Translators: Error message on timeout.
                            ui.message(_("{name}: timeout").format(name=device.name))
                        else:
                            # Translators: Error message when setting the
                            # brightness.
                            ui.message(_("{name}: brightness cannot be set").format(name=device.name))

                    # Off the wx thread, as the colour above.
                    self._run_cloud_call(
                        "Meross brightness",
                        lambda: self.plugin.api.set_light_luminance(
                            uuid=device.uuid, luminance=luminance),
                        brightness_set, on_error=brightness_failed,
                        worker_done=lambda _r: get_history().log_action(
                            device, 'light_luminance', f"{luminance}%"))

                except ValueError:
                    tones.beep(300, 100)
                    # Translators: Error message on non-numeric brightness
                    # input.
                    ui.message(_("Invalid input. Allowed: a number from 1 "
                                 "to 100."))

            dlg.Destroy()

        except Exception as e:
            _beep(BEEP_ERROR)
            log_failure("Failed to open the brightness dialog", e)
            # Translators: Error message when opening the brightness
            # dialog.
            ui.message(_("{name}: dialog error").format(name=device.name))

    def _meross_action_light_rgb(self, item, device, channel, action):
        """Shows the accessible colour picker dialog."""
        self._show_color_picker_dialog(device, item)

    def _on_refresh(self, event):
        """Refreshes the device list - OPTIMIZED for faster updates"""
        # A refresh may rebuild the tree - not while an action still waits to
        # report back on the item it was started from (see
        # _action_callback_pending).
        if self._action_callback_pending():
            # Translators: Message when an action is triggered while the
            # previous one is still running.
            ui.message(_("Please wait - the previous action is still running"))
            return
        # Where the focus was: F5 works anywhere in the dialog, and the focus
        # goes back there afterwards (see _restore_focus_after_refresh).
        self._focus_before_refresh = wx.Window.FindFocus()
        # Disable the button and change its text
        # Translators: Temporary label of the refresh button while loading.
        self.refresh_btn.SetLabel(_("Loading..."))
        self.refresh_btn.Enable(False)

        # OPTIMIZED: set the status line + speak in one step.
        # Translators: Status while a manual refresh is running.
        self._set_status_text(_("Refreshing..."), announce=True)
        
        # Start the periodic loading beep (as on opening)
        self._start_loading_beep()
        
        # Asynchronous refresh in the background
        def refresh_thread():
            try:
                # Check whether the dialog still exists
                if self._is_destroyed:
                    return
                    
                start_time = time.time()
                self.plugin.refresh_devices()
                elapsed = time.time() - start_time
                log.debug(f"Refresh took {elapsed:.1f}s")
                self._safe_call_after(self._reload_and_notify, elapsed)
            except TimeoutError:
                self._safe_call_after(
                    self._refresh_failed,
                    # Translators: Error message on a refresh timeout.
                    _("Timeout – please try again"))
            except Exception as e:
                # ConnectionError and OSError included: the same words.
                self._safe_call_after(
                    self._refresh_failed, self._format_network_error(str(e)))
        
        threading.Thread(target=refresh_thread, daemon=True).start()
    
    def _reload_and_notify(self, elapsed=None):
        """Reloads the devices and notifies the user"""
        # Stop the loading beep
        self._stop_loading_beep()
        self.last_update_time = time.time()
        # A refresh normally changes values, not the list. Rebuilding the
        # whole tree for that costs the selection and makes NVDA read the
        # entry again - the deletion and the new first entry each report a
        # selection of their own. So the structure is compared first: only a
        # real change (a device added, removed, renamed, gone offline)
        # rebuilds, everything else is written into the existing entries, the
        # way the 15-second live refresh does it anyway.
        if (self._last_tree_signature is not None
                and (self._tree_signature(self.plugin.devices)
                     == self._last_tree_signature)):
            self.refresh_all_device_data_live(force=True)
        else:
            self._load_devices_internal(self.plugin.devices)
        self._refresh_favorites_tree()
        self._reset_refresh_button()
        _beep(BEEP_OFF)  # ehemals 600,80 = Erfolg  # formerly 600,80 = success  # success tone (same length as the loading beep)
        
        # Detailed feedback
        online = sum(1 for d in self.plugin.devices if not (hasattr(d, 'is_offline') and d.is_offline))
        if elapsed:
            # Translators: Message after a manual refresh with duration.
            # {seconds} = e.g. "2.4", with the decimal sign of the language.
            ui.message(_("Refreshed in {seconds} seconds - {online} devices "
                         "online").format(
                seconds=fmt_decimal(elapsed, 1), online=online))
        else:
            # Translators: Message after a manual refresh.
            ui.message(_("Refreshed - {online} devices online").format(online=online))
        
        # No _focus_first_tree_item() here: the selection stays where the
        # user left it.
        self._restore_focus_after_refresh()

    def _refresh_failed(self, message):
        """A manual refresh that failed: tone, button, focus, then the message.

        The focus goes back where the refresh was started, as after a
        successful one. Started from the button, it otherwise stayed on no
        control at all: the button is disabled while the refresh runs. The
        message comes after the focus, or the focus announcement cuts it off.
        """
        self._stop_loading_beep()
        tones.beep(200, 200)
        self._reset_refresh_button()
        self._restore_focus_after_refresh()
        wx.CallLater(300, self._say_unless_closed, message)

    def _say_unless_closed(self, message):
        if not self._is_destroyed:
            ui.message(message)

    def _restore_focus_after_refresh(self):
        """Puts the focus back where the refresh was started.

        The refresh button is disabled while it runs, so a refresh started
        there loses the focus; it goes to the list of the visible tab. F5
        started anywhere else leaves the focus where it was. It used to go
        to the list of all devices every time, from the favorites tab too,
        where that list sits on the other tab.
        """
        before = getattr(self, '_focus_before_refresh', None)
        self._focus_before_refresh = None
        current = wx.Window.FindFocus()
        if current is not None and wx.GetTopLevelParent(current) is not self:
            return  # another window has it now, e.g. the history
        try:
            if (before and before is not self.refresh_btn
                    and before.IsEnabled() and before.IsShownOnScreen()):
                if current is not before:
                    before.SetFocus()
                return
        except RuntimeError:
            pass  # that control is gone
        tree = self.tree
        notebook = getattr(self, 'notebook', None)
        fav_tree = getattr(self, 'fav_tree', None)
        if (notebook is not None and fav_tree is not None
                and notebook.GetSelection() == 1):
            tree = fav_tree
        if not tree.HasFocus():
            tree.SetFocus()

    def _reset_refresh_button(self):
        """Resets the refresh button"""
        # The same text as when it was created - a literal here used to put a
        # German label on an English interface after the first refresh, and
        # moved the accelerator from Alt+R to Alt+K along with it.
        # Translators: Button that refreshes the device list. F5 is its key.
        self.refresh_btn.SetLabel(_("Refresh (F5)"))
        self.refresh_btn.Enable(True)
    
    def _on_settings(self, event):
        """Opens the settings dialog"""
        from .settings_panel import MerossSettingsDialog

        # The same guard as plugin._show_settings: the global gesture reaches
        # the add-on while this dialog is open, and two settings dialogs save
        # over each other.
        if getattr(self.plugin, '_settings_open', False):
            # Translators: Spoken when the settings are opened while they are
            # open already.
            ui.message(_("The settings are already open"))
            return
        self.plugin._settings_open = True
        try:
            dlg = MerossSettingsDialog(self, self.plugin)
            try:
                saved = dlg.ShowModal() == wx.ID_OK
                # Which platforms got new credentials - see
                # _apply_settings_change.
                changed = set(getattr(dlg, 'changed_platforms', ()))
            finally:
                dlg.Destroy()
        finally:
            self.plugin._settings_open = False
        if saved:
            self._apply_settings_change(changed)

    def _apply_settings_change(self, changed):
        """Applies a save of the settings: the plugin's login, then the tree.

        The plugin decides what logs in (_apply_saved_settings): platforms
        whose credentials changed and switched-on ones without a session. A
        running session does not care what is stored - it keeps working with
        the credentials it logged in with - so a new password has to log in
        again to count. The menu used to do that with a login of its own per
        platform; the tree follows now through _rebuild_after_login, which
        the plugin calls after every login while the menu is open.

        Args:
            changed: platform keys whose credentials the dialog changed.
        """
        try:
            dropped = self.plugin._apply_saved_settings(changed)
        except Exception as e:
            log.error(f"Applying the saved settings failed: {type(e).__name__}: {e}")
            dropped = 0

        # A platform switched off keeps its devices otherwise: the polling
        # stops at once, but a plug that answers nothing any more was still
        # offered for switching until NVDA was restarted. Dropping them
        # changes the list, so the tree is rebuilt for it.
        if dropped:
            self._rebuild_after_login()

        # Update the dialog
        if self.plugin.is_logged_in:
            self._on_refresh(None)

    def _rebuild_after_login(self, _waited=False):
        """Rebuilds both trees from the device list (wx thread).

        Called by the plugin after a login while the menu is open - the
        device objects of that platform are new then - and after a save that
        dropped the devices of a switched-off platform.

        Not while an action still waits for the cloud (its callback holds an
        item of this tree, see _action_callback_pending) or a child dialog
        sits on top of the tree (see _suppress_live_updates): then once more
        a second later. Further calls in the meantime are covered by the one
        waiting.
        """
        if _waited:
            self._login_rebuild_waiting = False
        elif getattr(self, '_login_rebuild_waiting', False):
            return
        if getattr(self, '_is_destroyed', False):
            return
        if (self._action_callback_pending()
                or getattr(self, '_suppress_live_updates', False)):
            self._login_rebuild_waiting = True
            wx.CallLater(1000, self._rebuild_after_login, True)
            return
        try:
            self._load_devices_internal(self.plugin.devices)
            self._refresh_favorites_tree()
        except Exception as e:
            log.debug(f"Rebuilding the tree after a login failed: {e}")

    def _offer_login_reentry(self, platform, error):
        """After a failed login: offers to enter the credentials again.

        Only for a refusal of the credentials. A timeout or a missing network
        is announced and nothing more - a password dialog would be the wrong
        answer to it.

        Called on the wx thread by the plugin's _ask_credential_reentry while
        the menu is open.
        """
        from .settings_panel import (
            is_credentials_error, login_error_message, offer_credential_reentry)
        from .platform_utils import PASSWORD_PLATFORMS
        # Dialog already closed, or nothing a password would fix: say what
        # happened and leave it at that.
        if (getattr(self, '_is_destroyed', False)
                or platform not in PASSWORD_PLATFORMS
                or not is_credentials_error(error)
                or getattr(self.plugin, '_settings_open', False)):
            ui.message(login_error_message(platform, error))
            return
        self.plugin._settings_open = True
        try:
            offer_credential_reentry(self, self.plugin, platform, error,
                                     on_saved=self._apply_settings_change)
        finally:
            self.plugin._settings_open = False

