"""One TLS reader for correlated replies and unsolicited NHK events.

No protocol commands are introduced here. Existing CONNECT/STATUS/INFO/CHANGE
serializers and credentials remain in use. The dispatcher owns socket lifetime.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

from .nhk import NHKClient, NHKError, format_message
from .stream_codec import xml_payload
from .stream_dispatcher import ResponseDispatcher
from .stream_transport import SocketFrameTransport


class PersistentNHKClient(NHKClient):
    def __init__(self, *args, event_callback=None, failure_callback=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.dispatcher = None
        self.event_callback = event_callback
        self.failure_callback = failure_callback

    def open(self):
        super().open()
        self.dispatcher = ResponseDispatcher(SocketFrameTransport(self._sock))
        # Keep the reader alive even between requests without an external
        # subscriber (e.g. configuration-flow connection validation).
        self.dispatcher.add_event_callback(self.event_callback or (lambda frame: None))
        if self.failure_callback:
            self.dispatcher.add_failure_callback(self.failure_callback)

    @property
    def healthy(self):
        return bool(self._sock is not None and self.dispatcher is not None
                    and self.dispatcher.running and self.dispatcher.failure is None)

    def send_xml(self, xml, session_password, expected_type=None):
        dispatcher = self.dispatcher
        if dispatcher is None:
            raise NHKError('Socket is not open')
        request = ET.fromstring(xml)
        frames = dispatcher.exchange(
            format_message(xml, session_password).encode('utf-8'),
            expected_type=expected_type, expected_id=int(request.attrib['id']),
            timeout=self.timeout,
        )
        # Adjacent Event frames are delivered to the callback, never mistaken
        # for the reply. A late reply cannot satisfy a later request ID.
        for frame in frames:
            root = ET.fromstring(xml_payload(frame))
            if (root.tag.rsplit('}', 1)[-1] == 'Response'
                    and root.get('id') == request.get('id')
                    and (expected_type is None or root.get('type') == expected_type)):
                return xml_payload(frame)
        raise NHKError('Timed out waiting for NHK response')

    def close(self):
        dispatcher, self.dispatcher = self.dispatcher, None
        self._sock = None
        self.session = None
        if dispatcher is not None:
            dispatcher.close()

