import json
import os
import platform
import re
from dataclasses import dataclass
from typing import Optional

import requests

from config import VERSION, update_state
from logger import StructuredLogger, get_logger

log = get_logger('uploader')

# Only allow safe characters in stream keys
_STREAM_KEY_PATTERN = re.compile(r'^[a-zA-Z0-9_\-]+$')


@dataclass
class AssignedFacility:
    frequency_hz: int
    stream_key: str
    modulation: str = 'am'
    name: Optional[str] = None


@dataclass
class NodeState:
    device_id: str
    api_key: str
    facility: Optional[AssignedFacility] = None
    radio_system: Optional[dict] = None         # P25 nodes only
    radio_system_error: Optional[str] = None


class Uploader:
    def __init__(self, server_url: str):
        self.server_url = server_url.rstrip('/')
        self.state: Optional[NodeState] = None
        self.radio_system_version: Optional[str] = None     # from the last heartbeat
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': f'scannerintel-node/{VERSION}',
        })

    def register(self, hardware_fingerprint: str,
                 email: Optional[str] = None,
                 lat: Optional[float] = None,
                 lon: Optional[float] = None,
                 description: Optional[str] = None,
                 radio: Optional[dict] = None) -> NodeState:
        """Register node with ScannerIntel API. Idempotent -- safe to call on every startup."""
        payload = {
            'hardware_fingerprint': hardware_fingerprint,
            'software_version': VERSION,
            'platform': self._get_platform(),
        }
        if email:
            payload['email'] = email
        if lat is not None and lon is not None:
            payload['latitude'] = lat
            payload['longitude'] = lon
        if description:
            payload['location_description'] = description
        if radio:
            payload.update(radio)

        resp = self.session.post(
            f'{self.server_url}/api/v1/nodes/register',
            json=payload,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()

        facility = None
        af = data.get('assigned_facility')
        if af:
            stream_key = af.get('stream_key', '')
            if not _STREAM_KEY_PATTERN.match(stream_key):
                raise ValueError(
                    f"Server returned invalid stream_key: {stream_key!r}")
            facility = AssignedFacility(
                frequency_hz=af.get('frequency_hz'),
                stream_key=stream_key,
                modulation=af.get('modulation', 'am').lower(),
                name=af.get('facility_name'),
            )

        state = NodeState(
            device_id=data['device_id'],
            api_key=data['api_key'],
            facility=facility,
            radio_system=data.get('radio_system'),
            radio_system_error=data.get('radio_system_error'),
        )
        self.state = state
        try:
            update_state(device_id=state.device_id, api_key=state.api_key)
        except OSError as e:
            # Not needed to run: the server hands out both again next time
            log.warning("Could not save node state", error=str(e))
        return state

    def upload_segment(self, stream_key: str, segment_bytes: bytes,
                       duration_ms: int) -> dict:
        """Upload an HLS segment. Returns 'ok', plus 'error' and 'status' on failure."""
        if not self.state:
            raise RuntimeError("Node not registered. Call register() first.")

        try:
            resp = self.session.post(
                f'{self.server_url}/api/v1/stream/{stream_key}/segment',
                headers={'Authorization': f'Bearer {self.state.api_key}'},
                data={'duration_ms': str(duration_ms)},
                files={
                    'segment': ('segment.ts', segment_bytes, 'video/mp2t'),
                },
                timeout=30,
            )
            if resp.status_code == 200:
                return {'ok': True}
            # Return the status and body so the caller can log it
            try:
                body = resp.json()
            except Exception:
                body = resp.text[:200]
            return {'ok': False, 'status': resp.status_code,
                    'error': f'HTTP {resp.status_code}: {body}'}

        except requests.exceptions.ConnectionError as e:
            return {'ok': False, 'error': f'connection failed: {e}'}
        except requests.exceptions.Timeout:
            return {'ok': False, 'error': 'request timed out (30s)'}
        except Exception as e:
            return {'ok': False, 'error': f'unexpected: {e}'}

    def upload_call(self, details: dict, audio_path: str) -> tuple:
        """Upload one P25 call. Returns (HTTP status or None, answer)."""
        try:
            with open(audio_path, 'rb') as f:
                audio = f.read()
        except OSError as e:
            return 400, {'message': f'audio cannot be read: {e}'}
        m4a = audio_path.endswith('.m4a')
        return self._send('POST', '/api/v1/ingest/call',
                          data={'call': json.dumps(details)},
                          files={'audio': ('call' + os.path.splitext(audio_path)[1], audio,
                                           'audio/mp4' if m4a else 'audio/wav')})

    def report_talkgroups(self, report: dict) -> tuple:
        """Report what a P25 node hears. Returns (HTTP status or None, answer)."""
        return self._send('POST', '/api/v1/nodes/talkgroups', json=report)

    def fetch_radio_system(self) -> Optional[dict]:
        status, system = self._send('GET', '/api/v1/nodes/radio-system')
        return system if status == 200 else None

    def _send(self, method: str, path: str, **kwargs) -> tuple:
        if not self.state:
            raise RuntimeError("Node not registered. Call register() first.")
        try:
            resp = self.session.request(
                method, self.server_url + path, timeout=30,
                headers={'Authorization': f'Bearer {self.state.api_key}'}, **kwargs)
        except requests.exceptions.RequestException as e:
            return None, {'message': str(e)}
        try:
            answer = resp.json()
        except ValueError:
            answer = {}
        return resp.status_code, answer if isinstance(answer, dict) else {}

    def heartbeat(self) -> bool:
        """Send a heartbeat and ship buffered logs to the server."""
        if not self.state:
            return False
        try:
            resp = self.session.post(
                f'{self.server_url}/api/v1/nodes/heartbeat',
                headers={'Authorization': f'Bearer {self.state.api_key}'},
                json={'status': 'streaming'},
                timeout=10,
            )
            # Ship buffered logs after heartbeat
            self._ship_logs()
            if resp.status_code == 200:
                self.radio_system_version = resp.json().get('radio_system_version')
            return resp.status_code == 200
        except Exception:
            return False

    def _ship_logs(self):
        """Send buffered log entries to the server."""
        entries = StructuredLogger.drain()
        if not entries or not self.state:
            return
        try:
            self.session.post(
                f'{self.server_url}/api/v1/nodes/logs',
                headers={'Authorization': f'Bearer {self.state.api_key}'},
                json={'logs': entries},
                timeout=10,
            )
        except Exception:
            pass  # Best-effort — don't crash if log shipping fails

    def _get_platform(self) -> str:
        machine = platform.machine()
        system = platform.system().lower()
        return f'{system}_{machine}'
