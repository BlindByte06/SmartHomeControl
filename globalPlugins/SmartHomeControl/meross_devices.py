# -*- coding: utf-8 -*-
"""
Smart Home Control - Meross device wrappers
Contains MerossChannel, MerossDevice and MerossOfflineDevice.
Extracted from meross_api.py for better modularity.

"""

import logging
import threading
import time
import warnings
from logHandler import log

import addonHandler
try:
    addonHandler.initTranslation()
except Exception as e:
    log.debug(f"initTranslation failed: {e}")
if "_" not in globals():  # fallback outside of NVDA
    def _(s):
        return s

# Suppress known harmless warnings
warnings.filterwarnings('ignore', message='.*Callback API version.*deprecated.*')
warnings.filterwarnings('ignore', category=DeprecationWarning, module='paho.mqtt.client')

# How long a value received via MQTT push takes precedence over a polled one.
# Only meant to cover the overlap of a push and an in-flight poll - long
# enough for the poll already under way, short enough that a missed push heals
# on the next poll instead of freezing the channel forever.
PUSH_GRACE_SECONDS = 3.0


# ============================================================
# Sensor subdevice models (central so new models are only added HERE)
# ============================================================
# Temperature/humidity: ms100, ms130 - water/leak: ms400, ms405.
TEMPERATURE_SENSOR_TYPES = ('ms100', 'ms130')
WATER_SENSOR_TYPES = ('ms400', 'ms405')
SENSOR_SUBDEVICE_TYPES = TEMPERATURE_SENSOR_TYPES + WATER_SENSOR_TYPES


def is_temperature_sensor_type(device_type):
    """True for temperature/humidity sensors (ms100, ms130)."""
    t = (device_type or '').lower()
    return any(s in t for s in TEMPERATURE_SENSOR_TYPES)


def is_water_sensor_type(device_type):
    """True for water/leak sensors (ms400, ms405)."""
    t = (device_type or '').lower()
    return any(s in t for s in WATER_SENSOR_TYPES)


def is_sensor_type(device_type):
    """True if the device/subdevice type is a known Meross sensor."""
    return is_temperature_sensor_type(device_type) or is_water_sensor_type(device_type)


# ============================================================
# Plug / power-strip models (central so new models are only added HERE).
# Previously these lists were duplicated between the online (MerossDevice)
# and offline (MerossOfflineDevice) path, which is how the MOP320 ended up
# being a plug with a power meter online but neither offline.
# ============================================================
PLUG_TYPES = (
    'mss210', 'mss310', 'mss315',
    'mss425',   # matches mss425, mss425e, mss425f (substring)
    'mss620',
    'mop320',   # outdoor socket, 2 outlets, per-outlet metering
)
POWER_METER_TYPES = ('mss310', 'mss315', 'mop320')

# Fallback outlet counts for multi-outlet models, used ONLY when the cloud
# does not deliver a usable ``channels`` list. The authoritative source is
# always the raw channel data (see _outlets_from_raw_channels) - these numbers
# exist so a device does not silently lose its outlets when the HTTP list is
# incomplete. Longest key wins, so 'mss425e' is matched before 'mss425'.
MULTI_OUTLET_FALLBACK = {
    'mss620': 2,    # 2 sockets
    'mss425e': 4,   # 3 sockets + 1 USB group (EU)
    'mss425f': 5,   # 4 sockets + 1 USB group
    'mss425': 4,    # generic 425 series
    'mop320': 2,    # 2 sockets
}


def _matches_any(device_type, candidates):
    """True if any candidate appears in the (lowercased) device type."""
    t = (device_type or '').lower()
    return any(c in t for c in candidates)


def is_plug_type(device_type):
    """True for known switchable socket models."""
    return _matches_any(device_type, PLUG_TYPES)


def has_power_meter_type(device_type):
    """True for models that report power/voltage/current."""
    return _matches_any(device_type, POWER_METER_TYPES)


# Garage door openers (MSG100, MSG200) and roller shutters (MRS100).
OPENER_TYPE_PREFIXES = ('msg', 'mrs')


def _is_opener(device, type_lower=''):
    """True for a device that opens and closes something.

    meross_iot builds its device classes from the abilities a device
    reports, so an opener that also reports ToggleX gets async_turn_on and
    looked like a plug to this add-on - one Enter or two digits of the
    favourites layer away from moving a garage door. Recognised both by
    the mixin (async_open, which only GarageOpenerMixin and
    RollerShutterTimerMixin have) and by the model name.
    """
    if hasattr(device, 'async_open'):
        return True
    return (type_lower or '').startswith(OPENER_TYPE_PREFIXES)


def fallback_outlet_count(device_type):
    """Known outlet count for a multi-outlet model, or 0 if not a known one."""
    t = (device_type or '').lower()
    for key in sorted(MULTI_OUTLET_FALLBACK, key=len, reverse=True):
        if key in t:
            return MULTI_OUTLET_FALLBACK[key]
    return 0


def _outlets_from_raw_channels(raw_channels, device_type):
    """Determines the real outlet channel indices of a multi-outlet device.

    ``raw_channels`` is the ``channels`` list from the HTTP device list
    (``HttpDeviceInfo.channels``, a list of dicts) - the SAME source that
    ``meross_iot`` parses into ``device.channels`` for the online path.
    Index 0 is always the master channel (it switches the whole device and
    carries no outlet name); see ``BaseDevice._parse_channels``.

    Returns a list of real channel indices, e.g. [1, 2] for an MSS620 or
    [1, 2, 3, 4, 5] for an MSS425F. Empty list = not a multi-outlet device.

    Deriving the indices instead of hardcoding a count is what keeps the
    offline path aligned with the online path: same indices means same
    channel UUIDs (favorites keep working) and same outlet names.
    """
    count = len(raw_channels) if raw_channels else 0
    if count > 2:
        # master + at least 2 outlets -> trust the cloud data
        return list(range(1, count))

    fallback = fallback_outlet_count(device_type)
    if not fallback:
        return []

    if count == fallback:
        # Exactly as many entries as the model has outlets: the cloud left
        # out the master entry, so the entries ARE the outlets. Some firmware
        # versions do this - both outlets used to drop out of the menu here,
        # because meross_iot always marks channel 0 as master and the filter
        # on that then left a single channel.
        log.warning(
            f"Meross {device_type}: channel list without a master entry "
            f"({count} entries) - treating them as {count} outlets")
        return list(range(0, count))

    # The cloud sent an incomplete/missing channel list for a model we
    # know to have several outlets. Assume the usual layout
    # (index 0 = master, 1..n = outlets) so the outlets stay reachable.
    log.warning(
        f"Meross {device_type}: unusable channel list from the cloud "
        f"({count} entries) - assuming {fallback} outlets")
    return list(range(1, fallback + 1))


def _clean_outlet_name(val):
    """Cleans an outlet name coming from the Meross cloud.

    The meross_iot placeholders "Main channel"/"master" and empty values do
    NOT count as a real name. Returns the cleaned name or None.
    """
    if not val:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("main channel", "master"):
        return None
    return s


def _outlet_name_from_raw_channels(raw_channels, index):
    """Reads the outlet name (devName) from the raw HTTP channel data.

    ``raw_channels`` is the ``channels`` list of the HTTP device list (a list
    of dicts). Returns the name or None. Works online and offline, since this
    data already comes with the device list.
    """
    try:
        if raw_channels and 0 <= index < len(raw_channels):
            raw = raw_channels[index]
            if isinstance(raw, dict):
                return _clean_outlet_name(raw.get('devName'))
    except Exception as e:
        log.debug(f"Reading the outlet name from the raw data failed: {e}")
    return None


# ============================================================
# Smart error filter for known harmless meross_iot errors
# ============================================================

class MerossErrorFilter(logging.Filter):
    """Filters known harmless meross_iot errors and logs them as DEBUG instead of ERROR"""

    KNOWN_HARMLOSE_PATTERNS = [
        # Unhandled events (harmless - device sends unimplemented data)
        'Appliance.Control.Sensor.LatestX is not currently handled',
        'Unhandled/NotImplemented event handler for Namespace.HUB_SENSOR_ALL',
        'Push notification parsing failed',
        # Unimplemented namespaces
        'is not currently handled/recognized',
        'Appliance.Config.DeviceCfg',
        # MQTT warnings
        'Callback API version 1 is deprecated',
        'that has become online while we were offline',
        # Timeouts
        'Timeout occurred while waiting',
        'TimeoutError',
        'CommandTimeoutError',
        'asyncio.exceptions.CancelledError',
        'Error occurred during subdevice update',
        '_async_send_and_wait_ack',
        # Hub/subdevice errors
        'HubMts100Mixin',
        'subdevice update',
        # Enrollment errors
        'ENROLLEMENT: Failed to enroll device',
        'It must be offline',
        'Device is unreachable',
        # Device type recognised from the built-in table - information only.
        'was built statically via known types',
        # ---- Reconnect of the MQTT session ----
        # When the MQTT connection drops, meross_iot sets ALL devices to
        # OnlineStatus.UNKNOWN (_notify_connection_drop sends status -1).
        # Once it is back the library re-determines the status and reports two
        # lines for EVERY device: "Updating status for device X" and "X
        # changed its online status ... (was UNKNOWN, now is ONLINE)". With
        # ten devices that is twenty lines per reconnect - and the MQTT
        # keepalive is 30 seconds, so a brief Wi-Fi switch is enough.
        #
        # This is not a fault but the repair: it is exactly what makes the
        # status correct again after a network gap. The first of the two
        # lines is clearly a debug output in the library code that was
        # declared as a warning by accident.
        'Updating status for device',
        'changed its online status while manager was offline',
        # On NVDA shutdown/logout: responses arrive after the event loop
        # has already closed.
        'as the event loop has been closed already',
        # Unimplemented namespaces - the same class as the already
        # filtered "is not currently handled" messages.
        'Uncaught push notification',
        'does not handle messages received on topic',
        # Hub messages: sensor data arrives before the subdevice is
        # registered. Mostly MS100/MS130 on an MSH300/MSH450.
        'that has not yet been',
        'which has not been registered with this',
    ]

    # DELIBERATELY not filtered although they also come from meross_iot -
    # they can point at a real problem and must stay visible:
    #   'Failed to subscribe to topics'          - connection really broken
    #   'Invalid signature received'             - security relevant
    #   'Unhandled message method'               - library asks for a report
    #   'not available in the local registry'    - our device list is stale
    #   'This future is already done'            - internal error
    #   'Please invoke async_update()'           - programming error

    def filter(self, record):
        """Filters ERROR messages and downgrades known harmless ones to DEBUG"""
        msg = record.getMessage()
        if record.levelno >= logging.WARNING:
            if any(pattern in msg for pattern in self.KNOWN_HARMLOSE_PATTERNS):
                record.levelno = logging.DEBUG
                record.levelname = 'DEBUG'
        return True


def _install_error_filter():
    """Installs the error filter for meross_iot loggers"""
    filter_instance = MerossErrorFilter()
    logger_names = [
        'meross_iot.model.enums',
        'meross_iot.manager',
        'meross_iot.controller.device',
        'meross_iot.controller.mixins.hub',
        'meross_iot.controller.mixins.runtime',
    ]
    for logger_name in logger_names:
        logger = logging.getLogger(logger_name)
        logger.addFilter(filter_instance)
    log.info("Meross error filter installed (suppresses known harmless errors)")


# ============================================================
# meross_iot is loaded on first use, not at import
# ============================================================
# Importing meross_iot pulls in aiohttp and its C extensions. That took about
# one second on NVDA's main thread while NVDA started (measured in the NVDA
# log), and it was spent even with Meross switched off. It now happens when
# the first MerossAPI is built - always on a background thread: the login,
# the connection test, the credential check.

MEROSS_AVAILABLE = None  # None: not tried yet, then True or False
MerossHttpClient = None  # noqa: N816
MerossManager = None  # noqa: N816
GenericSubDevice = None
OnlineStatus = None
_load_lock = threading.Lock()


def load_meross():
    """Imports meross_iot once and prepares it; True when it can be used.

    Thread-safe. Later calls return the first result at once. A module
    reload (NVDA+Ctrl+F3) starts again from None, so the MS130 patch is bound
    to the fresh module globals again - see _patch_ms130_event_handler.
    """
    global MEROSS_AVAILABLE, MerossHttpClient, MerossManager
    global GenericSubDevice, OnlineStatus
    with _load_lock:
        if MEROSS_AVAILABLE is not None:
            return MEROSS_AVAILABLE
        try:
            from meross_iot.http_api import MerossHttpClient as http_client
            from meross_iot.manager import MerossManager as manager
            from meross_iot.controller.device import GenericSubDevice as subdevice
            from meross_iot.model.enums import OnlineStatus as online_status
        except Exception as e:
            # ImportError, but also OSError when a C extension of the
            # wrong architecture refuses to load - Meross is then
            # unavailable, and the other platforms go on.
            MEROSS_AVAILABLE = False
            log.warning(f"meross_iot is not available: {type(e).__name__}: {e}")
            return False
        MerossHttpClient, MerossManager = http_client, manager
        GenericSubDevice, OnlineStatus = subdevice, online_status
        _apply_ssl_fix()
        _install_error_filter()
        _patch_ms130_event_handler()
        _patch_light_capacity()
        MEROSS_AVAILABLE = True
        return True


def _apply_ssl_fix():
    """Wires the certifi CA bundle into the aiohttp sessions of meross_iot.

    NVDA (Python 3.11/win32 and Python 3.13/win-amd64) gives aiohttp no
    system trust store, so without this the Meross certificates could not
    be verified.

    The add-on's own bundle, not certifi.where(): that names NVDA's copy
    (see http_session.bundled_ca_bundle).
    """
    try:
        import ssl
        import aiohttp
        import meross_iot.http_api as _meross_http_api
        from .http_session import bundled_ca_bundle

        cafile = bundled_ca_bundle()
        if cafile is None:
            import certifi
            cafile = certifi.where()
        ssl_context = ssl.create_default_context(cafile=cafile)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)

            class _CertifiClientSession(aiohttp.ClientSession):
                """aiohttp.ClientSession with certifi CA bundle for correct SSL verification."""
                def __init__(self, *args, **kwargs):
                    if 'connector' not in kwargs:
                        kwargs['connector'] = aiohttp.TCPConnector(ssl=ssl_context)
                    super().__init__(*args, **kwargs)

        _meross_http_api.ClientSession = _CertifiClientSession
        log.info(f"SSL fix active: meross_iot uses the CA bundle {cafile}")
    except Exception as e:
        log.warning(f"SSL fix could not be applied: {e}")


# ============================================================
# Thread-safe global databases for MS130 events & light mode
# ============================================================

_sensor_lock = threading.Lock()

# Format: {subdevice_id: {temperature: {latest: 1029}, humidity: {latest: 540},
# _hub_uuid: "xxx"}}
_MS130_SENSOR_DATA = {}

# Mapping hub UUID -> list of subdevice IDs
_MS130_HUB_TO_SUBDEVS = {}

# Last logged values per subdevice (deduplication against log spam)
_MS130_LAST_LOGGED = {}

_light_lock = threading.Lock()

# Global cache for light modes (UUID -> 'rgb' or 'white')
_LIGHT_MODE_CACHE = {}

# ------------------------------------------------------------
# Battery cache for hub subdevices (MS100/MS130/valves).
# Battery comes from the HUB_BATTERY namespace, which async_update() does NOT
# fetch, so it is polled separately and cached here. Populated by the API layer
# (background thread), read by the dialog (UI thread) -> needs its own lock.
# ------------------------------------------------------------
_battery_lock = threading.Lock()
# subdevice_id -> {'value': int_percent, 'ts': float}
_SUBDEV_BATTERY = {}
# hub_uuid -> float timestamp of the last SUCCESSFUL battery poll
_HUB_BATTERY_LAST_SUCCESS = {}
# hub_uuid -> float timestamp of the last battery poll ATTEMPT (success or not)
_HUB_BATTERY_LAST_ATTEMPT = {}


def get_subdevice_battery(subdev_id):
    """Thread-safe read of the cached battery percentage (or None)."""
    if not subdev_id:
        return None
    with _battery_lock:
        rec = _SUBDEV_BATTERY.get(subdev_id)
        return rec['value'] if rec else None


def set_subdevice_battery(subdev_id, value):
    """Thread-safe write of a battery percentage for a subdevice."""
    if not subdev_id or value is None:
        return
    with _battery_lock:
        _SUBDEV_BATTERY[subdev_id] = {'value': value, 'ts': time.time()}


def hub_battery_poll_due(hub_uuid, success_interval, retry_interval):
    """True if the hub's subdevice batteries should be (re)polled now.

    After a SUCCESSFUL poll we wait ``success_interval`` (battery changes
    slowly). As long as no success has been recorded yet - or the last success
    is older than the interval - we retry every ``retry_interval`` so a
    transient failure (e.g. a slow/timing-out hub) heals on its own instead of
    being blocked for a full hour.
    """
    if not hub_uuid:
        return False
    with _battery_lock:
        now = time.time()
        last_ok = _HUB_BATTERY_LAST_SUCCESS.get(hub_uuid, 0)
        if (now - last_ok) < success_interval:
            return False
        last_try = _HUB_BATTERY_LAST_ATTEMPT.get(hub_uuid, 0)
        return (now - last_try) >= retry_interval


def mark_hub_battery_attempt(hub_uuid, success):
    """Records a battery poll attempt (and, if successful, its success time)."""
    if not hub_uuid:
        return
    with _battery_lock:
        now = time.time()
        _HUB_BATTERY_LAST_ATTEMPT[hub_uuid] = now
        if success:
            _HUB_BATTERY_LAST_SUCCESS[hub_uuid] = now


def get_sensor_data(subdev_id):
    """Thread-safe access to MS130 sensor data."""
    with _sensor_lock:
        return _MS130_SENSOR_DATA.get(subdev_id)


def set_sensor_data(subdev_id, data):
    """Thread-safe write access to MS130 sensor data."""
    with _sensor_lock:
        _MS130_SENSOR_DATA[subdev_id] = data


def get_sensor_data_keys():
    """Thread-safe copy of the known subdevice IDs."""
    with _sensor_lock:
        return list(_MS130_SENSOR_DATA.keys())


def register_hub_subdevice(hub_uuid, subdev_id):
    """Thread-safe registration of a hub -> subdevice mapping."""
    with _sensor_lock:
        if hub_uuid not in _MS130_HUB_TO_SUBDEVS:
            _MS130_HUB_TO_SUBDEVS[hub_uuid] = []
        if subdev_id not in _MS130_HUB_TO_SUBDEVS[hub_uuid]:
            _MS130_HUB_TO_SUBDEVS[hub_uuid].append(subdev_id)
            log.debug(f"MS130 mapping: hub {hub_uuid} -> subdevice {subdev_id}")


def check_and_update_logged(subdev_id, current_key):
    """Thread-safe deduplication logging. Returns True if new."""
    with _sensor_lock:
        last_key = _MS130_LAST_LOGGED.get(subdev_id)
        if current_key != last_key:
            _MS130_LAST_LOGGED[subdev_id] = current_key
            return True
        return False


# How long a light mode set from here outranks what the lamp says about
# itself.
#
# The cache exists because the lamp lags: right after a colour or a white
# has been sent, its own status still describes the previous setting, and
# the tree would flip back for a poll or two. That part is right.
#
# What was wrong is that it never expired, while it is consulted BEFORE
# the lamp's own capacity value. A mode remembered from an earlier action
# therefore outranked the device for good, and any change made anywhere
# else - at the lamp itself, in the Meross app, by a scene - never got
# through. An MSL450 switched on in white mode was announced as being in
# colour mode because a colour had been chosen here at some point.
#
# Sixty seconds, the same window VeSync uses for its per-field protection
# (PROTECT_WINDOW there), and comfortably longer than a Meross poll
# interval of 30 to 45 seconds. Inside it the user's own action wins,
# outside it the lamp does.
LIGHT_MODE_WINDOW = 60.0


def get_light_mode(uuid, window=LIGHT_MODE_WINDOW):
    """Thread-safe access to the global light mode cache.

    None once the entry has aged past ``window`` - see LIGHT_MODE_WINDOW
    for why it expires at all.
    """
    with _light_lock:
        entry = _LIGHT_MODE_CACHE.get(uuid)
    if not entry:
        return None
    mode, written = entry
    if time.time() - written > window:
        return None
    return mode


def set_light_mode_cache(uuid, mode):
    """Thread-safe write access to the global light mode cache."""
    with _light_lock:
        _LIGHT_MODE_CACHE[uuid] = (mode, time.time())


# ============================================================
# MS130 event handler monkey patch
# ============================================================

def _patch_ms130_event_handler():
    """Patches GenericSubDevice to intercept HUB_SENSOR_ALL events.

    IMPORTANT - behavior on NVDA module reload (NVDA+Ctrl+F3):
    On reload THIS module (``meross_devices``) is imported fresh and gets a
    new, empty ``_MS130_SENSOR_DATA`` dict. ``meross_iot`` however stays in
    ``sys.modules`` - the class ``GenericSubDevice`` (and thus an already
    installed handler) survives the reload.

    If the patch were skipped here with a simple "already patched?" check,
    the OLD handler from the previous load would stay installed. Its closure
    writes incoming MS130 events into the OLD (orphaned) dict while the new
    device wrappers read from the NEW, empty dict -> MS130 sensors show no
    data after the reload (MS100 is not affected because it reads directly
    from the meross_iot object).

    Solution: reinstall the handler on every load (``load_meross`` runs it,
    and a reload starts that over) so it is bound to the current module
    globals (``set_sensor_data`` etc.). The REAL original
    handler is saved once on the class object and always it (not the most
    recently installed one) is wrapped - so no growing handler chain stacks
    up across multiple reloads.
    """
    if not GenericSubDevice:
        return

    # Save the real meross_iot original handler only ONCE (on the class object,
    # which survives reloads). On further calls reuse the same original instead
    # of wrapping the already installed patch again.
    if hasattr(GenericSubDevice, '_ms130_original_handler'):
        original_handler = GenericSubDevice._ms130_original_handler
        reinstall = True
    else:
        original_handler = GenericSubDevice.async_handle_subdevice_notification
        GenericSubDevice._ms130_original_handler = original_handler
        reinstall = False

    async def patched_handler(self, namespace, data):
        """Intercept HUB_SENSOR_ALL events and store the data"""
        try:
            if 'temperature' in data or 'humidity' in data:
                subdev_id = data.get('id')
                if subdev_id:
                    set_sensor_data(subdev_id, data)

                    if hasattr(self, '_hub') and hasattr(self._hub, 'uuid'):
                        register_hub_subdevice(self._hub.uuid, subdev_id)

                    temp_val = data.get('temperature', {}).get('latest', '?')
                    hum_val = data.get('humidity', {}).get('latest', '?')
                    if check_and_update_logged(subdev_id, (temp_val, hum_val)):
                        log.debug(f"MS130 event: id={subdev_id}, temp={temp_val}, hum={hum_val}")
        except Exception as e:
            log.debug(f"MS130 event interceptor error: {e}")

        return await original_handler(self, namespace, data)

    GenericSubDevice.async_handle_subdevice_notification = patched_handler
    GenericSubDevice._ms130_handler_patched = True
    if reinstall:
        # Happens after an NVDA module reload: the handler now points to the
        # current module globals again (fresh _MS130_SENSOR_DATA).
        log.info("MS130 event handler reinstalled after the reload")
    else:
        log.info("MS130 event handler patched")


# ============================================================
# Light capacity - meross_iot reads it nowhere
# ============================================================

# The bits of a lamp's "capacity" that name its mode: 1 colour, 2 white
# (colour temperature). 4 is the brightness, which is no mode.
_LIGHT_MODE_BITS = 1 | 2


def store_light_capacity(device, light):
    """Writes the capacity of a light payload into meross_iot's LightInfo.

    ``light`` is the "light" object of a push or of the System.All digest -
    a dict, on some models a list of them. Only a capacity that names a
    mode is kept: a payload about the brightness alone says nothing about
    white or colour and must not overwrite what is known.
    """
    entries = light if isinstance(light, list) else [light]
    status = getattr(device, '_channel_light_status', None)
    if not isinstance(status, dict):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        capacity = entry.get('capacity')
        if not isinstance(capacity, int) or not capacity & _LIGHT_MODE_BITS:
            continue
        info = status.get(entry.get('channel', 0))
        if info is not None:
            info._capacity = capacity


def _patch_light_capacity(light_mixin=None, namespace=None):
    """Keeps the capacity a lamp reports, which meross_iot throws away.

    The lamp says which mode it is in through ``capacity``. meross_iot takes
    rgb, luminance and temperature from a push and from the System.All
    digest, never the capacity, so ``LightInfo._capacity`` stayed None for
    good. is_in_rgb_mode then fell through to its heuristic as soon as the
    LIGHT_MODE_WINDOW was over - and the heuristic takes temperature 0 for
    "not white", while 0 is the warm white this add-on sends. A lamp in warm
    white was shown in colour mode with its last colour, after every NVDA
    start and a minute after any change (live test of 2026-12-18: digest
    capacity 6, temperature 0, rgb 255,128,0 - shown as "Color: orange").

    Wraps the two handlers and stores the capacity after them, when the
    LightInfo of the channel exists. Reload handling as in
    _patch_ms130_event_handler: the real originals are kept on the class,
    and always they are wrapped. The arguments are for the checks.

    The wrappers keep the parameter names ``namespace`` and ``data``: the
    other mixins call these handlers through super() with exactly those
    keywords.
    """
    if light_mixin is None or namespace is None:
        try:
            from meross_iot.controller.mixins.light import LightMixin
            from meross_iot.model.enums import Namespace
        except Exception as e:
            log.debug(f"Light capacity patch skipped: {e}")
            return
        light_mixin, namespace = LightMixin, Namespace
    ns_enum = namespace

    originals = getattr(light_mixin, '_shc_light_originals', None)
    if originals is None:
        originals = (light_mixin.async_handle_push_notification,
                     light_mixin.async_handle_update)
        light_mixin._shc_light_originals = originals
    original_push, original_update = originals

    async def patched_push(self, namespace, data):
        handled = await original_push(self, namespace=namespace, data=data)
        try:
            if namespace == ns_enum.CONTROL_LIGHT:
                store_light_capacity(self, (data or {}).get('light'))
        except Exception as e:
            log.debug(f"Light capacity from push not stored: {e}")
        return handled

    async def patched_update(self, namespace, data):
        handled = await original_update(self, namespace=namespace, data=data)
        try:
            if namespace == ns_enum.SYSTEM_ALL:
                digest = (data or {}).get('all', {}).get('digest', {})
                store_light_capacity(self, digest.get('light'))
        except Exception as e:
            log.debug(f"Light capacity from digest not stored: {e}")
        return handled

    light_mixin.async_handle_push_notification = patched_push
    light_mixin.async_handle_update = patched_update
    log.info("Light capacity patch installed")



def _auto_configure_custom_names(devices):
    """Automatically configures channel names for multi-channel devices (optional)"""


# ============================================================
# MerossChannel
# ============================================================

class MerossChannel:
    """Wrapper for a single channel of a multi-channel device"""

    @staticmethod
    def _resolve_outlet_name(parent_device, channel_info):
        """Determines the outlet name given in the Meross app.

        Sources in this order:
          1. channel_info.name (from meross_iot; = devName of the cloud)
          2. raw data of the HTTP device list
             (_cached_http_info.channels[i].devName), in case meross_iot did
             not pass the name through.

        The meross_iot placeholder "Main channel" and empty values do NOT
        count as a real name. Returns the name (str) or None.

        Note: not every Meross model exposes the outlet names via the cloud
        API - some store them app-locally only. None here simply means the
        cloud sent no name (visible as DEBUG in the NVDA log).
        """
        # 1. From the parsed ChannelInfo
        name = _clean_outlet_name(getattr(channel_info, 'name', None))
        if name:
            return name

        # 2. Raw data of the HTTP device list as a fallback
        dev = getattr(parent_device, '_device', None)
        http_info = getattr(dev, '_cached_http_info', None)
        raw_channels = getattr(http_info, 'channels', None)
        name = _outlet_name_from_raw_channels(raw_channels, channel_info.index)
        if name:
            return name

        log.debug(
            f"No outlet name from the Meross cloud for {parent_device.name} "
            f"channel {channel_info.index} - using the number")
        return None

    def __init__(self, parent_device, channel_info, display_position=None):
        self._parent_device = parent_device
        self._channel_info = channel_info
        self.channel_index = channel_info.index
        self.index = channel_info.index  # alias, mirrors the offline channel
        self.uuid = f"{parent_device.uuid}_ch{channel_info.index}"

        ausgang_nr = display_position if display_position is not None else (channel_info.index + 1)
        # Short outlet label: the name given in the Meross app if there is
        # one, otherwise the generic numbered label. A custom name replaces
        # the numbered one completely.
        outlet_name = self._resolve_outlet_name(parent_device, channel_info)
        if outlet_name:
            self.outlet_label = outlet_name
        else:
            # Translators: Compact outlet label with the outlet number.
            self.outlet_label = _("Outlet {number}").format(number=ausgang_nr)
        # Full name including the device ("garden: pump") - used wherever
        # the context (the parent device) is not obvious anyway:
        # announcements, favorites, toggle action.
        # Translators: Full channel name: device name plus outlet label.
        self.name = _("{device}: {outlet}").format(
            device=parent_device.name, outlet=self.outlet_label)

        self.type = parent_device.type
        self.parent_name = parent_device.name

        self.is_plug = parent_device.is_plug
        self.is_light = parent_device.is_light
        self.is_opener = getattr(parent_device, 'is_opener', False)
        self.is_sensor = False
        self.is_temperature_sensor = False
        self.is_water_sensor = False
        self.has_power_meter = parent_device.has_power_meter
        self.is_hub = False
        self.is_channel = True
        self._is_on = False
        # Timestamp of the last push update (0.0 = none yet). See
        # _update_status() for why this is a timestamp and not a bool.
        self._push_ts = 0.0

        self._update_status()

    @property
    def _device(self):
        """The live meross_iot device object of the parent.

        Deliberately a property and NOT a copy taken in __init__:
        ``MerossAPI.update_device_status()`` replaces ``parent._device`` with a
        freshly looked-up object on every poll (and meross_iot hands out a NEW
        object after an MQTT reconnect / re-enrollment). A copy taken once at
        construction time would keep pointing at the old, orphaned object and
        the channel status would silently freeze.
        """
        return self._parent_device._device

    @property
    def is_offline(self):
        """An outlet is offline when its device is."""
        return bool(getattr(self._parent_device, 'is_offline', False))

    def mark_push_update(self, state):
        """Applies a state received via MQTT push and opens the grace window.

        Called by the API layer instead of poking the private attributes.
        """
        self._is_on = bool(state)
        self._push_ts = time.time()

    def _update_status(self):
        """Updates the status for this channel.

        A poll that overlaps an incoming push would overwrite the fresher push
        value with the stale polled one, so pushes win for
        PUSH_GRACE_SECONDS. IMPORTANT: this is a short time window, not a
        permanent latch - a previous version used a ``_push_updated`` boolean
        that was never reset anywhere, which turned this method into a
        permanent no-op for the channel. From then on the channel state
        depended solely on MQTT pushes, so a single missed push (reconnect,
        switching via the Meross app or at the device itself) left the channel
        displaying the wrong state for the rest of the NVDA session, with no
        way to recover. The time window heals on its own.
        """
        try:
            if (time.time() - self._push_ts) < PUSH_GRACE_SECONDS:
                return
            device = self._device
            if hasattr(device, 'is_on'):
                self._is_on = device.is_on(channel=self.channel_index)
        except Exception as e:
            log.debug(f"Channel status update failed for {self.name}: {e}")

    @property
    def is_on(self):
        return self._is_on

    @property
    def unique_id(self):
        """Unique ID - already unique for channels (parent_uuid_chX)."""
        return self.uuid

    def get_power(self):
        if not self.has_power_meter:
            return None
        try:
            if hasattr(self._device, 'get_power_consumption'):
                metrics = self._device.get_power_consumption(channel=self.channel_index)
                if hasattr(metrics, 'power'):
                    return round(metrics.power, 1)
            return None
        except Exception as e:
            log.debug(f"Could not fetch the power consumption of {self.name}: {e}")
            return None


# ============================================================
# MerossDevice
# ============================================================

class MerossDevice:
    """Wrapper for a Meross device with a simple interface"""

    # Class-level defaults. MerossOfflineDevice deliberately does NOT call
    # super().__init__() (it wraps an HttpDeviceInfo, not a live device), but it
    # DOES inherit methods that read these attributes - e.g. is_in_rgb_mode()
    # reads self._light_mode outside of any try block, which used to raise
    # AttributeError for every offline MSL lamp. Defining them here means every
    # subclass has them, whatever its __init__ does.
    _light_mode = None
    _cached_rgb = None
    _cached_temperature = None
    _cached_metrics = None
    _subdevice_id = None
    is_channel = False       # counterpart to MerossChannel.is_channel = True
    is_multi_channel = False
    # Set for a device that is offline as a whole object: the stand-in for a
    # device the sign-in found offline, a hub sensor carried over. The poll
    # skips those (see MerossAPI.update_device_status).
    _marked_offline = False
    # A garage door opener or a roller shutter (see _is_opener). Shown, never
    # switched: the add-on has no open/close with a confirmation, and an
    # on/off guessed for a door is not one to send.
    is_opener = False

    def __init__(self, device):
        self._device = device
        self.uuid = device.uuid
        self.name = device.name
        self.type = device.type
        self._is_on = False
        self._last_event_data = {}
        self._channels = []
        self._cached_metrics = None
        self._light_mode = None
        self._cached_rgb = None
        self._cached_temperature = None

        # Subdevice ID for hub-based devices (MS130, MS100)
        self._subdevice_id = None
        if hasattr(device, 'subdevice_id') and device.subdevice_id:
            self._subdevice_id = device.subdevice_id
        elif hasattr(device, '_subdevice_id') and device._subdevice_id:
            self._subdevice_id = device._subdevice_id

        # Detect the device type
        type_lower = self.type.lower()

        self.is_plug = (
            is_plug_type(type_lower)
            or ("mss" in type_lower and "plug" in self.name.lower())
        )
        self.is_light = "msl" in type_lower or "light" in type_lower or "lamp" in type_lower
        self.is_diffuser = "mod150" in type_lower or hasattr(device, 'async_set_spray_mode')
        self.is_temperature_sensor = is_temperature_sensor_type(type_lower)
        self.is_water_sensor = is_water_sensor_type(type_lower)
        self.is_sensor = self.is_temperature_sensor or self.is_water_sensor
        # MOP320 meters per outlet; the actual read is guarded by
        # hasattr(get_power_consumption) in case the cloud does not report the
        # capability for a particular variant.
        self.has_power_meter = has_power_meter_type(type_lower)
        self.is_hub = "msh" in type_lower or hasattr(device, 'get_subdevices')
        self.is_opener = _is_opener(device, type_lower)

        # Multi-channel devices
        self.is_multi_channel = False
        self._channels = []

        self._setup_channels(device)

        if "ms130" in type_lower:
            self._setup_ms130_handler()

        try:
            self._update_status()
        except Exception as e:
            log.debug(f"Ignored error in __init__: {e}")

    @property
    def is_offline(self):
        """Whether the device is offline - marked so, or reported so.

        It used to be a plain attribute that only the offline stand-in set.
        A device that was online at the sign-in and lost its connection
        later kept ``False``: the menu showed "Off" and offered to switch it
        on. meross_iot does know better - a push sets ``online_status`` to
        OFFLINE, the next one back to ONLINE - so that is read here, each
        time, and the device comes back by itself.

        Only OFFLINE counts. UNKNOWN is what every device carries for the
        moment of an MQTT reconnect, and a hub sensor has no status of its
        own that could be trusted (see _meross_subdevice_online).
        """
        if self._marked_offline:
            return True
        if self._subdevice_id:
            return False
        status = getattr(getattr(self, '_device', None), 'online_status', None)
        return getattr(status, 'value', None) == 2  # OnlineStatus.OFFLINE

    @is_offline.setter
    def is_offline(self, value):
        self._marked_offline = bool(value)

    def _setup_channels(self, device):
        """Determines the outlets of a multi-outlet device - as offline does.

        This used to read::

            non_master = [ch for ch in device.channels
                          if not ch.is_master_channel]
            if len(non_master) > 1: ...

        ``meross_iot`` ALWAYS sets ``is_master_channel = (index == 0)``
        (``lib/meross_iot/controller/device.py``), no matter whether channel 0
        really is a master. If the cloud reports only ``[pump, light]``
        instead of ``[master, pump, light]`` for an MSS620, one channel is
        left after the filter, ``is_multi_channel`` becomes False - and BOTH
        outlets vanish from the menu.

        The lookup now goes through the same helper as offline
        (``_outlets_from_raw_channels``), which falls back to
        ``MULTI_OUTLET_FALLBACK`` on an unusable channel list. The real gain
        is not that single case but that online and offline path yield the
        same channel indices by construction: same indices = same channel
        UUIDs = favorites survive an offline period.
        """
        channels = getattr(device, 'channels', None) or []
        raw_channels = getattr(
            getattr(device, '_cached_http_info', None), 'channels', None)
        # Prefer the raw data; without it the parsed list stands in - it
        # comes from the same source and has the same length.
        indices = _outlets_from_raw_channels(raw_channels or channels, self.type)
        if not indices:
            return

        by_index = {}
        for ch_info in channels:
            try:
                by_index[ch_info.index] = ch_info
            except AttributeError:
                continue

        for position, index in enumerate(indices, start=1):
            ch_info = by_index.get(index)
            if ch_info is None:
                # The cloud does not know the index (fallback case).
                # Without a ChannelInfo no MerossChannel can be built - the
                # offline path takes this case.
                log.debug(
                    f"Meross {self.name}: channel {index} not in the channel "
                    f"list - skipped")
                continue
            self._channels.append(MerossChannel(self, ch_info, position))

        if self._channels:
            self.is_multi_channel = True
            log.info(
                f"Multi-channel device detected: {self.name} with "
                f"{len(self._channels)} channels "
                f"(indices {[c.channel_index for c in self._channels]})")

    def _setup_ms130_handler(self):
        """Registers the event handler for MS130 HUB_SENSOR_ALL events"""
        try:
            if hasattr(self._device, '_event_handlers'):
                original_handler = getattr(self._device, 'async_handle_subdevice_notification', None)

                async def custom_handler(namespace, payload):
                    if 'temperature' in payload or 'humidity' in payload:
                        self._last_event_data = payload
                        log.debug(
                            f"MS130 event received for {self.name}: "
                            f"Temp={payload.get('temperature', {}).get('latest', '?') / 100.0 if 'temperature' in payload else '?'}°C"
                        )
                    if original_handler:
                        await original_handler(namespace, payload)

                self._device.async_handle_subdevice_notification = custom_handler
        except Exception as e:
            log.debug(f"MS130 handler setup failed: {e}")

    def update_from_hub_event(self, event_data):
        """Manual update method for hub events (fallback)"""
        if 'temperature' in event_data or 'humidity' in event_data:
            self._last_event_data = event_data
            log.debug(f"MS130 manual event update for {self.name}")

    def get_subdevices(self):
        """Returns the subdevices (hubs only)"""
        if not self.is_hub:
            return []
        try:
            if hasattr(self._device, 'get_subdevices'):
                if callable(self._device.get_subdevices):
                    return self._device.get_subdevices()
                return self._device.get_subdevices
            return []
        except Exception as e:
            log.debug(f"Could not fetch the subdevices: {e}")
            return []

    def get_channels(self):
        return self._channels if self.is_multi_channel else []

    def _update_channels_status(self):
        if not self.is_multi_channel or not self._channels:
            return
        try:
            for ch in self._channels:
                ch._update_status()
        except Exception as e:
            log.debug(f"Channel status update failed for {self.name}: {e}")

    def _update_status(self):
        """Updates the status (without power - that is loaded asynchronously)"""
        try:
            if self.is_light:
                self._light_mode = None
                self._cached_rgb = None
                self._cached_temperature = None

            if hasattr(self._device, 'get_current_spray_mode'):
                from meross_iot.model.enums import DiffuserSprayMode
                current_mode = self._device.get_current_spray_mode()
                self._is_on = (current_mode != DiffuserSprayMode.OFF)
                log.debug(f"Diffuser {self.name} status: mode={current_mode}, is_on={self._is_on}")
            elif hasattr(self._device, 'is_on'):
                if callable(self._device.is_on):
                    self._is_on = self._device.is_on()
                else:
                    self._is_on = self._device.is_on
            elif hasattr(self._device, 'get_status'):
                self._is_on = self._device.get_status()

            self._update_channels_status()

        except Exception as e:
            log.debug(f"Status update failed for {self.name}: {e}")

    @property
    def is_on(self):
        return self._is_on

    @property
    def unique_id(self):
        """Unique ID for this device (important for favorites management).

        For hub subdevices (MS100/MS130 sensors) the subdevice ID is
        appended to the hub UUID, since all sensors of one hub would
        otherwise share the same UUID. For normal devices identical to uuid.
        """
        subdev_id = getattr(self, '_subdevice_id', None)
        if subdev_id:
            return f"{self.uuid}_{subdev_id}"
        return self.uuid

    def get_diffuser_spray_mode(self):
        """Returns the current spray mode as a string (diffusers only)"""
        if not self.is_diffuser:
            return None
        try:
            if hasattr(self._device, 'get_current_spray_mode'):
                from meross_iot.model.enums import DiffuserSprayMode
                mode = self._device.get_current_spray_mode()
                if mode == DiffuserSprayMode.OFF:
                    # Translators: Diffuser spray mode (off).
                    return _("Off")
                elif mode == DiffuserSprayMode.LIGHT:
                    # Translators: Diffuser spray mode (light).
                    return _("Light spray")
                elif mode == DiffuserSprayMode.STRONG:
                    # Translators: Diffuser spray mode (strong).
                    return _("Strong spray")
                else:
                    # Translators: Unknown diffuser spray mode.
                    return _("Unknown ({mode})").format(mode=mode)
        except Exception as e:
            log.debug(f"Failed to read the spray mode: {e}")
        # Translators: Spray mode of a diffuser that could not be read.
        return _("Unknown")

    # ---- Power metering ----

    def get_power(self):
        """Power in watts (MSS310/MSS315 only)"""
        if not self.has_power_meter:
            return None
        if self._cached_metrics is not None and hasattr(self._cached_metrics, 'power'):
            return round(self._cached_metrics.power, 1)
        return None

    def get_voltage(self):
        """Voltage in volts (MSS310/MSS315 only)"""
        if not self.has_power_meter:
            return None
        if self._cached_metrics is not None and hasattr(self._cached_metrics, 'voltage'):
            return round(self._cached_metrics.voltage, 1)
        return None

    def get_current(self):
        """Amperage in amps (MSS310/MSS315 only)"""
        if not self.has_power_meter:
            return None
        if self._cached_metrics is not None and hasattr(self._cached_metrics, 'current'):
            return round(self._cached_metrics.current, 3)
        return None

    # ---- Temperature sensors ----

    def get_temperature(self):
        """Returns the temperature (temperature sensors only)"""
        if not self.is_temperature_sensor:
            return None
        try:
            if self.type.lower() == 'ms130':
                # Push data first - it is the freshest. But NOT return here:
                # right after a start no event has arrived yet, and the value
                # may well be readable from the subdevice already. Returning
                # early left such a sensor without any readings at all.
                value = self._get_ms130_value('temperature', scale=100.0)
                if value is not None:
                    return value

            # MS100 (and MS130 without push data yet): default method
            if hasattr(self._device, 'get_subdevices'):
                try:
                    subdev = self._own_subdevice()
                    if subdev is not None:
                        if hasattr(subdev, 'last_sampled_temperature'):
                            temp = subdev.last_sampled_temperature
                            if temp is not None:
                                return round(temp, 1)
                        elif hasattr(subdev, 'lastData') and isinstance(subdev.lastData, dict):
                            if 'temperature' in subdev.lastData:
                                temp = subdev.lastData['temperature']
                                if temp is not None:
                                    return round(temp, 1)
                except Exception as e:
                    log.error(f"MS100 {self.name}: failed to read the subdevices: {e}")

            if hasattr(self._device, 'last_sampled_temperature'):
                temp = self._device.last_sampled_temperature
                if temp is not None:
                    return round(temp, 1)

            if hasattr(self._device, 'last_sample'):
                sample = self._device.last_sample
                if isinstance(sample, dict) and 'temperature' in sample:
                    temp = sample['temperature']
                    if temp is not None:
                        return round(temp, 1)

            return None
        except Exception as e:
            log.error(f"Failed to fetch the temperature of {self.name}: {e}", exc_info=True)
            return None

    def get_humidity(self):
        """Returns the humidity (temperature sensors only)"""
        if not self.is_temperature_sensor:
            return None
        try:
            if self.type.lower() == 'ms130':
                # See get_temperature(): push data first, generic paths after.
                value = self._get_ms130_value('humidity', scale=10.0)
                if value is not None:
                    return value

            if hasattr(self._device, 'get_subdevices'):
                try:
                    subdev = self._own_subdevice()
                    if subdev is not None:
                        if hasattr(subdev, 'last_sampled_humidity'):
                            humidity = subdev.last_sampled_humidity
                            if humidity is not None:
                                return round(humidity, 1)
                        elif hasattr(subdev, 'lastData') and isinstance(subdev.lastData, dict):
                            if 'humidity' in subdev.lastData:
                                humidity = subdev.lastData['humidity']
                                if humidity is not None:
                                    return round(humidity, 1)
                except Exception as e:
                    log.error(f"MS100 {self.name}: failed to read the subdevice humidity: {e}")

            if hasattr(self._device, 'last_sampled_humidity'):
                humidity = self._device.last_sampled_humidity
                if humidity is not None:
                    return round(humidity, 1)

            if hasattr(self._device, 'last_sample'):
                sample = self._device.last_sample
                if isinstance(sample, dict) and 'humidity' in sample:
                    humidity = sample['humidity']
                    if humidity is not None:
                        return round(humidity, 1)

            return None
        except Exception as e:
            log.error(f"Failed to fetch the humidity of {self.name}: {e}", exc_info=True)
            return None

    def _get_ms130_value(self, field, scale):
        """Helper: reads an MS130 sensor value from the thread-safe database.

        Args:
            field: 'temperature' or 'humidity'
            scale: division factor (100.0 for temperature, 10.0 for humidity)
        """
        subdev_id = self._resolve_subdevice_id()
        if subdev_id:
            event_data = get_sensor_data(subdev_id)
            if event_data and field in event_data:
                raw = event_data[field]
                if isinstance(raw, dict) and 'latest' in raw:
                    return round(raw['latest'] / scale, 1)
        else:
            log.debug(
                f"MS130 {self.name}: no subdevice ID resolvable yet "
                f"(known event data: {get_sensor_data_keys()})")
        return None

    def _own_subdevice(self):
        """This sensor among the subdevices of ``self._device``, or None.

        For a sensor whose device object is its hub. Reading the FIRST
        subdevice of the hub, as this used to, gave every sensor on it the
        values of one of them - or none, when the first was a leak sensor.
        """
        try:
            subdevices = list(self._device.get_subdevices())
        except Exception as e:
            log.debug(f"Could not read the subdevices of {self.name}: {e}")
            return None
        sub_id = self._resolve_subdevice_id()
        if sub_id:
            for subdev in subdevices:
                if getattr(subdev, 'subdevice_id', None) == sub_id:
                    return subdev
            return None
        # Without an id only an unambiguous answer is one.
        return subdevices[0] if len(subdevices) == 1 else None

    def _resolve_subdevice_id(self):
        """Determines the subdevice ID for hub-based devices."""
        if self._subdevice_id:
            return self._subdevice_id
        if hasattr(self._device, 'subdevice_id') and self._device.subdevice_id:
            self._subdevice_id = self._device.subdevice_id
            return self._subdevice_id
        if hasattr(self._device, '_subdevice_id') and self._device._subdevice_id:
            self._subdevice_id = self._device._subdevice_id
            return self._subdevice_id
        return None

    def is_water_detected(self):
        """Whether the sensor detects water (water sensors only).

        True or False, or None while the sensor has not reported a state.

        meross_iot calls the state ``is_leaking`` (Ms405Sensor, which serves
        the MS400 as well). This used to ask for ``is_triggered``, which no
        version of the library has: the answer was None for every sensor,
        so a leak was never announced, never written to the history, and
        the device tree said "no water" while the sensor reported one.
        """
        if not self.is_water_sensor:
            return None
        try:
            value = getattr(self._device, 'is_leaking', None)
            return None if value is None else bool(value)
        except Exception as e:
            log.debug(f"Could not fetch the water status: {e}")
            return None

    # ==================== Lamp functions ====================

    def supports_rgb(self, channel=0):
        if not self.is_light:
            return False
        try:
            type_lower = self.type.lower()
            if 'msl610' in type_lower:
                return False
            if hasattr(self._device, 'get_supports_rgb'):
                result = self._device.get_supports_rgb(channel=channel)
                if result:
                    return True
            if 'msl450' in type_lower or 'msl320' in type_lower:
                return True
            return False
        except Exception as e:
            log.debug(f"Failed to check the RGB support of {self.name}: {e}")
            return False

    def supports_luminance(self, channel=0):
        if not self.is_light:
            return False
        try:
            if hasattr(self._device, 'get_supports_luminance'):
                result = self._device.get_supports_luminance(channel=channel)
                if result:
                    return True
            type_lower = self.type.lower()
            if 'msl' in type_lower:
                return True
            return False
        except Exception as e:
            log.debug(f"Failed to check the brightness support of {self.name}: {e}")
            return False

    def supports_temperature(self, channel=0):
        if not self.is_light:
            return False
        try:
            if hasattr(self._device, 'get_supports_temperature'):
                result = self._device.get_supports_temperature(channel=channel)
                if result:
                    return True
            type_lower = self.type.lower()
            if 'msl450' in type_lower or 'msl610' in type_lower:
                return True
            if 'msl320' in type_lower:
                return False
            return False
        except Exception as e:
            log.debug(f"Failed to check the colour temperature support of {self.name}: {e}")
            return False

    def get_rgb_color(self, channel=0):
        if not self.is_light:
            return None
        try:
            if self._light_mode == 'rgb' and self._cached_rgb is not None:
                return self._cached_rgb
            if hasattr(self._device, 'get_rgb_color'):
                rgb = self._device.get_rgb_color(channel=channel)
                if rgb:
                    return rgb
            return None
        except Exception as e:
            log.debug(f"Failed to fetch the RGB colour of {self.name}: {e}")
            return None

    def get_luminance(self, channel=0):
        if not self.is_light:
            return None
        try:
            if hasattr(self._device, 'get_luminance'):
                luminance = self._device.get_luminance(channel=channel)
                if luminance is not None:
                    return luminance
            return None
        except Exception as e:
            log.debug(f"Failed to fetch the brightness of {self.name}: {e}")
            return None

    def get_color_temperature(self, channel=0):
        if not self.is_light:
            return None
        try:
            if hasattr(self._device, 'get_color_temperature'):
                temp = self._device.get_color_temperature(channel=channel)
                if temp is not None:
                    return temp
            return None
        except Exception as e:
            log.debug(f"Failed to fetch the colour temperature of {self.name}: {e}")
            return None

    def is_in_rgb_mode(self, channel=0):
        """Checks whether the lamp is currently in RGB color mode.

        Check order: device type -> global cache -> local cache ->
        capacity value -> fallback heuristic.

        The two caches only hold a mode that was set from here, and the
        global one only for LIGHT_MODE_WINDOW seconds. Past that the
        lamp's own capacity value decides, which is what makes a change
        made at the lamp or in the Meross app visible here at all.
        """
        if not self.is_light:
            return None

        type_lower = self.type.lower()

        if 'msl610' in type_lower:
            return False

        # Global cache (thread-safe)
        global_mode = get_light_mode(self.uuid)
        if global_mode == 'rgb':
            return True
        elif global_mode == 'white':
            return False

        # Local cache
        if self._light_mode == 'rgb':
            return True
        elif self._light_mode == 'white':
            return False

        # capacity from the library
        try:
            if hasattr(self._device, '_channel_light_status'):
                channel_info = self._device._channel_light_status.get(channel)
                if channel_info is not None and hasattr(channel_info, '_capacity'):
                    capacity = channel_info._capacity
                    if capacity is not None:
                        is_rgb = (capacity & 1) == 1
                        is_temp = (capacity & 2) == 2
                        if is_temp and not is_rgb:
                            return False
                        if is_rgb:
                            return True
        except Exception as e:
            log.debug(f"Failed to read the capacity of {self.name}: {e}")

        # Heuristic
        try:
            temperature = None
            try:
                if hasattr(self._device, '_channel_light_status'):
                    ci = self._device._channel_light_status.get(channel)
                    if ci is not None:
                        temperature = ci._temperature
            except Exception as e:
                log.debug(f"Ignored error in is_in_rgb_mode: {e}")

            if temperature is None:
                temperature = self.get_color_temperature(channel)

            rgb = self.get_rgb_color(channel)

            if temperature is not None and temperature > 0:
                return False

            if rgb is None or (rgb[0] == 0 and rgb[1] == 0 and rgb[2] == 0):
                return False

            r, g, b = rgb
            color_difference = max(r, g, b) - min(r, g, b)
            return color_difference > 50

        except Exception as e:
            log.debug(f"Failed to check the light mode of {self.name}: {e}")
            return None

    def set_light_mode(self, mode, rgb=None, temperature=None):
        """Sets the internal light mode and caches the values."""
        if mode in ('rgb', 'white'):
            self._light_mode = mode
            set_light_mode_cache(self.uuid, mode)
            log.debug(f"{self.name}: light mode set to '{mode}' (local + global)")
            # Also as the lamp's own statement, which counts once the
            # window is over: a lamp that sends no push after the change
            # would otherwise be judged by the capacity from before it.
            store_light_capacity(self._device, {
                'channel': 0,
                'capacity': (1 | 4) if mode == 'rgb' else (2 | 4)})

            if mode == 'rgb' and rgb is not None:
                self._cached_rgb = rgb
                self._cached_temperature = None
            elif mode == 'white' and temperature is not None:
                self._cached_temperature = temperature
                self._cached_rgb = None


# ============================================================
# MerossOfflineChannel
# ============================================================

class MerossOfflineChannel:
    """One outlet of an offline multi-outlet device.

    A real class rather than a ``type('OfflineChannel', (), {...})()`` throwaway,
    because that construct turned ``'get_power': lambda: None`` into an unbound
    method: ``ch.get_power()`` passed ``self`` into a zero-argument lambda and
    raised TypeError. It also only exposed ``.index`` while the online channel
    exposes ``.channel_index``, so callers looking up a channel by
    ``channel_index`` (``__init__.py``, ``meross_api.py``) hit an
    AttributeError. This class mirrors the MerossChannel interface exactly.
    """

    is_on = False
    is_offline = True
    is_channel = True
    is_sensor = False
    is_temperature_sensor = False
    is_water_sensor = False
    is_hub = False

    def __init__(self, parent_device, channel_index, display_position, outlet_label):
        self._parent_device = parent_device
        # Both spellings: online channels expose channel_index, and several
        # call sites look devices up by it.
        self.channel_index = channel_index
        self.index = channel_index
        self.display_position = display_position
        self.outlet_label = outlet_label
        # Same naming scheme as online: "<device>: <outlet>".
        # Translators: Full channel name: device name plus outlet label.
        self.name = _("{device}: {outlet}").format(
            device=parent_device.name, outlet=outlet_label)
        # UUID uses the REAL channel index - identical to the online path
        # (f"{uuid}_ch{channel_info.index}") so favorites created while the
        # device was online still match once it goes offline.
        self.uuid = f"{parent_device.uuid}_ch{channel_index}"
        self.type = parent_device.type
        self.parent_name = parent_device.name
        self.is_plug = parent_device.is_plug
        self.is_light = parent_device.is_light
        self.is_opener = getattr(parent_device, 'is_opener', False)
        self.has_power_meter = parent_device.has_power_meter

    @property
    def unique_id(self):
        return self.uuid

    def get_power(self):
        return None

    def get_voltage(self):
        return None

    def get_current(self):
        return None


# ============================================================
# MerossOfflineDevice
# ============================================================

class MerossOfflineDevice(MerossDevice):
    """Wrapper for offline Meross devices (from HttpDeviceInfo)"""

    def __init__(self, http_device_info):
        class PseudoDevice:
            def __init__(self, info):
                self.uuid = info.uuid
                self.name = info.dev_name
                self.type = info.device_type
                self.online_status = info.online_status

        self._http_info = http_device_info
        self._device = PseudoDevice(http_device_info)
        self.uuid = http_device_info.uuid
        self.name = http_device_info.dev_name
        self.type = http_device_info.device_type
        self._is_on = False
        self._last_event_data = {}
        self.is_offline = True

        type_lower = self.type.lower()
        # Same central model tables as the online path - previously these lists
        # were duplicated here and had drifted apart (the MOP320 was a metering
        # plug online but neither a plug nor a meter offline).
        self.is_plug = (
            is_plug_type(type_lower)
            or ("mss" in type_lower and "plug" in self.name.lower())
        )
        self.is_light = "msl" in type_lower or "light" in type_lower or "lamp" in type_lower
        self.is_diffuser = "mod150" in type_lower
        self.is_temperature_sensor = is_temperature_sensor_type(type_lower)
        self.is_water_sensor = is_water_sensor_type(type_lower)
        self.is_sensor = self.is_temperature_sensor or self.is_water_sensor
        self.has_power_meter = has_power_meter_type(type_lower)
        self.is_hub = "msh" in type_lower
        self.is_opener = _is_opener(None, type_lower)

        self.is_multi_channel = False
        self._channels = []
        self._build_offline_channels(http_device_info)

    def _build_offline_channels(self, http_device_info):
        """Builds the outlet list of an offline multi-outlet device.

        The channel indices come from the raw channel data of the HTTP device
        list - the SAME source the online path uses - instead of a hardcoded
        outlet count. The previous version assumed ``num_channels = 2`` for
        every mss620/mss425 and derived the offset as
        ``len(raw_channels) - num_channels``. That is correct for the MSS620
        (2 outlets) but wrong for the whole MSS425 series: an MSS425F has
        4 sockets + 1 USB group, so with 6 raw channels the offset became 4 and
        the device showed 2 outlets with the indices 4 and 5, labelled
        outlet 1 and outlet 2. Outlets disappeared, the remaining ones
        were mislabelled (what was announced as outlet 1 was physically
        outlet 4), and favorites broke because the channel UUIDs no longer
        matched the online ones.
        """
        # Raw channel data of the HTTP device list. Contains devName per outlet
        # EVEN WHILE THE DEVICE IS OFFLINE, which is what lets the outlet names
        # from the Meross app show up offline as well.
        raw_channels = getattr(http_device_info, 'channels', None) or []
        try:
            dump = [(i, c.get('devName') if isinstance(c, dict) else None)
                    for i, c in enumerate(raw_channels)]
            log.debug(f"Meross {self.name}: raw channels (index, devName) = {dump}")
        except Exception as e:
            log.debug(f"Raw channel dump failed: {e}")

        outlet_indices = _outlets_from_raw_channels(raw_channels, self.type)
        if not outlet_indices:
            return

        self.is_multi_channel = True
        named = 0
        for position, raw_idx in enumerate(outlet_indices, start=1):
            # Outlet name exactly as online: the name given in the Meross
            # app if the cloud provides one, otherwise the numbered label.
            outlet_name = _outlet_name_from_raw_channels(raw_channels, raw_idx)
            if outlet_name:
                outlet_label = outlet_name
                named += 1
            else:
                # Translators: Compact outlet label with the outlet number.
                outlet_label = _("Outlet {number}").format(number=position)
            self._channels.append(
                MerossOfflineChannel(self, raw_idx, position, outlet_label))

        log.info(
            f"Offline multi-channel device: {self.name} ({self.type}) with "
            f"{len(self._channels)} outlets, {named} of them named")

    def _raise_offline_error(self):
        # Translators: Error message: action on an offline device.
        raise RuntimeError(_("Device '{name}' is offline or unreachable").format(name=self.name))

    @property
    def is_on(self):
        return False

    def get_power(self):
        return None

    def get_diffuser_spray_mode(self):
        if not self.is_diffuser:
            return None
        # Translators: Spray mode display when the diffuser is offline.
        return _("Offline")

    def get_temperature(self):
        return None

    def get_humidity(self):
        return None

    def is_water_detected(self):
        return None

    def is_in_rgb_mode(self, channel=0):
        """Unknown while offline - consistent with the other getters here.

        The inherited implementation would fall through to its heuristic and
        confidently answer "False" for a lamp it cannot even reach.
        """
        return None

    def get_subdevices(self):
        return []

    def get_channels(self):
        return self._channels


def carry_over_hub_subdevices(previous, fresh):
    """Sensors of a hub that is still there but did not list them this time.

    A discovery replaces the device list as a whole, and a hub that was slow
    or unreachable at that moment contributes no subdevices at all. The
    sensors were then gone for the rest of the session - together with their
    favourites, which turned into "(not available)" - because a rediscovery
    only ever runs when NO Meross device is left.

    Carried over are only sensors whose hub IS in the fresh list. A device
    that really left the account brings no hub of its own along, and neither
    does a sign-in with different credentials, so nothing is resurrected that
    should be gone. Across an NVDA restart the list is built from the cloud
    again, so a sensor that was genuinely removed disappears then.

    Returns the carried-over wrappers, marked offline.
    """
    fresh_ids = {d.unique_id for d in fresh}
    hub_uuids = {d.uuid for d in fresh if getattr(d, 'is_hub', False)}
    carried = []
    for device in previous:
        if not getattr(device, '_subdevice_id', None):
            continue        # not a hub sensor
        if device.uuid not in hub_uuids:
            continue        # its hub is gone too - then it really is gone
        if device.unique_id in fresh_ids:
            continue
        device.is_offline = True
        carried.append(device)
    return carried
