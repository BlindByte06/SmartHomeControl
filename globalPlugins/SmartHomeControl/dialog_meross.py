# -*- coding: utf-8 -*-
"""Smart Home Control - Meross-specific dialog methods (mixin)."""

import wx
import ui
import tones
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
    BEEP_ON,
)
from .history import get_history
from .dialog_helpers import _beep
from .formatting import fmt_decimal, fmt_number
from .platform_utils import platform_of

log = _nvda_log


class _MerossDialogMixin:
    """Meross methods for SmartHomeControlDialog (device tree construction, color picking)."""

    def _get_color_name_from_rgb(self, rgb):
        """Returns a readable color name for RGB values

        Args:
            rgb: tuple (red, green, blue) with values 0-255

        Returns:
            str: color name or None if no mapping is possible
        """
        if rgb is None:
            return None
            
        r, g, b = rgb
        
        # Known colors with tolerance (+-15 for each channel)
        # Translators: Color names for announcing the current lamp color.
        color_definitions = [
            ((255, 0, 0), _("Red")),
            ((0, 255, 0), _("Green")),
            ((0, 0, 255), _("Blue")),
            ((255, 255, 0), _("Yellow")),
            ((255, 165, 0), _("Orange")),
            ((128, 0, 128), _("Purple")),
            ((255, 105, 180), _("Pink")),
            ((0, 255, 255), _("Cyan")),
            ((255, 255, 255), _("White")),
            ((0, 0, 0), _("Off")),
            ((255, 200, 100), _("Warm white")),
            ((200, 200, 255), _("Cool white")),
        ]
        
        tolerance = 30  # tolerance for color comparison
        
        for (cr, cg, cb), name in color_definitions:
            if (abs(r - cr) < tolerance and 
                abs(g - cg) < tolerance and 
                abs(b - cb) < tolerance):
                return name
        
        # Try to detect the color group
        # Translators: Approximate color group names for the announcement.
        if r > 200 and g < 100 and b < 100:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Reddish")
        elif r < 100 and g > 200 and b < 100:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Greenish")
        elif r < 100 and g < 100 and b > 200:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Bluish")
        elif r > 200 and g > 200 and b < 100:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Yellowish")
        elif r > 200 and g < 150 and b > 150:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Rose")
        elif r < 100 and g > 200 and b > 200:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Turquoise")
        elif r > 200 and g > 100 and b < 100:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("Orange tones")
        elif r > 200 and g > 200 and b > 200:
            # Translators: Rough colour name worked out from the RGB values of
            # a lamp, spoken with the colour line.
            return _("White tones")
        
        # No recognized color
        return None

    def _add_meross_devices_to_category(self, cat, devices):
        """Inserts Meross devices into a category"""
        for device in devices:
            self._add_single_meross_device(cat, device)

    def _add_single_meross_device(self, parent_node, device, is_favorite_view=False):
        """Inserts a single Meross device as a child node.

        Args:
            parent_node: parent tree item
            device: MerossDevice object
            is_favorite_view: True when in the favorites view
        """
        device_item = self.tree.AppendItem(parent_node,
                                           self._meross_device_label(device))
        self.tree.SetItemData(device_item, {'type': 'device', 'device': device})

        # All child rows (info, actions, channel sub-nodes, favorite) are built
        # by the shared builder in SmartHomeControlDialog, so the initial tree is
        # identical to what the expand/refresh and action-handler paths produce.
        self._build_meross_device_children(device_item, device, is_favorite_view=is_favorite_view)

        # Device collapsed by default
        self.tree.Collapse(device_item)

    def _meross_device_label(self, device):
        """The collapsed row of a Meross device: name, model and its state.

        "Lamp (msl120) - on", "Bathroom (ms100) - 21.5°C, 48% humidity":
        what the device is doing can be heard while arrowing through the
        list, as on VeSync, Cozytouch and Petlibro, without opening it.
        Offline devices say so in the same place.
        """
        if getattr(device, 'is_offline', False):
            # Translators: Meross device label when the device is offline.
            return _("{name} ({type}) - offline").format(
                name=device.name, type=device.type)
        label = f"{device.name} ({device.type})"
        state = self._meross_label_state(device)
        return f"{label} - {state}" if state else label

    @staticmethod
    def _meross_label_state(device):
        """The short state for ``_meross_device_label``, or "".

        Only what changes slowly: on/off and the readings of a sensor. Power
        and battery stay one level down - a row whose text changes on every
        poll is a row the braille display keeps redrawing.
        """
        try:
            if getattr(device, 'is_temperature_sensor', False):
                parts = []
                temp = device.get_temperature()
                if temp is not None:
                    # Translators: A temperature with its unit, put together
                    # with other pieces into one announcement.
                    parts.append(_("{temp}°C").format(temp=fmt_decimal(temp, 1)))
                hum = device.get_humidity()
                if hum is not None:
                    # Translators: Relative humidity in the status
                    # announcement.
                    parts.append(_("{value}% humidity").format(
                        value=fmt_number(hum)))
                return ", ".join(parts)
            if getattr(device, 'is_water_sensor', False):
                # None reads as "no water", as on the "Status:" line inside
                # (see _get_device_info).
                # Translators: Water leak sensor state in the status
                # announcement and on the collapsed device row, worded like
                # the "Status: no water" line inside it.
                return _("water detected") if device.is_water_detected() else _("no water")
            # A hub only relays its sensors; a garage door and a diffuser
            # have a state of their own that on/off would misreport.
            if (getattr(device, 'is_hub', False) or getattr(device, 'is_sensor', False)
                    or getattr(device, 'is_opener', False)
                    or getattr(device, 'is_diffuser', False)):
                return ""
            channels = device.get_channels() if hasattr(device, 'get_channels') else []
            if channels:
                on = sum(1 for ch in channels if ch.is_on)
                # Translators: State of a power strip on its collapsed row in
                # the device tree. {on} = outlets switched on, {total} = all
                # outlets, e.g. "2 of 4 on".
                return _("{on} of {total} on").format(on=on, total=len(channels))
            return _("on") if device.is_on else _("off")
        except Exception as e:
            log.debug(f"No state for the label of {getattr(device, 'name', '?')}: {e}")
            return ""

    def _refresh_meross_label(self, device_item):
        """Rewrites the collapsed row of a Meross device if its state changed."""
        if not device_item or not device_item.IsOk():
            return
        data = self.tree.GetItemData(device_item)
        if not data or data.get('type') != 'device' or data.get('channel'):
            return
        device = data.get('device')
        if device is None or platform_of(device) != 'meross':
            return
        self._set_device_label(device_item, self._meross_device_label(device),
                               device)

    def _show_color_picker_dialog(self, device, tree_item):
        """Shows an accessible color picker dialog for NVDA users

        Improvements for blind users:
        - preselection based on the current color
        - better descriptions of the colors
        - current RGB values in the custom dialog
        - clear success/error messages
        """
        # Get the current color for preselection. In white mode the lamp
        # still remembers its last colour, but it does not show it: the
        # dialog then named red as the "current color" of a warm white lamp.
        current_rgb = device.get_rgb_color()
        if (hasattr(device, 'is_in_rgb_mode')
                and device.is_in_rgb_mode() is False):
            current_rgb = None

        # Basic colors with better descriptions for screen readers
        # Format: (name, RGB value, description)
        # Translators: Color names and descriptions in the color picker dialog.
        color_presets = [
            (_("Red"), (255, 0, 0), _("Strong red")),
            (_("Green"), (0, 255, 0), _("Strong green")),
            (_("Blue"), (0, 0, 255), _("Strong blue")),
            (_("Yellow"), (255, 255, 0), _("Bright yellow")),
            (_("Orange"), (255, 165, 0), _("Warm orange")),
            (_("Purple"), (128, 0, 128), _("Dark purple")),
            (_("Pink"), (255, 105, 180), _("Bright pink")),
            (_("Cyan"), (0, 255, 255), _("Bright turquoise")),
            (_("White"), (255, 255, 255), _("Neutral white")),
        ]
        
        # Check whether the current color matches a preset
        current_preset_index = -1
        is_custom_color = False
        
        if current_rgb is not None:
            # Tolerance for the color comparison (ignore small deviations)
            for i, (name, rgb, desc) in enumerate(color_presets):
                if (abs(current_rgb[0] - rgb[0]) < 10 and 
                    abs(current_rgb[1] - rgb[1]) < 10 and 
                    abs(current_rgb[2] - rgb[2]) < 10):
                    current_preset_index = i
                    break
            
            # If no preset matches, it is a custom color
            if current_preset_index == -1:
                is_custom_color = True
        
        # Build the selection list with the current color value as info
        choices = []
        for name, rgb, desc in color_presets:
            choices.append(f"{name} - {desc}")
        
        # Show the custom color with its current value
        if is_custom_color and current_rgb:
            # Translators: List entry for a custom color with the current RGB
            # value.
            choices.append(_("Custom (current: RGB {r}, {g}, {b})").format(
                r=current_rgb[0], g=current_rgb[1], b=current_rgb[2]))
        else:
            # Translators: List entry for entering custom RGB values.
            choices.append(_("Custom - enter RGB values"))

        # Help text for the dialog
        # Translators: Help text in the color picker dialog. {name} = device
        # name.
        help_text = _("Choose a color for {name}.\n").format(name=device.name)
        if current_rgb:
            # Translators: Display of the current color in the color picker
            # dialog.
            help_text += _("Current color: RGB({r}, {g}, {b})\n").format(
                r=current_rgb[0], g=current_rgb[1], b=current_rgb[2])
        # Translators: Usage hint in the color picker dialog.
        help_text += _("Navigate with arrow keys, Enter to confirm, Escape to "
                       "cancel.")

        dlg = wx.SingleChoiceDialog(
            self,
            help_text,
            # Translators: Title of the color picker dialog. {name} = device
            # name.
            _("Set color for {name}").format(name=device.name),
            choices
        )
        
        # Set the preselection
        if is_custom_color:
            # For a custom color jump directly to "Custom"
            dlg.SetSelection(len(color_presets))
        elif current_preset_index >= 0:
            dlg.SetSelection(current_preset_index)
        else:
            dlg.SetSelection(0)  # default: red
        
        if dlg.ShowModal() == wx.ID_OK:
            selection = dlg.GetSelection()
            dlg.Destroy()
            
            if selection == len(color_presets):  # custom
                self._show_custom_rgb_dialog(device, tree_item, current_rgb)
            else:
                # Set a predefined color. IMPORTANT: do NOT bind the
                # description field to the name "_" - that would shadow the
                # gettext function _() in this scope.
                color_name, (red, green, blue), _desc = color_presets[selection]
                self._apply_rgb_color(device, tree_item, red, green, blue, color_name)
        else:
            dlg.Destroy()

    def _show_custom_rgb_dialog(self, device, tree_item, current_rgb):
        """Shows a dialog for entering custom RGB values

        Args:
            device: the lamp device
            tree_item: the corresponding tree entry
            current_rgb: current RGB values as tuple (r, g, b) or None
        """
        # Prefill with current values or sensible defaults
        if current_rgb:
            default_value = f"{current_rgb[0]},{current_rgb[1]},{current_rgb[2]}"
        else:
            default_value = "255,255,255"
        
        # Detailed help text for screen readers
        # Translators: Help text in the custom RGB values dialog.
        help_text = _(
            "Enter RGB values (red, green, blue).\nFormat: R,G,B (examples: "
            "255,0,0 for red, 0,255,0 for green)\nEach value must be between "
            "0 and 255.\n0 = no color, 255 = full intensity"
        )
        if current_rgb:
            # Translators: Display of the current RGB values in the input
            # dialog.
            help_text += _("\n\nCurrent values: red={r}, green={g}, blue={b}").format(
                r=current_rgb[0], g=current_rgb[1], b=current_rgb[2])

        rgb_dlg = wx.TextEntryDialog(
            self,
            help_text,
            # Translators: Title of the custom RGB values dialog.
            _("Custom RGB color"),
            default_value
        )
        
        if rgb_dlg.ShowModal() == wx.ID_OK:
            input_value = rgb_dlg.GetValue()
            rgb_dlg.Destroy()
            
            try:
                parts = input_value.replace(' ', '').split(',')
                if len(parts) != 3:
                    tones.beep(300, 100)
                    # Translators: Error message for a wrong RGB input format.
                    ui.message(_("Invalid format. Enter three comma-separated "
                                 "values, e.g. 255,128,0"))
                    return

                red = int(parts[0].strip())
                green = int(parts[1].strip())
                blue = int(parts[2].strip())

                # Validation
                errors = []
                if not (0 <= red <= 255):
                    # Translators: Validation error for the red value.
                    errors.append(_("Red {value} invalid (0–255)").format(value=red))
                if not (0 <= green <= 255):
                    # Translators: Validation error for the green value.
                    errors.append(_("Green {value} invalid (0–255)").format(value=green))
                if not (0 <= blue <= 255):
                    # Translators: Validation error for the blue value.
                    errors.append(_("Blue {value} invalid (0–255)").format(value=blue))

                if errors:
                    tones.beep(300, 100)
                    ui.message(". ".join(errors))
                    return

                # Apply the color
                self._apply_rgb_color(device, tree_item, red, green, blue, _("Custom"))

            except ValueError:
                tones.beep(300, 100)
                # Translators: Error message on non-numeric RGB input.
                ui.message(_("Invalid input. Only comma-separated numbers, "
                             "e.g. 255,128,0"))
        else:
            rgb_dlg.Destroy()

    def _apply_rgb_color(self, device, tree_item, red, green, blue, color_name):
        """Applies an RGB color to the device

        Args:
            device: the lamp device
            tree_item: the corresponding tree entry
            red, green, blue: RGB values (0-255)
            color_name: name of the color for the announcement
        """
        # Off the wx thread: a lamp that does not answer kept NVDA itself
        # frozen for up to two minutes. The answer is handled below.
        self._run_cloud_call(
            "Meross RGB colour",
            lambda: self.plugin.api.set_light_rgb(
                uuid=device.uuid, red=red, green=green, blue=blue),
            lambda _r: self._rgb_color_set(device, tree_item, red, green,
                                            blue, color_name),
            on_error=lambda e: self._rgb_color_failed(device, e),
            worker_done=lambda _r: get_history().log_action(
                device, 'light_rgb', f"RGB {red},{green},{blue}"))

    def _rgb_color_set(self, device, tree_item, red, green, blue, color_name):
        """The colour was set (wx thread): cache, announce, refresh the tree."""
        try:
            # Set the mode to RGB and cache the RGB values (for a correct
            # display)
            rgb_tuple = (red, green, blue)
            if hasattr(device, 'set_light_mode'):
                device.set_light_mode('rgb', rgb=rgb_tuple)
            else:
                if hasattr(device, '_light_mode'):
                    device._light_mode = 'rgb'
                if hasattr(device, '_cached_rgb'):
                    device._cached_rgb = rgb_tuple
            
            # Success feedback
            _beep(BEEP_ON)
            # Translators: Name of the entry for a colour entered by hand. The
            # chosen entry is compared against this text, so both places have
            # to read the same.
            if color_name == _("Custom"):
                # Translators: Confirmation after setting a custom RGB color.
                ui.message(_("{name}: color set to RGB({r}, {g}, {b})").format(
                    name=device.name, r=red, g=green, b=blue))
            else:
                # Translators: Confirmation after setting a predefined color.
                ui.message(_("{name}: {color} set").format(name=device.name, color=color_name))
            
            # Update the tree (in a separate try block so errors here are not
            # reported as color errors)
            try:
                # Without asking the device again: that would clear the
                # colour mode just cached above.
                self._after_lamp_setting(tree_item, device, 'light_rgb')
            except Exception as e:
                log.debug(f"Failed to refresh the tree after a colour change: {e}")
                # No error sound - the color was set successfully!
            
        except Exception as e:
            log.debug(f"Updating the tree after a colour change failed: {e}")

    def _rgb_color_failed(self, device, e):
        """The colour could not be set (wx thread): say why."""
        if isinstance(e, TimeoutError):
            # Translators: Error message on timeout while setting the color.
            ui.message(_("{name}: timeout – is the lamp reachable?").format(name=device.name))
        elif isinstance(e, ConnectionError):
            # Translators: Error message when there is no connection.
            ui.message(_("{name}: no connection").format(name=device.name))
        elif isinstance(e, RuntimeError):
            if "offline" in str(e).lower():
                # Translators: Message when the device is offline.
                ui.message(_("{name}: offline").format(name=device.name))
            else:
                # Translators: Generic error message with detail text.
                ui.message(_("{name}: error – {error}").format(name=device.name, error=str(e)))
        else:
            # Translators: Error message when the RGB color cannot be set.
            ui.message(_("{name}: color cannot be set").format(name=device.name))
