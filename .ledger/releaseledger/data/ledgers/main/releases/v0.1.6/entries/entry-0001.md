---
schema_version: 2
object_type: release_entry
versioning:
  schema_version: 1
  revision: 1
entry_id: entry-0001
release_version: v0.1.6
kind: fixed
summary: Fixed native phoneme tracing leaking phonemes to standard output
status: accepted
audience: null
scopes: []
source_refs:
  - git:324ed2f71923225af26c4f904e228b9f7d294b1c
paths:
  - espeakng_runtime/backends/native.py
  - tests/test_native.py
  - tests/test_parity.py
issues: []
prs: []
sources:
  - git:324ed2f71923225af26c4f904e228b9f7d294b1c
contributors:
  - "@holgern"
breaking: false
internal: false
order: 1
---
