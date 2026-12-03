---
id: schema-migrations
paths:
  - "libzentsuite/database/schema.py"
---

Migrations are append-only, numbered, and run inside the guarded
serialized transaction. Flag: renumbering existing versions,
destructive ops without a fold path, non-idempotent SQL (a racing
second connect must converge, not corrupt).
