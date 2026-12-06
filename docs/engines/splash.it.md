---
description: "Benchmark Splash su Apple Silicon: server GGUF e MLX con decodifica speculativa, API compatibile con OpenAI, porta 8000."
---

# Splash

Splash è un server di inferenza per Apple Silicon ([incoai/splash](https://github.com/incoai/splash)) che serve modelli GGUF e MLX con la decodifica speculativa DFlash2. Espone API compatibili con OpenAI e Anthropic; asiai lo misura tramite quella compatibile con OpenAI.

## Installazione

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Dettagli

| Proprietà | Valore |
|----------|-------|
| Porta predefinita | 8000 |
| Tipo API | Compatibile con OpenAI |
| Report VRAM | No |
| Formato modello | GGUF, MLX |
| Rilevamento | `owned_by: "splash"` in `/v1/models`, versione dal keg Homebrew del processo che serve |
| Requisiti | Apple Silicon, macOS, Homebrew (vedi il README del progetto per l'hardware supportato) |

## Note

- Splash condivide la porta 8000 con oMLX, vllm-mlx, vMLX e Rapid-MLX. asiai li distingue tramite il campo `owned_by` di `/v1/models`.
- Splash non ha un endpoint di versione. asiai legge la versione dal keg Homebrew da cui gira il processo che serve; un server avviato da un'altra installazione non riporta alcuna versione.
- La decodifica speculativa è lato server e trasparente per il client compatibile con OpenAI: la generazione passa per il percorso standard di benchmark in streaming.

## Vedi anche

Confronta motori con `asiai bench --engines splash` --- [scopri come](../benchmark-llm-mac.md)
