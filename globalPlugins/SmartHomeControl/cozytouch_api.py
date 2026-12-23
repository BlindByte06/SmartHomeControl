# -*- coding: utf-8 -*-
"""
Smart Home Control - Cozytouch/Atlantic cloud API.

Reverse-engineered protocol (source: gduteil/cozytouch, verified via spike):
  - Login:   POST /users/token  (form, Basic <CLIENT_ID>)            -> access_token
  - Devices: GET  /magellan/cozytouch/setupviewv2                    -> devices[]
  - Status:  GET  /magellan/capabilities/?deviceId=<id>             -> [{capabilityId,value}]
  - Control: POST /magellan/executions/writecapability               -> executionId (201)
             GET  /magellan/executions/<id>  (poll until state==3)

Deliberately follows the same structure as vesync_api.py: synchronous via
``requests``, _post helper with network retry, reauth callback on expired
token, get_credentials/set_credentials and update_device_status with a
report dict.

"""

import threading
import time
from logHandler import log

import requests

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

from .cozytouch_devices import CozytouchWaterHeater
from .errors import CredentialsRejected
from .http_session import SafeSession

API_BASE = "https://apis.groupe-atlantic.com"
# Public Basic-Auth value hard-coded in the Cozytouch client (base64 of
# client_id:secret) – from gduteil/cozytouch/const.py.
CLIENT_ID = "Q3RfMUpWeVRtSUxYOEllZkE3YVVOQmpGblpVYToyRWNORHpfZHkzNDJVSnFvMlo3cFNKTnZVdjBh"

API_TIMEOUT = 15
EXECUTION_POLL_TIMEOUT = 15  # max. seconds to wait for execution completion
# When the execution does not end in "done", the value itself is read back:
# first after VERIFY_FIRST_PAUSE seconds, then every VERIFY_PAUSE seconds for
# up to VERIFY_TIMEOUT seconds.
VERIFY_FIRST_PAUSE = 1.5
VERIFY_PAUSE = 3
VERIFY_TIMEOUT = 15
# Polls in a row that may go unanswered before a water heater is shown
# offline. One empty answer is the cloud, not the appliance: on 8 December
# 2026 five polls failed within twenty minutes - two read timeouts, three
# answers without a capability list - and each of the three turned the
# device "offline" for the poll interval, with nothing in the log to say why.
OFFLINE_AFTER_MISSES = 3


class CozytouchAPI:
    """Atlantic Cozytouch cloud API handler."""

    def __init__(self):
        # SafeSession: a redirect to another host does not carry the
        # credentials along (see http_session).
        self._session = SafeSession()
        self._token = ""
        self._setup_id = None
        # Setup fields needed for the away-mode PUT (see set_away_mode).
        # Filled from the setupviewv2 response in get_devices().
        self._setup = {}
        self._reauth_callback = None
        self._reauth_lock = threading.Lock()
        # Some accounts/gateways reject writecapability on the away
        # capabilities (152/222) with HTTP 403 - the cloud maintains them
        # itself based on the setup-level absence object. Remember that so
        # we do not retrigger a pointless reauth+retry on every toggle.
        self._away_cap_write_forbidden = False
        # Network error state (for throttled logs, as with VeSync)
        self._network_error_logged = False

    # ---------------- Credentials / Reauth ----------------
    def is_authenticated(self):
        return bool(self._token)

    def set_credentials(self, token):
        self._token = token or ""

    def get_credentials(self):
        return {"token": self._token}

    def set_reauth_callback(self, callback):
        """The callback receives the API instance, should return True on success
        and update self._token internally (e.g. via calling login() again).
        """
        self._reauth_callback = callback

    # ---------------- HTTP helpers ----------------
    def _is_network_error(self, exc):
        return isinstance(exc, (requests.ConnectionError, requests.Timeout))

    def _headers(self, json_body=True):
        h = {"Authorization": f"Bearer {self._token}"}
        if json_body:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method, path, headers=None, json_body=None, data=None,
                 timeout=API_TIMEOUT, _is_retry=False, reauth=True):
        """Authenticated request with one network retry and token reauth.

        Returns (status_code, parsed_or_text). 401/403 triggers the reauth
        callback – once – and then retries with a fresh token.

        ``reauth=False`` for a request whose 403 is an expected answer and
        says nothing about the token - the away capabilities on some
        accounts. Each of those used to cost a full password sign-in.

        A request that changes something is not sent again after a read
        timeout: it went out, only the answer did not come back, and the
        cloud may well have carried it out. The caller decides what that
        means (see _set_capability_ex). A connection that never came about
        is retried for every method.
        """
        url = API_BASE + path
        if headers is None:
            headers = self._headers()
        try:
            resp = self._session.request(
                method, url, headers=headers, json=json_body, data=data,
                timeout=timeout,
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            if _is_retry or (method != "GET"
                             and isinstance(e, requests.ReadTimeout)):
                raise
            log.debug(f"Cozytouch: network error ({type(e).__name__}), one retry in 1 s")
            time.sleep(1)
            resp = self._session.request(
                method, url, headers=headers, json=json_body, data=data,
                timeout=timeout,
            )

        # Token expired -> reauth once, then retry
        if (resp.status_code in (401, 403) and not _is_retry and reauth
                and self._reauth_callback):
            if self._reauth_lock.acquire(blocking=False):
                try:
                    log.info(f"Cozytouch: token expired (HTTP {resp.status_code}), re-auth...")
                    try:
                        ok = bool(self._reauth_callback(self))
                    except Exception as e:
                        log.warning(f"Cozytouch re-auth failed: {e}")
                        ok = False
                finally:
                    self._reauth_lock.release()
                if not ok:
                    return resp.status_code, None
            else:
                # Another thread is currently doing a reauth - wait for it
                with self._reauth_lock:
                    pass
            # Retry with a fresh token (rebuild headers)
            return self._request(method, path, headers=self._headers(json_body=(json_body is not None)),
                                 json_body=json_body, data=data, timeout=timeout, _is_retry=True)

        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, resp.text

    # ---------------- Login ----------------
    def login(self, email, password):
        """Logs in and stores the bearer token.

        The password is not stored in self – it is only used for this
        request (the caller keeps it encrypted, see the plugin).
        """
        if not email or not password:
            # Translators: Validation error when email or password is missing.
            raise ValueError(_("Email and password required"))
        url = API_BASE + "/users/token"
        try:
            resp = self._session.post(
                url,
                data={
                    "grant_type": "password",
                    "scope": "openid",
                    "username": "GA-PRIVATEPERSON/" + email,
                    "password": password,
                },
                headers={
                    "Authorization": "Basic " + CLIENT_ID,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=API_TIMEOUT,
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            # Translators: Error message on a Cozytouch connection problem.
            # {error} = technical error type.
            raise ConnectionError(_("Cozytouch connection error: {error}").format(
                error=type(e).__name__))

        try:
            token = resp.json()
        except ValueError:
            # Translators: Error message of the Cozytouch sign-in, shown to the
            # user.
            raise RuntimeError(_("Cozytouch: invalid response during login"))

        if not isinstance(token, dict) or "access_token" not in token:
            err = token.get("error") if isinstance(token, dict) else None
            if err == "invalid_grant":
                raise CredentialsRejected(
                    # Translators: Error message of the Cozytouch sign-in: the
                    # credentials were refused.
                    _("Cozytouch: incorrect email or password"))
            # Translators: Error message of the Cozytouch sign-in with the HTTP
            # status code.
            raise RuntimeError(_("Cozytouch: login failed (HTTP {code})").format(
                code=resp.status_code))

        self._token = token["access_token"]
        log.info("Cozytouch: login successful")
        return True

    # ---------------- Devices ----------------
    def get_devices(self):
        """Reads the device list (setupviewv2) and returns wrapper objects."""
        status, data = self._request("GET", "/magellan/cozytouch/setupviewv2")
        if status == 200 and isinstance(data, list) and not data:
            log.info("Cozytouch: the account has no setup")
            return []
        if status != 200 or not isinstance(data, list):
            # Raised, not answered with an empty list: the login counted a
            # server fault as "0 devices" and was never tried again, and
            # the scheduler does not poll a platform without devices - the
            # heat pump was gone until the settings were saved again.
            log.warning(f"Cozytouch: unexpected device list (HTTP {status})")
            if status is None or status >= 500:
                # Translators: Error when the Cozytouch cloud does not hand
                # out the device list. {code} = HTTP status.
                raise ConnectionError(_("Cozytouch: the device list could not "
                                        "be read (HTTP {code})").format(
                    code=status))
            # Translators: Error when the Cozytouch cloud does not hand out
            # the device list. {code} = HTTP status.
            raise RuntimeError(_("Cozytouch: the device list could not be "
                                 "read (HTTP {code})").format(code=status))
        setup = data[0]
        self._setup_id = setup.get("id")
        # Keep the setup fields required by the away-mode PUT
        # (/magellan/v2/setups/<id>). Mirrors gduteil/cozytouch hub.py.
        self._setup = {
            key: setup[key]
            for key in (
                "address", "area", "currency", "mainDHWEnergy",
                "mainHeatingEnergy", "name", "numberOfPersons",
                "numberOfRooms", "setupBuildingDate", "type",
            )
            if key in setup
        }
        devices = []
        for raw in setup.get("devices", []):
            wrapper = self._wrap_device(raw)
            if wrapper is not None:
                devices.append(wrapper)
        log.info(f"Cozytouch: {len(devices)} device(s) found")
        return devices

    def _wrap_device(self, raw):
        """Creates the matching device wrapper.

        Currently every device is treated as a hot water heat pump (the only
        known hardware: Austria Email Revolution Evo 3). When extending later, branch on
        modelId/productId here.
        """
        try:
            return CozytouchWaterHeater(raw, self)
        except Exception as e:
            log.warning(f"Cozytouch: could not read a device: {e}")
            return None

    def _fetch_capabilities(self, device_id):
        status, data = self._request(
            "GET", "/magellan/capabilities/?deviceId=" + str(device_id)
        )
        if isinstance(data, list):
            return data
        # Not a list is still an answer, and it says whether the token, the
        # cloud or the appliance failed. Only its shape goes to the log: the
        # status, the keys of an object, the start of a text page.
        log.info(f"Cozytouch: no capability list (HTTP {status}, "
                 f"{self._describe_reply(data)})")
        return None

    @staticmethod
    def _describe_reply(data):
        if data is None:
            return "no body"
        if isinstance(data, dict):
            return "object with " + (", ".join(sorted(map(str, data))[:6]) or "no keys")
        if isinstance(data, str):
            text = " ".join(data.split())[:80]
            return f"text {text!r}" if text else "empty text"
        return type(data).__name__

    @staticmethod
    def _note_missed_poll(dev):
        """Counts a poll without an answer; offline only after several."""
        misses = getattr(dev, "_missed_polls", 0) + 1
        dev._missed_polls = misses
        if misses >= OFFLINE_AFTER_MISSES and not dev.is_offline:
            log.info(f"Cozytouch: {misses} polls in a row unanswered, "
                     f"showing {dev.name} offline")
            dev.is_offline = True

    def update_device_status(self, devices):
        """Updates the capabilities of all given Cozytouch devices.

        Returns a report dict {devices_ok, devices_total} (like VeSync) which
        the background refresh evaluates for the platform status announcement.
        """
        ok_count = 0
        total = 0
        answered = []
        missing = []
        for dev in devices:
            if not getattr(dev, "is_cozytouch", False):
                continue
            total += 1
            who = (getattr(dev, "unique_id", None) or dev.uuid,
                   getattr(dev, "name", None))
            try:
                caps = self._fetch_capabilities(dev.device_id)
                if caps is not None:
                    dev.apply_capabilities(caps)
                    dev.is_offline = False
                    dev._missed_polls = 0
                    ok_count += 1
                    answered.append(who)
                else:
                    self._note_missed_poll(dev)
                    missing.append(who)
            except Exception as e:
                self._note_missed_poll(dev)
                missing.append(who)
                log.debug(f"Cozytouch: status update for {dev.name} failed: {e}")
        # Which ones, not just how many.
        return {"devices_ok": ok_count, "devices_total": total,
                "answered": answered, "missing": missing}

    # ---------------- Control ----------------
    @staticmethod
    def _extract_execution_id(resp):
        """Reads the executionId from the writecapability response.

        Depending on endpoint/firmware, the API returns the ID either as a
        bare value (int/str) or embedded in an object ({"execId": ...} or
        similar). Both forms are supported so the subsequent status polling
        builds the correct URL and valid executions are not incorrectly
        counted as failures.
        """
        if isinstance(resp, bool):
            return None
        if isinstance(resp, (int, str)):
            return resp
        if isinstance(resp, dict):
            for key in ("execId", "executionId", "id"):
                val = resp.get(key)
                if val is not None:
                    return val
        return None

    def set_capability(self, device_id, capability_id, value):
        """Writes a capability and waits for the appliance to take it.

        Returns True when the value is confirmed, False when the cloud
        refused the write, and None when the cloud accepted it but the
        appliance has not shown the value yet - see _set_capability_ex.
        """
        ok, _status = self._set_capability_ex(device_id, capability_id, value)
        return ok

    def _set_capability_ex(self, device_id, capability_id, value, quiet=False,
                           verify_timeout=VERIFY_TIMEOUT):
        """Like set_capability, but returns (ok, http_status).

        ``ok`` is True (confirmed), False (refused) or None (accepted, not
        shown yet). ``quiet`` downgrades the failure log to DEBUG - used for
        the best-effort away-mode capability writes, where an HTTP 403 is
        expected on some accounts and must not alarm the user; they also
        pass a short ``verify_timeout``, since nothing waits for them. Such
        a 403 does not mean an expired token either, so it does not sign in
        again.
        """
        try:
            status, exec_resp = self._request(
                "POST", "/magellan/executions/writecapability",
                json_body={
                    "capabilityId": int(capability_id),
                    "deviceId": int(device_id),
                    "value": str(value),
                },
                reauth=not quiet,
            )
        except requests.ReadTimeout:
            # Sent, but no answer: the cloud may have taken it. Not a
            # refusal - the read-back below decides.
            log.debug("Cozytouch: writecapability sent, no answer in time - "
                      "checking the value instead")
            status, exec_resp = None, None
        if status is not None and status != 201:
            _log = log.debug if quiet else log.warning
            _log(f"Cozytouch: writecapability failed (HTTP {status})")
            return False, status
        exec_id = self._extract_execution_id(exec_resp) if status else None
        if status and exec_id is None:
            log.warning(
                f"Cozytouch: writecapability without a usable executionId "
                f"(HTTP {status}, response type {type(exec_resp).__name__})")

        # Poll for completion (state: 1=waiting, 2=running, 3=done).
        #
        # IMPORTANT: the execution result reported by the Atlantic cloud is
        # NOT reliable. Observed on real hardware: switching to schedule mode
        # reports state 4 ("failed") although the device accepts the command.
        # The reference implementation (gduteil/cozytouch) also treats
        # anything but 3 as an error - but only logs it silently.
        # A wrong False would hurt twice here: an error tone despite a
        # successful change AND the change would not be registered as a local
        # action, so the next poll would report it as an external one.
        # Therefore every unclear result (state 4, unknown states, timeout,
        # a network that dropped while following the execution) is checked
        # against the ACTUAL capability value on the device - the only
        # reliable truth.
        state = None
        if exec_id is not None:
            deadline = time.time() + EXECUTION_POLL_TIMEOUT
            try:
                while time.time() < deadline:
                    st, exec_data = self._request(
                        "GET", "/magellan/executions/" + str(exec_id)
                    )
                    state = (exec_data.get("state")
                             if isinstance(exec_data, dict) else None)
                    if state == 3:
                        return True, status
                    if state is not None and state not in (1, 2):
                        # Cloud reports a failure (e.g. state 4) - verify it.
                        break
                    time.sleep(1)
            except (requests.ConnectionError, requests.Timeout) as e:
                # The write itself was accepted (HTTP 201); only following it
                # failed. That used to end as "Cozytouch error" for a change
                # that had gone through.
                log.debug(f"Cozytouch: execution {exec_id} could not be "
                          f"followed ({type(e).__name__}) - checking the "
                          f"value instead")

        verified = self._wait_for_value(device_id, capability_id, value,
                                        verify_timeout)
        if verified:
            log.debug(
                f"Cozytouch: execution {exec_id} (state {state}) - value was applied "
                f"anyway, counted as success")
            return True, status
        # Accepted, but not shown (yet). The appliance can take longer than
        # any wait here: a boost reported as failed was running a little
        # later. Neither success nor failure - the caller watches for it.
        log.info(
            f"Cozytouch: capability {capability_id}={value!r} accepted "
            f"(execution {exec_id}, state {state}) but not shown yet")
        return None, status

    def _wait_for_value(self, device_id, capability_id, value, timeout):
        """Reads the value back until it shows or ``timeout`` has passed.

        One look 1.5 seconds after the execution used to decide everything,
        and an appliance that took a little longer was reported as having
        refused. Returns True as soon as the value shows, False when it
        could be read and still differed at the end, None when it could
        not be read at all.
        """
        deadline = time.time() + max(0, timeout)
        result = None
        pause = VERIFY_FIRST_PAUSE
        while True:
            time.sleep(pause)
            pause = VERIFY_PAUSE
            verified = self._verify_capability_value(
                device_id, capability_id, value)
            if verified:
                return True
            if verified is False:
                result = False
            if time.time() + pause > deadline:
                return result

    def _verify_capability_value(self, device_id, capability_id, expected_value):
        """Checks whether a capability really carries the expected value.

        Returns:
            True  - value was applied
            False - value differs (command really not applied)
            None  - no check possible (capabilities not readable)
        """
        try:
            caps = self._fetch_capabilities(device_id)
        except Exception as e:
            log.debug(f"Cozytouch: verification not possible: {e}")
            return None
        if not caps:
            return None
        for cap in caps:
            if cap.get("capabilityId") == int(capability_id):
                actual = str(cap.get("value", "")).strip()
                expected = str(expected_value).strip()
                if actual == expected:
                    return True
                # Numeric comparison as a fallback ("4" vs. "4.0000...")
                try:
                    return abs(float(actual) - float(expected)) < 0.01
                except (TypeError, ValueError):
                    return False
        return None

    def set_away_mode(self, device_id, on, start_ts=None, end_ts=None,
                      ts_capability_id=None, mode_capability_id=None):
        """Enables/disables away mode the way the Cozytouch backend expects it.

        A bare write of the away switch capability (152) is NOT enough - the
        backend ties away mode to the setup-level absence date range. The
        reference implementation (gduteil/cozytouch hub.set_away_mode_timestamps)
        performs three coordinated steps, replicated here:

          1. PUT /magellan/v2/setups/<setupId> with the stored setup fields and
             ``absence`` = {startDate, endDate} (enable) or {} (disable).
          2. writecapability <ts_capability_id> (152 -> 222) = "[start,end]"
             or "[0,0]".
          3. writecapability <mode_capability_id> (152) = "1" or "0".

        After enabling, the device may report the switch as "2" (= pending
        until startDate is reached); callers must treat any value != "0" as on.

        The setup PUT is the authoritative action: real-device testing showed
        that steps 2 and 3 can be rejected with HTTP 403 (the cloud maintains
        those capabilities itself), while the away mode still activates
        correctly through the PUT alone. The reference implementation never
        checks its capability writes, which hides the same rejection there.
        The capability writes are therefore best effort; after a 403 they are
        skipped on subsequent calls.

        Returns True when the setup PUT succeeded.
        """
        from .cozytouch_devices import CAP_AWAY, CAP_AWAY_TS
        if ts_capability_id is None:
            ts_capability_id = CAP_AWAY_TS
        if mode_capability_id is None:
            mode_capability_id = CAP_AWAY

        if self._setup_id is None:
            log.warning("Cozytouch: set_away_mode without a setup ID (get_devices never ran?)")
            return False

        # 1. Setup-level absence range
        json_data = dict(self._setup)
        json_data["absence"] = (
            {"startDate": int(start_ts), "endDate": int(end_ts)}
            if on and start_ts and end_ts else {}
        )
        status, _resp = self._request(
            "PUT", "/magellan/v2/setups/" + str(self._setup_id),
            json_body=json_data,
        )
        if status not in (200, 204):
            log.warning(f"Cozytouch: absence PUT failed (HTTP {status})")
            return False

        # 2. + 3. Capability writes - best effort only (see docstring).
        if not self._away_cap_write_forbidden:
            if on and start_ts and end_ts:
                ts_value = "[" + str(int(start_ts)) + "," + str(int(end_ts)) + "]"
            else:
                ts_value = "[0,0]"
            ok_ts, st_ts = self._set_capability_ex(
                device_id, ts_capability_id, ts_value, quiet=True,
                verify_timeout=0)
            # A 403 on the first write answers for the second one as well.
            if st_ts == 403:
                ok_mode, st_mode = False, 403
            else:
                ok_mode, st_mode = self._set_capability_ex(
                    device_id, mode_capability_id, "1" if on else "0",
                    quiet=True, verify_timeout=0)
            if 403 in (st_ts, st_mode):
                log.info(
                    "Cozytouch: writecapability for absence not allowed (HTTP 403) - "
                    "the cloud maintains the values itself; further write "
                    "attempts are skipped.")
                self._away_cap_write_forbidden = True
            elif not (ok_ts and ok_mode):
                log.debug("Cozytouch: absence capability write unconfirmed (not critical)")

        return True

    def logout(self):
        self._token = ""
        try:
            self._session.close()
        except Exception as e:
            log.debug(f"Ignored error in logout: {e}")
