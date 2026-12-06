---
description: "Apple SiliconでのSplashベンチマーク：投機的デコードを備えたGGUF・MLXサーバー、OpenAI互換API、ポート8000。"
---

# Splash

SplashはApple Silicon向けの推論サーバーで（[incoai/splash](https://github.com/incoai/splash)）、DFlash2投機的デコードによりGGUFおよびMLXモデルを提供します。OpenAIおよびAnthropic互換のAPIを公開しており、asiaiはOpenAI互換APIを通じてベンチマークを行います。

## セットアップ

```bash
brew install incoai/tap/splash
splash serve --model <model>
```

## 詳細

| プロパティ | 値 |
|----------|-------|
| デフォルトポート | 8000 |
| APIタイプ | OpenAI互換 |
| VRAMレポート | いいえ |
| モデルフォーマット | GGUF、MLX |
| 検出方法 | `/v1/models` の `owned_by: "splash"`、バージョンはサービング中のプロセスのHomebrew kegから取得 |
| 要件 | Apple Silicon、macOS、Homebrew（対応ハードウェアはプロジェクトのREADMEを参照） |

## 備考

- SplashはoMLX、vllm-mlx、vMLX、Rapid-MLXとポート8000を共有します。asiaiは `/v1/models` の `owned_by` フィールドで区別します。
- Splashにはバージョンエンドポイントがありません。asiaiは、サービング中のプロセスが実行されているHomebrew kegからバージョンを読み取ります。別のインストールから起動されたサーバーはバージョンを報告しません。
- 投機的デコードはサーバー側で行われ、OpenAI互換クライアントからは透過的です。生成は標準のストリーミングベンチマーク経路を通ります。

## 関連項目

`asiai bench --engines splash` でエンジンを比較 --- [方法を学ぶ](../benchmark-llm-mac.md)
