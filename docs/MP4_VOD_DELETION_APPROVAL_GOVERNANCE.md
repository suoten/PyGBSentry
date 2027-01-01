# MP4 VOD deletion approval governance

This phase adds a separate governance record for a potential future deletion workflow.
It does **not** delete files, alter MP4 channel metadata, or grant deletion permission.

## Workflow

1. A current reconciliation scan and playback inventory must both be complete.
2. The candidate must still match its tenant-scoped filesystem identity.
3. The latest append-only human review must be `confirmed_orphan`.
4. A user with `devices.manage` creates a deletion approval request.
5. Two distinct users other than the requester must independently approve.
6. Every approval rechecks the current scan, playback state, candidate identity, and latest human review.
7. Any rejection closes the request. Duplicate votes and self-approval are rejected.

An `approved` request means only that the governance threshold was met. It is not an execution grant: all response payloads explicitly return `deletion_authorized: false`.

## API

All routes are mounted below `/api/v1/vod/mp4-reconciliation` and require `devices.manage`.

- `POST /deletion-approval-requests`: create a request using `candidate_key` and a meaningful `reason`; the requester justification is persisted and returned with the request.
- `GET /deletion-approval-requests`: list tenant-scoped requests and append-only approval events.
- `POST /deletion-approval-requests/{request_id}/approvals`: submit `approve` or `reject` with a meaningful reason.

## Security boundaries

- Tenant users can only see and act on requests in their tenant. Superusers may operate across tenants.
- The requester cannot approve their own request.
- A database uniqueness constraint prevents the same user from voting twice on one request.
- Request rows are stateful workflow records; approval events are append-only evidence.
- The approval service has no filesystem deletion implementation.
- Execution must be designed as a separate, independently authorized phase with fresh identity, lease, playback, tenant, and audit checks immediately before any destructive action.
