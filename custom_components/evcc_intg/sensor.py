import asyncio
import logging
from dataclasses import replace
from datetime import datetime, timezone
from numbers import Number

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from custom_components.evcc_intg.pyevcc_ha.const import (
    JSONKEY_EVOPT_RES_BATTERIES_AINDEX_CHARGED_TOTAL,
    JSONKEY_EVOPT_RES_BATTERIES_AINDEX_CHARGING_POWER,
    JSONKEY_EVOPT_RES_BATTERIES_AINDEX_DISCHARGING_POWER,
    JSONKEY_EVOPT_DETAILS_BATTERYDETAILS,
    JSONKEY_EVOPT_DETAILS_TIMESTAMP,
    ADDITIONAL_ENDPOINTS_DATA_EVCCCONF,
    EP_TYPE,
    FORECAST_CONTENT,
    SESSIONS_KEY_TOTAL,
    EVCCCONF_KEY_CONFIG,
    EVCCCONF_DEVICE_TYPES,
    EVCCCONF_KEY_DATA,
    BATTERY_CONTENT
)
from custom_components.evcc_intg.pyevcc_ha.keys import Tag, camel_to_snake
from . import EvccDataUpdateCoordinator, EvccBaseEntity
from .const import (
    DOMAIN,
    SENSOR_ENTITIES,
    SENSOR_ENTITIES_GRID_AS_PREFIX,
    SENSOR_ENTITIES_GRID_AS_OBJECT,
    SENSOR_ENTITIES_BATTERY_AS_PREFIX,
    SENSOR_ENTITIES_BATTERY_AS_OBJECT,
    SENSOR_ENTITIES_PER_LOADPOINT,
    SENSOR_ENTITIES_PER_VEHICLE,
    SENSOR_ENTITIES_PER_CIRCUIT,
    SENSOR_ENTITIES_PER_METER,
    TAG_TO_CONTENT_KEY,
    ExtSensorEntityDescription
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, add_entity_cb: AddEntitiesCallback):
    _LOGGER.debug("SENSOR async_setup_entry()")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]

    configuration_data_available = False
    if len(coordinator.data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {})) > 0:
        configuration_data_available = True

    entities = []
    entries_to_check = {}
    the_sensors_list = SENSOR_ENTITIES

    # we need to check if the grid data (power & currents) is available as a separate object...
    # or if it's still part of the main/site object (as gridPower, gridCurrents)
    if coordinator.grid_data_as_object:
        _LOGGER.debug("SENSOR async_setup_entry(): evcc 'grid' data is available in separate object")
        the_sensors_list = the_sensors_list + SENSOR_ENTITIES_GRID_AS_OBJECT
    else:
        _LOGGER.debug("SENSOR async_setup_entry(): evcc 'grid' as prefix")
        the_sensors_list = the_sensors_list + SENSOR_ENTITIES_GRID_AS_PREFIX

    # additionally, the battery sensors can be either with prefix (at least till
    # evcc 0.209.7), or as a separate 'battery' object
    if coordinator.battery_data_as_object:
        _LOGGER.debug("SENSOR async_setup_entry(): evcc 'battery' data is available in separate object")
        the_sensors_list = the_sensors_list + SENSOR_ENTITIES_BATTERY_AS_OBJECT
    else:
        _LOGGER.debug("SENSOR async_setup_entry(): evcc 'battery' as prefix")
        the_sensors_list = the_sensors_list + SENSOR_ENTITIES_BATTERY_AS_PREFIX

    # finally creating all the Sensors, based on the descriptions
    for description in the_sensors_list:
        if coordinator.skipp_adding_entity(description.tag, "SENSOR", f"{description.tag}"):
            continue

        # enable all CONFIGURATION entities if config-data is available
        if configuration_data_available and description.tag.type == EP_TYPE.EVCCCONF:
            if not description.entity_registry_enabled_default:
                description = replace(
                    description,
                    entity_registry_enabled_default = True
                )

        entity = EvccSensor(coordinator, description)
        entities.append(entity)

    # loadpoint sensors...
    multi_loadpoint_config = len(coordinator._loadpoint) > 1
    for a_lp_key in coordinator._loadpoint:
        load_point_config = coordinator._loadpoint[a_lp_key]
        if load_point_config["is_disabled"]:
            _LOGGER.debug(f"SENSOR skipping loadpoint {a_lp_key} since it is disabled")
            continue
        lp_api_index = int(a_lp_key)
        lp_id_addon = load_point_config["id"]
        lp_name_addon = load_point_config["name"]
        lp_has_phase_auto_option = load_point_config["has_phase_auto_option"]
        lp_is_heating = load_point_config["is_heating"]
        lp_is_integrated = load_point_config["is_integrated"]
        lp_is_switch_device = load_point_config["is_switch_device"]
        lp_is_always_charge_present = load_point_config["is_always_charge_present"]
        lp_is_single_phase_only = load_point_config["only_single_phase"]

        for a_stub in SENSOR_ENTITIES_PER_LOADPOINT:
            if not lp_is_integrated or a_stub.integrated_supported:
                if coordinator.skipp_adding_entity(a_stub.tag, "SENSOR", f"{a_stub.tag}-{a_lp_key}"):
                    continue

                force_enable_by_default = configuration_data_available and a_stub.tag.type == EP_TYPE.EVCCCONF
                # well - a hack to show any heating related loadpoints with temperature units...
                # note: this will not change the label (that still show 'SOC')
                force_celsius = lp_is_heating  and (
                        a_stub.tag == Tag.EFFECTIVEPLANSOC or
                        a_stub.tag == Tag.EFFECTIVELIMITSOC or
                        a_stub.tag == Tag.LP_VEHICLESOC or
                        a_stub.tag == Tag.LP_VEHICLELIMITSOC or
                        a_stub.tag == Tag.VEHICLEMINSOC or
                        a_stub.tag == Tag.VEHICLELIMITSOC or
                        a_stub.tag == Tag.VEHICLEPLANSOC)

                # only when the json_idx has a length of 1 we must patch our key & translation_key
                patch_keys = a_stub.json_idx is not None and len(a_stub.json_idx) == 1
                the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key

                description = ExtSensorEntityDescription(
                    tag=a_stub.tag,
                    lp_idx=lp_api_index,
                    key=f"{lp_id_addon}_{the_key}" if not patch_keys else f"{lp_id_addon}_{the_key}_{a_stub.json_idx[0]}",
                    translation_key=the_key if not patch_keys else f"{the_key}_{a_stub.json_idx[0]}",
                    name_addon=lp_name_addon if multi_loadpoint_config else None,
                    icon=a_stub.icon,
                    device_class=SensorDeviceClass.TEMPERATURE if force_celsius else a_stub.device_class,
                    unit_of_measurement=UnitOfTemperature.CELSIUS if force_celsius else a_stub.unit_of_measurement,
                    entity_category=a_stub.entity_category,
                    entity_registry_enabled_default=True if force_enable_by_default else a_stub.entity_registry_enabled_default,
                    is_lp_integrated_device=lp_is_integrated,

                    # the entity type specific values...
                    state_class=a_stub.state_class,
                    native_unit_of_measurement=UnitOfTemperature.CELSIUS if force_celsius else a_stub.native_unit_of_measurement,
                    suggested_display_precision=a_stub.suggested_display_precision,
                    json_idx=a_stub.json_idx,
                    factor=a_stub.factor,
                    lookup=a_stub.lookup,
                    ignore_zero=a_stub.ignore_zero
                )

                # if it's a lookup value, we just patch the translation key...
                if a_stub.lookup is not None:
                    description = replace(
                        description,
                        key = f"{description.key}_value",
                        translation_key = f"{description.translation_key}_value"
                    )

                # for charging session sensor we must patch some additional stuff...
                if a_stub.tag.type == EP_TYPE.SESSIONS:
                    if a_stub.tag.entity_key is not None:
                        description = replace(
                            description,
                            key = f"cstotal_{description.key}",
                            translation_key = a_stub.tag.entity_key,
                            name_addon = lp_name_addon if multi_loadpoint_config else None,
                            sessions_key = lp_name_addon,
                        )

                entity = EvccSensor(coordinator, description)
                entities.append(entity)

    # vehicle sensors...
    multi_vehicle_config = multi_loadpoint_config or len(coordinator._vehicle) > 1
    for a_vehicle_key in coordinator._vehicle:
        a_vehicle_obj = coordinator._vehicle[a_vehicle_key]
        veh_id_addon = a_vehicle_obj["id"]
        veh_name_addon = a_vehicle_obj["name"]

        for a_stub in SENSOR_ENTITIES_PER_VEHICLE:
            if configuration_data_available and a_stub.tag.type == EP_TYPE.EVCCCONF and not coordinator._request_ext_vehicle_data:
                _LOGGER.debug(f"Skipping EVCCCONF sensor {a_stub.tag} for vehicle {veh_name_addon} due to _request_ext_vehicle_data = FALSE")
                continue

            if coordinator.skipp_adding_entity(a_stub.tag, "SENSOR", f"{a_stub.tag}-{a_vehicle_key}"):
                continue

            force_enable_by_default = configuration_data_available and a_stub.tag.type == EP_TYPE.EVCCCONF
            # only when the json_idx has a length of 1, we must patch our key & translation_key
            patch_keys = a_stub.json_idx is not None and len(a_stub.json_idx) == 1
            the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key

            description = ExtSensorEntityDescription(
                tag=a_stub.tag,
                key=f"{veh_id_addon}_{the_key}" if not patch_keys else f"{veh_id_addon}_{the_key}_{a_stub.json_idx[0]}",
                translation_key=the_key if not patch_keys else f"{the_key}_{a_stub.json_idx[0]}",
                evcc_internal_id=a_vehicle_key,
                name_addon=veh_name_addon if multi_vehicle_config else None,
                icon=a_stub.icon,
                device_class=a_stub.device_class,
                unit_of_measurement=a_stub.unit_of_measurement,
                entity_category=a_stub.entity_category,
                entity_registry_enabled_default=True if force_enable_by_default else a_stub.entity_registry_enabled_default,

                # the entity type specific values...
                state_class=a_stub.state_class,
                native_unit_of_measurement=a_stub.native_unit_of_measurement,
                suggested_display_precision=a_stub.suggested_display_precision,
                json_idx=a_stub.json_idx,
                factor=a_stub.factor,
                lookup=a_stub.lookup,
                ignore_zero=a_stub.ignore_zero
            )

            # if it's a lookup value, we just patch the translation key...
            if a_stub.lookup is not None:
                description = replace(
                    description,
                    key = f"{description.key}_value",
                    translation_key = f"{description.translation_key}_value"
                )

            # for charging session sensor we must patch some additional stuff...
            if a_stub.tag.type == EP_TYPE.SESSIONS:
                if a_stub.tag.entity_key is not None:
                    description = replace(
                        description,
                        key = f"cstotal_{description.key}",
                        translation_key = a_stub.tag.entity_key,
                        name_addon = veh_name_addon,
                        sessions_key = veh_name_addon,
                    )

            entity = EvccSensor(coordinator, description)
            entities.append(entity)

    # the additional circuit entities...
    if coordinator._circuit is not None and len(coordinator._circuit) > 0:
        for a_circuit_key in coordinator._circuit:
            # a_circuit_config = coordinator._circuit[a_circuit_key]
            for a_stub in SENSOR_ENTITIES_PER_CIRCUIT:
                if a_stub.integrated_supported:
                    if coordinator.skipp_adding_entity(a_stub.tag, "SENSOR", f"{a_stub.tag}-{a_circuit_key}"):
                        continue

                    force_enable_by_default = configuration_data_available and a_stub.tag.type == EP_TYPE.EVCCCONF
                    the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
                    description = ExtSensorEntityDescription(
                        tag=a_stub.tag,
                        key=f"{a_circuit_key}_{the_key}",
                        translation_key=the_key,
                        lp_idx=a_circuit_key,
                        name_addon=f"'{a_circuit_key.upper()}'",
                        icon=a_stub.icon,
                        entity_category=a_stub.entity_category,
                        entity_registry_enabled_default=True if force_enable_by_default else a_stub.entity_registry_enabled_default,

                        # the entity type specific values...
                        state_class=a_stub.state_class,
                        native_unit_of_measurement=a_stub.native_unit_of_measurement,
                        suggested_display_precision=a_stub.suggested_display_precision,
                        json_idx=a_stub.json_idx,
                        factor=a_stub.factor,
                        lookup=a_stub.lookup,
                        ignore_zero=a_stub.ignore_zero
                    )

                    entity = EvccSensor(coordinator, description)
                    entities.append(entity)

    # the additional meter entities (from the configuration)
    if configuration_data_available and coordinator._request_ext_meter_data:
        meter_data = coordinator.data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_CONFIG, {}).get(EVCCCONF_DEVICE_TYPES.METER.value, {})
        for a_meter_key in meter_data:
            for a_stub in SENSOR_ENTITIES_PER_METER:
                if coordinator.skipp_adding_entity(a_stub.tag, "SENSOR", f"{a_stub.tag}-{a_meter_key}"):
                    continue

                #value = coordinator.read_tag_configuration(a_stub.tag, a_meter_key)
                #if value is not None:
                    # _LOGGER.debug(f"{a_stub.tag.entity_key} for meter '{a_meter_key}' -> {value}")
                patch_keys = a_stub.json_idx is not None and len(a_stub.json_idx) == 1
                the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key

                description = ExtSensorEntityDescription(
                    tag=a_stub.tag,
                    key=f"{a_meter_key}_{the_key}" if not patch_keys else f"{a_meter_key}_{the_key}_{a_stub.json_idx[0]}",
                    translation_key=the_key if not patch_keys else f"{the_key}_{a_stub.json_idx[0]}",
                    evcc_internal_id=a_meter_key,
                    name_addon=f"'{a_meter_key.upper()}'",
                    icon=a_stub.icon,
                    device_class=a_stub.device_class,
                    unit_of_measurement=a_stub.unit_of_measurement,
                    entity_category=a_stub.entity_category,
                    entity_registry_enabled_default=True,

                    # the entity type specific values...
                    state_class=a_stub.state_class,
                    native_unit_of_measurement=a_stub.native_unit_of_measurement,
                    suggested_display_precision=a_stub.suggested_display_precision,
                    json_idx=a_stub.json_idx,
                    factor=a_stub.factor,
                    lookup=a_stub.lookup,
                    ignore_zero=a_stub.ignore_zero
                )
                entity = EvccSensor(coordinator, description)
                entities.append(entity)
                entries_to_check[entity.entity_id] = {
                    "tag": description.tag,
                    "evcc_internal_id": description.evcc_internal_id,
                    "description_key": description.key
                }

    add_entity_cb(entities)

    async def _check_for_entities_to_enabled():
        if len(entries_to_check) == 0:
            _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): no entries to check - exiting")
            return

        _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): Launched... (pause now for 2 minutes)")
        try:
            await asyncio.sleep(120)
            _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): Wakeup (after 2 minutes) - reset CONFIG_LAST_UPDATE")
            await coordinator.bridge.force_config_update()

            need_to_wait = True
            check_run_counter = 0
            while check_run_counter < 11 and need_to_wait:
                check_run_counter += 1
                meter_devices_data = coordinator.data.get(ADDITIONAL_ENDPOINTS_DATA_EVCCCONF, {}).get(EVCCCONF_KEY_DATA, {}).get(EVCCCONF_DEVICE_TYPES.METER.value)
                if meter_devices_data is not None:
                    avail_data_count = 0
                    for a_meter_device_id, a_meter_object in meter_devices_data.items():
                        a_meter_device_has_error = False
                        for a_key, a_value in a_meter_object.items():
                            if isinstance(a_value, dict):
                                error_val = a_value.get("error")
                                if error_val is not None and len(error_val) > 0:
                                    a_meter_device_has_error = True
                                    break
                            else:
                                _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): {a_meter_device_id} - {a_meter_object} VALUE IS NO DICT ?! key: {a_key} - value:{a_value}")
                        if not a_meter_device_has_error:
                            avail_data_count +=1

                    if avail_data_count == len(meter_devices_data):
                        need_to_wait = False

                if need_to_wait:
                    _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): No meters data found (or they are marked with 'errors'), waiting another 30 seconds... {meter_devices_data}")
                    await coordinator.bridge.force_config_update()
                    await asyncio.sleep(30)

            _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): Will finally start now... {meter_devices_data}")
            registry = er.async_get(hass)
            if registry is not None:
                for a_entity_id in entries_to_check:
                    a_entity_data = entries_to_check[a_entity_id]
                    value = coordinator.read_tag_configuration(a_entity_data["tag"], a_entity_data["evcc_internal_id"])
                    #_LOGGER.debug(f"_check_for_entities_to_enabled(): {a_entity_data["description_key"]}: {value}")
                    entry = registry.async_get(a_entity_id)
                    if entry is not None:
                        if value is None:
                            if entry.disabled_by is None:
                                _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): DISABLING entity {a_entity_id} due to missing data from evcc")
                                registry.async_update_entity(
                                    a_entity_id,
                                    disabled_by=er.RegistryEntryDisabler.INTEGRATION
                                )
                        else:
                            if entry.disabled_by == er.RegistryEntryDisabler.INTEGRATION:
                                _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): ENABLE entity {a_entity_id} due since data is available")
                                registry.async_update_entity(
                                    a_entity_id,
                                    disabled_by=None
                                )
                _LOGGER.debug(f"SENSOR _check_for_entities_to_enabled(): init is COMPLETED")

        except BaseException as err:
            _LOGGER.warning(f"SENSOR _check_for_entities_to_enabled(): Error: {type(err).__name__} -> {err}")

    asyncio.create_task(_check_for_entities_to_enabled())

def compress_data(data):
    return compress_general(data, "start", "value")

def compress_timeseries(data):
    return compress_general(data, "ts", "val")

def compress_general(data, time_key:str, value_key:str):
    # Ensure the data is not empty
    if not data:
        return {"start_utc": None,
                "deltas_in_minutes": [],
                "values": []}

    if isinstance(data[0], dict) and time_key in data[0]:
        start_value = data[0][time_key]
        parse_from_RFC3339 = None
        if isinstance(start_value, (int, float, Number)):
            parse_from_RFC3339 = False
        elif isinstance(start_value, str):
            parse_from_RFC3339 = True
        else:
            _LOGGER.debug(f"Unsupported DICT time format: for '{start_value}' {type(start_value).__name__}")
            return {"start_utc": None,
                    "deltas_in_minutes": [],
                    "values": []}

        if parse_from_RFC3339 is not None:
            # Convert the timestamps to UTC and prepare the output
            dt_obj = datetime.fromisoformat(start_value).astimezone(timezone.utc) if parse_from_RFC3339 else datetime.fromtimestamp(start_value, tz=timezone.utc)
            start_timestamp_utc = dt_obj.isoformat()
            values = [round(entry[value_key], 4) if not float(entry[value_key]).is_integer() else entry[value_key] for entry in data]
            deltas = []
            for i in range(1, len(data)):
                # Calculate time difference in minutes
                ts_current = datetime.fromisoformat(data[i][time_key]).astimezone(timezone.utc) if parse_from_RFC3339 else data[i][time_key]
                ts_previous = datetime.fromisoformat(data[i - 1][time_key]).astimezone(timezone.utc) if parse_from_RFC3339 else data[i - 1][time_key]
                if parse_from_RFC3339:
                    delta = int((ts_current - ts_previous).total_seconds() // 60.0)
                else:
                    delta = int((ts_current - ts_previous) // 60.0)
                deltas.append(delta)

            # {%set json_data=state_attr('sensor.evcc_forecast_grid', 'rates')%}
            # {% set total_minutes_since_start = (( now() - strptime(json_data['start_utc'], '%Y-%m-%dT%H:%M:%S%z')).total_seconds() // 60)|int %}
            # {% set tmp = namespace(total=0, index=0) %}
            # {% for delta in json_data['deltas_in_minutes'] %}
            #     {% if tmp.total < total_minutes_since_start %}
            #         {% set tmp.total = tmp.total + delta %}
            #         {% set tmp.index = tmp.index + 1 %}
            #     {% else %}
            #         {% break %}
            #     {% endif %}
            # {% endfor %}
            # {% set relevant_values = json_data['values'][tmp.index:] %}
            # {% set average_value = (relevant_values|sum) / relevant_values|length if relevant_values|length > 0 else 0 %}
            # {{ average_value }}

            # VALUE NOW:
            # {{json_data['values'][tmp.index]}}

            # SIMPLE AVG value
            # {%set json_data=state_attr('sensor.evcc_forecast_solar', 'timeseries')%}
            # {{json_data['values']|sum / json_data['values']|length}}

            return {"start_utc":start_timestamp_utc,
                    "deltas_in_minutes": deltas,
                    "values": values}

    # since evcc 0.314.1
    elif isinstance(data[0], list):
        value_idx = None
        time_idx = 0
        array_length = len(data[0])
        if time_key == "ts" and array_length == 2:
            value_idx = 1
        elif time_key == "start" and array_length == 3:
            value_idx = 2
        else:
            _LOGGER.debug(f"Unsupported LIST time format: for '{data[0]}' {type(data[0]).__name__}")
            return {"start_utc": None,
                    "deltas_in_minutes": [],
                    "values": []}

        if value_idx is not None and value_idx in [1, 2]:
            dt_obj = datetime.fromtimestamp(data[0][time_idx], tz=timezone.utc)
            start_timestamp_utc = dt_obj.isoformat()

            values = [round(entry[value_idx], 4) if not float(entry[value_idx]).is_integer() else entry[value_idx] for entry in data]
            deltas = []
            for i in range(1, len(data)):
                # Calculate time difference in minutes
                ts_current = data[i][time_idx]
                ts_previous = data[i - 1][time_idx]
                delta = int((ts_current - ts_previous) // 60.0)
                deltas.append(delta)

            return {"start_utc":start_timestamp_utc,
                    "deltas_in_minutes": deltas,
                    "values": values}


class EvccSensor(EvccBaseEntity, SensorEntity, RestoreEntity):
    def __init__(self, coordinator: EvccDataUpdateCoordinator, description: ExtSensorEntityDescription):
        super().__init__(entity_type=Platform.SENSOR, coordinator=coordinator, description=description)
        self._previous_float_value: float | None = None
        if self.tag.type == EP_TYPE.TARIFF or self.tag in [Tag.FORECAST_GRID, Tag.FORECAST_SOLAR, Tag.FORECAST_FEEDIN, Tag.FORECAST_PLANNER]:
            self._last_calculated_key = None
            self._last_calculated_value = None

    @property
    def extra_state_attributes(self):
        """Return sensor attributes"""
        if self.tag.type == EP_TYPE.SESSIONS:
            if self.tag.subtype is None:
                return self.coordinator.read_tag_sessions(self.tag)

        elif self.tag.type == EP_TYPE.TARIFF:
            a_dict = self.coordinator.read_tag_tariff(self.tag)
            if a_dict is not None and "rates" in a_dict:
                a_array = a_dict["rates"]
                if a_array is not None:
                    return {"rates": compress_data(a_array)}
                else:
                    return {"rates": a_array}
            else:
                return a_dict

        elif self.tag.type == EP_TYPE.EVOPT:
            try:
                # json_idx=[JSONKEY_EVOPT_RES_BATTERIES, 0, JSONKEY_EVOPT_RES_BATTERIES_AINDEX_CHARGED_TOTAL, 0],

                value = self.coordinator.read_tag(self.tag, self.lp_idx)
                if hasattr(self.entity_description, "json_idx") and self.entity_description.json_idx is not None:
                    # the Tag.EVOPT_RESULT_OBJECT is very special - we need also the name from the
                    # details...
                    a_details_obj = None
                    a_ts = None
                    if self.tag == Tag.EVOPT_RESULT_OBJECT and len(self.entity_description.json_idx) > 2:
                        if self.entity_description.json_idx[2] in [JSONKEY_EVOPT_RES_BATTERIES_AINDEX_CHARGED_TOTAL,
                                                                   JSONKEY_EVOPT_RES_BATTERIES_AINDEX_CHARGING_POWER,
                                                                   JSONKEY_EVOPT_RES_BATTERIES_AINDEX_DISCHARGING_POWER]:

                            name_index = int(self.entity_description.json_idx[1])
                            details_obj = self.coordinator.read_tag(Tag.EVOPT_DETAILS_OBJECT, self.lp_idx)
                            if len(details_obj[JSONKEY_EVOPT_DETAILS_BATTERYDETAILS]) > name_index:
                                a_details_obj = details_obj[JSONKEY_EVOPT_DETAILS_BATTERYDETAILS][name_index]

                            if len(details_obj[JSONKEY_EVOPT_DETAILS_TIMESTAMP]) > name_index:
                                a_ts = details_obj[JSONKEY_EVOPT_DETAILS_TIMESTAMP][name_index]

                            # *big sigh* - all is an array - but for WHATEVER reason the timestamp info
                            # is only AVAILABLE as a single entry in the list - yes, I know evopt is 'experimental'
                            # but this came out of nowhere!
                            elif len(details_obj[JSONKEY_EVOPT_DETAILS_TIMESTAMP]) == 1:
                                a_ts = details_obj[JSONKEY_EVOPT_DETAILS_TIMESTAMP][0]

                    for idx, key in enumerate(self.entity_description.json_idx[:-1]):
                        try:
                            value = value[key]
                        except (IndexError, KeyError, TypeError):
                            # we brute force our way through the dict/list and if there is an index error,
                            # we just return None (and ignoring also all other possible additional attributes)
                            value = None
                            break

                    if value is not None:
                        return_obj = {"values": value}
                        if a_details_obj is not None:
                            return_obj.update(a_details_obj)
                        if a_ts is not None:
                            return_obj[JSONKEY_EVOPT_DETAILS_TIMESTAMP] = a_ts

                        return return_obj
            except (IndexError, ValueError, TypeError, KeyError) as ex:
                _LOGGER.info(f"extra_state_attributes(): Error reading tag {self.tag} ({self.lp_idx}): {ex}")

        elif self.tag in [Tag.FORECAST_GRID, Tag.FORECAST_SOLAR, Tag.FORECAST_FEEDIN, Tag.FORECAST_PLANNER]:
            data = self.coordinator.read_tag(self.tag)
            if data is not None:
                if self.tag in [Tag.FORECAST_GRID, Tag.FORECAST_FEEDIN, Tag.FORECAST_PLANNER]:
                    if self.tag in TAG_TO_CONTENT_KEY:
                        content_key = TAG_TO_CONTENT_KEY[self.tag]
                        if content_key in data:
                            # evcc 1/4h forecast data exceeds HA database limit (16384 bytes).
                            # Workaround: compress by stripping 'end' values via compress_data.
                            a_array = data[content_key]
                            if a_array is not None:
                                return {"rates": compress_data(a_array)}
                            else:
                                return {"rates": a_array}

                elif self.tag == Tag.FORECAST_SOLAR and FORECAST_CONTENT.SOLAR.value in data:
                    a_object = data[FORECAST_CONTENT.SOLAR.value]
                    # Fix (masked) exception when a_object is None
                    if a_object is not None:
                        # see https://github.com/evcc-io/evcc/pull/36875 explaining, that now `solar` is separated into
                        # `solar` and `solarDetails` - so we need to check if the a_object is now the new a list
                        # or still dict with `timeseries`
                        a_timeseries_obj = None
                        a_container_object = None
                        if isinstance(a_object, list):
                            if FORECAST_CONTENT.SOLARDETAILS.value in data:
                                a_container_object = data[FORECAST_CONTENT.SOLARDETAILS.value].copy()
                            else:
                                a_container_object = {}
                            # 'a_object' is the 'timeseries' data...
                            a_timeseries_obj = a_object.copy()
                        elif isinstance(a_object, dict) and "timeseries" in a_object:
                            a_container_object = a_object.copy()
                            a_timeseries_obj = a_container_object["timeseries"]

                        if a_container_object is not None and a_timeseries_obj is not None:
                            if "ts" in a_timeseries_obj[0] or isinstance(a_timeseries_obj[0], list):
                                a_container_object["timeseries"] = compress_timeseries(a_timeseries_obj)
                            else:
                                a_container_object["timeseries"] = a_timeseries_obj
                            return a_container_object
                        else:
                            return a_object
                    else:
                        # return the original object
                        return a_object

        elif self.tag in [Tag.PV, Tag.BATTERY_AS_OBJ]:
            # we check if there is a 'title' (at the given index)
            value = self.coordinator.read_tag(self.tag, self.lp_idx)
            if value is not None and hasattr(self.entity_description, "json_idx") and self.entity_description.json_idx is not None:
                try:
                    # we just need the first entry of the 'json_idx'
                    array_idx = self.entity_description.json_idx[0]
                    if self.tag == Tag.PV:
                        a_title = value[array_idx].get("title", None)
                        if a_title is not None:
                            return {"title": a_title}
                    elif self.tag == Tag.BATTERY_AS_OBJ:
                        if self.entity_description.json_idx[1] == BATTERY_CONTENT.SOC.value:
                            suggestion_obj = value[array_idx].get("suggestion", None)
                            if suggestion_obj is not None:
                                return {"suggestion": suggestion_obj}

                except (IndexError, ValueError, TypeError, KeyError) as ex:
                    _LOGGER.info(f"extra_state_attributes(): Error reading tag {self.tag} ({self.lp_idx}): {ex}")

        return {}

    def get_current_value_from_timeseries(self, data_list):
        if data_list is not None:
            current_time = datetime.now(timezone.utc)
            a_key = f"{current_time.hour}_{int(current_time.minute//15) if current_time.minute > 0 else 0}"
            if a_key != self._last_calculated_key:
                self._last_calculated_key = a_key
                for a_entry in data_list:
                    if isinstance(a_entry, dict):
                        if "start" in a_entry and "end" in a_entry:
                            start_entry = a_entry["start"]
                            end_entry = a_entry["end"]

                            parse_from_RFC3339 = None
                            if isinstance(start_entry, (int, float, Number)):
                                parse_from_RFC3339 = False
                            elif isinstance(start_entry, str):
                                parse_from_RFC3339 = True
                            else:
                                _LOGGER.error(f"Invalid start_entry type {start_entry} {type(start_entry).__name__}")

                            if parse_from_RFC3339 is not None:
                                start_dt = datetime.fromisoformat(start_entry).astimezone(timezone.utc) if parse_from_RFC3339 else datetime.fromtimestamp(start_entry, tz=timezone.utc)
                                end_dt = datetime.fromisoformat(end_entry).astimezone(timezone.utc) if parse_from_RFC3339 else datetime.fromtimestamp(end_entry, tz=timezone.utc)
                                if start_dt < current_time < end_dt:
                                    if "val" in a_entry:
                                        self._last_calculated_value = a_entry["val"]
                                        break
                                    elif "value" in a_entry:
                                        self._last_calculated_value = a_entry["value"]
                                        break
                                    elif "price" in a_entry:
                                        self._last_calculated_value = a_entry["price"]
                                        break

                        elif "ts" in a_entry:
                            ts_entry = a_entry["ts"]
                            parse_from_RFC3339 = None
                            if isinstance(ts_entry, (int, float, Number)):
                                parse_from_RFC3339 = False
                            elif isinstance(ts_entry, str):
                                parse_from_RFC3339 = True
                            else:
                                _LOGGER.error(f"Invalid ts_entry type {ts_entry} {type(ts_entry).__name__}")

                            if parse_from_RFC3339 is not None:
                                timestamp_dt = datetime.fromisoformat(ts_entry).astimezone(timezone.utc) if parse_from_RFC3339 else datetime.fromtimestamp(ts_entry, tz=timezone.utc)
                                if (timestamp_dt.day == current_time.day and
                                        timestamp_dt.hour == current_time.hour and
                                        int(timestamp_dt.minute // 15) == int(current_time.minute // 15)
                                ):
                                    if "val" in a_entry:
                                        self._last_calculated_value = a_entry["val"]
                                        break
                                    elif "value" in a_entry:
                                        self._last_calculated_value = a_entry["value"]
                                        break
                                    elif "price" in a_entry:
                                        self._last_calculated_value = a_entry["price"]
                                        break

                    # since evcc 0.314.1
                    elif isinstance(a_entry, list):
                        # ok the new structure is implemented here...
                        # the timeseries is no longer a dict, it's just a list...
                        # *sigh* thanks for this last minute u-turn... My day was not alreday long enough...
                        value_index = 2
                        if len(a_entry) == 2:
                            value_index = 1

                        timestamp_dt = datetime.fromtimestamp(a_entry[0], tz=timezone.utc)
                        if (timestamp_dt.day == current_time.day and
                                timestamp_dt.hour == current_time.hour and
                                int(timestamp_dt.minute // 15) == int(current_time.minute // 15)
                        ):
                            self._last_calculated_value = a_entry[value_index]
                            break

            return self._last_calculated_value
        return None

    @property
    def native_value(self):
        """Return the state of the sensor."""
        if self.tag.type == EP_TYPE.SESSIONS:
            attr_data = self.coordinator.read_tag_sessions(self.tag, self.entity_description.sessions_key)
            if attr_data is not None:
                if isinstance(attr_data, (dict, list)):
                    if SESSIONS_KEY_TOTAL in attr_data:
                        return attr_data[SESSIONS_KEY_TOTAL]

                    return len(attr_data)

                if isinstance(attr_data, (Number, str)):
                    return attr_data

            return None

        if self.tag.type == EP_TYPE.TARIFF:
            attr_data = self.coordinator.read_tag_tariff(self.tag)
            if attr_data is not None and "rates" in attr_data:
                data_list = attr_data["rates"]
                if data_list is not None:
                    return self.get_current_value_from_timeseries(data_list)
                else:
                    return None
            else:
                _LOGGER.debug(f"no tariff data found for {self.tag}")
                return None

        try:
            value = None
            if self.tag.type == EP_TYPE.EVCCCONF:
                # for the entities that read the data from the CONFIGURATION, we need
                # some special handling (since the tag is not enough to find the data
                # in the JSON structure...)
                if self.evcc_internal_id is None:
                    return None
                value = self.coordinator.read_tag_configuration(self.tag, self.evcc_internal_id)

            else:
                # for special vehicle sensors, we already provide a vehicle_id, so the tag reading code
                # can use the 'evcc_internal_id'
                value = self.coordinator.read_tag(self.tag, self.lp_idx, self.evcc_internal_id)

            org_value = value
            if hasattr(self.entity_description, "json_idx") and self.entity_description.json_idx is not None:
                for idx, key in enumerate(self.entity_description.json_idx):
                    if isinstance(value, (list, dict)):
                        if isinstance(key, int) and len(value) > key:
                            value = value[key]
                        elif key in value:
                            value = value[key]
                    elif value is not None:
                        try:
                            value = value[key]
                        except (IndexError, KeyError, TypeError):
                            _LOGGER.info(f"native_value(): index {idx+1} ({key}) not found in {value}")
                            value = None
                            break

            if isinstance(value, (dict, list)):
                if self.tag in [Tag.FORECAST_GRID, Tag.FORECAST_FEEDIN, Tag.FORECAST_PLANNER]:
                    value = self.get_current_value_from_timeseries(value)
                elif self.tag == Tag.FORECAST_SOLAR:
                    # see https://github.com/evcc-io/evcc/pull/36875 explaining, that now `solar` is separated into
                    # `solar` and `solarDetails` - so we need to check if the a_object is now the new a list
                    # or still dict with `timeseries`
                    if isinstance(value, list):
                        value = self.get_current_value_from_timeseries(value)
                    elif isinstance(value, dict):
                        if "timeseries" in value:
                            value = self.get_current_value_from_timeseries(value["timeseries"])
                        elif "today" in value and "energy" in value["today"]:
                            value = value["today"]["energy"]
                        else:
                            value = None
                else:
                    # if the value is a list (or dict), but could not be extracted (cause of none matching indices) we need
                    # to purge the value to None!
                    try:
                        if org_value is not None and len(org_value) > 0:
                            _LOGGER.debug(f"native_value(): {self.tag} {self.entity_id} COULD NOT extract value [json_idx: {self.entity_description.json_idx}] from {org_value}")
                    except:
                        pass # ignore possible errors cause be simple debug log...
                    value = None

            if value is None or len(str(value)) == 0:
                value = None
            else:
                if self.entity_description.lookup is not None:
                    if self.tag.json_key.lower() in self.coordinator.lang_map:
                        value = self.coordinator.lang_map[self.tag.json_key.lower()][value]
                    else:
                        _LOGGER.warning(f"{self.tag.json_key} not found in translations")
                elif isinstance(value, bool):
                    if value is True:
                        value = "on"
                    elif value is False:
                        value = "off"
                else:
                    # self.entity_description.lookup values are always 'strings' - so there we should not
                    # have an additional 'factor'
                    if self.entity_description.factor is not None:
                        try:
                            value = float(value)/self.entity_description.factor
                        except (TypeError, ValueError):
                            _LOGGER.debug(f"failed to apply factor {self.entity_description.factor} to value '{value}' for {self._attr_translation_key}")
                            value = None

        except (IndexError, ValueError, TypeError, KeyError) as err:
            _LOGGER.debug(f"tag: {self.tag} (lp_idx: '{self.lp_idx}') (value: '{value}') caused {type(err).__name__} - {err}")
            value = None


        # a fallback, if there is no LP_VEHICLELIMITSOC set at the loadpoint
        if self.tag == Tag.LP_VEHICLELIMITSOC and (value is None or value == 0):
            value = self.coordinator.read_tag(Tag.EFFECTIVELIMITSOC, self.lp_idx)

        # make sure that we do not return unknown or smaller values
        # [see https://github.com/marq24/ha-evcc/discussions/7]
        if self.tag == Tag.CHARGETOTALIMPORT:
            if value is None or value == "unknown":
                if self._previous_float_value is not None:
                    return self._previous_float_value
            else:
                try:
                    a_float_value = float(value)
                    if self._previous_float_value is not None and a_float_value < self._previous_float_value:
                        _LOGGER.debug(f"prev>new for key {self._attr_translation_key} [prev: '{self._previous_float_value}' new: '{a_float_value}']")
                        return self._previous_float_value
                    else:
                        self._previous_float_value = a_float_value

                except (TypeError, ValueError):
                    _LOGGER.debug(f"failed to convert value '{value}' for {self._attr_translation_key} to float in CHARGETOTALIMPORT")

        # make sure that we only return values > 0
        if self.entity_description.ignore_zero:
            isZeroVal = value is None or value == "unknown" or value <= 0.1

            if isZeroVal and self._previous_float_value is not None and self._previous_float_value > 0:
                value = self._previous_float_value
            elif not isZeroVal and value > 0:
                self._previous_float_value = value

        # final return statement...
        return value