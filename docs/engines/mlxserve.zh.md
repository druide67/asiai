---
description: "mlx-serve 在 Apple Silicon 上的 benchmark：原生 MLX 服务器、OpenAI 兼容 API、端口 11234。"
---

# mlx-serve

mlx-serve 是面向 Apple Silicon 的原生 MLX 推理服务器（[ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)）。它在同一个端口上提供 OpenAI、Anthropic 和 Ollama 兼容的 API；asiai 通过 OpenAI 兼容的 API 对其进行基准测试。

## 安装

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## 详情

| 属性 | 值 |
|----------|-------|
| 默认端口 | 11234 |
| API 类型 | OpenAI 兼容 |
| VRAM 报告 | 否 |
| 模型格式 | MLX |
| 检测方式 | `/v1/models` 中的 `owned_by: "mlx-serve"`；未列出任何模型时，依据 `/api/version` 加上 `/props` 或 `/health`；版本取自 `/props` 或 `/api/version` |
| 系统要求 | Apple Silicon、macOS、Homebrew |

## 说明

- mlx-serve 也会响应 `/api/version`、`/health` 和 `/props`，而 asiai 正是用这些路由来识别 Ollama 和 llama.cpp。asiai 先请求 `/api/version`；当它有响应时，由 `/v1/models` 的 `owned_by` 字段区分 mlx-serve 与 Ollama。未列出任何模型时，同时响应 `/props` 或 `/health` 的服务器被判定为 mlx-serve，因为 Ollama 两者都不提供。`owned_by` 的读取先于 llama.cpp 检查。
- 版本来自正在运行的服务器，绝不取自已安装的 formula。在加载模型之前，`/props` 不带版本，asiai 会回退到 `/api/version`。
- **Agentic 基准测试：** 对于不带工具的请求，mlx-serve 会把推理内容流式输出在答案文本中。asiai 无法区分两者，因此 `thinking` 门控报告状态 `unseparated`，并在每次不发送任何工具的 agentic 运行中失败。`--fail-on-gate thinking` 在该引擎上无法通过；请改为指明你要强制执行的门控（参见 [Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning)）。

## 另请参阅

使用 `asiai bench --engines mlxserve` 比较引擎 --- [了解方法](../benchmark-llm-mac.md)
