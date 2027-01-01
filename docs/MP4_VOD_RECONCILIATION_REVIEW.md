# MP4 VOD reconciliation review

The MP4 reconciliation report is read-only. Human review events are recorded through:

- `POST /api/v1/vod/mp4-reconciliation/reviews`
- `GET /api/v1/vod/mp4-reconciliation/reviews`

Each current `orphan_candidate` item in the read-only reconciliation report includes its opaque `candidate_key`; clients should submit that exact value. A submission contains a `candidate_key`, one of `confirmed_orphan`, `not_orphan`, or `needs_investigation`, and a required reason. The API recomputes the current inventory and accepts a review only when the candidate is still an `orphan_candidate`, the filesystem scan is complete, and playback inventory is complete.

Review events preserve the reviewer identity, decision, reason, and a compact candidate snapshot. Listing is tenant-scoped; only a superuser can list across tenants.

**A review decision is not deletion authorization.** The response always contains `deletion_authorized: false`. This feature does not delete files, modify MP4 metadata, or grant an execution capability. A separate approval and execution workflow with its own safeguards is required before any cleanup can be implemented.
