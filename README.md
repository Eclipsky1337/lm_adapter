# lm_adapter

Small reverse proxy for Codex + LM Studio.

LM studio's Responses API doesn't support codex call format after codex0.120.0

It rewrites Responses API `namespace` tools into flat `function` tools on the
way to LM Studio, then restores namespace-shaped tool metadata and tool calls
on the way back so Codex can keep using MCP tools normally.

## Run

```bash
python3 /home/eclipsky/lm_adapter/server.py \
  --listen-host 127.0.0.1 \
  --listen-port 4000 \
  --upstream http://127.0.0.1:1234
```

## Codex config

Point the local provider at the adapter instead of LM Studio directly:

```toml
[model_providers.llama_cpp]
base_url = "http://127.0.0.1:4000/v1"
wire_api = "responses"
```

## Notes

- The adapter rewrites both requests and responses.
- For streaming responses, it rewrites SSE events that contain tool metadata or
  `function_call` items.
- Non-`namespace` tools pass through unchanged.
- The intended case is MCP namespace expansion such as `mcp__ida_pro_mcp__`.
