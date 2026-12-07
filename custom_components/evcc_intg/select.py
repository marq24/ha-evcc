import asyncio
import logging
from dataclasses import replace

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from custom_components.evcc_intg.pyevcc_ha.const import MIN_CURRENT_LIST, MIN_CURRENT_EXTENDED_LIST, MAX_CURRENT_LIST, BATTERY_LIST
from custom_components.evcc_intg.pyevcc_ha.keys import Tag
from . import EvccDataUpdateCoordinator, EvccBaseEntity
from .const import DOMAIN, SELECT_ENTITIES, SELECT_ENTITIES_PER_LOADPOINT, ExtSelectEntityDescription

_LOGGER = logging.getLogger(__name__)
SOCS_TAG_LIST = [Tag.PRIORITYSOC, Tag.BUFFERSOC, Tag.BUFFERSTARTSOC]


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, add_entity_cb: AddEntitiesCallback):
    _LOGGER.debug("SELECT async_setup_entry")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]

    entities = []
    for description in SELECT_ENTITIES:
        if coordinator.skipp_adding_entity(description.tag, "SELECT", f"{description.tag}"):
            continue

        entity = EvccSelect(coordinator, description)
        entities.append(entity)
        if description.tag in SOCS_TAG_LIST:
            coordinator.select_entities_dict[description.tag] = entity

    multi_loadpoint_config = len(coordinator._loadpoint) > 1
    for a_lp_key in coordinator._loadpoint:
        load_point_config = coordinator._loadpoint[a_lp_key]
        if load_point_config["is_disabled"]:
            _LOGGER.debug(f"SELECT skipping loadpoint {a_lp_key} since it is disabled")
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

        for a_stub in SELECT_ENTITIES_PER_LOADPOINT:
            # do not add PHASES selector, when the loadpoint is configured as single phase only (since 0.310)
            if lp_is_single_phase_only and a_stub.tag == Tag.PHASES:
                continue

            # get rid of all stub's that are not supported by integrated devices
            if lp_is_integrated and not a_stub.integrated_supported:
                continue

            # take care that we will only use ONE Mode Selector for a loadpoint
            # either the old 'MODE_RENAMED_IN_SUMMER_2026' or the new 'MODE'
            if lp_is_always_charge_present:
                # lp_is_always_charge_present means that the MODE_SMART must be used and
                # we must add the ALWAYS_CHARGE switch
                if a_stub.tag == Tag.MODE_PV_MINPV:
                    continue
            else:
                if a_stub.tag in [Tag.MODE_SMART, Tag.ALWAYS_CHARGE]:
                    continue

            if coordinator.skipp_adding_entity(a_stub.tag, "SELECT", f"{a_stub.tag}-{a_lp_key}"):
                continue

            the_key = a_stub.tag.entity_key if a_stub.tag.entity_key is not None else a_stub.tag.json_key
            description = ExtSelectEntityDescription(
                tag=a_stub.tag,
                lp_idx=lp_api_index,
                key=f"{lp_id_addon}_{the_key}",
                translation_key=f"{the_key}_alt" if (a_stub.tag == Tag.MODE_SMART and (lp_is_heating or lp_is_integrated)) else the_key,
                name_addon=lp_name_addon if multi_loadpoint_config else None,
                icon=a_stub.icon,
                device_class=a_stub.device_class,
                unit_of_measurement=a_stub.unit_of_measurement,
                entity_category=a_stub.entity_category,
                entity_registry_enabled_default=a_stub.entity_registry_enabled_default,
                is_lp_integrated_device=lp_is_integrated,

                # the entity type specific values...
                options=["null"] + list(coordinator._vehicle.keys()) if a_stub.tag == Tag.LP_VEHICLENAME else a_stub.tag.options,
            )

            if lp_is_switch_device:
                # switch devices don't offer 'MIN+PV' any longer (since 0.310)
                if a_stub.tag == Tag.MODE_PV_MINPV:
                    description = replace(
                        description,
                        options = [x for x in description.options if x != "minpv"]
                    )

                # switch devices don't offer MAXCURRENT or PHASES selector any longer (since 0.310)
                # and does not support the new 'alwayscharge' mode that will replace the min+pv
                if a_stub.tag in [Tag.MAXCURRENT, Tag.PHASES, Tag.ALWAYS_CHARGE]:
                    continue

            # we might need to patch(remove) the 'auto-mode' from the phases selector
            if a_stub.tag == Tag.PHASES and not lp_has_phase_auto_option:
                description = replace(
                    description,
                    options = description.options[1:],
                    translation_key = f"{description.translation_key}_fixed"
                )

            entity = EvccSelect(coordinator, description)

            if entity.tag == Tag.MINCURRENT or entity.tag == Tag.MAXCURRENT:
                # since we have multiple loadpoints, we need to store the min/max selectors in a dict
                # with the loadpoint index as key!!!
                coordinator.select_entities_dict[f"{entity.tag}@@@{lp_api_index}"] = entity

            entities.append(entity)

    add_entity_cb(entities)

    async def _check_min_max_after_init():
        _LOGGER.debug("check_min_max_after_init(): SELECT scheduled min_max check")
        try:
            await asyncio.sleep(15)
            if coordinator.select_entities_dict is not None:
                size = len(coordinator.select_entities_dict)
                count = 1
                for a_entity in coordinator.select_entities_dict.values():
                    a_entity.check_tag_after_init(size == count)
                    count += 1

                _LOGGER.debug("check_min_max_after_init(): SELECT init is COMPLETED")
        except BaseException as err:
            if isinstance(err, asyncio.CancelledError):
                _LOGGER.debug(f"check_min_max_after_init(): SELECT task was cancelled")
            else:
                _LOGGER.warning(f"check_min_max_after_init(): SELECT Error in check_min_max: {type(err).__name__} {err}")

    asyncio.create_task(_check_min_max_after_init())


class EvccSelect(EvccBaseEntity, SelectEntity):
    def __init__(self, coordinator: EvccDataUpdateCoordinator, description: ExtSelectEntityDescription):
        self._last_tag_check_value = None
        super().__init__(entity_type=Platform.SELECT, coordinator=coordinator, description=description)

    async def add_to_platform_finish(self) -> None:
        if self.tag == Tag.LP_VEHICLENAME:

            has_pf_data = hasattr(self.platform, "platform_data")
            has_cp_trans = hasattr(self.platform.platform_data, "component_translations") if has_pf_data else hasattr(self.platform, "component_translations")
            has_pf_trans = hasattr(self.platform.platform_data, "platform_translations") if has_pf_data else hasattr(self.platform, "platform_translations")
            has_pf_default_lang_trans = hasattr(self.platform.platform_data, "default_language_platform_translations") if has_pf_data else hasattr(self.platform, "default_language_platform_translations")

            # ok we're going to patch the display strings for the vehicle names... this is quite a HACK!
            for a_key in self.coordinator._vehicle.keys():
                a_trans_key = f"component.{DOMAIN}.entity.select.{Tag.LP_VEHICLENAME.json_key.lower()}.state.{a_key.lower()}"
                a_value = self.coordinator._vehicle[a_key]["name"]
                if has_pf_data:
                    if has_pf_trans:
                        self.platform.platform_data.platform_translations[a_trans_key] = a_value
                    if has_cp_trans:
                        self.platform.platform_data.component_translations[a_trans_key] = a_value
                    if has_pf_default_lang_trans:
                        self.platform.platform_data.default_language_platform_translations[a_trans_key] = a_value
                else:
                    # old HA compatible version...
                    if has_pf_trans:
                        self.platform.platform_translations[a_trans_key] = a_value
                    if has_cp_trans:
                        self.platform.component_translations[a_trans_key] = a_value
                    if has_pf_default_lang_trans:
                        self.platform.default_language_platform_translations[a_trans_key] = a_value

                #_LOGGER.debug(f"added vehicle-translation-key: evcc: '{a_key}' name: '{a_value}' key: {a_trans_key}")
            #_LOGGER.info(f"-> {self.platform.platform_data.platform_translations}")
            #_LOGGER.info("----------------")
            #_LOGGER.info(f"-> {self.platform.platform_data.default_language_platform_translations}")

        elif self.tag == Tag.VEHICLEMINSOC:
            #_LOGGER.error(f"{self.platform.platform_data.platform_translations}")
            pass

        await super().add_to_platform_finish()

    def check_tag_after_init(self, is_last: bool = False):
        try:
            self._check_tags(self.current_option)
            if is_last:
                if self.hass is not None:
                    self.async_schedule_update_ha_state(force_refresh=True)
                else:
                    _LOGGER.info("check_tag_after_init(): SELECT Skipping async_schedule_update_ha_state, since hass object is None?!")
        except BaseException as err:
            _LOGGER.debug(f"check_tag_after_init(): SELECT Error in check_tag_after_init for '{self.tag}' {self.entity_id} {type(err).__name__} {err}")

    def _check_tags(self, value: str):
        if value != self._last_tag_check_value:
            #_LOGGER.info(f"_check_tags(): SELECT value changed for '{self.tag}' from '{self._last_tag_check_value}' to '{value}'")
            if self._last_tag_check_value is not None:
                _LOGGER.debug(f"_check_tags(): SELECT value changed for '{self.tag}' from '{self._last_tag_check_value}' to '{value}'")

            # checking the different tag's (where we need to adjust
            # the options of 'other' selects...
            if self.tag == Tag.MAXCURRENT:
                self._check_min_options(value)
            elif self.tag == Tag.MINCURRENT:
                self._check_max_options(value)
            elif self.tag in SOCS_TAG_LIST:
                self._check_socs(value)

            self._last_tag_check_value = value

    def _check_min_options(self, new_max_option: str):
        try:
            min_key = f"{Tag.MINCURRENT}@@@{self.lp_idx}" if self.lp_idx is not None else f"{Tag.MINCURRENT}"
            #_LOGGER.warning(f"CHECK_MIN {min_key} {min_key in self.coordinator.select_entities_dict}")
            if min_key in self.coordinator.select_entities_dict:
                new_options = MIN_CURRENT_EXTENDED_LIST[:MIN_CURRENT_EXTENDED_LIST.index(new_max_option) + 1] if new_max_option in MIN_CURRENT_EXTENDED_LIST else MIN_CURRENT_LIST
                #_LOGGER.warning(f"CHECK_MIN {min_key} {new_options}")
                self.coordinator.select_entities_dict[min_key].options = new_options

        except BaseException as err:
            _LOGGER.debug(f"SELECT Error _check_min_options for '{new_max_option}' {self.entity_id} {self.tag} {err}")

    def _check_max_options(self, new_min_option: str):
        try:
            max_key = f"{Tag.MAXCURRENT}@@@{self.lp_idx}" if self.lp_idx is not None else f"{Tag.MAXCURRENT}"
            #_LOGGER.warning(f"CHECK_MAX {max_key} {max_key in self.coordinator.select_entities_dict}")
            if max_key in self.coordinator.select_entities_dict:
                new_options = MAX_CURRENT_LIST[MAX_CURRENT_LIST.index(new_min_option):] if new_min_option in MAX_CURRENT_LIST else MAX_CURRENT_LIST
                #_LOGGER.warning(f"CHECK_MAX {max_key} {new_options}")
                self.coordinator.select_entities_dict[max_key].options = new_options

        except BaseException as err:
            _LOGGER.debug(f"SELECT Error _check_max_options for '{new_min_option}' {self.entity_id} {self.tag} {err}")

    def _check_socs(self, option: str):
        try:
            #_LOGGER.info(f"SOC CHECK caused by: {self.tag} -> selected: '{option}'")

            # is 'Vehicle first' (BUFFERSOC)
            if self.tag == Tag.BUFFERSOC:
                # we need to adjust the 'Support vehicle charging' (BUFFERSTARTSOC) options
                select = self.coordinator.select_entities_dict[Tag.BUFFERSTARTSOC]
                #_LOGGER.info(f"BUFFERSOC: {select.tag} -> CUR: options: {select.options}")

                # we must reset the DEFAULT OPTIONS for BUFFERSTARTSOC!
                select.options = list(BATTERY_LIST[1:]+BATTERY_LIST[0:1]) #Tag.BUFFERSTARTSOC.options.copy()
                if option in select.options:
                    select.options = select.options[select.options.index(option):]

                # we need to adjust the 'Home has priority' (PRIORITYSOC) options
                select = self.coordinator.select_entities_dict[Tag.PRIORITYSOC]
                # we must reset the DEFAULT OPTIONS for PRIORITYSOC!
                select.options = list(BATTERY_LIST) #Tag.PRIORITYSOC.options.copy()
                if int(option) > 0 and option in select.options:
                    select.options = select.options[:select.options.index(option)+1]
                    #_LOGGER.info(f"BUFFERSOC: {select.tag} -> NEW: options: {select.options}")

            # is 'Home has priority' (PRIORITYSOC)
            elif self.tag == Tag.PRIORITYSOC:
                # we need to adjust the 'Vehicle first' (BUFFERSOC) options
                select = self.coordinator.select_entities_dict[Tag.BUFFERSOC]
                #_LOGGER.info(f"PRIORITYSOC: {select.tag} -> CUR: options: {select.options}")

                # we must reset the DEFAULT OPTIONS for BUFFERSOC!
                select.options = list(BATTERY_LIST[1:]) #Tag.BUFFERSOC.opions.copy()
                if option in select.options:
                    select.options = select.options[select.options.index(option):]
                    #_LOGGER.info(f"PRIORITYSOC: {select.tag} -> NEW: options: {select.options}")

            # is 'Support vehicle charging' (BUFFERSTARTSOC)
            elif self.tag == Tag.BUFFERSTARTSOC:
                # we need to adjust the 'Vehicle first' (BUFFERSOC) options
                low_option = self.coordinator.select_entities_dict[Tag.PRIORITYSOC].current_option
                select = self.coordinator.select_entities_dict[Tag.BUFFERSOC]
                #_LOGGER.info(f"BUFFERSTARTSOC: {select.tag} {low_option} -> CUR: options: {select.options}")

                # we must reset the DEFAULT OPTIONS for BUFFERSOC!
                select.options = list(BATTERY_LIST[1:]) #Tag.BUFFERSOC.opions.copy()
                if int(option) > 0 and option in select.options:
                    select.options = select.options[:select.options.index(option)+1]
                    #_LOGGER.info(f"BUFFERSTARTSOC: {select.tag} -> NEW_A: options: {select.options}")

                if low_option in select.options:
                    select.options = select.options[select.options.index(low_option):]
                    #_LOGGER.info(f"BUFFERSTARTSOC: {select.tag} -> NEW_B: options: {select.options}")

        except BaseException as err:
            _LOGGER.debug(f"SELECT Error _check_socs for '{option}' {self.entity_id} {self.tag} {err}")

    # def _on_vehicle_change(self, sel_vehicle_id: str):
    #     if JSONKEY_VEHICLES in self.coordinator.data and sel_vehicle_id in self.coordinator.data[JSONKEY_VEHICLES]:
    #         veh_dict = self.coordinator.data[JSONKEY_VEHICLES][sel_vehicle_id]
    #         if Tag.VEHICLEMINSOC.key in veh_dict:
    #             val_minsoc = veh_dict[Tag.VEHICLEMINSOC.key]
    #         else:
    #             val_minsoc = "0"
    #         if Tag.VEHICLELIMITSOC.key in veh_dict:
    #             val_limitsoc = veh_dict[Tag.VEHICLELIMITSOC.key]
    #         else:
    #             val_limitsoc = "0"

    @property
    def extra_state_attributes(self):
        """Return select attributes"""
        if Tag.LP_VEHICLENAME == self.tag:
            a_key = self.current_option
            if isinstance(a_key, str) and a_key in self.coordinator._vehicle:
                return {"vehicle": self.coordinator._vehicle[a_key]}
        return None

    @property
    def current_option(self) -> str | None:
        try:
            value = self.coordinator.read_tag(self.tag, self.lp_idx)
            # _LOGGER.error(f"{self.tag.json_key} {self.lp_idx} {value}")
            if value is None or value == "":
                # we must patch an empty vehicle_id to 'null' to avoid the select option being set to 'unknown'
                if (Tag.BATTERYMODE == self.tag) or (Tag.LP_VEHICLENAME.json_key == self.tag.json_key):
                    value = "null"
                else:
                    value = 'unknown'
            elif self.tag in [Tag.MAXCURRENT, Tag.MINCURRENT]:
                try:
                    # we must convert the float to an integer, since the select.options are all simple number strings
                    # like "4", "5", "6" "64"... (but for min current we have also "0.125", "0.25", "0.5")
                    a_float_val = float(value)
                    if a_float_val > 0.5 and not a_float_val.is_integer():
                        value = int(round(a_float_val))
                        #_LOGGER.info(f"SELECT {self.tag} '{self.lp_idx}' converted float {a_float_val} to int: {value}")
                except ValueError:
                    _LOGGER.debug(f"SELECT ValueError: '{self.tag}' '{self.lp_idx}' {value}")

            if isinstance(value, (int, float)):
                value = str(value)

            # update selects...
            self._check_tags(value)

            #if self.tag == Tag.LP_VEHICLENAME and isinstance(value, str):
            #    # when we read from the API a value like 'db:12' we MUST convert it
            #    # to our local format 'db_12' ... since HA can't handle the ':'
            #    value = value.replace(':', '_')

        except KeyError as kerr:
            _LOGGER.debug(f"SELECT KeyError: '{self.tag}' '{self.lp_idx}' {kerr}")
            value = "unknown"
        except TypeError as terr:
            _LOGGER.debug(f"SELECT TypeError: '{self.tag}' '{self.lp_idx}' {terr}")
            value = None
        return value

    async def async_select_option(self, option: str) -> None:
        try:
            if "null" == str(option).lower():
                await self.coordinator.async_write_tag(self.tag, None, self)
            else:
                #if Tag.LP_VEHICLENAME == self.tag:
                #    # me must map the value selected in the select.options to the final value
                #    # that is used in EVCC as identifier (can be a value like 'db:12') - but
                #    # HA can't deal correctly with the ':'
                #    if option in self.coordinator._vehicle:
                #        option = self.coordinator._vehicle[option][EVCC_JSON_VEH_NAME]

                # check if somebody have hardcoded the old 'minpv' mode in their automations -> and if yes, we log
                # a warning to the user, that this is no longer supported and will cause errors in EVCC if not updated.
                # We also set the mode to 'smart' instead of 'minpv' to avoid errors in EVCC.
                if Tag.MODE_SMART == self.tag and option is not None and isinstance(option, str):
                    if option == "minpv":
                        _LOGGER.warning(f"The option 'minpv' for the mode-select is no longer supported by EVCC - you must update your automation to make use of the additional select `Always Charge` to replace the old `minpv` mode. Please check your automations and update them accordingly.")
                        # setting the hardcoded mode 'smart' instead of 'minpv' to avoid errors in EVCC
                        option = "smart"
                    elif option == "pv":
                        _LOGGER.info(f"The option 'pv' for the mode-select is no longer supported by EVCC - you should update your automation replacing 'pv' with 'smart'")
                        option = "smart"

                await self.coordinator.async_write_tag(self.tag, option, self)

            #_LOGGER.info(f"{self.tag} CHANGED to '{option}'")
            self._check_tags(option)

        except ValueError:
            return "unavailable"