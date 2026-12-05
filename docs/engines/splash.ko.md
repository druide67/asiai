---
description: "Apple Silicon에서의 Splash 벤치마크: 추측 디코딩을 갖춘 GGUF 및 MLX 서버, OpenAI 호환 API, 포트 8000."
---

# Splash

Splash는 Apple Silicon용 추론 서버로([incoai/splash](https://github.com/incoai/splash)), DFlash2 추측 디코딩으로 GGUF 및 MLX 모델을 제공합니다. OpenAI 및 Anthropic 호환 API를 노출하며, asiai는 OpenAI 호환 API를 통해 벤치마크합니다.

## 설정

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## 세부 정보

| 속성 | 값 |
|----------|-------|
| 기본 포트 | 8000 |
| API 유형 | OpenAI 호환 |
| VRAM 보고 | 아니요 |
| 모델 형식 | GGUF, MLX |
| 감지 방법 | `/v1/models`의 `owned_by: "splash"`, 버전은 서빙 중인 프로세스의 Homebrew keg에서 읽음 |
| 요구사항 | Apple Silicon, macOS, Homebrew (지원 하드웨어는 프로젝트 README 참조) |

## 참고

- Splash는 oMLX, vllm-mlx, vMLX, Rapid-MLX와 포트 8000을 공유합니다. asiai는 `/v1/models`의 `owned_by` 필드로 구별합니다.
- Splash에는 버전 엔드포인트가 없습니다. asiai는 서빙 중인 프로세스가 실행되는 Homebrew keg에서 버전을 읽습니다. 다른 설치본에서 시작된 서버는 버전을 보고하지 않습니다.
- 추측 디코딩은 서버 측에서 이루어지며 OpenAI 호환 클라이언트에는 투명합니다. 생성은 표준 스트리밍 벤치마크 경로를 거칩니다.

## 참고 항목

`asiai bench --engines splash`로 엔진 비교 --- [방법 알아보기](../benchmark-llm-mac.md)
