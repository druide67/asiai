---
description: "Benchmark mlx-serve su Apple Silicon: server MLX nativo, API compatibile con OpenAI, porta 11234."
---

# mlx-serve

mlx-serve è un server di inferenza MLX nativo per Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). Una sola porta serve API compatibili con OpenAI, Anthropic e Ollama; asiai lo misura tramite quella compatibile con OpenAI.

## Installazione

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Dettagli

| Proprietà | Valore |
|----------|-------|
| Porta predefinita | 11234 |
| Tipo API | Compatibile con OpenAI |
| Report VRAM | No |
| Formato modello | MLX |
| Rilevamento | `owned_by: "mlx-serve"` in `/v1/models`, oppure `/api/version` insieme a `/props` o `/health` quando nessun modello è elencato; versione da `/props` o `/api/version` |
| Requisiti | Apple Silicon, macOS, Homebrew |

## Note

- mlx-serve risponde anche a `/api/version`, `/health` e `/props`, le route che asiai usa per riconoscere Ollama e llama.cpp. asiai interroga prima `/api/version`; quando risponde, il campo `owned_by` di `/v1/models` distingue mlx-serve da Ollama. Senza alcun modello elencato, un server che risponde anche a `/props` o `/health` è considerato mlx-serve, poiché Ollama non serve nessuna delle due. `owned_by` viene letto prima del controllo llama.cpp.
- La versione proviene dal server in esecuzione, mai dalla formula installata. Prima che un modello sia caricato `/props` non ne riporta alcuna e asiai ripiega su `/api/version`.
- **Benchmark agentico:** su una richiesta senza tool, mlx-serve trasmette il reasoning dentro il testo della risposta. asiai non può distinguere i due, quindi il gate `thinking` riporta lo stato `unseparated` e fallisce a ogni esecuzione agentica che non invia alcun tool. `--fail-on-gate thinking` non può passare su questo motore; indica invece i gate che imponi (vedi [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## Vedi anche

Confronta motori con `asiai bench --engines mlxserve` --- [scopri come](../benchmark-llm-mac.md)
