"""Optional manual-only read modules sharing the existing coordinator session."""
from __future__ import annotations
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from homeassistant.helpers.storage import Store
from .nice_gate_core.inspection import MODULES, READS, ReadFailure

CONF_MODULES = 'inspection_modules'
STATES = {'off':'Выключено','not_read':'Не проверено','reading':'Чтение',
          'waiting':'Ожидает покоя ворот','available':'Доступно','partial':'Частично доступно',
          'rejected':'Отклонено устройством','no_connection':'Нет связи',
          'undecoded':'Формат неизвестен','error':'Ошибка чтения'}


class InspectionModules:
    def __init__(self, owner):
        self.owner=owner
        self.enabled=self.flags(owner.entry.options)
        self.records={k:{'state':'not_read','values':{}} for k in MODULES}
        self.t4_rejection=None
        self.events=[]
        self._running=False
        self._store=Store(owner.hass,1,'nice_gate_inspection_'+owner.entry.entry_id)
        self._closed=False
        self._scope=None

    @staticmethod
    def flags(options):
        raw=options.get(CONF_MODULES,{})
        return {k:isinstance(raw,dict) and raw.get(k) is True for k in MODULES}

    def identity(self):
        m=self.owner.device_metadata
        fields=[self.owner.entry.data.get('device_id')]
        fields.append(self.owner.data.transport if self.owner.data else None)
        fields += [getattr(m,k,None) for k in ('interface_product','interface_version_firmware','product','version_firmware')]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    async def async_load(self):
        self._scope=self.identity()
        data=await self._store.async_load()
        if isinstance(data,dict) and data.get('identity')==self.identity():
            records=data.get('records',{})
            for k in MODULES:
                r=records.get(k,{})
                if r.get('state') in STATES and isinstance(r.get('values'),dict):self.records[k]=r
            rejection=data.get('t4_rejection')
            if rejection=='NHK 5 — команда не поддерживается':self.t4_rejection=rejection
        # No inspection or replay happens on HA startup, option changes or load.

    async def async_save(self):
        if not self._closed:
            await self._store.async_save({'identity':self.identity(),
                'records':self.records,'t4_rejection':self.t4_rejection})

    def report(self,module):
        r=dict(self.records[module])
        if not self.enabled[module]:r['state']='off'
        return {**r,'status':STATES.get(r['state'],'Не проверено'),'enabled':self.enabled[module],
                'source':'NHK PAIRINGS' if module=='users' else 'NHK T4_REQUEST / DMP',
                'read_only':True}

    def guard(self):
        o=self.owner
        if self._closed or o._closed:raise ReadFailure('no_connection','Интеграция выгружается')
        if (getattr(o,'_command_pending',0) or getattr(o,'_post_command_refresh_tasks',set())
            or (o.data and o.data.status in ('opening','closing'))):
            raise ReadFailure('waiting','Чтение уступило управлению или движению ворот')
        if not o.session or not o.session.event_stream_active or o.last_status_error or not o.last_observation:
            raise ReadFailure('no_connection','Нет свежего подтверждения связи')
        try:age=(datetime.now(timezone.utc)-datetime.fromisoformat(o.last_observation)).total_seconds()
        except (ValueError,TypeError):age=999
        if age>75 or not o.data or o.data.status not in ('closed','open','stopped'):
            raise ReadFailure('no_connection','Положение неизвестно или устарело; дождитесь контрольного опроса')

    async def read_one(self,module,spec=None):
        # Acquire/release per request: user commands can run between reads.
        self.guard()
        async with self.owner._operation_lock:
            self.guard();session=self.owner.session
            def execute():
                self.guard()
                return session.inspect_read(module,spec,self.owner.device_index)
            result=await self.owner.hass.async_add_executor_job(execute)
            if self._closed or session is not self.owner.session:
                raise ReadFailure('no_connection','Сессия изменилась во время чтения')
            return result

    async def async_check(self, module=None):
        if module is not None and module not in MODULES:raise ValueError('Unknown module')
        if self._running:raise ReadFailure('waiting','Проверка уже выполняется; новая не добавлена в очередь')
        self._running=True
        try:
            for key in MODULES:
                if not self.enabled[key] or module not in (None,key):continue
                scope=self.identity()
                if self._scope is not None and scope!=self._scope:
                    self.t4_rejection=None
                    self.records={k:{'state':'not_read','values':{}} for k in MODULES}
                self._scope=scope
                values={};errors={}
                self.records[key]={'state':'reading','values':{}}
                self.owner.async_update_listeners()
                try:
                    self.guard()
                    if key!='users' and self.t4_rejection:
                        raise ReadFailure('rejected',self.t4_rejection,t4_rejected=True)
                    if key=='users':values=await self.read_one(key)
                    else:
                        for label,spec in READS[key]:
                            try:values[label]=await self.read_one(key,spec)
                            except ReadFailure as err:
                                if err.t4_rejected:raise
                                errors[label]={'state':err.state,'reason':err.reason}
                                if err.state in ('waiting','no_connection'):raise
                            await asyncio.sleep(0)  # Yield before another request.
                    state='partial' if values and errors else ('available' if values else
                        ('rejected' if errors and all(x['state']=='rejected' for x in errors.values()) else 'undecoded'))
                    self.records[key]={'state':state,'values':values,'fields':errors}
                except ReadFailure as err:
                    if err.t4_rejected:self.t4_rejection=err.reason
                    self.records[key]={'state':err.state,'reason':err.reason,'values':values,'fields':errors}
                except Exception as err:
                    # Exception strings/XML may contain credentials or identities.
                    self.records[key]={'state':'error','reason':type(err).__name__,'values':values}
                self.records[key]['checked_at']=datetime.now(timezone.utc).isoformat()
                await self.async_save();self.owner.async_update_listeners()
        finally:self._running=False
        return {k:self.report(k) for k in MODULES}

    def observe_event(self,data,received):
        record={'received_at':received,'status':data.status or None,
                'obstruct':data.obstruct if data.obstruct in ('0','1') else None}
        if record['status'] is None and record['obstruct'] is None:return
        self.events.append(record);self.events=self.events[-12:]

    def set_options(self,options):
        self.enabled=self.flags(options)
        self.owner.async_update_listeners()

    def close(self):self._closed=True
