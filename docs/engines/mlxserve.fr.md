---
description: "Benchmark mlx-serve sur Apple Silicon : serveur MLX natif, API compatible OpenAI, port 11234."
---

# mlx-serve

mlx-serve est un serveur d'inférence MLX natif pour Apple Silicon ([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). Un seul port sert des API compatibles OpenAI, Anthropic et Ollama ; asiai le benchmarke via l'API compatible OpenAI.

## Installation

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## Détails

| Propriété | Valeur |
|----------|-------|
| Port par défaut | 11234 |
| Type d'API | Compatible OpenAI |
| Rapport VRAM | Non |
| Format de modèle | MLX |
| Détection | `owned_by: "mlx-serve"` dans `/v1/models`, ou `/api/version` avec `/props` ou `/health` quand aucun modèle n'est listé ; version lue dans `/props` ou `/api/version` |
| Prérequis | Apple Silicon, macOS, Homebrew |

## Notes

- mlx-serve répond aussi à `/api/version`, `/health` et `/props`, les routes qu'asiai utilise pour reconnaître Ollama et llama.cpp. asiai interroge d'abord `/api/version` ; quand elle répond, le champ `owned_by` de `/v1/models` distingue mlx-serve d'Ollama. Sans modèle listé, un serveur qui répond aussi à `/props` ou `/health` est pris pour mlx-serve, car Ollama ne sert ni l'une ni l'autre. `owned_by` est lu avant le contrôle llama.cpp.
- La version vient du serveur en cours d'exécution, jamais de la formule installée. Avant qu'un modèle soit chargé, `/props` n'en porte aucune et asiai se replie sur `/api/version`.
- **Benchmark agentique :** sur une requête sans outil, mlx-serve streame le raisonnement dans le texte de la réponse. asiai ne peut pas distinguer les deux, donc la gate `thinking` rapporte le statut `unseparated` et échoue sur chaque run agentique qui n'envoie aucun outil. `--fail-on-gate thinking` ne peut pas passer sur ce moteur ; nommez plutôt les gates que vous imposez (voir [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)).

## Voir aussi

Comparez les moteurs avec `asiai bench --engines mlxserve` --- [en savoir plus](../benchmark-llm-mac.md)
