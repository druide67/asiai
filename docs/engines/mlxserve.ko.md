---
description: "Apple Silicon에서의 mlx-serve 벤치마크: 네이티브 MLX 서버, OpenAI 호환 API, 포트 11234."
---

# mlx-serve

mlx-serve는 Apple Silicon용 네이티브 MLX 추론 서버입니다([ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)). 하나의 포트에서 OpenAI, Anthropic, Ollama 호환 API를 제공하며, asiai는 OpenAI 호환 API를 통해 벤치마크합니다.

## 설정

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## 세부 정보

| 속성 | 값 |
|----------|-------|
| 기본 포트 | 11234 |
| API 유형 | OpenAI 호환 |
| VRAM 보고 | 아니요 |
| 모델 형식 | MLX |
| 감지 방법 | `/v1/models`의 `owned_by: "mlx-serve"`, 또는 나열된 모델이 없을 때는 `/api/version`과 함께 `/props` 또는 `/health`; 버전은 `/props` 또는 `/api/version`에서 읽음 |
| 요구사항 | Apple Silicon, macOS, Homebrew |

## 참고

- mlx-serve는 `/api/version`, `/health`, `/props`에도 응답하는데, 이는 asiai가 Ollama와 llama.cpp를 식별하는 데 사용하는 경로입니다. asiai는 먼저 `/api/version`을 조회하고, 응답이 오면 `/v1/models`의 `owned_by` 필드로 mlx-serve와 Ollama를 구별합니다. 나열된 모델이 없을 때는 `/props` 또는 `/health`에도 응답하는 서버를 mlx-serve로 판정합니다. Ollama는 둘 다 제공하지 않기 때문입니다. `owned_by`는 llama.cpp 검사보다 먼저 읽습니다.
- 버전은 실행 중인 서버에서 가져오며, 설치된 formula에서 가져오지 않습니다. 모델이 로드되기 전에는 `/props`에 버전이 없으므로 asiai는 `/api/version`으로 폴백합니다.
- **에이전트 벤치마크:** 도구가 없는 요청에서 mlx-serve는 추론을 답변 텍스트 안에 스트리밍합니다. asiai는 둘을 구분할 수 없으므로 `thinking` 게이트는 `unseparated` 상태를 보고하고, 도구를 보내지 않는 모든 에이전트 실행에서 실패합니다. 이 엔진에서는 `--fail-on-gate thinking`이 통과할 수 없습니다. 대신 강제할 게이트를 이름으로 지정하세요([Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning) 참조).

## 참고 항목

`asiai bench --engines mlxserve`로 엔진 비교 --- [방법 알아보기](../benchmark-llm-mac.md)
