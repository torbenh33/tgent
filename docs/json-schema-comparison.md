# JSON Schema comparison and migration workflow

## Checked-in contracts

The normative baseline is the Draft 2020-12 JSON Schema set in `schemas/`. Filenames use `<contract>-v<version>.schema.json`: `runtime-manifest-v1.schema.json` covers the `manifest.json` produced/read by `agent_sandbox.RuntimeManifest`; `agent-history-v1.schema.json` covers `AgentStore` `history.json` (only the observed array-of-object boundary is specified); and `remote-agent-request-v1.schema.json` covers the explicitly documented common subset of protocol v1 requests. It does not describe every operation accepted by `remote_agent_protocol.validate_request`; that Python validator remains authoritative for the full allowlist and conditional rules. Protocol payloads use `schema_version: 1`; stored data need not gain a version key merely because its schema file is versioned.

## Pydantic evaluation (comparison only)

A separate evaluator can generate JSON Schema from candidate Pydantic models with the same JSON Schema dialect (for Pydantic v2, `model_json_schema(mode="validation")`). Save generated output outside `schemas/` and compare it with the corresponding checked-in file using a JSON-aware diff, for example:

```sh
.venv/bin/python -m json.tool /tmp/generated.schema.json > /tmp/generated.pretty.json
.venv/bin/python -m json.tool schemas/runtime-manifest-v1.schema.json > /tmp/baseline.pretty.json
diff -u /tmp/baseline.pretty.json /tmp/generated.pretty.json
```

This detects structural differences but is not semantic equivalence: resolve `$ref`/`$defs`, compare required fields, types, bounds, `additionalProperties`, and validation-vs-serialization mode. Validate representative current fixtures against both definitions (the existing protocol test checks parseability and representative fixtures). Do not infer new wire fields from model convenience fields. Record differences and compatibility implications before proposing model adoption. Only update a baseline/version after confirming its shape against current producers, consumers, and fixtures; runtime validation and persistence remain unchanged by this schema-only documentation.
