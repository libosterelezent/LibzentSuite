---
id: repositories-sql
paths:
  - "libzentsuite/database/repositories/**"
---

All SQL stays in repositories; values always parameter-bound. The
canonical helpers live in repositories/base.py (row_to_dict,
inserted_rowid, typed _tx/_fetch_*). Every predicate carries the
complete ownership scope.
