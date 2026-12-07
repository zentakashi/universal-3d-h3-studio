# Universal 3D × Hunyuan3D-2mv × Blender 5.3 & MiniMax H3 Studio — 初心者向け完全マニュアル

このアプリは、**2D 三面図 / 単一画像からの 3D 自動生成（Hunyuan3D-2mv + Paint）**、**Blender 5.3.0 Cycles OptiX 高画質レンダリング**、および **音声付き HD AI 動画（MiniMax H3）** を Google Colab L4 GPU（24GB VRAM）上で一気通貫統合したオールインワン・スタジオです。

> [!TIP]
> 難しい設定は不要です。まずはインストール不要の「**ローカルモード**」で 3D 画面を触ってみて、準備ができたら「**Colab L4 モード**」へ接続し、**2D三面図 → `.glb` 自動生成 → ステージ演出 → 音声付き動画化**（またはローカル MCP 経由の全自動 3D/CG 生成）を実行できます。

---

## システム全体構成（インフォグラフィック）

![システム概要インフォグラフィック](images/system_overview_infographic.png)

### 全体の流れ（6 ステップ）

```mermaid
flowchart LR
    S0["0. 3D生成 (三面図→Hunyuan3D-2mv)"] --> S1["1. ステージ設定 (GLB自動読込・18種カメラ)"]
    S1 --> S2["2. 参照素材を作る (静止画・5秒録画)"]
    S2 --> S3["3. 出力設定 (比率・720p/1080p・FPS)"]
    S3 --> S4["4. Colab L4 で動画 / Blender OptiX 描画"]
    S4 --> S5["5. L4 ランタイムを終了 (課金停止)"]
```

### 選べる 4 つの実践ワークフロー早見表

| ルート | 概要 | おすすめ用途 | Colab L4 起動フラグ（Cell 1） |
|---|---|---|---|
| **ルート A（Web UI 完結）** | 「`0. 3D生成 (Hunyuan3D)`」で三面図送信 → `.glb` 自動読込 → 18種カメラ録画 → 「`3. H3動画`」で音声付き動画化 | ブラウザ操作だけでキャラを動画化したい | `INSTALL_BLENDER=True`, `INSTALL_HUNYUAN3D=True`, `INSTALL_FORMA=True`, `INSTALL_COMFYUI=True` |
| **ルート F（Forma 爆速小物・舞台）** | 「`0. 3D生成 (Forma)`」またはローカル MCP で `Forma-Pipe` 評価 → 17ms・CU消費 0 で水密 `.glb` + SVG 図面出力 | 一眼レフ・ウォッチ・展示台座・建築背景の即時生成 | `npx -y forma-3d mcp`（ローカル完結可・GPU 不要） |
| **ルート B（ローカル AI × ハイブリッド MCP）** | Antigravity / Cursor から `generate_3d_from_turnaround_on_colab`＋`generate_hardsurface_via_forma` → Blender 5.3 統合 → `pack_and_render_active_blender_scene` | 本番 CG 静止画・ターンテーブル・V4/V5 ハイブリッド制作 | `INSTALL_BLENDER=True`, `INSTALL_HUNYUAN3D=True`, `INSTALL_FORMA=True`, `INSTALL_COMFYUI=False` |
| **ルート C（Blender OptiX 単体）** | ローカル `.blend` を L4 OptiX に投げて爆速描画 | 手持ち Blender 5.3 シーンのレンダリング高速化 | `INSTALL_BLENDER=True`, `INSTALL_HUNYUAN3D=False`, `INSTALL_FORMA=False`, `INSTALL_COMFYUI=False`（最速 約1〜2分） |

### 4 エンジンの適材適所ガイド

| エンジン | 得意領域 | 実行場所・特徴 |
|---|---|---|
| **`Forma 0.4.5` (Rust B-Rep)** | カメラ・ウォッチ・展示台座・建築（精密ハードサーフェス） | ローカル / Zero-GPU（17ms・`WT=ok NM=0` 水密保証・SVG 図面付き） |
| **`Hunyuan3D-2mv` ＋ Paint** | キャラクター・ぬいぐるみ・有機造形（2D 三面図からの立体復元） | Colab L4 GPU（3視点幾何制約で頭身・顔・衣服のシワを再現） |
| **`Blender 5.3.0` Cycles OptiX** | 髪（Hair Curves）・2K PBR・リグ・フォトリアル描画 | Colab L4 RT コア / ローカル（AgX スタジオ・128spp・MP4） |
| **`ComfyUI` × MiniMax H3** | 18 種カメラワークからの音声付き実写/アニメ調 AI 動画化 | Colab L4 GPU（Ref2VA / FL2VA / T2VA） |

### 「ローカルモード」と「Colab L4 モード」の違い

| モード | できること | 必要な環境 | コスト・消費 |
|---|---|---|---|
| **ローカルモード** | `.glb`/`.obj` 読込・視点移動・キーフレーム作成・参照画像キャプチャ・5秒録画・設定 JSON 保存 | ブラウザだけ（今すぐ試せる） | **完全無料**（PC ブラウザ内で完結） |
| **Colab L4 モード** | 上記すべて ＋ **Hunyuan3D-2mv 3D生成** ＋ **Blender 5.3 Cycles OptiX 高画質描画** ＋ **MiniMax H3 AI 動画＆音声生成** | Google Colab（L4 GPU ランタイム） | Colab コンピュートユニットを消費（※作業後に必ず終了） |

---

## UI 目視チェックギャラリー（最新バージョン）

実際の画面（新設 `0. 3D生成` タブを含むダーク/ライトテーマ・全 4 タブ・アスペクト比ガイド）です。

### 0. 三面図・数式 B-Rep からの 3D 自動生成タブ（`0. 3D生成`）
![3D生成タブ Hunyuan3D-2mv](images/ui_check_00_3d_gen_dark.png)

![3D生成タブ Forma B-Rep ハードサーフェス](images/ui_check_00b_forma_dark.png)

### 1. 初期画面（ダークテーマ・1. ステージタブ・16:9 ビューファインダー）
![初期画面 ダークテーマ 16:9](images/ui_check_01_stage_dark.png)

### 2. プロダクトシーン・スタジオ照明・カスタムキーフレーム 2 点登録
![プロダクトシーン カスタムキーフレーム](images/ui_check_02_product_kf.png)

### 3. 参照素材タブ（`<Pic 1>` ワンクリックキャプチャ）
![参照素材タブ キャプチャ](images/ui_check_03_media_refs.png)

### 4. H3 生成タブ（`9:16` 縦型ショート・`1080p`・`60fps`・API Token 欄）
![H3 生成タブ 9:16 1080p 60fps](images/ui_check_04_h3_gen_9_16_dark.png)

### 5. ライトテーマ（モノクロ＋オレンジ差し色・`1:1` スクエア・`720p`・`30fps`）
![ライトテーマ 1:1 720p 30fps](images/ui_check_05_light_theme.png)

---

## 画面パーツの見方

画面は **「上部のツールバー」「左の 3D ステージ」「右の 3 ステップパネル」** の 3 エリアに分かれています。

| エリア | パーツ名 | 何をする場所か |
|---|---|---|
| **上部バー** | **`3D読込 (.glb/.obj)`** | お手元の 3D モデルファイルを開きます（ドラッグ＆ドロップでも可） |
| **上部バー** | **接続ステータス（丸印）** | グレー＝`ローカルモード`、オレンジ＝`L4 接続済`。クリックすると接続画面へ移動 |
| **上部バー** | **太陽 / 月アイコン** | ダークテーマとライトテーマを切り替えます |
| **左・3D ステージ** | **上部の黒いピル** | 現在のシーン名・カメラモード・出力仕様（例：`16:9 · 720p · 24fps`）を表示 |
| **左・3D ステージ** | **オレンジの枠線（ビューファインダー）** | 選択した画面比率に合わせて表示される「切り抜き範囲」のガイド枠 |
| **左・3D ステージ** | **下部フローティングドック** | 左側＝再生/一時停止＆タイムライン、右側＝`KF追加`・`参照画像`・`5秒録画` |
| **右・操作パネル** | **1. ステージ / 2. 参照素材 / 3. H3 生成** | 左から順に進めるだけで動画が完成する 3 ステップの作業タブ |

---

## STEP 0（新規）：三面図・画像から 3D モデルを自動生成する（0. 3D生成）

手元に 3D ファイルがない場合でも、キャラクターの三面図（または正面写真 1 枚）があれば **Hunyuan3D-2mv + Paint** を使って Colab L4 上で `.glb` と Blender 5.3 シーンを自動生成できます。

![STEP 0: 0. 3D生成タブ](images/ui_check_00_3d_gen_dark.png)

1. **Colab L4 へ接続しておく**（後述 STEP 3 参照）。
2. 右パネルの **`0. 3D生成`** タブを開き、入力方式を選びます：
   - **`三面図1枚 (自動分割)`**（推奨）：正面・左側面・背面が並んだ 1 枚の画像を選択すると、サーバー側で白いスニーカーの欠けを防ぎつつ自動で 3 枚（`1024px RGBA`）に切り出して生成します。
   - **`個別画像 (正面/横/背)`**：別々に用意した画像を指定したい場合に使います（正面画像 1 枚のみでも単一視点生成に自動切替されます）。
3. **オプションを確認する**：
   - `側面向き`：三面図の中央人物が左向きなら **`left`**、右向きなら **`right`**。
   - `Blender 5.3 OptiX 統合` にチェックを入れておくと、生成した `.glb` を高さ `1.26m` に正規化・AgX ライティングした **`scene_v5.blend`** と 6 視点統合画像 **`turnaround_sheet.png`** も同時に作成します。
4. **`Hunyuan3D-2mv で 3D モデル生成`** をクリックすると、プログレスバー完了後に **左側の 3D ステージへ生成済み `.glb` が自動ロード** され、`.glb` / `.blend` のダウンロードと **`1. ステージでカメラ演出へ進む`** ボタンが表示されます。

### 0B. 精密小物・舞台を Zero-GPU で即時生成する場合（`精密小物・舞台 (Forma)`）

キャラクターが持つ一眼レフカメラ・スマートウォッチ・展示台座・建築背景などの **ハードサーフェス形状** は、`0. 3D生成` タブ上部の **`精密小物・舞台 (Forma)`** で GPU を一切使わず（約 17ms）水密 `.glb` と 3 面図 SVG を生成できます。

![STEP 0B: Forma B-Rep パネル](images/ui_check_00b_forma_dark.png)

1. プリセット（**`一眼レフ筐体` / `スマートウォッチ` / `展示台座` / `建築ステージ`**）からベースを選択（スクリプト欄を直接数値調整可能）。
2. 必要に応じて **`Blender 5.3 OptiX で追加統合`** を ON にして **`Forma で水密 GLB 生成 (Zero-GPU)`** をクリック。
3. 生成した `.glb` はそのままステージへ自動ロードされ、`.glb` / **SVG 図面** / `.blend` をダウンロードできます。

---

## STEP 1：3D モデルとカメラの動きを決める（1. ステージ）

まずはブラウザで `frontend/studio.html`（または Colab リンク）を開き、**「1. ステージ」** タブを操作します。

![STEP 1: 3Dモデルとカスタムキーフレーム設定画面](images/ui_check_02_product_kf.png)

1. **3D モデルを用意する**
   - **自分のモデルを使う場合**：PC 内の `.glb` または `.obj`ファイルを、左の 3D 画面へ **ドラッグ＆ドロップ** します（サイズや中心位置は自動で調整されます）。
   - **手元にモデルがない場合**：右側の **`都市・建築` / `プロダクト` / `ジオメトリ`** のボタンをクリックするだけでサンプルを表示できます。
2. **カメラワークを選ぶ**
   - **`360° オービット`**・**`ドリーイン`** などのプリセットを押すと、モデルサイズに合わせてカメラが自動周回します。
   - **オリジナルのカメラワークを作りたい場合（カスタム・キーフレーム）**：
     1. 左の 3D 画面を **マウスドラッグ**（回転）、**ホイール**（ズーム）でスタート視点に合わせる。
     2. **`+ 現在視点を追加`**（または下部ドックの **`+ KF追加`**）を押して `KF 1` を登録する。
     3. もう一度視点を動かし、**`+ 現在視点を追加`** を押して `KF 2` を登録する。
     4. 2 点以上登録すると、自動で視点どうしを滑らかにつないだ **カスタム KF 再生** が始まります！
3. **ライティングを選ぶ**
   - **`夜景ネオン` / `スタジオ` / `夕暮れ` / `デイライト`** からお好みの雰囲気を選択します。

---

## STEP 2：AI に渡す「参照素材」を作る（2. 参照素材）

3D 画面でカメラと構図が決まったら、AI（MiniMax H3）に渡す「お手本素材」をキャプチャします。

![STEP 2: 参照画像・動画・音声の登録画面](images/ui_check_03_media_refs.png)

1. **参照画像（`<Picture 1..9>`）を撮る**
   - 下部ドックの **`参照画像`** ボタンをクリックすると、現在の青いビューファインダー枠内が自動トリミングされ、`<Pic 1>` として登録されます（最大 9 枚）。
   - 手元の写真・イラストを **`画像追加`**（または 3D 画面へのドロップ）で混ぜることもできます。
2. **参照動画（`<Video 1..3>`）を録画する**
   - 下部ドックの青い **`5秒録画`** ボタンをクリックすると、右上の録画ランプ（`● REC`）が点灯し、設定中のカメラワークを 5 秒間自動録画して `<Video 1>` に登録します（最大 3 本）。
3. **参照音声（`<Audio 1..3>`）を追加する（任意）**
   - BGM や声・環境音などの WAV / MP3 ファイルを **`音声追加`** から登録できます（最大 3 本）。

### 画面比率の選び方ガイド

| 画面比率 | 720p サイズ | 1080p サイズ | 向いている用途 |
|---|---|---|---|
| **`16:9`** | `1280 × 720` | `1920 × 1080` | YouTube・横型シネマ・PC プレゼン |
| **`9:16`** | `720 × 1280` | `1080 × 1920` | YouTube ショート・TikTok・Instagram リール |
| **`4:3`** | `960 × 720` | `1440 × 1080` | クラシック映画調・スライド埋め込み |
| **`3:4`** | `720 × 960` | `1080 × 1440` | 縦長バナー・SNS ポートレート投稿 |
| **`1:1`** | `720 × 720` | `1080 × 1080` | Instagram スクエア・サムネイル・商品アイコン |

---

## STEP 3：Google Colab L4 を起動して接続する

AI による実写・アニメ調の動画生成を行うには、Google Colab 上で L4 GPU サーバーを起動します。

1. **起動ノートブックを Google Colab で開く**
   - [Open In Colab](https://colab.research.google.com/github/zentakashi/universal-3d-h3-studio/blob/initial-release/colab/universal_3d_h3_colab_l4.ipynb)
2. **ランタイムを「L4 GPU」に設定する**
   - Colab メニューの **「ランタイム」→「ランタイムのタイプを変更」→「L4 GPU」→「保存」** をクリックします。
3. **Cell 1 → Cell 2 → Cell 3 を上から順に実行する**
   - **Cell 1**：GitHub から最新コードを自動取得し、**Blender 5.3.0**・**Hunyuan3D-2mv + Paint**（`INSTALL_HUNYUAN3D=True` 時）・**ComfyUI**（`INSTALL_COMFYUI=True` 時）をセットアップします。
   - **Cell 2**：MiniMax H3 の AI モデル群を自動ダウンロードします（`INSTALL_COMFYUI=False` の場合は自動スキップ）。
   - **Cell 3**：`studio_server.py` を起動し、最後に **`▶ Universal 3D × MiniMax H3 Studio を開く`** リンクと **MCP 接続情報（`COLAB_STUDIO_URL` / `COLAB_STUDIO_TOKEN`）** を表示します。
4. **スタジオを開く**
   - 出力欄の **`▶ Universal 3D × MiniMax H3 Studio を開く`** リンクをクリックすると、URL・トークン入力不要で自動接続された状態の Studio が開きます（右上が緑色の **`L4 接続済`** になります）。

---

## STEP 4：MiniMax H3 で動画＋音声を生成する（3. H3動画）

Colab L4 と接続できたら、右側の **「3. H3動画」** タブから動画を生成します。

![STEP 4: 9:16・1080p・60fps 設定時の H3 生成タブ](images/ui_check_04_h3_gen_9_16_dark.png)

1. **生成モードを選ぶ**

| モード | 特徴 | こんなときに使う |
|---|---|---|
| **`Ref2VA`**（基本・推奨） | 登録した `<Picture>`・`<Video>`・`<Audio>` を組み合わせて生成 | 3D モデルの見た目やカメラワークを活かしたいとき |
| **`FL2VA`** | 1枚目の画像をスタート、2枚目の画像をゴールとして間を補間 | 開始フレームと終了フレームをきっちり指定したいとき |
| **`T2VA`** | 参照素材を使わずテキストだけで生成 | 手早くテキストから映像＋音声を作りたいとき |

2. **比率・解像度・フレームレートを指定する**
   - **画面比率**：`16:9` / `9:16` / `4:3` / `3:4` / `1:1`
   - **解像度**：`720p`（高速）または `1080p`（フル HD）
   - **フレームレート**：`24`（映画風）/ `30`（標準）/ `60`（なめらか）
   - **ステップ**：テスト時は **`4`** または **`8 (推奨)`** を選ぶと高速です。
3. **プロンプトを整える**
   - 右上の青文字 **「参照タグ自動生成」** をクリックすると、登録した `<Video 1>` や `<Picture 1>` を自動参照する英文プロンプトが入ります。光の色や被写体の質感などを自由に書き足せます。
4. **動画を生成＆保存する**
   - 青い **`MiniMax H3 で動画＋音声を生成`** ボタンを押します。
   - 完了するとプログレスバーの下に再生プレイヤーと **`MP4 をダウンロード`** ボタンが出ます。

> [!NOTE]
> お好みで画面右上の太陽/月アイコンから **ライトテーマ** に切り替えられます。明るい環境での細部確認におすすめです。

![ライトテーマ表示例（1:1 スクエア・720p・30fps）](images/ui_check_05_light_theme.png)

---

## STEP 4.5：ステージのカメラワークで Blender Cycles 最終書き出し（4. Blender書出）

1. **「1. ステージ」でモデルとカメラワークを決める**
   - `.glb` / `.obj` のドロップ、「0. 3D生成」の結果、組み込みシーンのどれでも使えます。
   - カメラワーク（18 種またはカスタム KF）とライティング環境を選びます。
2. **「4. Blender書出」タブを開く**
   - 描画するシーン：`ステージのモデル`（空の Blender シーンへ読み込み、床とライトを自動で用意）または `.blend ファイル`。
   - `ステージで選んだカメラワークを…変換する` がオンなら、ステージと同じ動きのカメラが Blender に作られます。オレンジのビューファインダー枠と同じ構図になります。オフにすると `.blend` 内のカメラを使います。
   - **アニメーション (MP4)**：プリセット 1 周分（カスタム KF は登録順）を、指定した長さ・フレームレートで書き出します。
   - **静止画**：ステージに「今」映っている視点で 1 枚書き出します（再生を一時停止して視点を決めるのがおすすめ）。
3. **`Blender Cycles で最終書き出し`** を押すと、進捗（フレーム・サンプル数）が表示され、完了後に MP4 / PNG をダウンロードできます。

> [!NOTE]
> Colab L4 への接続は「3. H3動画」タブの「Colab L4 接続」欄で行います。`.blend` の場合、被写体の大きさはシーン内の可視メッシュ全体のバウンディングボックスから求めるため、巨大な地面などがあると構図が引き気味になります。

---

## STEP 5（応用）：ローカル AI × Blender MCP で三面図 3D 生成＆Cycles OptiX 遠隔描画

手元の AI クライアント（Antigravity / Cursor / Claude Desktop）とローカル Blender 5.3 を MCP 接続し、**三面図からの 3D 生成〜Blender 5.3 統合〜Cycles OptiX 遠隔レンダリング〜L4 自動終了**までをすべて対話・自動実行できます。

```mermaid
sequenceDiagram
    participant AI as "ローカル AI / Blender 5.3 (9876)"
    participant MCP as "blender-colab-l4 (MCP)"
    participant Colab as "Colab L4 (GPU_LOCK 排他制御)"

    AI->>MCP: generate_3d_from_turnaround_on_colab(turnaround_sheet=...)
    MCP->>Colab: 三面図を送信 (/api/generate_3d_multiview)
    Colab->>Colab: ComfyUI /free → Hunyuan3D-2mv + Paint → Blender 5.3 OptiX
    Colab-->>MCP: model_textured.glb + scene_v5.blend + turnaround_sheet.png 返却
    AI->>MCP: pack_and_render_active_blender_scene(samples=128, shutdown_after_render=True)
    Colab-->>MCP: 最終 PNG / EXR / MP4 をローカルへ返却後に runtime.unassign()
```

1. **Colab 側を起動する（用途に応じてフラグ切替）**
   - **3D 生成＋Blender 5.3 統合のみ**なら Cell 1 で `INSTALL_HUNYUAN3D = True`, `INSTALL_COMFYUI = False`（MiniMax H3 約 40GB をスキップ）。
   - **Blender 5.3 描画専用**なら Cell 1 で `INSTALL_HUNYUAN3D = False`, `INSTALL_COMFYUI = False`（**約 1〜2 分**で起動）。
2. **ローカルの Blender にブリッジを用意する**
   - `ahujasid/blender-mcp` を導入済みの場合はそのまま利用できます。
   - 未導入の場合は Blender の「編集 → プリファレンス → アドオン → ディスクからインストール」で `mcp/blender_colab_addon.py` を有効化し、3D ビュー右パネル（`N` キー）の **`Colab L4 → Start MCP Bridge (9876)`** を押します。
3. **AI クライアントへ MCP を登録する**
   - `mcp/mcp_config.example.json` を参考に `mcp/blender_colab_mcp.py` を登録します（Python 標準ライブラリのみで動作し、`pip install` 不要）。
4. **実際の MCP 呼び出しフロー（AI エージェントへの指示順）**
   1. 接続設定：`configure_colab_server(url="https://xxxx.trycloudflare.com", token="COLAB_STUDIO_TOKEN")`
   2. 三面図から 3D キャラ本体＋Blender シーン生成：
      `generate_3d_from_turnaround_on_colab(turnaround_sheet="/path/to/reference_sheet.jpg", integrate_blender=True, render_samples=64)`
   3. （任意）精密な一眼レフ・スマートウォッチ・展示台座を **CU 消費ゼロの Forma** で生成しローカル Blender へ直接配置：
      `generate_hardsurface_via_forma(script=..., name="dslr_camera", execution="local", import_into_local_blender=True)`
      ※ さらに自由な試行錯誤を行いたい場合は、`mcp/mcp_config.example.json` に同梱の `"forma"`（`npx -y forma-3d mcp`）の `eval` / `inspect` / `tx` / `export` を併用します。
   4. ローカル Blender で仕上げ（髪 Hair Curves・目・リグ追加や微調整）後、本描画＋自動停止：
      `pack_and_render_active_blender_scene(mode="still", samples=128, device="OPTIX", shutdown_after_render=True)`

---

## STEP 6【重要】：使い終わったら L4 ランタイムを終了する

> [!WARNING]
> Google Colab の L4 GPU は起動している間コンピュートユニットを消費します。完成ファイルのダウンロードが終わったら、以下のいずれかの方法で **必ずランタイムを切断・削除** してください。
> 1. Web UI タブ「3. H3動画」の一番下にある赤い **「L4 ランタイム終了」** ボタンを押す
> 2. Blender MCP から `shutdown_after_render=True` または `shutdown_colab_l4_runtime()` を実行する
> 3. Colab ノートブックの **Cell 4（`runtime.unassign()`）** を実行する

---

## よくある質問・トラブルシューティング

| 症状 | 原因と解決方法 |
|---|---|
| **右上がずっと「ローカルモード（黄色）」のまま** | ローカルファイル直接表示中は AI サーバー未接続です。Colab Cell 3 で発行されたリンクから開くか、タブ「3. H3動画」の URL と `API Token` 欄へ Cell 3 の値を入力して「接続」を押してください。 |
| **`HTTP 401 Unauthorized` が出る** | トンネル経由の不正アクセス防止ロックが働いています。Colab Cell 3 に表示された `COLAB_STUDIO_TOKEN` を UI の `API Token` 欄または MCP 設定へ正しく入力してください。 |
| **白いスニーカーや明るい背景が透過で抜けてしまう** | 本システムの `hunyuan3d_runner.py` は外縁フラッドフィル＋2D 背景推定を採用しており白い靴を保護します。もし一部欠ける場合は `三面図1枚` ではなく透過済み PNG を `個別画像` モードで指定してください。 |
| **Colab の起動を速くしたい** | 3D 生成＋Blender のみ時は Cell 1 の `INSTALL_COMFYUI = False`、Blender 描画専用時は `INSTALL_HUNYUAN3D = False` & `INSTALL_COMFYUI = False` にしてください。 |
