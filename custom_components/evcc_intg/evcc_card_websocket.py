import logging
from datetime import timedelta
from typing import Final

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from . import EvccDataUpdateCoordinator, Tag
from .const import DOMAIN
from .pyevcc_ha.const import JSONKEY_EVOPT

_LOGGER: logging.Logger = logging.getLogger(__package__)

# on-demand request/response commands that allow frontend cards (e.g. hass-evcc-card) to fetch evcc
# data that does not map well to entities: tariff/forecast time-series, the detailed charging
# session history, the energy history of the meters and a read-only charging-plan preview. The card
# calls these via 'hass.callWS(...)' over the already authorized HA websocket connection - so
# ha-evcc performs the actual evcc call server-side (no CORS/mixed-content issues, no additional
# entities and no recorder load). The commands are registered once (globally) and resolve the
# target config-entry at call time via the provided 'entry_id'.

# advertised via the 'evcc_intg/capabilities' command - so a card can check what is supported
SUPPORTED_COMMANDS: Final = ["forecast", "sessions", "energy_history", "plan_preview", "optimizer"]
TARIFF_KINDS: Final = ["grid", "feedin", "solar", "planner"]
PLAN_PREVIEW_KINDS: Final = ["soc", "energy"]
ENERGY_HISTORY_AGGREGATES: Final = ["15m", "hour", "day", "month"]
# the longest range per aggregate: evcc answers '15m' and 'hour' with every slot of the range, so
# the size grows with the range (15m: ~5 MB per month with 16 meters) - a year would be ~60 MB that
# evcc, ha-evcc and the websocket connection have to handle at once. A calendar month (15m) and a
# quarter (hour) fit, one day more covers daylight saving time and any time zone offset. 'day'
# and 'month' carry only the slots with data, so they need no limit
ENERGY_HISTORY_MAX_RANGE: Final = {"15m": timedelta(days=32), "hour": timedelta(days=93)}


def coordinator_for(hass: HomeAssistant, connection, msg) -> EvccDataUpdateCoordinator | None:
    # hass.data[DOMAIN] maps 'entry_id -> coordinator' (+ a 'manifest_version' string entry) - so an
    # explicit type check ignores that string value (and also handles any unknown entry_id)
    coordinator = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if not isinstance(coordinator, EvccDataUpdateCoordinator):
        connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"unknown entry_id '{msg['entry_id']}'")
        return None
    return coordinator


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/forecast",
    vol.Required("entry_id"): str,
    vol.Required("kind"): vol.In(TARIFF_KINDS),
})
@websocket_api.async_response
async def extension_forecast_data(hass: HomeAssistant, connection, msg):
    coordinator = coordinator_for(hass, connection, msg)
    if coordinator is not None:
        rates = await coordinator.bridge.evcc_card_read_tariff(msg["kind"])
        # the rates carry no unit field - tell the card whether the 'value' fields are a price
        # (currency/kWh) or CO2 (g/kWh, when smartCostType is 'co2'), same enrichment as ws_plan_preview
        connection.send_result(msg["id"], {
            "kind": msg["kind"],
            **rates,
            "smartCostType": coordinator._cost_type,
            "currency": coordinator._currency,
        })


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/sessions",
    vol.Required("entry_id"): str,
    vol.Optional("year"): int,
    vol.Optional("month"): int,
})
@websocket_api.async_response
async def extension_session_data(hass: HomeAssistant, connection, msg):
    coordinator = coordinator_for(hass, connection, msg)
    if coordinator is not None:
        sessions = await coordinator.bridge.evcc_card_read_sessions_raw(msg.get("year", None), msg.get("month", None))
        connection.send_result(msg["id"], {"sessions": sessions})


def rfc3339_timestamp(value) -> str:
    # evcc parses 'from' and 'to' as RFC3339 and rejects a timestamp without a time zone offset -
    # so we check this here (the card gets a proper error message) and pass the timestamp on in
    # a normalized form
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if parsed is None or parsed.tzinfo is None:
        raise vol.Invalid("expected an RFC3339 timestamp with a time zone offset")
    return parsed.isoformat()


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/energy_history",
    vol.Required("entry_id"): str,
    # 'from' and 'to' are optional for evcc, but without them evcc reads its complete history - so
    # we require them (and limit the range for '15m' and 'hour', see ENERGY_HISTORY_MAX_RANGE)
    vol.Required("from"): rfc3339_timestamp,
    vol.Required("to"): rfc3339_timestamp,
    vol.Required("aggregate"): vol.In(ENERGY_HISTORY_AGGREGATES),
    vol.Optional("grouped"): bool,
    vol.Optional("group"): str,
    vol.Optional("name"): str,
    vol.Optional("title"): str,
})
@websocket_api.async_response
async def extension_energy_history(hass: HomeAssistant, connection, msg):
    max_range = ENERGY_HISTORY_MAX_RANGE.get(msg["aggregate"], None)
    if max_range is not None and dt_util.parse_datetime(msg["to"]) - dt_util.parse_datetime(msg["from"]) > max_range:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT,
                              f"the range of the '{msg['aggregate']}' aggregate is limited to {max_range.days} days")
        return

    coordinator = coordinator_for(hass, connection, msg)
    if coordinator is None:
        return

    params = {"from": msg["from"], "to": msg["to"], "aggregate": msg["aggregate"]}
    # one series per group instead of one per meter title
    if msg.get("grouped", False):
        params["grouped"] = "true"
    # an empty filter value is ignored by evcc anyway
    for a_filter in ["group", "name", "title"]:
        if msg.get(a_filter, None):
            params[a_filter] = msg[a_filter]

    series = await coordinator.bridge.evcc_card_read_energy_history(params)

    # the grid series carry 'cost' and 'returnCost' fields without a unit - so we add the currency
    # (same enrichment as for the forecast and the plan preview)
    connection.send_result(msg["id"], {
        "series": series,
        "currency": coordinator._currency,
    })


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/plan_preview",
    vol.Required("entry_id"): str,
    vol.Required("loadpoint"): int,
    vol.Required("kind"): vol.In(PLAN_PREVIEW_KINDS),
    vol.Required("value"): vol.Coerce(str),
    vol.Required("timestamp"): str,
})
@websocket_api.async_response
async def extension_plan_preview(hass: HomeAssistant, connection, msg):
    coordinator = coordinator_for(hass, connection, msg)
    if coordinator is None:
        return

    lp_idx = str(msg["loadpoint"])
    result = await coordinator.bridge.evcc_card_read_loadpoint_plan_static_preview(lp_idx, msg["kind"], msg["value"], msg["timestamp"])

    # enrich the raw evcc response with the cost type and currency so the card knows whether
    # the plan slot 'value' fields represent a price (EUR/kWh) or CO2 (g/kWh)
    result["smartCostType"] = coordinator._cost_type
    result["currency"] = coordinator._currency
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/optimizer",
    vol.Required("entry_id"): str,
})
@callback
def extension_optimizer(hass: HomeAssistant, connection, msg):
    coordinator = coordinator_for(hass, connection, msg)
    if coordinator is None:
        return

    # the (experimental) evcc optimizer result and the battery soc forecast evcc derives from it - both
    # are pushed by evcc via its websocket and already part of the coordinator data, so no request to
    # evcc is needed. Passed through as received; both are 'None' while the optimizer is not active
    data = coordinator.data or {}
    battery = data.get(Tag.BATTERY.json_key)
    connection.send_result(msg["id"], {
        "evopt": data.get(JSONKEY_EVOPT),
        "batteryForecast": battery.get("forecast") if isinstance(battery, dict) else None,
    })


@websocket_api.websocket_command({
    vol.Required("type"): "evcc_intg/capabilities",
    vol.Optional("entry_id"): str,
})
@callback
def extension_capabilities(hass: HomeAssistant, connection, msg):
    version = hass.data.get(DOMAIN, {}).get("manifest_version", "UNKNOWN")
    result = {"version": version, "commands": SUPPORTED_COMMANDS}

    # a frontend card that wants to target a specific loadpoint (e.g. for the
    # 'plan_preview' command) needs the evcc loadpoint index (1-based) - but that
    # index is not exposed through any entity state or attribute. The integration
    # knows it (it is the key of coordinator._loadpoint), so we hand out the
    # id -> index mapping here. 'entry_id' is optional for this command, so the
    # loadpoint list is only added when a matching coordinator is available.
    coordinator = hass.data.get(DOMAIN, {}).get(msg.get("entry_id"))
    if isinstance(coordinator, EvccDataUpdateCoordinator):
        result["loadpoints"] = [
            {
                "index": int(a_lp_key),
                "id": a_lp_cfg.get("id"),
                "name": a_lp_cfg.get("name"),
                "heating": a_lp_cfg.get("is_heating", False),
                "disabled": a_lp_cfg.get("is_disabled", False),
            }
            for a_lp_key, a_lp_cfg in coordinator._loadpoint.items()
        ]

    connection.send_result(msg["id"], result)


@callback
def async_register_evcc_card_websocket_commands(hass: HomeAssistant):
    websocket_api.async_register_command(hass, extension_forecast_data)
    websocket_api.async_register_command(hass, extension_session_data)
    websocket_api.async_register_command(hass, extension_energy_history)
    websocket_api.async_register_command(hass, extension_plan_preview)
    websocket_api.async_register_command(hass, extension_optimizer)
    websocket_api.async_register_command(hass, extension_capabilities)
