"""Bounded read-only inspection adapted from Jordi-14 v0.9.0 (MIT).

PAIRINGS summaries and DMP GET/INFO only. No enrollment, SET, CHANGE, radio
learning, reset, calibration or arbitrary register API exists in this module.
See ../UPSTREAM_LICENSE. Raw identities/XML are never retained in reports.
"""
from __future__ import annotations
import base64
import hashlib
import secrets
import xml.etree.ElementTree as ET
from .nhk import NHKError, _attr, _next_msg_id, format_message, parse_nhk_error

MODULES = {
    'users': 'Пользователи и права',
    'receiver': 'Приёмник и пульты',
    'controller': 'Диагностика контроллера',
    'pro': 'Pro — проверка поддержки',
}
# (address, endpoint, group, parameter, operation, interpretation)
READS = {
    'receiver': [('receiver_product', (0,10,0,9,0x19,'ascii')),
                 ('receiver_firmware', (0,10,0,11,0x19,'ascii'))],
    'controller': [('maintenance_count_raw', (0,3,4,0xB2,0x19,'raw')),
                   ('maneuvers_raw', (0,3,4,0xB3,0x19,'raw')),
                   ('io_descriptor', (0,3,4,0xD1,0x09,'raw')),
                   ('hardware_descriptor', (0,3,4,0xD2,0x09,'raw'))],
    'pro': [('auto_close_info', (0,3,4,0x80,0x09,'raw'))],
}
ALLOWED_READS = frozenset(row for rows in READS.values() for _,row in rows)


class ReadFailure(RuntimeError):
    def __init__(self, state, reason, *, t4_rejected=False):
        super().__init__(reason)
        self.state, self.reason, self.t4_rejected = state, reason, t4_rejected


def response_root(xml, kind):
    if not isinstance(xml,str) or len(xml.encode('utf-8'))>65536:
        raise ReadFailure('undecoded','Ответ превышает безопасный размер')
    if '<!DOCTYPE' in xml.upper() or '<!ENTITY' in xml.upper():
        raise ReadFailure('undecoded','Недопустимая структура XML')
    try:root=ET.fromstring(xml)
    except ET.ParseError:raise ReadFailure('undecoded','Неверный XML') from None
    if root.tag!='Response' or root.get('type')!=kind:
        raise ReadFailure('undecoded','Ответ другого типа')
    code,_=parse_nhk_error(xml)
    if code:
        rejected=code=='5'
        raise ReadFailure('rejected' if rejected else 'error',
            'NHK '+(code if code.isdecimal() and len(code)<4 else 'error')+
            (' — команда не поддерживается' if rejected else ' — запрос отклонён'),
            t4_rejected=rejected and kind=='T4_REQUEST')
    return root


def pairing_summary(xml, username, source):
    root=response_root(xml,'PAIRINGS')
    container=root.find('Users')
    if container is None or root.get('more','false').lower() in ('true','1'):
        raise ReadFailure('undecoded','Неполный список пользователей')
    result={'users':0,'pending':0,'admins':0,'role':'unverified'}
    seen=set();matched=[]
    for parent,pending in ((container,False),(root.find('PreAss'),True)):
        for node in list(parent) if parent is not None else ():
            if node.tag!='User':continue
            if len(seen)>=64:raise ReadFailure('undecoded','Слишком много пользователей')
            identity=(node.get('username',''),node.get('controllerID',''))
            if any(not x or len(x)>128 or any(ord(c)<32 for c in x) for x in identity) or identity in seen:
                raise ReadFailure('undecoded','Неоднозначная запись пользователя')
            seen.add(identity)
            role=node.get('perm','unknown')
            if pending:result['pending']+=1
            else:
                result['users']+=1
                if role=='admin':result['admins']+=1
                if identity==(username,source):matched.append(role)
    if len(matched)==1 and matched[0] in ('admin','user','disable','wait'):
        result['role']=matched[0]
    return result


def xor_data(data,key):
    digest=hashlib.sha256(key).digest()
    return bytes(b^digest[i%32] for i,b in enumerate(data))


def checksum(data):
    value=0
    for x in data:value^=x
    return value


def read_body(spec):
    if spec not in ALLOWED_READS:raise ValueError('Read is not allowlisted')
    address,endpoint,group,parameter,operation,_=spec
    flags={0x09:0x89,0x19:0x99}[operation]
    args=[group,parameter,flags,0,0];sublen=len(args)+1
    body=[address,endpoint,0x50,0x91,8,sublen,0xC9^sublen^address^endpoint,*args,checksum(args)]
    plain=bytes([0x55,len(body),*body,len(body)])
    key=secrets.token_urlsafe(24).encode('ascii')[:31]
    encoded=base64.b64encode(xor_data(plain,key)).decode('ascii')
    return ('<Interface id="1">\n<Protocol tout="200">DMP</Protocol>\n'
        f'<DAddress>{address:02X}</DAddress>\n<DEndpoint>{endpoint:02X}</DEndpoint>\n'
        f'<T4 id="1" len="{len(encoded)}" key="{base64.b64encode(key).decode()}" '
        f'DAddress="{address}" DEndpoint="{endpoint}">{encoded}</T4>\n</Interface>\n')


def dmp_value(xml,spec):
    if spec not in ALLOWED_READS:raise ValueError('Read is not allowlisted')
    root=response_root(xml,'T4_REQUEST')
    address,endpoint,group,parameter,operation,interpretation=spec
    for node in root.iter('T4'):
        text=(node.text or '').strip();key=node.get('key','')
        if len(text)>4096 or len(key)>128:raise ReadFailure('undecoded','Слишком большой T4 ответ')
        try:p=xor_data(base64.b64decode(text,validate=True),base64.b64decode(key,validate=True))
        except ValueError:raise ReadFailure('undecoded','Неверное кодирование T4') from None
        if len(p)<16 or p[0]!=0x55 or tuple(p[4:6])!=(address,endpoint) or p[6]!=8:
            continue
        if p[9:11]!=bytes((group,parameter)) or p[11]&0xFE!=operation&0xFE:continue
        b=p[2:-1]
        if (p[1]!=len(b) or p[-1]!=len(b) or tuple(b[:2])!=(0x50,0x91)
            or b[5]!=len(b)-7 or checksum(b[:6])!=b[6] or checksum(b[7:-1])!=b[-1]
            or not p[11]&1):
            raise ReadFailure('undecoded','Неполный или повреждённый DMP ответ')
        status=p[13]
        if status>=0xF0:raise ReadFailure('rejected',f'DMP {status:02X} — регистр отклонён')
        if status:raise ReadFailure('error',f'DMP {status:02X} — ошибка чтения')
        value=p[14:-2]
        if not value or len(value)>64 or all(x==255 for x in value):
            raise ReadFailure('undecoded','Значение отсутствует или формат неизвестен')
        if interpretation=='ascii':
            try:result=value.strip(b'\x00').decode('ascii').strip()
            except UnicodeError:raise ReadFailure('undecoded','Неверный текст регистра') from None
            if not result or any(ord(c)<32 for c in result):raise ReadFailure('undecoded','Неверный текст регистра')
            return result
        # Discovery evidence, not an invented physical quantity or editable range.
        return {'bytes':len(value),'raw_hex':value[:32].hex(),'decoded':False}
    raise ReadFailure('undecoded','Нет соответствующего DMP ответа')


def exchange(client,kind,body=''):
    if kind not in ('PAIRINGS','T4_REQUEST'):raise ValueError('Read-only request required')
    if not client.healthy or not client.session:raise ReadFailure('no_connection','Нет текущего соединения')
    s=client.session;mid=_next_msg_id(s.session_id)
    xml=(f'<Request id="{mid}" protocolType="NHK" protocolVersion="1.0" '
         f'source="{_attr(s.source)}" target="{_attr(s.target)}" type="{kind}" gw="{_attr(s.gw_id)}">\n'
         +body+'<Sign></Sign>\n</Request>')
    # Existing dispatcher/reader only. No connection/retry/fallback on diagnostics.
    try:
        frames=client.dispatcher.exchange(format_message(xml,s.session_password).encode(),
            expected_type=kind,expected_id=mid,timeout=2.0)
    except (TimeoutError, OSError, NHKError):
        raise ReadFailure('no_connection','Нет ответа на диагностический запрос') from None
    for frame in frames:
        text=frame.decode('utf-8').strip('\x02\x03')
        try:r=ET.fromstring(text)
        except ET.ParseError:continue
        if r.tag=='Response' and r.get('type')==kind and r.get('id')==str(mid):return text
    raise ReadFailure('no_connection','Нет ответа на диагностический запрос')
