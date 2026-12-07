# Universal 3D × Hunyuan3D-2mv × Blender 5.3 OptiX & MiniMax H3 Studio

2D 三面図 / 単一画像からの **Hunyuan3D-2mv + Paint 3D 生成**、**Blender 5.3.0 Cycles OptiX レンダリング**、および **MiniMax H3（音声付き HD 動画生成）** を Google Colab L4（24GB VRAM）上で統合実行できるスタジオ＋ローカル MCP ブリッジ一式です。

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/zentakashi/universal-3d-h3-studio/blob/initial-release/colab/universal_3d_h3_colab_l4.ipynb)

> **[📖 初心者向けステップバイステップ・ビジュアルマニュアルを読む (docs/MANUAL_JA.md)](docs/MANUAL_JA.md)**

![システム概要インフォグラフィック](docs/images/system_overview_infographic.png)

## ディレクトリ構成

```text
universal-3d-h3-studio/
├── frontend/
│   └── studio.html                      # モノクロ＋オレンジ 5タブ統合 Studio Web UI (0. 3D生成 〜 4. Blender書出)
├── templates/
│   ├── camera_presets.json              # カメラワーク18種（基本6＋映画6＋CM/製品6）定義カタログ
│   └── forma_presets.json               # Forma-Pipe ハードサーフェスプリセット4種 (一眼レフ/時計/台座/建築)
├── server/
│   ├── studio_server.py                 # FastAPI 統合サーバー (GPU排他ロック + Hunyuan3D + Forma + Blender 5.3 + ComfyUI)
│   ├── forma_runner.py                  # wrong-nebula/forma (Zero-GPU B-Rep GLB + PNG + SVG図面) ランナー
│   ├── hunyuan3d_runner.py              # Hunyuan3D-2mv + Paint サブプロセスワーカー（三面図自動3分割付き）
│   ├── blender_integrate_v5.py          # GLB → Blender 5.3 正規化・AgXスタジオ・ターンアラウンド生成
│   └── blender_render_optix.py          # Colab L4 用ヘッドレス Blender 5.3 Cycles OptiX レンダラー
├── mcp/
│   ├── blender_colab_mcp.py             # 標準ライブラリのみで動くローカル MCP サーバー (stdio)
│   ├── blender_colab_addon.py           # 軽量 Blender アドオン (TCP 9876 ブリッジ)
│   └── mcp_config.example.json          # 3連 MCP 設定例 (forma + mcp-for-blender + blender-colab-l4)
├── colab/
│   └── universal_3d_h3_colab_l4.ipynb   # Google Colab L4 ワンストップ起動ノートブック
└── vendor/three/                        # Three.js r170 (オフライン対応)
```

---

## 主な機能

### 1. Universal 3D Studio Web UI（5 タブ × 4 エンジン統合ワークフロー）
- **`0. 3D生成`（Hunyuan3D-2mv / Forma B-Rep 切替）**：
  - **有機キャラ (`Hunyuan3D-2mv`)**：三面図 1 枚（自動 3 分割＋白靴保護 RGBA 切り抜き）または個別視点（`front / left / back`）から `.glb` と `scene_v5.blend` を生成。
  - **精密小物・舞台 (`Forma 0.4.5`)**：`Forma-Pipe` スクリプト＋4 種プリセット（一眼レフ筐体 / スマートウォッチ / 展示台座 / 建築ステージ）から Zero-GPU・約 17ms で水密 `.glb` と SVG 図面を生成し、そのままステージへ自動ロード。
- **`1. ステージ`（18 種カメラワーク）**：`基本 6` / `映画 6` / `CM・製品 6` のライブ 3D ホバープレビュー、および任意視点のカスタム・キーフレーム補間。
- **`2. 素材`**：ビューファインダー付きキャプチャ (`<Picture 1..9>`)、5 秒録画 (`<Video 1..3>`)、音声 (`<Audio 1..3>`)。
- **`3. H3動画`**：`16:9` / `9:16` / `4:3` / `3:4` / `1:1`、`720p` / `1080p`、`24/30/60fps` で音声付き動画を生成（音声 VAE で音声も復号して MP4 に多重化。音声が無い場合は完了表示で警告）。
- **`4. Blender書出`**：ステージのモデル（`.glb` / `.obj` / 組み込みシーン）または `.blend` を、ステージで選んだカメラワーク（18 種・カスタム KF・手動視点）付きで Blender Cycles OptiX により静止画 / MP4 へ最終書き出し。カメラワークはステージのオレンジ枠と同じ構図になるよう Blender カメラのキーフレームに変換されます。

### 2. ローカル Blender 5.3 MCP × Google Colab L4 Cycles OptiX & Hunyuan3D-2mv

```text
ローカル PC (CU消費ゼロ)                     Google Colab (NVIDIA L4 24GB VRAM)
┌────────────────────────────┐               ┌───────────────────────────────────┐
│ AI / MCP Client / Web UI   │               │ Cloudflared Tunnel + Bearer Token │
│   ├─ blender-mcp (9876)    │               │   ↓ GPU_LOCK + ComfyUI /free      │
│   └─ blender-colab-l4 ─────┼── 3面図/blend▶│ FastAPI (studio_server.py)        │
│        └─ GLB/blend/MP4保存│◀─ GLB/PNG/MP4─│   ├─ Hunyuan3D-2mv + Paint        │
│                            │               │   ├─ Blender 5.3.0 Cycles OptiX   │
│                            │               │   └─ ComfyUI MiniMax H3           │
└────────────────────────────┘               └───────────────┬───────────────────┘
                                                             ▼
                                                完了後 runtime.unassign()
```

- **24GB VRAM 排他制御**：`GPU_LOCK` と ComfyUI `/free` ＋ サブプロセス終了時のメモリ解放により、L4 1 枚で 3 つの重量級 AI/CG エンジンを OOM なく安全に切り替えられます。
- **起動フラグによる高速化**：Colab Cell 1 で `INSTALL_COMFYUI = False` にすれば Hunyuan3D＋Blender 5.3 のみを高速起動、`INSTALL_HUNYUAN3D = False` も併用すれば Blender 5.3 Cycles OptiX 専用機として **1〜2 分** で起動します。
- **ゼロ依存 MCP ＋ 3 連構成**：`mcp/mcp_config.example.json` に **`forma` (`npx -y forma-3d mcp`)** ＋ **`blender` (`mcp-for-blender`)** ＋ **`blender-colab-l4`** の 3 連構成を同梱（`generate_hardsurface_via_forma` / `generate_3d_from_turnaround_on_colab` 追加済み）。

---

## Blender MCP × Colab L4 のセットアップ手順

1. **ローカル側の Blender にポート `9876` ブリッジを用意**
   - すでに `ahujasid/blender-mcp` を導入済みの場合はそのまま利用できます。
   - 未導入の場合は Blender の「編集 → プリファレンス → アドオン → ディスクからインストール」で `mcp/blender_colab_addon.py` を有効化し、3D ビュー右サイドバー（`N` キー）の **Colab L4 → Start MCP Bridge (9876)** を押します。
2. **AI クライアント（Antigravity / Cursor / Claude Desktop 等）に MCP を登録**
   - `mcp/mcp_config.example.json` を参考に `forma` / `blender` / `blender-colab-l4` を追加します（パスをローカル配置先に合わせて書き換えてください）。
3. **Google Colab L4 ノートブックを起動**
   - `colab/universal_3d_h3_colab_l4.ipynb` を Colab（**L4 GPU** ランタイム）で開き、Cell 1 → (Cell 2) → Cell 3 を実行します。
   - Cell 3 に出力される `COLAB_STUDIO_URL`（`https://xxxx.trycloudflare.com`）と `COLAB_STUDIO_TOKEN` をコピーし、AI クライアントから `configure_colab_server(url=..., token=...)` を呼び出します。
4. **3D 生成・レンダリング実行 & 自動終了**
   - 三面図から 3D 生成＋OptiX 描画：`generate_3d_from_turnaround_on_colab(turnaround_sheet="...", integrate_blender=True, shutdown_after_render=False)`
   - Forma でハードサーフェス小物を即時生成しローカル Blender へ配置：`generate_hardsurface_via_forma(script="...", name="dslr_camera", execution="local", import_into_local_blender=True)`
   - 開いているシーンを描画：`pack_and_render_active_blender_scene(mode="still", samples=128, shutdown_after_render=True)`
   - `.blend` ファイルを直接描画：`render_blend_file_on_colab(blend_path="...", ...)`
   - `shutdown_after_render=True` を指定すると、**完成ファイルのダウンロード検証完了後** に自動で `google.colab.runtime.unassign()` を呼び出して L4 GPU ランタイムを解放します。

---

## 作業終了時のご注意
Google Colab のコンピュートユニット保護のため、作業終了後は以下のいずれかで必ず L4 GPU ランタイムを終了してください。
- MCP ツールの `shutdown_after_render=True` または `shutdown_colab_l4_runtime()`
- Studio Web UI 右下タブの **「L4 ランタイム終了」** ボタン
- Colab ノートブック Cell 4 の `runtime.unassign()`
