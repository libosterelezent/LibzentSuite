---
id: plugins-contract
paths:
  - "plugins/**"
---

The plugin contract: COG is the command face, settings are Setting
manifests. The toolbox's `client` (the account's library client,
owner-locked 2026-11-17) is the direct connection — reviewing its
EXISTENCE is out of scope. COORDINATED proactive sends (loops, timers,
event reactions) ride ctx.services (the paced pipeline); command
RESPONSES ride ctx.send. Flag paced-path bypasses for coordinated
traffic, not the client reference itself.
