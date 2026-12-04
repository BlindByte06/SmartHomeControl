# -*- coding: utf-8 -*-
"""
Meross cloud API handler
Communicates with the Meross cloud API.
The device classes (MerossDevice, MerossOfflineDevice, MerossChannel)
live in meross_devices.py.

"""

import asyncio
import threading
import time
from logHandler import log

from .errors import log_failure
from .constants import (
    MEROSS_METRICS_MIN_INTERVAL,
    MEROSS_HOURLY_BUDGET,
    MEROSS_BUDGET_BURST,
    MEROSS_BUDGET_RESERVE,
    MEROSS_THROTTLE_NOTIFY_COOLDOWN,
    MEROSS_BATTERY_POLL_INTERVAL,
    MEROSS_BATTERY_RETRY_INTERVAL,
)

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

from . import meross_devices as _meross
from .meross_devices import (
    load_meross,
    MerossDevice,
    MerossOfflineDevice,
    is_sensor_type,
    _auto_configure_custom_names,
    set_subdevice_battery,
    hub_battery_poll_due,
    mark_hub_battery_attempt,
)


def _own_device(wrapper, candidates):
    """The object among ``candidates`` that belongs to ``wrapper``.

    A lookup by uuid is not enough: every sensor on a hub carries the hub's
    uuid, so ``find_devices(device_uuids=[uuid])`` returns the hub and all
    its sensors, the hub first. Taking the first one handed every sensor
    the HUB as its device after the first poll - an MS100 then read the
    first sensor of the hub instead of itself (two on one hub showed the
    same temperature), and a leak sensor had no state at all. A sensor is
    matched by its subdevice id, anything else by having none.
    """
    sub_id = getattr(wrapper, '_subdevice_id', None)
    for candidate in candidates or ():
        if getattr(candidate, 'subdevice_id', None) == sub_id:
            return candidate
    return None


# What one async_update() of a class in meross_iot sends to the cloud, for the
# classes that send something other than one message. meross_iot puts a
# device's class together from mixins, and every mixin with an update of its
# own adds its command and then calls the next one: a plug that reports
# Appliance.System.Runtime sends System.All AND System.Runtime, a hub
# System.All and its sensor query. BaseDevice and GenericSubDevice send
# nothing themselves.
_UPDATE_MESSAGES = {
    'BaseDevice': 0,
    'GenericSubDevice': 0,
    'RollerShutterTimerMixin': 2,   # configuration and position
}


def _update_cost(device):
    """Cloud messages one ``async_update()`` of ``device`` sends.

    The hourly budget used to be charged one message per poll whatever the
    device was. A plug with the runtime mixin sends two, a hub with its
    sensors two or three, so with the device menu open (a poll every 30
    seconds) a plug could reach some 270 messages an hour - over the 200
    Meross allows - while the budget had counted 150.
    """
    cost = 0
    for cls in type(device).__mro__:
        if 'async_update' in vars(cls):
            cost += _UPDATE_MESSAGES.get(cls.__name__, 1)
    return max(1, cost)


# ---- One thread excepthook for all Meross sessions ----
# paho-mqtt's thread dies with "Event loop is closed" when a message arrives
# after the session's event loop has gone (known meross_iot issue).
# threading.excepthook is PROCESS-WIDE, so the hook filters strictly and
# hands everything else to the hook that was there before.
#
# Installed once and counted. Every session used to install a hook of its
# own and put the previous one back when it ended - but only if its own was
# still the current one. With two sessions overlapping (the credential check
# of the settings beside the running session, a re-login) the order never
# worked out, and the hook of a session long gone stayed in the process.
_excepthook_lock = threading.Lock()
_excepthook_users = 0
_excepthook_original = None


def _mqtt_safe_excepthook(args):
    if (isinstance(args.exc_value, RuntimeError)
            and "Event loop is closed" in str(args.exc_value)
            and args.thread and 'paho-mqtt' in (args.thread.name or '')):
        log.debug("MQTT thread: event loop already closed (harmless, ignored)")
        return
    original = _excepthook_original
    if original is not None:
        original(args)


def _acquire_excepthook():
    global _excepthook_users, _excepthook_original
    with _excepthook_lock:
        _excepthook_users += 1
        current = getattr(threading, 'excepthook', None)
        if current is not None and current is not _mqtt_safe_excepthook:
            _excepthook_original = current
            threading.excepthook = _mqtt_safe_excepthook


def _release_excepthook():
    global _excepthook_users, _excepthook_original
    with _excepthook_lock:
        _excepthook_users = max(0, _excepthook_users - 1)
        if _excepthook_users:
            return
        # Put the previous hook back only if ours is still installed -
        # otherwise a hook set by another party in the meantime would be
        # silently overwritten.
        if (_excepthook_original is not None
                and threading.excepthook is _mqtt_safe_excepthook):
            threading.excepthook = _excepthook_original
        _excepthook_original = None


class MerossAPI:
    """Meross cloud API handler"""
    
    def __init__(self):
        # Loads meross_iot on first use - see load_meross.
        if not load_meross():
            raise ImportError(
                "meross_iot is not installed.\n"
                "Install it with: pip install meross-iot"
            )
        
        self.http_client = None
        self.manager = None
        self.loop = None
        self.loop_thread = None
        self._running = False
        self._push_handler_registered = False

        # Push notification callback for external status changes (Alexa, app,
        # etc.)
        self._on_device_state_changed_callback = None
        self._device_state_cache = {}  # cache for status comparison: {uuid: is_on}
        self._wrapped_devices = []  # reference to MerossDevice wrappers (for channel updates)
        # Protects _wrapped_devices: set from the main/dialog thread, read
        # from the MQTT push thread.
        self._wrapped_devices_lock = threading.Lock()

        # ---- Meross cloud rate limit protection (200 messages/h per device)
        # ----
        # Token bucket per device: {uuid: {'tokens': float, 'last': ts}}. Hard-
        # caps ALL cloud queries at MEROSS_HOURLY_BUDGET/hour.
        self._msg_budget = {}
        # The bucket is read and written on the event loop thread (the
        # polls) and on the caller's thread (the consumption queries).
        self._budget_lock = threading.Lock()
        # Timestamp of the last power metric query per device (decoupled from
        # the status poll).
        self._last_metrics_fetch = {}
        # Cache of the daily consumptionX values: {uuid: (timestamp, data)}
        self._consumption_cache = {}
        # Callback that informs the user when throttling kicks in (set by the
        # plugin).
        self._on_throttle_callback = None
        self._last_throttle_notify = 0.0  # cooldown anchor for the throttle announcement

        # A device that was OFFLINE at login is not enrolled in the manager's
        # registry (discovery only enrolls online devices). When it later comes
        # online it sends a push (e.g. SYSTEM_ONLINE) that meross_iot logs as a
        # WARNING ("device not available in the local registry"). We enroll such
        # devices on demand via a single-device discovery; this dict rate-limits
        # those attempts per UUID.
        self._unknown_device_discovery_ts = {}

    def set_throttle_callback(self, callback):
        """Registers a callback that is called once (with cooldown) when cloud
        queries are throttled because of the Meross hourly limit.

        Args:
            callback: parameterless function; should marshal to the UI
                thread-safely (e.g. via wx.CallAfter).
        """
        self._on_throttle_callback = callback

    def _consume_budget(self, uuid, cost=1, reserve=0):
        """Token bucket per device. Returns True if ``cost`` tokens were
        available (and consumes them), otherwise False (skip the query).

        ``reserve`` keeps that many tokens untouched: routine background polls
        pass MEROSS_BUDGET_RESERVE so they can never use up the last tokens,
        while user-initiated queries (consumption, switching) pass 0 and
        therefore always get through.

        Runs on the event loop thread (the polls) and on the caller's thread
        (get_daily_consumption and its bulk variant), so read and write
        happen under ``_budget_lock``: without it two of them could both
        read the same count and one deduction got lost. A plain lock is
        fine on the event loop - nothing awaits while it is held.
        """
        if not uuid:
            return True
        now = time.time()
        rate = MEROSS_HOURLY_BUDGET / 3600.0  # tokens per second
        with self._budget_lock:
            st = self._msg_budget.get(uuid)
            if st is None:
                st = {'tokens': float(MEROSS_BUDGET_BURST), 'last': now}
                self._msg_budget[uuid] = st
            # Refill the tokens based on the elapsed time (capped at the burst)
            st['tokens'] = min(MEROSS_BUDGET_BURST, st['tokens'] + (now - st['last']) * rate)
            st['last'] = now
            if st['tokens'] >= cost + reserve:
                st['tokens'] -= cost
                return True
            return False

    def _charge_budget(self, uuid, cost=1):
        """Deducts a message the user sent - switching, a colour, a mode.

        Never refuses: what the user asked for always goes out. But the
        cloud counts it like any other message, and the bucket did not, so
        after a run of switching it still promised the polls a budget that
        was already spent. The bucket may go below zero; the polls then
        wait until it has refilled. Floored at minus the burst, so even a
        long run of switching holds the polls back for ten minutes at most.
        """
        if not uuid:
            return
        now = time.time()
        rate = MEROSS_HOURLY_BUDGET / 3600.0
        with self._budget_lock:
            st = self._msg_budget.get(uuid)
            if st is None:
                st = {'tokens': float(MEROSS_BUDGET_BURST), 'last': now}
                self._msg_budget[uuid] = st
            st['tokens'] = min(MEROSS_BUDGET_BURST, st['tokens'] + (now - st['last']) * rate)
            st['last'] = now
            st['tokens'] = max(-float(MEROSS_BUDGET_BURST), st['tokens'] - cost)

    def _budget_exhausted(self, uuid, cost=1):
        """True when the bucket is REALLY empty, not merely down to the reserve.

        Only then is the throttle announcement warranted: a poll stopped by the
        reserve is intended behaviour and must not be reported to the user.
        """
        with self._budget_lock:
            st = self._msg_budget.get(uuid)
            return bool(st) and st['tokens'] < cost

    def _notify_throttle(self, device_name=None):
        """Informs the user at most every MEROSS_THROTTLE_NOTIFY_COOLDOWN
        seconds that throttling is active because of the cloud limit.

        The throttling ALWAYS applies only to the single device that used up
        its own hourly budget (the Meross limit is per device). Therefore
        ``device_name`` is passed to the callback so the announcement names
        this specific device instead of sounding global.
        """
        now = time.time()
        if now - self._last_throttle_notify < MEROSS_THROTTLE_NOTIFY_COOLDOWN:
            return
        self._last_throttle_notify = now
        cb = self._on_throttle_callback
        if cb:
            try:
                cb(device_name)
            except Exception as e:
                log.debug(f"Ignored error in _notify_throttle: {e}")

    def set_device_state_changed_callback(self, callback):
        """
        Registers a callback for device status changes (push notifications).

        The callback is called when a device is switched on or off externally
        (Alexa, app, etc.).

        Args:
            callback: function with signature callback(device_name,
                     new_state, device_uuid, channel_name=None,
                     channel_index=None)
                     device_name: name of the device (str)
                     new_state: True = switched on, False = switched off
                     device_uuid: UUID of the device (str)
                     channel_name: name of the outlet, multi-channel only
                     channel_index: index of the outlet, multi-channel only
        """
        self._on_device_state_changed_callback = callback
        log.info("Push notification callback registered")
    
    def set_wrapped_devices(self, devices):
        """
        Sets the reference to MerossDevice wrappers for channel updates on push notifications.

        Under the same lock as the read in
        ``_process_toggle_notification``: the list is replaced in several
        places (login, reload, device refresh), and a push falling into that
        window used to see an empty or stale list.

        Args:
            devices: list of MerossDevice wrapper objects
        """
        with self._wrapped_devices_lock:
            self._wrapped_devices = list(devices) if devices else []
    
    def _handle_device_push_notification(self, push_notification, target_devices=None):
        """
        Processes push notifications from Meross devices.

        This method is called when a device changes its status
        (e.g. via Alexa, the Meross app, a physical switch, etc.)

        Args:
            push_notification: the push notification object
            target_devices: list of affected devices (provided by meross_iot)
        """
        try:
            # Extract information from the push notification
            namespace = push_notification.namespace if hasattr(push_notification, 'namespace') else None
            originating_device_uuid = push_notification.originating_device_uuid if hasattr(push_notification, 'originating_device_uuid') else None
            raw_data = push_notification.raw_data if hasattr(push_notification, 'raw_data') else {}
            
            log.debug(f"Push notification received: namespace={namespace}, UUID={originating_device_uuid}, Devices={len(target_devices) if target_devices else 0}")
            
            # Process toggle events (on/off). The namespace can be:
            # Namespace.CONTROL_TOGGLEX, Namespace.CONTROL_TOGGLE, etc.
            namespace_str = str(namespace).upper() if namespace else ""
            
            # Check for toggle namespaces (cover different spellings)
            is_toggle_event = any(toggle_type in namespace_str for toggle_type in [
                'TOGGLEX', 'TOGGLE', 'CONTROL_TOGGLEX', 'CONTROL_TOGGLE'
            ])
            
            if is_toggle_event:
                self._process_toggle_notification(originating_device_uuid, raw_data, target_devices)
            
        except Exception as e:
            log.debug(f"Failed to process the push notification: {e}")
    
    @staticmethod
    def _known_toggle_state(wrapped_device, channels, is_multi_channel, ch_num):
        """The on/off state the add-on currently shows for a device or outlet.

        None when there is nothing trustworthy to compare with: no wrapper,
        an offline stand-in (its state is a default, not a reading) or a
        state meross_iot has not delivered yet.
        """
        if wrapped_device is None or getattr(wrapped_device, 'is_offline', False):
            return None
        try:
            if is_multi_channel:
                for ch in channels:
                    if getattr(ch, 'channel_index', None) == ch_num:
                        state = ch.is_on
                        break
                else:
                    return None
            else:
                state = wrapped_device.is_on
        except Exception:
            return None
        return state if isinstance(state, bool) else None

    def _process_toggle_notification(self, device_uuid, raw_data, target_devices=None):
        """Processes toggle notifications (on/off)"""
        try:
            if not self._on_device_state_changed_callback:
                log.debug("No callback registered - skipping")
                return
            
            # Extract the new status and channel info from raw_data. Format:
            # {'togglex': [{'channel': 0, 'onoff': 1, 'lmTime': ...}, ...]} or
            # {'toggle': {'onoff': 1}}
            
            # For multi-channel devices: extract all channel states from the
            # togglex list
            channel_states = {}  # {channel_num: (onoff, lmTime)}
            
            if 'togglex' in raw_data:
                togglex = raw_data['togglex']
                if isinstance(togglex, list):
                    for item in togglex:
                        if isinstance(item, dict):
                            ch_num = item.get('channel')
                            onoff = item.get('onoff', 0) == 1
                            lm_time = item.get('lmTime', 0)
                            if ch_num is not None:
                                channel_states[ch_num] = (onoff, lm_time)
            elif 'toggle' in raw_data:
                toggle = raw_data['toggle']
                if isinstance(toggle, dict):
                    channel_states[0] = (toggle.get('onoff', 0) == 1, toggle.get('lmTime', 0))
            
            if not channel_states:
                return
            
            # Find the device name - use target_devices if available (faster!)
            # Translators: Placeholder when the device name cannot be
            # determined.
            device_name = _("Unknown device")
            actual_uuid = device_uuid
            raw_device_obj = None  # the meross_iot device object
            
            if target_devices and len(target_devices) > 0:
                raw_device_obj = target_devices[0]
                device_name = raw_device_obj.name if hasattr(raw_device_obj, 'name') else _("Unknown "
                                                                                            "device")
                actual_uuid = raw_device_obj.uuid if hasattr(raw_device_obj, 'uuid') else device_uuid
            elif device_uuid and self.manager:
                devices = self.manager.find_devices(device_uuids=[device_uuid])
                if devices:
                    raw_device_obj = devices[0]
                    device_name = raw_device_obj.name
                    actual_uuid = raw_device_obj.uuid
            
            if not actual_uuid:
                log.debug("No device UUID found - skipping")
                return
            
            # Find the MerossDevice wrapper for multi-channel devices.
            # Under the same lock as set_wrapped_devices() so a half
            # replaced list is never seen here (a push falling into exactly
            # that window after login/reload used to run through the
            # single-channel branch: all channels then shared the cache key
            # and the announcement used the device instead of outlet name).
            wrapped_device = None
            with self._wrapped_devices_lock:
                for wd in (self._wrapped_devices or []):
                    if getattr(wd, 'uuid', None) == actual_uuid:
                        wrapped_device = wd
                        break

            # A device the registry does not know (offline at the sign-in,
            # switched before its late registration was through) still has a
            # name here: its offline wrapper carries the one from the account.
            # Without this the change was announced, and written to the
            # history, as the translated placeholder "Unknown device".
            if raw_device_obj is None and wrapped_device is not None:
                device_name = getattr(wrapped_device, 'name', None) or device_name

            is_multi_channel = bool(
                wrapped_device is not None
                and getattr(wrapped_device, 'is_multi_channel', False))
            channels = []
            if is_multi_channel and hasattr(wrapped_device, 'get_channels'):
                channels = wrapped_device.get_channels() or []

            # Second source: more than one togglex entry means
            # multi-channel even if no wrapper was found (yet). At least the
            # cache key per channel is then right and the second channel does
            # not overwrite the state of the first.
            if not is_multi_channel and len(channel_states) > 1:
                log.debug(
                    f"Push for {actual_uuid}: {len(channel_states)} channels but no "
                    f"wrapper - treating it as multi-channel")
                is_multi_channel = True

            # Known channel indices of the wrapper. This tests membership
            # instead of the NUMBER 0: meross_iot always marks channel 0 as
            # master even when it really is an outlet, whose change was then
            # silently swallowed. An empty set (no wrapper) filters
            # nothing.
            known_indices = {
                idx for idx in (getattr(ch, 'channel_index', None) for ch in channels)
                if idx is not None
            }

            # Process each channel and find changes. Cache key for multi-
            # channel devices: uuid_channel (e.g. "abc123_1")
            # (channel name, new state, outlet index) - the index only for an
            # outlet the wrapper knows, None otherwise.
            changed_channels = []

            for ch_num, (ch_state, lm_time) in channel_states.items():
                # Skip the master channel - recognised by membership in
                # the wrapper's outlets, not by its number.
                if is_multi_channel and known_indices and ch_num not in known_indices:
                    continue

                # Cache key: UUID + channel for multi-channel, only UUID for
                # single-channel
                cache_key = f"{actual_uuid}_{ch_num}" if is_multi_channel else actual_uuid
                # Compared against what the add-on shows, not only against
                # the last push: a power strip reports EVERY outlet in each
                # push, and the cache is empty after a sign-in. The first push
                # then announced - and wrote to the history as switched
                # elsewhere - the outlet nobody had touched ("garden: shed
                # light: off" when only the garden light was switched on).
                known = self._known_toggle_state(
                    wrapped_device, channels, is_multi_channel, ch_num)
                cached_state = (known if known is not None
                                else self._device_state_cache.get(cache_key))
                self._device_state_cache[cache_key] = ch_state

                if cached_state == ch_state:
                    continue
                
                # Find the channel name
                ch_name = device_name  # fallback
                outlet = None
                if is_multi_channel and channels:
                    for ch in channels:
                        if getattr(ch, 'channel_index', None) == ch_num:
                            ch_name = ch.name
                            outlet = ch_num
                            # Update the channel status in the wrapper. The
                            # channel opens a SHORT grace window in which a
                            # concurrent poll will not overwrite this fresher
                            # value - see MerossChannel._update_status(). It is
                            # deliberately not a permanent "don't poll me" flag.
                            if hasattr(ch, 'mark_push_update'):
                                ch.mark_push_update(ch_state)
                            break
                
                changed_channels.append((ch_name, ch_state, outlet))
            
            # Send a callback for each changed channel
            for ch_name, ch_state, outlet in changed_channels:
                # channel_name_for_callback is the channel name for dialog
                # updates; the outlet index lets the history file the change
                # under the outlet instead of the strip.
                channel_name_for_callback = ch_name if is_multi_channel else None
                self._on_device_state_changed_callback(
                    ch_name, ch_state, actual_uuid, channel_name_for_callback,
                    outlet)
            
            # If there are no changes for multi-channel, but it is a single-
            # channel device
            if not changed_channels and not is_multi_channel:
                # Fallback for single-channel devices (channel 0 only)
                if 0 in channel_states:
                    new_state = channel_states[0][0]
                    cache_key = actual_uuid
                    cached_state = self._device_state_cache.get(cache_key)
                    if cached_state != new_state:
                        self._device_state_cache[cache_key] = new_state
                        self._on_device_state_changed_callback(device_name, new_state, actual_uuid, None)
            
        except Exception as e:
            # No exc_info: could leak tokens/headers in the stack trace.
            log.error(f"Failed to process the toggle notification: {type(e).__name__}: {e}")
    
    def _start_event_loop(self):
        """Starts the event loop in a separate thread"""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        
        # The thread excepthook that swallows paho-mqtt's "Event loop is
        # closed" - shared by all sessions, see _acquire_excepthook.
        _acquire_excepthook()

        try:
            # Run the loop blocking until _cleanup() stops it via
            # call_soon_threadsafe(self.loop.stop). Previously a busy poll ran
            # here (run_until_complete(asyncio.sleep(0.1)) in a while loop)
            # that woke up 10x/second and needlessly drew CPU/battery.
            # run_forever() instead sleeps until there is actual work (MQTT
            # callbacks, queued coroutines).
            self.loop.run_forever()
        finally:
            # Cleanup: cancel all pending tasks
            try:
                pending = asyncio.all_tasks(self.loop)
                for task in pending:
                    task.cancel()
                if pending:
                    self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            except Exception as e:
                log.debug(f"Event loop cleanup error: {e}")
            finally:
                try:
                    self.loop.close()
                    log.info("Event loop shut down cleanly")
                except Exception as e:
                    log.debug(f"Event loop close error: {e}")
                _release_excepthook()
    
    def _run_async(self, coro, timeout=120):
        """Runs a coroutine on the event loop thread.

        Uses the future from ``run_coroutine_threadsafe`` directly. If the
        timeout expires, the coroutine is CANCELLED in the loop - previously
        it kept running unnoticed after the timeout and held connections/
        resources.
        """
        if not self.loop or self.loop.is_closed():
            # Translators: Error message when the background loop the Meross
            # library needs is gone.
            raise RuntimeError(_("Event loop not available"))

        import concurrent.futures
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()  # do not let the coroutine keep running
            raise TimeoutError(
                f"Meross operation aborted after {timeout}s (timeout)")
    
    def login(self, email, password, api_base_url="https://iotx-eu.meross.com"):
        """
        Logs in to the Meross cloud

        The password is not stored in self; it is passed as an argument to
        the async login coroutine and discarded immediately after
        _run_async() - so no permanent plain text stays in memory.

        Args:
            email: Meross account email
            password: Meross account password
            api_base_url: Meross API base URL (default: EU server)
        """
        if not email or not password:
            # Translators: Validation error when email or password is missing.
            raise ValueError(_("Email and password required"))

        self.api_base_url = api_base_url
        self.email = email

        log.info(f"Meross API: starting login (server: {api_base_url})...")

        # Set the running flag BEFORE the thread start
        self._running = True

        # Start the event loop thread (threading/time are module imports;
        # _i instead of _ so the gettext _ is not shadowed)
        self.loop_thread = threading.Thread(target=self._start_event_loop, daemon=True)
        self.loop_thread.start()

        # Wait until the loop is running
        for _i in range(50):  # 5 seconds max
            if self.loop and self.loop.is_running():
                break
            time.sleep(0.1)
        else:
            self._running = False
            # Translators: Error message when the Meross event loop does not
            # start.
            raise RuntimeError(_("Event loop could not be started"))

        try:
            self._run_async(self._login(password))
        except (ConnectionError, TimeoutError, OSError) as e:
            # WARNING: no network at startup is not a fault, and an ERROR
            # plays NVDA's error sound (see NetatmoAPI._log_network_error).
            log.warning(f"Login failed - network error: {e}")
            self._cleanup()
            # Translators: Error message when the Meross login fails for
            # network reasons. {error} = technical detail.
            raise ConnectionError(_("Connection error: {error}").format(error=e))
        except Exception as e:
            log_failure("Meross login failed", e)
            self._cleanup()
            raise
        finally:
            password = None
            del password
    
    def _extract_power_from_metrics(self, metrics):
        """Extracts the power consumption from electricity metrics.

        Args:
            metrics: PowerInfo object from async_get_instant_metrics()

        Returns:
            float: power consumption in watts (W), or None on error
        """
        try:
            if metrics is None:
                return None
            
            if hasattr(metrics, 'power') and metrics.power is not None:
                return round(metrics.power, 1)
            
            return None
        except Exception as e:
            log.debug(f"Failed to extract the power data: {e}")
            return None
        
    async def _login(self, password):
        """Internal async login function. Password as a local argument, not in
        self - so it is collected by the GC after the function ends.
        """
        try:
            self.http_client = await _meross.MerossHttpClient.async_from_user_password(
                api_base_url=self.api_base_url,
                email=self.email,
                password=password
            )
        finally:
            password = None
            del password

        self.manager = _meross.MerossManager(http_client=self.http_client)
        await self.manager.async_init()

        # Register the push notification handler for external status changes
        self.manager.register_push_notification_handler_coroutine(
            self._async_push_notification_handler
        )
        # meross_iot logs an ERROR when a handler is unregistered that never
        # was - see _close_manager.
        self._push_handler_registered = True
        log.info("Meross API: login successful, push notifications enabled")
    
    async def _async_push_notification_handler(self, push_notification, target_devices=None, manager=None):
        """
        Async handler for push notifications (called by meross_iot)

        Args:
            push_notification: the push notification object
            target_devices: list of affected devices (from meross_iot)
            manager: the MerossManager (from meross_iot)
        """
        try:
            self._handle_device_push_notification(push_notification, target_devices)
        except Exception as e:
            log.debug(f"Push notification handler error: {e}")

        # If the push is for a device that is not in the registry (typically a
        # device that was offline at login and just came back online), enroll it
        # via a single-device discovery. This makes the device usable again AND
        # stops the recurring meross_iot "device not available in the local
        # registry" warnings for it.
        try:
            if not target_devices:
                uuid = getattr(push_notification, 'originating_device_uuid', None)
                await self._enroll_unknown_device_if_needed(uuid)
        except Exception as e:
            log.debug(f"Ignored error while registering a device late: {e}")

    async def _enroll_unknown_device_if_needed(self, uuid):
        """Enrolls a device that sent a push but is not in the local registry.

        meross_iot's discovery only enrolls ONLINE devices, so a device that was
        offline at login stays unknown until it is rediscovered. When such a
        device comes online it emits pushes the manager cannot route (and logs a
        WARNING). A single-device discovery re-enrolls it. Rate-limited per UUID
        so an online-flapping device does not trigger repeated cloud calls.
        """
        if not uuid or not self.manager:
            return
        # Already known? Then nothing to do (and no more warnings will occur).
        try:
            if self.manager.find_devices(device_uuids=[uuid]):
                return
        except Exception as e:
            log.debug(f"Ignored error in _enroll_unknown_device_if_needed: {e}")

        now = time.time()
        last = self._unknown_device_discovery_ts.get(uuid, 0.0)
        # Cooldown reuses the battery retry interval (5 min) as a sensible floor.
        if (now - last) < MEROSS_BATTERY_RETRY_INTERVAL:
            return
        # Record the attempt BEFORE awaiting so concurrent pushes do not pile up.
        self._unknown_device_discovery_ts[uuid] = now

        try:
            log.info(f"Meross: device {uuid} not registered - starting a targeted discovery")
            await self.manager.async_device_discovery(meross_device_uuid=uuid)
            # Said only when it is true: the discovery enrols a device only
            # if the account lists it as online by now.
            if self.manager.find_devices(device_uuids=[uuid]):
                log.info(f"Meross: device {uuid} registered late")
            else:
                log.info(f"Meross: device {uuid} still not listed as online "
                         f"- not registered")
        except Exception as e:
            log.debug(f"Targeted discovery for {uuid} failed: {type(e).__name__}: {e}")
    
    def get_devices(self):
        """
        Fetches all available devices (incl. offline devices)

        Returns:
            list of MerossDevice and MerossOfflineDevice objects
        """
        if not self._running:
            raise RuntimeError(_("Not logged in"))
        
        log.debug("Meross API: fetching the devices...")
        
        async def _get_devices():
            # 1. Fetch ALL devices from the HTTP API (incl. offline)
            all_http_devices = await self.http_client.async_list_devices()
            log.debug(f"HTTP API lists {len(all_http_devices)} device(s) (offline included)")
            
            # 2. Perform the normal discovery (enrolls only online devices)
            await self.manager.async_device_discovery()
            online_devices = self.manager.find_devices()
            log.info(f"Meross API: {len(online_devices)} online device(s) found - starting the parallel update...")
            
            # 3. Update the status of all ONLINE devices IN PARALLEL (with
            # optimized timeouts). IMPORTANT: hubs (MSH300, MSH450) need LONGER
            # timeouts because they also have to load subdevices (sensors like
            # MS100, MS130)!
            async def update_device(device):
                try:
                    # Check whether it is a hub (has a get_subdevices method or
                    # starts with msh)
                    device_type = device.type.lower() if hasattr(device, 'type') else ''
                    is_hub = hasattr(device, 'get_subdevices') or 'msh' in device_type
                    
                    # Hubs need LONGER timeouts (10s instead of 4s) because
                    # they have to load subdevices. Loading subdevices can be
                    # slow, especially with several sensors
                    timeout = 10.0 if is_hub else 4.0
                    
                    await asyncio.wait_for(device.async_update(), timeout=timeout)
                    
                    # For hubs: explicitly wait for subdevices (important for
                    # sensors!)
                    if is_hub and hasattr(device, 'get_subdevices'):
                        try:
                            # Wait briefly so subdevice events can arrive
                            await asyncio.sleep(0.5)
                            subdevices = list(device.get_subdevices()) if callable(device.get_subdevices) else []
                            if subdevices:
                                log.debug(f"Hub {device.name}: {len(subdevices)} subdevice(s) found")
                        except Exception as e:
                            log.debug(f"Hub {device.name}: subdevice query failed: {e}")
                    
                    # For ElectricityMixin devices: also load instant metrics
                    # (power consumption)
                    metrics = None
                    if hasattr(device, 'async_get_instant_metrics'):
                        try:
                            # OPTIMIZED: 2s -> 1.5s for metrics (most devices
                            # answer in <0.5s)
                            metrics = await asyncio.wait_for(
                                device.async_get_instant_metrics(), 
                                timeout=1.5
                            )
                        except asyncio.TimeoutError:
                            log.debug(f"Metrics timeout for {device.name} (1.5s) - skipping")
                        except Exception as e:
                            log.debug(f"Electricity data not available for {device.name}: {e}")
                    
                    return (device, True, metrics)  # device + success status + metrics
                    
                except asyncio.TimeoutError:
                    is_hub = hasattr(device, 'get_subdevices') or 'msh' in (device.type.lower() if hasattr(device, 'type') else '')
                    timeout_used = 10.0 if is_hub else 4.0
                    log.warning(f"Update timed out for {device.name} ({timeout_used}s) - adding the device anyway")
                    return (device, False, None)  # keep the device, but without complete data
                except Exception as e:
                    log.debug(f"Update failed for {device.name}: {e}")
                    return (device, False, None)
            
            update_tasks = [update_device(d) for d in online_devices]
            results = await asyncio.gather(*update_tasks, return_exceptions=True)
            
            # Filter only successful updates (but keep all devices!)
            successful = sum(1 for result in results if isinstance(result, tuple) and len(result) >= 2 and result[1])
            log.info(f"Device update finished: {successful}/{len(online_devices)} successful")
            
            # 4. Create MerossDevice wrappers for ALL ONLINE devices (even with
            # timeout)
            online_device_wrappers = []
            hub_devices = []  # collect hub devices for the later subdevice check
            
            for result in results:
                if isinstance(result, tuple):
                    device, success, metrics = result
                    try:
                        wrapper = MerossDevice(device)
                        # If we have metrics, store the complete PowerInfo
                        # object
                        if metrics is not None:
                            wrapper._cached_metrics = metrics
                        online_device_wrappers.append(wrapper)
                        
                        # Collect hubs for the subdevice check
                        if wrapper.is_hub:
                            hub_devices.append(device)
                        
                        if not success:
                            log.info(f"Device {wrapper.name} added without a complete status (timeout)")
                    except Exception as e:
                        log.error(f"Failed to create the MerossDevice wrapper for {device.name}: {e}")
            
            # 4b. IMPORTANT: explicitly fetch all subdevices of hubs and add
            # them. This fixes the problem that sensors (MS100, MS130) are
            # sometimes missing when their hub timed out or was slow. DUPLICATE
            # CHECK: unique via wrapper.unique_id. Important: all sensors of
            # ONE hub share the same device.uuid (the hub UUID). Only unique_id
            # (= hub UUID + subdevice ID) makes each sensor unique AND stays
            # stable across all collection passes.
            existing_ids = {d.unique_id for d in online_device_wrappers}
            subdevice_wrappers = []

            for hub_device in hub_devices:
                try:
                    if hasattr(hub_device, 'get_subdevices'):
                        subdevices = list(hub_device.get_subdevices()) if callable(hub_device.get_subdevices) else []
                        for subdev in subdevices:
                            subdev_type = getattr(subdev, 'type', '').lower() if hasattr(subdev, 'type') else ''

                            # Only known sensors (central model list)
                            if not is_sensor_type(subdev_type):
                                continue

                            try:
                                wrapper = MerossDevice(subdev)
                            except Exception as e:
                                log.debug(f"Creating the subdevice wrapper failed: {e}")
                                continue

                            # DUPLICATE CHECK via the stable, unique unique_id
                            if wrapper.unique_id in existing_ids:
                                continue

                            subdevice_wrappers.append(wrapper)
                            existing_ids.add(wrapper.unique_id)
                            log.info(f"Sensor subdevice added late: {wrapper.name} ({wrapper.type})")
                except Exception as e:
                    log.debug(f"Subdevice query for hub {hub_device.name} failed: {e}")
            
            # Add subdevices found afterwards to the list
            if subdevice_wrappers:
                log.info(f"{len(subdevice_wrappers)} sensor(s) added late from hubs")
                online_device_wrappers.extend(subdevice_wrappers)
            
            online_uuids = {d.uuid for d in online_device_wrappers}
            
            # 5. Find NOT-ENROLLED devices (in the HTTP list but not
            # successfully enrolled). IMPORTANT: distinguish between OFFLINE
            # (online_status != ONLINE) and ENROLLMENT-FAILED (online but
            # timeout)
            not_enrolled_http_devices = []
            truly_offline_devices = []  # only for genuinely offline devices
            enrollment_failed_devices = []  # for online devices with an enrollment timeout
            
            for http_dev in all_http_devices:
                if http_dev.uuid not in online_uuids:
                    # The device is in the HTTP list but not successfully
                    # enrolled
                    not_enrolled_http_devices.append(http_dev)
                    
                    # Check whether the device is REALLY offline or only had an
                    # enrollment timeout
                    if http_dev.online_status == _meross.OnlineStatus.ONLINE:
                        # The device is ONLINE according to the HTTP API but
                        # enrollment failed. Typical for devices like the
                        # MOD150 (diffuser) that are slow/problematic during
                        # enrollment
                        enrollment_failed_devices.append(http_dev)
                        log.warning(f"Enrollment failed but ONLINE: {http_dev.dev_name} ({http_dev.device_type}) - UUID: {http_dev.uuid}")
                    else:
                        # The device is really offline
                        truly_offline_devices.append(http_dev)
                        log.debug(f"Offline device found: {http_dev.dev_name} ({http_dev.device_type})")
            
            # 6. Create MerossOfflineDevice wrappers ONLY for REALLY OFFLINE
            # devices
            offline_device_wrappers = [MerossOfflineDevice(http_dev) for http_dev in truly_offline_devices]
            
            # 7. For enrollment-failed ONLINE devices: second enrollment
            # attempt (single try)
            retry_success_devices = []
            retry_failed_devices = []
            
            if enrollment_failed_devices:
                log.info(f"Retrying enrollment for {len(enrollment_failed_devices)} online device(s) that timed out before...")
                
                async def retry_single_device(http_dev):
                    try:
                        # OPTIMIZED: first check whether the device is already
                        # enrolled in the manager. NO repeated
                        # async_device_discovery() - that takes ~25s per call!
                        enrolled_devices = self.manager.find_devices(device_uuids=[http_dev.uuid])
                        if enrolled_devices:
                            device = enrolled_devices[0]
                            try:
                                await asyncio.wait_for(device.async_update(), timeout=6.0)
                                log.info(f"Retry successful (already enrolled): {http_dev.dev_name}")
                                return (MerossDevice(device), True)
                            except (asyncio.TimeoutError, asyncio.CancelledError):
                                log.debug(f"Retry update timed out for {http_dev.dev_name}")
                    except Exception as e:
                        log.debug(f"Retry failed for {http_dev.dev_name}: {e}")
                    return (MerossOfflineDevice(http_dev), False)
                
                retry_tasks = [retry_single_device(dev) for dev in enrollment_failed_devices]
                retry_results = await asyncio.gather(*retry_tasks, return_exceptions=True)
                
                for result in retry_results:
                    if isinstance(result, tuple):
                        device_wrapper, success = result
                        if success:
                            retry_success_devices.append(device_wrapper)
                        else:
                            retry_failed_devices.append(device_wrapper)
            
            # 8. Combine: enrolled + retry-successful + truly-offline + retry-
            # failed
            all_devices = (online_device_wrappers + 
                          retry_success_devices + 
                          offline_device_wrappers + 
                          retry_failed_devices)
            
            if offline_device_wrappers or retry_success_devices or retry_failed_devices:
                log.info(f"Total: {len(online_device_wrappers)} enrolled + {len(retry_success_devices)} retry-ok + {len(retry_failed_devices)} retry-fail + {len(offline_device_wrappers)} offline = {len(all_devices)} device(s)")
            
            # 8b. FINAL CHECK: look for missing sensors (MS100, MS130). Hubs
            # may have new subdevices after the update that we missed. Call
            # find_devices() again to make sure all sensors are included.
            # DUPLICATE CHECK: unique and stable via unique_id
            final_device_ids = {d.unique_id for d in all_devices}
            try:
                # Short pause so all hub events can be processed
                await asyncio.sleep(0.3)

                # Fetch all devices from the manager again
                all_current_devices = self.manager.find_devices()

                # Look for sensors that are not in our list yet
                missing_sensors = []

                for device in all_current_devices:
                    device_type = device.type.lower() if hasattr(device, 'type') else ''
                    if not is_sensor_type(device_type):
                        continue

                    try:
                        wrapper = MerossDevice(device)
                    except Exception as e:
                        log.debug(f"Creating the sensor wrapper failed for {device.name}: {e}")
                        continue

                    # DUPLICATE CHECK via the stable, unique unique_id
                    if wrapper.unique_id in final_device_ids:
                        continue

                    missing_sensors.append(wrapper)
                    final_device_ids.add(wrapper.unique_id)
                    log.info(f"Missing sensor found later: {wrapper.name} ({wrapper.type})")
                
                if missing_sensors:
                    log.info(f"{len(missing_sensors)} missing sensor(s) added to the list later")
                    all_devices.extend(missing_sensors)
            except Exception as e:
                log.debug(f"Final sensor check failed: {e}")
            
            # 9. Auto-configuration for known devices with custom names
            _auto_configure_custom_names(all_devices)
            
            return all_devices
        
        try:
            # 120s timeout: hubs with sensors (MS100/MS130) need up to 40s,
            # plus enrollment retries for problematic devices
            return self._run_async(_get_devices(), timeout=120)
        except TimeoutError:
            log.warning("Timeout while fetching the devices - trying the fallback...")
            # Fallback: try to use already enrolled devices from the manager
            # PLUS the HTTP API for missing/offline devices
            try:
                async def _get_devices_fallback():
                    # 1. Fetch already enrolled devices from the manager (these
                    # have MQTT status!)
                    enrolled_devices = []
                    enrolled_uuids = set()
                    try:
                        all_enrolled = self.manager.find_devices()
                        for device in all_enrolled:
                            try:
                                wrapper = MerossDevice(device)
                                enrolled_devices.append(wrapper)
                                enrolled_uuids.add(device.uuid)
                            except Exception as e:
                                log.debug(f"Fallback: creating the wrapper failed for {device.name}: {e}")
                        log.info(f"Fallback: {len(enrolled_devices)} already enrolled device(s) from the manager")
                    except Exception as e:
                        log.debug(f"Fallback: manager find_devices failed: {e}")
                    
                    # 2. Extract subdevices from hubs (sensors MS100/MS130!)
                    subdev_wrappers = []
                    existing_ids = {d.unique_id for d in enrolled_devices}
                    for wrapper in list(enrolled_devices):
                        if wrapper.is_hub:
                            try:
                                subdevices = wrapper.get_subdevices()
                                for subdev in subdevices:
                                    subdev_type = getattr(subdev, 'type', '').lower()
                                    if not is_sensor_type(subdev_type):
                                        continue
                                    try:
                                        sw = MerossDevice(subdev)
                                    except Exception:
                                        continue
                                    # DUPLICATE CHECK via the stable, unique
                                    # unique_id
                                    if sw.unique_id in existing_ids:
                                        continue
                                    subdev_wrappers.append(sw)
                                    existing_ids.add(sw.unique_id)
                            except Exception as e:
                                log.debug(f"Ignored error in _get_devices_fallback: {e}")
                    if subdev_wrappers:
                        log.info(f"Fallback: {len(subdev_wrappers)} sensor(s) added from hubs")
                        enrolled_devices.extend(subdev_wrappers)
                    
                    # 3. HTTP API for missing/offline devices
                    all_http_devices = await self.http_client.async_list_devices()
                    log.info(f"Fallback: {len(all_http_devices)} devices from the HTTP API")
                    
                    # Only add non-enrolled devices as offline
                    offline_devices = []
                    for http_dev in all_http_devices:
                        if http_dev.uuid not in enrolled_uuids:
                            offline_devices.append(MerossOfflineDevice(http_dev))
                    
                    devices = enrolled_devices + offline_devices
                    log.info(f"Fallback: {len(enrolled_devices)} online + {len(offline_devices)} offline = {len(devices)} device(s)")
                    
                    _auto_configure_custom_names(devices)
                    return devices
                
                devices = self._run_async(_get_devices_fallback(), timeout=30)
                log.info(f"Fallback successful: {len(devices)} device(s) loaded")
                return devices
            except Exception as fallback_error:
                log_failure("The device list fallback failed too", fallback_error)
                # Translators: Error message on timeout of the Meross device
                # query.
                raise TimeoutError(_("Device query is taking too long - "
                                     "possibly too many devices are offline"))
        except Exception as e:
            log_failure("Failed to fetch the devices", e)
            raise
    
    @staticmethod
    def _extract_battery_value(entry):
        """Reads the battery percentage from one HUB_BATTERY response entry.

        Different hub firmwares use slightly different keys; 'value' is the
        common one, the others are defensive fallbacks. Returns an int 0-100 or
        None.
        """
        if not isinstance(entry, dict):
            return None
        for key in ('value', 'percentage', 'battery', 'remain', 'quantity', 'electricity'):
            v = entry.get(key)
            if isinstance(v, (int, float)) and v >= 0:
                return int(v)
        return None

    async def _poll_hub_batteries(self, hub_device):
        """Polls and caches the battery level of a hub's subdevices.

        Queries the whole hub ONCE via Appliance.Hub.Battery with an EMPTY list
        ({'battery': []}). This is important: the per-subdevice query used by
        meross_iot's async_get_battery_life ({'battery': [{'id': X}]}) returns a
        stub WITHOUT a 'value' on several hub firmwares (that was the 'no
        value in the response' log). The empty-list query returns the real
        values for
        all subdevices in one call - which is also easier on the hourly budget.

        After the first success per hub we back off to
        MEROSS_BATTERY_POLL_INTERVAL; until then we retry every
        MEROSS_BATTERY_RETRY_INTERVAL. Failures are non-fatal.
        """
        hub_uuid = getattr(hub_device, 'uuid', None)
        try:
            if not hub_battery_poll_due(hub_uuid, MEROSS_BATTERY_POLL_INTERVAL, MEROSS_BATTERY_RETRY_INTERVAL):
                return
            if not hasattr(hub_device, '_execute_command'):
                return
            try:
                subdevices = list(hub_device.get_subdevices()) if hasattr(hub_device, 'get_subdevices') else []
            except Exception as e:
                log.debug(f"Could not read the subdevices for the battery query: {e}")
                subdevices = []
            if not subdevices:
                return

            # One cloud message to the hub -> respect its hourly budget.
            # Routine background work, so the reserve applies.
            if not self._consume_budget(hub_uuid, 1, reserve=MEROSS_BUDGET_RESERVE):
                log.debug(f"Battery query skipped (budget) for hub {hub_uuid}")
                mark_hub_battery_attempt(hub_uuid, False)
                return

            from meross_iot.model.enums import Namespace
            try:
                resp = await asyncio.wait_for(
                    hub_device._execute_command(
                        method='GET', namespace=Namespace.HUB_BATTERY, payload={'battery': []}),
                    timeout=8.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                log.debug(f"Battery query timed out for hub {getattr(hub_device, 'name', '?')}")
                mark_hub_battery_attempt(hub_uuid, False)
                return
            except Exception as e:
                log.debug(f"Battery query failed for hub {getattr(hub_device, 'name', '?')}: {type(e).__name__}: {e}")
                mark_hub_battery_attempt(hub_uuid, False)
                return

            # Raw response logged so any unexpected format is visible in the log.
            log.debug(f"HUB_BATTERY raw response for {getattr(hub_device, 'name', '?')}: {resp}")

            entries = resp.get('battery', []) if isinstance(resp, dict) else []
            id_to_value = {}
            for entry in entries:
                sid = entry.get('id') if isinstance(entry, dict) else None
                val = self._extract_battery_value(entry)
                if sid is not None and val is not None:
                    id_to_value[sid] = val

            polled_any = False
            for subdev in subdevices:
                sid = getattr(subdev, 'subdevice_id', None)
                if sid in id_to_value:
                    set_subdevice_battery(sid, id_to_value[sid])
                    polled_any = True
                    log.debug(f"Battery {getattr(subdev, 'name', '?')}: {id_to_value[sid]}%")
                else:
                    log.debug(f"Battery {getattr(subdev, 'name', '?')} (id={sid}): no value in the response")

            # Record the attempt; the full-interval back-off only kicks in once
            # at least one battery value was obtained (see hub_battery_poll_due).
            mark_hub_battery_attempt(hub_uuid, polled_any)
        except Exception as e:
            log.debug(f"Ignored error in _poll_hub_batteries: {e}")
            mark_hub_battery_attempt(hub_uuid, False)

    def update_device_status(self, devices):
        """
        Updates only the status of existing devices (FASTER than get_devices)

        Args:
            devices: list of MerossDevice objects to update
        """
        if not self._running:
            raise RuntimeError(_("Not logged in"))
        
        log.debug(f"Meross API: updating the status of {len(devices)} devices...")

        # What the platform health reads afterwards. Set to "unknown" first:
        # if the poll runs into its timeout below, the counting never happens,
        # and the numbers of the previous poll would be reported as if they
        # were this one's.
        self.last_update_report = {'devices_ok': None, 'devices_total': None,
                                   'answered': [], 'missing': [],
                                   'discovered': [], 'revived': []}
        
        async def _update_status():
            # Import for specific exception types
            try:
                from meross_iot.model.exception import CommandTimeoutError
            except ImportError:
                CommandTimeoutError = Exception  # fallback

            # Hubs that answered as the representative of their group in this
            # poll - see update_single_hub.
            refreshed_hubs = set()

            # Parallel update function for a single device
            async def update_single_device(meross_device):
                # Skip the stand-ins of offline devices. A real device that
                # only reports itself offline is still asked: the answer is
                # how its object is renewed after a re-enrolment.
                if getattr(meross_device, '_marked_offline', False):
                    return (False, None)

                # Find the original device first - this wrapper's own one,
                # not merely the first with its uuid (see _own_device). A
                # lookup in the local registry, no cloud message; it comes
                # first so the budget is charged with what the update below
                # really sends.
                try:
                    orig_device = _own_device(
                        meross_device,
                        self.manager.find_devices(device_uuids=[meross_device.uuid]))
                except Exception as e:
                    log.debug(f"Lookup failed for {meross_device.name}: {e}")
                    orig_device = None
                if orig_device is None:
                    return (False, None)
                cost = _update_cost(orig_device)

                # Rate limit protection: status poll only when the device's
                # hourly budget allows it. Otherwise skip and inform the user
                # (throttled) - prevents the 24-hour ban.
                if not self._consume_budget(meross_device.uuid, cost,
                                            reserve=MEROSS_BUDGET_RESERVE):
                    if self._budget_exhausted(meross_device.uuid, cost):
                        self._notify_throttle(getattr(meross_device, 'name', None))
                    # None, not False: nothing was asked, so nothing failed.
                    # Counted as a failure it would look like an unreachable
                    # device to the platform health - and a busy hour with the
                    # budget reserve in effect would announce a fault that is
                    # in truth the rate limit doing its job.
                    return (None, None)

                try:
                    if orig_device is not None:

                        # async_update with timeout handling
                        try:
                            await asyncio.wait_for(orig_device.async_update(), timeout=5.0)
                        except asyncio.TimeoutError:
                            # A timeout is normal for slow/offline devices - no
                            # error log
                            return (False, None)
                        except asyncio.CancelledError:
                            # The task was cancelled - normal during cleanup
                            return (False, None)

                        # Load power metrics for electricity devices - but
                        # DECOUPLED from the status poll: at most every
                        # MEROSS_METRICS_MIN_INTERVAL seconds per device and
                        # only when the budget still allows the second cloud
                        # message.
                        if meross_device.has_power_meter and hasattr(orig_device, 'async_get_instant_metrics'):
                            now = time.time()
                            last = self._last_metrics_fetch.get(meross_device.uuid, 0.0)
                            if (now - last) >= MEROSS_METRICS_MIN_INTERVAL and self._consume_budget(
                                    meross_device.uuid, 1, reserve=MEROSS_BUDGET_RESERVE):
                                try:
                                    metrics = await asyncio.wait_for(
                                        orig_device.async_get_instant_metrics(),
                                        timeout=2.0
                                    )
                                    if metrics is not None:
                                        meross_device._cached_metrics = metrics
                                    # Only record after a successful query so a
                                    # timeout does not block the next attempt.
                                    self._last_metrics_fetch[meross_device.uuid] = now
                                except (asyncio.TimeoutError, asyncio.CancelledError):
                                    pass  # a timeout for metrics is OK
                                except Exception as e:
                                    log.debug(f"Ignored error in update_single_device: {e}")

                        # Update the wrapper object
                        meross_device._device = orig_device
                        meross_device._update_status()
                        
                        # Collect hub info - from any sensor, not only an
                        # MS130: a group whose hub is not in the list is
                        # represented by one of its sensors.
                        hub_device = None
                        if meross_device.is_hub:
                            hub_device = orig_device
                            refreshed_hubs.add(orig_device.uuid)
                        elif getattr(orig_device, '_hub', None) is not None:
                            hub_device = orig_device._hub
                        
                        return (True, hub_device)
                        
                except CommandTimeoutError:
                    # CommandTimeoutError is normal for offline/slow devices
                    return (False, None)
                except asyncio.TimeoutError:
                    # A timeout is normal for slow/offline devices
                    return (False, None)
                except asyncio.CancelledError:
                    # The task was cancelled - normal during cleanup
                    return (False, None)
                except Exception as e:
                    # Only log unknown errors (as DEBUG, not ERROR)
                    error_str = str(e).lower()
                    if 'timeout' not in error_str and 'cancelled' not in error_str:
                        log.debug(f"Status update failed for {meross_device.name}: {type(e).__name__}")
                    return (False, None)
                
                return (False, None)
            
            # Really query each underlying Meross UUID only ONCE.
            #
            # Hub subdevices (water/temperature/humidity sensor on an MSH300
            # hub) all get the SAME UUID from meross_iot - namely the hub's.
            # Triggering a separate async_update() per subdevice would multiply
            # the cloud load on ONE single, per-device rate-limited UUID.
            # Exactly that filled up the shared hub budget and then throttled
            # one of the subdevices seemingly at random (e.g. the rarely used
            # water sensor).
            #
            # Solution: per UUID only ONE representative is really queried (=
            # one cloud call, one budget token); the remaining wrappers of the
            # same UUID are then refreshed without another cloud call. The
            # hub itself represents its group when it is in the list: its
            # update brings the values of every sensor on it, a sensor's own
            # update only its own.
            # Devices that were offline at the sign-in and have come online
            # since. Their wrapper is a MerossOfflineDevice, which every poll
            # skips - so a plug that was unplugged at NVDA's start stayed
            # "offline" in the menu until the next start, while its switching
            # was announced and written to the history all along (log of
            # 2026-11-12: twelve devices registered late over the day, and
            # 684 polls reporting "22 online of 41" without a change). Once
            # the registry holds the device, the caller gets a real wrapper
            # to put in the offline one's place.
            #
            # The device is asked once before it is wrapped. meross_iot
            # enrols a device without reading its state, and a wrapper built
            # on it before that showed "Off" until the next poll - while
            # meross_iot logged an ERROR ("Please invoke async_update()")
            # for every device that came back. Charged like a poll; without
            # budget, or without an answer, the stand-in stays until the
            # next poll tries again.
            revived = []
            for d in devices:
                if not (isinstance(d, MerossOfflineDevice)
                        and getattr(d, 'is_offline', False)
                        and not getattr(d, '_subdevice_id', None)):
                    continue
                try:
                    own = _own_device(
                        d, self.manager.find_devices(device_uuids=[d.uuid]))
                    if (own is None or getattr(own, 'online_status', None)
                            != _meross.OnlineStatus.ONLINE):
                        continue
                    if not self._consume_budget(d.uuid, _update_cost(own),
                                                reserve=MEROSS_BUDGET_RESERVE):
                        continue
                    await asyncio.wait_for(own.async_update(), timeout=5.0)
                    revived.append(MerossDevice(own))
                    log.info(f"Meross device reachable again: {d.name} "
                             f"({d.type})")
                except Exception as e:
                    log.debug(f"Revival check failed for "
                              f"{getattr(d, 'name', '?')}: {e}")
            self.last_update_report['revived'] = revived

            uuid_groups = {}
            for d in devices:
                if getattr(d, '_marked_offline', False):
                    continue
                uuid_groups.setdefault(d.uuid, []).append(d)
            for grp in uuid_groups.values():
                grp.sort(key=lambda d: bool(getattr(d, '_subdevice_id', None)))

            update_tasks = [update_single_device(grp[0]) for grp in uuid_groups.values()]
            results = await asyncio.gather(*update_tasks, return_exceptions=True)

            # Refresh the sibling wrappers (the other sensors on the same hub),
            # each from ITS OWN object in the registry - a local lookup, no
            # cloud call. They used to be handed the representative's object,
            # which is the hub (see _own_device).
            for grp in uuid_groups.values():
                if len(grp) < 2:
                    continue
                try:
                    candidates = self.manager.find_devices(device_uuids=[grp[0].uuid])
                except Exception as e:
                    log.debug(f"Sibling lookup failed for {grp[0].uuid}: {e}")
                    candidates = []
                for sibling in grp[1:]:
                    try:
                        own = _own_device(sibling, candidates)
                        if own is not None:
                            sibling._device = own
                        sibling._update_status()
                    except Exception as e:
                        log.debug(f"Ignored error in _update_status: {e}")
            
            # Count the successes and collect the hubs
            updated = 0
            failed = 0
            answered = []
            missing = []
            # Sensors a hub names that are not in the list yet, see
            # update_single_hub.
            discovered = []
            known_ids = {d.unique_id for d in devices}
            by_unique_id = {d.unique_id: d for d in devices}
            hubs = {}
            
            # zip: gather() keeps the order of the tasks, so a result still
            # knows which device it belongs to. A count cannot say whether it
            # is the same device every time - which is the whole difference
            # between a device to look at and one unlucky poll.
            for grp, result in zip(uuid_groups.values(), results):
                who = (grp[0].uuid, getattr(grp[0], 'name', None))
                if isinstance(result, tuple):
                    success, hub_device = result
                    if success is None:
                        continue      # skipped for the budget, not asked
                    if success:
                        updated += 1
                        answered.append(who)
                        if hub_device and hasattr(hub_device, 'uuid'):
                            hubs[hub_device.uuid] = hub_device
                    else:
                        failed += 1
                        missing.append(who)
                else:
                    failed += 1
                    missing.append(who)
            
            # Update all hubs for fresh subdevice data (important for MS130!)
            if hubs:
                log.debug(f"Updating {len(hubs)} hub(s) for subdevice data...")
                
                async def update_single_hub(hub_device):
                    updated_ok = False
                    try:
                        if hub_device.uuid in refreshed_hubs:
                            # The hub represented its group above and has
                            # just answered. Asking again a second later sent
                            # a second message per poll that the hourly
                            # budget never counted.
                            updated_ok = True
                        else:
                            # Hub update with its own timeout (hubs are
                            # often slower)
                            await asyncio.wait_for(hub_device.async_update(), timeout=8.0)
                            log.debug(f"Hub {hub_device.name} updated")
                            updated_ok = True
                    except asyncio.TimeoutError:
                        # A timeout is normal for slow hubs - no log
                        pass
                    except asyncio.CancelledError:
                        return False
                    except Exception as e:
                        # Only log unknown errors
                        error_str = str(e).lower()
                        if 'timeout' not in error_str and 'cancelled' not in error_str and 'subdevice' not in error_str:
                            log.debug(f"Hub update failed for {hub_device.name}: {type(e).__name__}")

                    # Poll battery levels INDEPENDENTLY of the (often timing-out)
                    # full hub update: the HUB_BATTERY GET is a small separate
                    # call, so it must not be gated behind async_update success -
                    # otherwise a slow hub would never report a battery value.
                    try:
                        await self._poll_hub_batteries(hub_device)
                    except Exception as e:
                        log.debug(f"Ignored error during the battery poll: {e}")

                    # A hub that answers lists what hangs on it. A sensor it
                    # names that is not in our list is handed to the caller:
                    # after a start where the hub was slow or unreachable the
                    # sensors were missing for the whole session, because a
                    # rediscovery only runs when NO Meross device is left at
                    # all. The hub itself is the source here - nothing is
                    # invented.
                    try:
                        subdevices = (list(hub_device.get_subdevices())
                                      if hasattr(hub_device, 'get_subdevices')
                                      else [])
                        for subdev in subdevices:
                            subdev_type = (getattr(subdev, 'type', '') or '').lower()
                            if not is_sensor_type(subdev_type):
                                continue
                            wrapper = MerossDevice(subdev)
                            known = by_unique_id.get(wrapper.unique_id)
                            if (known is not None
                                    and getattr(known, 'is_offline', False)
                                    and getattr(known, '_subdevice_id', None)):
                                # Kept from before a sign-in and marked
                                # offline (carry_over_hub_subdevices). Its
                                # hub lists it again: it is back, in place,
                                # so tree and favourites keep the object.
                                # Without this it stayed offline until the
                                # next sign-in - the poll skips offline
                                # devices, and its id was already known.
                                known._device = subdev
                                known.is_offline = False
                                known._update_status()
                                log.info(f"Hub sensor reachable again: "
                                         f"{known.name} ({known.type})")
                                continue
                            if wrapper.unique_id in known_ids:
                                continue
                            known_ids.add(wrapper.unique_id)
                            discovered.append(wrapper)
                            log.info(f"Hub sensor back: {wrapper.name} "
                                     f"({wrapper.type})")
                    except Exception as e:
                        log.debug(f"Subdevice check for "
                                  f"{getattr(hub_device, 'name', '?')} failed: {e}")

                    return updated_ok
                
                # Update all hubs IN PARALLEL
                hub_tasks = [update_single_hub(hub_device) for hub_device in hubs.values()]
                await asyncio.gather(*hub_tasks, return_exceptions=True)
            
            log.debug(f"Status update finished: {updated} successful, {failed} failed")
            self.last_update_report = {
                'devices_ok': updated, 'devices_total': updated + failed,
                'answered': answered, 'missing': missing,
                'discovered': discovered, 'revived': revived}
        
        try:
            # PARALLEL updates are MUCH faster - aggressive timeout! Only
            # online devices count for the timeout (offline ones are skipped
            # immediately)
            online_devices = [d for d in devices
                              if not getattr(d, '_marked_offline', False)]
            # OPTIMIZED: 10s minimum (hubs need up to 8s), plus 0.2s per device
            timeout = max(10, len(online_devices) * 0.2)
            log.debug(f"Parallel update ({len(online_devices)} online of {len(devices)}) with timeout: {timeout:.1f}s")
            self._run_async(_update_status(), timeout=timeout)
        except TimeoutError:
            log.debug(f"Status update timed out after {timeout:.0f}s - some devices did not answer in time")
            # No raise - partial updates are OK
        except Exception as e:
            log_failure("Status update failed", e)
            raise
    
    @staticmethod
    def summarize_daily_consumption(data):
        """Computes (kwh_today, kwh_7days) from consumptionX data."""
        import datetime as _dt
        today = _dt.date.today()
        week_start = today - _dt.timedelta(days=6)
        kwh_today = sum(
            e['total_consumption_kwh'] for e in data
            if e['date'].date() == today)
        kwh_week = sum(
            e['total_consumption_kwh'] for e in data
            if week_start <= e['date'].date() <= today)
        return kwh_today, kwh_week

    # TTL of the consumption cache: the daily values change slowly, and
    # 15 minutes keep the cloud load at 4 messages per hour and device at
    # most - harmless for the 200/hour budget even when the dialog is opened
    # and refreshed often.
    CONSUMPTION_CACHE_TTL = 900.0

    def peek_daily_consumption(self, device_uuid):
        """Returns the last fetched daily consumption from the cache.

        NO network access - for the display in the dialog. Slightly stale
        data is returned too (better than nothing); None if nothing has ever
        been fetched.
        """
        cached = self._consumption_cache.get(device_uuid)
        return cached[1] if cached else None

    def get_daily_consumption(self, device_uuid):
        """Reads the daily consumption counted by the DEVICE (consumptionX).

        The metering outlets (MSS310/315, MOP320) keep counting internally,
        even while NVDA or the add-on is not running. These values are
        therefore more complete than our own power samples.

        Gentle on the cloud: results are cached for CONSUMPTION_CACHE_TTL
        seconds; within the TTL the call costs NO cloud message. The normal
        per-device budget applies on top.

        Returns:
            list of {'date': datetime, 'total_consumption_kwh': float}, or
            None if the device does not support the query or the cloud budget
            currently forbids it.
        """
        if not self._running:
            return None
        # Fresh cache -> no cloud message
        cached = self._consumption_cache.get(device_uuid)
        if cached and (time.time() - cached[0]) < self.CONSUMPTION_CACHE_TTL:
            return cached[1]
        if not self._consume_budget(device_uuid, 1):
            log.debug(f"Consumption query skipped (budget): {device_uuid}")
            return cached[1] if cached else None
        try:
            orig_devices = self.manager.find_devices(device_uuids=[device_uuid])
            if not orig_devices:
                return None
            orig = orig_devices[0]
            if not hasattr(orig, 'async_get_daily_power_consumption'):
                return None

            async def _fetch():
                return await asyncio.wait_for(
                    orig.async_get_daily_power_consumption(), timeout=6.0)

            # 20 s and not 10: the inner wait_for already bounds the actual
            # cloud call at 6 s, so the outer timeout only has to cover the
            # queueing on the event loop. A status round occupies it for up to
            # ~10 s, and with the old value the query died in the queue -
            # exactly the "the cache does not work reliably" case.
            data = self._run_async(_fetch(), timeout=20)
            if data is not None:
                self._consumption_cache[device_uuid] = (time.time(), data)
            return data
        except Exception as e:
            log.debug(f"Daily consumption not retrievable for {device_uuid}: {type(e).__name__}")
            # On errors, stale cache data beats nothing at all
            return cached[1] if cached else None

    def get_daily_consumption_bulk(self, device_uuids):
        """Daily consumption for SEVERAL devices - one pass on the event loop.

        The per-device variant blocks once per device, so the queueing time
        behind a running status round was paid again for every plug and the
        later ones ran into the timeout. Here the cloud calls run in parallel
        in a single ``gather``, so the wait is paid once.

        Returns:
            dict uuid -> data (or None). Cached devices are answered without a
            cloud message; devices whose query fails keep their cached value.
        """
        result = {}
        pending = []
        now = time.time()
        for uuid in device_uuids:
            cached = self._consumption_cache.get(uuid)
            if cached and (now - cached[0]) < self.CONSUMPTION_CACHE_TTL:
                result[uuid] = cached[1]
                continue
            result[uuid] = cached[1] if cached else None
            pending.append(uuid)
        if not pending or not self._running:
            return result

        targets = []
        for uuid in pending:
            if not self._consume_budget(uuid, 1):
                log.debug(f"Consumption query skipped (budget): {uuid}")
                continue
            try:
                found = self.manager.find_devices(device_uuids=[uuid])
            except Exception as e:
                log.debug(f"Consumption: device {uuid} not resolvable: {e}")
                continue
            if not found or not hasattr(found[0], 'async_get_daily_power_consumption'):
                continue
            targets.append((uuid, found[0]))
        if not targets:
            return result

        async def _fetch_all():
            async def _one(orig):
                return await asyncio.wait_for(
                    orig.async_get_daily_power_consumption(), timeout=6.0)
            return await asyncio.gather(
                *[_one(orig) for _uuid, orig in targets], return_exceptions=True)

        try:
            answers = self._run_async(_fetch_all(), timeout=25)
        except Exception as e:
            log.debug(f"Bulk consumption query failed: {type(e).__name__}: {e}")
            return result

        for (uuid, _orig), data in zip(targets, answers):
            if isinstance(data, BaseException) or data is None:
                continue
            self._consumption_cache[uuid] = (time.time(), data)
            result[uuid] = data
        return result

    def set_device_state(self, uuid, state, channel=None):
        """
        Switches a device or a channel on or off

        Args:
            uuid: device UUID
            state: True = switch on, False = switch off
            channel: channel index (optional, for multi-channel devices)
        """
        if not self._running:
            raise RuntimeError(_("Not logged in"))
        
        channel_info = f" Channel {channel}" if channel is not None else ""
        log.info(f"Meross API: setting device {uuid}{channel_info} to {state}")
        
        async def _set_state():
            devices = self.manager.find_devices(device_uuids=[uuid])
            
            if not devices:
                # The device was not found - probably offline or no longer
                # connected
                # Translators: Error message: Meross device unreachable.
                raise RuntimeError(_("Device unreachable - possibly offline "
                                     "or connection lost"))
            
            device = devices[0]

            # Garage door openers and roller shutters are never switched -
            # see meross_devices._is_opener. Checked here as well, at the
            # last step before the cloud, so no path can get past it.
            if _meross._is_opener(device, (getattr(device, 'type', '') or '').lower()):
                # Translators: Error when a device is recognised but cannot be
                # operated yet. {name} = device name, {type} = model designation.
                raise ValueError(_("{name} is shown but cannot be operated yet "
                                   "({type})").format(
                    name=device.name, type=getattr(device, 'type', '?')))

            # SPECIAL: MOD150 diffusers use DiffuserSprayMixin instead of
            # ToggleMixin. Check for diffuser specifics first
            if hasattr(device, 'async_set_spray_mode'):
                # MOD150 diffuser: use spray_mode
                try:
                    if state:
                        # Turn on: set to LIGHT (light mist)
                        from meross_iot.model.enums import DiffuserSprayMode
                        await asyncio.wait_for(
                            device.async_set_spray_mode(mode=DiffuserSprayMode.LIGHT, channel=channel or 0), 
                            timeout=10.0
                        )
                        log.info(f"Diffuser {device.name} switched on (LIGHT mode)")
                    else:
                        # Turn off: set to OFF
                        from meross_iot.model.enums import DiffuserSprayMode
                        await asyncio.wait_for(
                            device.async_set_spray_mode(mode=DiffuserSprayMode.OFF, channel=channel or 0), 
                            timeout=10.0
                        )
                        log.info(f"Diffuser {device.name} switched off")
                    return  # switched successfully
                except asyncio.TimeoutError:
                    # Translators: Error message when a diffuser does not
                    # respond to the on/off command.
                    raise TimeoutError(_("Diffuser unreachable - does not "
                                         "respond to the switch command"))
            
            # Default: ToggleMixin (async_turn_on/async_turn_off)
            if not hasattr(device, 'async_turn_on') or not hasattr(device, 'async_turn_off'):
                # Translators: Placeholder for an unknown device type.
                device_type = device.type if hasattr(device, 'type') else _("Unknown")
                # Translators: Error message: device type is not switchable.
                raise ValueError(_("Device {name} ({type}) cannot be switched "
                                   "(e.g. hub or sensor)").format(
                    name=device.name, type=device_type))
            
            # Switch (with or without channel) - with timeout handling
            try:
                if state:
                    if channel is not None:
                        await asyncio.wait_for(device.async_turn_on(channel=channel), timeout=10.0)
                        log.debug(f"Device {device.name} channel {channel} switched on")
                    else:
                        await asyncio.wait_for(device.async_turn_on(), timeout=10.0)
                        log.debug(f"Device {device.name} switched on")
                else:
                    if channel is not None:
                        await asyncio.wait_for(device.async_turn_off(channel=channel), timeout=10.0)
                        log.debug(f"Device {device.name} channel {channel} switched off")
                    else:
                        await asyncio.wait_for(device.async_turn_off(), timeout=10.0)
                        log.debug(f"Device {device.name} switched off")
            except asyncio.TimeoutError:
                # Translators: Error message: device does not respond to the
                # switch command.
                raise TimeoutError(_("Device unreachable - not responding to "
                                     "switch command"))
        
        # The cloud counts the command whether or not it succeeds.
        self._charge_budget(uuid, 1)
        try:
            self._run_async(_set_state())
        except Exception as e:
            log_failure("Switching failed", e)
            raise
    
    def set_diffuser_spray_mode(self, uuid, spray_mode):
        """
        Sets the spray mode of a diffuser

        Args:
            uuid: device UUID
            spray_mode: DiffuserSprayMode (LIGHT, STRONG, OFF)
        """
        if not self._running:
            raise RuntimeError(_("Not logged in"))
        
        log.info(f"Meross API: setting diffuser {uuid} to mode {spray_mode}")
        
        async def _set_spray():
            devices = self.manager.find_devices(device_uuids=[uuid])
            
            if not devices:
                # Translators: Error message: diffuser unreachable.
                raise RuntimeError(_("Diffuser not reachable - possibly "
                                     "offline"))
            
            device = devices[0]
            
            if not hasattr(device, 'async_set_spray_mode'):
                # Translators: Error message: device does not support diffuser
                # functions.
                raise RuntimeError(_("Device {name} is not a diffuser").format(name=device.name))
            
            try:
                await asyncio.wait_for(
                    device.async_set_spray_mode(mode=spray_mode, channel=0), 
                    timeout=10.0
                )
                log.info(f"Diffuser {device.name} set to mode {spray_mode}")
            except asyncio.TimeoutError:
                # Translators: Error message when a diffuser does not respond
                # to the mode command.
                raise TimeoutError(_("Diffuser unreachable - does not respond "
                                     "to the command"))
        
        self._charge_budget(uuid, 1)
        try:
            self._run_async(_set_spray())
        except Exception as e:
            log_failure("Failed to set the spray mode", e)
            raise
    
    # ==================== Lamp functions (MSL450, MSL610, MSL320)
    # ====================
    
    def set_light_color(self, uuid, channel=0, onoff=None, rgb=None, luminance=None, temperature=None):
        """Sets the color, brightness or color temperature of a lamp

        Args:
            uuid: device UUID
            channel: channel (default: 0)
            onoff: optional - True = on, False = off, None = keep the state
            rgb: optional - (red, green, blue) tuple with values 0-255
            luminance: optional - brightness 0-100
            temperature: optional - color temperature 0-100

        Note:
            RGB and color temperature cannot be set at the same time!
        """
        if not self._running:
            raise RuntimeError(_("Not logged in"))
        
        log.info(f"Meross API: setting the light colour of {uuid} - RGB={rgb}, luminance={luminance}, temp={temperature}, onoff={onoff}")
        
        async def _set_light():
            devices = self.manager.find_devices(device_uuids=[uuid])
            
            if not devices:
                # Translators: Error message: lamp unreachable.
                raise RuntimeError(_("Lamp unreachable - possibly offline"))
            
            device = devices[0]
            
            if not hasattr(device, 'async_set_light_color'):
                # Translators: Error message: device is not a (color-capable)
                # lamp.
                raise RuntimeError(_("Device {name} is not a lamp or does not "
                                     "support color control").format(name=device.name))
            
            try:
                await asyncio.wait_for(
                    device.async_set_light_color(
                        channel=channel,
                        onoff=onoff,
                        rgb=rgb,
                        luminance=luminance,
                        temperature=temperature
                    ),
                    timeout=10.0
                )
                log.info(f"Lamp {device.name} configured successfully")
            except asyncio.TimeoutError:
                # Translators: Error message when a lamp does not respond to
                # the command.
                raise TimeoutError(_("Lamp unreachable - does not respond to "
                                     "the command"))
        
        self._charge_budget(uuid, 1)
        try:
            self._run_async(_set_light())
        except Exception as e:
            log_failure("Failed to set the light colour", e)
            raise
    
    def set_light_rgb(self, uuid, red, green, blue, channel=0):
        """Sets the RGB color of a lamp (convenience function)

        Args:
            uuid: device UUID
            red: red value 0-255
            green: green value 0-255
            blue: blue value 0-255
            channel: channel (default: 0)
        """
        if not (0 <= red <= 255 and 0 <= green <= 255 and 0 <= blue <= 255):
            # Translators: Error message for invalid RGB values.
            raise ValueError(_("RGB values must be between 0 and 255"))
        
        self.set_light_color(uuid=uuid, channel=channel, rgb=(red, green, blue))
    
    def set_light_luminance(self, uuid, luminance, channel=0):
        """Sets the brightness of a lamp (convenience function)

        Args:
            uuid: device UUID
            luminance: brightness 0-100
            channel: channel (default: 0)
        """
        if not (0 <= luminance <= 100):
            # Translators: Error message for an invalid brightness value.
            raise ValueError(_("Brightness must be between 0 and 100"))
        
        self.set_light_color(uuid=uuid, channel=channel, luminance=luminance)
    
    def set_light_temperature(self, uuid, temperature, channel=0):
        """Sets the color temperature of a lamp (convenience function)

        Args:
            uuid: device UUID
            temperature: color temperature 0-100 (0=warm, 100=cool)
            channel: channel (default: 0)
        """
        if not (0 <= temperature <= 100):
            # Translators: Error message for an invalid color temperature
            # value.
            raise ValueError(_("Color temperature must be between 0 and 100"))
        
        self.set_light_color(uuid=uuid, channel=channel, temperature=temperature)
    
    def set_light_white(self, uuid, white_type="tageslicht", channel=0):
        """Sets a predefined white tone (convenience function)

        Args:
            uuid: device UUID
            white_type: "warm" (2700K ~ 0), "daylight" (4000K ~ 50) or
                "cool" (6500K ~ 100). The German names of earlier versions
                are still accepted.
            channel: channel (default: 0)
        """
        white_type = white_type.lower().strip()
        
        # Mapping of white tone names to temperature values (0-100)
        white_presets = {
            "warm": 0,
            "daylight": 50,
            "neutral": 50,
            "cool": 100,
            # Names of versions up to 26.7.3 - kept so a favorite or history
            # entry stored back then still switches correctly.
            "warmweiss": 0,
            "warmweiß": 0,
            "tageslicht": 50,
            "neutralweiss": 50,
            "neutralweiß": 50,
            "kalt": 100,
            "kaltweiss": 100,
            "kaltweiß": 100,
        }
        
        if white_type not in white_presets:
            valid_types = ", ".join(sorted(set(white_presets.keys())))
            # Translators: Error message for an invalid white tone name.
            raise ValueError(_("Invalid white tone '{value}'. Valid values: "
                               "{valid}").format(
                value=white_type, valid=valid_types))
        
        temperature = white_presets[white_type]
        log.info(f"Setting lamp {uuid} to white tone '{white_type}' (temperature={temperature})")
        self.set_light_color(uuid=uuid, channel=channel, temperature=temperature)
    
    def _close_manager(self):
        """Disconnects the MQTT clients of the manager and waits for them.

        Before 26.12.1 the cleanup awaited ``manager.async_close()``, which
        meross_iot 0.4 does not have: the AttributeError went to the debug
        log, and every logout - a reload of the add-on, a new login from the
        settings or the device menu - left the MQTT connection of the old
        session open until NVDA ended.

        ``close()`` runs on the loop, because it cancels the manager's
        futures. The disconnect callback of meross_iot schedules a coroutine
        on the loop, so the paho threads are waited for here, while the loop
        still runs: once it is closed, that callback raises in the paho
        thread before the socket is closed. The wait is short, so a network
        that is gone does not hold up terminate().
        """
        if not (self.loop and self.loop.is_running()):
            return
        manager = self.manager

        async def _close():
            if self._push_handler_registered:
                # The disconnect reaches the push handlers as a status change
                # of every device; the session being closed has nothing to
                # report any more.
                self._push_handler_registered = False
                manager.unregister_push_notification_handler_coroutine(
                    self._async_push_notification_handler)
            manager.close()

        self._run_async(_close(), timeout=5)
        # meross_iot keeps one client per MQTT server in _mqtt_clients, paho
        # its network thread in _thread - merosslibtest checks both against
        # the bundled versions.
        for client in list(getattr(manager, '_mqtt_clients', {}).values()):
            thread = getattr(client, '_thread', None)
            if thread is None or thread is threading.current_thread():
                continue
            thread.join(timeout=1.0)
            if thread.is_alive():
                log.debug(f"MQTT thread {thread.name} still running after "
                          f"the disconnect")

    def _cleanup(self):
        """Cleans up resources"""
        log.debug("Meross API: starting cleanup...")
        
        # Close the manager: unregister the push handler, disconnect MQTT
        if self.manager:
            try:
                self._close_manager()
            except Exception as e:
                log.debug(f"Manager close error: {type(e).__name__}: {e}")
        
        # HTTP client logout
        if self.http_client:
            try:
                async def _logout():
                    await self.http_client.async_logout()
                
                if self.loop and self.loop.is_running():
                    self._run_async(_logout(), timeout=5)
            except Exception as e:
                log.debug(f"HTTP logout error: {e}")
        
        # Stop the event loop (set the flag FIRST!)
        self._running = False

        if self.loop and self.loop.is_running():
            try:
                self.loop.call_soon_threadsafe(self.loop.stop)
            except Exception as e:
                log.debug(f"Loop stop error: {e}")

        # Wait for the thread to end - a bit more generous than 2 s so slow
        # network cleanups (TLS close, MQTT disconnect) are not cut off.
        if self.loop_thread and self.loop_thread.is_alive():
            log.debug("Waiting for the event loop thread...")
            self.loop_thread.join(timeout=5.0)
            if self.loop_thread.is_alive():
                # Close the loop hard so hanging tasks can be released, and try
                # to join a second time.
                log.warning("Event loop thread not responding - trying a hard close")
                try:
                    if self.loop and not self.loop.is_closed():
                        self.loop.call_soon_threadsafe(self.loop.stop)
                except Exception as e:
                    log.debug(f"Ignored error in _cleanup: {e}")
                self.loop_thread.join(timeout=2.0)
                if self.loop_thread.is_alive():
                    log.warning("Event loop thread could not be stopped cleanly")
            else:
                log.debug("Event loop thread stopped successfully")

        log.debug("Meross API: cleanup finished")
    
    def logout(self):
        """Logs out and cleans up"""
        log.info("Meross API: Logout...")
        self._cleanup()
