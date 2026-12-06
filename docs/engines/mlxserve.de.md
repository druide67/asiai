---
description: "mlx-serve Benchmark auf Apple Silicon: nativer MLX-Server, OpenAI-kompatible API, Port 11234."
---

# mlx-serve

mlx-serve ist ein nativer MLX-Inferenzserver für Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). Ein Port bedient OpenAI-, Anthropic- und Ollama-kompatible APIs; asiai benchmarkt ihn über die OpenAI-kompatible.

## Installation

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Details

| Eigenschaft | Wert |
|----------|-------|
| Standardport | 11234 |
| API-Typ | OpenAI-kompatibel |
| VRAM-Berichterstattung | Nein |
| Modellformat | MLX |
| Erkennung | `owned_by: "mlx-serve"` in `/v1/models`, oder `/api/version` zusammen mit `/props` oder `/health`, wenn kein Modell gelistet ist; Version aus `/props` oder `/api/version` |
| Voraussetzungen | Apple Silicon, macOS, Homebrew |

## Hinweise

- mlx-serve antwortet auch auf `/api/version`, `/health` und `/props`, die Routen, an denen asiai Ollama und llama.cpp erkennt. asiai fragt zuerst `/api/version` ab; antwortet die Route, unterscheidet das Feld `owned_by` von `/v1/models` mlx-serve von Ollama. Ist kein Modell gelistet, gilt ein Server, der auch auf `/props` oder `/health` antwortet, als mlx-serve, da Ollama keine der beiden Routen bedient. `owned_by` wird vor der llama.cpp-Prüfung gelesen.
- Die Version stammt vom laufenden Server, nie von der installierten Formula. Bevor ein Modell geladen ist, enthält `/props` keine, und asiai greift auf `/api/version` zurück.
- **Agentic-Benchmark:** Bei einer Anfrage ohne Tools streamt mlx-serve das Reasoning im Antworttext. asiai kann beides nicht auseinanderhalten, daher meldet das Gate `thinking` den Status `unseparated` und schlägt bei jedem Agentic-Lauf fehl, der kein Tool sendet. `--fail-on-gate thinking` kann auf dieser Engine nicht bestehen; benennen Sie stattdessen die Gates, die Sie erzwingen (siehe [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## Siehe auch

Vergleichen Sie Engines mit `asiai bench --engines mlxserve` --- [mehr erfahren](../benchmark-llm-mac.md)
