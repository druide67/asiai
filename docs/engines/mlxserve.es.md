---
description: "Benchmark de mlx-serve en Apple Silicon: servidor MLX nativo, API compatible con OpenAI, puerto 11234."
---

# mlx-serve

mlx-serve es un servidor de inferencia MLX nativo para Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). Un solo puerto sirve APIs compatibles con OpenAI, Anthropic y Ollama; asiai lo evalúa a través de la compatible con OpenAI.

## Instalación

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Detalles

| Propiedad | Valor |
|----------|-------|
| Puerto por defecto | 11234 |
| Tipo de API | Compatible con OpenAI |
| Reporte de VRAM | No |
| Formato de modelo | MLX |
| Detección | `owned_by: "mlx-serve"` en `/v1/models`, o `/api/version` junto con `/props` o `/health` cuando no hay ningún modelo listado; versión desde `/props` o `/api/version` |
| Requisitos | Apple Silicon, macOS, Homebrew |

## Notas

- mlx-serve también responde a `/api/version`, `/health` y `/props`, las rutas que asiai usa para reconocer Ollama y llama.cpp. asiai consulta primero `/api/version`; cuando responde, el campo `owned_by` de `/v1/models` distingue mlx-serve de Ollama. Sin ningún modelo listado, un servidor que también responde a `/props` o `/health` se toma por mlx-serve, ya que Ollama no sirve ninguna de las dos. `owned_by` se lee antes de la comprobación de llama.cpp.
- La versión procede del servidor en ejecución, nunca de la fórmula instalada. Antes de cargar un modelo, `/props` no lleva ninguna y asiai recurre a `/api/version`.
- **Benchmark agéntico:** en una solicitud sin herramientas, mlx-serve transmite el razonamiento dentro del texto de la respuesta. asiai no puede separar ambos, así que el gate `thinking` informa el estado `unseparated` y falla en cada ejecución agéntica que no envía ninguna herramienta. `--fail-on-gate thinking` no puede pasar en este motor; indica en su lugar los gates que exiges (ver [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## Ver también

Compara motores con `asiai bench --engines mlxserve` --- [aprende cómo](../benchmark-llm-mac.md)
