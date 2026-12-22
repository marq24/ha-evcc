import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from json import JSONDecodeError
from numbers import Number
from typing import Callable, Final

import aiohttp
from aiohttp import ClientResponseError, ClientConnectionError, ClientError, ClientTimeout
from dateutil import parser
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from custom_components.evcc_intg.pyevcc_ha.const import (
    MAX_WS_NEW_DATA_NOTIFICATION_DELAY,
    TRANSLATIONS,
    JSONKEY_LOADPOINTS,
    JSONKEY_VEHICLES,
    JSONKEY_HISTORY_UPDATED,
    ADDITIONAL_ENDPOINTS_DATA_TARIFF,
    ADDITIONAL_ENDPOINTS_DATA_SESSIONS,
    SESSIONS_KEY_RAW,
    SESSIONS_KEY_TOTAL,
    SESSIONS_KEY_VEHICLES,
    SESSIONS_KEY_LOADPOINTS,
    ADDITIONAL_ENDPOINTS_DATA_EVCCCONF,
    EVCCCONF_KEY_CONFIG,
    EVCCCONF_KEY_DATA,
    EVCCCONF_OBJECT_HIERARCHY,
    EVCCCONF_DEVICES,
    EVCCCONF_DEVICE_TYPES,
    EVCCCONF_SITE,
    EVCCCONF_LOADPOINTS,
    EP_TYPE,
)
from custom_components.evcc_intg.pyevcc_ha.keys import Tag, IS_TRIGGER

_LOGGER: logging.Logger = logging.getLogger(__package__)

static_5sec_timeout: Final = ClientTimeout(total=5)
static_30sec_timeout: Final = ClientTimeout(total=30)
RAW_CLIENT_RESPONSE_KEY = "aiohttp.ClientResponse"
ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW = f"{ADDITIONAL_ENDPOINTS_DATA_SESSIONS}@@@{SESSIONS_KEY_RAW}"

from typing import Any

def safe_path(value: object) -> str:
    value = str(value)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ValueError(f"Invalid URL path segment: {value!r}")
    return value

def safe_rfc_date(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("RFC date must be a string")
    if not re.fullmatch(r"[0-9T:+.Z-]+", value):
        raise ValueError(f"Invalid RFC date: {value!r}")
    try:
        dt = parser.isoparse(value)
    except ValueError as exc:
        raise ValueError(f"Invalid RFC date: {value!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("RFC date must include a timezone")
    return value

def dump_object(obj: Any, max_depth: int = 3, _seen: set = None) -> Any:
    """
    Recursively dumps attributes, properties, and nested structures into a dict.

    :param obj: The object to inspect.
    :param max_depth: Maximum recursion depth to prevent giant outputs/hangs.
    :param _seen: Set of visited object IDs to avoid circular loops.
    """
    if _seen is None:
        _seen = set()

    # Handle primitives, None, functions, and modules directly
    if obj is None or isinstance(obj, (int, float, str, bool, bytes)):
        return obj

    # Handle circular references or maximum depth
    obj_id = id(obj)
    if obj_id in _seen or max_depth < 0:
        return f"<... {type(obj).__name__} at {hex(obj_id)} ...>"
    _seen.add(obj_id)

    # Handle standard collections
    if isinstance(obj, dict):
        return {str(k): dump_object(v, max_depth - 1, _seen) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [dump_object(item, max_depth - 1, _seen) for item in obj]

    # Inspect custom objects: extract non-callable attributes & @properties
    result = {"__type__": type(obj).__name__}

    for attr in dir(obj):
        # Skip dunder/special attributes and standard private methods
        if attr.startswith("__"):
            continue

        try:
            val = getattr(obj, attr)
            # Skip functions and methods
            if callable(val):
                continue
            result[attr] = dump_object(val, max_depth - 1, _seen)
        except Exception as e:
            # Handle dynamic properties that raise exceptions on access
            result[attr] = f"<Error evaluating attribute: {e}>"

    return result


async def _do_request(method: Callable, return_raw_client_response:bool=False) -> dict:
    try:
        async with method as res:
            try:
                if 199 < res.status < 300:
                    try:
                        if "application/json" in res.content_type.lower():
                            try:
                                data = await res.json()
                                try:
                                    if str(res.request_info.method) != "GET":
                                        _LOGGER.debug(f"_do_request(): status: {res.status} | {res.request_info.method} | {res.request_info.url} | {type(data).__name__} | {data}")
                                except:
                                    pass # we will ignore errors during debug logging...

                                if data is None:
                                    if return_raw_client_response:
                                        return {RAW_CLIENT_RESPONSE_KEY: res}
                                    else:
                                        return {}

                                elif isinstance(data, dict):
                                    # check if the data is a dict with a single key "result" - this 'result' container
                                    # will be removed in the future [https://github.com/evcc-io/evcc/pull/22299]
                                    if "result" in data and len(data) == 1:
                                        data = data["result"]
                                    return data

                                elif isinstance(data, list):
                                    return data

                                elif len(str(data).strip()) == 0:
                                    if return_raw_client_response:
                                        return {RAW_CLIENT_RESPONSE_KEY: res}
                                    else:
                                        return {}

                                else:
                                    # it's a single plain value (number, string, bool)
                                    #_LOGGER.debug(f"_do_request(): {res.request_info.method} | {res.request_info.url} | {type(data).__name__} | {data}")
                                    return data

                            except JSONDecodeError as json_exc:
                                _LOGGER.warning(f"APP-API: JSONDecodeError while 'await res.json(): {json_exc} [caused by {res.request_info.method} {res.request_info.url}]")
                        else:
                            # if this is no JSON response, we just return the raw response...
                            if return_raw_client_response:
                                return {RAW_CLIENT_RESPONSE_KEY: res}
                            else:
                                return {}

                    except ClientResponseError as io_exc:
                        _LOGGER.warning(f"APP-API: ClientResponseError while 'await res.json(): {io_exc} [caused by {res.request_info.method} {res.request_info.url}]")

                elif int(res.headers["Content-Length"]) > 0:
                    try:
                        content = await res.text()
                        _LOGGER.warning(f"_do_request() - 'res.status == {res.status} content: {content} [caused by {res.request_info.method} {res.request_info.url}]")

                    except ClientResponseError as io_exc:
                        _LOGGER.warning(f"_do_request() ClientResponseError while 'res.status == {res.status} res.json(): {io_exc} [caused by {res.request_info.method} {res.request_info.url}]")

                else:
                    _LOGGER.warning(f"_do_request() failed with http-status {res.status} [caused by {res.request_info.method} {res.request_info.url}]")

            except ClientError as io_exc:
                _LOGGER.warning(f"_do_request() failed cause: {io_exc} [caused by {res.request_info.method} {res.request_info.url}]")
            except Exception as ex:
                _LOGGER.warning(f"_do_request() failed cause: {type(ex).__name__} - {ex} [caused by {res.request_info.method} {res.request_info.url}]")
            return {}

    except ClientError as exception:
        _LOGGER.info(f"_do_request() cause of ClientConnectorError: {exception}")
    except asyncio.TimeoutError as timeout_err:
        _LOGGER.info(f"_do_request() Timeout!!!: {type(timeout_err).__name__} - {timeout_err}", stack_info=True)
    except Exception as other:
        _LOGGER.warning(f"_do_request() unexpected: {type(other).__name__} - {other}", stack_info=True)

    return None

@staticmethod
def calculate_session_sums(sessions_resp, json_resp: dict):
    vehicle_sums = {}
    loadpoint_sums = {}

    for a_session_entry in sessions_resp:
        try:
            a_vehicle = a_session_entry.get("vehicle", "")
            a_loadpoint = a_session_entry.get("loadpoint", "")
            no_veh_data_avail = a_vehicle is None or len(a_vehicle) == 0
            no_lp_data_avail = a_loadpoint is None or len(a_loadpoint) == 0
            if no_veh_data_avail and no_lp_data_avail:
                _LOGGER.info(f"calculate_session_sums(): missing ANY-keyinfo in session entry: {a_session_entry}")
            elif no_veh_data_avail:
                _LOGGER.debug(f"calculate_session_sums(): missing 'vehicle' info in session entry: {a_session_entry}")
            elif no_lp_data_avail:
                _LOGGER.debug(f"calculate_session_sums(): missing 'loadpoint' info in session entry: {a_session_entry}")

            charge_duration_in_nano_seconds = a_session_entry.get("chargeDuration", 0)
            if (charge_duration_in_nano_seconds is None or
                    not isinstance(charge_duration_in_nano_seconds, Number) or
                    charge_duration_in_nano_seconds < 0):
                charge_duration = _get_charge_duration_from_create_finish(a_session_entry)
                if charge_duration is None:
                    charge_duration = 0
            else:
                # we need to convert nanoseconds to seconds!
                charge_duration = charge_duration_in_nano_seconds / 1000000000

            charged_energy = a_session_entry.get("chargedEnergy", 0)
            if charged_energy is None:
                charged_energy = 0
            elif not isinstance(charged_energy, Number):
                # de-noisify logs since None is a valid value for 'charged_energy' and we don't want to spam the logs with this
                charged_energy = 0
                _LOGGER.info(f"calculate_session_sums(): invalid 'charged_energy' in session entry: {a_session_entry}")

            cost = a_session_entry.get("price", 0)
            if cost is None:
                cost = 0
            elif not isinstance(cost, Number):
                # de-noisify logs since None is a valid value for 'cost' and we don't want to spam the logs with this
                cost = 0
                _LOGGER.info(f"calculate_session_sums(): invalid 'costs' in session entry: {a_session_entry}")

            _add_to_sums(vehicle_sums, a_vehicle, charge_duration, charged_energy, cost)
            _add_to_sums(loadpoint_sums, a_loadpoint, charge_duration, charged_energy, cost)

        except BaseException as exception:
            _LOGGER.info(f"calculate_session_sums(): {a_session_entry} caused: {type(exception).__name__} details: {exception}")

    json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][SESSIONS_KEY_VEHICLES] = vehicle_sums
    json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][SESSIONS_KEY_LOADPOINTS] = loadpoint_sums

@staticmethod
def _get_charge_duration_from_create_finish(a_session_entry: dict):
    created = a_session_entry.get("created", None)
    finished = a_session_entry.get("finished", None)
    if created is not None and finished is not None:
        try:
            start_date = parser.isoparse(created)
            end_date = parser.isoparse(finished)
            if end_date > start_date:
                delta = end_date - start_date
                return delta.total_seconds()
            else:
                _LOGGER.info(f"calculate_session_sums(): {a_session_entry['id']} invalid date range: {a_session_entry}")

        except BaseException as exception:
            _LOGGER.info(f"calculate_session_sums(): invalid 'created' or 'finished' in session entry: {a_session_entry} caused: {type(exception).__name__} details: {exception}")

    return None

@staticmethod
def _add_to_sums(a_sums_dict: dict, key: str, val_charge_duration, val_charged_energy, val_cost):
    if key is not None and len(key) > 0:
        if key not in a_sums_dict:
            a_sums_dict[key] = {"chargeDuration": 0, "chargedEnergy": 0, "cost": 0}

        a_sums_dict[key]["chargeDuration"] += val_charge_duration
        a_sums_dict[key]["chargedEnergy"] += val_charged_energy
        a_sums_dict[key]["cost"] += val_cost

class EvccApiBridge:
    def __init__(self, host: str, web_session, coordinator: DataUpdateCoordinator = None, lang: str = "en",
                 opt_password: str = None, ext_vehicle_data: bool = False, ext_meter_data: bool = False) -> None:
        # make sure we are compliant with old configurations (that does not include the schema in the host variable)
        if not host.startswith(("http://", "https://")):
            host = f"http://{host}"

        # getting the correct web socket URL...
        if host.startswith("https://"):
            self.web_socket_url = f"wss://{host[8:]}/ws"
        else:
            self.web_socket_url = f"ws://{host[7:]}/ws"

        self.ws_connected = False
        self._ws_LAST_UPDATE = -1
        self._ws_LAST_NEW_DATA_NOTIFY = -1
        self.coordinator = coordinator
        self._debounced_update_task = None
        self._ws_ADDITIONAL_DATA_UPDATE_TASK_CHECK_MINUTE = -1
        self._debounced_additional_data_update_task = None

        # some of the write operations require an active evcc sponsorship. This will be set
        # to 'True' if the user has an active evcc sponsorship is detected in the
        # coordinator.read_evcc_config_on_startup() method
        self._is_evcc_sponsorship_active = False

        self.host = host
        self._admin_password = opt_password
        self._admin_cookie_expire_datetime = None
        self._request_ext_vehicle_data = ext_vehicle_data
        self._request_ext_meter_data = ext_meter_data

        self.web_session = web_session
        self.lang_map = None
        if lang in TRANSLATIONS:
            self.lang_map = TRANSLATIONS[lang]
        else:
            self.lang_map = TRANSLATIONS["en"]

        self._TARIFF_LAST_UPDATE_QUARTER_HOUR = -1
        self._SESSIONS_LAST_UPDATE_HOUR = -1
        self._CONFIG_VEHICLE_LAST_UPDATE = -1
        self._CONFIG_METER_LAST_UPDATE = -1
        if self.coordinator is not None and hasattr(self.coordinator, '_request_ext_vehicle_data_interval'):
            self._CONFIG_VEHICLE_UPDATE_INTERVAL_IN_SECONDS = self.coordinator._request_ext_vehicle_data_interval
        else:
            self._CONFIG_VEHICLE_UPDATE_INTERVAL_IN_SECONDS = 60 * 60

        if self.coordinator is not None and hasattr(self.coordinator, '_request_ext_meter_data_interval'):
            self._CONFIG_METER_UPDATE_INTERVAL_IN_SECONDS = self.coordinator._request_ext_meter_data_interval
        else:
            self._CONFIG_METER_UPDATE_INTERVAL_IN_SECONDS = 60 * 60

        self._data = {}

        # answers of the evcc card 'energy_history' command, kept until evcc has written its next
        # 15min slot (see evcc_card_read_energy_history())
        self._ENERGY_HISTORY_CACHE_SLOT = None
        self._energy_history_cache = {}

        # by default, we do not request the tariff endpoints
        self.request_tariff_endpoints = False
        self.request_tariff_keys = []

    @staticmethod
    def read_version(data):
        if Tag.VERSION.json_key in data:
            version_info_raw = data[Tag.VERSION.json_key]
            # we need to check for possible NightlyBuild tags in the Version key
            if " (" in version_info_raw:
                version_info = version_info_raw.split(" (")[0].strip()
            elif "-" in version_info_raw:
                version_info = version_info_raw[:version_info_raw.index('-')]
            else:
                version_info = version_info_raw
            return version_info, version_info_raw,

        return None, None

    async def is_evcc_available(self):
        _LOGGER.debug(f"is_evcc_available(): '{self.host}' CHECKING...")
        data = None
        req = f"{self.host}/api/state"
        try:
            async with self.web_session.get(url=req, ssl=False) as res:
                res.raise_for_status()
                if res.status in [200, 201, 202, 204, 205]:
                    data = await res.json()
                    if data is None or len(data) == 0:
                        _LOGGER.info(f"HA host @ {self.host} is NOT available - data is None or len = 0 - {data}")
                        raise BaseException("NO DATA")
                    else:
                        if "fatal" in data:
                            fatal_list = data.get("fatal", "")
                            if fatal_list is not None and len(str(fatal_list).strip()) > 0:
                                _LOGGER.info(f"HA host @ {self.host} has data, but `fatal` contains data - '{data.get("fatal")}'")
                                raise BaseException("FATAL STARTUP ERROR")

                        if "setupRequired" in data:
                            if data.get("setupRequired", False):
                                _LOGGER.info(f"HA host @ {self.host} has data, but `setupRequired` is TRUE - '{data.get("setupRequired")}'")
                                raise BaseException("SETUP REQUIRED")

                        if "apiReady" in data:
                            if not data.get("apiReady", True):
                                _LOGGER.info(f"HA host @ {self.host} has data, but `apiReady` is FALSE - '{data.get("apiReady")}'")
                                raise BaseException("API NOT READY")

                        if "startupCompleted" in data:
                            if not data.get("startupCompleted", True):
                                _LOGGER.info(f"HA host @ {self.host} has data, but `startupComplete` is FALSE - '{data.get("startupCompleted")}'")
                                raise BaseException("NOT READY YET")

        except BaseException as exc:
            _LOGGER.debug(f"is_evcc_available(): check caused: {type(exc).__name__} - {exc} - Integration is not ready to be started.")
            raise exc

        _LOGGER.debug(f"is_evcc_available(): '{self.host}' is AVAILABLE - evcc startupStatus: {data.get("startupCompleted") if data is not None else "???"}")

    def enable_tariff_endpoints(self, keys: list):
        self._TARIFF_LAST_UPDATE_QUARTER_HOUR = -1
        self.request_tariff_endpoints = True
        self.request_tariff_keys = keys
        _LOGGER.debug(f"enabled tariff endpoints with keys: {keys}")

    def available_fields(self) -> int:
        return len(self._data)

    def clear_data(self, clear_evcc_data: bool = True):
        self._TARIFF_LAST_UPDATE_QUARTER_HOUR = -1
        self._SESSIONS_LAST_UPDATE_HOUR = -1
        self._CONFIG_VEHICLE_LAST_UPDATE = -1
        self._CONFIG_METER_LAST_UPDATE = -1
        self._ws_LAST_UPDATE = -1
        self._ws_LAST_NEW_DATA_NOTIFY = -1
        self._ws_ADDITIONAL_DATA_UPDATE_TASK_CHECK_MINUTE = -1
        if clear_evcc_data:
            self._data = {}

    def ws_check_last_update(self) -> bool:
        now_time = time.time()
        if self._ws_LAST_UPDATE + 50 > now_time:
            _LOGGER.debug(f"ws_check_last_update(): all good! [last update: {int(now_time - self._ws_LAST_UPDATE)} sec ago]")
            return True
        else:
            _LOGGER.info(f"ws_check_last_update(): force reconnect...")
            return False

    async def connect_ws(self):
        try:
            async with self.web_session.ws_connect(self.web_socket_url) as ws:
                self.ws_connected = True
                self._ws_LAST_UPDATE = time.time()  # Set a grace period so the watchdog doesn't immediately kill connection
                _LOGGER.info(f"connected to websocket: {self.web_socket_url}")

                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            if self._data is None or len(self._data) == 0:
                                self._TARIFF_LAST_UPDATE_QUARTER_HOUR = -1
                                self._SESSIONS_LAST_UPDATE_HOUR = -1
                                self._CONFIG_VEHICLE_LAST_UPDATE = -1
                                self._CONFIG_METER_LAST_UPDATE = -1
                                await self.read_all_data()
                        except:
                            _LOGGER.info(f"could not read initial data from evcc@{self.host} - ignoring")
                            self._data = {}

                        try:
                            ws_data = msg.json()
                            if ws_data:
                                # ok we have received a valid data-package... so basically we are
                                # life...
                                self._ws_LAST_UPDATE = time.time()

                                # now let's see, if we can process the data...
                                if self._data is not None:
                                    for key, value in ws_data.items():
                                        if "." in key:
                                            key_parts = key.split(".")
                                            if len(key_parts) > 2:
                                                domain = key_parts[0]
                                                idx = int(key_parts[1])
                                                sub_key = key_parts[2]
                                                if domain in self._data:
                                                    if len(self._data[domain]) > idx:
                                                        if not sub_key in self._data[domain][idx]:
                                                            _LOGGER.debug(f"adding '{sub_key}' to {domain}[{idx}]")

                                                        # a loadpoint 'charging' transition true->false means a charging
                                                        # session has just finished - evcc creates the session record now,
                                                        # so we invalidate our session update-window: the additional-data
                                                        # task launched after this loop will then refetch /api/sessions
                                                        if domain == JSONKEY_LOADPOINTS:
                                                            # # for integrated devices we must monitor the 'CONNECTED' key...
                                                            # is_integrated = self._data[domain][idx].get("chargerFeatureIntegratedDevice", False)
                                                            # is_heating = self._data[domain][idx].get("chargerFeatureHeating", False)
                                                            # if not is_heating and is_integrated:
                                                            #     key_to_check = Tag.CONNECTED.json_key
                                                            # else:
                                                            #     key_to_check = Tag.CHARGING.json_key
                                                            if sub_key == Tag.CHARGING.json_key \
                                                                and self._data[domain][idx].get(sub_key) is True and value is False:
                                                                _LOGGER.debug(f"loadpoint[{idx}] '{sub_key}' changed from TRUE to FALSE -> force a session refresh")
                                                                self._SESSIONS_LAST_UPDATE_HOUR = -1

                                                        self._data[domain][idx][sub_key] = value
                                                    else:
                                                        # we need to add a new entry to the list... - well
                                                        # if we get index 4 but length is only 2 we must add multiple
                                                        # empty entries to the list...
                                                        while len(self._data[domain]) <= idx:
                                                            self._data[domain].append({})

                                                        self._data[domain][idx] = {sub_key: value}
                                                        _LOGGER.debug(f"adding index {idx} to '{domain}' -> {self._data[domain][idx]}")
                                                else:
                                                    _LOGGER.info(f"unhandled [{domain} not in data] 3part: {key} - ignoring: {value} data: {self._data}")
                                                # if domain == "loadpoints":
                                                #     pass
                                                # elif domain == "vehicles":
                                                #     pass
                                            elif len(key_parts) == 2:
                                                # currently only 'forcast.solar'
                                                domain = key_parts[0]
                                                sub_key = key_parts[1]
                                                if domain in self._data:
                                                    if not sub_key in self._data[domain]:
                                                        _LOGGER.debug(f"adding '{sub_key}' to {domain}")
                                                    self._data[domain][sub_key] = value
                                                else:
                                                    _LOGGER.info(f"unhandled [{domain} not in data] 2part: {key} - domain {domain} not in self.data - ignoring: {value}")
                                            else:
                                                _LOGGER.info(f"unhandled [not parsable key] {key} - ignoring: {value}")
                                        else:
                                            if key in self._data:
                                                self._data[key] = value
                                            else:
                                                if key != "releaseNotes":
                                                    self._data[key] = value
                                                    _LOGGER.info(f"added '{key}' to self._data and assign: {value}")

                                    # END of for loop
                                    # _LOGGER.debug(f"key: {key} value: {value}")
                                    self._ws_notify_coordinator_for_updated_data_debounced()

                        except Exception as e:
                            _LOGGER.info(f"Could not read JSON from: {msg} - caused {e}")
                            # Ensure we still update the coordinator even if processing failed
                            self._ws_notify_coordinator_for_updated_data_debounced()

                        # launch a task to update the session & tariff data (if needed)
                        self._ws_start_async_additional_data_update_task_if_needed()

                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        _LOGGER.debug(f"received: {msg}")
                        break
                    else:
                        _LOGGER.info(f"Other Websocket Message: {msg}")

        except asyncio.exceptions.CancelledError as cancel:
            _LOGGER.info(f"CancelledError@websocket cause by: {cancel}")
        except ClientConnectionError as con:
            _LOGGER.error(f"Could not connect to websocket: {con}")
        except BaseException as ex:
            _LOGGER.error(f"BaseException@websocket: {type(ex).__name__} - {ex}")

        self.ws_connected = False

    def _ws_start_async_additional_data_update_task_if_needed(self):
        # only checking every minute for a possible ... read_all_data()
        current_minute = datetime.now(timezone.utc).minute
        if self._ws_ADDITIONAL_DATA_UPDATE_TASK_CHECK_MINUTE != current_minute:
            self._ws_ADDITIONAL_DATA_UPDATE_TASK_CHECK_MINUTE = current_minute
            if self._debounced_additional_data_update_task is None or self._debounced_additional_data_update_task.done():
                async def _task():
                    await self.read_all_data(request_all=False, request_tariffs=True, request_sessions=True, request_config=True)
                    if self.coordinator is not None and self._data_coordinator_update_needed:
                        self._ws_notify_coordinator_for_updated_data_debounced()

                self._debounced_additional_data_update_task = asyncio.create_task(_task())
            else:
                # if the task is already running, we don't need to do anything...'
                pass

    def _ws_notify_coordinator_for_updated_data_debounced(self):
        if self._debounced_update_task is not None:
            self._debounced_update_task.cancel()

        async def _task():
            try:
                if self.coordinator is not None:
                    elapsed = time.time() - self._ws_LAST_NEW_DATA_NOTIFY
                    if elapsed < MAX_WS_NEW_DATA_NOTIFICATION_DELAY:
                        time_to_sleep = MAX_WS_NEW_DATA_NOTIFICATION_DELAY - elapsed
                        #_LOGGER.debug(f"_ws_debounce_coordinator_update(): sleeping for {sec_to_sleep} seconds before notifying for updated data")
                        await asyncio.sleep(time_to_sleep)

                    self.coordinator.async_set_updated_data(self._data)
                    self._ws_LAST_NEW_DATA_NOTIFY = time.time()

            except asyncio.CancelledError:
                #_LOGGER.debug("_ws_update_data_debounced:task(): task was canceled (normal during reconnect)")
                pass
            except Exception as e:
                _LOGGER.info(f"_ws_update_data_debounced:task(): ERROR: {type(e).__name__}: {e}", exc_info=True)

        self._debounced_update_task = asyncio.create_task(_task())

    async def read_all_data(self, request_all:bool=True,
                            request_tariffs:bool=False,
                            request_sessions:bool=False,
                            request_config:bool=False,
                            log_config_requests:bool=False) -> dict:

        #_LOGGER.debug(f"read_all_data(): from evcc@{self.host} all={request_all}, tariffs={request_tariffs}, sessions={request_sessions}, config={request_config}")
        if request_all:
            _LOGGER.debug(f"going to request 'state' data from evcc@{self.host}")
            json_resp = await self.read_state_data()
            if len(json_resp) == 0:
                if self._data is None:
                    self._data = {}
                return {}
        else:
            if self._data is None:
                self._data = {}
            json_resp = self._data

        self._data_coordinator_update_needed = False
        now_utc = datetime.now(timezone.utc)
        current_hour = now_utc.hour
        current_minute = now_utc.minute
        current_quarter_hour = current_minute // 15

        # additional tariffs endpoint data
        if request_all or request_tariffs:
            if self.request_tariff_endpoints:
                # we only update the tariff data once per hour...
                if self._TARIFF_LAST_UPDATE_QUARTER_HOUR != current_quarter_hour:
                    _LOGGER.debug(f"going to request 'tariff' data from evcc@{self.host}")
                    json_resp, data_was_fetched = await self.read_tariff_data(json_resp)
                    if data_was_fetched:
                        self._data_coordinator_update_needed = True
                        self._TARIFF_LAST_UPDATE_QUARTER_HOUR = current_quarter_hour
                else:
                    # we must copy the previous existing data to the new json_resp!
                    if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_TARIFF in self._data:
                        json_resp[ADDITIONAL_ENDPOINTS_DATA_TARIFF] = self._data[ADDITIONAL_ENDPOINTS_DATA_TARIFF]

        # additional sessions endpoint data
        if request_all or request_sessions:
            if self._SESSIONS_LAST_UPDATE_HOUR != current_hour:
                _LOGGER.debug(f"going to request 'sessions' data from evcc@{self.host}")
                json_resp, data_was_fetched = await self.read_sessions_data(json_resp)
                if data_was_fetched:
                    self._data_coordinator_update_needed = True
                    self._SESSIONS_LAST_UPDATE_HOUR = current_hour
            else:
                # we must copy the previous existing data to the new json_resp!
                if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_SESSIONS in self._data:
                    json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS] = self._data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS]
                if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW in self._data:
                    json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW] = self._data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW]

        # additional configuration endpoint data
        if request_all or request_config:
            now_time = time.time()
            request_vehicle_data = self._request_ext_vehicle_data and self._CONFIG_VEHICLE_LAST_UPDATE + self._CONFIG_VEHICLE_UPDATE_INTERVAL_IN_SECONDS <= now_time
            request_meter_data = self._request_ext_meter_data and self._CONFIG_METER_LAST_UPDATE + self._CONFIG_METER_UPDATE_INTERVAL_IN_SECONDS <= now_time
            if request_vehicle_data or request_meter_data:
                _LOGGER.debug(f"going to request 'configuration' data vehicle: {request_vehicle_data}, meter: {request_meter_data} from evcc@{self.host}")
                json_resp, data_was_fetched = await self.read_config_data(json_resp,
                                                                          request_vehicle_data=request_vehicle_data,
                                                                          request_meter_data=request_meter_data,
                                                                          log_requests=log_config_requests)
                if data_was_fetched:
                    self._data_coordinator_update_needed = True
                    if request_vehicle_data:
                        self._CONFIG_VEHICLE_LAST_UPDATE = now_time
                    if request_meter_data:
                        self._CONFIG_METER_LAST_UPDATE = now_time
            else:
                # we must copy the previous existing data to the new json_resp!
                if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_EVCCCONF in self._data:
                    json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF] = self._data[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF]

        self._data = json_resp
        return json_resp

    async def read_state_data(self) -> dict:
        req = f"{self.host}/api/state"
        _LOGGER.debug(f"GET request: {req}")
        r_json = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_5sec_timeout))

        if r_json:
            return r_json
        else:
            _LOGGER.warning(f"could not read any json data from evcc@{self.host} - read: '{r_json}' -> will return an empty dict!")
            return {}

    async def read_tariff_data(self, json_resp: dict) -> dict:
        # _LOGGER.info(f"going to request additional tariff data from evcc@{self.host}")
        tariff_data_was_fetched = False
        if ADDITIONAL_ENDPOINTS_DATA_TARIFF not in json_resp:
            json_resp[ADDITIONAL_ENDPOINTS_DATA_TARIFF] = {}

        for a_key in self.request_tariff_keys:
            try:
                req = f"{self.host}/api/{EP_TYPE.TARIFF.value}/{a_key}"
                _LOGGER.debug(f"GET request: {req}")
                tariff_resp = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_5sec_timeout))
                if tariff_resp is not None and len(tariff_resp) > 0:
                    json_resp[ADDITIONAL_ENDPOINTS_DATA_TARIFF][a_key] = tariff_resp
                    tariff_data_was_fetched = True

            except Exception as err:
                _LOGGER.info(f"could not read tariff data for '{a_key}' -> '{err}'")

        return json_resp, tariff_data_was_fetched

    async def read_sessions_data(self, json_resp: dict) -> dict:
        # _LOGGER.info(f"going to request additional sessions data from evcc@{self.host}")
        session_data_was_fetched = False
        if ADDITIONAL_ENDPOINTS_DATA_SESSIONS not in json_resp:
            json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS] = {}
            json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW] = {}

        try:
            req = f"{self.host}/api/{EP_TYPE.SESSIONS.value}"
            _LOGGER.debug(f"GET request: {req}")
            sessions_resp = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_5sec_timeout))
            if sessions_resp is not None and len(sessions_resp) > 0:
                # raw data will exceed maximum size of 16384 bytes - so we can't RETURN THIS to the
                # integration!!! (but we store it in our data cache)
                json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW] = sessions_resp

                # but for the "charging sessions" sensor we will store the length (number of sessions)
                json_resp[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][SESSIONS_KEY_TOTAL] = len(sessions_resp)

                # do the math stuff...
                calculate_session_sums(sessions_resp, json_resp)
                session_data_was_fetched = True

        except BaseException as err:
            _LOGGER.info(f"could not read sessions data '{type(err).__name__}' -> {err}")

        return json_resp, session_data_was_fetched

    async def read_config_data(self, json_resp: dict, request_vehicle_data:bool=False, request_meter_data:bool=False, log_requests:bool=False):
        config_data_was_fetched = False
        if await self.ensure_session_is_authorized():
            if ADDITIONAL_ENDPOINTS_DATA_EVCCCONF not in json_resp:
                # creating our core data container object...
                json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF] = {}
                json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_CONFIG] = await self._read_config_setup(log_requests)
                json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA] = {}

            # ok the configuration data MUST exist now... so we can finally fetch the states
            a_config = json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_CONFIG]

            for a_device_type, value_list in a_config.items():
                # first we check if we must fetch vehicle or meter data at all... and if not (either cause it's completely
                # disabled by the user/config, or if the update interval is just not reached yet
                just_copy_old_data_for_device_type = False
                if a_device_type == EVCCCONF_DEVICE_TYPES.VEHICLE.value and (not request_vehicle_data or not self._request_ext_vehicle_data):
                    _LOGGER.debug(f"skipping vehicle data since 'request_ext_vehicle_data' is set to False (or update-interval-not-reached-yet)")
                    just_copy_old_data_for_device_type = True

                if a_device_type == EVCCCONF_DEVICE_TYPES.METER.value and (not request_meter_data or not self._request_ext_meter_data):
                    _LOGGER.debug(f"skipping meter data since 'request_ext_meter_data' is set to False (or update-interval-not-reached-yet)")
                    just_copy_old_data_for_device_type = True

                if just_copy_old_data_for_device_type:
                    # make sure that the data is initialized (this is requird, when self._data is not set (yet))
                    if a_device_type not in json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA]:
                        json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type] = {}

                    if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_EVCCCONF in self._data:
                        if EVCCCONF_KEY_DATA in self._data[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF]:
                            if a_device_type in self._data[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA]:
                                object_to_copy = self._data[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type]
                                json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type] = object_to_copy
                    continue

                for a_device_id in value_list:
                    if a_device_type not in json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA]:
                        json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type] = {}

                    # me must check for disabled devices
                    if (isinstance(value_list, dict)):
                        a_obj = value_list.get(a_device_id, {})
                        if isinstance(a_obj, dict) and len(a_obj) > 0 and (a_obj.get("disable", False) or a_obj.get("disabled", False)):
                            _LOGGER.debug(f"skipping disabled {a_device_type} '{a_device_id}' -> {a_obj}")
                            json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type][a_device_id.lower()] = a_obj
                            continue

                    req = f"{self.host}/api/config/devices/{a_device_type}/{a_device_id}/status"
                    if log_requests:
                        _LOGGER.debug(f"GET request: {req}")

                    a_status_resp = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_30sec_timeout))
                    if a_status_resp is not None and len(a_status_resp) > 0:
                        # make sure that we always use lower case device-ids
                        # compare also with the reading code in 'read_tag_configuration'
                        json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA][a_device_type][a_device_id.lower()] = a_status_resp
                        if not config_data_was_fetched:
                            config_data_was_fetched = True
                        if log_requests:
                            _LOGGER.debug(f"Response received for {req}: {a_status_resp}")

            _LOGGER.debug(f"read_config_data(): configuration data read {list(json_resp[ADDITIONAL_ENDPOINTS_DATA_EVCCCONF][EVCCCONF_KEY_DATA].keys())}")

        return json_resp, config_data_was_fetched

    async def _read_config_setup(self, log_requests:bool=False):
        the_configuration = {}
        # ok we must first fetch (once) the available configuration entities!
        for a_object_type in EVCCCONF_OBJECT_HIERARCHY.keys():
            if len(EVCCCONF_OBJECT_HIERARCHY[a_object_type]) > 0:
                the_configuration[a_object_type] = {}
                for a_sub_type in EVCCCONF_OBJECT_HIERARCHY[a_object_type]:
                    # for whatever reason the objects returned by /api/config/devices/circuit does not
                    # provide a /api/config/devices/circuit/{name}/status endpoint - so we ignore
                    # this configuration right now...
                    # 2026/12/13 as reported in #374 the same applies for HEMS devices - so we will skip
                    # those as well (for now)
                    if a_object_type == EVCCCONF_DEVICES and a_sub_type in [EVCCCONF_DEVICE_TYPES.CIRCUIT.value, EVCCCONF_DEVICE_TYPES.HEMS.value]:
                        _LOGGER.info(f"SKIPPING configuration for sub-object type '{a_object_type}/{a_sub_type}', creating empty entry")
                        the_configuration[a_object_type][a_sub_type] = {}
                        continue

                    req = f"{self.host}/api/config/{a_object_type}/{a_sub_type}"
                    if log_requests:
                        _LOGGER.debug(f"GET request: {req}")
                    config_resp = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_30sec_timeout))
                    if config_resp is not None and len(config_resp) > 0:
                        the_configuration[a_object_type][a_sub_type] = config_resp
                        if log_requests:
                            _LOGGER.debug(f"Response received for {req}: {config_resp}")
                    else:
                        # ensure that at least something exists for the sub-type
                        _LOGGER.info(f"No configuration found for sub-object type '{a_object_type}/{a_sub_type}', creating empty entry")
                        the_configuration[a_object_type][a_sub_type] = {}
            else:
                req = f"{self.host}/api/config/{a_object_type}"
                if log_requests:
                    _LOGGER.debug(f"GET request: {req}")
                config_resp = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_30sec_timeout))
                if config_resp is not None and len(config_resp) > 0:
                    the_configuration[a_object_type] = config_resp
                    if log_requests:
                        _LOGGER.debug(f"Response received for {req}: {config_resp}")
                else:
                    # ensure that at least something exists for the object-type (e.g. when there is
                    # no loadpoints)
                    _LOGGER.info(f"No configuration found for object type '{a_object_type}', creating empty entry")
                    the_configuration[a_object_type] = {}

        # just as object reference...
        # a_sample_config = {
        #     "devices": {
        #         "vehicle": [
        #             {
        #                 "config": {
        #                     "icon": "ford-mustang-mach-e",
        #                     "title": "MachE IS HERE"
        #                 },
        #                 "name": "ford_mach_e",
        #                 "type": "template"
        #             }
        #         ],
        #         "charger": [
        #             {
        #                 "config": {
        #                     "icon": "waterheater"
        #                 },
        #                 "name": "heatpump-water_ha_switch",
        #                 "type": "template"
        #             },
        #             {
        #                 "name": "go-e",
        #                 "type": "template"
        #             },
        #             {
        #                 "config": {
        #                     "icon": "heatexchange"
        #                 },
        #                 "name": "pool-shelly_switch",
        #                 "type": "template"
        #             },
        #             {
        #                 "config": {
        #                     "icon": "compute"
        #                 },
        #                 "name": "garden-shelly_switch",
        #                 "type": "template"
        #             }
        #         ],
        #         "meter": [
        #             {
        #                 "name": "SENEC.bat",
        #                 "type": "template"
        #             },
        #             {
        #                 "name": "TIBBER.grid",
        #                 "type": "template"
        #             },
        #             {
        #                 "name": "SENEC.grid",
        #                 "type": "template"
        #             },
        #             {
        #                 "name": "SENEC.pv",
        #                 "type": "template"
        #             }
        #         ],
        #         "circuit": [
        #             {
        #                 "config": {
        #                     "title": "Hausanschluss"
        #                 },
        #                 "name": "main"
        #             }
        #         ]
        #     },
        #     "site": {
        #         "title": "Home",
        #         "grid": "TIBBER.grid",
        #         "pv": [
        #             "SENEC.pv"
        #         ],
        #         "battery": [
        #             "SENEC.bat"
        #         ],
        #         "aux": None,
        #         "ext": [
        #             "SENEC.grid"
        #         ]
        #     },
        #     "loadpoints": [
        #         {
        #             "name": "lp-1",
        #             "charger": "go-e",
        #             "title": "HH-7",
        #             "defaultMode": "",
        #             "priority": 3,
        #             "phasesConfigured": 0,
        #             "minCurrent": 6,
        #             "maxCurrent": 25,
        #             "smartCostLimit": -0.11,
        #             "smartFeedInPriorityLimit": None,
        #             "planEnergy": 0,
        #             "planTime": "0001-01-01T00:00:00Z",
        #             "planPrecondition": 0,
        #             "batteryBoostLimit": 100,
        #             "limitEnergy": 0,
        #             "limitSoc": 0,
        #             "planStrategy": {
        #                 "continuous": False,
        #                 "precondition": 0
        #             },
        #             "thresholds": {
        #                 "enable": {
        #                     "delay": 30000000000,
        #                     "threshold": 0
        #                 },
        #                 "disable": {
        #                     "delay": 90000000000,
        #                     "threshold": 0
        #                 }
        #             },
        #             "soc": {
        #                 "poll": {
        #                     "mode": "charging",
        #                     "interval": 3600000000000
        #                 },
        #                 "estimate": None
        #             }
        #         },
        #         {
        #             "name": "lp-2",
        #             "charger": "pool-shelly_switch",
        #             "title": "Pool",
        #             "defaultMode": "",
        #             "priority": 4,
        #             "phasesConfigured": 1,
        #             "minCurrent": 5,
        #             "maxCurrent": 5,
        #             "smartCostLimit": -0.11,
        #             "smartFeedInPriorityLimit": None,
        #             "planEnergy": 0,
        #             "planTime": "0001-01-01T00:00:00Z",
        #             "planPrecondition": 0,
        #             "batteryBoostLimit": 100,
        #             "limitEnergy": 0,
        #             "limitSoc": 0,
        #             "planStrategy": {
        #                 "continuous": False,
        #                 "precondition": 0
        #             },
        #             "thresholds": {
        #                 "enable": {
        #                     "delay": 300000000000,
        #                     "threshold": 0
        #                 },
        #                 "disable": {
        #                     "delay": 300000000000,
        #                     "threshold": 0
        #                 }
        #             },
        #             "soc": {
        #                 "poll": {
        #                     "mode": "charging",
        #                     "interval": 3600000000000
        #                 },
        #                 "estimate": None
        #             }
        #         },
        #         {
        #             "name": "lp-3",
        #             "charger": "garden-shelly_switch",
        #             "title": "Gartenpumpe",
        #             "defaultMode": "",
        #             "priority": 5,
        #             "phasesConfigured": 1,
        #             "minCurrent": 5,
        #             "maxCurrent": 7,
        #             "smartCostLimit": -0.11,
        #             "smartFeedInPriorityLimit": None,
        #             "planEnergy": 0,
        #             "planTime": "0001-01-01T00:00:00Z",
        #             "planPrecondition": 0,
        #             "batteryBoostLimit": 100,
        #             "limitEnergy": 0,
        #             "limitSoc": 0,
        #             "planStrategy": {
        #                 "continuous": False,
        #                 "precondition": 0
        #             },
        #             "thresholds": {
        #                 "enable": {
        #                     "delay": 30000000000,
        #                     "threshold": 0
        #                 },
        #                 "disable": {
        #                     "delay": 600000000000,
        #                     "threshold": 0
        #                 }
        #             },
        #             "soc": {
        #                 "poll": {
        #                     "mode": "charging",
        #                     "interval": 3600000000000
        #                 },
        #                 "estimate": None
        #             }
        #         },
        #         {
        #             "name": "lp-4",
        #             "charger": "heatpump-water_ha_switch",
        #             "title": "Warmwasser-Boost",
        #             "defaultMode": "",
        #             "priority": 1,
        #             "phasesConfigured": 1,
        #             "minCurrent": 13.48,
        #             "maxCurrent": 13.48,
        #             "smartCostLimit": -0.11,
        #             "smartFeedInPriorityLimit": None,
        #             "planEnergy": 0,
        #             "planTime": "0001-01-01T00:00:00Z",
        #             "planPrecondition": 0,
        #             "batteryBoostLimit": 100,
        #             "limitEnergy": 0,
        #             "limitSoc": 0,
        #             "planStrategy": {
        #                 "continuous": False,
        #                 "precondition": 0
        #             },
        #             "thresholds": {
        #                 "enable": {
        #                     "delay": 1500000000000,
        #                     "threshold": 0
        #                 },
        #                 "disable": {
        #                     "delay": 300000000000,
        #                     "threshold": 0
        #                 }
        #             },
        #             "soc": {
        #                 "poll": {
        #                     "mode": "charging",
        #                     "interval": 3600000000000
        #                 },
        #                 "estimate": None
        #             }
        #         }
        #     ],
        #     "tariff": {
        #         "grid": "",
        #         "feedIn": "",
        #         "co2": "",
        #         "planner": "",
        #         "solar": None
        #     }
        # }

        # in the 'site' object, we can see which 'meter' is from which type:
        # grid, pv, battery, aux and ext (but currently we don't use this info (yet))

        # since the_configuration has been created on basis of the EVCCCONF_OBJECT_HIERARCHY
        # we are sure that "site", "loadpoints" and "devices" are present!
        meter_to_site_key = {}
        if EVCCCONF_SITE in the_configuration:
            for key, value in the_configuration[EVCCCONF_SITE].items():
                if value is None:
                    continue

                if isinstance(value, list):
                    for meter_name in value:
                        meter_to_site_key[meter_name] = key
                else:
                    meter_to_site_key[value] = key

        # generate a lookup also for the 'chargers' - since a charger is assigned to a
        # loadpoint (1:1)
        if EVCCCONF_LOADPOINTS in the_configuration:
            loadpoint_by_charger = {
                loadpoint[EVCCCONF_DEVICE_TYPES.CHARGER.value]: loadpoint
                for loadpoint in the_configuration[EVCCCONF_LOADPOINTS]
            }
        else:
            loadpoint_by_charger = {}

        # so 'the_configuration' object should contain the keys:"devices", "site", "loadpoints" and "tariff"
        # currently we are ONLY interested in the devices!
        a_result = {}
        if EVCCCONF_DEVICES in the_configuration:
            for category, items in the_configuration[EVCCCONF_DEVICES].items():
                if category == EVCCCONF_DEVICE_TYPES.METER.value:
                    a_result[category] = {
                        item["name"]: meter_to_site_key.get(item["name"])
                        for item in items
                    }
                elif category == EVCCCONF_DEVICE_TYPES.CHARGER.value:
                    a_result[category] = {
                        item["name"]: loadpoint_by_charger.get(item["name"])
                        for item in items
                    }
                else:
                    a_result[category] = [
                        item["name"]
                        for item in items
                    ]
                # if we additionally need the loadpoint names (=id's)... we can use this line:
                # a_result["loadpoints"] = [lp["name"] for lp in a_conf["loadpoints"]]

        _LOGGER.debug(f"_read_config_setup(): configuration setup read successfully {list(a_result.keys())}")
        return a_result

    async def force_config_update(self):
        _LOGGER.debug(f"force_config_update(): forcing config update")
        self._CONFIG_VEHICLE_LAST_UPDATE = -1
        self._CONFIG_METER_LAST_UPDATE = -1
        await self.read_all_data(request_all=False, request_config=True)
        if self.coordinator is not None:
            self.coordinator.async_set_updated_data(self._data)

    async def ensure_session_is_authorized(self):
        if self._admin_password is not None:

            # check check-implementation...
            if self._admin_cookie_expire_datetime is not None:
                if self._admin_cookie_expire_datetime > dt_util.utcnow():
                    return True

            # the default code will ask the evcc-backend if our session is authorized?!
            # I assume this will happen with every HA restart...
            try:
                async with self.web_session.get(url=f"{self.host}/api/auth/status", ssl=False, timeout=static_5sec_timeout) as resp_status:
                    if resp_status.status == 200:
                        status_response_from_evcc_server_if_seesion_is_authorized = await resp_status.json()
                    else:
                        status_response_from_evcc_server_if_seesion_is_authorized = False

                    if status_response_from_evcc_server_if_seesion_is_authorized is not True:
                        # we need to authenticate...
                        _LOGGER.debug(f"ensure_session_is_authorized(): auth status returned {resp_status.status} - trying to authenticate")
                        async with self.web_session.post(url=f"{self.host}/api/auth/login", json={"password": self._admin_password}, ssl=False, timeout=static_5sec_timeout) as resp_auth:
                            if resp_auth.status != 200:
                                _LOGGER.warning(f"ensure_session_is_authorized(): authentication failed with status {resp_auth.status}")
                                return False
                            else:
                                if resp_auth.headers is not None:
                                    # resp_auth.headers is a 'CIMultiDict' - this means, the key is case_insensitive!!!
                                    # so no matter if we check for "Set-Cookie" or "set-cookie" or "SET-COOKIE"
                                    set_cookie_str = resp_auth.headers.get("Set-Cookie", None)
                                    if set_cookie_str is not None:
                                        # set_cookie_str = 'auth=XXXX; Path=/; Expires=Thu, 30 Jul 2026 16:38:18 GMT; HttpOnly; SameSite=Strict'
                                        for a_statement in set_cookie_str.split(";"):
                                            if a_statement is not None and a_statement.strip().lower().startswith("expires="):
                                                # we need to parse the expiration date of the cookie... this will do the
                                                # 'email.utils.parsedate_to_datetime' and
                                                # 'homeassistant.util.dt' for us!
                                                a_expire_date = a_statement.strip().split('=')[1]
                                                self._admin_cookie_expire_datetime = dt_util.as_utc(parsedate_to_datetime(a_expire_date))
                                                if self._admin_cookie_expire_datetime > dt_util.utcnow():
                                                    _LOGGER.info(f"ensure_session_is_authorized(): authentication successful")
                                                    if self.coordinator is not None:
                                                        await self.coordinator.save_cookies()
                                                    return True

                                # if we could not read the set-cookie header... or the expiration date... we assume the login
                                # failed...
                                _LOGGER.warning(f"ensure_session_is_authorized(): authentication failed with no Set-Cookie header")
                                return False
                    else:
                        if self._admin_cookie_expire_datetime is None:
                            # we must parse the expiration date of the cookie from our jar!
                            for a_cookie in self.web_session.cookie_jar:
                                if a_cookie.get("domain", "UNKNOWN-DOMAIN") in self.host and a_cookie.key == "auth":
                                    # this is quite a simple check if this 'auth' cookie belongs to our host...
                                    # but it should be enough...
                                    a_expire_date = a_cookie.get("expires", None)
                                    if a_expire_date is not None and len(a_expire_date) > 0:
                                        self._admin_cookie_expire_datetime = dt_util.as_utc(parsedate_to_datetime(a_expire_date))
                                        if self._admin_cookie_expire_datetime > dt_util.utcnow():
                                            _LOGGER.info(f"ensure_session_is_authorized(): session already authorized AND '_admin_cookie_expire_datetime' IS SET")
                                            return True

                        _LOGGER.info(f"ensure_session_is_authorized(): session already authorized - but no '_admin_cookie_expire_datetime' is set :-(")
                        return True

            except BaseException as ex:
                if isinstance(ex, RuntimeError) and "session is closed" in str(ex).lower:
                    _LOGGER.debug(f"{dump_object(self.web_session, max_depth=3)}")
                _LOGGER.warning(f"ensure_session_is_authorized(): caused {type(ex).__name__} -> {ex}")
        else:
            return False


    async def press_tag(self, a_tag: Tag, value, idx: str = None):
        op_result = None
        # 'configuration' types MUST be authorized
        if a_tag.type == EP_TYPE.EVCCCONF or a_tag.require_admin_access:
            if not await self.ensure_session_is_authorized():
                _LOGGER.warning(f"press_tag(): could not authorize session - skipping: {a_tag.json_key}, value: {value}, idx: {idx}")
                return False, {"err": "evcc password required for operation"}

        if a_tag.require_sponsorship and not self._is_evcc_sponsorship_active:
            _LOGGER.warning(f"press_tag(): skipping press for tag '{a_tag.json_key}', value: {value} since evcc sponsorship is required but not active")
            return False, {"err": "evcc sponsorship is not active (but it is required for this operation)"}

        # check, if we must "re-write" the type...
        if hasattr(a_tag, "write_type") and a_tag.write_type is not None:
            final_type = a_tag.write_type
        else:
            final_type = a_tag.type

        # if there is NO-PAYLOAD for a TRIGGER
        if value == IS_TRIGGER:
            # we will just post "no-data" to the f"{host}/api/{a_tag.write_key}"
            op_result = await self._press_trigger_key(a_tag.write_key, a_tag.expected_http_status_response)

        elif final_type == EP_TYPE.LOADPOINTS and idx is not None:
            op_result = await self._press_loadpoint_key(idx, a_tag.write_key, value)

        elif final_type == EP_TYPE.SITE:
            # a site button without payload removes the value (DELETE), e.g. the battery grid charge limit
            op_result = await self._write_site_key(a_tag.write_key, value)

        elif final_type == EP_TYPE.VEHICLES:
            # before we can write something to the vehicle endpoints, we must know the vehicle_id!
            # -> so we have to grab from the loadpoint the current vehicle!
            if self._data is not None and len(self._data) > 0 and JSONKEY_LOADPOINTS in self._data:
                try:
                    int_idx = int(idx) - 1
                    vehicle_id = self._data[JSONKEY_LOADPOINTS][int_idx][Tag.LP_VEHICLENAME.json_key]
                    if vehicle_id is not None:
                        op_result = await self._press_vehicle_key(vehicle_id, a_tag.write_key, value)

                except Exception as err:
                    err_msg = f"could not find a connected vehicle at loadpoint: {idx} - {type(err).__name__}: {err}"
                    _LOGGER.info(err_msg)
                    op_result = {"err": err_msg}

        # final result handling
        if op_result is None:
            return False, op_result
        if isinstance(op_result, dict):
            if "err" in op_result:
                return False, op_result
        return True, op_result

    async def _press_trigger_key(self, write_key, expected_response_http_status:int=None) -> bool:
        req = f"{self.host}/api/{write_key}"
        _LOGGER.debug(f"press_trigger_key(): POST request: {req}")
        resp = await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout), return_raw_client_response=True)
        raw_resp = resp.get(RAW_CLIENT_RESPONSE_KEY, None)
        if raw_resp is not None and expected_response_http_status is not None:
            if raw_resp.status == expected_response_http_status:
                return True
            else:
                _LOGGER.warning(f"press_trigger_key(): unexpected response status: IS: {raw_resp.status} / EXPECTED: {expected_response_http_status} - skipping: {write_key}")
                return False
        else:
            _LOGGER.warning(f"press_trigger_key(): need to handle response for '{write_key}' -> received: {resp}")
            return False

    async def _press_loadpoint_key(self, lp_idx, write_key, value):
        # idx will start with 1!
        if isinstance(value, (bool, int, float)):
            value = str(value).lower()
        elif value is not None:
            value = str(value)

        _LOGGER.info(f"going to press a button with payload '{value}' for key '{write_key}' to evcc-loadpoint{lp_idx}@{self.host}")
        if value is None:
            if write_key == Tag.LP_DETECTVEHICLE.write_key:
                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx}/vehicle"
                _LOGGER.debug(f"PATCH request: {req}")
                # the 'detect vehicle is quite different - the PATCH request does not return anything...
                r_json = await _do_request(method=self.web_session.patch(url=req, ssl=False, timeout=static_5sec_timeout))
                if r_json is not None and isinstance(r_json, dict) and len(r_json) == 0:
                    return "success"
                return r_json
            else:
                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx}/{write_key}"
                _LOGGER.debug(f"DELETE request: {req}")
                return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))
        else:
            req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx}/{write_key}/{value}"
            _LOGGER.debug(f"POST request: {req}")
            return await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout))

    async def _press_vehicle_key(self, vehicle_id: str, write_key, value) -> dict:
        if isinstance(value, (bool, int, float)):
            value = str(value).lower()
        elif value is not None:
            value = str(value)

        _LOGGER.info(f"going to press a button with payload '{value}' for key '{write_key}' to evcc-vehicle{vehicle_id}@{self.host}")
        if value is None:
            if write_key == Tag.VEHICLEPLANSDELETE.write_key:
                req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/{write_key}"
                _LOGGER.debug(f"DELETE request: {req}")
                return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))
            else:
                _LOGGER.warning(f"_press_vehicle_key(): ONLY VEHICLEPLANSDELETE Tag is allowed with 'None' value")
                return {"err": "ONLY VEHICLEPLANSDELETE Tag is allowed with 'None' value"}
        else:
            req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/{write_key}/{value}"
            _LOGGER.debug(f"POST request: {req}")
            return await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout))


    async def write_tag(self, tag: Tag, value, idx_str: str = None, evcc_internal_id:str = None):
        op_result = None
        if tag.type == EP_TYPE.EVCCCONF or tag.require_admin_access:
            if not await self.ensure_session_is_authorized():
                _LOGGER.warning(f"press_tag(): could not authorize session - skipping: {tag.json_key}, value: {value}, idx_str: {idx_str}")
                return False, {"err": "evcc password required for operation"}

        if tag.require_sponsorship and not self._is_evcc_sponsorship_active:
            _LOGGER.warning(f"write_tag(): skipping write for tag '{tag.json_key}', value: {value} since evcc sponsorship is required but not active")
            return False, {"err": "evcc sponsorship is not active (but it is required for this operation)"}

        if hasattr(tag, "write_type") and tag.write_type is not None:
            final_type = tag.write_type
        else:
            final_type = tag.type

        if final_type == EP_TYPE.SITE:
            op_result = await self._write_site_key(tag.write_key, value)

        elif final_type == EP_TYPE.LOADPOINTS and idx_str is not None:
            op_result = await self._write_loadpoint_key(idx_str, tag.write_key, value)

        elif final_type == EP_TYPE.VEHICLES:
            if evcc_internal_id is not None:
                op_result = await self._write_vehicle_key(evcc_internal_id, tag.write_key, value)
            else:
                # before we can write something to the vehicle endpoints, we must know the vehicle_id!
                # -> so we have to grab from the loadpoint the current vehicle!
                if self._data is not None and len(self._data) > 0 and JSONKEY_LOADPOINTS in self._data:
                    try:
                        int_idx = int(idx_str) - 1
                        vehicle_id = self._data[JSONKEY_LOADPOINTS][int_idx][Tag.LP_VEHICLENAME.json_key]
                        if vehicle_id is not None:
                            op_result = await self._write_vehicle_key(vehicle_id, tag.write_key, value)

                    except Exception as err:
                        err_msg = f"could not find a connected vehicle at loadpoint: {idx_str} - {type(err).__name__}: {err}"
                        _LOGGER.info(err_msg)
                        op_result = {"err": err_msg}

        # final result handling
        if op_result is None:
            return False, op_result
        if isinstance(op_result, dict):
            if "err" in op_result:
                return False, op_result
        return True, op_result

    async def _write_site_key(self, write_key, value) -> dict:
        post_data = None
        if isinstance(value, (bool, int, float)):
            value = str(value).lower()
        elif isinstance(value, dict):
            post_data = value
        elif value is not None:
            value = str(value)

        _LOGGER.debug(f"going to write '{value}' for key '{write_key}' to evcc-site@{self.host}")
        r_json = None
        if value is None:
            req = f"{self.host}/api/{write_key}"
            _LOGGER.debug(f"DELETE request: {req}")
            return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))
        else:
            if post_data:
                req = f"{self.host}/api/{write_key}"
            else:
                req = f"{self.host}/api/{write_key}/{value}"
            _LOGGER.debug(f"POST request: {req}")
            return await _do_request(method=self.web_session.post(url=req, json=post_data, ssl=False, timeout=static_5sec_timeout))

    async def _write_loadpoint_key(self, lp_idx_str, write_key, value) -> dict:
        # lp_idx_str will start with 1!
        if isinstance(value, (bool, int, float)):
            value = str(value).lower()
        elif value is not None:
            value = str(value)

        _LOGGER.debug(f"going to write '{value}' for key '{write_key}' to evcc-loadpoint{lp_idx_str}@{self.host}")
        if value is None:
            # DELETE...
            req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx_str}/{write_key}"
            _LOGGER.debug(f"DELETE request: {req}")
            return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))
        else:

            if not write_key.startswith("plan/strategy"):
                # default handling for all other keys...
                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx_str}/{write_key}/{value}"
                _LOGGER.debug(f"POST request: {req}")
                return await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout))

            else:
                # VERY SPECIAL HANDLING for 'plan/strategy' write process... [this is still quite a HACK!]
                if self._data is not None and len(self._data) > 0 and JSONKEY_LOADPOINTS in self._data:
                    try:
                        array_idx = int(lp_idx_str) - 1
                        lp_object = self._data[JSONKEY_LOADPOINTS][array_idx]
                        if "effectivePlanStrategy" in lp_object:

                            # 1'st we must create the payload...
                            payload_json = lp_object["effectivePlanStrategy"].copy()
                            if write_key == "plan/strategy/continuous":
                                # the switch code will give us "1" or "0"... (and we need to convert it to a boolean)
                                payload_json["continuous"] = value == "1"
                            else:
                                # make sure that the precondition is an integer...
                                payload_json["precondition"] = int(value)

                            # setting the final write_key to 'plan/strategy'...
                            # -> this is the only way to write the 'plan/strategy' to the 'vehicle' or to the 'loadpoint'!
                            write_key = "plan/strategy"

                            # 2'nd we must check if we need to write the 'plan/strategy' to the 'vehicle' or to the 'loadpoint'!
                            vehicle_id = lp_object[Tag.LP_VEHICLENAME.json_key]
                            if vehicle_id is not None and len(vehicle_id) > 0:
                                req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/{write_key}"
                            else:
                                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{lp_idx_str}/{write_key}"

                            _LOGGER.debug(f"POST request: {req} - sending payload: {payload_json}")
                            return await _do_request(method=self.web_session.post(url=req, json=payload_json, ssl=False, timeout=static_5sec_timeout))
                        else:
                            _LOGGER.info(f"no previous 'effectivePlanStrategy' object found for loadpoint: {lp_idx_str} - {lp_object}")

                    except Exception as err:
                        _LOGGER.info(f"could not find a connected vehicle at loadpoint: {lp_idx_str} - {type(err).__name__} - {err}")
                        return {"err": f"could not perform plan/strategy: {err}"}

    async def _write_vehicle_key(self, vehicle_id: str, write_key, value) -> dict:
        post_data = None
        if isinstance(value, (dict, list)):
            post_data = value
            _LOGGER.debug(f"going to post: '{value}' to '{write_key}' to evcc-vehicle{vehicle_id}@{self.host}")
            req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/{write_key}"
        else:
            if isinstance(value, (bool, int, float)):
                value = str(value).lower()
            else:
                value = str(value)
            _LOGGER.debug(f"going to write '{value}' for key '{write_key}' to evcc-vehicle{vehicle_id}@{self.host}")
            req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/{write_key}/{value}"

        _LOGGER.debug(f"POST request: {req}")
        return await _do_request(method=self.web_session.post(url=req, json=post_data, ssl=False, timeout=static_5sec_timeout))

    async def write_loadpoint_plan(self, idx: str, energy: str, rfc_date: str):
        try:
            if energy is not None and rfc_date is not None:
                # WRITE PLAN...
                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{idx}/plan/energy/{energy}/{rfc_date}"
                _LOGGER.debug(f"POST request: {req}")
                return await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout))
            else:
                # DELETE PLAN...
                req = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}/{idx}/plan/energy"
                _LOGGER.debug(f"DELETE request: {req}")
                return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))

        except Exception as err:
            _LOGGER.info(f"could not write to loadpoint: {idx}")
            return {"err": f"could not write loadpoint plan: {err}"}

    async def write_vehicle_plan(self, vehicle_id:str, soc:str, rfc_date:str, precondition: int | None = None):
        if vehicle_id is not None:
            try:
                if soc is not None and rfc_date is not None:
                    # WRITE PLAN...
                    req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/plan/soc/{soc}/{rfc_date}"
                    if precondition is not None and precondition > 0:
                        req += f"?precondition={precondition}"
                    _LOGGER.debug(f"POST request: {req}")
                    return await _do_request(method=self.web_session.post(url=req, ssl=False, timeout=static_5sec_timeout))
                else:
                    # DELETE PLAN...
                    req = f"{self.host}/api/{EP_TYPE.VEHICLES.value}/{vehicle_id}/plan/soc"
                    _LOGGER.debug(f"DELETE request: {req}")
                    return await _do_request(method=self.web_session.delete(url=req, ssl=False, timeout=static_5sec_timeout))

            except Exception as err:
                _LOGGER.error(f"could not write vehicle plan for vehicle: {vehicle_id}, error: {err}")
                return {"err": f"could not write vehicle plan: {err}"}

    async def loadpoint_disable(self, new_state:bool, loadpoint_idx_as_int:int):
        if self._admin_password is None:
            return {"evcc_intg_error": "No admin password set",
                    "evcc_intg_message": "Please update your integration setup"}

        loadpoint_config_data = self._data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_CONFIG, {}).get(EVCCCONF_DEVICE_TYPES.CHARGER.value)
        if loadpoint_config_data is None:
            return {"evcc_intg_error": "No loadpoint config data found",
                    "evcc_intg_message": "Please update your integration setup"}

        loadpoint_list = self._data.get("loadpoints", [])
        if len(loadpoint_list) <= loadpoint_idx_as_int:
            return {"evcc_intg_error": "No loadpoint at specified index",
                    "evcc_intg_message": "Please update your integration setup"}

        a_loadpoint_name = loadpoint_list[loadpoint_idx_as_int].get("name", "@@@evc_integ")
        if a_loadpoint_name == "@@@evc_integ":
            return {"evcc_intg_error": "Loadpoint name is unknown",
                    "evcc_intg_message": "Please update your integration setup"}

        if not a_loadpoint_name.startswith("db:"):
            return {"evcc_intg_error": "Loadpoint not supported",
                    "evcc_intg_message": "Your loadpoint must be configured via evcc UI"}

        the_loadpoint_obj_to_modify = None
        for a_loadpoint_obj in loadpoint_config_data.values():
            if a_loadpoint_name == a_loadpoint_obj.get("name"):
                the_loadpoint_obj_to_modify = dict(a_loadpoint_obj)
                break

        if the_loadpoint_obj_to_modify is None:
            return {"evcc_intg_error": "Loadpoint name is unknown (internal error)",
                    "evcc_intg_message": "Please update your integration setup"}

        # finally setting the new state...
        the_loadpoint_obj_to_modify["disable"]= new_state

        req_url = f"{self.host}/api/config/loadpoints/{the_loadpoint_obj_to_modify.get('id')}"
        r_json = await _do_request(method=self.web_session.put(url=req_url, json=the_loadpoint_obj_to_modify, ssl=False, timeout=static_5sec_timeout))
        # the request will return NO DATA!
        if isinstance(r_json, dict) and len(r_json) == 0:
            return {"result": "OK",
                    "message": "Your evcc server will be restarted in 5 seconds, in another 20 seconds the integration will be reloaded"}

        return {"evcc_intg_error": "unknown error while put request",
               "evcc_intg_message": "Please check the debug log of the integration for details"}

    ##################################################################################
    # EVCC CARD ADDON
    ##################################################################################
    # the following 'evcc_card_read_*' methods serve the on-demand HA websocket-api commands
    # (see 'evcc_card_websocket.py') - unlike 'read_tariff_data()'/'read_sessions_data()'
    # above (which aggregate data for entities and intentionally drop large payloads)
    # these return the raw evcc response to the caller, since the websocket connection has
    # no 16384-byte entity-state limit
    async def evcc_card_read_tariff(self, kind: str) -> dict:
        # CURRENT-UPDATE-STRATEGY is to fetch the data every 15min from the evcc
        # backend... -> this will be triggerd by the websocket message handler by
        # calling _ws_start_async_additional_data_update_task_if_needed()

        # first we check if we already have the tariff data in our storage...
        r_json = None
        if self._data is not None:
            if not ADDITIONAL_ENDPOINTS_DATA_TARIFF in self._data:
                self._data[ADDITIONAL_ENDPOINTS_DATA_TARIFF] = {}

            if kind in self._data[ADDITIONAL_ENDPOINTS_DATA_TARIFF]:
                r_json = self._data[ADDITIONAL_ENDPOINTS_DATA_TARIFF][kind]

        if r_json is None:
            # ok for whatever reason, we have not fetched the tariff data yet... could be
            # that the `kind` is not part of the `request_tariff_keys` (or we did not
            # fetch any tariff data yet) - make sure that we update it in our next cycle
            if kind not in self.request_tariff_keys:
                if not self.request_tariff_endpoints:
                    self.request_tariff_endpoints = True
                self.request_tariff_keys.append(kind)

            # GET /api/tariff/{grid|feedin|solar|planner} -> typically {"rates": [...]}
            base_url = f"{self.host}/api/{EP_TYPE.TARIFF.value}"
            try:
                req = f"{base_url}/{safe_path(kind)}"
            except ValueError as exc:
                _LOGGER.info(f"evcc_card_read_tariff(): Invalid URL path segment or RFC date: {exc}")
                return {}
            _LOGGER.debug(f"GET request: {req}")
            r_json = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_5sec_timeout))
            if self._data is not None and r_json is not None and len(r_json) > 0:
                self._data[ADDITIONAL_ENDPOINTS_DATA_TARIFF][kind] = r_json

        return r_json if isinstance(r_json, dict) else {}

    async def evcc_card_read_sessions_raw(self, year: int = None, month: int = None) -> list:
        # CURRENT-UPDATE-STRATEGY is to fetch the session data just every hour or when the
        # loadpoint charging attribute will switch (kudos @ mkshb (Bastian)
        # -> this will be triggerd by the websocket message handler by
        # calling _ws_start_async_additional_data_update_task_if_needed()

        # first we check if we already have the sessions in our storage...
        if self._data is not None and ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW in self._data:
            r_json = self._data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW]
            session_data_was_fetched = True

        else:
            if self._data is None:
                self._data = {}
            # read_sessions_data() is async and returns (json_resp, was_fetched) - it stores the raw
            # list under ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW in the passed dict, so read it back
            self._data, session_data_was_fetched = await self.read_sessions_data(self._data)
            r_json = self._data.get(ADDITIONAL_ENDPOINTS_DATA_SESSIONS_RAW)

        if not session_data_was_fetched or not isinstance(r_json, list):
            return []

        if year is None and month is None:
            return r_json

        filtered = []
        for a_session in r_json:
            created = a_session.get("created", None)
            if created is not None:
                try:
                    created_date = parser.isoparse(created)
                    if (year is None or created_date.year == year) and (month is None or created_date.month == month):
                        filtered.append(a_session)
                except Exception as err:
                    _LOGGER.info(f"read_sessions_raw(): could not parse 'created' {created} -> {type(err).__name__}: {err}")
        return filtered

    async def evcc_card_read_energy_history(self, params: dict) -> list:
        # evcc writes its energy history once per 15min slot, so an answer stays valid until the
        # next slot has been written: a card that switches back and forth between periods or
        # several cards showing the same period will not reach evcc again. evcc tells us via its
        # websocket when it has written a slot ('historyUpdated', with its first cycle after the slot
        # boundary) - without that key (evcc < 0.311 or no websocket data yet) we fall back to
        # the clock (which can't know when evcc has finished writing the slot)
        current_slot = None
        if self._data is not None:
            current_slot = self._data.get(JSONKEY_HISTORY_UPDATED, None)
        if current_slot is None:
            current_slot = int(time.time() // (15 * 60))

        if self._ENERGY_HISTORY_CACHE_SLOT != current_slot:
            self._ENERGY_HISTORY_CACHE_SLOT = current_slot
            self._energy_history_cache = {}

        cache_key = tuple(sorted(params.items()))
        if cache_key in self._energy_history_cache:
            return self._energy_history_cache[cache_key]

        # GET /api/history/energy?from={rfc3339}&to={rfc3339}&aggregate={15m|hour|day|month}
        #                         [&grouped=true][&group=][&name=][&title=]
        # -> a list of series (one per meter title or per group) with the energy of each slot,
        # evcc answers with 'null' when there is no data for the requested range or filter.
        # The parameters are passed via 'params', so the timestamp offsets ('+01:00') and the
        # titles get url encoded (an unencoded '+' would be read as a blank by evcc)
        req = f"{self.host}/api/history/energy"
        _LOGGER.debug(f"GET request: {req} {params}")
        # evcc sums up the slots in its database on every request, so we allow more time than for
        # the other card requests
        r_json = await _do_request(method=self.web_session.get(url=req, params=params, ssl=False, timeout=static_30sec_timeout))
        if isinstance(r_json, list):
            # a new slot could have been written while we have waited for the answer - then the
            # answer may miss that slot and must not become part of the cache for the new slot
            if self._ENERGY_HISTORY_CACHE_SLOT == current_slot:
                self._energy_history_cache[cache_key] = r_json
            return r_json

        # 'null' (no data), an error answer or no answer at all - nothing is cached here, so the
        # next request of the card will ask evcc again
        return []

    async def evcc_card_read_loadpoint_plan_static_preview(self, lp_idx: str, kind: str, value: str, rfc_date: str) -> dict:
        # here we have no caching strategy... so we must 'hope' the evcc-card will not hammer
        # requests to our bridge

        # GET /api/loadpoints/{idx}/plan/static/preview/{soc|energy}/{value}/{rfc_date}
        # read-only preview - does NOT persist the plan
        base_url = f"{self.host}/api/{EP_TYPE.LOADPOINTS.value}"
        try:
            req = f"{base_url}/{safe_path(lp_idx)}/plan/static/preview/{safe_path(kind)}/{safe_path(value)}/{safe_rfc_date(rfc_date)}"
        except ValueError as exc:
            _LOGGER.info(f"evcc_card_read_loadpoint_plan_static_preview(): Invalid URL path segment or RFC date: {exc}")
            return {}
        _LOGGER.debug(f"GET request: {req}")
        r_json = await _do_request(method=self.web_session.get(url=req, ssl=False, timeout=static_5sec_timeout))
        return r_json if isinstance(r_json, dict) else {}