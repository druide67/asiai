---
description: "Benchmark do Splash no Apple Silicon: servidor GGUF e MLX com decodificação especulativa, API compatível com OpenAI, porta 8000."
---

# Splash

Splash é um servidor de inferência para Apple Silicon ([incoai/splash](https://github.com/incoai/splash)) que serve modelos GGUF e MLX com decodificação especulativa DFlash2. Ele expõe APIs compatíveis com OpenAI e Anthropic; o asiai faz o benchmark pela compatível com OpenAI.

## Configuração

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Detalhes

| Propriedade | Valor |
|----------|-------|
| Porta padrão | 8000 |
| Tipo de API | Compatível com OpenAI |
| Reporte de VRAM | Não |
| Formato de modelo | GGUF, MLX |
| Detecção | `owned_by: "splash"` em `/v1/models`, versão a partir do keg do Homebrew do processo que serve |
| Requisitos | Apple Silicon, macOS, Homebrew (veja o README do projeto para o hardware suportado) |

## Notas

- O Splash compartilha a porta 8000 com oMLX, vllm-mlx, vMLX e Rapid-MLX. O asiai os distingue pelo campo `owned_by` de `/v1/models`.
- O Splash não tem endpoint de versão. O asiai lê a versão do keg do Homebrew a partir do qual o processo que serve é executado; um servidor iniciado a partir de outra instalação não informa nenhuma versão.
- A decodificação especulativa ocorre no servidor e é transparente para o cliente compatível com OpenAI: a geração passa pelo caminho padrão de benchmark em streaming.

## Veja também

Compare motores com `asiai bench --engines splash` --- [saiba como](../benchmark-llm-mac.md)
