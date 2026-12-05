---
description: "Benchmark do mlx-serve no Apple Silicon: servidor MLX nativo, API compatível com OpenAI, porta 11234."
---

# mlx-serve

mlx-serve é um servidor de inferência MLX nativo para Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). Uma única porta serve APIs compatíveis com OpenAI, Anthropic e Ollama; o asiai faz o benchmark pela compatível com OpenAI.

## Configuração

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Detalhes

| Propriedade | Valor |
|----------|-------|
| Porta padrão | 11234 |
| Tipo de API | Compatível com OpenAI |
| Reporte de VRAM | Não |
| Formato de modelo | MLX |
| Detecção | `owned_by: "mlx-serve"` em `/v1/models`, ou `/api/version` junto com `/props` ou `/health` quando nenhum modelo está listado; versão a partir de `/props` ou `/api/version` |
| Requisitos | Apple Silicon, macOS, Homebrew |

## Notas

- O mlx-serve também responde a `/api/version`, `/health` e `/props`, as rotas que o asiai usa para reconhecer Ollama e llama.cpp. O asiai consulta primeiro `/api/version`; quando ela responde, o campo `owned_by` de `/v1/models` distingue o mlx-serve do Ollama. Sem nenhum modelo listado, um servidor que também responde a `/props` ou `/health` é considerado mlx-serve, já que o Ollama não serve nenhuma das duas. `owned_by` é lido antes da verificação de llama.cpp.
- A versão vem do servidor em execução, nunca da fórmula instalada. Antes de um modelo ser carregado, `/props` não traz nenhuma e o asiai recorre a `/api/version`.
- **Benchmark agêntico:** em uma requisição sem ferramentas, o mlx-serve transmite o raciocínio dentro do texto da resposta. O asiai não consegue separar os dois, então o gate `thinking` informa o status `unseparated` e falha em toda execução agêntica que não envia nenhuma ferramenta. `--fail-on-gate thinking` não pode passar neste motor; indique em vez disso os gates que você impõe (veja [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## Veja também

Compare motores com `asiai bench --engines mlxserve` --- [saiba como](../benchmark-llm-mac.md)
