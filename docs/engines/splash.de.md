---
description: "Splash Benchmark auf Apple Silicon: GGUF- und MLX-Server mit spekulativem Decoding, OpenAI-kompatible API, Port 8000."
---

# Splash

Splash ist ein Inferenzserver für Apple Silicon ([incoai/splash](https://github.com/incoai/splash)), der GGUF- und MLX-Modelle mit spekulativem DFlash2-Decoding bereitstellt. Er bietet OpenAI- und Anthropic-kompatible APIs; asiai benchmarkt ihn über die OpenAI-kompatible.

## Installation

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Details

| Eigenschaft | Wert |
|----------|-------|
| Standardport | 8000 |
| API-Typ | OpenAI-kompatibel |
| VRAM-Berichterstattung | Nein |
| Modellformat | GGUF, MLX |
| Erkennung | `owned_by: "splash"` in `/v1/models`, Version aus dem Homebrew-Keg des bedienenden Prozesses |
| Voraussetzungen | Apple Silicon, macOS, Homebrew (unterstützte Hardware siehe README des Projekts) |

## Hinweise

- Splash teilt Port 8000 mit oMLX, vllm-mlx, vMLX und Rapid-MLX. asiai unterscheidet sie anhand des Felds `owned_by` von `/v1/models`.
- Splash hat keinen Versions-Endpunkt. asiai liest die Version aus dem Homebrew-Keg, aus dem der bedienende Prozess läuft; ein Server, der aus einer anderen Installation gestartet wurde, meldet keine Version.
- Das spekulative Decoding ist serverseitig und für den OpenAI-kompatiblen Client transparent: Die Generierung läuft über den Standard-Streaming-Benchmarkpfad.

## Siehe auch

Vergleichen Sie Engines mit `asiai bench --engines splash` --- [mehr erfahren](../benchmark-llm-mac.md)
