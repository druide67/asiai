---
description: "Benchmark de Splash en Apple Silicon: servidor GGUF y MLX con decodificación especulativa, API compatible con OpenAI, puerto 8000."
---

# Splash

Splash es un servidor de inferencia para Apple Silicon ([incoai/splash](https://github.com/incoai/splash)) que sirve modelos GGUF y MLX con decodificación especulativa DFlash2. Expone APIs compatibles con OpenAI y Anthropic; asiai lo evalúa a través de la compatible con OpenAI.

## Instalación

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Detalles

| Propiedad | Valor |
|----------|-------|
| Puerto por defecto | 8000 |
| Tipo de API | Compatible con OpenAI |
| Reporte de VRAM | No |
| Formato de modelo | GGUF, MLX |
| Detección | `owned_by: "splash"` en `/v1/models`, versión desde el keg de Homebrew del proceso que sirve |
| Requisitos | Apple Silicon, macOS, Homebrew (consulta el README del proyecto para el hardware soportado) |

## Notas

- Splash comparte el puerto 8000 con oMLX, vllm-mlx, vMLX y Rapid-MLX. asiai los distingue por el campo `owned_by` de `/v1/models`.
- Splash no tiene endpoint de versión. asiai lee la versión del keg de Homebrew desde el que se ejecuta el proceso que sirve; un servidor iniciado desde otra instalación no informa ninguna versión.
- La decodificación especulativa ocurre en el servidor y es transparente para el cliente compatible con OpenAI: la generación pasa por la ruta estándar de benchmark en streaming.

## Ver también

Compara motores con `asiai bench --engines splash` --- [aprende cómo](../benchmark-llm-mac.md)
