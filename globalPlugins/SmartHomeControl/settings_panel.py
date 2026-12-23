# -*- coding: utf-8 -*-
"""
Smart Home Control - Settings dialog with tabs (General / Meross / Netatmo /
VeSync / Cozytouch / Petlibro / Notifications)

"""

import wx
import ui
import re
import threading
from logHandler import log

from .errors import log_failure
from .dialog_helpers import confirm, name_notebook, press_outer_mnemonic
from .constants import NETATMO_REDIRECT_PORT
from .platform_utils import PLATFORM_LABELS, PASSWORD_PLATFORMS

import addonHandler
try:
    addonHandler.initTranslation()
except Exception as e:
    log.debug(f"Ignored error during translation setup: {e}")
if "_" not in globals():  # fallback if initTranslation() fails
    # Without this fallback `_` stays undefined and the first `_()` call
    # raises a NameError mid-dialog instead of at import time.
    def _(s):
        return s


# A plausible email address - the platforms check the rest. One pattern for
# all four platforms; it stood in on_ok four times.
_EMAIL_PATTERN = re.compile(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$')


def _class_names(error):
    """Lower-case names of the error's class and of all its bases."""
    return [c.__name__.lower() for c in type(error).__mro__]


def is_credentials_error(error):
    """Was the login rejected because of the credentials, not the network?

    The distinction decides whether asking for the password again makes
    sense. A timeout during the automatic login at NVDA start (the WLAN is
    often not up yet) must not open a settings dialog.

    Decided by the error TYPE, never by its text: the messages are
    translated, so a check for "login" would work in English and be wrong in
    German. Our API layers raise ``CredentialsRejected`` (a ValueError) where
    the platform refused the credentials; Meross comes from a third-party
    library, whose ``BadLoginException`` can only be recognised by its class
    name.
    """
    if isinstance(error, (ConnectionError, TimeoutError, OSError)):
        return False
    # The whole class hierarchy, not the class alone: meross_iot raises
    # MissingMFA and WrongMFA as subclasses of BadLoginException, and their
    # own names do not contain "badlogin".
    if any("badlogin" in name for name in _class_names(error)):
        return True
    # CredentialsRejected and the "email and password required" of the API
    # layers are both ValueErrors.
    return isinstance(error, ValueError)


def login_error_message(platform, error):
    """One line saying why the login failed, for status and speech."""
    label = PLATFORM_LABELS.get(platform, platform)
    names = _class_names(error)
    if "missingmfa" in names or "wrongmfa" in names:
        # Translators: Login error when the account has two-factor
        # authentication switched on, which the add-on cannot answer.
        # {platform} = brand name (Meross).
        return _("{platform}: the account uses two-factor authentication, "
                 "which the add-on does not support").format(platform=label)
    if "toomanytokensexception" in names:
        # Translators: Login error when the cloud refuses another session
        # because too many are open. {platform} = brand name (Meross).
        return _("{platform}: too many open sessions - try again "
                 "later").format(platform=label)
    if any("badlogin" in name for name in names):
        # Translators: Login error for wrong credentials. {platform} = brand
        # name (Meross etc.). The library's own English message is replaced
        # here, since it is not translatable.
        return _("{platform}: email address or password not accepted").format(
            platform=label)
    # Some library errors carry no text at all (meross_iot's HttpApiError
    # has only an error code) - the message used to end after the colon.
    text = str(error)[:100] or type(error).__name__
    code = getattr(error, 'error_code', None)
    if code is not None and str(code) not in text:
        text = f"{text} ({code})"
    if text.lower().startswith(label.lower()):
        # The platform names itself already ("VeSync login failed: ..."),
        # prefixing it again would stutter.
        return text
    # Translators: Login error with the platform's own message. {platform} =
    # brand name, {error} = message from the platform.
    return _("{platform} login failed: {error}").format(
        platform=label, error=text)


def _as_bool(value, default=False):
    """A checkbox value that cannot take the settings dialog down.

    ``wx.CheckBox.SetValue`` raises a TypeError on a string, and that
    happened: a notification flag added without an entry in CONFSPEC came
    back from nvda.ini as the text "True", and the whole settings dialog
    stopped opening - not the one tab, the dialog. The value had been a
    proper bool on the first run and only turned into text once it had
    been written to disk once, so nothing showed up until a day later.

    The missing declaration is the real fix and has been made. This is the
    net underneath it, because the cost of the next one is out of all
    proportion to a line of coercion.

    Note ``"False"``: a bare ``bool()`` would make that True, which is the
    trap this walks around.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off", ""):
            return False
        return bool(default)
    if value is None:
        return bool(default)
    try:
        return bool(value)
    except Exception:
        return bool(default)


def _password_field_label_text(field):
    """"{field} (saved - leave empty to keep it)" - for a stored secret."""
    # Translators: Label of a password field when a password is already
    # stored. {field} = field name. NVDA reads it with the field.
    return _("{field} (saved - leave empty to keep it)").format(field=field)


class SmartHomeSettingsDialog(wx.Dialog):
    """Settings dialog with tabs for Meross, Netatmo and VeSync credentials.

    The notifications tab is rebuilt dynamically on every platform toggle
    (Meross/Netatmo/VeSync on/off) so platform changes become visible
    immediately without closing and reopening the dialog (used to be static).
    """

    # Tab index of each platform in the notebook, in the order the pages are
    # added in _create_ui(). on_ok jumps there on a validation error, and
    # ``focus_platform`` uses it to open the dialog straight at the platform
    # whose login just failed.
    _PLATFORM_TABS = {'meross': 1, 'netatmo': 2, 'vesync': 3, 'cozytouch': 4,
                      'petlibro': 5}

    def __init__(self, parent, plugin, focus_platform=None):
        super().__init__(
            parent,
            # Translators: Title of the settings dialog.
            title=_("Smart Home Control - Settings"),
            size=(620, 600),
        )

        self.plugin = plugin
        self._notify_checkboxes = {}
        # Platforms whose credentials were changed by this dialog. The caller
        # reads it after wx.ID_OK: a platform that is already logged in keeps
        # its session otherwise, so a new password would be stored but never
        # used - and a wrong one would stay unnoticed until the next NVDA
        # start.
        self.changed_platforms = set()
        # Set by Cancel/Escape. A credential check running in the background
        # asks for it before it saves anything.
        self._cancelled = False
        # Platform checkboxes the user ticked or unticked by hand in this
        # dialog - see _enable_platforms_with_new_credentials.
        self._user_toggled = set()
        # The Netatmo OAuth flow runs on a background thread with a 120 s
        # timeout, as do the connection tests of the other platforms. If the
        # settings are closed meanwhile, the callback fired on a destroyed wx
        # object: "RuntimeError: wrapped C/C++ object of type StaticText has
        # been deleted". The same pattern as in the device dialog
        # (_safe_call_after + _is_destroyed) prevents that.
        self._is_destroyed = False
        # A Netatmo authorisation granted while this dialog is open:
        # (client ID it was granted to, tokens). Kept here and written to
        # the plugin by _commit only - see on_connect_netatmo.
        self._oauth_result = None
        # Set to end a running authorisation: by its button, and when the
        # dialog closes, so the local callback server gives its port back.
        self._oauth_cancel = None
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_window_destroy)
        self._create_ui()
        # Alt+S saves from inside a tab page too (see press_outer_mnemonic).
        self.Bind(wx.EVT_CHAR_HOOK, self._on_char_hook)
        if focus_platform:
            self._focus_platform(focus_platform)
        self.CenterOnScreen()

    def _on_char_hook(self, event):
        if press_outer_mnemonic(event, self.notebook):
            return
        event.Skip()

    def _password_ctrl(self, platform):
        """The secret input field of a platform (None if there is none)."""
        return {
            'meross': getattr(self, 'merossPasswordCtrl', None),
            'netatmo': getattr(self, 'netatmoSecretCtrl', None),
            'vesync': getattr(self, 'vesyncPasswordCtrl', None),
            'cozytouch': getattr(self, 'cozytouchPasswordCtrl', None),
            'petlibro': getattr(self, 'petlibroPasswordCtrl', None),
        }.get(platform)

    def _focus_platform(self, platform):
        """Opens the platform's tab and puts the focus in its password field.

        Used after a failed login: the credentials can be typed again right
        away instead of having to find the tab first.
        """
        tab = self._PLATFORM_TABS.get(platform)
        if tab is None:
            return
        try:
            self.notebook.SetSelection(tab)
            ctrl = self._password_ctrl(platform)
            if ctrl:
                ctrl.SetFocus()
        except Exception as e:
            log.debug(f"Could not focus the {platform} tab: {e}")

    # ---- Password fields: placeholder logic ----
    # Stored passwords/secrets are NOT decrypted into the TextCtrl on opening
    # (TE_PASSWORD only masks the display; the plain text would otherwise sit
    # in memory for the lifetime of the dialog and be readable via GetValue).
    # The field stays empty instead, and an empty field means "keep the stored
    # password" when saving and testing.

    @staticmethod
    def _password_field_name(field, has_saved):
        """Accessible name of a password field, noting the stored value."""
        if has_saved:
            return _password_field_label_text(field)
        return field

    @staticmethod
    def _password_label(label, has_saved):
        """The visible label of a password field, noting the stored value.

        NVDA names the field by this label, not by SetName - the note
        "saved - leave empty to keep it" in the name was never heard, and an
        empty field looked as if nothing were stored.
        """
        if not has_saved:
            return label
        base = label[:-1] if label.endswith(":") else label
        return _password_field_label_text(base) + ":"

    @staticmethod
    def _effective_secret(ctrl, stored):
        """The entered value, or the stored one if the field is empty."""
        value = ctrl.GetValue().strip()
        return value if value else (stored or "")

    def _on_window_destroy(self, event):
        # EVT_WINDOW_DESTROY also fires for child windows - only the
        # dialog's own destruction counts.
        if event.GetEventObject() is self:
            self._is_destroyed = True
            self._cancel_oauth()
        event.Skip()

    def _cancel_oauth(self):
        """Ends a Netatmo authorisation that is still waiting, if any."""
        cancel = self._oauth_cancel
        if cancel is not None:
            cancel.set()

    def _safe_call_after(self, func, *args, **kwargs):
        """wx.CallAfter that does nothing once the dialog has closed.

        Two checks, one when queueing and one when running: the dialog can be
        closed in between, and exactly that window causes the RuntimeError.
        """
        if self._is_destroyed:
            return

        def _run():
            if self._is_destroyed:
                return
            try:
                func(*args, **kwargs)
            except RuntimeError:
                # wx object destroyed between the check and the call.
                pass
        try:
            wx.CallAfter(_run)
        except Exception as e:
            log.debug(f"Ignored error in _safe_call_after: {e}")

    # =========================================================================
    # =
    # Build the UI
    # =========================================================================
    # =
    def _create_ui(self):
        mainSizer = wx.BoxSizer(wx.VERTICAL)

        # Notebook (tab control)
        self.notebook = wx.Notebook(self)
        # Translators: Accessible name for the tab switching control.
        self.notebook.SetName(_("View"))

        # ---- Tab 1: General ----
        self.tab_general = wx.Panel(self.notebook)
        self._create_general_tab(self.tab_general)
        # Translators: Tab name "General" (& marks the accelerator).
        self.notebook.AddPage(self.tab_general, _("&General"))

        # ---- Tab 2: Meross ----
        self.tab_meross = wx.Panel(self.notebook)
        self._create_meross_tab(self.tab_meross)
        # Translators: Tab name "Meross" (brand name, & marks the accelerator).
        self.notebook.AddPage(self.tab_meross, _("&Meross"))

        # ---- Tab 3: Netatmo ----
        self.tab_netatmo = wx.Panel(self.notebook)
        self._create_netatmo_tab(self.tab_netatmo)
        # Translators: Tab name "Netatmo".
        self.notebook.AddPage(self.tab_netatmo, _("&Netatmo"))

        # ---- Tab 4: VeSync (Levoit) ----
        self.tab_vesync = wx.Panel(self.notebook)
        self._create_vesync_tab(self.tab_vesync)
        # Translators: Tab name "VeSync".
        self.notebook.AddPage(self.tab_vesync, _("&VeSync"))

        # ---- Tab 5: Cozytouch (Atlantic / Austria Email) ----
        self.tab_cozytouch = wx.Panel(self.notebook)
        self._create_cozytouch_tab(self.tab_cozytouch)
        # Translators: Tab name "Cozytouch". Brand name, do not translate;
        # the parenthesis marks the platform as experimental.
        self.notebook.AddPage(self.tab_cozytouch, _("&Cozytouch (experimental)"))

        # ---- Tab 6: Petlibro (feeders and water fountains) ----
        self.tab_petlibro = wx.Panel(self.notebook)
        self._create_petlibro_tab(self.tab_petlibro)
        # Translators: Tab name "Petlibro". Brand name, do not translate; the
        # parenthesis marks the platform as experimental.
        self.notebook.AddPage(self.tab_petlibro, _("&Petlibro (experimental)"))

        # ---- Tab 7: Notifications ----
        # A page that scrolls. With every platform on it holds six boxes and
        # some thirty checkboxes, far more than the 600 pixels of the dialog:
        # from VeSync down the boxes lay below the visible part of the page,
        # out of reach of the mouse, and NVDA announced their checkboxes
        # without the name of the box. wx scrolls the focused control into
        # view by itself.
        self.tab_notifications = wx.ScrolledWindow(
            self.notebook, style=wx.VSCROLL | wx.TAB_TRAVERSAL)
        self.tab_notifications.SetScrollRate(0, 20)
        self._create_notifications_tab(self.tab_notifications)
        # Translators: Tab name "Notifications".
        self.notebook.AddPage(self.tab_notifications, _("Notificat&ions"))
        name_notebook(self.notebook)

        mainSizer.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 5)

        # ---- Status ----
        self.statusText = wx.StaticText(self, label="")
        self.statusText.SetName(_("Status"))
        mainSizer.Add(self.statusText, flag=wx.ALL, border=10)

        # ---- Buttons ----
        buttonSizer = wx.BoxSizer(wx.HORIZONTAL)

        # Translators: "Save" button in the settings dialog.
        okBtn = wx.Button(self, wx.ID_OK, _("&Save"))
        okBtn.Bind(wx.EVT_BUTTON, self.on_ok)
        okBtn.SetDefault()
        buttonSizer.Add(okBtn, flag=wx.RIGHT, border=5)

        # Translators: "Cancel" button in the settings dialog.
        cancelBtn = wx.Button(self, wx.ID_CANCEL, _("Cancel"))
        # Own handler instead of the default behaviour: a credential check
        # started by "Save" may still be running, and its result must not
        # save anything after a cancel. Escape reaches this handler too - wx
        # sends the click of the wxID_CANCEL button for it.
        cancelBtn.Bind(wx.EVT_BUTTON, self.on_cancel)
        self.okBtn = okBtn
        buttonSizer.Add(cancelBtn)

        mainSizer.Add(buttonSizer, flag=wx.ALIGN_RIGHT | wx.ALL, border=10)

        self.SetSizer(mainSizer)
        self.notebook.SetFocus()

    # -------------------------------------------------------------------------
    # -
    # Tab: General
    # -------------------------------------------------------------------------
    # -
    def _add_help_text(self, panel, sizer, text):
        """Adds a block of explanation that NVDA can actually reach.

        A ``wx.StaticText`` is not focusable, so tabbing through a tab page
        walks straight past it and the explanation is never spoken. That is
        what happened to the notes on every platform tab: they were on
        screen and inaudible, which for this add-on is the same as absent.

        A read-only multiline field sits in the tab order, reads line by
        line, follows on a braille display and can be copied with Ctrl+C -
        the same shape the history uses for its detail view.
        """
        # The label carries the name. SetName on a wx.TextCtrl does not
        # reach the screen reader on Windows - the name of an edit control
        # comes from the static text in front of it, which is why the field
        # was announced without one. Both are set: the label for what NVDA
        # actually reads, SetName for the platforms where it does count.
        # Translators: Label in front of the explanatory text at the top of a
        # settings tab.
        label = wx.StaticText(panel, label=_("Notes:"))
        sizer.Add(label, flag=wx.LEFT | wx.TOP, border=10)
        ctrl = wx.TextCtrl(
            panel, value=text,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2)
        # Translators: Accessible name of the explanatory text at the top of
        # a settings tab.
        ctrl.SetName(_("Notes"))
        # Tall enough for the text as it stands, with room for a line that
        # wraps: nothing worth hearing should need scrolling first.
        lines = text.count("\n") + 3
        ctrl.SetMinSize((-1, ctrl.GetCharHeight() * lines + 10))
        sizer.Add(ctrl, flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM,
                  border=10)
        return ctrl

    def _create_general_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Platform selection
        # Translators: Group label for selecting the active platforms.
        platformBox = wx.StaticBox(panel, label=_("Active platforms"))
        platformSizer = wx.StaticBoxSizer(platformBox, wx.VERTICAL)

        # Translators: Checkbox label for enabling the Meross platform.
        self.chkMeross = wx.CheckBox(panel, label=_("Use M&eross"))
        self.chkMeross.SetValue(self.plugin.use_meross)
        # Dynamically refresh the notifications tab when a platform is toggled
        self.chkMeross.Bind(wx.EVT_CHECKBOX, self._on_platform_toggle)
        platformSizer.Add(self.chkMeross, flag=wx.ALL, border=5)

        # Translators: Checkbox label for enabling the Netatmo platform.
        self.chkNetatmo = wx.CheckBox(panel, label=_("Use Ne&tatmo"))
        self.chkNetatmo.SetValue(self.plugin.use_netatmo)
        self.chkNetatmo.Bind(wx.EVT_CHECKBOX, self._on_platform_toggle)
        platformSizer.Add(self.chkNetatmo, flag=wx.ALL, border=5)

        # Translators: Checkbox label for enabling the VeSync platform (covers
        # Levoit, Cosori, Etekcity).
        self.chkVesync = wx.CheckBox(panel, label=_("Use VeS&ync (Levoit, "
                                                    "Cosori, Etekcity)"))
        self.chkVesync.SetValue(getattr(self.plugin, 'use_vesync', False))
        self.chkVesync.Bind(wx.EVT_CHECKBOX, self._on_platform_toggle)
        platformSizer.Add(self.chkVesync, flag=wx.ALL, border=5)

        # Translators: Checkbox label for enabling the Cozytouch platform
        # (Atlantic / Austria Email hot water heat pumps). Marked as
        # experimental - only one device model has been tested so far.
        self.chkCozytouch = wx.CheckBox(panel, label=_(
            "Use Co&zytouch (Atlantic, Austria Email) - experimental"))
        self.chkCozytouch.SetValue(getattr(self.plugin, 'use_cozytouch', False))
        self.chkCozytouch.Bind(wx.EVT_CHECKBOX, self._on_platform_toggle)
        platformSizer.Add(self.chkCozytouch, flag=wx.ALL, border=5)

        # Translators: Checkbox label for enabling the Petlibro platform (pet
        # feeders and water fountains). Marked as experimental.
        self.chkPetlibro = wx.CheckBox(panel, label=_(
            "Use Petli&bro (feeders, water fountains) - experimental"))
        self.chkPetlibro.SetValue(getattr(self.plugin, 'use_petlibro', False))
        self.chkPetlibro.Bind(wx.EVT_CHECKBOX, self._on_platform_toggle)
        platformSizer.Add(self.chkPetlibro, flag=wx.ALL, border=5)

        sizer.Add(platformSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Auto login checkbox
        # Translators: Checkbox for enabling automatic login at NVDA start.
        self.autoLoginCheckbox = wx.CheckBox(panel, label=_("&Log in "
                                                            "automatically "
                                                            "when NVDA starts"))
        self.autoLoginCheckbox.SetValue(self.plugin.auto_login)
        sizer.Add(self.autoLoginCheckbox, flag=wx.ALL, border=10)

        # Start tab: which tab is active when the menu opens.
        startTabSizer = wx.BoxSizer(wx.HORIZONTAL)
        # Translators: Label before the start tab selection.
        startTabLabel = wx.StaticText(panel, label=_("S&how on open:"))
        startTabSizer.Add(startTabLabel, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=6)
        # Translators: The two choices for the start tab (device list / favorites).
        self._startTabValues = ['devices', 'favorites']
        self.startTabChoice = wx.Choice(
            # Translators: The two options of the combo box that decides which
            # tab the device menu opens on.
            panel, choices=[_("All devices"), _("Favorites")])
        current_tab = getattr(self.plugin, 'start_tab', 'devices')
        self.startTabChoice.SetSelection(
            1 if current_tab == 'favorites' else 0)
        startTabSizer.Add(self.startTabChoice, flag=wx.ALIGN_CENTER_VERTICAL)
        sizer.Add(startTabSizer, flag=wx.ALL, border=10)

        from .constants import (
            FAV_LAYER_SWITCH_WINDOW_DEFAULT, FAV_LAYER_SWITCH_WINDOW_MIN,
            FAV_LAYER_SWITCH_WINDOW_MAX,
        )
        favSizer = wx.BoxSizer(wx.HORIZONTAL)
        # Translators: Label of the input field for how long a favorites
        # layer digit may still be pressed a second time to switch.
        favLabel = wx.StaticText(panel, label=_("&Favorites layer: second press "
                                                "switches within (seconds):"))
        self.favSwitchWindowCtrl = wx.TextCtrl(
            panel, value=str(getattr(self.plugin, 'fav_layer_switch_window',
                                     FAV_LAYER_SWITCH_WINDOW_DEFAULT)))
        # Translators: Accessible name of the favorites switch window field in
        # the General tab of the settings.
        self.favSwitchWindowCtrl.SetName(_("Favorites layer: second press "
                                           "switches within seconds"))
        # Translators: Tooltip for the favorites layer switching window.
        self.favSwitchWindowCtrl.SetToolTip(_(
            "In the favorites layer a digit announces the status, and the "
            "same digit pressed again switches the device. This is how long "
            "after the announcement that second press still switches. Later "
            "presses announce the status again instead, so a digit pressed "
            "by accident long afterwards cannot switch anything off. "
            "Between {low} and {high}, default {default}."
        ).format(low=FAV_LAYER_SWITCH_WINDOW_MIN,
                 high=FAV_LAYER_SWITCH_WINDOW_MAX,
                 default=FAV_LAYER_SWITCH_WINDOW_DEFAULT))
        favSizer.Add(favLabel, flag=wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, border=6)
        favSizer.Add(self.favSwitchWindowCtrl)
        sizer.Add(favSizer, flag=wx.LEFT | wx.RIGHT | wx.BOTTOM, border=10)

        # Note
        # Translators: Hint text in the General tab.
        self._add_help_text(panel, sizer, _(
            "Meross, Netatmo, VeSync, Cozytouch and Petlibro can be "
            "used individually or in combination.\nDisabled platforms are "
            "skipped during login.\nNew credentials in a tab switch that "
            "platform on when saving, and so does a successful connection "
            "test.\nCozytouch and Petlibro are experimental - only few "
            "devices of each have been tested so far."
        ))

        panel.SetSizer(sizer)

    def _on_platform_toggle(self, event):
        """Called when the user enables/disables Meross/Netatmo/VeSync.

        Rebuilds the notifications tab so disabled platforms immediately show
        the "not enabled" hint instead of the checkboxes.
        """
        if event is not None:
            event.Skip()
            self._user_toggled.add(event.GetEventObject())
        try:
            # The rebuild reads the stored values. Changes made in this
            # dialog and not saved yet would be lost with it - which also
            # happens when saving switches a platform on by itself (see
            # _enable_platforms_with_new_credentials). Carried over instead.
            unsaved = {}
            for attr_name, checkbox in self._notify_checkboxes.items():
                try:
                    unsaved[attr_name] = checkbox.GetValue()
                except RuntimeError:
                    pass
            announce_all = None
            if getattr(self, 'announceExternalCheckbox', None):
                try:
                    announce_all = self.announceExternalCheckbox.GetValue()
                except RuntimeError:
                    announce_all = None
            # Remove the existing children of the notifications tab
            sizer = self.tab_notifications.GetSizer()
            if sizer:
                sizer.Clear(delete_windows=True)
                self.tab_notifications.SetSizer(None, deleteOld=True)
            self._notify_checkboxes = {}
            # Rebuild
            self._create_notifications_tab(self.tab_notifications)
            for attr_name, value in unsaved.items():
                checkbox = self._notify_checkboxes.get(attr_name)
                if checkbox is not None:
                    checkbox.SetValue(value)
            if announce_all is not None:
                self.announceExternalCheckbox.SetValue(announce_all)
            self.tab_notifications.Layout()
        except Exception as e:
            log.debug(f"Could not rebuild the notifications tab: {e}")

    def _enable_platforms_with_new_credentials(self):
        """Switches a platform on when new credentials were entered for it.

        Typing the credentials into a platform's tab and saving left the
        platform switched off unless the connection had been tested first:
        the credentials were stored, no login happened, and nothing appeared
        in the device tree. Measured on the Petlibro tab - the configuration
        held the email and the password, and no "usePetlibro".

        A box unticked by hand in this dialog stays unticked - that is a
        decision, not an oversight. So does a platform whose stored
        credentials were not touched.
        """
        rows = (
            ('meross', self.chkMeross, self.merossEmailCtrl,
             self.merossPasswordCtrl, 'email', 'password'),
            ('vesync', self.chkVesync, self.vesyncEmailCtrl,
             self.vesyncPasswordCtrl, 'vesync_email', 'vesync_password'),
            ('cozytouch', self.chkCozytouch, self.cozytouchEmailCtrl,
             self.cozytouchPasswordCtrl, 'cozytouch_email',
             'cozytouch_password'),
            ('petlibro', self.chkPetlibro, self.petlibroEmailCtrl,
             self.petlibroPasswordCtrl, 'petlibro_email', 'petlibro_password'),
        )
        for platform, checkbox, email_ctrl, password_ctrl, email_attr, \
                password_attr in rows:
            if checkbox.GetValue() or checkbox in self._user_toggled:
                continue
            email = email_ctrl.GetValue().strip()
            typed = password_ctrl.GetValue().strip()
            if not email or not (typed or getattr(self.plugin, password_attr, '')):
                continue
            if email == getattr(self.plugin, email_attr, '') and not typed:
                continue
            self._auto_enable_platform(checkbox, PLATFORM_LABELS[platform])

    def _auto_enable_platform(self, checkbox, label):
        """After a successful test/connect, enables the corresponding
        'use' checkbox (if still off) and announces it.

        Fixes the most common pitfall: the user enters credentials in a
        platform tab and tests successfully but forgets to enable the platform
        in the General tab. A platform that is not enabled would neither be
        logged in on save nor shown in the device tree. This way every
        successful test directly becomes an activation - several platforms can
        be tested one after the other and are all logged in together.

        Must run on the main thread (wx controls) - callers use wx.CallAfter.
        """
        try:
            if checkbox.GetValue():
                return  # already active - nothing to do
            checkbox.SetValue(True)
            # The notifications tab mirrors the newly active platform.
            self._on_platform_toggle(None)
            # Translators: Note that a platform was enabled automatically after
            # a successful test. {platform} = brand name (Meross etc.).
            ui.message(_("{platform} enabled – login will happen on save").format(
                platform=label))
        except Exception as e:
            log.debug(f"Auto-enabling the platform failed: {e}")

    # -------------------------------------------------------------------------
    # -
    # Tab: Meross
    # -------------------------------------------------------------------------
    # -
    def _create_meross_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text in the Meross tab.
        self._add_help_text(panel, sizer, _(
            "Meross account credentials.\nThese are stored encrypted locally "
            "on this computer."
        ))

        formSizer = wx.FlexGridSizer(cols=2, hgap=10, vgap=10)
        formSizer.AddGrowableCol(1)

        # Email
        # Translators: Label of the email input field (Meross).
        emailLabel = wx.StaticText(panel, label=_("&Email:"))
        self.merossEmailCtrl = wx.TextCtrl(panel, value=self.plugin.email)
        # Translators: Accessible name of the Meross email field in the Meross
        # tab of the settings.
        self.merossEmailCtrl.SetName(_("Meross email address"))
        formSizer.Add(emailLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.merossEmailCtrl, flag=wx.EXPAND)

        # Password
        # Translators: Label of the password input field (Meross).
        passwordLabel = wx.StaticText(panel, label=self._password_label(
            _("Pass&word:"), bool(self.plugin.password)))
        self.merossPasswordCtrl = wx.TextCtrl(
            panel, value="", style=wx.TE_PASSWORD)
        self.merossPasswordCtrl.SetName(self._password_field_name(
            # Translators: Name of the password field in the Meross tab of the
            # settings. The add-on appends to it whether a password is already
            # stored.
            _("Meross password"), bool(self.plugin.password)))
        formSizer.Add(passwordLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.merossPasswordCtrl, flag=wx.EXPAND)

        sizer.Add(formSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Test button
        # Translators: Button for testing the Meross connection.
        self.merossTestBtn = wx.Button(panel, label=_("&Test connection"))
        # Translators: Accessible name of the Meross test button in the Meross
        # tab of the settings.
        self.merossTestBtn.SetName(_("Test Meross connection"))
        self.merossTestBtn.Bind(wx.EVT_BUTTON, self.on_test_meross)
        sizer.Add(self.merossTestBtn, flag=wx.ALL, border=10)

        # Announce external changes (Meross-relevant only)
        # Translators: Checkbox: NVDA should announce external switching
        # (Alexa, app).
        panel.SetSizer(sizer)

    # -------------------------------------------------------------------------
    # -
    # Tab: Netatmo
    # -------------------------------------------------------------------------
    # -
    def _create_netatmo_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text in the Netatmo tab. Mentions
        # dev.netatmo.com.
        self._add_help_text(panel, sizer, _(
            "Netatmo OAuth2 credentials.\nCreate an app at "
            "https://dev.netatmo.com and enter the client ID and secret "
            "here.\nThe app also needs a redirect URI, and it has to match "
            "exactly:\nhttp://localhost:PORT/callback, with PORT the number "
            "set below.\nThe manual explains it under \"Netatmo: redirect "
            "URI and port\"."
        ))

        formSizer = wx.FlexGridSizer(cols=2, hgap=10, vgap=10)
        formSizer.AddGrowableCol(1)

        # Translators: Label of the client ID field for Netatmo OAuth2.
        idLabel = wx.StaticText(panel, label=_("Client I&D:"))
        self.netatmoIdCtrl = wx.TextCtrl(
            panel, value=getattr(self.plugin, 'netatmo_client_id', ''))
        # Translators: Accessible name of the Netatmo id field in the Netatmo
        # tab of the settings.
        self.netatmoIdCtrl.SetName(_("Netatmo client ID"))
        formSizer.Add(idLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.netatmoIdCtrl, flag=wx.EXPAND)

        # Translators: Label of the client secret field for Netatmo OAuth2.
        secretLabel = wx.StaticText(panel, label=self._password_label(
            _("Client s&ecret:"),
            bool(getattr(self.plugin, 'netatmo_client_secret', ''))))
        self.netatmoSecretCtrl = wx.TextCtrl(
            panel, value="", style=wx.TE_PASSWORD)
        self.netatmoSecretCtrl.SetName(self._password_field_name(
            # Translators: Name of the password field in the Netatmo tab of the
            # settings. The add-on appends to it whether a password is already
            # stored.
            _("Netatmo client secret"),
            bool(getattr(self.plugin, 'netatmo_client_secret', ''))))
        formSizer.Add(secretLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.netatmoSecretCtrl, flag=wx.EXPAND)

        # Translators: Label of the port field for the local OAuth2 callback.
        portLabel = wx.StaticText(panel, label=_("Redi&rect port:"))
        self.netatmoPortCtrl = wx.SpinCtrl(
            panel, min=1024, max=65535,
            initial=int(getattr(self.plugin, 'netatmo_redirect_port', NETATMO_REDIRECT_PORT)))
        # Translators: Accessible name of the Netatmo port field in the Netatmo
        # tab of the settings.
        self.netatmoPortCtrl.SetName(_("Netatmo redirect port"))
        formSizer.Add(portLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.netatmoPortCtrl, flag=wx.EXPAND)

        sizer.Add(formSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Display of the redirect URI to register exactly (read-only, focusable
        # via TE_READONLY so the screen reader can read/copy it).
        # Translators: Label before the displayed redirect URI.
        # OAuth connect button
        # Translators: Button starts the OAuth2 flow in the browser.
        self.netatmoConnectBtn = wx.Button(panel, label=_("Connect to "
                                                          "Netatmo (&OAuth2)"))
        # Translators: Accessible name of the Netatmo connect button in the
        # Netatmo tab of the settings.
        self.netatmoConnectBtn.SetName(_("Connect to Netatmo"))
        self.netatmoConnectBtn.Bind(wx.EVT_BUTTON, self.on_connect_netatmo)
        sizer.Add(self.netatmoConnectBtn, flag=wx.ALL, border=10)

        # Connection status
        has_tokens = (
            getattr(self.plugin, 'netatmo_refresh_token', '') != ''
            and getattr(self.plugin, 'netatmo_access_token', '') != ''
        )
        # Translators: Netatmo status display "Connected" / "Not connected".
        status_label = _("Status: connected") if has_tokens else _("Status: "
                                                                   "not "
                                                                   "connected")
        self.netatmoStatusLabel = wx.StaticText(panel, label=status_label)
        # Translators: Accessible name of the Netatmo status label in the
        # Netatmo tab of the settings.
        self.netatmoStatusLabel.SetName(_("Netatmo connection status"))
        sizer.Add(self.netatmoStatusLabel, flag=wx.ALL, border=10)

        # Test button
        self.netatmoTestBtn = wx.Button(panel, label=_("&Test connection"))
        # Translators: Accessible name of the Netatmo test button in the
        # Netatmo tab of the settings.
        self.netatmoTestBtn.SetName(_("Test Netatmo connection"))
        self.netatmoTestBtn.Bind(wx.EVT_BUTTON, self.on_test_netatmo)
        sizer.Add(self.netatmoTestBtn, flag=wx.ALL, border=10)

        panel.SetSizer(sizer)

    # -------------------------------------------------------------------------
    # -
    # Tab: VeSync (Levoit, Cosori, Etekcity)
    # -------------------------------------------------------------------------
    # -
    def _create_vesync_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text in the VeSync tab.
        self._add_help_text(panel, sizer, _(
            "VeSync account credentials (e.g. Levoit, Cosori, "
            "Etekcity).\nCurrently supported: Levoit Core "
            "200S/300S/400S/500S/600S air purifiers and Levoit tower "
            "fans.\nData is stored encrypted locally on this computer."
        ))

        formSizer = wx.FlexGridSizer(cols=2, hgap=10, vgap=10)
        formSizer.AddGrowableCol(1)

        # Translators: Label of the email field for VeSync.
        emailLabel = wx.StaticText(panel, label=_("V&eSync email:"))
        self.vesyncEmailCtrl = wx.TextCtrl(
            panel, value=getattr(self.plugin, 'vesync_email', ''))
        # Translators: Accessible name of the VeSync email field in the VeSync
        # tab of the settings.
        self.vesyncEmailCtrl.SetName(_("VeSync email address"))
        formSizer.Add(emailLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.vesyncEmailCtrl, flag=wx.EXPAND)

        # Translators: Label of the password field for VeSync.
        passwordLabel = wx.StaticText(panel, label=self._password_label(
            _("VeSync pass&word:"),
            bool(getattr(self.plugin, 'vesync_password', ''))))
        self.vesyncPasswordCtrl = wx.TextCtrl(
            panel, value="", style=wx.TE_PASSWORD)
        self.vesyncPasswordCtrl.SetName(self._password_field_name(
            # Translators: Name of the password field in the VeSync tab of the
            # settings. The add-on appends to it whether a password is already
            # stored.
            _("VeSync password"),
            bool(getattr(self.plugin, 'vesync_password', ''))))
        formSizer.Add(passwordLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.vesyncPasswordCtrl, flag=wx.EXPAND)

        # Translators: Label of the country code field (ISO 3166-1 alpha-2).
        countryLabel = wx.StaticText(panel, label=_("Co&untry code (ISO):"))
        self.vesyncCountryCtrl = wx.TextCtrl(
            panel,
            value=getattr(self.plugin, 'vesync_country_code', 'DE') or 'DE')
        # Translators: Accessible name of the VeSync country field in the
        # VeSync tab of the settings.
        self.vesyncCountryCtrl.SetName(_("VeSync country code"))
        # Translators: Tooltip for the country code field.
        self.vesyncCountryCtrl.SetToolTip(_(
            "Two-letter country code (ISO 3166-1 alpha-2). Examples: DE, AT, "
            "CH, US, GB, FR. Automatically determines the VeSync server "
            "region (EU or US)."
        ))
        formSizer.Add(countryLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.vesyncCountryCtrl, flag=wx.EXPAND)

        # Translators: Label of the input field for the filter warning
        # threshold in percent.
        filterLabel = wx.StaticText(panel, label=_("&Filter warning threshold "
                                                   "(%):"))
        self.vesyncFilterThresholdCtrl = wx.TextCtrl(
            panel, value=str(getattr(self.plugin, 'vesync_filter_threshold', 15)))
        # Translators: Accessible name of the VeSync filter threshold field in
        # the VeSync tab of the settings.
        self.vesyncFilterThresholdCtrl.SetName(_("VeSync filter warning "
                                                 "threshold in percent"))
        # Translators: Tooltip for the filter warning threshold field.
        self.vesyncFilterThresholdCtrl.SetToolTip(_(
            "If an air purifier's remaining filter life drops to or below "
            "this percentage, a filter warning appears at the top of the "
            "device dialog and is announced once when crossing the threshold. "
            "Default: 15."
        ))
        formSizer.Add(filterLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.vesyncFilterThresholdCtrl, flag=wx.EXPAND)

        sizer.Add(formSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Translators: "Test VeSync connection" button.
        self.vesyncTestBtn = wx.Button(panel, label=_("&Test VeSync connection"))
        # Translators: Accessible name of the VeSync test button in the VeSync
        # tab of the settings.
        self.vesyncTestBtn.SetName(_("Test VeSync connection"))
        self.vesyncTestBtn.Bind(wx.EVT_BUTTON, self.on_test_vesync)
        sizer.Add(self.vesyncTestBtn, flag=wx.ALL, border=10)

        panel.SetSizer(sizer)

    # -------------------------------------------------------------------------
    # -
    # Tab: Cozytouch (Atlantic / Austria Email)
    # -------------------------------------------------------------------------
    # -
    def _create_cozytouch_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text in the Cozytouch tab. Leading line
        # marks the platform as experimental.
        self._add_help_text(panel, sizer, _(
            "EXPERIMENTAL: the Cozytouch integration is reverse-engineered "
            "and has so far only been tested with one hot water heat pump "
            "(Austria Email Revolution Evo 3).\nOther Cozytouch devices "
            "(radiators, air conditioners) may be detected or presented "
            "incorrectly; individual functions can stop working without "
            "warning.\n\nCozytouch account credentials (Atlantic group, e.g. "
            "Austria Email).\nSame credentials as in the Cozytouch app. Data "
            "is stored encrypted locally on this computer."
        ))

        formSizer = wx.FlexGridSizer(cols=2, hgap=10, vgap=10)
        formSizer.AddGrowableCol(1)

        # Translators: Label of the email field for Cozytouch.
        emailLabel = wx.StaticText(panel, label=_("Cozytouch &email:"))
        self.cozytouchEmailCtrl = wx.TextCtrl(
            panel, value=getattr(self.plugin, 'cozytouch_email', ''))
        # Translators: Accessible name of the Cozytouch email field in the
        # Cozytouch tab of the settings.
        self.cozytouchEmailCtrl.SetName(_("Cozytouch email address"))
        formSizer.Add(emailLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.cozytouchEmailCtrl, flag=wx.EXPAND)

        # Translators: Label of the password field for Cozytouch.
        passwordLabel = wx.StaticText(panel, label=self._password_label(
            _("Cozytouch pass&word:"),
            bool(getattr(self.plugin, 'cozytouch_password', ''))))
        self.cozytouchPasswordCtrl = wx.TextCtrl(
            panel, value="", style=wx.TE_PASSWORD)
        self.cozytouchPasswordCtrl.SetName(self._password_field_name(
            # Translators: Name of the password field in the Cozytouch tab of
            # the settings. The add-on appends to it whether a password is
            # already stored.
            _("Cozytouch password"),
            bool(getattr(self.plugin, 'cozytouch_password', ''))))
        formSizer.Add(passwordLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.cozytouchPasswordCtrl, flag=wx.EXPAND)

        # Translators: Label for the optional rated capacity of the hot water
        # tank.
        capacityLabel = wx.StaticText(panel, label=_("&Rated capacity "
                                                     "(liters, 0 = off):"))
        self.cozytouchCapacityCtrl = wx.TextCtrl(
            panel, value=str(getattr(self.plugin, 'cozytouch_capacity_liters', 0) or 0))
        # Translators: Accessible name of the Cozytouch capacity field in the
        # Cozytouch tab of the settings.
        self.cozytouchCapacityCtrl.SetName(_("Rated capacity of the hot water "
                                             "tank in liters"))
        # Translators: Tooltip for the rated capacity field.
        self.cozytouchCapacityCtrl.SetToolTip(_(
            "Total rated tank capacity in liters (e.g. 300). Used to estimate "
            "an approximate liter amount from the hot water percentage. 0 = "
            "no liter display."
        ))
        formSizer.Add(capacityLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.cozytouchCapacityCtrl, flag=wx.EXPAND)

        sizer.Add(formSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Translators: "Test Cozytouch connection" button.
        self.cozytouchTestBtn = wx.Button(panel, label=_("&Test Cozytouch "
                                                         "connection"))
        # Translators: Accessible name of the Cozytouch test button in the
        # Cozytouch tab of the settings.
        self.cozytouchTestBtn.SetName(_("Test Cozytouch connection"))
        self.cozytouchTestBtn.Bind(wx.EVT_BUTTON, self.on_test_cozytouch)
        sizer.Add(self.cozytouchTestBtn, flag=wx.ALL, border=10)

        panel.SetSizer(sizer)

    # -------------------------------------------------------------------------
    # -
    # Tab: Petlibro (feeders and water fountains)
    # -------------------------------------------------------------------------
    # -
    def _create_petlibro_tab(self, panel):
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text in the Petlibro tab. The account note
        # matters: Petlibro allows one sign-in per account at a time.
        self._add_help_text(panel, sizer, _(
            "EXPERIMENTAL: the Petlibro integration uses the cloud of the "
            "Petlibro app as the community has worked it out. Tested with the "
            "Air Smart Feeder (PLAF108) and the Dockstream 2 Cordless water "
            "fountain (PLWF116).\n\nImportant: Petlibro allows only one "
            "sign-in per account at a time. Signing in here signs the "
            "Petlibro app on the phone out of the same account. Recommended: "
            "a second Petlibro account, created in the app, to which the "
            "devices are shared from the main account - that second account "
            "belongs here.\nData is stored encrypted locally on this "
            "computer."
        ))

        formSizer = wx.FlexGridSizer(cols=2, hgap=10, vgap=10)
        formSizer.AddGrowableCol(1)

        # Translators: Label of the email field for Petlibro.
        emailLabel = wx.StaticText(panel, label=_("Petlibro &email:"))
        self.petlibroEmailCtrl = wx.TextCtrl(
            panel, value=getattr(self.plugin, 'petlibro_email', ''))
        # Translators: Accessible name of the Petlibro email field.
        self.petlibroEmailCtrl.SetName(_("Petlibro email address"))
        formSizer.Add(emailLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.petlibroEmailCtrl, flag=wx.EXPAND)

        # Translators: Label of the password field for Petlibro.
        passwordLabel = wx.StaticText(panel, label=self._password_label(
            _("Petlibro pass&word:"),
            bool(getattr(self.plugin, 'petlibro_password', ''))))
        self.petlibroPasswordCtrl = wx.TextCtrl(
            panel, value="", style=wx.TE_PASSWORD)
        self.petlibroPasswordCtrl.SetName(self._password_field_name(
            # Translators: Name of the password field in the Petlibro tab. The
            # add-on appends to it whether a password is already stored.
            _("Petlibro password"),
            bool(getattr(self.plugin, 'petlibro_password', ''))))
        formSizer.Add(passwordLabel, flag=wx.ALIGN_CENTER_VERTICAL)
        formSizer.Add(self.petlibroPasswordCtrl, flag=wx.EXPAND)

        sizer.Add(formSizer, flag=wx.EXPAND | wx.ALL, border=10)

        # Translators: "Test Petlibro connection" button.
        self.petlibroTestBtn = wx.Button(panel, label=_("&Test Petlibro "
                                                        "connection"))
        # Translators: Accessible name of the Petlibro test button.
        self.petlibroTestBtn.SetName(_("Test Petlibro connection"))
        self.petlibroTestBtn.Bind(wx.EVT_BUTTON, self.on_test_petlibro)
        sizer.Add(self.petlibroTestBtn, flag=wx.ALL, border=10)

        panel.SetSizer(sizer)

    # -------------------------------------------------------------------------
    # -
    # Tab: Notifications (dynamic, depends on the enabled platforms)
    # -------------------------------------------------------------------------
    # -
    def _create_notifications_tab(self, panel):
        """Builds the notifications tab.

        Also called again on a platform toggle (General tab) so disabled
        platforms immediately show the hint text instead of the checkboxes.
        self._notify_checkboxes is reset in the process.
        """
        sizer = wx.BoxSizer(wx.VERTICAL)

        # Translators: Explanatory text at the top of the notifications tab.
        self._add_help_text(panel, sizer, _(
            "Sets which external changes NVDA announces, and which faults. "
            "The choice applies to all devices of that platform.\nNote: only "
            "sections for platforms enabled in the \"General\" tab are shown "
            "as active."
        ))

        # The master switch over everything below, and it sits here rather
        # than on the Meross tab where it used to: it is a notification
        # setting, and it belongs with the notification settings.
        #
        # Deliberately NOT inside the Meross box, even though its old label
        # named Meross. It gates the external-change announcements of every
        # platform - Meross, Netatmo, VeSync and Cozytouch alike - and a
        # switch of that reach inside one platform's box would say the
        # opposite of what it does.
        # Translators: Master switch in the notifications tab.
        self.announceExternalCheckbox = wx.CheckBox(panel, label=_(
            "&Announce external changes at all (Alexa, the manufacturer app, "
            "a switch on the device)"
        ))
        self.announceExternalCheckbox.SetValue(
            getattr(self.plugin, 'announce_external_changes', True))
        # Translators: Tooltip explanation of the external changes checkbox.
        self.announceExternalCheckbox.SetToolTip(_(
            "Off, and nothing below is announced, whichever platform it "
            "belongs to. On, and the settings below decide what is worth "
            "hearing."
        ))
        sizer.Add(self.announceExternalCheckbox,
                  flag=wx.LEFT | wx.RIGHT | wx.BOTTOM, border=10)

        self._notify_checkboxes = {}

        def add_section(box_label, platform_short, items, platform_active):
            """Adds a platform box with checkboxes or a hint.

            Args:
                box_label: label of the StaticBox (e.g. "Meross").
                platform_short: short platform name for the disabled hint.
                items: list of (attr_name, label, default) tuples.
                platform_active: True if the platform is enabled.
            """
            box = wx.StaticBox(panel, label=box_label)
            box_sizer = wx.StaticBoxSizer(box, wx.VERTICAL)
            if not platform_active:
                # Translators: Note in the notifications tab that a disabled
                # platform offers no configurable notifications. {name} =
                # platform name (Meross / Netatmo / VeSync).
                hint = wx.StaticText(panel, label=_(
                    "{name} is not enabled. Enable the platform in the "
                    "\"General\" tab to configure its notifications."
                ).format(name=platform_short))
                box_sizer.Add(hint, flag=wx.ALL, border=5)
            else:
                for attr_name, label, default in items:
                    cb = wx.CheckBox(panel, label=label)
                    cb.SetValue(_as_bool(
                        getattr(self.plugin, attr_name, default), default))
                    box_sizer.Add(cb, flag=wx.ALL, border=4)
                    self._notify_checkboxes[attr_name] = cb
            sizer.Add(box_sizer, flag=wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, border=10)

        # Faults, above the platforms: they are not tied to one of them,
        # and they are not external changes - the master switch above does not
        # gate them. Whatever is switched off here is still recorded and can
        # be read in the platform status (Ctrl+P in the device menu); off
        # means "do not interrupt me", not "do not keep track".
        add_section(
            # Translators: Box in the notifications tab for faults of a
            # platform (unreachable, answering only in part, back again).
            _("Faults"),
            "",
            [
                ('notify_faults',
                 # Translators: Notification option: announce faults at all.
                 _("Announce faults of a platform at all"),
                 True),
                ('notify_fault_unreachable',
                 # Translators: Notification option: a platform does not
                 # answer at all.
                 _("Announce when a platform is no longer reachable"),
                 True),
                ('notify_fault_partial',
                 # Translators: Notification option: only a part of a platform
                 # answers, e.g. the Netatmo weather station but not the
                 # heating.
                 _("Announce when only a part of a platform answers (e.g. the "
                   "Netatmo weather station)"),
                 True),
                ('notify_fault_recovered',
                 # Translators: Notification option: a platform answers again.
                 _("Announce when a platform is reachable again"),
                 True),
            ],
            True,
        )

        # Meross
        add_section(
            "Meross",
            "Meross",
            [
                ('notify_meross_toggle',
                 # Translators: Notification option: announce Meross on/off
                 # switching.
                 _("Announce on/off switching (Alexa, Meross app, ...)"),
                 True),
                ('notify_meross_water',
                 # Translators: Notification option: announce the water sensor
                 # alarm.
                 _("Announce water alarm of the water sensors"),
                 True),
            ],
            self.chkMeross.GetValue(),
        )

        # Netatmo
        add_section(
            "Netatmo",
            "Netatmo",
            [
                ('notify_netatmo_mode',
                 # Translators: Announce Netatmo heating mode changes.
                 _("Announce heating mode changes (schedule / away / frost "
                   "guard)"),
                 True),
                ('notify_netatmo_setpoint',
                 # Translators: Announce Netatmo target temperature changes.
                 _("Announce target temperature changes"),
                 True),
                ('notify_netatmo_boiler',
                 # Translators: Announce Netatmo heating start/stop.
                 _("Announce heating start and stop (boiler status)"),
                 True),
                ('notify_netatmo_open_window',
                 # Translators: Announce Netatmo "open window" detection.
                 _("Announce open window detection"),
                 True),
                ('notify_netatmo_anticipation',
                 # Translators: Announce Netatmo pre-heating (default: off).
                 _("Announce pre-heating (may occur frequently)"),
                 False),
            ],
            self.chkNetatmo.GetValue(),
        )

        # VeSync
        add_section(
            "VeSync (Levoit)",
            "VeSync",
            [
                ('notify_vesync_toggle',
                 # Translators: Announce VeSync on/off switching.
                 _("Announce on/off switching"),
                 True),
                ('notify_vesync_mode',
                 # Translators: Announce VeSync mode changes.
                 _("Announce mode changes (auto / manual / sleep / ...)"),
                 True),
                ('notify_vesync_fan_speed',
                 # Translators: Announce VeSync fan level changes.
                 _("Announce fan speed changes"),
                 True),
                ('notify_vesync_air_quality',
                 # Translators: Announce VeSync air quality changes.
                 _("Announce air quality changes (air purifiers)"),
                 True),
                ('notify_vesync_filter',
                 # Translators: Announce the VeSync filter life warning.
                 _("Announce filter life warnings"),
                 True),
                ('notify_vesync_cook',
                 # Translators: Announce the cooking state of an air fryer
                 # (started, paused, finished).
                 _("Announce the cooking state of air fryers "
                   "(running / paused / finished)"),
                 True),
            ],
            self.chkVesync.GetValue(),
        )

        # Cozytouch (Atlantic / Austria Email)
        add_section(
            # Translators: Group box for the Cozytouch notifications. Brand
            # name plus the experimental marker.
            _("Cozytouch (experimental)"),
            "Cozytouch",
            [
                ('notify_cozytouch_power',
                 # Translators: Announce Cozytouch hot water operation on/off.
                 _("Announce on/off switching (hot water operation)"),
                 True),
                ('notify_cozytouch_temp',
                 # Translators: Announce Cozytouch target temperature changes.
                 _("Announce target temperature changes"),
                 True),
                ('notify_cozytouch_mode',
                 # Translators: Announce Cozytouch heating mode changes.
                 _("Announce heating mode changes (manual / Eco+ / program)"),
                 True),
                ('notify_cozytouch_boost',
                 # Translators: Announce Cozytouch boost switching.
                 _("Announce boost on/off"),
                 True),
                ('notify_cozytouch_away',
                 # Translators: Announce the Cozytouch away mode.
                 _("Announce away mode on/off"),
                 True),
            ],
            self.chkCozytouch.GetValue(),
        )

        # Petlibro (feeders and water fountains)
        add_section(
            # Translators: Group box for the Petlibro notifications. Brand
            # name plus the experimental marker.
            _("Petlibro (experimental)"),
            "Petlibro",
            [
                ('notify_petlibro_feed_failed',
                 # Translators: Petlibro notification option.
                 _("Announce failed feedings and faults of the device"),
                 True),
                ('notify_petlibro_feed_external',
                 # Translators: Petlibro notification option: food given from
                 # the app or with the button on the feeder.
                 _("Announce feedings started elsewhere (app, button on the "
                   "feeder)"),
                 True),
                ('notify_petlibro_feed_planned',
                 # Translators: Petlibro notification option (default: off).
                 _("Announce every planned meal (several times a day)"),
                 False),
                ('notify_petlibro_food_low',
                 # Translators: Petlibro notification option.
                 _("Announce when the food runs low"),
                 True),
                ('notify_petlibro_water_low',
                 # Translators: Petlibro notification option.
                 _("Announce when the water of a fountain runs low"),
                 True),
                ('notify_petlibro_maintenance',
                 # Translators: Petlibro notification option.
                 _("Announce when desiccant, filter or cleaning are due"),
                 True),
                ('notify_petlibro_battery',
                 # Translators: Petlibro notification option.
                 _("Announce a low battery"),
                 True),
                ('notify_petlibro_connection',
                 # Translators: Petlibro notification option.
                 _("Announce when a device goes offline or comes back"),
                 True),
                ('notify_petlibro_settings',
                 # Translators: Petlibro notification option: settings
                 # changed in the app.
                 _("Announce settings changed elsewhere (feeding plan, water "
                   "mode, light)"),
                 True),
            ],
            self.chkPetlibro.GetValue(),
        )

        panel.SetSizer(sizer)
        # The scroll range follows the content (see _create_ui).
        panel.FitInside()

    # =========================================================================
    # =
    # Event handlers
    # =========================================================================
    # =
    def on_test_meross(self, event):
        """Tests the Meross connection."""
        email = self.merossEmailCtrl.GetValue().strip()
        password = self._effective_secret(self.merossPasswordCtrl, self.plugin.password)

        if not email or not password:
            # Translators: Validation error in the Meross tab.
            self._set_status(_("Please enter Meross email and password"), error=True)
            # Translators: Spoken message during the connection test in the
            # settings.
            ui.message(_("Please enter email and password"))
            return

        def test_task(_email, _password):
            try:
                # Translators: Status while the connection test is running.
                self._safe_call_after(self._set_status, _("Testing Meross "
                                                          "connection..."))
                self._safe_call_after(self._safe_button_disable, self.merossTestBtn)
                # Translators: Speech output during the connection test.
                self._safe_call_after(ui.message, _("Connecting to Meross..."))

                from .meross_api import MerossAPI

                api = MerossAPI()
                try:
                    api.login(_email, _password)
                finally:
                    _password = None

                # The test session is closed whatever the device list does:
                # a get_devices() that raised used to leave its event loop
                # thread and its MQTT connection running until NVDA ended.
                try:
                    self._safe_call_after(ui.message, _("Loading devices..."))
                    devices = api.get_devices()
                finally:
                    api.logout()

                self._safe_call_after(
                    self._set_status,
                    # Translators: Success message of the Meross connection
                    # test. {devices} = number of devices, e.g. "3 devices".
                    _("Meross: connected – {devices}").format(
                        devices=_device_count(len(devices))),
                    error=False,
                )
                self._safe_call_after(self._auto_enable_platform, self.chkMeross, "Meross")

            except Exception as e:
                log_failure("Meross connection test failed", e)
                error_msg = str(e)[:100]
                self._safe_call_after(
                    self._set_status,
                    # Translators: Error message of the Meross connection test.
                    # {error}=detail.
                    _("Meross error: {error}").format(error=error_msg), error=True)
                self._safe_call_after(
                    ui.message,
                    _("Meross error: {error}").format(error=error_msg))
            finally:
                _password = None
                self._safe_call_after(self._safe_button_enable, self.merossTestBtn)

        threading.Thread(target=test_task, args=(email, password), daemon=True).start()
        # Release the local password in the outer scope
        password = None
        del password

    def on_connect_netatmo(self, event):
        """Starts the Netatmo OAuth2 flow."""
        client_id = self.netatmoIdCtrl.GetValue().strip()
        client_secret = self._effective_secret(
            self.netatmoSecretCtrl, getattr(self.plugin, 'netatmo_client_secret', ''))
        # A second press while the browser is being waited for ends that
        # wait: the callback server would otherwise hold its port for two
        # minutes, and a new attempt in that time found it in use.
        if self._oauth_cancel is not None:
            self._cancel_oauth()
            return
        # Read the port on the main thread (wx controls are not thread-safe);
        # pass it on to the OAuth flow in the background thread. Nothing is
        # written to the plugin here: what the authorisation brings is kept
        # in the dialog and saved with everything else (see _commit), so a
        # dialog left with Cancel leaves the plugin as it was.
        redirect_port = self.netatmoPortCtrl.GetValue()

        if not client_id or not client_secret:
            # Translators: Validation error in the Netatmo OAuth2 tab.
            self._set_status(_("Please enter Netatmo client ID and secret"), error=True)
            # Translators: Spoken message during the Netatmo authorisation in
            # the settings.
            ui.message(_("Please enter client ID and secret"))
            return

        # Confirmation dialog before redirecting to the browser. Escape
        # cancels - protects against accidentally opening the browser.
        # Continue stays preselected: the button that led here was pressed
        # on purpose.
        confirmed = confirm(
            self,
            # Translators: Confirmation dialog before the OAuth2 browser flow.
            _("The Netatmo sign-in now opens in the browser.\n\nSign in there "
              "and authorize the app.\nAfter authorization the redirect "
              "happens automatically.\n\nContinue?"),
            # Translators: Title of the OAuth2 confirmation dialog.
            _("Netatmo authorization"),
            # Translators: "Continue" button in the OAuth2 confirmation dialog.
            _("C&ontinue"),
            # Translators: "Cancel" button in the OAuth2 confirmation dialog.
            _("&Cancel"),
            icon=wx.ICON_INFORMATION, cancel_default=False)

        if not confirmed:
            # Translators: Announcement when the user cancels the OAuth2 flow.
            ui.message(_("Netatmo connection cancelled"))
            return

        cancel = threading.Event()
        self._oauth_cancel = cancel
        # Translators: Label of the Netatmo connect button while the
        # authorisation in the browser is being waited for - pressing it
        # ends the wait.
        self.netatmoConnectBtn.SetLabel(_("Cancel Netatmo auth&orization"))

        def oauth_task():
            try:
                self._safe_call_after(
                    self._set_status,
                    # Translators: Status while the browser is opened for
                    # OAuth2.
                    _("Opening browser for Netatmo authorization..."),
                )
                # Translators: Spoken message during the Netatmo authorisation
                # in the settings.
                self._safe_call_after(ui.message, _(
                    "Opening browser. Please sign in to Netatmo and authorize."))

                from .netatmo_api import NetatmoAPI

                api = NetatmoAPI(client_id, client_secret, redirect_port=redirect_port)
                api.start_oauth_flow(timeout=120, cancel_event=cancel)
                if cancel.is_set() or self._is_destroyed:
                    return

                # Kept in the dialog, with the client ID they were issued
                # to. Written straight into the plugin they were wiped again
                # by the save that followed: _commit took a client ID typed
                # in this dialog for a change of the app registration and
                # discarded "the old app's" tokens - the ones just granted.
                # And after a Cancel they stayed in the plugin beside the
                # old client ID, to be written out by the next save.
                self._oauth_result = (client_id, api.get_tokens())

                # Translators: Spoken message during the Netatmo authorisation
                # in the settings.
                self._safe_call_after(self._set_status, _("Netatmo: connected"), error=False)
                self._safe_call_after(self.netatmoStatusLabel.SetLabel, _("Status: "
                                                                          "connected"))
                self._safe_call_after(self._auto_enable_platform, self.chkNetatmo, "Netatmo")
                # Translators: Spoken message during the Netatmo authorisation
                # in the settings.
                self._safe_call_after(ui.message, _("Netatmo connected"))

            except Exception as e:
                if cancel.is_set():
                    # Ended on purpose - by the button or by closing the
                    # dialog. Not a failure, and nothing for the log.
                    self._safe_call_after(
                        self._set_status,
                        # Translators: Announcement when the user cancels the
                        # OAuth2 flow.
                        _("Netatmo connection cancelled"), error=False)
                    return
                log_failure("Netatmo OAuth failed", e)
                error_msg = str(e)[:100]
                self._safe_call_after(
                    self._set_status,
                    # Translators: Status line of the settings dialog after a
                    # failed Netatmo query.
                    _("Netatmo error: {error}").format(error=error_msg), error=True)
                self._safe_call_after(
                    ui.message,
                    # Translators: Speech output on OAuth2 error.
                    _("Netatmo: connection failed – {error}").format(error=error_msg))
            finally:
                self._safe_call_after(self._oauth_finished, cancel)

        threading.Thread(target=oauth_task, daemon=True).start()

    def _oauth_finished(self, cancel):
        """Gives the connect button its label back (wx thread)."""
        if self._oauth_cancel is cancel:
            self._oauth_cancel = None
        try:
            # Translators: Button starts the OAuth2 flow in the browser.
            self.netatmoConnectBtn.SetLabel(_("Connect to Netatmo (&OAuth2)"))
        except RuntimeError:
            pass

    def on_test_netatmo(self, event):
        """Tests the Netatmo connection with the existing tokens."""
        client_id = self.netatmoIdCtrl.GetValue().strip()
        client_secret = self._effective_secret(
            self.netatmoSecretCtrl, getattr(self.plugin, 'netatmo_client_secret', ''))
        # An authorisation granted in this dialog is what gets tested: it is
        # what a save will store. The running session knows nothing of it
        # yet - after tokens that had expired it has none at all, and the
        # test used to answer "not authorised" right after a successful
        # connect.
        fresh = self._oauth_result
        if fresh is not None and fresh[0] != client_id:
            fresh = None

        if not fresh and not getattr(self.plugin, 'netatmo_access_token', ''):
            # Translators: Validation hint: not yet connected via OAuth2.
            self._set_status(_("Please connect to Netatmo first"), error=True)
            # Translators: Spoken message during the connection test in the
            # settings.
            ui.message(_("Please connect to Netatmo first (OAuth2)"))
            return

        def _keep_renewed(tokens):
            # A renewal during the test rotates the refresh token; the one
            # held for the save has to follow.
            if tokens.get('refresh_token'):
                self._oauth_result = (client_id, tokens)

        def test_task():
            try:
                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(self._set_status, _("Testing Netatmo "
                                                          "connection..."))
                self._safe_call_after(self._safe_button_disable, self.netatmoTestBtn)
                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(ui.message, _("Testing Netatmo..."))

                from .netatmo_api import NetatmoAPI

                # The test can renew the token, and Netatmo rotates refresh
                # tokens. A second API object beside the running one renewed
                # on its own: the stored token was updated, the running
                # session kept the old refresh token, failed with it at its
                # next renewal and discarded the authorisation - a new
                # approval in the browser. With the stored client data the
                # running session itself is tested: one object, one lock
                # around the renewal.
                same_app = (client_id == getattr(self.plugin, 'netatmo_client_id', '')
                            and client_secret == getattr(
                                self.plugin, 'netatmo_client_secret', ''))
                running = self.plugin.netatmo_api
                if fresh:
                    api = NetatmoAPI(client_id, client_secret)
                    api.set_tokens(fresh[1]['access_token'],
                                   fresh[1]['refresh_token'],
                                   fresh[1]['token_expiry'])
                    api.set_token_update_callback(_keep_renewed)
                elif (same_app and running is not None
                        and getattr(running, 'client_id', None) == client_id):
                    api = running
                else:
                    api = NetatmoAPI(client_id, client_secret)
                    api.set_tokens(
                        self.plugin.netatmo_access_token,
                        self.plugin.netatmo_refresh_token,
                        getattr(self.plugin, 'netatmo_token_expiry', 0),
                    )
                    # Only tokens of the stored app registration are kept. A
                    # test with client data typed but not saved yet must not
                    # write - least of all the empty tokens a refused renewal
                    # leaves behind - over the ones that still work.
                    if same_app:
                        api.set_token_update_callback(
                            self.plugin._on_netatmo_tokens_renewed)

                devices = api.get_devices()

                self._safe_call_after(
                    self._set_status,
                    # Translators: Spoken message during the connection test in
                    # the settings. {devices} = number of devices, e.g. "3
                    # devices".
                    _("Netatmo: {devices} found").format(
                        devices=_device_count(len(devices))),
                    error=False)
                self._safe_call_after(self._auto_enable_platform, self.chkNetatmo, "Netatmo")
                self._safe_call_after(
                    ui.message,
                    # Translators: Spoken message during the connection test in
                    # the settings. {devices} = number of devices, e.g. "3
                    # devices".
                    _("Netatmo: {devices}").format(
                        devices=_device_count(len(devices))))

            except Exception as e:
                log_failure("Netatmo test failed", e)
                error_msg = str(e)[:100]
                self._safe_call_after(
                    self._set_status,
                    _("Netatmo error: {error}").format(error=error_msg), error=True)
                self._safe_call_after(
                    ui.message,
                    _("Netatmo error: {error}").format(error=error_msg))
            finally:
                self._safe_call_after(self._safe_button_enable, self.netatmoTestBtn)

        threading.Thread(target=test_task, daemon=True).start()

    def on_test_vesync(self, event):
        """Tests the VeSync connection."""
        email = self.vesyncEmailCtrl.GetValue().strip()
        password = self._effective_secret(
            self.vesyncPasswordCtrl, getattr(self.plugin, 'vesync_password', ''))
        country = (self.vesyncCountryCtrl.GetValue() or "DE").strip().upper()

        if not email or not password:
            # Translators: Validation error in the VeSync tab.
            self._set_status(_("Please enter VeSync email and password"), error=True)
            ui.message(_("Please enter email and password"))
            return

        if len(country) != 2:
            # Translators: Validation error for the country code (must be 2
            # letters).
            self._set_status(_("Country code must be two letters (e.g. DE)"), error=True)
            # Translators: Spoken message during the connection test in the
            # settings.
            ui.message(_("Invalid country code"))
            return

        def test_task(_email, _password, _country):
            try:
                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(self._set_status, _("Testing VeSync "
                                                          "connection..."))
                self._safe_call_after(self._safe_button_disable, self.vesyncTestBtn)
                # Translators: Speech output during the connection test.
                self._safe_call_after(ui.message, _("Connecting to VeSync..."))

                from .vesync_api import VeSyncAPI

                api = VeSyncAPI(country_code=_country)
                try:
                    api.login(_email, _password)
                finally:
                    _password = None

                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(ui.message, _("Loading VeSync devices..."))
                devices = api.get_devices()

                # Save the tokens even without an OK click so the login works
                # faster
                creds = api.get_credentials()
                if creds["token"] and creds["account_id"]:
                    self.plugin.vesync_token = creds["token"]
                    self.plugin.vesync_account_id = creds["account_id"]
                    self.plugin.vesync_country_code = creds["country_code"]
                    self.plugin.vesync_region = creds["region"]
                supported, total, unsupported = api.device_summary()

                # Devices that are shown but not yet operated: ask them, once,
                # which status calls they answer. Only with debug logging on -
                # somebody who set that level and pressed "Test" is
                # diagnosing; for everyone else these would be a handful of
                # pointless round trips on every test.
                import logging
                if log.isEnabledFor(logging.DEBUG):
                    for dev in devices:
                        if dev.get_status_method() is not None:
                            continue
                        self._safe_call_after(
                            self._set_status,
                            # Translators: Status while an unsupported device
                            # is asked what it reports. {name} = device name.
                            _("Asking {name} what it reports...").format(
                                name=dev.name))
                        api.probe_status_methods(dev)
                api.logout()

                # An account whose devices are all of an unknown type used to
                # come out as "0 devices" - which is what a wrong password
                # looks like too, and sends the reader off hunting in the
                # wrong place. Naming the count and the model says what
                # actually happened.
                if unsupported:
                    # Translators: Result of the connection test when the
                    # account holds devices the add-on does not support.
                    # {supported} = number of supported devices, {devices} =
                    # all devices of the account, e.g. "3 devices", {types} =
                    # model designations, comma separated.
                    message = _("VeSync: connected – {supported} of {devices} "
                                "supported. Not shown: {types}").format(
                        supported=supported, devices=_device_count(total),
                        types=", ".join(unsupported))
                else:
                    # Translators: Spoken message during the connection test in
                    # the settings. {devices} = number of devices, e.g. "3
                    # devices".
                    message = _("VeSync: connected – {devices}").format(
                        devices=_device_count(len(devices)))
                # _set_status speaks the text itself; a second ui.message
                # said the same thing again right afterwards.
                self._safe_call_after(self._set_status, message, error=False)
                self._safe_call_after(self._auto_enable_platform, self.chkVesync, "VeSync")

            except Exception as e:
                log_failure("VeSync connection test failed", e)
                error_msg = str(e)[:100]
                self._safe_call_after(
                    self._set_status,
                    _("VeSync error: {error}").format(error=error_msg), error=True)
                self._safe_call_after(
                    ui.message,
                    _("VeSync error: {error}").format(error=error_msg))
            finally:
                _password = None
                self._safe_call_after(self._safe_button_enable, self.vesyncTestBtn)

        threading.Thread(target=test_task, args=(email, password, country), daemon=True).start()
        password = None
        del password

    def on_test_cozytouch(self, event):
        """Tests the Cozytouch connection."""
        email = self.cozytouchEmailCtrl.GetValue().strip()
        password = self._effective_secret(
            self.cozytouchPasswordCtrl, getattr(self.plugin, 'cozytouch_password', ''))

        if not email or not password:
            # Translators: Validation error in the Cozytouch tab.
            self._set_status(_("Please enter Cozytouch email and password"), error=True)
            ui.message(_("Please enter email and password"))
            return

        def test_task(_email, _password):
            try:
                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(self._set_status, _("Testing Cozytouch "
                                                          "connection..."))
                self._safe_call_after(self._safe_button_disable, self.cozytouchTestBtn)
                # Translators: Speech output during the connection test.
                self._safe_call_after(ui.message, _("Connecting to "
                                                    "Cozytouch..."))

                from .cozytouch_api import CozytouchAPI

                api = CozytouchAPI()
                try:
                    api.login(_email, _password)
                finally:
                    _password = None

                # Translators: Spoken message during the connection test in the
                # settings.
                self._safe_call_after(ui.message, _("Loading Cozytouch "
                                                    "devices..."))
                devices = api.get_devices()

                # Save the token even without an OK click so the login works
                # faster
                creds = api.get_credentials()
                if creds.get("token"):
                    self.plugin.cozytouch_token = creds["token"]
                api.logout()

                self._safe_call_after(
                    self._set_status,
                    # Translators: Spoken message during the connection test in
                    # the settings. {devices} = number of devices, e.g. "3
                    # devices".
                    _("Cozytouch: connected – {devices}").format(
                        devices=_device_count(len(devices))),
                    error=False,
                )
                self._safe_call_after(self._auto_enable_platform, self.chkCozytouch, "Cozytouch")

            except Exception as e:
                log_failure("Cozytouch connection test failed", e)
                error_msg = str(e)[:100]
                self._safe_call_after(
                    self._set_status,
                    _("Cozytouch error: {error}").format(error=error_msg), error=True)
                self._safe_call_after(
                    ui.message,
                    _("Cozytouch error: {error}").format(error=error_msg))
            finally:
                _password = None
                self._safe_call_after(self._safe_button_enable, self.cozytouchTestBtn)

        threading.Thread(target=test_task, args=(email, password), daemon=True).start()
        password = None
        del password

    def on_test_petlibro(self, event):
        """Tests the Petlibro connection."""
        email = self.petlibroEmailCtrl.GetValue().strip()
        password = self._effective_secret(
            self.petlibroPasswordCtrl, getattr(self.plugin, 'petlibro_password', ''))

        if not email or not password:
            # Translators: Validation error in the Petlibro tab.
            self._set_status(_("Please enter Petlibro email and password"), error=True)
            ui.message(_("Please enter email and password"))
            return

        def test_task(_email, _password):
            try:
                # Translators: Status while the Petlibro connection test runs.
                self._safe_call_after(self._set_status, _("Testing Petlibro "
                                                          "connection..."))
                self._safe_call_after(self._safe_button_disable, self.petlibroTestBtn)
                from .petlibro_api import PetlibroAPI
                api = PetlibroAPI()
                try:
                    api.login(_email, _password)
                finally:
                    _password = None
                devices = api.fetch_device_list()
                # The new token replaces the running session's one: a login
                # ends every other session of the account, that one too.
                creds = api.get_credentials()
                if creds.get("token"):
                    self.plugin.petlibro_token = creds["token"]
                    if self.plugin.petlibro_api is not None:
                        self.plugin.petlibro_api.set_credentials(creds["token"])
                api.logout()
                self._safe_call_after(
                    self._set_status,
                    # Translators: Success message of the Petlibro connection
                    # test. {devices} = number of devices, e.g. "3 devices".
                    _("Petlibro: connected – {devices}").format(
                        devices=_device_count(len(devices))),
                    error=False,
                )
                self._safe_call_after(self._auto_enable_platform, self.chkPetlibro, "Petlibro")
            except Exception as e:
                log_failure("Petlibro connection test failed", e)
                error_msg = str(e)[:120]
                self._safe_call_after(
                    self._set_status,
                    # Translators: Error message of the Petlibro connection
                    # test. {error} = detail.
                    _("Petlibro error: {error}").format(error=error_msg), error=True)
            finally:
                _password = None
                self._safe_call_after(self._safe_button_enable, self.petlibroTestBtn)

        threading.Thread(target=test_task, args=(email, password), daemon=True).start()
        password = None
        del password

    # =========================================================================
    # =
    # Save
    # =========================================================================
    # =
    def on_ok(self, event):
        """Saves all settings."""
        self._enable_platforms_with_new_credentials()
        # Meross validation
        email = self.merossEmailCtrl.GetValue().strip()
        # Empty password field = keep the stored password (the fields are
        # no longer filled with the plain text on opening).
        password = self._effective_secret(self.merossPasswordCtrl, self.plugin.password)
        use_meross = self.chkMeross.GetValue()

        if use_meross:
            if not email:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Meross: please enter an email address"),
                    'meross', self.merossEmailCtrl)
                return

            if not _EMAIL_PATTERN.match(email):
                # Translators: Validation error for invalid email syntax.
                self._validation_error(
                    _("Invalid email address"),
                    'meross', self.merossEmailCtrl)
                return

            if not password:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Meross: please enter a password"),
                    'meross', self.merossPasswordCtrl)
                return

            if len(password) < 6:
                # Translators: Validation error for a too short password.
                self._validation_error(
                    _("Password too short (min. 6 characters)"),
                    'meross', self.merossPasswordCtrl)
                return

        # Netatmo validation
        use_netatmo = self.chkNetatmo.GetValue()
        netatmo_client_id = self.netatmoIdCtrl.GetValue().strip()
        netatmo_client_secret = self._effective_secret(
            self.netatmoSecretCtrl, getattr(self.plugin, 'netatmo_client_secret', ''))

        if use_netatmo and (not netatmo_client_id or not netatmo_client_secret):
            # Translators: Status line of the settings dialog. It is spoken and
            # stays readable, so it is a sentence of its own.
            self._validation_error(
                _("Netatmo: please enter client ID and secret"),
                'netatmo', self.netatmoIdCtrl)
            return

        # VeSync validation
        use_vesync = self.chkVesync.GetValue()
        vesync_email = self.vesyncEmailCtrl.GetValue().strip()
        vesync_password = self._effective_secret(
            self.vesyncPasswordCtrl, getattr(self.plugin, 'vesync_password', ''))
        vesync_country = (self.vesyncCountryCtrl.GetValue() or "DE").strip().upper()

        if use_vesync:
            if not vesync_email:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("VeSync: please enter an email address"),
                    'vesync', self.vesyncEmailCtrl)
                return

            if not _EMAIL_PATTERN.match(vesync_email):
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("VeSync: invalid email address"),
                    'vesync', self.vesyncEmailCtrl)
                return

            if not vesync_password:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("VeSync: please enter a password"),
                    'vesync', self.vesyncPasswordCtrl)
                return

            if len(vesync_country) != 2 or not vesync_country.isalpha():
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("VeSync: country code must be two letters"),
                    'vesync', self.vesyncCountryCtrl)
                return

        # Cozytouch validation
        use_cozytouch = self.chkCozytouch.GetValue()
        cozytouch_email = self.cozytouchEmailCtrl.GetValue().strip()
        cozytouch_password = self._effective_secret(
            self.cozytouchPasswordCtrl, getattr(self.plugin, 'cozytouch_password', ''))

        if use_cozytouch:
            if not cozytouch_email or not _EMAIL_PATTERN.match(cozytouch_email):
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Cozytouch: invalid email address"),
                    'cozytouch', self.cozytouchEmailCtrl)
                return
            if not cozytouch_password:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Cozytouch: please enter a password"),
                    'cozytouch', self.cozytouchPasswordCtrl)
                return

        # Petlibro validation
        use_petlibro = self.chkPetlibro.GetValue()
        petlibro_email = self.petlibroEmailCtrl.GetValue().strip()
        petlibro_password = self._effective_secret(
            self.petlibroPasswordCtrl, getattr(self.plugin, 'petlibro_password', ''))

        if use_petlibro:
            if not petlibro_email or not _EMAIL_PATTERN.match(petlibro_email):
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Petlibro: invalid email address"),
                    'petlibro', self.petlibroEmailCtrl)
                return
            if not petlibro_password:
                # Translators: Status line of the settings dialog. It is spoken
                # and stays readable, so it is a sentence of its own.
                self._validation_error(
                    _("Petlibro: please enter a password"),
                    'petlibro', self.petlibroPasswordCtrl)
                return
            # No length limit here. The community names 18 characters, but a
            # password of 19 signs in fine (measured 2026-09-22); the app
            # itself allows 20 when a password is set. Whatever the limit is,
            # the login below says so - a check here could only refuse a
            # password that works.

        # At least one platform must be enabled
        if (not use_meross and not use_netatmo and not use_vesync
                and not use_cozytouch and not use_petlibro):
            # Translators: Validation error: no platform selected.
            self._validation_error(
                _("At least one platform must be enabled"),
                0, None)
            return

        # ---- Which platforms got new credentials? ----
        # An unchanged password was accepted when it was stored, so it is not
        # probed again - saving stays instant for everything except a real
        # credential change. A changed one has to prove itself first: the
        # running session keeps working no matter what is typed here, so a
        # wrong password would be stored silently and only surface at the next
        # NVDA start, with no hint where it came from.
        changed = set()
        if email != self.plugin.email or password != self.plugin.password:
            changed.add('meross')
        # An authorisation granted in this dialog, for the client ID that is
        # being saved. One granted to another ID (typed, connected, changed
        # back) belongs to no app registration that is stored and is dropped.
        netatmo_tokens = None
        if (self._oauth_result is not None
                and self._oauth_result[0] == netatmo_client_id):
            netatmo_tokens = self._oauth_result[1]
        if (netatmo_client_id != getattr(self.plugin, 'netatmo_client_id', '')
                or netatmo_client_secret != getattr(
                    self.plugin, 'netatmo_client_secret', '')
                # New tokens are a change too: the running session holds the
                # old ones - or none, after an authorisation that expired -
                # and has to log in again to get them.
                or netatmo_tokens):
            changed.add('netatmo')
        if (vesync_email != getattr(self.plugin, 'vesync_email', '')
                or vesync_password != getattr(self.plugin, 'vesync_password', '')
                or vesync_country != getattr(
                    self.plugin, 'vesync_country_code', 'DE')):
            changed.add('vesync')
        if (cozytouch_email != getattr(self.plugin, 'cozytouch_email', '')
                or cozytouch_password != getattr(
                    self.plugin, 'cozytouch_password', '')):
            changed.add('cozytouch')
        if (petlibro_email != getattr(self.plugin, 'petlibro_email', '')
                or petlibro_password != getattr(
                    self.plugin, 'petlibro_password', '')):
            changed.add('petlibro')

        # Everything read from the controls in one place: the check runs in the
        # background, and the fields must not be read again afterwards (they
        # can be edited meanwhile).
        # Filter warning threshold (%) - parse tolerantly, clamp to 1..100,
        # invalid/empty = default 15.
        try:
            threshold = int(self.vesyncFilterThresholdCtrl.GetValue().strip() or "15")
        except ValueError:
            threshold = 15
        # Favorites layer switching window (seconds) - same tolerant parse,
        # clamped to the range the layer accepts.
        from .constants import (
            FAV_LAYER_SWITCH_WINDOW_DEFAULT, FAV_LAYER_SWITCH_WINDOW_MIN,
            FAV_LAYER_SWITCH_WINDOW_MAX,
        )
        try:
            fav_window = int(self.favSwitchWindowCtrl.GetValue().strip()
                             or str(FAV_LAYER_SWITCH_WINDOW_DEFAULT))
        except ValueError:
            fav_window = FAV_LAYER_SWITCH_WINDOW_DEFAULT
        fav_window = max(FAV_LAYER_SWITCH_WINDOW_MIN,
                         min(FAV_LAYER_SWITCH_WINDOW_MAX, fav_window))
        # Rated capacity (liters) - parse tolerantly, invalid/empty = 0 (off)
        try:
            capacity = max(0, int(
                self.cozytouchCapacityCtrl.GetValue().strip() or "0"))
        except ValueError:
            capacity = 0
        try:
            start_tab = self._startTabValues[self.startTabChoice.GetSelection()]
        except (IndexError, AttributeError):
            start_tab = 'devices'

        pending = {
            'changed': changed,
            'email': email,
            'password': password,
            'use_meross': use_meross,
            'use_netatmo': use_netatmo,
            'netatmo_client_id': netatmo_client_id,
            'netatmo_client_secret': netatmo_client_secret,
            'netatmo_redirect_port': self.netatmoPortCtrl.GetValue(),
            # Only a new client ID invalidates the stored tokens - see _commit.
            'netatmo_new_app': (netatmo_client_id != getattr(
                self.plugin, 'netatmo_client_id', '')),
            'netatmo_tokens': netatmo_tokens,
            'use_vesync': use_vesync,
            'vesync_email': vesync_email,
            'vesync_password': vesync_password,
            'vesync_country': vesync_country,
            'vesync_filter_threshold': max(1, min(100, threshold)),
            'fav_layer_switch_window': fav_window,
            'use_cozytouch': use_cozytouch,
            'cozytouch_email': cozytouch_email,
            'cozytouch_password': cozytouch_password,
            'cozytouch_capacity_liters': capacity,
            'use_petlibro': use_petlibro,
            'petlibro_email': petlibro_email,
            'petlibro_password': petlibro_password,
            'auto_login': self.autoLoginCheckbox.GetValue(),
            'announce_external_changes': self.announceExternalCheckbox.GetValue(),
            'start_tab': start_tab,
            # Tokens the check earned on the way - see _verify_credentials.
            'vesync_creds': None,
            'cozytouch_token': None,
            'petlibro_token': None,
        }

        # A password login can be proven here; Netatmo's OAuth cannot - that
        # authorisation runs in the browser via "Connect to Netatmo".
        to_verify = [name for name in ('meross', 'vesync', 'cozytouch',
                                       'petlibro')
                     if name in changed and pending['use_' + name]]
        if to_verify:
            self._verify_then_commit(pending, to_verify)
        else:
            self._commit(pending)

    def _validation_error(self, message, tab, control):
        """Says why the settings cannot be saved and puts the focus there.

        The reason used to be spoken twice - once by the status line, once
        more by a message of its own - and the focus change right after cut
        both off: NVDA cancels speech when the focus moves (the same finding
        as in _verification_failed). Now the status line is set silently,
        the tab and the field are chosen, and the reason follows once the
        field has been announced.

        Args:
            message: the reason, as the status line shows it.
            tab: a platform key of _PLATFORM_TABS, or a page index.
            control: the field to focus, or None.
        """
        self._set_status(message, error=True, speak=False)
        try:
            self.notebook.SetSelection(self._PLATFORM_TABS.get(tab, tab)
                                       if isinstance(tab, str) else tab)
            if control is not None:
                control.SetFocus()
        except Exception as e:
            log.debug(f"Ignored error in _validation_error: {e}")
        try:
            wx.CallLater(500, self._speak_unless_closed, message)
        except Exception as e:
            log.debug(f"Ignored error in _validation_error: {e}")

    def _speak_unless_closed(self, message):
        """Speaks ``message`` if the dialog is still there."""
        if not self._is_destroyed:
            ui.message(message)

    def on_cancel(self, event):
        """Cancel: save nothing, and drop a check that is still running."""
        self._cancelled = True
        self._cancel_oauth()
        self.EndModal(wx.ID_CANCEL)

    def _verify_then_commit(self, pending, to_verify):
        """Proves the new credentials in the background, then saves.

        Only the login is attempted, not the device list: the login answers
        the question ("are these credentials valid?") in a fraction of a
        second, while reading the devices takes up to fifteen seconds for a
        large Meross account - too long to wait on a Save button.
        """
        self._safe_button_disable(self.okBtn)
        # Translators: Status while the newly entered credentials are being
        # checked at the platform.
        self._set_status(_("Checking the credentials..."))
        threading.Thread(
            target=self._verify_credentials,
            args=(pending, to_verify),
            daemon=True,
        ).start()

    def _verify_credentials(self, pending, to_verify):
        """Thread body of the credential check. Saves or reports."""
        for platform in to_verify:
            if self._cancelled or self._is_destroyed:
                return
            if len(to_verify) > 1:
                # Several platforms in a row can take half a minute on a slow
                # connection. Naming each one keeps the wait from sounding
                # like a hang. With only one there is nothing to add to the
                # message already spoken.
                self._safe_call_after(
                    self._set_status,
                    # Translators: Status while one platform is being checked.
                    # {platform} = brand name (Meross etc.).
                    _("Checking {platform}...").format(
                        platform=PLATFORM_LABELS[platform]))
            try:
                if platform == 'meross':
                    from .meross_api import MerossAPI
                    api = MerossAPI()
                    try:
                        api.login(pending['email'], pending['password'])
                    finally:
                        # Only a check: the session is closed again and the
                        # login for real use happens afterwards. Without the
                        # logout the event loop thread and the MQTT connection
                        # of this probe would stay alive.
                        api.logout()
                elif platform == 'vesync':
                    from .vesync_api import VeSyncAPI
                    api = VeSyncAPI(country_code=pending['vesync_country'])
                    api.login(pending['vesync_email'],
                              pending['vesync_password'])
                    # The token from the check is kept: it saves the following
                    # login a second password round trip (and VeSync may have
                    # switched the region in the meantime).
                    creds = api.get_credentials()
                    if creds.get("token") and creds.get("account_id"):
                        pending['vesync_creds'] = creds
                    api.logout()
                elif platform == 'cozytouch':
                    from .cozytouch_api import CozytouchAPI
                    api = CozytouchAPI()
                    api.login(pending['cozytouch_email'],
                              pending['cozytouch_password'])
                    creds = api.get_credentials()
                    if creds.get("token"):
                        pending['cozytouch_token'] = creds["token"]
                    api.logout()
                elif platform == 'petlibro':
                    from .petlibro_api import PetlibroAPI
                    api = PetlibroAPI()
                    api.login(pending['petlibro_email'],
                              pending['petlibro_password'])
                    creds = api.get_credentials()
                    if creds.get("token"):
                        pending['petlibro_token'] = creds["token"]
                    api.logout()
            except Exception as e:
                log_failure(f"{PLATFORM_LABELS[platform]} credential check failed", e)
                self._safe_call_after(self._verification_failed, platform, e)
                return
            log.info(f"{PLATFORM_LABELS[platform]}: new credentials verified")

        self._safe_call_after(self._commit, pending)

    def _verification_failed(self, platform, error):
        """Keeps the dialog open at the platform whose credentials failed."""
        self._safe_button_enable(self.okBtn)
        message = login_error_message(platform, error)
        # Set the status line without speech and jump into the password field
        # first: NVDA cancels running speech on a focus change, so a reason
        # spoken now would be cut off by the field announcement. It follows
        # once the field has been announced - the same pattern as the filter
        # warning when the device menu opens.
        self._set_status(message, error=True, speak=False)
        self._focus_platform(platform)
        try:
            wx.CallLater(500, self._speak_verification_failure, message)
        except Exception as e:
            log.debug(f"Ignored error in _verification_failed: {e}")

    def _speak_verification_failure(self, message):
        """Announces reason and consequence in ONE utterance.

        In one, not two: a second ui.message would overwrite the reason on
        the braille display.
        """
        if self._is_destroyed:
            return
        # Translators: Announcement after a refused credential check. {reason}
        # = why the platform refused, e.g. "Meross: email address or password
        # not accepted".
        ui.message(_("{reason}. Nothing saved - please enter the credentials "
                     "again").format(reason=message))

    def _commit(self, pending):
        """Writes the checked values into the plugin and closes the dialog."""
        if self._is_destroyed or self._cancelled:
            # Cancelled while the check was running - save nothing.
            return

        self.plugin.email = pending['email']
        self.plugin.password = pending['password']
        self.plugin.auto_login = pending['auto_login']
        self.plugin.announce_external_changes = pending['announce_external_changes']
        self.plugin.start_tab = pending['start_tab']
        self.plugin.use_meross = pending['use_meross']
        self.plugin.use_netatmo = pending['use_netatmo']
        self.plugin.use_vesync = pending['use_vesync']
        self.plugin.netatmo_client_id = pending['netatmo_client_id']
        self.plugin.netatmo_client_secret = pending['netatmo_client_secret']
        self.plugin.netatmo_redirect_port = pending['netatmo_redirect_port']

        # A new client ID means the stored tokens were issued to another app
        # registration and can no longer be renewed. Keeping them would fail
        # at the next refresh with an "invalid_client" nobody can place. A
        # corrected secret is different: the tokens belong to the client ID,
        # not to the secret, so they stay valid and the authorisation in the
        # browser does not have to be repeated.
        if pending['netatmo_new_app']:
            self.plugin.netatmo_access_token = ""
            self.plugin.netatmo_refresh_token = ""
            self.plugin.netatmo_token_expiry = 0
            self.plugin.netatmo_api = None
        # After the block above, not before it: the tokens of an
        # authorisation granted in this dialog belong to the client ID
        # being saved, new or not.
        if pending['netatmo_tokens']:
            tokens = pending['netatmo_tokens']
            self.plugin.netatmo_access_token = tokens['access_token']
            self.plugin.netatmo_refresh_token = tokens['refresh_token']
            self.plugin.netatmo_token_expiry = tokens['token_expiry']
            # The session that is running was built on the old tokens. With
            # none, the plugin logs in again (see _apply_saved_settings).
            self.plugin.netatmo_api = None

        self.plugin.vesync_email = pending['vesync_email']
        self.plugin.vesync_password = pending['vesync_password']
        self.plugin.vesync_country_code = pending['vesync_country']
        self.plugin.vesync_filter_threshold = pending['vesync_filter_threshold']
        self.plugin.fav_layer_switch_window = pending['fav_layer_switch_window']
        if pending['vesync_creds']:
            creds = pending['vesync_creds']
            self.plugin.vesync_token = creds["token"]
            self.plugin.vesync_account_id = creds["account_id"]
            self.plugin.vesync_country_code = creds["country_code"]
            self.plugin.vesync_region = creds["region"]
        elif 'vesync' in pending['changed']:
            # Changed credentials without a fresh token (platform disabled, so
            # not checked): the old tokens belong to the old account.
            self.plugin.vesync_token = ""
            self.plugin.vesync_account_id = ""
            self.plugin.vesync_region = ""

        self.plugin.use_cozytouch = pending['use_cozytouch']
        self.plugin.cozytouch_email = pending['cozytouch_email']
        self.plugin.cozytouch_password = pending['cozytouch_password']
        self.plugin.cozytouch_capacity_liters = pending['cozytouch_capacity_liters']
        if pending['cozytouch_token']:
            self.plugin.cozytouch_token = pending['cozytouch_token']
        elif 'cozytouch' in pending['changed']:
            self.plugin.cozytouch_token = ""

        self.plugin.use_petlibro = pending['use_petlibro']
        self.plugin.petlibro_email = pending['petlibro_email']
        self.plugin.petlibro_password = pending['petlibro_password']
        if pending['petlibro_token']:
            self.plugin.petlibro_token = pending['petlibro_token']
            # The check's login ended the running session - hand it on.
            if self.plugin.petlibro_api is not None:
                self.plugin.petlibro_api.set_credentials(pending['petlibro_token'])
        elif 'petlibro' in pending['changed']:
            self.plugin.petlibro_token = ""

        # Write the notification checkboxes from the "Notifications" tab back
        # into the plugin. Platforms whose section was not visible in the
        # current session (platform disabled) stay unchanged - their values are
        # not overwritten.
        for attr_name, checkbox in getattr(self, '_notify_checkboxes', {}).items():
            try:
                setattr(self.plugin, attr_name, checkbox.GetValue())
            except Exception as e:
                log.debug(f"Ignored error in on_ok: {e}")

        # flush: what was confirmed here survives a crash (see save_settings).
        self.plugin.save_settings(flush=True)
        # The caller re-logs in exactly these platforms - a running session
        # would otherwise keep the old credentials.
        self.changed_platforms = set(pending['changed'])
        # The plugin keeps the passwords encrypted from here on; the plain
        # text of the check does not have to wait for the garbage collector.
        for key in ('password', 'vesync_password', 'cozytouch_password',
                    'petlibro_password', 'netatmo_client_secret'):
            pending[key] = None

        log.info("Smart Home settings saved")
        # Translators: Success message after saving the settings.
        ui.message(_("Settings saved"))
        self.EndModal(wx.ID_OK)

    # =========================================================================
    # =
    # Helpers
    # =========================================================================
    # =
    def _set_status(self, text, error=False, speak=True):
        """Updates the status line AND speaks the text via ui.message.

        Previously the StaticText was often only set via SetLabel; NVDA does
        not announce StaticText changes automatically. Now a ui.message output
        happens in parallel so blind users are always informed.

        ``speak=False`` is for the one case where a focus change follows
        immediately: NVDA cancels running speech on a focus change, so the
        text would be cut off. It is then spoken afterwards instead.
        """
        # `if not self or not self.statusText` was the wrong test: on an
        # already destroyed wx object the mere attribute access raises, not
        # just the method. Hence the destroy flag first.
        if self._is_destroyed:
            return
        try:
            if not self.statusText:
                return
            self.statusText.SetLabel(text or "")
            self.statusText.SetForegroundColour(
                wx.RED if error else wx.Colour(0, 128, 0))
            self.Layout()
            # Synchronous ui.message: NVDA announces the new status
            # immediately.
            if text and speak:
                try:
                    ui.message(text)
                except Exception as e:
                    log.debug(f"Ignored error in _set_status: {e}")
        except RuntimeError:
            pass

    def _safe_button_enable(self, button):
        try:
            if button:
                button.Enable()
        except RuntimeError:
            pass

    def _safe_button_disable(self, button):
        try:
            if button:
                button.Disable()
        except RuntimeError:
            pass


def _device_count(count):
    """ "1 device" or "3 devices" - for the connection tests.

    "{count} device(s)" became "Gerät(e)" in German, and a reader says the
    brackets.
    """
    if count == 1:
        # Translators: Number of devices a connection test found, exactly
        # one. Put into "Meross: connected – {devices}" and similar.
        return _("1 device")
    # Translators: Number of devices a connection test found. {count} =
    # number. Put into "Meross: connected – {devices}" and similar.
    return _("{count} devices").format(count=count)


def offer_credential_reentry(parent, plugin, platform, error, on_saved=None):
    """Offers to enter the credentials of a platform again right away.

    Called after a login that failed on the credentials. Without this the
    only remaining path was: hear the error, find the settings, find the tab,
    find the field. Answering "Enter again" opens the settings straight at
    that tab with the focus in the password field.

    Runs on the main thread (wx dialogs) - callers use wx.CallAfter.

    Args:
        parent: window the dialogs belong to.
        plugin: the GlobalPlugin instance.
        platform: platform key ('meross', 'vesync', ...).
        error: the exception the login failed with.
        on_saved: called with the set of changed platforms after a save.
    """
    label = PLATFORM_LABELS.get(platform, platform)
    ui.message(login_error_message(platform, error))
    if platform not in PASSWORD_PLATFORMS:
        # Netatmo: the way back is the browser authorisation, not a password
        # field. Its own message already says so.
        return
    names = _class_names(error)
    if "missingmfa" in names or "wrongmfa" in names:
        # Two-factor sign-in: typing the password again cannot help, and the
        # message already said why.
        return
    again = confirm(
        parent,
        # Translators: Question after a failed login. {platform} = brand name.
        _("The {platform} login was refused.\n\nEnter the credentials "
          "again?").format(platform=label),
        # Translators: Title of the dialog after a failed login. {platform} =
        # brand name.
        _("{platform} login failed").format(platform=label),
        # Translators: Button that opens the settings for another attempt.
        _("&Enter again"),
        # Translators: Button that dismisses the failed login without a new
        # attempt.
        _("&Later"),
        icon=wx.ICON_EXCLAMATION, cancel_default=False)
    if not again:
        return

    dlg = SmartHomeSettingsDialog(parent, plugin, focus_platform=platform)
    try:
        if dlg.ShowModal() == wx.ID_OK and on_saved:
            on_saved(dlg.changed_platforms)
    finally:
        dlg.Destroy()


# ============================================================================
# Backward compatibility: old name -> new dialog
# ============================================================================
MerossSettingsDialog = SmartHomeSettingsDialog
