---
description: "Splash 在 Apple Silicon 上的 benchmark：支持推测解码的 GGUF 和 MLX 服务器、OpenAI 兼容 API、端口 8000。"
---

# Splash

Splash 是面向 Apple Silicon 的推理服务器（[incoai/splash](https://github.com/incoai/splash)），通过 DFlash2 推测解码提供 GGUF 和 MLX 模型。它提供 OpenAI 和 Anthropic 兼容的 API；asiai 通过 OpenAI 兼容的 API 对其进行基准测试。

## 安装

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## 详情

| 属性 | 值 |
|----------|-------|
| 默认端口 | 8000 |
| API 类型 | OpenAI 兼容 |
| VRAM 报告 | 否 |
| 模型格式 | GGUF、MLX |
| 检测方式 | `/v1/models` 中的 `owned_by: "splash"`，版本取自服务进程所在的 Homebrew keg |
| 系统要求 | Apple Silicon、macOS、Homebrew（支持的硬件请参阅项目 README） |

## 说明

- Splash 与 oMLX、vllm-mlx、vMLX 和 Rapid-MLX 共用端口 8000。asiai 通过 `/v1/models` 的 `owned_by` 字段来区分它们。
- Splash 没有版本端点。asiai 从服务进程运行所在的 Homebrew keg 读取版本；从其他安装位置启动的服务器不会报告版本。
- 推测解码在服务器端进行，对 OpenAI 兼容客户端透明：生成走标准的流式基准测试路径。

## 另请参阅

使用 `asiai bench --engines splash` 比较引擎 --- [了解方法](../benchmark-llm-mac.md)
