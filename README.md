# Universal 3D × MiniMax H3 & Blender Cycles OptiX Studio

任意の 3D モデル（`.glb` / `.obj`）・Blender シーン（`.blend`）・参照画像/動画/音声から、**ワンストップで MiniMax H3（音声付き動画）および Blender Cycles OptiX レンダリング**を Google Colab L4（24GB VRAM）上で実行できるスタジオ＋ローカル MCP ブリッジ一式です。

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/zentakashi/universal-3d-h3-studio/blob/initial-release/colab/universal_3d_h3_colab_l4.ipynb)

> **[📖 初心者向けステップバイステップ・ビジュアルマニュアルを読む (docs/MANUAL_JA.md)](docs/MANUAL_JA.md)**

## ディレクトリ構成

```text
universal-3d-h3-studio/
├── frontend/
│   └── studio.html                      # モノクロ＋オレンジ 完結型 汎用 Studio Web UI
├── templates/
│   └── camera_presets.json              # カメラワーク18種（基本6＋映画6＋CM/製品6）定義カタログ
├── server/
│   ├── studio_server.py                 # FastAPI 統合サーバー (MiniMax H3 + Blender Cycles OptiX + /api/camera_presets)
│   └── blender_render_optix.py          # Colab L4 用ヘッドレス Blender Cycles OptiX レンダラー
├── mcp/
│   ├── blender_colab_mcp.py             # 標準ライブラリのみで動くローカル MCP サーバー (stdio)
│   ├── blender_colab_addon.py           # 軽量 Blender アドオン (TCP 9876 ブリッジ)
│   └── mcp_config.example.json          # Antigravity / Cursor / Claude Desktop 用 MCP 設定例
├── colab/
│   └── universal_3d_h3_colab_l4.ipynb   # Google Colab L4 ワンストップ起動ノートブック
└── vendor/three/                        # Three.js r170 (オフライン対応)
```

---

## 主な機能

### 1. Universal 3D × MiniMax H3 Studio Web UI（モノクロ＋オレンジ差し色）
- **汎用 3D ローダー & プリセット**：任意の `.glb` / `.obj` をドラッグ＆ドロップで読込・自動スケール調整。ダーク / ライトテーマ切替対応。
- **カメラワーク・テンプレート 18 種 & ホバー 3D ライブプレビュー**：
  - カテゴリ別フィルター（`基本 6` / `映画 6` / `CM・製品 6`）と、マウスオーバーで **リアルタイム 3D 視点アニメーション＋軌道レーダー＋FOV/ROLL 表示** を確認できるフローティングプレビューを搭載。
  - `templates/camera_presets.json`（および `GET /api/camera_presets`）に全 18 種の定義とプロンプトヒントを収録。
  - `+ 現在視点を追加` で任意の視点列を登録・補間するカスタム・キーフレーム機能付き。
- **マルチモーダル参照管理**：3D ビューのライブ・ビューファインダー付きキャプチャ (`<Picture 1..9>`)、5 秒録画 (`<Video 1..3>`)、音声 (`<Audio 1..3>`)。
- **画面比率・解像度・FPS 選択**：
  - 画面比率：`16:9` / `9:16` / `4:3` / `3:4` / `1:1`
  - 解像度：`720p` / `1080p`（Blender API では `4k` も指定可能）
  - フレームレート：`24fps` / `30fps` / `60fps`

### 2. ローカル Blender MCP × Google Colab L4 Cycles OptiX（パターン A ハイブリッド）

```text
ローカル PC (CU消費ゼロ)                     Google Colab (NVIDIA L4 GPU)
┌────────────────────────────┐               ┌──────────────────────────────┐
│ AI / MCP Client            │               │ Cloudflared Tunnel + Auth    │
│   ├─ blender-mcp (9876)    │               │   ↓ Bearer Token 検証        │
│   └─ blender-colab-l4 ─────┼── .blend ────▶│ FastAPI (studio_server.py)   │
│        └─ 完了後 MP4/PNG保存│◀─ PNG/MP4 ───│   └─ Blender 4.2 Cycles OptiX│
└────────────────────────────┘               └──────────────┬───────────────┘
                                                            ▼
                                               完了後 runtime.unassign()
```

- **コンピュートユニット (CU) 消費を最小化**：モデリングや MCP 編集はローカル Blender で行い、重い **Cycles OptiX パストレーシング** だけ Colab L4 にオフロードできます。
- **Blender 専用高速起動モード**：Colab ノートブック Cell 1 で `INSTALL_COMFYUI = False` に設定すると、MiniMax H3 の巨大モデルをスキップして 1〜2 分で Blender レンダーサーバーを起動できます。
- **ゼロ依存 MCP サーバー**：`mcp/blender_colab_mcp.py` は Python 3.10+ の標準ライブラリのみで動作するため、ローカル側での `pip install` は不要です。

---

## Blender MCP × Colab L4 のセットアップ手順

1. **ローカル側の Blender にポート `9876` ブリッジを用意**
   - すでに `ahujasid/blender-mcp` を導入済みの場合はそのまま利用できます。
   - 未導入の場合は Blender の「編集 → プリファレンス → アドオン → ディスクからインストール」で `mcp/blender_colab_addon.py` を有効化し、3D ビュー右サイドバー（`N` キー）の **Colab L4 → Start MCP Bridge (9876)** を押します。
2. **AI クライアント（Antigravity / Cursor / Claude Desktop 等）に MCP を登録**
   - `mcp/mcp_config.example.json` を参考に `blender-colab-l4` を追加します（パスをローカル配置先に合わせて書き換えてください）。
3. **Google Colab L4 ノートブックを起動**
   - `colab/universal_3d_h3_colab_l4.ipynb` を Colab（**L4 GPU** ランタイム）で開き、Cell 1 → (Cell 2) → Cell 3 を実行します。
   - Cell 3 に出力される `COLAB_STUDIO_URL`（`https://xxxx.trycloudflare.com`）と `COLAB_STUDIO_TOKEN` をコピーし、AI クライアントから `configure_colab_server(url=..., token=...)` を呼び出します（環境変数固定でも可）。
4. **レンダリング実行 & 自動終了**
   - 開いているシーンを描画：`pack_and_render_active_blender_scene(mode="still", samples=128, shutdown_after_render=True)`
   - `.blend` ファイルを直接描画：`render_blend_file_on_colab(blend_path="...", ...)`
   - `shutdown_after_render=True` を指定すると、**完成ファイルのダウンロード検証完了後** に自動で `google.colab.runtime.unassign()` を呼び出して L4 GPU ランタイムを解放します。

---

## 作業終了時のご注意
Google Colab のコンピュートユニット保護のため、作業終了後は以下のいずれかで必ず L4 GPU ランタイムを終了してください。
- MCP ツールの `shutdown_after_render=True` または `shutdown_colab_l4_runtime()`
- Studio Web UI 右下タブの **「L4 ランタイム終了」** ボタン
- Colab ノートブック Cell 4 の `runtime.unassign()`
