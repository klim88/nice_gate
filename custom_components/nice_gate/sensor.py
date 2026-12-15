"""Small read-only diagnostics set; no unsupported configuration controls."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, CONF_DEVICE_ID, CONF_DEVICE_NAME
from .nice_gate_core.inspection import MODULES


FIELDS = (
    ('status_text', 'Отображаемое состояние', 'mdi:gate'),
    ('state_source', 'Источник состояния', 'mdi:source-branch'),
    ('event_stream', 'Приём событий', 'mdi:lan-connect'),
    ('event_count', 'Принято событий', 'mdi:counter'),
    ('status_requests', 'Контрольных опросов', 'mdi:counter'),
    ('connection_count', 'Подключений', 'mdi:counter'),
    ('last_event', 'Последнее событие', 'mdi:clock-outline'),
    ('last_observation', 'Последнее подтверждение состояния', 'mdi:clock-check-outline'),
    ('transport', 'Канал связи', 'mdi:lan'),
    ('interface_product', 'Модель Wi-Fi модуля', 'mdi:router-wireless'),
    ('interface_version_firmware', 'Прошивка Wi-Fi модуля', 'mdi:chip'),
    ('interface_version_hardware', 'Аппаратная версия Wi-Fi модуля', 'mdi:chip'),
    ('product', 'Модель привода', 'mdi:gate'),
    ('version_firmware', 'Прошивка привода', 'mdi:chip'),
    ('version_hardware', 'Аппаратная версия привода', 'mdi:chip'),
    ('diagnostic_code', 'Диагностический код', 'mdi:information-outline'),
    ('cause_code', 'Код причины', 'mdi:information-outline'),
    ('bluebus_error', 'Код ошибки BlueBUS', 'mdi:alert-outline'),
    ('manoeuvre_count', 'Счётчик манёвров привода', 'mdi:counter'),
)


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([NiceGateDiagnostic(coordinator, entry, *field) for field in FIELDS]
        + [NiceGateModuleDiagnostic(coordinator, entry, key, label) for key,label in MODULES.items()]
        + [NiceGateModuleDiagnostic(coordinator, entry, 'events', 'Журнал последних событий')])


class NiceGateDiagnostic(CoordinatorEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry, key, label, icon):
        super().__init__(coordinator)
        self.key = key
        self.entry = entry
        self._attr_unique_id = entry.entry_id+'_diagnostic_'+key
        self._attr_name = entry.data.get(CONF_DEVICE_NAME, 'Ворота')+' '+label
        self._attr_icon = icon

    @property
    def device_info(self):
        return {'identifiers': {(DOMAIN, self.entry.data[CONF_DEVICE_ID])}}

    @property
    def native_value(self):
        owner = self.coordinator
        session = owner.session
        key = self.key
        if key == 'status_text':
            if owner.last_status_error:
                return 'Нет связи'
            return {
                'closed': 'Закрыты', 'open': 'Открыты',
                'opening': 'Открываются', 'closing': 'Закрываются',
                'stopped': 'Остановлены',
            }.get(owner.data.status if owner.data else None, 'Неизвестно')
        if key == 'state_source': return owner.state_source
        if key == 'event_stream': return 'connected' if session and session.event_stream_active else 'disconnected'
        if key == 'event_count': return session.event_count if session else None
        if key == 'status_requests': return session.status_request_count if session else None
        if key == 'connection_count': return session.connection_count if session else None
        if key == 'last_event': return owner.last_event
        if key == 'last_observation': return owner.last_observation
        if key == 'transport': return owner.data.transport if owner.data else None
        if key in {'diagnostic_code','cause_code','bluebus_error','manoeuvre_count'}:
            return getattr(owner.data,key,None)
        return getattr(owner.device_metadata, key, None)


class NiceGateModuleDiagnostic(CoordinatorEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    def __init__(self, owner, entry, key, label):
        super().__init__(owner)
        self.entry, self.key = entry, key
        self._attr_unique_id = entry.entry_id+'_inspection_'+key
        self._attr_name = entry.data.get(CONF_DEVICE_NAME, 'Ворота')+' '+label
        self._attr_icon = 'mdi:clipboard-search-outline'

    @property
    def available(self):return True  # Offline/rejected are explicit report states.

    @property
    def device_info(self):return {'identifiers': {(DOMAIN, self.entry.data[CONF_DEVICE_ID])}}

    @property
    def native_value(self):
        m=self.coordinator.inspection
        return len(m.events) if self.key=='events' else m.report(self.key)['status']

    @property
    def extra_state_attributes(self):
        m=self.coordinator.inspection
        if self.key=='events':return {'events':list(m.events),'capacity':12,'read_only':True}
        return m.report(self.key)
