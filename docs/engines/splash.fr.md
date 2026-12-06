---
description: "Benchmark Splash sur Apple Silicon : serveur GGUF et MLX avec décodage spéculatif, API compatible OpenAI, port 8000."
---

# Splash

Splash est un serveur d'inférence pour Apple Silicon ([incoai/splash](https://github.com/incoai/splash)) qui sert des modèles GGUF et MLX avec le décodage spéculatif DFlash2. Il expose des API compatibles OpenAI et Anthropic ; asiai le benchmarke via l'API compatible OpenAI.

## Installation

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## Détails

| Propriété | Valeur |
|----------|-------|
| Port par défaut | 8000 |
| Type d'API | Compatible OpenAI |
| Rapport VRAM | Non |
| Format de modèle | GGUF, MLX |
| Détection | `owned_by: "splash"` dans `/v1/models`, version lue dans le keg Homebrew du processus qui sert |
| Prérequis | Apple Silicon, macOS, Homebrew (voir le README du projet pour le matériel supporté) |

## Notes

- Splash partage le port 8000 avec oMLX, vllm-mlx, vMLX et Rapid-MLX. asiai les distingue par le champ `owned_by` de `/v1/models`.
- Splash n'a pas d'endpoint de version. asiai lit la version dans le keg Homebrew depuis lequel tourne le processus qui sert ; un serveur lancé depuis une autre installation ne rapporte aucune version.
- Le décodage spéculatif est côté serveur et transparent pour le client compatible OpenAI : la génération passe par le chemin de benchmark en streaming standard.

## Voir aussi

Comparez les moteurs avec `asiai bench --engines splash` --- [en savoir plus](../benchmark-llm-mac.md)
