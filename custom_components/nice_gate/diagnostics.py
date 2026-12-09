"""Allowlisted cached diagnostics; no credentials, users, locations or polling."""
from .const import DOMAIN
from .nice_gate_core.inspection import MODULES

async def async_get_config_entry_diagnostics(hass, entry):
    owner=hass.data.get(DOMAIN,{}).get(entry.entry_id)
    if owner is None:return {'loaded':False}
    metadata=owner.device_metadata
    return {'version':'0.8.2','loaded':True,
        'access':owner.credential_access.diagnostics(),
        'identity':{k:getattr(metadata,k,None) for k in ('interface_product','interface_version_firmware','product','version_firmware')},
        'connection':{'event_stream_active':bool(owner.session and owner.session.event_stream_active),
            'state_source':owner.state_source,'last_observation':owner.last_observation,
            'last_event':owner.last_event,'last_status_error':owner.last_status_error,
            'inspection_requests':getattr(owner.session,'inspection_requests',0),
            'transport':owner.data.transport if owner.data else None},
        'modules':{k:owner.inspection.report(k) for k in MODULES},
        'events':list(owner.inspection.events)}
