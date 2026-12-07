import logging
from typing import Literal, Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_OFF, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import EvccDataUpdateCoordinator, EvccBaseEntity, Tag
from .const import DOMAIN, SWITCH_ENTITIES, SWITCH_ENTITIES_PER_LOADPOINT, SWITCH_ENTITIES_PER_VEHICLE, ExtSwitchEntityDescription

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, add_entity_cb: AddEntitiesCallback):
    _LOGGER.debug("SWITCH async_setup_entry")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities = []
    for description in SWITCH_ENTITIES:
        if coordinator.skipp_adding_entity(description.tag, "SWITCH", f"{description.tag}"):
            continue

        entity = EvccSwitch(coordinator, description)
        entities.append(entity)

    multi_loadpoint_config = len(coordinator._loadpoint) > 1
    for a_lp_key in coordinator._loadpoint:
        load_point_config = coordinator._loadpoint[a_lp_key]
        if load_point_config["is_disabled"]:
            _LOGGER.debug(f"SWITCH skipping loadpoint {a_lp_key} since it is disabled")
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

        for a_stub in SWITCH_ENTITIES_PER_LOADPOINT:
            # get rid of all stub's that are not supported by integrated devices
            if lp_is_integrated and not a_stub.integrated_supported:
                continue

            if coordinator.skipp_adding_entity(a_stub.tag, "SWITCH", f"{a_stub.tag}-{a_lp_key}"):
                continue

            the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
            description = ExtSwitchEntityDescription(
                tag=a_stub.tag,
                lp_idx=lp_api_index,
                key=f"{lp_id_addon}_{the_key}",
                translation_key=the_key,
                name_addon=lp_name_addon if multi_loadpoint_config else None,
                icon=a_stub.icon,
                device_class=a_stub.device_class,
                unit_of_measurement=a_stub.unit_of_measurement,
                entity_category=a_stub.entity_category,
                entity_registry_enabled_default=a_stub.entity_registry_enabled_default,
                is_lp_integrated_device=lp_is_integrated,

                # the entity type specific values...
                icon_off=a_stub.icon_off
            )

            entity = EvccSwitch(coordinator, description)
            entities.append(entity)

    # vehicle sensors...
    multi_vehicle_config = multi_loadpoint_config or len(coordinator._vehicle) > 1
    for a_vehicle_key in coordinator._vehicle:
        a_vehicle_obj = coordinator._vehicle[a_vehicle_key]
        veh_id_addon = a_vehicle_obj["id"]
        veh_name_addon = a_vehicle_obj["name"]

        for a_stub in SWITCH_ENTITIES_PER_VEHICLE:
            if coordinator.skipp_adding_entity(a_stub.tag, "SWITCH", f"{a_stub.tag}-{a_vehicle_key}"):
                continue

            the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
            description = ExtSwitchEntityDescription(
                tag=a_stub.tag,
                key=f"{veh_id_addon}_{the_key}", # if not patch_keys else f"{veh_id_addon}_{the_key}_{a_stub.json_idx[0]}",
                translation_key=the_key, # if not patch_keys else f"{the_key}_{a_stub.json_idx[0]}",
                evcc_internal_id=a_vehicle_key,
                name_addon=veh_name_addon if multi_vehicle_config else None,
                icon=a_stub.icon,
                device_class=a_stub.device_class,
                unit_of_measurement=a_stub.unit_of_measurement,
                entity_category=a_stub.entity_category,
                entity_registry_enabled_default=a_stub.entity_registry_enabled_default,

                # the entity type specific values...
                icon_off=a_stub.icon_off
            )
            entity = EvccSwitch(coordinator, description)
            entities.append(entity)

    add_entity_cb(entities)


class EvccSwitch(EvccBaseEntity, SwitchEntity):
    def __init__(self, coordinator: EvccDataUpdateCoordinator, description: ExtSwitchEntityDescription):
        super().__init__(entity_type=Platform.SWITCH, coordinator=coordinator, description=description)
        self._attr_icon_off = self.entity_description.icon_off

    async def async_turn_on(self, **kwargs):
       """Turn on the switch."""
       try:
           # cause of a minor bug in evcc, we need to write 1 instead of True
           await self.coordinator.async_write_tag(self.tag, 1, self)
       except ValueError:
           return "unavailable"

    async def async_turn_off(self, **kwargs):
       """Turn off the switch."""
       try:
            # cause of a minor bug in evcc, we need to write 0 instead of False
            await self.coordinator.async_write_tag(self.tag, 0, self)
       except ValueError:
           return "unavailable"

    @property
    def is_on(self) -> bool | None:
        try:
            # for special vehicle sensors, we already provide a vehicle_id, so the tag reading code
            # can use the 'evcc_internal_id'
            value = self.coordinator.read_tag(self.tag, self.lp_idx, self.evcc_internal_id)

            # this looks quite silly - since coordinator.read_tag should already get the data from
            # the given json_key - but the 'VEHICLEREPEATINGPLAN00n' are special, they always return
            # the repeatingPlans dict object (at the index) of the vehicleId... [there is no other
            # way to get on the one-hand side the switch value from the 'active' attribute and on the
            # other side, the complete dict for the additional sensor data]
            if value is not None and isinstance(value, dict) and self.tag.json_key in value:
                value = value.get(self.tag.json_key, False)

        except KeyError:
            _LOGGER.info(f"is_on caused KeyError for: {self.tag.json_key}")
            value = None
        except TypeError:
            return None

        if not isinstance(value, bool):
            if isinstance(value, int):
                if value > 0:
                    value = True
                else:
                    value = False
            elif isinstance(value, str):
                # parse anything else then 'on' to False!
                if value.lower() == 'on':
                    value = True
                else:
                    value = False
            else:
                value = False

        return value

    @property
    def state(self) -> Literal["on", "off"] | None:
        """Return the state."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF

    @property
    def icon(self):
        """Return the icon of the sensor."""
        if self._attr_icon_off is not None and self.state == STATE_OFF:
            return self._attr_icon_off
        else:
            return super().icon

    @property
    def available(self) -> bool:
        is_avail = super().available
        if self.tag in [Tag.VEHICLEREPEATINGPLAN002, Tag.VEHICLEREPEATINGPLAN003, Tag.VEHICLEREPEATINGPLAN004,
                        Tag.VEHICLEREPEATINGPLAN005, Tag.VEHICLEREPEATINGPLAN006, Tag.VEHICLEREPEATINGPLAN007,
                        Tag.VEHICLEREPEATINGPLAN008, Tag.VEHICLEREPEATINGPLAN009, Tag.VEHICLEREPEATINGPLAN010]:
            value = self.coordinator.read_tag(self.tag, self.lp_idx, self.evcc_internal_id)
            if value is None or not isinstance(value, dict) or len(value) == 0:
                return False
        return is_avail

    @property
    def state_attributes(self) -> dict[str, Any] | None:
        """Return the state attributes."""
        attrs = super().state_attributes
        if self.tag in [Tag.VEHICLEREPEATINGPLAN002, Tag.VEHICLEREPEATINGPLAN003, Tag.VEHICLEREPEATINGPLAN004,
                        Tag.VEHICLEREPEATINGPLAN005, Tag.VEHICLEREPEATINGPLAN006, Tag.VEHICLEREPEATINGPLAN007,
                        Tag.VEHICLEREPEATINGPLAN008, Tag.VEHICLEREPEATINGPLAN009, Tag.VEHICLEREPEATINGPLAN010]:
            value = self.coordinator.read_tag(self.tag, self.lp_idx, self.evcc_internal_id)
            if value is not None and isinstance(value, dict) and len(value) > 0:
                if attrs is None:
                    attrs = {}
                return attrs | value

        return attrs