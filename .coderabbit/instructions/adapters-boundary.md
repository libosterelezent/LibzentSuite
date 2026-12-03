---
id: adapters-boundary
paths:
  - "adapters/**"
---

Plugins never see adapter types — the boundary is the DTO layer and the
PluginServices protocol. Flag anything leaking client/limiter/bus
internals outward.
