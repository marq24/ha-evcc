import asyncio
import copy
import logging
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from pathlib import Path
from typing import Any, Final

import aiohttp
from aiohttp import ClientConnectionError
from packaging.version import Version

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_SCAN_INTERVAL, EVENT_HOMEASSISTANT_STARTED, CONF_PASSWORD
from homeassistant.core import HomeAssistant, Event, SupportsResponse, CoreState
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry, config_validation as config_val, device_registry as device_reg
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import DeviceEntry, async_entries_for_config_entry
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.event import async_track_time_interval, async_call_later
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import slugify
try:
    from homeassistant.helpers.typing import Undefined as HA_UNDEFINED  # type: ignore[attr-defined]
except ImportError:
    from homeassistant.helpers.typing import UNDEFINED as HA_UNDEFINED

from custom_components.evcc_intg.pyevcc_ha import EvccApiBridge
from custom_components.evcc_intg.pyevcc_ha.const import (
    TRANSLATIONS,
    JSONKEY_LOADPOINTS,
    JSONKEY_VEHICLES,
    JSONKEY_PLAN,
    JSONKEY_PLANS_DEPRECATED,
    JSONKEY_PLAN_SOC,
    JSONKEY_PLAN_TIME,
    JSONKEY_STATISTICS,
    JSONKEY_STATISTICS_TOTAL,
    JSONKEY_STATISTICS_THISYEAR,
    JSONKEY_STATISTICS_365D,
    JSONKEY_STATISTICS_30D,
    JSONKEY_STAT_CHARGED_KWH,
    JSONKEY_STAT_SOLAR_PERCENTAGE,
    JSONKEY_STAT_SOLAR_KWH_TEMPLATE,
    ADDITIONAL_ENDPOINTS_DATA_TARIFF,
    ADDITIONAL_ENDPOINTS_DATA_SESSIONS,
    SESSIONS_KEY_LOADPOINTS,
    SESSIONS_KEY_VEHICLES,
    ADDITIONAL_ENDPOINTS_DATA_EVCCCONF,
    EVCCCONF_DEVICE_TYPES,
    EVCCCONF_KEY_CONFIG,
    EVCCCONF_KEY_DATA,
    JSONKEY_CIRCUITS,
    EP_TYPE
)
from custom_components.evcc_intg.pyevcc_ha.keys import Tag, camel_to_snake, IS_TRIGGER
from .const import (
    NAME,
    NAME_SHORT,
    DOMAIN,
    MANUFACTURER,
    PLATFORMS,
    STARTUP_MESSAGE,
    SERVICE_SET_LOADPOINT_PLAN,
    SERVICE_SET_VEHICLE_PLAN,
    SERVICE_DEL_LOADPOINT_PLAN,
    SERVICE_DEL_VEHICLE_PLAN,
    SERVICE_ACTIVATE_LOADPOINT,
    SERVICE_DEACTIVATE_LOADPOINT,
    SERVICE_SET_OPTIMIZER_RISK_PROFILE,
    SERVICE_DEL_OPTIMIZER_RISK_PROFILE,
    CONF_INCLUDE_EVCC,
    CONF_USE_WS,
    CONF_EXTENDED_VEHICLE_DATA,
    CONF_EXTENDED_VEHICLE_DATA_INTERVAL,
    CONF_EXTENDED_METER_DATA,
    CONF_EXTENDED_METER_DATA_INTERVAL,
    CONF_PURGE_ALL,
    CONFIG_VERSION,
    CONFIG_MINOR_VERSION,
    EVCC_JSON_KEY_NAME,
    EVCC_JSON_ORIGIN_OBJECT,
)
from .entity import CustomFriendlyNameEntity
from .service import EvccService

_LOGGER: logging.Logger = logging.getLogger(__package__)

WEBSOCKET_WATCHDOG_INTERVAL: Final = timedelta(minutes=5, seconds=1)
DEVICE_REG_CLEANUP_RUNNING = False


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    if config_entry.version < CONFIG_VERSION:
        if config_entry.data is not None and len(config_entry.data) > 0:
            _LOGGER.debug(f"Migrating configuration from version {config_entry.version}.{config_entry.minor_version}")

            if config_entry.options is not None and len(config_entry.options):
                new_data = {**config_entry.data, **config_entry.options}
            else:
                new_data = config_entry.data

            hass.config_entries.async_update_entry(config_entry, data=new_data, options={}, version=CONFIG_VERSION, minor_version=CONFIG_MINOR_VERSION)
            _LOGGER.debug(f"Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")
    return True


async def async_setup(hass: HomeAssistant, config: dict):  # pylint: disable=unused-argument
    """Set up this integration using YAML is not supported."""

    # register our (global) on-demand evcc Card ADDON WebSocket-API commands once - they resolve
    # the target config entry at call time via 'entry_id', so no per-entry coordinator needs to
    # exist here yet. The import is deferred (local) on purpose - 'evcc_card_websocket.py'
    # imports 'EvccDataUpdateCoordinator' from this module, so a top-level import here would be
    # circular.
    from .evcc_card_websocket import async_register_evcc_card_websocket_commands
    async_register_evcc_card_websocket_commands(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    _LOGGER.debug(f"async_setup_entry(): called")

    if DOMAIN not in hass.data:
        the_integration = await async_get_integration(hass, DOMAIN)
        intg_version = the_integration.version if the_integration is not None else "UNKNOWN"
        _LOGGER.info(STARTUP_MESSAGE % intg_version)
        hass.data.setdefault(DOMAIN, {"manifest_version": intg_version})

    # yes - hurray! we can now clean up the device registry...
    purge_all_devices = config_entry.data.get(CONF_PURGE_ALL, False)
    asyncio.create_task(check_device_registry(hass, purge_all_devices, config_entry.entry_id))
    if purge_all_devices:
        # we remove the 'purge_all_devices' flag from the config entry...
        new_data_dict = config_entry.data.copy()
        del new_data_dict[CONF_PURGE_ALL]
        hass.config_entries.async_update_entry(config_entry, data=new_data_dict, options={}, version=CONFIG_VERSION, minor_version=CONFIG_MINOR_VERSION)
        _LOGGER.debug(f"async_setup_entry(): Updated configuration (PURGE_ALL removed): {new_data_dict}")

    # loading a possible existing cookie file (from the .storage so we don't have the need
    # to login to the evcc backend with every startup
    cookie_path = str(Path(hass.config.config_dir).joinpath(STORAGE_DIR, f"cookies_evcc_intg_{config_entry.entry_id}.txt"))

    # ensure that our storage directory exists...
    def prepare_dir():
        os.makedirs(os.path.dirname(cookie_path), exist_ok=True)
    await hass.async_add_executor_job(prepare_dir)

    the_persistent_cookie_jar = aiohttp.CookieJar(unsafe=True)
    if os.path.exists(cookie_path):
        if config_entry.data.get(CONF_PASSWORD):
            try:
                await hass.async_add_executor_job(the_persistent_cookie_jar.load, cookie_path)
                _LOGGER.debug(f"async_setup_entry(): Loaded cookies from file: '{cookie_path}'")
            except Exception as err:
                _LOGGER.info(f"async_setup_entry(): Could not load cookies from {cookie_path}: {type(err).__name__} - {err}")
        else:
            # when there is no password BUT the cookie file still exist... we should delete it!
            def delete_cookie_file():
                os.remove(cookie_path)
            await hass.async_add_executor_job(delete_cookie_file)


    # using the same http client for test and final integration...
    http_session = async_create_clientsession(hass, verify_ssl=False, cookie_jar=the_persistent_cookie_jar)

    # simple check, IF the evcc server is up and running ... raise an 'ConfigEntryNotReady' if
    # the configured backend could not be reached - then let HA deal with an optional retry
    await check_evcc_is_available(http_session, config_entry)

    # ok - when the evcc-server is available we can continue with the init process...
    coordinator = EvccDataUpdateCoordinator(hass, http_session, config_entry, cookie_path)
    coordinator.is_initphase = True
    await coordinator.async_refresh()
    coordinator.is_initphase = False
    if not coordinator.last_update_success or coordinator.data is None or len(coordinator.data) == 0:
        raise ConfigEntryNotReady(f"No data from host: {config_entry.data.get(CONF_HOST, "NOT-CONFIGURED")}")

    else:
        # now we can attempt to initialize our coordinator with the data already read...
        if not await coordinator.read_evcc_config_on_startup(hass):
            _LOGGER.warning(f"async_setup_entry(): coordinator.read_evcc_config_on_startup() was not completed successfully - please enable debug-log option in order to find a posiible root cause.")

        # then we can start the entity registrations...
        hass.data[DOMAIN][config_entry.entry_id] = coordinator
        await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

        # initialize our services - once for the domain, a call selects its evcc
        # instance via 'config_entry_id' (see EvccService)
        if not hass.services.has_service(DOMAIN, SERVICE_SET_LOADPOINT_PLAN):
            evcc_services = EvccService(hass)
            hass.services.async_register(DOMAIN, SERVICE_SET_LOADPOINT_PLAN, evcc_services.set_loadpoint_plan,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_SET_VEHICLE_PLAN, evcc_services.set_vehicle_plan,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_DEL_LOADPOINT_PLAN, evcc_services.del_loadpoint_plan,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_DEL_VEHICLE_PLAN, evcc_services.del_vehicle_plan,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_ACTIVATE_LOADPOINT, evcc_services.activate_loadpoint,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_DEACTIVATE_LOADPOINT, evcc_services.deactivate_loadpoint,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_SET_OPTIMIZER_RISK_PROFILE, evcc_services.set_optimizer_risk_profile,
                                         supports_response=SupportsResponse.OPTIONAL)
            hass.services.async_register(DOMAIN, SERVICE_DEL_OPTIMIZER_RISK_PROFILE, evcc_services.del_optimizer_risk_profile,
                                         supports_response=SupportsResponse.OPTIONAL)

        # If Home Assistant is already in a running state, start the watchdog
        # immediately, else trigger it after Home Assistant has finished starting.
        if coordinator.use_ws:
            if hass.state is CoreState.running:
                _LOGGER.debug(f"async_setup_entry(): starting watchdog INSTANTLY")
                await coordinator.start_watchdog()
            else:
                _LOGGER.debug(f"async_setup_entry(): starting watchdog delayed... (when EVENT_HOMEASSISTANT_STARTED is fired)")
                hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, coordinator.start_watchdog)

        # ok we are done...
        _LOGGER.info(f"async_setup_entry(): completed successfully for entry: {config_entry.entry_id}")
        return True

async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    _LOGGER.debug(f"async_unload_entry(): called for entry: {config_entry.entry_id}")
    unload_ok = await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)

    if unload_ok:
        if DOMAIN in hass.data and config_entry.entry_id in hass.data[DOMAIN]:
            coordinator = hass.data[DOMAIN][config_entry.entry_id]
            coordinator.stop_watchdog()
            coordinator.clear_data()
            try:
                coordinator._http_session.detach()
            except BaseException as ex:
                pass
            hass.data[DOMAIN].pop(config_entry.entry_id)

        # the services serve all evcc instances - remove them only with the last one
        if not any(key != "manifest_version" for key in hass.data.get(DOMAIN, {})):
            hass.services.async_remove(DOMAIN, SERVICE_SET_LOADPOINT_PLAN)
            hass.services.async_remove(DOMAIN, SERVICE_SET_VEHICLE_PLAN)
            hass.services.async_remove(DOMAIN, SERVICE_DEL_LOADPOINT_PLAN)
            hass.services.async_remove(DOMAIN, SERVICE_DEL_VEHICLE_PLAN)
            hass.services.async_remove(DOMAIN, SERVICE_ACTIVATE_LOADPOINT)
            hass.services.async_remove(DOMAIN, SERVICE_DEACTIVATE_LOADPOINT)
            hass.services.async_remove(DOMAIN, SERVICE_SET_OPTIMIZER_RISK_PROFILE)
            hass.services.async_remove(DOMAIN, SERVICE_DEL_OPTIMIZER_RISK_PROFILE)

    return unload_ok


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry) -> bool:
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    # Only handle devices belonging to this integration/config entry
    if hasattr(device_entry, "config_entry_id") and config_entry.entry_id != device_entry.config_entry_id:
        return False

    if not any(identifier[0] == DOMAIN for identifier in device_entry.identifiers):
        return False

    # Do not allow removing the main evcc device manually.
    main_device_id = slugify(f"did_{config_entry.data.get(CONF_HOST)}")
    if (DOMAIN, main_device_id) in device_entry.identifiers:
        return False

    # Allow removing dynamic child devices like vehicles/loadpoints.
    return coordinator is not None


@staticmethod
async def check_evcc_is_available(http_session: aiohttp.ClientSession, config_entry: ConfigEntry) -> None:
    a_host = config_entry.data.get(CONF_HOST, "NOT-CONFIGURED")
    try:
        bridge = EvccApiBridge(host=a_host, web_session=http_session)
        await bridge.is_evcc_available()
        return True

    except BaseException as err:
        raise ConfigEntryNotReady(f"evcc instance '{a_host}' not available (yet) - HA will keep trying") from err


@staticmethod
async def check_device_registry(hass: HomeAssistant, purge_all: bool = False, config_entry_id:str = None) -> None:
    global DEVICE_REG_CLEANUP_RUNNING
    if not DEVICE_REG_CLEANUP_RUNNING:
        DEVICE_REG_CLEANUP_RUNNING = True
        _LOGGER.debug(f"check_device_registry(): check device registry for outdated {DOMAIN} devices...")
        if hass is not None:
            a_device_reg = device_reg.async_get(hass)
            if a_device_reg is not None:
                devices_to_delete = []
                all_domain_devices = []
                for a_config_entry in hass.config_entries.async_entries(DOMAIN):
                    all_domain_devices.extend(async_entries_for_config_entry(a_device_reg, a_config_entry.entry_id))
                for a_device_entry in all_domain_devices:

                    if purge_all and config_entry_id is not None:
                        if config_entry_id in a_device_entry.config_entries:
                            devices_to_delete.append(a_device_entry.id)

                    elif hasattr(a_device_entry, "manufacturer"):
                        manufacturer_value = a_device_entry.manufacturer
                        if not f"{manufacturer_value}".__eq__(MANUFACTURER):
                            _LOGGER.info(f"check_device_registry(): found a OLD {DOMAIN} DeviceEntry: {a_device_entry}")
                            devices_to_delete.append(a_device_entry.id)

                    #elif intg_version != "UNKNOWN":
                    #    if not f"{ident_value}".__contains__(intg_version):
                    #        devices_to_delete.append(a_device_entry.id)

                if len(devices_to_delete) > 0:
                    devices_to_delete = list(dict.fromkeys(devices_to_delete))
                    if purge_all:
                        _LOGGER.info(f"check_device_registry(): CLEAN ALL {DOMAIN} DeviceEntries: {devices_to_delete}")
                    else:
                        _LOGGER.info(f"check_device_registry(): NEED TO DELETE old {DOMAIN} DeviceEntries: {devices_to_delete}")

                    for a_device_entry_id in devices_to_delete:
                        a_device_reg.async_remove_device(device_id=a_device_entry_id)

        DEVICE_REG_CLEANUP_RUNNING = False


class EvccDataUpdateCoordinator(DataUpdateCoordinator):

    def __init__(self, hass: HomeAssistant, http_session: aiohttp.ClientSession, config_entry, cookie_path: str):
        # make sure we to not log the admin_pwd on console...
        log_dict = config_entry.data.copy()
        if CONF_PASSWORD in log_dict:
            log_dict[CONF_PASSWORD] = "********"
        _LOGGER.debug(f"starting evcc_intg for: data:{log_dict}")

        self.name = config_entry.title
        self.use_ws = config_entry.data.get(CONF_USE_WS, True)
        self.is_initphase = False

        lang = hass.config.language.lower()
        if lang in TRANSLATIONS:
            self.lang_map = TRANSLATIONS[lang]
        else:
            self.lang_map = TRANSLATIONS["en"]

        # we need to set the 'config_update_interval_in_seconds' before we init the bridge, cause we need
        # the interval from the coordinator in the bridge (for the config updates)...
        self._update_interval_in_seconds_from_config_entry = config_entry.data.get(CONF_SCAN_INTERVAL, 30)
        self._request_ext_vehicle_data = config_entry.data.get(CONF_EXTENDED_VEHICLE_DATA, False)
        self._request_ext_vehicle_data_interval = config_entry.data.get(CONF_EXTENDED_VEHICLE_DATA_INTERVAL, 3600)
        self._request_ext_meter_data = config_entry.data.get(CONF_EXTENDED_METER_DATA, False)
        self._request_ext_meter_data_interval = config_entry.data.get(CONF_EXTENDED_METER_DATA_INTERVAL, 3600)
        admin_access_pwd = config_entry.data.get(CONF_PASSWORD, None)

        self.bridge = EvccApiBridge(host=config_entry.data.get(CONF_HOST, "NOT-CONFIGURED"),
                                    web_session=http_session,
                                    coordinator=self,
                                    lang=lang,
                                    opt_password=admin_access_pwd,
                                    ext_vehicle_data=self._request_ext_vehicle_data,
                                    ext_meter_data=self._request_ext_meter_data)


        self.include_evcc_prefix = config_entry.data.get(CONF_INCLUDE_EVCC, False)

        # we want some sort of unique identifier that can be selected by the user
        # during the initial configuration phase
        self._system_id = slugify(config_entry.title)

        # config_entry required to be able to launch watchdog in config_entry context
        self._config_entry = config_entry

        self.evcc_tz:ZoneInfo = None

        # attribute creation
        self._cost_type = None
        self._currency = "€"
        self._device_info_dict = {}
        self._device_info_show_ws_state = False
        self._circuit = {}
        self._loadpoint = {}
        self._vehicle = {}

        # actually the _config_entities data should contain the 'same'
        # as the '_circuit', '_loadpoint' and '_vehicle' data, but it's
        # all used in the api/config section that requires admin password.
        # so for now we keep this config data separate from our core
        # configuration entries
        self._config_entities = {}
        self._version_data = None
        # a parseable version info for evcc
        self._evcc_version:Version = None
        self._grid_data_as_object = False
        self._battery_data_as_object = False
        self._watchdog = None
        self._ws_start_task = None

        # a global store for entities that we must manipulate later on...
        self.select_entities_dict = {}

        # just for internal usage...
        self._http_session = http_session
        self._cookie_path_on_fs = cookie_path

        # for restart_tasks...
        self._restart_evcc_and_integration_task = None

        # some evcc features require a sponsor token - currently this
        # only affects the 'optimizer' feature, but in the future here
        # in this integration...
        self._is_evcc_sponsorship_active = False

        # some entities of the integration require admin access to the
        # evcc backend - we need to check if the user has set a password
        self._support_admin_only_entities = admin_access_pwd is not None and len(admin_access_pwd) > 0

        # when we use the websocket we need to call the super constructor without update_interval...
        if self.use_ws:
            super().__init__(hass, _LOGGER, name=DOMAIN)
        else:
            super().__init__(hass, _LOGGER, name=DOMAIN,
                             update_interval=timedelta(seconds=self._update_interval_in_seconds_from_config_entry))

    # Callable[[Event], Any]
    def __call__(self, evt: Event) -> bool:
        _LOGGER.debug(f"Event arrived: {evt}")
        return True

    async def call_later_update_device_registry(self, now:Any):
        _LOGGER.debug(f"call_later_update_device_registry(): called with '{now}'")
        if self._device_info_show_ws_state:
            if self.hass is not None:
                a_device_reg = device_reg.async_get(self.hass)
                if a_device_reg is not None:
                    if hasattr(a_device_reg, "async_get_device_by_identifier"):
                        device = a_device_reg.async_get_device_by_identifier(identifier=next(iter(self._device_info_dict["identifiers"])), config_entry_id=self.config_entry.entry_id)
                    else:
                        device = a_device_reg.async_get_device(identifiers=self._device_info_dict["identifiers"])

                    if device:
                        _LOGGER.info(f"call_later_update_device_registry(): device registry update triggered for device {device.name}")
                        if self.bridge.ws_connected and self.bridge.ws_check_last_update():
                            f_model = f"{self.lang_map.get("ws_connected", "WebSocket connected:")} ✅"
                        else:
                            f_model = f"{self.lang_map.get("ws_connected", "WebSocket connected:")} ⛔"

                        a_device_reg.async_update_device(
                            device.id,
                            model=f_model
                        )

    async def save_cookies(self):
        """Save cookies to file."""
        if self._cookie_path_on_fs is None:
            _LOGGER.info(f"save_cookies(): Failed to save cookies to fs - no 'self._cookie_path_on_fs' is set")
            return
        try:
            await self.hass.async_add_executor_job(self._http_session.cookie_jar.save, self._cookie_path_on_fs)
            _LOGGER.debug(f"save_cookies(): Saved cookies to file: '{self._cookie_path_on_fs}'")
        except Exception as err:
            _LOGGER.info(f"save_cookies(): Failed to save cookies to {self.cookie_path}: {type(err).__name__} - {err}")

    async def start_watchdog(self, event=None):
        """Start websocket watchdog."""
        await self._async_watchdog_check()
        self._watchdog = async_track_time_interval(
            self.hass,
            self._async_watchdog_check,
            WEBSOCKET_WATCHDOG_INTERVAL,
        )

    def stop_watchdog(self):
        if hasattr(self, "_watchdog") and self._watchdog is not None:
            self._watchdog()
            async_call_later(self.hass, 5, self.call_later_update_device_registry)

    def _check_for_ws_task_and_cancel_if_running(self):
        if self._ws_start_task is not None and not self._ws_start_task.done():
            _LOGGER.debug(f"Watchdog: websocket connect task is still running - canceling it...")
            try:
                canceled = self._ws_start_task.cancel()
                _LOGGER.debug(f"Watchdog: websocket connect task was CANCELED? {canceled}")
            except BaseException as ex:
                _LOGGER.info(f"Watchdog: websocket connect task cancel failed: {type(ex).__name__} - {ex}")
            self._ws_start_task = None

    async def _async_watchdog_check(self, *_):
        """Reconnect the websocket if it fails."""
        if len(self._device_info_dict) == 0:
            # when 'self._device_info_dict' is still {}, then the integration was started, but the
            # evcc server was not yet available and the read_evcc_config_on_startup function was
            # not called yet...
            _LOGGER.info(f"Watchdog: Integration not READY - no device info available yet")
        else:
            if not self.bridge.ws_connected:
                _LOGGER.info(f"Watchdog: websocket connect required")
                self._check_for_ws_task_and_cancel_if_running()
                self._ws_start_task = self._config_entry.async_create_background_task(self.hass, self.bridge.connect_ws(), "ws_connection")
                if self._ws_start_task is not None:
                    _LOGGER.debug(f"Watchdog: task created {self._ws_start_task.get_coro()}")
                    async_call_later(self.hass, 10, self.call_later_update_device_registry)
            else:
                _LOGGER.debug(f"Watchdog: websocket is connected")
                if not self.bridge.ws_check_last_update():
                    self._check_for_ws_task_and_cancel_if_running()
                    async_call_later(self.hass, 5, self.call_later_update_device_registry)
                else:
                    pass
                    # move any time related checks directly into the websocket handler... (so we check with
                    # every new data arrival, of some additional senso data should be requested)...

    def clear_data(self):
        _LOGGER.debug(f"clear_data called...")
        self.bridge.clear_data()
        self.data.clear()

    def skipp_adding_entity(self, a_tag: Tag, a_type: str, logging_key: str):
        if a_tag.require_sponsorship and not self._is_evcc_sponsorship_active:
            _LOGGER.debug(f"{a_type} skipping tag '{logging_key}' since it requires an active evcc sponsorship but it is not active")
            return True

        if a_tag.require_admin_access and not self._support_admin_only_entities:
            _LOGGER.debug(f"{a_type} skipping tag '{logging_key}' since it requires admin access to the evcc backend but no admin password is configured")
            return True

        return False

    def is_evcc_version_or_higher(self, other:Version):
        if self._evcc_version is not None and other is not None:
            return self._evcc_version >= other
        else:
            _LOGGER.debug(f"isEvccVersionOrHigher() was called but NO '_evcc_version' is present - return True by default")
            return True

    async def read_evcc_config_on_startup(self, hass: HomeAssistant):
        # we will fetch the config from evcc:
        # b) vehicles
        # a) how many loadpoints
        # c) load point configuration (like 1/3 phase options)
        if self.bridge._data is None or (len(self.bridge._data) == 0 or Tag.VERSION.json_key not in self.bridge._data or JSONKEY_LOADPOINTS not in self.bridge._data or JSONKEY_VEHICLES not in self.bridge._data):
            await self.bridge.read_all_data()

        initdata = self.bridge._data

        if initdata is None or len(initdata) == 0:
            _LOGGER.warning("read_evcc_config_on_startup(): could not init evcc_intg - no data available from evcc!")
            return False

        if Tag.VERSION.json_key in initdata:
            self._version_data = initdata[Tag.VERSION.json_key]
        else:
            self._version_data = "UNKNOWN"

        # just logging the access level during the startup...
        if self._support_admin_only_entities:
            _LOGGER.debug(f"Admin API access is available - some additional entities will be created")
        else:
            _LOGGER.debug(f"Admin API access is not available - some optional entities will not be created")

        if "sponsor" in initdata:
            sponsor_status_obj = initdata.get("sponsor", {}).get("status", {})
            if len(sponsor_status_obj) > 0 and "token" in sponsor_status_obj:
                if len(sponsor_status_obj.get("token", "")) > 0:
                    expire_datetime = self._convert_time(sponsor_status_obj.get("expiresAt", None))
                    if expire_datetime is not None:
                        if expire_datetime >= datetime.now(timezone.utc):
                            _LOGGER.debug(f"read_evcc_config_on_startup(): an active evcc sponsorship detected")
                            self._is_evcc_sponsorship_active = True
                            self.bridge._is_evcc_sponsorship_active = True
                        else:
                            _LOGGER.info(f"read_evcc_config_on_startup(): evcc sponsorship EXPIRED at {expire_datetime} - no active sponsorship detected")

        if "timezone" in initdata:
            raw_tz_info = initdata["timezone"]
            try:
                self.evcc_tz = await hass.async_add_executor_job(ZoneInfo, raw_tz_info.strip())
            except ZoneInfoNotFoundError:
                _LOGGER.info(f"read_evcc_config_on_startup(): could not parse ZoneInfo from timezone attribute: '{raw_tz_info}'")
                self.evcc_tz = None

        # Something I just learned - the 'identifiers' is a LIST of keys which are used to identify one device...
        # E.g., if the identifiers contain just the 'domain', then all instances (config_entries) will be shown
        # together in the device registry... [which just sucks!]
        # Please note that the identifiers object must be a (...)
        # for the 'unique_device_id' we will use the initial specified HOST/IP (if it is later overwritten with
        # a changed host, we're going still use the initial one)
        unique_device_id = slugify(f"did_{self._config_entry.data.get(CONF_HOST)}")
        self._device_info_dict = {
            "identifiers": {(DOMAIN, unique_device_id)},
            "manufacturer": MANUFACTURER,
            "name": f"{NAME} [{self._system_id}]",
            "sw_version": f"{self._version_data}",
            "model": None
        }

        # IF we have a evcc-admin password in our configuration, we can also take the config from the
        # bridge to the coordinator... [not so sure what we will do, when this configuration will not
        # match our "default" loadpoint & vehicle config... ?!]
        if self._config_entry.data.get(CONF_PASSWORD):
            self._config_entities = initdata.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_CONFIG, {})
            if len(self._config_entities) == 0:
                _LOGGER.debug(f"read_evcc_config_on_startup(): no configuration entities found")

        # init our circuits data... [this is a JSON DICT]
        if JSONKEY_CIRCUITS in initdata:
            for a_evcc_circuit_name in initdata[JSONKEY_CIRCUITS]:
                a_circuit_object = initdata[JSONKEY_CIRCUITS][a_evcc_circuit_name]
                self._circuit[a_evcc_circuit_name] = {
                    EVCC_JSON_KEY_NAME: a_evcc_circuit_name,
                    EVCC_JSON_ORIGIN_OBJECT: a_circuit_object
                }
        else:
            _LOGGER.debug(f"read_evcc_config_on_startup(): NO 'circuits' found [{JSONKEY_CIRCUITS}] in the evcc data: {initdata}")

        # init our vehicles data... [this is a JSON DICT]
        if JSONKEY_VEHICLES in initdata:
            for a_evcc_veh_name in initdata[JSONKEY_VEHICLES]:
                a_vehicle_object = initdata[JSONKEY_VEHICLES][a_evcc_veh_name]

                # we must remove all possible ':' chars (like from 'db:12' - since HA can't handle them
                # in the translation keys - be careful with this self._vehicle dict keys!
                # self._vehicle[a_evcc_veh_name.replace(':', '_')] = {
                self._vehicle[a_evcc_veh_name] = {
                    EVCC_JSON_KEY_NAME: a_evcc_veh_name,
                    EVCC_JSON_ORIGIN_OBJECT: a_vehicle_object,
                    "name": a_vehicle_object["title"],
                    "id": slugify(a_vehicle_object["title"]),
                    "capacity": a_vehicle_object["capacity"] if "capacity" in a_vehicle_object else None,
                    "minSoc": a_vehicle_object["minSoc"] if "minSoc" in a_vehicle_object else None,
                    "limitSoc": a_vehicle_object["limitSoc"] if "limitSoc" in a_vehicle_object else None
                }
        else:
            _LOGGER.warning(f"read_evcc_config_on_startup(): NO 'vehicles' found [{JSONKEY_VEHICLES}] in the evcc data: {initdata}")

        # init our loadpoints data... [but this is a LIST in JSON!!!]
        api_index = 1
        if JSONKEY_LOADPOINTS in initdata:
            for a_loadpoint_object in initdata[JSONKEY_LOADPOINTS]:

                # introduced with 0.314.1 Loadpoints can be disabled now!
                is_disabled = False
                if "disabled" in a_loadpoint_object:
                    is_disabled = a_loadpoint_object["disabled"]

                single_phase_only = False
                if "chargerSinglePhase" in a_loadpoint_object:
                    single_phase_only = a_loadpoint_object["chargerSinglePhase"]

                phase_switching_supported = False
                if "chargerPhases1p3p" in a_loadpoint_object:
                    phase_switching_supported = a_loadpoint_object["chargerPhases1p3p"]
                elif "chargerPhaseSwitching" in a_loadpoint_object:
                    phase_switching_supported = a_loadpoint_object["chargerPhaseSwitching"]

                # we need to check if the charger is a heater or not...
                # effective_limit_soc, vehicle_soc, effective_plan_soc and others
                # currently only used in sensor.py
                is_heating = False
                if "chargerFeatureHeating" in a_loadpoint_object:
                    is_heating = a_loadpoint_object["chargerFeatureHeating"]

                is_integrated = False
                if "chargerFeatureIntegratedDevice" in a_loadpoint_object:
                    is_integrated = a_loadpoint_object["chargerFeatureIntegratedDevice"]

                # since 0.310.0 no MIN+PV mode + no MAX_CURRENT for 'SwitchDevice'
                is_switch_device = False
                if "chargerFeatureSwitchDevice" in a_loadpoint_object:
                    is_switch_device = a_loadpoint_object["chargerFeatureSwitchDevice"]

                # since https://github.com/evcc-io/evcc/pull/32490
                # looks like we have different names for the modes - and also a new
                # 'feature'...
                is_always_charge_present = False
                if "alwaysCharge" in a_loadpoint_object:
                    is_always_charge_present = True

                self._loadpoint[f"{api_index}"] = {
                    EVCC_JSON_KEY_NAME: f"{api_index}",
                    EVCC_JSON_ORIGIN_OBJECT: a_loadpoint_object,
                    "name": a_loadpoint_object.get("title", f"unknown-{api_index}"),
                    "id": slugify(a_loadpoint_object.get("title", f"unknown-{api_index}")),
                    "is_disabled": is_disabled,
                    "has_phase_auto_option": phase_switching_supported,
                    "only_single_phase": single_phase_only,
                    "is_heating": is_heating,
                    "is_integrated": is_integrated,
                    "is_switch_device": is_switch_device,
                    "is_always_charge_present": is_always_charge_present,
                    "vehicle_key": a_loadpoint_object.get("vehicleName", None)
                }

                api_index += 1
        else:
            _LOGGER.warning(f"read_evcc_config_on_startup(): NO 'loadpoints' found [{JSONKEY_LOADPOINTS}] in the evcc data: {initdata}")

        if "smartCostType" in initdata:
            self._cost_type = initdata["smartCostType"]
        else:
            self._cost_type = "co2"

        if "currency" in initdata:
            self._currency = initdata["currency"]
            if self._currency == "EUR":
                self._currency = "€"

        # need to read the initial evcc version information (and truncate possible nightly build tags)
        _version_info, _version_info_raw = EvccApiBridge.read_version(initdata)
        if _version_info is not None and len(_version_info) > 0:
            try:
                self._evcc_version = Version(_version_info)
            except BaseException as exc:
                _LOGGER.info(f"read_evcc_config_on_startup(): [1] Exception when trying handle _version_info: '{_version_info}' | raw version: '{_version_info_raw}'")

        # here we have an issue, when there is no grid data
        # available (or is no object) at system start....
        if "grid" in initdata and initdata["grid"] is not None and isinstance(initdata["grid"], (dict, list)):
            grid_obj = initdata["grid"]
            if ("power"     in grid_obj or
                "currents"  in grid_obj or
                "energy"    in grid_obj or
                "powers"    in grid_obj):
                self._grid_data_as_object = True
        elif self._evcc_version is not None:
            if self._evcc_version >= Version("0.133.0"):
                self._grid_data_as_object = True

        # we must check, if the battery is just a ARRAY... or if it's a OBJECT
        if "battery" in initdata and initdata["battery"] is not None and isinstance(initdata["battery"], (dict, list)):
            batt_obj = initdata["battery"]
            if ("power"     in batt_obj or
                "capacity"  in batt_obj or
                "soc"       in batt_obj or
                "devices"   in batt_obj):
                self._battery_data_as_object = True
        elif _version_info is not None and len(_version_info) > 0:
            try:
                # since evcc 0.301 the battery data is an object...
                if Version(_version_info) >= Version("0.301.0"):
                    self._battery_data_as_object = True

            except BaseException as exc:
                _LOGGER.info(f"read_evcc_config_on_startup(): [2] Exception when trying handle _version_info: '{_version_info}' | raw version: '{_version_info_raw}'")



        # enable the additional tariff endpoints...
        try:
            if _version_info is not None and len(_version_info) > 0:
                _LOGGER.debug(f"check for tariff endpoints... {_version_info}")
                if Version(_version_info) >= Version("0.200.0"):
                    request_tariff_keys = []

                    # we must check, if the tariff entities are enabled...
                    if hass is not None:
                        registry = entity_registry.async_get(hass)
                        if registry is not None:
                            for a_tag in [Tag.TARIFF_API_GRID, Tag.TARIFF_API_SOLAR, Tag.TARIFF_API_FEEDIN, Tag.TARIFF_API_PLANNER]:
                                entity_id = f"sensor.{self._system_id}_{a_tag.entity_key}".lower()
                                a_entity = registry.async_get(entity_id)
                                if a_entity is not None and a_entity.disabled_by is None:
                                    _LOGGER.info(f"***** QUERY_{a_tag.json_key.upper()} ********")
                                    request_tariff_keys.append(a_tag.json_key)

                    if len(request_tariff_keys) > 0:
                        self.bridge.enable_tariff_endpoints(request_tariff_keys)
                        # make sure, that the tariff data is up-to-date...
                        await self.bridge.read_all_data(request_all=False, request_tariffs=True)
            # else:
            #     _LOGGER.debug(f"no version available... {initdata}")
            #     for a_key in initdata:
            #         _LOGGER.error(f"key: {a_key}")
        except BaseException as exc:
            _LOGGER.info(f"read_evcc_config_on_startup(): Exception when trying to query tariff endpoints - _version_info: '{_version_info}' | raw version: '{_version_info_raw}' - {type(exc).__name__} - {exc}")

        _LOGGER.debug(f"read_evcc_config_on_startup(): Use Websocket: {self.use_ws} (already started? {self.bridge.ws_connected}) LPs: {len(self._loadpoint)}, VEHs: {len(self._vehicle)}, CONFs: {len(self._config_entities)}, CT: '{self._cost_type}', CUR: '{self._currency}', GridAsObject: {self._grid_data_as_object}, BatteryAsObject: {self._battery_data_as_object}")
        return True

    async def _async_update_data(self) -> dict:
        """Update data via library."""
        try:
            if self.bridge.ws_connected:
                _LOGGER.debug("_async_update_data called (but websocket is active - no data will be requested!)")
                return self.bridge._data
            else:
                should_call_update = True
                if not self.is_initphase:
                    # if websocket connection is not established yet, but cause of the configured
                    # integration update interval we migt run into some sort of race condition, where
                    # the coorinator already request the "next" update...
                    if self.use_ws:
                        if self.bridge._ws_LAST_UPDATE == -1:
                            if len(self.bridge._data) > 0:
                                should_call_update = False
                                _LOGGER.info(f"_async_update_data(): skipping cause the use of websocket is configured, but we have not read yet a message from the socket yet - but we have bridge 'data' already - we are probably still in the init phase")
                            else:
                                _LOGGER.warning(f"_async_update_data(): websocket is configured, but not started yet - but we also don't have any 'data' from the bridge?!")

                if should_call_update:
                    _LOGGER.debug(f"_async_update_data called")
                    result = await self.bridge.read_all_data()
                    if result is not None:
                        _LOGGER.debug(f"number of fields after query: {len(result)}")
                    return result
                else:
                    return self.bridge._data

        except UpdateFailed as exception:
            _LOGGER.warning(f"UpdateFailed: {exception}")
            raise UpdateFailed() from exception
        except ClientConnectionError as exception:
            _LOGGER.warning(f"UpdateFailed cause of ClientConnectionError: {exception}")
            raise UpdateFailed() from exception
        except Exception as other:
            _LOGGER.warning(f"UpdateFailed unexpected: {type(other)} - {other}")
            raise UpdateFailed() from other

    def read_tag(self, a_tag: Tag, idx: int = None, evcc_internal_id:str = None):
        ret = None
        if self.data is not None:
            if a_tag.type == EP_TYPE.LOADPOINTS:
                ret = self.read_tag_loadpoint(a_tag=a_tag, loadpoint_idx=idx)
                # quick hack for subtype support
                if isinstance(ret, dict) and a_tag.subtype is not None:
                    ret = ret.get(a_tag.subtype, ret)

            elif a_tag.type == EP_TYPE.VEHICLES:
                ret = self.read_tag_vehicle_int(a_tag=a_tag, loadpoint_idx=idx, vehicle_id=evcc_internal_id)
                # quick hack for subtype support
                if isinstance(ret, dict) and a_tag.subtype is not None:
                    ret = ret.get(a_tag.subtype, ret)

            # in the case of circuits, the 'idx' is not a int - it is a str and this
            # str is the key in the circuits dict...
            elif a_tag.type == EP_TYPE.CIRCUITS and idx is not None:
                circuit_data = self.data.get(JSONKEY_CIRCUITS, {}).get(idx, {})
                ret = circuit_data.get(a_tag.json_key, None) if a_tag.json_key in circuit_data else None

            elif a_tag.type == EP_TYPE.SITE:
                # this must be done generally... not only for the SITE tag...
                if a_tag.json_key in self.data:
                    ret = self.data[a_tag.json_key]

                elif a_tag.json_key_alias is not None and a_tag.json_key_alias in self.data:
                    ret = self.data[a_tag.json_key_alias]

                elif a_tag.subtype is not None and a_tag.subtype in self.data:
                    a_obj = self.data[a_tag.subtype]
                    if isinstance(a_obj, dict) and len(a_obj) > 0:
                        if a_tag.json_key in a_obj:
                            ret = a_obj[a_tag.json_key]
                        elif a_tag.json_key_alias is not None and a_tag.json_key_alias in a_obj:
                            ret = a_obj[a_tag.json_key_alias]

                # special name-patching for BATTERYMODE... thanks!
                if a_tag == Tag.BATTERYMODE:
                    # since HA can't show a custom name for "unknown" - we must patch the return value
                    # in the UI...
                    if ret == "unknown":
                        ret = "evccunknown"

                    # requirement for evcc 0.320.0: to be compatible with older evcc versions, where the BATTERYMODE will
                    # report just 'hold' and not ('holddischarge'), so we 'patch' 'hold' to 'holddischarge'
                    # (and the version compare is not required - only when we write the check is required)
                    # if self.is_evcc_version_or_higher(Version("0.320.0")) == False:
                    elif ret == "hold":
                        ret = "holddischarge"

            elif a_tag.type == EP_TYPE.EVOPT:
                ret = self.data.get(EP_TYPE.EVOPT.value, {}).get(a_tag.json_key, None)

            elif a_tag.type == EP_TYPE.STATISTICS:
                ret = self.read_tag_statistics(a_tag=a_tag)

            elif a_tag.type == EP_TYPE.TARIFF:
                ret = self.read_tag_tariff(a_tag=a_tag)

            elif a_tag.type == EP_TYPE.EVCCCONF:
                ret = self.read_tag_configuration(a_tag=a_tag, config_device_identifier=None)

        # _LOGGER.debug(f"read from {tag.key} [@idx {idx}] -> {ret}")
        return ret

    def read_tag_configuration(self, a_tag: Tag, config_device_identifier: str):
        if config_device_identifier is None:
            return None

        device_data = self.data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_DATA, {})
        if len(device_data) == 0:
            return None

        return device_data.get(a_tag.subtype, {}).get(config_device_identifier.lower(), {}).get(a_tag.json_key, {}).get("value")

    def read_tag_tariff(self, a_tag: Tag):
        if ADDITIONAL_ENDPOINTS_DATA_TARIFF in self.data:
            if a_tag.json_key in self.data[ADDITIONAL_ENDPOINTS_DATA_TARIFF]:
                return self.data[ADDITIONAL_ENDPOINTS_DATA_TARIFF][a_tag.json_key]
            elif a_tag.json_key_alias is not None and a_tag.json_key_alias in self.data[ADDITIONAL_ENDPOINTS_DATA_TARIFF]:
                return self.data[ADDITIONAL_ENDPOINTS_DATA_TARIFF][a_tag.json_key_alias]

    def read_tag_sessions(self, a_tag: Tag, additional_key: str = None):
        if ADDITIONAL_ENDPOINTS_DATA_SESSIONS in self.data:
            if a_tag == Tag.CHARGING_SESSIONS:
                return self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS]
            elif a_tag == Tag.CHARGING_SESSIONS_VEHICLES and SESSIONS_KEY_VEHICLES in self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS]:
                return self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][SESSIONS_KEY_VEHICLES]
            elif a_tag == Tag.CHARGING_SESSIONS_LOADPOINTS and SESSIONS_KEY_LOADPOINTS in self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS]:
                return self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][SESSIONS_KEY_LOADPOINTS]

            elif a_tag.subtype is not None and a_tag.subtype in self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS]:
                # vehicles or loadpoints sub-tag ?
                a_dict = self.data[ADDITIONAL_ENDPOINTS_DATA_SESSIONS][a_tag.subtype]
                if additional_key is not None and additional_key in a_dict:
                    return a_dict[additional_key].get(a_tag.json_key, None)
                else:
                    return a_dict.get(a_tag.json_key, None)

    def read_tag_statistics(self, a_tag: Tag):
        if JSONKEY_STATISTICS in self.data:
            if a_tag.subtype in self.data[JSONKEY_STATISTICS]:
                period_data = self.data[JSONKEY_STATISTICS][a_tag.subtype]
                if a_tag.json_key == JSONKEY_STAT_SOLAR_KWH_TEMPLATE:
                    charged = period_data.get(JSONKEY_STAT_CHARGED_KWH, 0) or 0
                    solar_pct = period_data.get(JSONKEY_STAT_SOLAR_PERCENTAGE, 0) or 0
                    return round(float(charged) * float(solar_pct) / 100.0, 4)
                if a_tag.json_key in period_data:
                    return period_data[a_tag.json_key]
                elif a_tag.json_key_alias is not None and a_tag.json_key_alias in period_data:
                    return period_data[a_tag.json_key_alias]

    def read_tag_loadpoint(self, a_tag: Tag, loadpoint_idx: int = None):
        if self.data is None or JSONKEY_LOADPOINTS not in self.data:
            return None

        if loadpoint_idx is not None and len(self.data[JSONKEY_LOADPOINTS]) > loadpoint_idx - 1:
            # if tag == Tag.CHARGECURRENTS:
            #    _LOGGER.error(f"valA? {self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1]}")
            #    _LOGGER.error(f"valB? {self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1][tag.key]}")

            value = None
            if a_tag.json_key in self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1]:
                value = self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1][a_tag.json_key]
            elif a_tag.json_key_alias is not None and a_tag.json_key_alias in self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1]:
                value = self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1][a_tag.json_key_alias]

            if value is not None:
                if a_tag == Tag.PLANTIME or a_tag == Tag.EFFECTIVEPLANTIME:
                    value = self._convert_time(value)

                elif a_tag == Tag.PLANPROJECTEDSTART or a_tag == Tag.PLANPROJECTEDEND:
                    # the API already return a ISO 8601 'date' here - but we need to convert it to a datetime object
                    # so that it then can be finally converted by the default Sensor to a ISO 8601 date...
                    value = self._convert_time(value)

                elif a_tag == Tag.PVREMAINING:
                    # the API just return seconds here - but we need to convert it to a datetime object so actually
                    # the value is 'now' + seconds...
                    if value != 0:
                        value = datetime.now(timezone.utc) + timedelta(seconds=value)
                    else:
                        value = None

                return value

    def read_tag_vehicle_int(self, a_tag: Tag, loadpoint_idx: int = None, vehicle_id: str = None):
        if vehicle_id is None or len(vehicle_id) == 0:
            if len(self.data) > 0 and JSONKEY_LOADPOINTS in self.data and loadpoint_idx is not None:
                try:
                    if len(self.data[JSONKEY_LOADPOINTS]) > loadpoint_idx - 1:
                        if Tag.LP_VEHICLENAME.json_key in self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1]:
                            vehicle_id = self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1][Tag.LP_VEHICLENAME.json_key]
                        else:
                            _LOGGER.debug(f"read_tag_vehicle_int: {Tag.LP_VEHICLENAME.json_key} not in {self.data[JSONKEY_LOADPOINTS][loadpoint_idx - 1]} for: {loadpoint_idx}")
                    else:
                        _LOGGER.debug(f"read_tag_vehicle_int: len of 'loadpoints' {len(self.data[JSONKEY_LOADPOINTS])} - requesting: {loadpoint_idx}")

                except Exception as err:
                    _LOGGER.info(f"read_tag_vehicle_int: could not find a connected vehicle at loadpoint: {loadpoint_idx}")

        if vehicle_id is not None:
            if len(vehicle_id) > 0:
                return self.read_tag_vehicle_str(a_tag=a_tag, vehicle_id=vehicle_id)
            else:
                # NO logging of empty vehicleName's -> since this just means no vehicle connected to
                # the loadpoint...
                pass
        else:
            _LOGGER.debug(f"read_tag_vehicle_int: vehicle_id is None for: lp_idx:{loadpoint_idx} | veh_id: {vehicle_id}")

        return None

    def read_tag_vehicle_str(self, a_tag: Tag, vehicle_id: str):
        if self.data is None or JSONKEY_VEHICLES not in self.data:
            return None

        is_veh_PLANSSOC = a_tag == Tag.VEHICLEPLANSOC
        is_veh_PLANSTIME = a_tag == Tag.VEHICLEPLANTIME
        if is_veh_PLANSSOC or is_veh_PLANSTIME:
            if vehicle_id not in self.data[JSONKEY_VEHICLES]:
                return {}

            # yes this is really a hack! [at a certain point the API just returned 'plan' and 'plans' have been removed] ?!
            if JSONKEY_PLAN in self.data[JSONKEY_VEHICLES][vehicle_id] and len(self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLAN]) > 0:
                if is_veh_PLANSSOC and JSONKEY_PLAN_SOC in self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLAN]:
                    value = self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLAN][JSONKEY_PLAN_SOC]
                    return str(int(value))  # float(int(value))/100
                elif is_veh_PLANSTIME and JSONKEY_PLAN_TIME in self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLAN]:
                    return self._convert_time(self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLAN][JSONKEY_PLAN_TIME])

            elif JSONKEY_PLANS_DEPRECATED in self.data[JSONKEY_VEHICLES][vehicle_id] and len(self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLANS_DEPRECATED]) > 0:
                if is_veh_PLANSSOC and JSONKEY_PLAN_SOC in self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLANS_DEPRECATED][0]:
                    value = self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLANS_DEPRECATED][0][JSONKEY_PLAN_SOC]
                    return str(int(value))  # float(int(value))/100
                elif is_veh_PLANSTIME and JSONKEY_PLAN_TIME in self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLANS_DEPRECATED][0]:
                    return self._convert_time(self.data[JSONKEY_VEHICLES][vehicle_id][JSONKEY_PLANS_DEPRECATED][0][JSONKEY_PLAN_TIME])
            else:
                return {}

        elif a_tag in [Tag.VEHICLEREPEATINGPLAN002, Tag.VEHICLEREPEATINGPLAN003, Tag.VEHICLEREPEATINGPLAN004,
                       Tag.VEHICLEREPEATINGPLAN005, Tag.VEHICLEREPEATINGPLAN006, Tag.VEHICLEREPEATINGPLAN007,
                       Tag.VEHICLEREPEATINGPLAN008, Tag.VEHICLEREPEATINGPLAN009, Tag.VEHICLEREPEATINGPLAN010]:

            if vehicle_id not in self.data[JSONKEY_VEHICLES]:
                return {}

            # The key difference is when [] is used:
            # `get("repeatingPlans", []) uses [] only if the key is missing.`
            # while
            # `get("repeatingPlans") or []` uses [] if the key is missing or the value is any falsy value (None,
            # False, 0, "", [], etc.).
            # So if "repeatingPlans" exists but is None (or another falsy non-list), the first line keeps that value,
            # while the second line converts it to [].
            data_obj = self.data[JSONKEY_VEHICLES][vehicle_id].get("repeatingPlans") or []
            data_len = len(data_obj)
            if a_tag == Tag.VEHICLEREPEATINGPLAN002 and data_len > 0:
                return data_obj[0]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN003 and data_len > 1:
                return data_obj[1]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN004 and data_len > 2:
                return data_obj[2]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN005 and data_len > 3:
                return data_obj[3]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN006 and data_len > 4:
                return data_obj[4]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN007 and data_len > 5:
                return data_obj[5]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN008 and data_len > 6:
                return data_obj[6]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN009 and data_len > 7:
                return data_obj[7]
            elif a_tag == Tag.VEHICLEREPEATINGPLAN010 and data_len > 8:
                return data_obj[8]
            else:
                return {}
        else:
            if vehicle_id not in self.data[JSONKEY_VEHICLES]:
                return "0"

            # the "default" vehicle data reading code...
            if a_tag.json_key in self.data[JSONKEY_VEHICLES][vehicle_id]:
                return self.data[JSONKEY_VEHICLES][vehicle_id][a_tag.json_key]
            elif a_tag.json_key_alias is not None and a_tag.json_key_alias in self.data[JSONKEY_VEHICLES][vehicle_id]:
                return self.data[JSONKEY_VEHICLES][vehicle_id][a_tag.json_key_alias]
            else:
                return "0"


    async def async_write_plan(self, vehicle_name:str, loadpoint_idx: str, soc_or_energy: str, rfc_date: str, precondition: int | None = None):
        if vehicle_name is not None and loadpoint_idx is None:
            return await self.bridge.write_vehicle_plan(vehicle_id=vehicle_name, soc=soc_or_energy, rfc_date=rfc_date, precondition=precondition)
        else:
            return await self.bridge.write_loadpoint_plan(idx=loadpoint_idx, energy=soc_or_energy, rfc_date=rfc_date)

    async def async_delete_plan(self, vehicle_name:str, loadpoint_idx: str):
        if vehicle_name is not None and loadpoint_idx is None:
            return await self.bridge.write_vehicle_plan(vehicle_id=vehicle_name, soc=None, rfc_date=None, precondition=-1)
        else:
            return await self.bridge.write_loadpoint_plan(idx=loadpoint_idx, energy=None, rfc_date=None)

    async def async_deactivate_loadpoint(self, new_state: bool, loadpoint_idx_as_int: int = -1):
        # 1. we will set the new loadpoint state
        # 2. we must trigger an evcc restart...
        # 3. we must trigger an integration restart...
        if loadpoint_idx_as_int > -1:
            response_obj = await self.bridge.loadpoint_disable(new_state, loadpoint_idx_as_int)
            if isinstance(response_obj, dict):
                # are there any config errors?
                if "evcc_intg_error" in response_obj or "evcc_intg_message" in response_obj:
                    _LOGGER.debug(f"async_loadpoint_set_state(): not executed cause {response_obj}")
                    return response_obj

                # if not we can proceed with the restart...
                async def _async_delayed_restart():
                    # wait 5 sec with the evcc restart
                    await asyncio.sleep(5)
                    _LOGGER.info("async_loadpoint_set_state(): RESTART EVCC-SERVER NOW!")
                    await self.bridge.press_tag(Tag.EVCC_SHUTDOWN, IS_TRIGGER, -1)

                    # 2. then wait another 20 sec (total 25 sec) and restart the integration
                    await asyncio.sleep(20)
                    _LOGGER.info("async_loadpoint_set_state(): RESTART INTEGRATION NOW!")
                    try:
                        await self.hass.config_entries.async_reload(self._config_entry.entry_id)
                    except Exception as exc:
                        _LOGGER.error(f"async_loadpoint_set_state(): failed to reload config entry: {type(exc).__name__} - {exc}")

                if self._restart_evcc_and_integration_task is not None and not self._restart_task.done():
                    self._restart_evcc_and_integration_task.cancel()
                self._restart_evcc_and_integration_task = self.hass.async_create_task(_async_delayed_restart())

            return response_obj
        else:
            return {"evcc_intg_error": "No loadpoint index provided",
                    "evcc_intg_message": "WFT?!"}

    async def async_press_tag(self, a_tag: Tag, value, idx: str = None, entity: Entity = None):
        result_success, payload = await self.bridge.press_tag(a_tag, value, idx)
        _LOGGER.debug(f"async_press_tag(): press result: {result_success} - {payload}")

        if a_tag == Tag.EVCC_SHUTDOWN:
            if result_success:
                _LOGGER.info(f"async_press_tag(): EVCC shutdown initiated successfully... we need to reschedule a reconnect!")
                self.stop_watchdog()
                self.bridge.clear_data(clear_evcc_data=False)
                async_call_later(self.hass, 15, self.start_watchdog)
            else:
                _LOGGER.info(f"async_press_tag(): EVCC shutdown failed with result: {result_success} - {payload}")
        else:
            if entity is not None and not self.bridge.ws_connected:
                entity.async_schedule_update_ha_state(force_refresh=True)

        return result_success

    async def async_write_tag(self, a_tag: Tag, value, the_entity: Entity = None) -> dict:
        """Update single data"""
        idx_str: str = the_entity.lp_idx if the_entity is not None and hasattr(the_entity, "lp_idx") else None
        evcc_internal_id: str = the_entity.evcc_internal_id if the_entity is not None and hasattr(the_entity, "evcc_internal_id") else None

        # we need to patch the value '0 or 1' into the complete 'repeatingPlans' array!
        # AKA this really SUCKS!
        if a_tag.type == EP_TYPE.VEHICLES and a_tag in [Tag.VEHICLEREPEATINGPLAN002,
                                                        Tag.VEHICLEREPEATINGPLAN003, Tag.VEHICLEREPEATINGPLAN004,
                                                        Tag.VEHICLEREPEATINGPLAN005, Tag.VEHICLEREPEATINGPLAN006,
                                                        Tag.VEHICLEREPEATINGPLAN007, Tag.VEHICLEREPEATINGPLAN008,
                                                        Tag.VEHICLEREPEATINGPLAN009, Tag.VEHICLEREPEATINGPLAN010]:

            if self.data is not None and evcc_internal_id in self.data[EP_TYPE.VEHICLES.value]:
                data_obj = self.data[EP_TYPE.VEHICLES.value][evcc_internal_id]
                if data_obj.get("repeatingPlans"):
                    post_data = copy.deepcopy(data_obj["repeatingPlans"])
                    post_data_len = len(post_data)
                    new_state = str(value) == "1"
                    if a_tag == Tag.VEHICLEREPEATINGPLAN002 and post_data_len > 0:
                        post_data[0][Tag.VEHICLEREPEATINGPLAN002.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN003 and post_data_len > 1:
                        post_data[1][Tag.VEHICLEREPEATINGPLAN003.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN004 and post_data_len > 2:
                        post_data[2][Tag.VEHICLEREPEATINGPLAN004.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN005 and post_data_len > 3:
                        post_data[3][Tag.VEHICLEREPEATINGPLAN005.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN006 and post_data_len > 4:
                        post_data[4][Tag.VEHICLEREPEATINGPLAN006.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN007 and post_data_len > 5:
                        post_data[5][Tag.VEHICLEREPEATINGPLAN007.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN008 and post_data_len > 6:
                        post_data[6][Tag.VEHICLEREPEATINGPLAN008.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN009 and post_data_len > 7:
                        post_data[7][Tag.VEHICLEREPEATINGPLAN009.json_key] = new_state
                    elif a_tag == Tag.VEHICLEREPEATINGPLAN010 and post_data_len > 8:
                        post_data[8][Tag.VEHICLEREPEATINGPLAN010.json_key] = new_state
                    else:
                        post_data = value

                    # finally setting the resulting post data as value...
                    value = post_data

        # special name-patching for BATTERYMODE... thanks!
        if a_tag == Tag.BATTERYMODE and value is not None:

            # since HA can't show a custom name for "unknown" - we must patch the return value
            # in the UI...
            if value == "evccunknown":
                value = "unknown"

            # requirement before evcc 0.320.0
            # 'holddischarge' value has to be written as 'hold'
            elif value == 'holddischarge':
                if self.is_evcc_version_or_higher(Version("0.320.0")) == False:
                    value = "hold"

        result_success, payload = await self.bridge.write_tag(a_tag, value, idx_str, evcc_internal_id)
        _LOGGER.debug(f"async_write_tag(): write result: {result_success} - {payload}")

        if not self.bridge.ws_connected:
            if result_success:
                # IMH0 it's quite tricky to patch the self.data object here... but we try!
                # 2026/05/15: actually patching the self.data object should not be required anylonger
                # when the websocket connection is in use - since with the websocket connection the
                # updated evcc data will/should be instantly populated into our HA integration...
                if a_tag.type == EP_TYPE.SITE:
                    if a_tag.json_key in self.data:
                        self.data[a_tag.json_key] = value

                elif a_tag.type == EP_TYPE.LOADPOINTS:
                    if self.data is None or JSONKEY_LOADPOINTS not in self.data:
                        _LOGGER.debug(f"{a_tag} no data update handling for {EP_TYPE.LOADPOINTS.value} since there is no lp data yet - let websocket handle it")
                    elif idx_str is not None:
                        idx = int(idx_str)
                        if len(self.data[JSONKEY_LOADPOINTS]) > idx - 1:
                            lp_data_at_index = self.data[JSONKEY_LOADPOINTS][idx - 1]
                            if a_tag.json_key in lp_data_at_index:
                                if a_tag.subtype is not None and isinstance(lp_data_at_index[a_tag.json_key], dict):
                                    lp_data_at_index[a_tag.json_key][a_tag.subtype] = value
                                else:
                                    lp_data_at_index[a_tag.json_key] = value

                elif a_tag.type == EP_TYPE.VEHICLES:
                    # TODO ?!
                    _LOGGER.debug(f"{a_tag} no data update handling for {EP_TYPE.VEHICLES.value} implemented yet - let websocket handle it")
                    pass

            if the_entity is not None:
                _LOGGER.debug(f"schedule update...")
                the_entity.async_schedule_update_ha_state(force_refresh=True)

        return result_success

    @staticmethod
    def _convert_time(value):
        if value is not None:
            value = str(value)
            if len(value) > 0:
                if "0001-01-01T00:00:00Z" == value:
                    return None

                return datetime.fromisoformat(value)

            return None
        else:
            return None

    @staticmethod
    def _convert_time_old(value: str):
        if value is not None and len(value) > 0:
            if "0001-01-01T00:00:00Z" == value:
                return None

            # we need to convert UTC in local time
            value = value.replace("Z", "+00:00")
            if ".000" in value:
                dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
            else:
                dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
            value = dt.astimezone().isoformat(sep=" ", timespec="minutes")
            return value.split("+")[0]
        else:
            return None

    @property
    def system_id(self) -> str:
        return self._system_id

    @property
    def currency(self) -> str:
        return self._currency

    @property
    def device_info_dict(self) -> dict:
        return self._device_info_dict

    def device_info_dict_for_loadpoint(self, addon: str, is_lp_disabled: bool | None= False) -> dict:
        # check also 'read_evcc_config_on_startup' where we create the default device_info_dict
        unique_device_id = slugify(f"did_{self._config_entry.data.get(CONF_HOST)}_{addon}")
        a_device_info_dict = {
            "identifiers": {(DOMAIN, unique_device_id)},
            "manufacturer": MANUFACTURER,
            "name": f"{NAME_SHORT} - {self.lang_map["device_name_loadpoint"]} {addon} [{self._system_id}]{self.lang_map["disabled_loadpoint"] if is_lp_disabled else ""}",
            "model": f"{self.lang_map["device_name_loadpoint"]} {addon} [{self._system_id}]",
            "sw_version": f"{self._version_data}"
        }
        return a_device_info_dict

    def device_info_dict_for_vehicle(self, addon: str) -> dict:
        # check also 'read_evcc_config_on_startup' where we create the default device_info_dict
        unique_device_id = slugify(f"did_{self._config_entry.data.get(CONF_HOST)}_{addon}")
        a_device_info_dict = {
            "identifiers": {(DOMAIN, unique_device_id)},
            "manufacturer": MANUFACTURER,
            "name": f"{NAME_SHORT} - {self.lang_map["device_name_vehicle"]} {addon} [{self._system_id}]",
            "model": f"{self.lang_map["device_name_vehicle"]} {addon} [{self._system_id}]",
            "sw_version": f"{self._version_data}"
        }
        return a_device_info_dict

    def device_info_dict_for_circuit(self, addon: str) -> dict:
        # check also 'read_evcc_config_on_startup' where we create the default device_info_dict
        unique_device_id = slugify(f"did_{self._config_entry.data.get(CONF_HOST)}_{addon}")
        a_device_info_dict = {
            "identifiers": {(DOMAIN, unique_device_id)},
            "manufacturer": MANUFACTURER,
            "name": f"{NAME_SHORT} - {self.lang_map["device_name_circuit"]} {addon} [{self._system_id}]",
            "model": f"{self.lang_map["device_name_circuit"]} {addon} [{self._system_id}]",
            "sw_version": f"{self._version_data}"
        }
        return a_device_info_dict

    def device_info_dict_for_meter(self, addon: str) -> dict:
        # check also 'read_evcc_config_on_startup' where we create the default device_info_dict
        unique_device_id = slugify(f"did_{self._config_entry.data.get(CONF_HOST)}_{addon}")
        device_name_meter_trans_key = "device_name_meter"
        if self.data is not None:
            meter_config_data = self.data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_CONFIG, {}).get(EVCCCONF_DEVICE_TYPES.METER.value, {})
            if meter_config_data is not None and addon in meter_config_data and meter_config_data[addon] is not None and len(str(meter_config_data[addon])) > 0:
                device_name_meter_trans_key = f"device_name_meter_{meter_config_data[addon].lower()}"
                if device_name_meter_trans_key not in self.lang_map:
                    _LOGGER.warning(f"device_name_meter_trans_key '{device_name_meter_trans_key}' (for type '{addon}') not found in lang_map - please report this issue to the developer: The key '{device_name_meter_trans_key}' must be added to the static const.py translations - TIA")
                    # using our default name as FALLBACK
                    device_name_meter_trans_key = "device_name_meter"

        a_device_info_dict = {
            "identifiers": {(DOMAIN, unique_device_id)},
            "manufacturer": MANUFACTURER,
            "name": f"{NAME_SHORT} - {self.lang_map[device_name_meter_trans_key]} {addon} [{self._system_id}]",
            "model": f"{self.lang_map[device_name_meter_trans_key]} {addon} [{self._system_id}]",
            "sw_version": f"{self._version_data}"
        }
        return a_device_info_dict

    @property
    def grid_data_as_object(self) -> bool:
        return self._grid_data_as_object

    @property
    def battery_data_as_object(self) -> bool:
        return self._battery_data_as_object

class EvccBaseEntity(CustomFriendlyNameEntity):
    _attr_has_entity_name = True
    _attr_name_addon = None

    def __init__(self, entity_type:str, coordinator: EvccDataUpdateCoordinator, description: EntityDescription) -> None:
        super().__init__(coordinator)
        self.tag = description.tag if hasattr(description, "tag") else None
        self.lp_idx = description.lp_idx if hasattr(description, "lp_idx") else None
        self.evcc_internal_id = description.evcc_internal_id if hasattr(description, "evcc_internal_id") else None
        self._attr_name_addon = description.name_addon if hasattr(description, "name_addon") else None

        if hasattr(description, "translation_key") and description.translation_key is not None:
            self._attr_translation_key = description.translation_key.lower()
        else:
            self._attr_translation_key = description.key.lower()


        if hasattr(description, "native_unit_of_measurement") and description.native_unit_of_measurement is not None:
            if "@@@" in description.native_unit_of_measurement:
                description = replace(
                    description,
                    native_unit_of_measurement = description.native_unit_of_measurement.replace("@@@", coordinator.currency)
                )

        self.entity_description = description
        self.coordinator = coordinator
        self.entity_id = f"{entity_type}.{self.coordinator.system_id}_{camel_to_snake(description.key)}".lower()

    def _name_internal(self, device_class_name: str | None, platform_translations: dict[str, Any], ) -> str | None:
        tmp = super()._name_internal(device_class_name, platform_translations)
        if tmp is not None and "@@@" in tmp:
            tmp = tmp.replace("@@@", self.coordinator.currency)
        if self._attr_name_addon is not None:
            return f"{self._attr_name_addon} {tmp}"
        else:
            return tmp

    @property
    def device_info(self) -> dict:
        is_lp_disabled = None
        if self.lp_idx is not None and str(self.lp_idx) in self.coordinator._loadpoint:
            is_lp_disabled = self.coordinator._loadpoint[str(self.lp_idx)]["is_disabled"]

        if self._attr_name_addon is not None:
            if self.tag.type == EP_TYPE.EVCCCONF:
                if self.tag.subtype == EVCCCONF_DEVICE_TYPES.VEHICLE.value:
                    return self.coordinator.device_info_dict_for_vehicle(self._attr_name_addon)
                # elif self.tag.subtype == EVCCCONF_DEVICE_TYPES.CIRCUIT.value:
                #     return self.coordinator.device_info_dict_for_circuit(self._attr_name_addon)
                elif self.tag.subtype == EVCCCONF_DEVICE_TYPES.METER.value:
                    return self.coordinator.device_info_dict_for_meter(self._attr_name_addon)

            # if self.tag.type is EP_TYPE.CIRCUITS:
            #     return self.coordinator.device_info_dict_for_circuit(self._attr_name_addon)

            if self.tag.type == EP_TYPE.SESSIONS and self.tag.subtype is not None:
                if self.tag.subtype == SESSIONS_KEY_LOADPOINTS:
                    return self.coordinator.device_info_dict_for_loadpoint(self._attr_name_addon, is_lp_disabled=is_lp_disabled)

                elif self.tag.subtype == SESSIONS_KEY_VEHICLES:
                    return self.coordinator.device_info_dict_for_vehicle(self._attr_name_addon)

            # hardcoded vehicle device for the repeating plan TAGs...
            if self.tag in [Tag.VEHICLEREPEATINGPLAN002, Tag.VEHICLEREPEATINGPLAN003, Tag.VEHICLEREPEATINGPLAN004,
                            Tag.VEHICLEREPEATINGPLAN005, Tag.VEHICLEREPEATINGPLAN006, Tag.VEHICLEREPEATINGPLAN007,
                            Tag.VEHICLEREPEATINGPLAN008, Tag.VEHICLEREPEATINGPLAN009, Tag.VEHICLEREPEATINGPLAN010]:
                return self.coordinator.device_info_dict_for_vehicle(self._attr_name_addon)

            # all other sensors with a _attr_name_addon (except CIRCUITS) must be loadpoint data...
            if self.tag.type is not EP_TYPE.CIRCUITS:
                return self.coordinator.device_info_dict_for_loadpoint(self._attr_name_addon, is_lp_disabled=is_lp_disabled)

        # only the main/site device information should show the connection status of a
        # possible existing websocket connection
        self.coordinator._device_info_show_ws_state = self.coordinator.use_ws
        return self.coordinator.device_info_dict

    @property
    def available(self):
        """Return True if entity is available."""
        base_val = self.coordinator.last_update_success and self.coordinator.data is not None and len(self.coordinator.data) > 0
        if base_val and self.tag.available_rule is not None:
            a_rule = self.tag.available_rule
            try:
                return str(self.coordinator.read_tag(a_rule.tag, self.lp_idx)).upper() in a_rule.valid_values_uc
            except BaseException as ex:
                _LOGGER.debug(f"available(): {self.tag} caused: {type(ex).__name__} - {ex}")

        return base_val

    @property
    def unique_id(self):
        """Return a unique ID to use for this entity."""
        return f"{DOMAIN}.{self.entity_id.split('.')[1]}".lower()

    def _friendly_name_internal(self) -> str | None:
        """Return the friendly name.
        If has_entity_name is False, this returns self.name
        If has_entity_name is True, this returns device.name + self.name
        """
        name = self.name
        if name is HA_UNDEFINED:
            name = None

        if not self.has_entity_name or not (device_entry := self.device_entry):
            return name

        device_name = device_entry.name_by_user or device_entry.name
        if name is None and self.use_device_name:
            if self.coordinator.include_evcc_prefix:
                return f"[evcc] {device_name}"
            else:
                return device_name

        # check if there is a user specified entity name (overwritten)
        if registry_entry := self.registry_entry:
            if registry_entry.has_entity_name and registry_entry.name is not None:
                name = registry_entry.name

        if self.coordinator.include_evcc_prefix:
            return f"[evcc] {name}"
        else:
            return name
