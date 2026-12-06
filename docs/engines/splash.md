---
description: "Splash benchmark on Apple Silicon: GGUF and MLX server with speculative decoding, OpenAI-compatible API, port 8000."
---

# Splash

Splash is an inference server for Apple Silicon ([incoai/splash](https://github.com/incoai/splash)) that serves GGUF and MLX models with DFlash2 speculative decoding. It exposes OpenAI and Anthropic compatible APIs; asiai benchmarks it through the OpenAI-compatible one.

## Setup

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Details

| Property | Value |
|----------|-------|
| Default port | 8000 |
| API type | OpenAI-compatible |
| VRAM reporting | No |
| Model format | GGUF, MLX |
| Detection | `owned_by: "splash"` in `/v1/models`, version from the Homebrew keg of the serving process |
| Requirements | Apple Silicon, macOS, Homebrew (see the project README for supported hardware) |

## Notes

- Splash shares port 8000 with oMLX, vllm-mlx, vMLX and Rapid-MLX. asiai tells them apart by the `owned_by` field of `/v1/models`.
- Splash has no version endpoint. asiai reads the version from the Homebrew keg the serving process runs from; a server started from another install reports no version.
- Speculative decoding is server-side and transparent to the OpenAI-compatible client: generation runs through the standard streaming benchmark path.

## See also

Compare engines with `asiai bench --engines splash` --- [learn how](../benchmark-llm-mac.md)
