from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import selector

from .actions import (
    ACTION_BY_KEY,
    ACTIONS,
    CONF_ACTION_DASHBOARD,
    CONF_ACTION_NAME,
    CONF_ACTION_OPTIONS,
    CONF_ACTION_YANDEX,
    normalize_action_options,
)
from .const import (
    CONF_CLOUD_ID,
    CONF_CONNECTION_MODE,
    CONF_DEVICE_ID,
    CONF_DEVICE_INDEX,
    CONF_DEVICE_NAME,
    CONF_HOME_ID,
    CONF_LOCAL_HOST,
    CONF_LOCAL_PORT,
    CONF_PERMISSION,
    CONF_PRODUCT_TYPE,
    DOMAIN,
)
from .nice_gate_core import (
    CONNECTION_MODE_CLOUD,
    CONNECTION_MODE_LOCAL_FIRST,
    CONNECTION_MODE_LOCAL_ONLY,
    DEFAULT_LOCAL_PORT,
    NiceGateSession,
)
from .inspection import CONF_MODULES, InspectionModules
from .nice_gate_core.inspection import MODULES
from .credential_access import CONF_ACCESS, SAVED, CLOUD, mode as access_mode

CONF_ACTION_KEY = "action_key"
CONF_ACTION_TITLE = "action_title"
CONF_SHOW_DASHBOARD = "show_dashboard"
CONF_EXPOSE_YANDEX = "expose_yandex"
CONNECTION_MODE_OPTIONS = {
    CONNECTION_MODE_CLOUD: "Cloud only",
    CONNECTION_MODE_LOCAL_FIRST: "Local first, cloud fallback",
    CONNECTION_MODE_LOCAL_ONLY: "Local only",
}


class NiceGateConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._username: str | None = None
        self._password: str | None = None
        self._devices = []

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return NiceGateOptionsFlow(config_entry)

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            try:
                session = await self.hass.async_add_executor_job(
                    NiceGateSession.login,
                    username,
                    password,
                )
                devices = session.devices()
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                self._username = username
                self._password = password
                self._devices = devices
                if len(devices) == 1:
                    return await self._create_entry_for_device(devices[0])
                return await self.async_step_device()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME): str,
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_device(self, user_input=None):
        errors = {}
        options = {
            str(device.index): f"{device.name or device.device_id} ({device.product_type or 'Nice'})"
            for device in self._devices
        }
        if user_input is not None:
            selected_index = int(user_input[CONF_DEVICE_INDEX])
            for device in self._devices:
                if device.index == selected_index:
                    return await self._create_entry_for_device(device)
            errors["base"] = "unknown_device"

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE_INDEX): vol.In(options)}),
            errors=errors,
        )

    async def async_step_import(self, import_config):
        self._username = import_config[CONF_USERNAME]
        self._password = import_config[CONF_PASSWORD]
        requested_device_id = import_config.get(CONF_DEVICE_ID)
        try:
            session = await self.hass.async_add_executor_job(
                NiceGateSession.login,
                self._username,
                self._password,
            )
            devices = session.devices()
        except Exception:
            return self.async_abort(reason="cannot_connect")
        if requested_device_id:
            for device in devices:
                if device.device_id == requested_device_id:
                    return await self._create_entry_for_device(device)
            return self.async_abort(reason="unknown_device")
        if not devices:
            return self.async_abort(reason="cannot_connect")
        return await self._create_entry_for_device(devices[0])

    async def _create_entry_for_device(self, device):
        await self.async_set_unique_id(device.device_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=device.name or device.device_id,
            data={
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_DEVICE_ID: device.device_id,
                CONF_DEVICE_NAME: device.name or device.device_id,
                CONF_CLOUD_ID: device.cloud_id,
                CONF_PRODUCT_TYPE: device.product_type,
                CONF_HOME_ID: device.home_id,
                CONF_PERMISSION: device.permission,
            },
        )


class NiceGateOptionsFlow(config_entries.OptionsFlow):
    def __init__(self, config_entry) -> None:
        self._entry = config_entry
        self._username: str | None = config_entry.data.get(CONF_USERNAME)
        self._password: str | None = config_entry.data.get(CONF_PASSWORD)
        self._devices = []
        self._selected_action_key: str | None = None

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["account", "connection", "actions", "modules", "inspection", "access"],
        )

    async def async_step_access(self, user_input=None):
        if user_input is not None:
            options = dict(self._entry.options)
            options[CONF_ACCESS] = user_input[CONF_ACCESS]
            return self.async_create_entry(title='', data=options)
        return self.async_show_form(step_id='access', data_schema=vol.Schema({
            vol.Required(CONF_ACCESS, default=access_mode(self._entry)): vol.In({
                SAVED: 'Сохранённые ключи NHK + резервный вход MyNice',
                CLOUD: 'Как раньше: вход MyNice при создании сессии'})}))

    async def async_step_modules(self, user_input=None):
        if user_input is not None:
            options = dict(self._entry.options)
            flags = dict(options.get(CONF_MODULES, {}))
            flags.update({key: user_input.get(key) is True for key in MODULES})
            options[CONF_MODULES] = flags
            return self.async_create_entry(title='', data=options)
        flags = InspectionModules.flags(self._entry.options)
        return self.async_show_form(step_id='modules', data_schema=vol.Schema({
            vol.Required(key, default=flags[key]): bool for key in MODULES}))

    async def async_step_inspection(self, user_input=None):
        owner = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
        errors = {}
        if user_input is not None and user_input.get('confirm_reading') is True and owner is not None:
            try:
                await owner.inspection.async_check()
            except Exception:
                errors['base'] = 'inspection_busy'
        if owner is None:
            report = 'Интеграция не загружена; запросы не выполнялись.'
        else:
            lines=[]
            for key, label in MODULES.items():
                item=owner.inspection.report(key)
                lines.append('**'+label+'**: '+item['status'])
                if item.get('reason'):lines.append(item['reason'])
                if item.get('checked_at'):lines.append('Проверено (UTC): '+item['checked_at'])
                names={'users':'Подтверждённых пользователей','admins':'Администраторов',
                    'pending':'Ожидают подтверждения','role':'Роль интеграции',
                    'receiver_product':'Модель приёмника','receiver_firmware':'Прошивка приёмника',
                    'maintenance_count_raw':'Счётчик обслуживания — исходные данные',
                    'maneuvers_raw':'Счётчик манёвров — исходные данные',
                    'io_descriptor':'Описание входов/выходов','hardware_descriptor':'Описание питания/мотора',
                    'auto_close_info':'Метаданные автозакрытия — только чтение'}
                roles={'admin':'Администратор','user':'Пользователь','disable':'Отключено',
                    'wait':'Ожидает подтверждения','unverified':'Не подтверждена'}
                for field,value in item.get('values',{}).items():
                    if field=='role':value=roles.get(value,'Не подтверждена')
                    if isinstance(value,dict):value=str(value.get('bytes',0))+' байт; смысл/масштаб не подтверждены'
                    lines.append(names.get(field,field)+': '+str(value))
                for field,value in item.get('fields',{}).items():
                    lines.append(names.get(field,field)+': '+value.get('reason','Не прочитано'))
            report='\n\n'.join(lines)
        return self.async_show_form(step_id='inspection', data_schema=vol.Schema({
            vol.Required('confirm_reading', default=False): bool}),
            description_placeholders={'report':report}, errors=errors,
            last_step=False)

    async def async_step_connection(self, user_input=None):
        errors = {}
        current_mode = self._entry.options.get(
            CONF_CONNECTION_MODE,
            self._entry.data.get(CONF_CONNECTION_MODE, CONNECTION_MODE_CLOUD),
        )
        current_host = self._entry.options.get(
            CONF_LOCAL_HOST,
            self._entry.data.get(CONF_LOCAL_HOST, ""),
        )
        current_port = self._entry.options.get(
            CONF_LOCAL_PORT,
            self._entry.data.get(CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT),
        )

        if user_input is not None:
            mode = user_input[CONF_CONNECTION_MODE]
            local_host = (user_input.get(CONF_LOCAL_HOST) or "").strip()
            local_port = int(user_input.get(CONF_LOCAL_PORT) or DEFAULT_LOCAL_PORT)
            if mode in {CONNECTION_MODE_LOCAL_ONLY, CONNECTION_MODE_LOCAL_FIRST} and not local_host:
                errors[CONF_LOCAL_HOST] = "required"
            else:
                options = dict(self._entry.options)
                options[CONF_CONNECTION_MODE] = mode
                options[CONF_LOCAL_HOST] = local_host
                options[CONF_LOCAL_PORT] = local_port
                return self.async_create_entry(title="", data=options)

        return self.async_show_form(
            step_id="connection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CONNECTION_MODE, default=current_mode): vol.In(CONNECTION_MODE_OPTIONS),
                    vol.Optional(CONF_LOCAL_HOST, default=current_host): str,
                    vol.Optional(CONF_LOCAL_PORT, default=current_port): vol.Coerce(int),
                }
            ),
            errors=errors,
        )

    async def async_step_account(self, user_input=None):
        errors = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            password = user_input.get(CONF_PASSWORD) or self._password
            try:
                session = await self.hass.async_add_executor_job(
                    NiceGateSession.login,
                    username,
                    password,
                )
                devices = session.devices()
            except Exception:
                errors["base"] = "cannot_connect"
            else:
                self._username = username
                self._password = password
                self._devices = devices
                if len(devices) == 1:
                    return await self._update_entry_for_device(devices[0])
                return await self.async_step_device()

        return self.async_show_form(
            step_id="account",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_USERNAME, default=self._username or ""): str,
                    vol.Optional(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_device(self, user_input=None):
        errors = {}
        options = {
            str(device.index): f"{device.name or device.device_id} ({device.product_type or 'Nice'})"
            for device in self._devices
        }
        current_device_id = self._entry.data.get(CONF_DEVICE_ID)
        current_index = next(
            (str(device.index) for device in self._devices if device.device_id == current_device_id),
            next(iter(options), ""),
        )

        if user_input is not None:
            selected_index = int(user_input[CONF_DEVICE_INDEX])
            for device in self._devices:
                if device.index == selected_index:
                    return await self._update_entry_for_device(device)
            errors["base"] = "unknown_device"

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema({vol.Required(CONF_DEVICE_INDEX, default=current_index): vol.In(options)}),
            errors=errors,
        )

    async def async_step_actions(self, user_input=None):
        action_options = normalize_action_options(self._entry.options)
        choices = {}
        for action in ACTIONS:
            config = action_options[action.key]
            flags = []
            if config[CONF_ACTION_DASHBOARD]:
                flags.append("HA button")
            if config[CONF_ACTION_YANDEX]:
                flags.append("Yandex switch")
            suffix = f" [{', '.join(flags)}]" if flags else ""
            choices[action.key] = f"{config[CONF_ACTION_NAME]} ({action.key}){suffix}"

        if user_input is not None:
            self._selected_action_key = user_input[CONF_ACTION_KEY]
            return await self.async_step_action()

        return self.async_show_form(
            step_id="actions",
            data_schema=vol.Schema({vol.Required(CONF_ACTION_KEY): vol.In(choices)}),
        )

    async def async_step_action(self, user_input=None):
        if not self._selected_action_key or self._selected_action_key not in ACTION_BY_KEY:
            return await self.async_step_actions()

        action = ACTION_BY_KEY[self._selected_action_key]
        options = dict(self._entry.options)
        action_options = normalize_action_options(options)
        current = action_options[action.key]

        if user_input is not None:
            name = (user_input.get(CONF_ACTION_TITLE) or action.default_name).strip()
            action_options[action.key] = {
                CONF_ACTION_NAME: name or action.default_name,
                CONF_ACTION_DASHBOARD: bool(user_input.get(CONF_SHOW_DASHBOARD)),
                CONF_ACTION_YANDEX: bool(user_input.get(CONF_EXPOSE_YANDEX)),
            }
            options[CONF_ACTION_OPTIONS] = action_options
            return self.async_create_entry(title="", data=options)

        return self.async_show_form(
            step_id="action",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACTION_TITLE, default=current[CONF_ACTION_NAME]): str,
                    vol.Required(CONF_SHOW_DASHBOARD, default=current[CONF_ACTION_DASHBOARD]): bool,
                    vol.Required(CONF_EXPOSE_YANDEX, default=current[CONF_ACTION_YANDEX]): bool,
                }
            ),
            description_placeholders={
                "action_key": action.key,
                "service_name": action.service,
            },
        )

    async def _update_entry_for_device(self, device):
        data = dict(self._entry.data)
        data.update(
            {
                CONF_USERNAME: self._username,
                CONF_PASSWORD: self._password,
                CONF_DEVICE_ID: device.device_id,
                CONF_DEVICE_NAME: device.name or device.device_id,
                CONF_CLOUD_ID: device.cloud_id,
                CONF_PRODUCT_TYPE: device.product_type,
                CONF_HOME_ID: device.home_id,
                CONF_PERMISSION: device.permission,
            }
        )
        self.hass.config_entries.async_update_entry(
            self._entry,
            title=device.name or device.device_id,
            data=data,
        )
        await self.hass.config_entries.async_reload(self._entry.entry_id)
        return self.async_create_entry(title="", data=dict(self._entry.options))
