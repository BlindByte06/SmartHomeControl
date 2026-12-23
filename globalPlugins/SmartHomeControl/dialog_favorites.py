# -*- coding: utf-8 -*-
"""
Smart Home Control - favorites view of the device dialog.
Split out of device_dialog.py; behaviour unchanged.
"""

import wx
import ui
import tones
from logHandler import log

import addonHandler
try:
    addonHandler.initTranslation()
except Exception as e:
    log.debug(f"initTranslation failed: {e}")
if "_" not in globals():  # fallback if initTranslation() fails
    # Without this fallback `_` stays undefined and the first `_()` call
    # raises a NameError mid-dialog instead of at import time.
    def _(s):
        return s

from .favorites import get_favorites
from .dialog_helpers import _beep, with_settings_key
from .constants import BEEP_ON
from .platform_utils import split_by_platform
from . import platform_health


class _ShadowItem:
    """An entry of a _ShadowTree."""

    __slots__ = ('text', 'data', 'parent', 'children')

    def __init__(self, text, parent=None):
        self.text = text
        self.data = None
        self.parent = parent
        self.children = []

    def IsOk(self):
        return True


class _NoShadowItem:
    """What a _ShadowTree answers where wx answers an invalid item."""

    def IsOk(self):
        return False


_NO_SHADOW_ITEM = _NoShadowItem()


class _ShadowTree:
    """Stands in for the favorites tree while it is built for comparison.

    The builders append to ``self.fav_tree`` and ``self.tree``; swapped in
    for both, this keeps what they would have added, so the result can be
    held against the real tree (see _update_favorites_in_place). A method it
    does not have raises AttributeError, and the caller rebuilds instead.
    """

    def __init__(self):
        self.root = None

    def DeleteAllItems(self):
        self.root = None

    def AddRoot(self, text, *args, **kwargs):
        self.root = _ShadowItem(text)
        return self.root

    def GetRootItem(self):
        return self.root or _NO_SHADOW_ITEM

    def AppendItem(self, parent, text, *args, **kwargs):
        item = _ShadowItem(text, parent)
        parent.children.append(item)
        return item

    def SetItemData(self, item, data):
        item.data = data

    def GetItemData(self, item):
        return item.data

    def SetItemText(self, item, text):
        item.text = text

    def GetItemText(self, item):
        return item.text

    def GetItemParent(self, item):
        return item.parent or _NO_SHADOW_ITEM

    def GetFirstChild(self, item):
        if item.children:
            return item.children[0], 0
        return _NO_SHADOW_ITEM, 0

    def GetNextChild(self, item, cookie):
        index = cookie + 1
        if index < len(item.children):
            return item.children[index], index
        return _NO_SHADOW_ITEM, index

    def GetLastChild(self, item):
        return item.children[-1] if item.children else _NO_SHADOW_ITEM

    def ItemHasChildren(self, item):
        return bool(item.children)

    def SetItemHasChildren(self, item, has=True):
        # The outlets of a power strip are filled only on expanding. Not yet
        # expanded, the real entry has no children either; once it has, the
        # counts differ and the tree is rebuilt.
        pass

    def Collapse(self, item):
        pass

    def Expand(self, item):
        pass

    def Freeze(self):
        pass

    def Thaw(self):
        pass


def _fav_identity(data, text):
    """What an entry is, without its values: device, row, action, slot entry."""
    if isinstance(data, dict):
        device = data.get('device')
        channel = data.get('channel')
        return ('d', data.get('type'), getattr(device, 'unique_id', None),
                getattr(channel, 'unique_id', None) if channel is not None
                else None,
                data.get('key') or data.get('action'), data.get('fav_uuid'))
    # A platform node: its name without the count.
    return ('n', (text or '').rsplit('(', 1)[0].strip())


def _same_fav_entries(tree, item, shadow_item, pairs):
    """True if ``item`` of the real tree has the entries ``shadow_item`` has.

    Collects (real entry, shadow entry) into ``pairs`` along the way; they
    are only used when the whole tree matched.
    """
    children = []
    child, cookie = tree.GetFirstChild(item)
    while child.IsOk():
        children.append(child)
        child, cookie = tree.GetNextChild(item, cookie)
    if len(children) != len(shadow_item.children):
        return False
    for child, new in zip(children, shadow_item.children):
        if (_fav_identity(tree.GetItemData(child), tree.GetItemText(child))
                != _fav_identity(new.data, new.text)):
            return False
        pairs.append((child, new))
        if not _same_fav_entries(tree, child, new, pairs):
            return False
    return True


class _FavoritesTreeMixin:
    """Methods for the favorites tree (second tab of the dialog)."""

    def _add_favorite_action(self, device_item, device, is_favorite_view=False):
        """Adds a favorite action as the last child of a device node.

        Args:
            device_item: tree item of the device
            device: device object
            is_favorite_view: True -> shows 'remove from favorites'
        """
        is_fav = get_favorites().is_favorite(device.unique_id)
        # One source for label and action, so the rebuild and the later
        # relabelling (_update_favorite_row) cannot drift apart.
        fav_text, fav_action = self._favorite_action_label(is_favorite_view or is_fav)

        fav_item = self.tree.AppendItem(device_item, fav_text)
        self.tree.SetItemData(fav_item, {
            'type': 'action', 'device': device, 'action': fav_action
        })
    
    @staticmethod
    def _favorite_action_label(is_fav):
        """Label of the favorites row for the current state."""
        if is_fav:
            # Translators: Action entry in the device tree.
            return _("Remove from favorites - Enter"), 'favorite_remove'
        # Translators: Action entry in the device tree.
        return _("Add to favorites - Enter"), 'favorite_add'

    def _update_favorite_row(self, row_item):
        """Rewrites label AND action of a favorites row.

        Without this the device tree kept saying "add to favorites" long
        after the device had become one: the tree was only refreshed in the
        favorites tab, never in place. Another Enter would then have
        triggered "add" again and merely reported "already in favorites".

        Deliberately just this one row instead of rebuilding the children:
        the focus sits exactly on it, and a rebuild would destroy it.
        """
        if not row_item or not row_item.IsOk():
            return
        data = self.tree.GetItemData(row_item)
        if not data or data.get('action') not in ('favorite_add', 'favorite_remove'):
            return
        target = data.get('device')
        if target is None:
            return
        text, action = self._favorite_action_label(
            get_favorites().is_favorite(target.unique_id))
        self.tree.SetItemText(row_item, text)
        data['action'] = action
        self.tree.SetItemData(row_item, data)

    def _find_favorite_row(self, node):
        """Returns the favorites row below ``node`` (or None)."""
        if not node or not node.IsOk():
            return None
        child, cookie = self.tree.GetFirstChild(node)
        while child.IsOk():
            data = self.tree.GetItemData(child)
            if data and data.get('action') in ('favorite_add', 'favorite_remove'):
                return child
            child, cookie = self.tree.GetNextChild(node, cookie)
        return None

    def _toggle_favorite_for_selected(self):
        """Ctrl+B: toggle the favorite status of the currently selected device"""
        item = self.tree.GetSelection()
        if not item.IsOk():
            # Translators: Message when no tree entry is selected.
            ui.message(_("No device selected"))
            return
        
        # Determine the device from the selected item or its parents.
        # A channel entry carries BOTH ('device' = parent, 'channel' = the
        # outlet); the outlet is what is meant - otherwise Ctrl+B on
        # "garden: outlet 1" made the whole power strip a favorite.
        data = self.tree.GetItemData(item)
        device = None
        if data:
            device = data.get('channel') or data.get('device')

        # If on a category node: do nothing
        if device is None:
            # Try the parent node
            parent = self.tree.GetItemParent(item)
            if parent.IsOk():
                parent_data = self.tree.GetItemData(parent)
                if parent_data:
                    device = parent_data.get('channel') or parent_data.get('device')
        
        if device is None:
            # Translators: Message when the entry belongs to no device.
            ui.message(_("No device under selection"))
            return
        
        favorites = get_favorites()
        if favorites.is_favorite(device.unique_id):
            favorites.remove(device.unique_id)
            tones.beep(500, 50)
            # Translators: Confirmation after removing from the favorites.
            ui.message(_("{name}: removed from favorites").format(name=device.name))
        else:
            slot = favorites.add(device)
            _beep(BEEP_ON)
            if isinstance(slot, int):
                # Translators: Confirmation after adding to the favorites.
                # {number} = the digit that selects it in the favorites layer.
                ui.message(_("{name}: added to favorites, digit {number}").format(
                    name=device.name, number=slot))
            else:
                # No free slot 1-9 left (from the tenth favorite on)
                # Translators: Confirmation after adding to the favorites.
                ui.message(_("{name}: added to favorites").format(name=device.name))
        
        # Relabel the favorites row of the affected device. Ctrl+B can be
        # pressed on the device/channel node itself or on one of its rows,
        # so search both levels.
        row = self._find_favorite_row(item)
        if row is None:
            row = self._find_favorite_row(self.tree.GetItemParent(item))
        self._update_favorite_row(row)

        # Refresh the favorites tree view
        wx.CallAfter(self._refresh_favorites_tree)

    def _execute_favorite_action(self, item, data):
        """Executes a favorite action (add/remove)"""
        device = data.get('device')
        action = data.get('action')
        favorites = get_favorites()
        
        # Check whether we are currently in the favorites tree context (tree
        # swap active)
        is_fav_context = (self.tree is self.fav_tree)
        
        if action == 'favorite_add':
            slot = favorites.add(device)
            if slot:
                _beep(BEEP_ON)
                if isinstance(slot, int):
                    # Translators: Confirmation after adding to the favorites.
                    # {number} = the digit that selects it in the favorites
                    # layer.
                    ui.message(_("{name}: added to favorites, digit {number}").format(
                        name=device.name, number=slot))
                else:
                    # No free slot 1-9 left (from the tenth favorite on)
                    # Translators: Confirmation after adding to the favorites.
                    ui.message(_("{name}: added to favorites").format(name=device.name))
            else:
                # Translators: Hint when the device is already a favorite.
                ui.message(_("{name}: already in favorites").format(name=device.name))
        
        elif action == 'favorite_remove':
            if favorites.remove(device.unique_id):
                tones.beep(500, 50)
                # Translators: Confirmation after removing from the favorites.
                ui.message(_("{name}: removed from favorites").format(name=device.name))
            else:
                # Translators: Hint when the device was not a favorite.
                ui.message(_("{name}: was not in favorites").format(name=device.name))
        
        if is_fav_context:
            # In the favorites tree: after resetting self.tree, refresh + set
            # the focus. The caller (_on_fav_item_activated) resets self.tree,
            # hence schedule with CallAfter
            wx.CallAfter(self._refresh_and_focus_fav_tree)
        else:
            # Relabel the activated row itself, otherwise it keeps the
            # old action (see _update_favorite_row).
            self._update_favorite_row(item)
            # In the main tree: only refresh the favorites tree in the
            # background (no focus!)
            wx.CallAfter(self._refresh_favorites_tree)
    
    # ----------------------------------------------------------
    # Favorites tree view: construction and event handlers
    # ----------------------------------------------------------
    @staticmethod
    def _find_meross_favorite(all_meross, fav_uuid):
        """Finds the device OR the outlet for a favorite UUID.

        Single outlets are favorites in their own right (UUID
        ``parent_uuid_chN``). Without the channel search they would show as
        "not available" in the favorites tab although the favorites layer
        switches them fine.

        Returns:
            (device, channel) - channel is None for a whole device,
            (None, None) if nothing matches.
        """
        for dev in all_meross:
            if dev.unique_id == fav_uuid:
                return dev, None
            for ch in (dev.get_channels() or []):
                if ch.unique_id == fav_uuid:
                    return dev, ch
        return None, None

    def _add_favorite_channel(self, parent_node, device, channel):
        """Adds a single outlet as a favorites node.

        Built like in the device tree: the node carries device AND channel
        and the same shared builder creates the children, so the outlet
        behaves in the favorites tab exactly as in the device tab.
        """
        if getattr(device, 'is_offline', False):
            # Translators: Favorite outlet label when its device is offline.
            label = _("{name} - offline").format(name=channel.name)
        else:
            label = channel.name
        item = self.fav_tree.AppendItem(parent_node, label)
        self.fav_tree.SetItemData(
            item, {'type': 'device', 'device': device, 'channel': channel})
        self.fav_tree.SetItemHasChildren(item, True)  # lazy: built on expand
        self.fav_tree.Collapse(item)

    def _unavailable_favorite_label(self, fav_entry, platform):
        """Label of a favourite whose device is not in the list right now.

        "(not available)" covered two rather different situations: a device
        removed from the account, and a platform that is simply not answering
        at the moment. When the record knows the reason, it is named.
        """
        # Translators: Name shown for a favourite whose device is unknown.
        name = fav_entry.get('name', _("Unknown"))
        health = getattr(self.plugin, 'platform_health', None)
        reason = platform_health.status_suffix(health.get(platform)) if health \
            else ""
        if reason:
            # Translators: Favourite whose device is missing, with the reason,
            # e.g. "Kitchen (unreachable since 11:30)".
            return _("{name} ({reason})").format(name=name, reason=reason)
        # Translators: Favourite whose device is not in the current device
        # list.
        return _("{name} (not available)").format(name=name)

    def _prefix_fav_slot(self, platform_node, fav_entry):
        """Prefixes the slot number to the entry inserted last.

        "living room lamp: on" becomes "3: living room lamp: on", so the
        favorites tab shows which digit switches the device in the
        favorites layer. The slot is the fixed number from the favorites
        file (favorites._assign_slots), not the position. Favorites without
        a slot (from the tenth on) stay unprefixed.
        """
        slot = fav_entry.get('slot')
        if not slot:
            return
        item = self.fav_tree.GetLastChild(platform_node)
        if item.IsOk():
            self.fav_tree.SetItemText(
                item, f"{slot}: {self.fav_tree.GetItemText(item)}")

    def _refresh_favorites_tree(self, keep_selection=True):
        """Completely rebuilds the favorites tree view (data only, no focus).

        Uses a trick: self.tree is temporarily redirected to self.fav_tree so
        the existing _add_single_meross_device / _add_single_netatmo_device
        methods also work in the favorites tree.

        IMPORTANT: this method sets NO focus in the favorites tree.
        The focus stays where the user is currently working.
        Only methods called directly in the favorites tab
        (e.g. _toggle_fav_tree_favorite) set the focus themselves afterwards;
        they pass ``keep_selection=False``.

        Otherwise the selection and the open groups and devices come back
        afterwards. F5 in the favorites tab used to leave every group
        collapsed and the focus on a deleted entry, which NVDA read as
        nothing at all; the next arrow key landed on the first group.
        """
        if self._is_destroyed or not hasattr(self, 'fav_tree'):
            return

        # A refresh normally changes values, not which favorites there
        # are. Rebuilding for that made NVDA read the selected entry twice,
        # the first time from a half-built tree with the wrong level.
        if keep_selection and self._update_favorites_in_place():
            return

        selection, expanded = ([], [])
        if keep_selection:
            selection, expanded = self._capture_fav_tree_state()

        # Freeze prevents intermediate focus events during the rebuild
        self.fav_tree.Freeze()
        try:
            self._fill_favorites_tree()
        finally:
            self.fav_tree.Thaw()
            # After Thaw, so the selection reaches the screen reader as an
            # event of its own. Also after the early return of an empty
            # favorites list.
            if keep_selection:
                self._restore_fav_tree_state(selection, expanded)

    def _fill_favorites_tree(self):
        """Builds the favorites into ``self.fav_tree``.

        That is the real tree, or a _ShadowTree standing in for it when
        _update_favorites_in_place wants to know what the tree would look
        like.
        """
        self.fav_tree.DeleteAllItems()
        # Translators: Invisible root node of the favorites tree.
        fav_root = self.fav_tree.AddRoot(_("Device favorites"))
        
        favorites_obj = get_favorites()
        # Pick up renames from the vendor apps BEFORE the names are
        # read, otherwise unavailable devices keep their old name in
        # the favorites tab.
        favorites_obj.sync_names(self.plugin.devices or [])
        fav_meross = favorites_obj.get_by_platform("meross")
        fav_netatmo = favorites_obj.get_by_platform("netatmo")
        fav_vesync = favorites_obj.get_by_platform("vesync")
        fav_cozytouch = favorites_obj.get_by_platform("cozytouch")
        fav_petlibro = favorites_obj.get_by_platform("petlibro")
        total_favs = (len(fav_meross) + len(fav_netatmo)
                      + len(fav_vesync) + len(fav_cozytouch)
                      + len(fav_petlibro))

        if total_favs == 0:
            # Translators: Hint in the empty favorites tab. "All
            # devices" is the name of the first tab.
            hint = self.fav_tree.AppendItem(fav_root, _(
                "No favorites yet – add them with Ctrl+B in the "
                "\"All devices\" tab"))
            self.fav_tree.SetItemData(hint, {'type': 'info'})
            # No SelectItem - the focus stays with the main tree
            return

        # All devices (unfiltered) for resolution - central mapping so
        # Cozytouch devices are not incorrectly rendered as Meross.
        all_by_platform = split_by_platform(self.plugin.devices or [])
        all_meross = all_by_platform['meross']
        all_netatmo = all_by_platform['netatmo']
        all_vesync = all_by_platform['vesync']
        all_cozytouch = all_by_platform['cozytouch']
        all_petlibro = all_by_platform['petlibro']
        
        # Temporarily redirect self.tree to fav_tree (single-threaded wx,
        # safe)
        original_tree = self.tree
        self.tree = self.fav_tree
        
        try:
            # Meross favorites
            if fav_meross:
                # Translators: Favorites group. Brand name, do not
                # translate.
                meross_node = self.fav_tree.AppendItem(fav_root, _("Meross "
                                                                   "favorites "
                                                                   "({count})").format(count=len(fav_meross)))
                self.fav_tree.SetItemData(meross_node, None)
                
                for fav_entry in fav_meross:
                    fav_uuid = fav_entry.get('uuid', '')
                    real_device, real_channel = self._find_meross_favorite(
                        all_meross, fav_uuid)

                    if real_channel is not None:
                        self._add_favorite_channel(
                            meross_node, real_device, real_channel)
                    elif real_device:
                        self._add_single_meross_device(meross_node, real_device, is_favorite_view=True)
                    else:
                        offline_item = self.fav_tree.AppendItem(
                            meross_node,
                            self._unavailable_favorite_label(
                                fav_entry, 'meross'))
                        self.fav_tree.SetItemData(offline_item, {
                            'type': 'info', 'fav_uuid': fav_uuid
                        })
                    self._prefix_fav_slot(meross_node, fav_entry)
            
            # Netatmo favorites
            if fav_netatmo:
                # Translators: Favorites group. Brand name, do not
                # translate.
                netatmo_node = self.fav_tree.AppendItem(fav_root, _("Netatmo "
                                                                    "favorites "
                                                                    "({count})").format(count=len(fav_netatmo)))
                self.fav_tree.SetItemData(netatmo_node, None)

                for fav_entry in fav_netatmo:
                    fav_uuid = fav_entry.get('uuid', '')
                    real_device = next((d for d in all_netatmo if d.unique_id == fav_uuid), None)

                    if real_device:
                        self._add_single_netatmo_device(netatmo_node, real_device, is_favorite_view=True)
                    else:
                        offline_item = self.fav_tree.AppendItem(
                            netatmo_node,
                            self._unavailable_favorite_label(
                                fav_entry, 'netatmo'))
                        self.fav_tree.SetItemData(offline_item, {
                            'type': 'info', 'fav_uuid': fav_uuid
                        })
                    self._prefix_fav_slot(netatmo_node, fav_entry)

            # VeSync favorites
            if fav_vesync:
                # Translators: Favorites group. Brand name, do not
                # translate.
                vesync_node = self.fav_tree.AppendItem(fav_root, _("VeSync "
                                                                   "favorites "
                                                                   "({count})").format(count=len(fav_vesync)))
                self.fav_tree.SetItemData(vesync_node, None)

                for fav_entry in fav_vesync:
                    fav_uuid = fav_entry.get('uuid', '')
                    real_device = next((d for d in all_vesync if d.unique_id == fav_uuid), None)

                    if real_device:
                        self._add_single_vesync_device(vesync_node, real_device, is_favorite_view=True)
                    else:
                        offline_item = self.fav_tree.AppendItem(
                            vesync_node,
                            self._unavailable_favorite_label(
                                fav_entry, 'vesync'))
                        self.fav_tree.SetItemData(offline_item, {
                            'type': 'info', 'fav_uuid': fav_uuid
                        })
                    self._prefix_fav_slot(vesync_node, fav_entry)

            # Cozytouch favorites
            if fav_cozytouch:
                # Translators: Favorites group. Brand name, do not
                # translate.
                cozytouch_node = self.fav_tree.AppendItem(
                    fav_root, _("Cozytouch favorites ({count})").format(count=len(fav_cozytouch)))
                self.fav_tree.SetItemData(cozytouch_node, None)

                for fav_entry in fav_cozytouch:
                    fav_uuid = fav_entry.get('uuid', '')
                    real_device = next((d for d in all_cozytouch if d.unique_id == fav_uuid), None)

                    if real_device:
                        self._add_single_cozytouch_device(cozytouch_node, real_device, is_favorite_view=True)
                    else:
                        offline_item = self.fav_tree.AppendItem(
                            cozytouch_node,
                            self._unavailable_favorite_label(
                                fav_entry, 'cozytouch'))
                        self.fav_tree.SetItemData(offline_item, {
                            'type': 'info', 'fav_uuid': fav_uuid
                        })
                    self._prefix_fav_slot(cozytouch_node, fav_entry)

            # Petlibro favorites
            if fav_petlibro:
                # Translators: Favorites group. Brand name, do not
                # translate.
                petlibro_node = self.fav_tree.AppendItem(
                    fav_root, _("Petlibro favorites ({count})").format(count=len(fav_petlibro)))
                self.fav_tree.SetItemData(petlibro_node, None)

                for fav_entry in fav_petlibro:
                    fav_uuid = fav_entry.get('uuid', '')
                    real_device = next((d for d in all_petlibro if d.unique_id == fav_uuid), None)

                    if real_device:
                        self._add_single_petlibro_device(petlibro_node, real_device, is_favorite_view=True)
                    else:
                        offline_item = self.fav_tree.AppendItem(
                            petlibro_node,
                            self._unavailable_favorite_label(
                                fav_entry, 'petlibro'))
                        self.fav_tree.SetItemData(offline_item, {
                            'type': 'info', 'fav_uuid': fav_uuid
                        })
                    self._prefix_fav_slot(petlibro_node, fav_entry)
        finally:
            # Reset self.tree - ALWAYS, even on error
            self.tree = original_tree

    def _update_favorites_in_place(self):
        """Brings the favorites tree up to date without rebuilding it.

        The tree is built once more into a _ShadowTree. If it has the same
        entries in the same places - the same devices, rows and actions -
        only the texts and data are written into the existing entries: the
        selection, the open groups and the focus stay untouched, and NVDA
        reads a changed value only where the focus is. Returns False,
        having changed nothing, when the entries differ; the caller then
        rebuilds.
        """
        real = self.fav_tree
        root = real.GetRootItem()
        if not root.IsOk():
            return False
        shadow = _ShadowTree()
        self.fav_tree = shadow
        try:
            self._fill_favorites_tree()
        except Exception as e:
            log.debug(f"Favorites could not be compared: {e}")
            return False
        finally:
            self.fav_tree = real
        if shadow.root is None:
            return False
        pairs = []
        if not _same_fav_entries(real, root, shadow.root, pairs):
            return False
        for item, new in pairs:
            if real.GetItemText(item) != new.text:
                real.SetItemText(item, new.text)
            real.SetItemData(item, new.data)
        return True

    def _capture_fav_tree_state(self):
        """Where the favorites tree stands: the selection and the open nodes.

        Both as chains of identities (see _tree_item_identity), the device
        tree's own helpers pointed at the favorites tree for the moment.
        """
        original_tree = self.tree
        self.tree = self.fav_tree
        try:
            selection = self._capture_selection()
            expanded = []
            root = self.fav_tree.GetRootItem()
            if root.IsOk():
                self._collect_expanded_fav_nodes(root, [], expanded)
            return selection, expanded
        except Exception as e:
            log.debug(f"Capturing the favorites tree failed: {e}")
            return [], []
        finally:
            self.tree = original_tree

    def _collect_expanded_fav_nodes(self, node, chain, expanded):
        """Appends the chain of every open node below ``node``, parents first."""
        child, cookie = self.fav_tree.GetFirstChild(node)
        while child.IsOk():
            if self.fav_tree.IsExpanded(child):
                child_chain = chain + [self._tree_item_identity(child)]
                expanded.append(child_chain)
                self._collect_expanded_fav_nodes(child, child_chain, expanded)
            child, cookie = self.fav_tree.GetNextChild(node, cookie)

    def _fav_item_at(self, chain):
        """The entry of the favorites tree ``chain`` names, or None."""
        node = self.fav_tree.GetRootItem()
        for wanted in chain:
            if wanted is None or not node.IsOk():
                return None
            child, cookie = self.fav_tree.GetFirstChild(node)
            while child.IsOk() and self._tree_item_identity(child) != wanted:
                child, cookie = self.fav_tree.GetNextChild(node, cookie)
            if not child.IsOk():
                return None
            node = child
        return node

    def _restore_fav_tree_state(self, selection, expanded):
        """Opens the nodes that were open and selects the entry again.

        If the entry is gone and the focus is in this tree, the first entry
        takes it: a selection on nothing is a focus NVDA cannot read.
        """
        original_tree = self.tree
        self.tree = self.fav_tree
        try:
            for chain in expanded:
                item = self._fav_item_at(chain)
                if item is not None and self.fav_tree.ItemHasChildren(item):
                    self.fav_tree.Expand(item)
            if self._restore_selection(selection):
                return
            if self.fav_tree.HasFocus():
                root = self.fav_tree.GetRootItem()
                if root.IsOk():
                    first, cookie = self.fav_tree.GetFirstChild(root)
                    if first.IsOk():
                        self.fav_tree.SelectItem(first)
        except Exception as e:
            log.debug(f"Restoring the favorites tree failed: {e}")
        finally:
            self.tree = original_tree

    def _set_device_label(self, device_item, label, device=None):
        """Writes the row of a device, with its slot number in the favorites.

        In the favorites tab a device row starts with the digit that
        switches it in the favorites layer ("8: ..."), which
        _prefix_fav_slot adds after the row is built. The label builders know
        nothing of it: switching a device from the favorites tab rewrote its
        row without the number, and it stayed away until the next rebuild.
        The number comes from the favorites, not from the old text, so a
        device whose name itself starts with a number keeps both.
        """
        if self.tree is getattr(self, 'fav_tree', None):
            if device is None:
                data = self.tree.GetItemData(device_item)
                if isinstance(data, dict):
                    device = data.get('channel') or data.get('device')
            uid = getattr(device, 'unique_id', None)
            slot = get_favorites().get_slot(uid) if uid else None
            if slot:
                label = f"{slot}: {label}"
        if self.tree.GetItemText(device_item) != label:
            self.tree.SetItemText(device_item, label)

    def _focus_fav_tree_item(self, device_name=None):
        """Sets the focus in the favorites tree to a matching item.

        Args:
            device_name: if given, a device with this name is searched for.
                        Otherwise the first platform node is selected.
        """
        fav_root = self.fav_tree.GetRootItem()
        if not fav_root.IsOk():
            return
        
        best_item = None
        
        # Iterate through the platform nodes
        platform_node, cookie = self.fav_tree.GetFirstChild(fav_root)
        while platform_node.IsOk():
            # If we are looking for a specific device, search in the children
            if device_name:
                child, child_cookie = self.fav_tree.GetFirstChild(platform_node)
                while child.IsOk():
                    text = self.fav_tree.GetItemText(child)
                    if device_name in text:
                        best_item = child
                        break
                    child, child_cookie = self.fav_tree.GetNextChild(platform_node, child_cookie)
                if best_item:
                    break
            
            # Remember the first platform node as a fallback
            if best_item is None:
                best_item = platform_node
            
            platform_node, cookie = self.fav_tree.GetNextChild(fav_root, cookie)
        
        if best_item and best_item.IsOk():
            self.fav_tree.SelectItem(best_item)
            self.fav_tree.EnsureVisible(best_item)
    
    def _refresh_and_focus_fav_tree(self):
        """Rebuilds the favorites tree and sets the focus afterwards.

        Only use for actions that happen directly in the favorites tab
        (e.g. Enter on 'remove from favorites') so the user does not
        lose focus.
        """
        self._refresh_favorites_tree(keep_selection=False)
        self._focus_fav_tree_item()
    
    def _on_fav_item_activated(self, event):
        """Called when Enter is pressed on an element in the favorites tree"""
        item = event.GetItem()
        if not item.IsOk():
            return
        
        data = self.fav_tree.GetItemData(item)
        
        # Category or device: expand/collapse
        if data is None or data.get('type') == 'device':
            if self.fav_tree.ItemHasChildren(item):
                if self.fav_tree.IsExpanded(item):
                    self.fav_tree.Collapse(item)
                else:
                    self.fav_tree.Expand(item)
            return
        
        # Info node: do nothing
        if data.get('type') == 'info':
            return
        
        # Action node: temporarily redirect self.tree and execute the action
        if data.get('type') == 'action':
            original_tree = self.tree
            self.tree = self.fav_tree
            try:
                self._execute_action(item, data)
            finally:
                self.tree = original_tree
    
    def _on_fav_tree_char(self, event):
        """Keyboard handler for the favorites tree view"""
        keycode = event.GetKeyCode()
        
        # ESC: close the dialog
        if keycode == wx.WXK_ESCAPE:
            self.Close()
            return
        
        # F5: refresh
        if keycode == wx.WXK_F5:
            self._on_refresh(None)
            return
        
        # Ctrl+H: show the history
        if event.ControlDown() and keycode == ord('H'):
            self._show_history_dialog()
            return
        
        # Ctrl+B: remove the favorite (in the favorites tab)
        if event.ControlDown() and keycode == ord('B'):
            self._toggle_fav_tree_favorite()
            return
        
        # Ctrl+T: announce the status
        if event.ControlDown() and keycode == ord('T'):
            self._announce_status_bar()
            return
        
        # Space: execute the action (like Enter)
        if keycode == wx.WXK_SPACE:
            item = self.fav_tree.GetSelection()
            if item.IsOk():
                evt = wx.TreeEvent(wx.wxEVT_TREE_ITEM_ACTIVATED, self.fav_tree, item)
                self._on_fav_item_activated(evt)
            return
        
        # F1: help - one text, one line per key, in a window that is read
        # line by line and on the braille display. It used to be ten pieces
        # translated one by one and glued together (a translator could not
        # reorder them) and spoken as a single utterance that could be
        # neither navigated nor stopped at the key that mattered.
        if keycode == wx.WXK_F1:
            ui.browseableMessage(
                with_settings_key(
                    # Translators: F1 help of the favorites tab: one keyboard
                    # shortcut per line. {settings} is replaced by the key of
                    # the settings button as its label names it (English:
                    # Ctrl+S); keep it on a line of its own.
                    _("Arrow keys: navigate\n"
                      "Enter or Space: execute action\n"
                      "Ctrl+B: remove favorite\n"
                      "F5: refresh\n"
                      "Ctrl+F: find device in the \"All devices\" tab\n"
                      "Ctrl+H: show history\n"
                      "Ctrl+P: platform status\n"
                      "{settings}: settings\n"
                      "Ctrl+Tab: switch to the \"All devices\" tab\n"
                      "Ctrl+T: announce status\n"
                      "Esc: close dialog"),
                    getattr(self, '_settings_shortcut', None)),
                # Translators: Title of the window with the keyboard
                # shortcuts of the favorites tab.
                _("Device favorites - keyboard shortcuts"))
            return
        
        event.Skip()
    
    def _toggle_fav_tree_favorite(self):
        """Ctrl+B in the favorites tab: remove the selected device from the favorites"""
        item = self.fav_tree.GetSelection()
        if not item.IsOk():
            # Translators: Message when no tree entry is selected.
            ui.message(_("No device selected"))
            return
        
        # The outlet first, exactly as in _toggle_favorite_for_selected: a
        # channel row carries BOTH the strip ('device') and the outlet
        # ('channel'), and the outlet is what the reader is standing on.
        #
        # Reading only 'device' here meant a favourite outlet could never
        # be removed from this tab - its key is the strip's uuid with a
        # "_ch1" suffix, so the lookup missed and answered "is not a
        # favorite" for an entry plainly listed on screen. Worse, when the
        # strip happened to be a favourite too, Ctrl+B on the outlet
        # removed the STRIP and announced the strip's name, which sounds
        # entirely plausible until the outlet is still there afterwards.
        data = self.fav_tree.GetItemData(item)
        device = None
        if data:
            device = data.get('channel') or data.get('device')

        if device is None:
            # Try the parent node
            parent = self.fav_tree.GetItemParent(item)
            if parent.IsOk():
                parent_data = self.fav_tree.GetItemData(parent)
                if parent_data:
                    device = parent_data.get('channel') or parent_data.get('device')
        
        if device is None:
            # Translators: Message when the entry belongs to no device.
            ui.message(_("No device under selection"))
            return
        
        favorites = get_favorites()
        if favorites.is_favorite(device.unique_id):
            # Determine the next device to focus (sibling item)
            next_focus_name = None
            device_item = item
            if data and data.get('type') != 'device':
                device_item = self.fav_tree.GetItemParent(item)
            parent_node = self.fav_tree.GetItemParent(device_item)
            if parent_node.IsOk():
                next_sib = self.fav_tree.GetNextSibling(device_item)
                if next_sib.IsOk():
                    next_focus_name = self.fav_tree.GetItemText(next_sib).split(" (")[0]
                else:
                    prev_sib = self.fav_tree.GetPrevSibling(device_item)
                    if prev_sib.IsOk():
                        next_focus_name = self.fav_tree.GetItemText(prev_sib).split(" (")[0]
            
            favorites.remove(device.unique_id)
            tones.beep(500, 50)
            # Translators: Confirmation after removing from the favorites.
            ui.message(_("{name}: removed from favorites").format(name=device.name))
            # Rebuild + focus in the fav tree (the user is here)
            self._refresh_favorites_tree(keep_selection=False)
            self._focus_fav_tree_item(next_focus_name)
        else:
            # Translators: Hint when the device is not a favorite.
            ui.message(_("{name}: is not a favorite").format(name=device.name))
    
    # ----------------------------------------------------------
    # History dialog
    # ----------------------------------------------------------
