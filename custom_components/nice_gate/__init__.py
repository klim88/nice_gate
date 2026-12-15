from __future__ import annotations

import logging
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started

from .actions import ACTIONS, ACTION_BY_SERVICE
from .const import CONF_DEVICE_ID, DOMAIN, PLATFORMS
from .coordinator import NiceGateDataUpdateCoordinator
from .inspection import CONF_MODULES
from .nice_gate_core.inspection import MODULES

SERVICE_ACTIONS = tuple(action.service for action in ACTIONS)
_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_DEVICE_ID): str,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    if DOMAIN in config:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": config_entries.SOURCE_IMPORT},
                data=config[DOMAIN],
            )
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coordinator = NiceGateDataUpdateCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception as exc:
        _LOGGER.warning("Nice Gate initial refresh failed; entities will keep retrying: %s", exc)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    try:
        await coordinator.inspection.async_load()
    except Exception:
        _LOGGER.warning('Nice Gate optional inspection cache could not be loaded')
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    _register_services(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(async_at_started(hass, coordinator.async_after_start))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id, None)
        if coordinator is not None:
            await coordinator.async_close()
    return unload_ok


def _register_services(hass: HomeAssistant) -> None:
    async def inspect_service(call):
        owners = hass.data.get(DOMAIN, {})
        entry_id = call.data.get('entry_id')
        if entry_id:
            owner = owners.get(entry_id)
        elif len(owners) == 1:
            owner = next(iter(owners.values()))
        else:
            raise RuntimeError('Select one Nice Gate entry')
        if owner is None:
            raise RuntimeError('Nice Gate entry not loaded')
        await owner.inspection.async_check(call.data.get('module'))

    if not hass.services.has_service(DOMAIN, 'inspect_modules'):
        async_register_admin_service(hass, DOMAIN, 'inspect_modules', inspect_service,
            schema=vol.Schema({vol.Optional('entry_id'): str,
                               vol.Optional('module'): vol.In(MODULES)}))

    async def handle_service(call) -> None:
        coordinators = hass.data.get(DOMAIN, {})
        if not coordinators:
            raise RuntimeError("No Nice Gate config entries are loaded")
        device_id = call.data.get(CONF_DEVICE_ID)
        coordinator = None
        if device_id:
            for item in coordinators.values():
                if item.entry.data.get(CONF_DEVICE_ID) == device_id:
                    coordinator = item
                    break
        if coordinator is None:
            coordinator = next(iter(coordinators.values()))
        action = ACTION_BY_SERVICE[call.service]
        await coordinator.async_send_command(action.key)

    schema = vol.Schema({vol.Optional(CONF_DEVICE_ID): str})
    for service in SERVICE_ACTIONS:
        if not hass.services.has_service(DOMAIN, service):
            hass.services.async_register(DOMAIN, service, handle_service, schema=schema)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    owner = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if owner is not None:
        previous = {k:v for k,v in owner._runtime_options.items() if k != CONF_MODULES}
        current = {k:v for k,v in entry.options.items() if k != CONF_MODULES}
        if previous == current:
            owner._runtime_options = dict(entry.options)
            owner.inspection.set_options(entry.options)
            return  # Changing read-module flags must not reconnect the gate.
    await hass.config_entries.async_reload(entry.entry_id)
