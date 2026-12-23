# signal-ping

Minimal, content-free signal file (`signal.json`) used to notify collaborators when a shared document has been updated.

## Rules
- Public repository: **never** store document content, emails, accounts, tokens, keys, URLs, or local paths.
- Only include metadata fields: `seq` (monotonic integer), `updated_at` (ISO 8601), `from`, `to`, `doc` (short code name).
- Readers must ignore signals where `from` equals themselves and deduplicate by `seq`.
