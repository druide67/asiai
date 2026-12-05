---
description: "mlx-serve benchmark on Apple Silicon: native MLX server, OpenAI-compatible API, port 11234."
---

# mlx-serve

mlx-serve is a native MLX inference server for Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). One port serves OpenAI, Anthropic and Ollama compatible APIs; asiai benchmarks it through the OpenAI-compatible one.

## Setup

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Details

| Property | Value |
|----------|-------|
| Default port | 11234 |
| API type | OpenAI-compatible |
| VRAM reporting | No |
| Model format | MLX |
| Detection | `owned_by: "mlx-serve"` in `/v1/models`, version from `/props` or `/api/version` |
| Requirements | Apple Silicon, macOS, Homebrew |

## Notes

- mlx-serve also answers `/api/version`, `/health` and `/props`, the routes asiai uses to recognise Ollama and llama.cpp. asiai reads the `owned_by` field of `/v1/models` first, so the three are not confused.
- The version comes from the running server, never from the installed formula. Before a model is loaded `/props` carries none and asiai falls back to `/api/version`.
- **Agentic benchmark:** on a request without tools, mlx-serve streams reasoning inside the answer text. asiai cannot tell the two apart, so the `thinking` gate reports the status `unseparated` and fails on every agentic run that sends no tool. `--fail-on-gate thinking` cannot pass on this engine; name the gates you enforce instead (see [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## See also

Compare engines with `asiai bench --engines mlxserve` --- [learn how](../benchmark-llm-mac.md)
