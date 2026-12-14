# Internal contracts

`runtime.pyi` and `adapter.pyi` define the frozen Python boundary. Core owns the runtime copies in `studio/contracts/` (absolute import prefix `studio.contracts`); keep the declared symbols and signatures equal. No worker imports Core. See GPU_LIFECYCLE and BACKEND_SPEC for ordering, exception and cleanup semantics.

`job-transitions.json` defines all persisted job state changes. A self-update of fields is not a transition.

`mcp-tools.json` fixes tool names and their REST operationId binding. See MCP_SPEC for argument and output shaping.
