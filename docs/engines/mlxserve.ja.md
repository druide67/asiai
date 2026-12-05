---
description: "Apple Siliconでのmlx-serveベンチマーク：ネイティブMLXサーバー、OpenAI互換API、ポート11234。"
---

# mlx-serve

mlx-serveはApple Silicon向けのネイティブMLX推論サーバーです（[ddalcu/mlx-serve](https://github.com/ddalcu/mlx-serve)）。1つのポートでOpenAI、Anthropic、Ollama互換のAPIを提供します。asiaiはOpenAI互換APIを通じてベンチマークを行います。

## セットアップ

```bash
brew tap ddalcu/mlx-serve https://github.com/ddalcu/mlx-serve
brew trust ddalcu/mlx-serve
brew install mlx-serve
mlx-serve serve
```

## 詳細

| プロパティ | 値 |
|----------|-------|
| デフォルトポート | 11234 |
| APIタイプ | OpenAI互換 |
| VRAMレポート | いいえ |
| モデルフォーマット | MLX |
| 検出方法 | `/v1/models` の `owned_by: "mlx-serve"`、またはモデルが一覧にない場合は `/api/version` と `/props` もしくは `/health`。バージョンは `/props` または `/api/version` から取得 |
| 要件 | Apple Silicon、macOS、Homebrew |

## 備考

- mlx-serveは `/api/version`、`/health`、`/props` にも応答します。これらはasiaiがOllamaとllama.cppを識別するために使うルートです。asiaiはまず `/api/version` に問い合わせ、応答があれば `/v1/models` の `owned_by` フィールドでmlx-serveとOllamaを区別します。モデルが一覧にない場合、`/props` または `/health` にも応答するサーバーはmlx-serveと判定されます。Ollamaはどちらも提供しないためです。`owned_by` はllama.cppのチェックより先に読み取られます。
- バージョンは実行中のサーバーから取得し、インストール済みのformulaからは取得しません。モデルがロードされる前は `/props` にバージョンがないため、asiaiは `/api/version` にフォールバックします。
- **エージェントベンチマーク：** ツールなしのリクエストでは、mlx-serveは推論を回答テキストの中にストリーミングします。asiaiは両者を区別できないため、`thinking` ゲートはステータス `unseparated` を報告し、ツールを送信しないすべてのエージェント実行で失敗します。このエンジンでは `--fail-on-gate thinking` は通過できません。代わりに、強制するゲートを名前で指定してください（[Benchmark modes](../bench-modes.md#thinking-gate-on-engines-that-do-not-separate-reasoning) を参照）。

## 関連項目

`asiai bench --engines mlxserve` でエンジンを比較 --- [方法を学ぶ](../benchmark-llm-mac.md)
