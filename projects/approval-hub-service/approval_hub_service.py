#!/usr/bin/env python3
"""Coolify-native Approval Hub HTTP service using Python stdlib only."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / 'scripts' / 'approval-hub'
sys.path.insert(0, str(SCRIPTS))
from approval_hub import ApprovalHub, StateError, TokenError, render_decision_html  # noqa: E402

DEFAULT_STORE = Path(os.environ.get('APPROVAL_HUB_STORE', '/data/approvals.jsonl'))
DEFAULT_BASE_URL = os.environ.get('APPROVAL_HUB_BASE_URL', 'https://approvals.rainomotion.com')
DEFAULT_HOST = os.environ.get('HOST', '0.0.0.0')
DEFAULT_PORT = int(os.environ.get('PORT', '80'))


def _json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    handler.send_response(status)
    handler.send_header('Content-Type', 'application/json; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _html_response(handler: BaseHTTPRequestHandler, status: int, html: str) -> None:
    body = html.encode()
    handler.send_response(status)
    handler.send_header('Content-Type', 'text/html; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get('Content-Length') or '0')
    raw = handler.rfile.read(length) if length else b'{}'
    if not raw.strip():
        return {}
    return json.loads(raw.decode())


def _notify(notify_url: str | None, notify_token: str | None, event: dict[str, Any]) -> None:
    if not notify_url:
        return
    data = json.dumps(event, ensure_ascii=False).encode()
    headers = {'Content-Type': 'application/json'}
    if notify_token:
        headers['Authorization'] = f'Bearer {notify_token}'
    req = urllib.request.Request(notify_url, data=data, method='POST', headers=headers)
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception:
        # Decision recording must not fail because a notification endpoint is down.
        pass


def _approval_payload(data: dict[str, Any]) -> dict[str, Any]:
    required = ['company', 'project', 'title']
    missing = [key for key in required if not data.get(key)]
    if missing:
        raise ValueError(f'missing required field(s): {", ".join(missing)}')
    metadata = data.get('metadata') or {}
    if not isinstance(metadata, dict):
        raise ValueError('metadata must be an object')
    preview_files = data.get('preview_files') or []
    if not isinstance(preview_files, list):
        raise ValueError('preview_files must be a list')
    return {
        'company': data['company'],
        'project': data['project'],
        'title': data['title'],
        'approval_group': data.get('approval_group') or data.get('approvalGroup') or os.environ.get('APPROVAL_HUB_TELEGRAM_GROUP', '-1003716608849'),
        'artifact_dir': data.get('artifact_dir'),
        'caption_file': data.get('caption_file'),
        'publish_command': data.get('publish_command'),
        'preview_files': preview_files,
        'expires_at': data.get('expires_at'),
        'metadata': metadata,
    }


def make_handler(
    *,
    store_path: Path | str = DEFAULT_STORE,
    secret: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    notify_url: str | None = None,
    notify_token: str | None = None,
):
    class ApprovalHubHandler(BaseHTTPRequestHandler):
        server_version = 'ApprovalHub/1.0'
        hub = ApprovalHub(store_path=store_path, secret=secret, base_url=base_url)

        def log_message(self, fmt: str, *args: Any) -> None:  # pragma: no cover - keep container logs quiet
            if os.environ.get('APPROVAL_HUB_ACCESS_LOG'):
                super().log_message(fmt, *args)

        def do_GET(self) -> None:  # noqa: N802 - stdlib hook
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == '/health':
                _json_response(self, 200, {'ok': True, 'service': 'approval-hub'})
                return
            parts = [urllib.parse.unquote(part) for part in parsed.path.strip('/').split('/')]
            if len(parts) == 3 and parts[0] == 'a':
                approval_id, action = parts[1], parts[2]
                token = urllib.parse.parse_qs(parsed.query).get('token', [''])[0]
                self._handle_decision(approval_id, action, token)
                return
            _json_response(self, 404, {'ok': False, 'error': 'not found'})

        def do_POST(self) -> None:  # noqa: N802 - stdlib hook
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != '/api/approvals':
                _json_response(self, 404, {'ok': False, 'error': 'not found'})
                return
            try:
                data = _read_json(self)
                record = self.hub.create(**_approval_payload(data))
                links = self.hub.links(record['id'])
            except (json.JSONDecodeError, ValueError) as exc:
                _json_response(self, 400, {'ok': False, 'error': str(exc)})
                return
            _json_response(self, 201, {'ok': True, 'approval': record, 'links': links})

        def _handle_decision(self, approval_id: str, action: str, token: str) -> None:
            try:
                record = self.hub.decide(approval_id, action, token, actor='signed-link')
                status = record['status']
                _notify(notify_url, notify_token, {'event': status, 'approval_id': approval_id, 'approval': record})
                _html_response(self, 200, render_decision_html(record, status))
            except StateError:
                try:
                    record = self.hub.get(approval_id)
                    _html_response(self, 200, render_decision_html(record, record['status'], f'already {record["status"]}'))
                except KeyError as exc:
                    _json_response(self, 404, {'ok': False, 'error': str(exc)})
            except TokenError as exc:
                _json_response(self, 403, {'ok': False, 'error': str(exc)})
            except KeyError as exc:
                _json_response(self, 404, {'ok': False, 'error': str(exc)})
            except ValueError as exc:
                _json_response(self, 400, {'ok': False, 'error': str(exc)})

    return ApprovalHubHandler


def main() -> int:
    secret = os.environ.get('APPROVAL_HUB_SECRET')
    handler = make_handler(
        store_path=Path(os.environ.get('APPROVAL_HUB_STORE', str(DEFAULT_STORE))),
        secret=secret,
        base_url=os.environ.get('APPROVAL_HUB_BASE_URL', DEFAULT_BASE_URL),
        notify_url=os.environ.get('APPROVAL_HUB_NOTIFY_URL'),
        notify_token=os.environ.get('APPROVAL_HUB_NOTIFY_TOKEN'),
    )
    server = ThreadingHTTPServer((DEFAULT_HOST, DEFAULT_PORT), handler)
    print(f'approval-hub listening on {DEFAULT_HOST}:{DEFAULT_PORT}', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
