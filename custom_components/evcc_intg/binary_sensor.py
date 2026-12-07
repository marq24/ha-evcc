import logging

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from custom_components.evcc_intg.pyevcc_ha.keys import Tag
from . import EvccDataUpdateCoordinator, EvccBaseEntity
from .const import (
    DOMAIN,
    BINARY_ENTITIES,
    BINARY_ENTITIES_PER_LOADPOINT,
    BINARY_ENTITIES_PER_CIRCUIT,
    ExtBinarySensorEntityDescription
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, add_entity_cb: AddEntitiesCallback):
    _LOGGER.debug("BINARY_SENSOR async_setup_entry")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities = []
    for description in BINARY_ENTITIES:
        if coordinator.skipp_adding_entity(description.tag, "BINARY_SENSOR", f"{description.tag}"):
            continue

        entity = EvccBinarySensor(coordinator, description)
        entities.append(entity)

    multi_loadpoint_config = len(coordinator._loadpoint) > 1
    for a_lp_key in coordinator._loadpoint:
        load_point_config = coordinator._loadpoint[a_lp_key]
        if load_point_config["is_disabled"]:
            _LOGGER.debug(f"BINARY_SENSOR skipping loadpoint {a_lp_key} since it is disabled")
            # for BINARY_ENTITIES we have the situation that not all entities should be disabled...
            # in fact the Tag.DISABLED is shown - but the rest is gone...
            #continue

        lp_api_index = int(a_lp_key)
        lp_id_addon = load_point_config["id"]
        lp_name_addon = load_point_config["name"]
        lp_has_phase_auto_option = load_point_config["has_phase_auto_option"]
        lp_is_heating = load_point_config["is_heating"]
        lp_is_integrated = load_point_config["is_integrated"]
        lp_is_switch_device = load_point_config["is_switch_device"]
        lp_is_always_charge_present = load_point_config["is_always_charge_present"]
        lp_is_single_phase_only = load_point_config["only_single_phase"]

        for a_stub in BINARY_ENTITIES_PER_LOADPOINT:
            if load_point_config["is_disabled"]:
                if a_stub.tag != Tag.DISABLEDINEVCCCONFIG:
                    continue

            if coordinator.skipp_adding_entity(a_stub.tag, "BINARY_SENSOR", f"{a_stub.tag}-{a_lp_key}"):
                continue

            if not lp_is_integrated or a_stub.integrated_supported:
                the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
                description = ExtBinarySensorEntityDescription(
                    tag=a_stub.tag,
                    lp_idx=lp_api_index,
                    key=f"{lp_id_addon}_{the_key}",
                    translation_key=the_key,
                    name_addon=lp_name_addon if multi_loadpoint_config else None,
                    icon=a_stub.icon,
                    entity_category=a_stub.entity_category,
                    entity_registry_enabled_default=a_stub.entity_registry_enabled_default,
                    is_lp_integrated_device=lp_is_integrated,

                    # the entity type specific values...
                    icon_off=a_stub.icon_off
                )

                entity = EvccBinarySensor(coordinator, description)
                entities.append(entity)

    # the additional circuit entities...
    if coordinator._circuit is not None and len(coordinator._circuit) > 0:
        for a_circuit_key in coordinator._circuit:
            # a_circuit_config = coordinator._circuit[a_circuit_key]
            for a_stub in BINARY_ENTITIES_PER_CIRCUIT:
                if a_stub.integrated_supported:
                    if coordinator.skipp_adding_entity(a_stub.tag, "BINARY_SENSOR", f"{a_stub.tag}-{a_circuit_key}"):
                        continue

                    the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
                    description = ExtBinarySensorEntityDescription(
                        tag=a_stub.tag,
                        #key=a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key,
                        key=f"{a_circuit_key}_{the_key}",
                        translation_key=the_key,
                        lp_idx=a_circuit_key,
                        name_addon=f"'{a_circuit_key.upper()}'",
                        icon=a_stub.icon,
                        entity_category=a_stub.entity_category,
                        entity_registry_enabled_default=a_stub.entity_registry_enabled_default,

                        # the entity type specific values...
                        icon_off=a_stub.icon_off
                    )

                    entity = EvccBinarySensor(coordinator, description)
                    entities.append(entity)

    add_entity_cb(entities)


class EvccBinarySensor(EvccBaseEntity, BinarySensorEntity):
    def __init__(self, coordinator: EvccDataUpdateCoordinator, description: ExtBinarySensorEntityDescription):
        super().__init__(entity_type=Platform.BINARY_SENSOR, coordinator=coordinator, description=description)
        self._attr_icon_off = self.entity_description.icon_off

    @property
    def is_on(self) -> bool | None:
        try:
            if self.tag == Tag.PLANACTIVEALT:
                # here we have a special implementation, since the attribute will not be provided via the API (yet)
                # so we check here, if the 'effectivePlanTime' is not none...
                value = self.coordinator.read_tag(Tag.EFFECTIVEPLANTIME, self.lp_idx) is not None
            else:
                value = self.coordinator.read_tag(self.tag, self.lp_idx)

        except (IndexError, KeyError) as err:
            if self.lp_idx is not None:
                if self.tag.json_key in self.coordinator.data:
                    _LOGGER.debug(f"tag:{self.tag} lc-key: {self.tag.json_key.lower()} value: {value} idx: {self.lp_idx} -> {self.coordinator.data[self.tag.json_key]}")
                else:
                    _LOGGER.debug(f"tag:{self.tag} lc-key: {self.tag.json_key.lower()} value: {value} idx: {self.lp_idx} -> NO DATA for json_key in 'self.coordinator.data'")
            else:
                _LOGGER.debug(f"tag:{self.tag} lc-key: {self.tag.json_key.lower()} caused {type(err).__name__} - {err}")
            value = None
        except TypeError:
            return None

        if not isinstance(value, bool):
            if isinstance(value, str):
                # parse anything else then 'on' to False!
                if value.lower() == 'on':
                    value = True
                else:
                    value = False
            else:
                value = False

        return value

    @property
    def icon(self):
        """Return the icon of the sensor."""
        if self._attr_icon_off is not None and self.state == STATE_OFF:
            return self._attr_icon_off
        else:
            return super().icon
