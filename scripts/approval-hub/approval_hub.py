#!/usr/bin/env python3
"""Reusable signed-link approval hub.

Stores append-only approval events in JSONL and exposes a CLI for creating,
inspecting, linking, and deciding approval requests.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STORE = ROOT / 'data' / 'approval-hub' / 'approvals.jsonl'
DEFAULT_BASE_URL = os.environ.get('APPROVAL_HUB_BASE_URL', 'https://approvals.rainomotion.com')
DEFAULT_GROUP = os.environ.get('APPROVAL_HUB_TELEGRAM_GROUP', '-1003716608849')
ALLOWED_ACTIONS = {'approve', 'edit', 'reject'}
FINAL_STATUSES = {'approved', 'edit_requested', 'rejected', 'posted'}


class TokenError(Exception):
    pass


class StateError(Exception):
    pass


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def load_secret(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    value = os.environ.get('APPROVAL_HUB_SECRET')
    if value:
        return value
    item = os.environ.get('APPROVAL_HUB_SECRET_ITEM', 'Approval Hub Secret')
    vault = os.environ.get('APPROVAL_HUB_SECRET_VAULT', 'Shared – DevOps')
    field = os.environ.get('APPROVAL_HUB_SECRET_FIELD', 'credential')
    try:
        proc = subprocess.run(
            ['op', 'item', 'get', item, '--vault', vault, '--fields', field, '--reveal'],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except Exception:
        pass
    secret_file = ROOT / 'data' / 'approval-hub' / '.dev-secret'
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    if secret_file.exists():
        return secret_file.read_text().strip()
    seed = b64url_encode(os.urandom(32))
    secret_file.write_text(seed)
    try:
        secret_file.chmod(0o600)
    except OSError:
        pass
    return seed


def html_escape(value: Any) -> str:
    import html
    return html.escape('' if value is None else str(value), quote=True)


def render_decision_html(record: dict[str, Any], status: str, message: str | None = None) -> str:
    title = html_escape(record.get('title', record.get('id', 'Approval')))
    approval_id = html_escape(record.get('id', ''))
    status_text = html_escape(status)
    message_html = f'<p>{html_escape(message)}</p>' if message else ''
    return f'''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Approval {approval_id}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1220; color:#e5eefc; margin:0; padding:32px; }}
    .card {{ max-width:680px; margin:0 auto; background:#111b2e; border:1px solid #26344f; border-radius:18px; padding:28px; }}
    .status {{ display:inline-block; padding:6px 10px; border-radius:999px; background:#173b28; color:#8ef0b0; font-weight:700; }}
    h1 {{ margin:16px 0 8px; font-size:28px; }}
    code {{ color:#93c5fd; }}
  </style>
</head>
<body><main class="card"><span class="status">{status_text}</span><h1>{title}</h1><p>Approval ID: <code>{approval_id}</code></p>{message_html}<p>You can close this page. Raino has been notified.</p></main></body>
</html>'''


def build_telegram_approval_text(record: dict[str, Any], links: dict[str, str]) -> str:
    return "\n".join([
        f"Approval: {record['id']}",
        f"Company: {record.get('company', '—')}",
        f"Project: {record.get('project', '—')}",
        f"Title: {record.get('title', '—')}",
        "",
        "Choose one:",
        f"✅ Approve: {links['approve']}",
        f"📝 Request edits: {links['edit']}",
        f"❌ Reject: {links['reject']}",
    ])


class ApprovalHub:
    def __init__(self, store_path: Path | str = DEFAULT_STORE, secret: str | None = None, base_url: str = DEFAULT_BASE_URL):
        self.store_path = Path(store_path)
        self.secret = load_secret(secret)
        self.base_url = base_url.rstrip('/')
        self.store_path.parent.mkdir(parents=True, exist_ok=True)

    def _append(self, event: dict[str, Any]) -> None:
        event.setdefault('at', utc_now())
        with self.store_path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')

    def events(self) -> list[dict[str, Any]]:
        if not self.store_path.exists():
            return []
        out = []
        for line in self.store_path.read_text(encoding='utf-8').splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out

    def _next_id(self) -> str:
        today = dt.datetime.now().strftime('%Y%m%d')
        prefix = f'APP-{today}-'
        max_n = 0
        for event in self.events():
            aid = event.get('approval_id') or (event.get('approval') or {}).get('id')
            if isinstance(aid, str) and aid.startswith(prefix):
                try:
                    max_n = max(max_n, int(aid.rsplit('-', 1)[1]))
                except ValueError:
                    pass
        return f'{prefix}{max_n + 1:03d}'

    def create(
        self,
        *,
        company: str,
        project: str,
        title: str,
        approval_group: str = DEFAULT_GROUP,
        artifact_dir: str | None = None,
        caption_file: str | None = None,
        publish_command: str | None = None,
        preview_files: list[str] | None = None,
        expires_at: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        approval_id = self._next_id()
        if expires_at is None:
            expires_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=7)).isoformat(timespec='seconds')
        record = {
            'id': approval_id,
            'company': company,
            'project': project,
            'title': title,
            'status': 'pending',
            'created_at': utc_now(),
            'approval_group': approval_group,
            'artifact_dir': artifact_dir,
            'caption_file': caption_file,
            'publish_command': publish_command,
            'preview_files': preview_files or [],
            'version': 1,
            'expires_at': expires_at,
            'metadata': metadata or {},
        }
        self._append({'event': 'created', 'approval_id': approval_id, 'approval': record})
        return record

    def get(self, approval_id: str) -> dict[str, Any]:
        record: dict[str, Any] | None = None
        decisions: list[dict[str, Any]] = []
        for event in self.events():
            if event.get('approval_id') != approval_id:
                continue
            if event.get('event') == 'created':
                record = dict(event['approval'])
            elif record is not None:
                decisions.append(event)
                if event.get('event') in ('approved', 'edit_requested', 'rejected', 'posted', 'failed'):
                    record['status'] = {
                        'approved': 'approved',
                        'edit_requested': 'edit_requested',
                        'rejected': 'rejected',
                        'posted': 'posted',
                        'failed': 'failed',
                    }[event['event']]
                    record['decided_at'] = event.get('at')
                    record['actor'] = event.get('actor')
                    record['comment'] = event.get('comment')
        if not record:
            raise KeyError(f'approval not found: {approval_id}')
        record['events'] = decisions
        return record

    def sign(self, approval_id: str, action: str, expires_at: int | None = None) -> str:
        if action not in ALLOWED_ACTIONS:
            raise ValueError(f'unsupported action: {action}')
        if expires_at is None:
            expires_at = int(time.time()) + 7 * 24 * 3600
        payload = {'id': approval_id, 'action': action, 'exp': int(expires_at)}
        body = b64url_encode(json.dumps(payload, separators=(',', ':'), sort_keys=True).encode())
        sig = hmac.new(self.secret.encode(), body.encode(), hashlib.sha256).digest()
        return f'{body}.{b64url_encode(sig)}'

    def verify(self, approval_id: str, action: str, token: str) -> dict[str, Any]:
        try:
            body, sig = token.split('.', 1)
            expected = b64url_encode(hmac.new(self.secret.encode(), body.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(sig, expected):
                raise TokenError('invalid signature')
            payload = json.loads(b64url_decode(body))
        except TokenError:
            raise
        except Exception as exc:
            raise TokenError('malformed token') from exc
        if payload.get('id') != approval_id or payload.get('action') != action:
            raise TokenError('token does not match request')
        if int(payload.get('exp', 0)) < int(time.time()):
            raise TokenError('token expired')
        return payload

    def links(self, approval_id: str) -> dict[str, str]:
        links = {}
        for action in sorted(ALLOWED_ACTIONS):
            token = self.sign(approval_id, action)
            links[action] = f'{self.base_url}/a/{urllib.parse.quote(approval_id)}/{action}?token={urllib.parse.quote(token)}'
        return links

    def decide(self, approval_id: str, action: str, token: str, actor: str = 'unknown', comment: str | None = None) -> dict[str, Any]:
        self.verify(approval_id, action, token)
        record = self.get(approval_id)
        if record['status'] != 'pending':
            raise StateError(f'approval already decided: {record["status"]}')
        event_name = {'approve': 'approved', 'edit': 'edit_requested', 'reject': 'rejected'}[action]
        self._append({
            'event': event_name,
            'approval_id': approval_id,
            'actor': actor,
            'comment': comment,
        })
        return self.get(approval_id)

    def mark(self, approval_id: str, event: str, actor: str = 'raino', comment: str | None = None) -> dict[str, Any]:
        self.get(approval_id)
        self._append({'event': event, 'approval_id': approval_id, 'actor': actor, 'comment': comment})
        return self.get(approval_id)


def remote_create(api_url: str, args: argparse.Namespace) -> dict[str, Any]:
    payload = {
        'company': args.company,
        'project': args.project,
        'title': args.title,
        'approval_group': args.approval_group,
        'artifact_dir': args.artifact_dir,
        'caption_file': args.caption_file,
        'publish_command': args.publish_command,
        'preview_files': args.preview_file,
        'metadata': json.loads(args.metadata_json),
    }
    endpoint = api_url.rstrip('/') + '/api/approvals'
    body = json.dumps(payload, ensure_ascii=False)
    req = urllib.request.Request(
        endpoint,
        data=body.encode(),
        method='POST',
        headers={'Content-Type': 'application/json', 'User-Agent': 'curl/8 approval-hub-cli'},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.loads(response.read().decode())
    except Exception:
        proc = subprocess.run(
            ['curl', '-fsS', '-H', 'Content-Type: application/json', '--data-binary', '@-', endpoint],
            input=body,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(proc.stdout)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Approval Hub CLI')
    p.add_argument('--store', default=str(DEFAULT_STORE))
    p.add_argument('--secret')
    p.add_argument('--base-url', default=DEFAULT_BASE_URL)
    sub = p.add_subparsers(dest='cmd', required=True)

    c = sub.add_parser('create')
    c.add_argument('--company', required=True)
    c.add_argument('--project', required=True)
    c.add_argument('--title', required=True)
    c.add_argument('--approval-group', default=DEFAULT_GROUP)
    c.add_argument('--artifact-dir')
    c.add_argument('--caption-file')
    c.add_argument('--publish-command')
    c.add_argument('--preview-file', action='append', default=[])
    c.add_argument('--metadata-json', default='{}')

    g = sub.add_parser('get')
    g.add_argument('--id', required=True)

    l = sub.add_parser('links')
    l.add_argument('--id', required=True)

    d = sub.add_parser('decide')
    d.add_argument('--id', required=True)
    d.add_argument('--action', choices=sorted(ALLOWED_ACTIONS), required=True)
    d.add_argument('--token', required=True)
    d.add_argument('--actor', default='unknown')
    d.add_argument('--comment')

    m = sub.add_parser('mark')
    m.add_argument('--id', required=True)
    m.add_argument('--event', required=True)
    m.add_argument('--actor', default='raino')
    m.add_argument('--comment')
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == 'create':
            api_url = os.environ.get('APPROVAL_HUB_API_URL')
            if api_url:
                result = remote_create(api_url, args)
            else:
                hub = ApprovalHub(store_path=args.store, secret=args.secret, base_url=args.base_url)
                result = hub.create(
                    company=args.company,
                    project=args.project,
                    title=args.title,
                    approval_group=args.approval_group,
                    artifact_dir=args.artifact_dir,
                    caption_file=args.caption_file,
                    publish_command=args.publish_command,
                    preview_files=args.preview_file,
                    metadata=json.loads(args.metadata_json),
                )
        else:
            hub = ApprovalHub(store_path=args.store, secret=args.secret, base_url=args.base_url)
            if args.cmd == 'get':
                result = hub.get(args.id)
            elif args.cmd == 'links':
                result = hub.links(args.id)
            elif args.cmd == 'decide':
                result = hub.decide(args.id, args.action, args.token, actor=args.actor, comment=args.comment)
            elif args.cmd == 'mark':
                result = hub.mark(args.id, args.event, actor=args.actor, comment=args.comment)
            else:
                raise AssertionError(args.cmd)
    except (TokenError, StateError, KeyError, ValueError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
