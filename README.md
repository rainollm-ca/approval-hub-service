# Approval Hub Service

Coolify-native signed approval link service for `https://approvals.rainomotion.com`.

## Endpoints

- `GET /health` → JSON health check.
- `POST /api/approvals` → creates an approval and returns `{ approval, links }`.
- `GET /a/<approval_id>/<approve|edit|reject>?token=...` → records the signed decision once and renders confirmation HTML.

## Environment

- `APPROVAL_HUB_SECRET` — required in production; shared HMAC signing secret from 1Password `Shared – DevOps` → `Approval Hub Secret` → `credential`.
- `APPROVAL_HUB_STORE` — JSONL event store path. Default in container: `/data/approvals.jsonl`.
- `APPROVAL_HUB_BASE_URL` — public URL used in links. Default: `https://approvals.rainomotion.com`.
- `APPROVAL_HUB_NOTIFY_URL` — optional webhook called after a decision is recorded.
- `APPROVAL_HUB_NOTIFY_TOKEN` — optional bearer token for the notification webhook.
- `PORT` — container port, default `80`.

## Coolify

Use the Dockerfile at `projects/approval-hub-service/Dockerfile`, expose port `80`, and mount a persistent volume named `approval-hub-data` at `/data`.
