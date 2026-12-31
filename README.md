# USB顕微鏡ツール (usb-microscope-tool)

USBデジタル顕微鏡の映像を低遅延プレビューし、静止画撮影・動画録画・クリップボード連携を行う Linux (X11) 向けツールです。
SMD マーキング読み取り・半田付け確認・基板チェックなどで撮った画像・動画を、そのまま CLI・IDE 型 AI エージェント（Antigravity / Claude Code / Cursor 等）や Web チャット型 AI（ChatGPT / Gemini / Claude 等）へ貼り付けて渡す用途に特化しています。

---

## 技術スタック

| 項目 | 選定内容 | 選定理由 |
|---|---|---|
| 言語 | Python 3.12 | システム標準で利用可能。`tomllib` も標準ライブラリに含まれる |
| GUI | GTK 3 (PyGObject / `gi`) | システムに導入済み。GStreamer と GLib メインループを共有可能 |
| 映像パイプライン | GStreamer 1.0 + `xvimagesink` | 低遅延な XVideo ハードウェア描画、固定解像度スケーリングによる安全なズーム、HW エンコーダを統一的に扱える |
| X11 グローバルホットキー | `python3-xlib` | 別アプリが前面でも X11 ルートウィンドウ経由で動作し、競合 (`BadAccess`) も検出可能 |
| 通知・トレイ | `libnotify` (`Notify 0.7`) / `Gtk.StatusIcon` | 別アプリ操作中でも録画中・保存完了・失敗を判別可能 |
| 設定ファイル形式 | TOML (`~/.config/usb-microscope-tool/config.toml`) | 可読性が高く、Python 標準 `tomllib` のみで追加依存なしに読み込み可能 |

---

## 依存パッケージ（Ubuntu / Linux Mint）

```bash
sudo apt install \
  python3-gi gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
  gir1.2-notify-0.7 python3-xlib \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good \
  gstreamer1.0-plugins-bad gstreamer1.0-plugins-ugly gstreamer1.0-vaapi
```

※ 追加の `pip install` は不要です。

---

## クイックスタート

```bash
# 既定（/dev/video0, 1080p モード: 1920x1080 H.264）で起動
./scripts/run.sh

# 低遅延の 480p モード（640x480 YUY2）で起動
./scripts/run.sh --mode 480p

# Web チャット向けにファイル本体コピーモードで起動
./scripts/run.sh --clipboard-mode file

# デバイス・解像度・保存先を指定して起動
./scripts/run.sh -d /dev/video0 -r 1920x1080 --format h264 -o ~/Pictures/microscope

# カメラ一覧 / 対応フォーマット一覧を確認
./scripts/run.sh --list-devices
./scripts/run.sh --list-formats -d /dev/video0

# デスクトップのアプリケーションメニューに登録（「USB顕微鏡ツール」）
./scripts/install-desktop.sh
```

起動時に実際に使用された解像度・フレームレート・入力形式・描画バックエンドがコンソールとステータスバーに表示されます。

### 主な CLI オプション

| オプション | 説明 |
|---|---|
| `-d`, `--device` | カメラデバイス（例: `/dev/video0` または `0`） |
| `-m`, `--mode` | 動作モードプリセット: `1080p`（高画質・H.264）/ `480p`（低遅延・YUY2） |
| `-r`, `--resolution WxH` | 希望解像度（例: `1920x1080`, `1280x720`, `640x480`） |
| `--fps` | 希望フレームレート（例: `30`） |
| `--format` | 入力形式優先: `auto` / `mjpeg` / `yuy2` / `h264` |
| `-o`, `--output-dir` | 保存先フォルダ（既定: `~/Pictures/microscope`） |
| `--image-format` | 静止画の初期圧縮方式: `png` / `jpeg` |
| `--clipboard-mode` | クリップボード連携: `path`（フルパス・CLI/IDE型AI向け）/ `file`（ファイル本体・Webチャット向け） |
| `--capture-hotkey` | 静止画撮影のグローバルホットキー（例: `'<Ctrl><Alt>p'`, `'F9'`） |
| `--record-hotkey` | 録画開始/停止のグローバルホットキー（例: `'<Ctrl><Alt>r'`, `'F10'`） |
| `--no-hotkeys` | X11 グローバルホットキー登録を無効化 |
| `--sink` | 描画バックエンド: `auto`（`xvimagesink` 優先）/ `xv` / `gtk` |
| `--config` | TOML 設定ファイルパス（既定: `~/.config/usb-microscope-tool/config.toml`） |
| `--list-devices` | 利用可能なカメラデバイス一覧を表示して終了 |
| `--list-formats` | 指定カメラの対応フォーマット・解像度一覧を表示して終了 |

---

## 機能と仕様（実装側の裁量項目を含む）

### 1. カメラ動作モード（1080p / 480p）
- ツールバーの **モード** または CLI (`--mode 1080p` / `--mode 480p`) で切替可能です（録画中はロック）。
  - **`1080p (高画質・H264)`**: `1920×1080 @ 30fps`（H.264 入力。対象顕微鏡で 1080p MJPEG 時に発生するフレーム破損を回避）
  - **`480p (低遅延・YUY2)`**: `640×480 @ 30fps`（非圧縮 YUY2、パイプライン遅延 ~0.1ms で位置合わせ・半田付けに最適）
- 露出・ホワイトバランス等のカメラ設定 UI は設けず、カメラ側の自動制御に任せています。

### 2. デジタルズーム
- **範囲選択ズーム**: プレビュー上で **左ドラッグ → リリース**（選択範囲の**長辺を基準**に画面へ合わせます）
- **ズームスライダー**: ツールバーのスライダー（`100%`〜`800%`）。**現在の表示中心**を基準に拡大/縮小します。
- **マウスホイール**: プレビュー上でスクロール（**カーソル位置**を基準に拡大/縮小）。
- **パン（表示位置移動）**: 拡大中に **右ドラッグ / 中ドラッグ / Shift+左ドラッグ**。
- **等倍（100%）リセット**: ツールバーの **100%** ボタン、またはプレビュー上で **左ダブルクリック**。
- **保存時の反映**:
  - **静止画**: 現在のズーム表示範囲（ネイティブ切り出し解像度）を反映して保存。
  - **動画**: ズームは反映せず、**元画角（ズームなし）** で保存。

### 3. 静止画・動画の圧縮方式とハードウェアエンコーダ
- **静止画**:
  1. `PNG (可逆・高画質)`（既定。SMD マーキング読み取り向け）
  2. `JPEG (軽量)`（品質 95）
- **動画（音声なし）**:
  1. `H.264 (MP4)`（既定、8〜10 Mbps）
  2. `H.265 / HEVC (MP4)`（6〜8 Mbps）
  3. `VP9 (WebM)`（8 Mbps）
- **エンコーダ選択肢**（環境で利用可能なものを自動検出して表示）:
  1. `自動 (HW優先)`: NVIDIA NVENC → Intel VA-API → ソフトウェアの順で自動選択
  2. `NVIDIA NVENC (HW)`: `nvh264enc` / `nvh265enc`
  3. `Intel VA-API (HW)`: `vah264enc` / `vaapih264enc`
  4. `ソフトウェア (CPU)`: `x264enc` / `vp9enc`
- 録画中は動画圧縮方式・エンコーダ・カメラモード選択がロックされます。
- **録画中の静止画撮影**: 可能（プレビューのズーム範囲を静止画として保存しつつ、元画角の録画を継続します）。

### 4. 保存先・ファイル名・クリップボード
- **既定の保存先フォルダ**: `~/Pictures/microscope`（設定ファイルまたは `-o/--output-dir` で変更可能）
- **ファイル名**: `YYYYMMDD_HHMMSS_mmm.<ext>`（日時＋ミリ秒）。同一ミリ秒内の連打時は `_001`, `_002`… の連番を `O_EXCL` で原子的に付与し、上書きを防止します。
- **クリップボード連携**:
  - ツールバーの **クリップボード**、設定ファイル (`clipboard_mode = "path" | "file"`)、または CLI (`--clipboard-mode path|file`) で事前にモードを選択できます。
    - **`フルパス (CLI・IDE型AI)`（既定）**: 保存したファイルの絶対パスをテキストとしてコピーします（Antigravity / Claude Code / Cursor などローカルパスを直接参照できるツール・端末向け）。
    - **`ファイル本体 (Webチャット)`**: 静止画は画像データ（`image/png` / `image/jpeg`）＋ファイル URI（`text/uri-list`）、動画はファイル URI（`text/uri-list`）としてクリップボードへ保持します（ChatGPT / Gemini / Claude などのブラウザ入力欄へそのまま `Ctrl+V` で添付可能）。
  - 静止画は書き込み・`fsync` 完了後に、動画は **EOS 処理とファイルフラッシュ完了後** にクリップボードへ反映します。
  - 保存失敗時（権限不足・書き込み不可等）は **クリップボードを一切書き換えず**、エラーを表示・通知します。
  - **保持の仕様**: GTK の X11 クリップボード機構で保持します。デスクトップ環境にクリップボードマネージャが常駐していない場合、本ツールを終了するとコピー済みの内容が消えることがあります。

### 5. グローバルホットキーとバックグラウンドフィードバック
- **既定のホットキー**:
  - 静止画撮影: `<Ctrl><Alt>p`
  - 録画開始／停止: `<Ctrl><Alt>r`
- **変更方法**: `~/.config/usb-microscope-tool/config.toml`（[config.example.toml](config.example.toml) 参照）の `[hotkeys]` セクション、または CLI オプション（`--capture-hotkey`, `--record-hotkey`, `--no-hotkeys`）で変更・無効化できます。
- **別アプリ前面時のフィードバック**:
  - **デスクトップ通知 (`libnotify`)**: 撮影完了・録画開始・録画完了・保存失敗・ホットキー競合を通知
  - **システムトレイアイコン**: 待機中はカメラアイコン、録画中は赤い録画アイコン (`media-record`) に変化（クリックで復帰、右クリックで操作メニュー）
  - **ウィンドウタイトル**: 録画中は先頭に `[REC]` を付与

### 6. 照明制御（UVC / V4L2）
- 接続カメラの V4L2 コントロールから LED / Torch / 照明制御を自動検出し、対応カメラ接続時のみ **照明 ON/OFF** および **照度スライダー** を有効化します。
- 未対応カメラ（例: ケーブルの物理ダイヤルで調光する Jiusion USB顕微鏡）接続時は、照明 UI を自動的に無効化（グレーアウト・`非対応` 表示）します。

### 7. エラー時の扱い
- **カメラ未接続・使用中・権限不足・メタデータノード誤指定**: 起動時に原因・対処法・利用可能なデバイス一覧を標準エラーへ表示し終了コード `1` で終了します。
- **ホットキー競合**: X11 `BadAccess` を検出し、競合したキーと変更方法をデスクトップ通知・ステータスバー・標準エラーへ表示します（GUI ボタンや競合していないキーは継続利用可能）。
- **保存失敗**: クリップボードを維持したまま、赤字のステータス表示・デスクトップ通知・標準エラーで原因を通知します。

---

## 動作環境・ハードウェア互換性

- **OS / ディスプレイ**: **Linux + X11 専用**（`xvimagesink` の XID 埋め込みおよび `python3-xlib` によるグローバルホットキーを使用。Wayland / Windows / macOS は非対応）
- **カメラ**: Linux 標準の UVC / V4L2 準拠 USB 顕微鏡・Web カメラ全般に対応
  - 既定の `1080p` モードは H.264 入力を優先しますが、非対応カメラや非対応解像度の場合は自動的に MJPEG / YUY2・最近傍解像度へフォールバックします
  - 照明制御は V4L2 Flash/Torch CID および LED/Lamp 系の V4L2 コントロールに対応（未対応カメラでは自動的にグレーアウト）
- **動画エンコーダ**: NVIDIA NVENC / Intel・AMD VA-API / ソフトウェア（`x264enc`, `vp9enc` 等）を自動検出
- **動作確認済み環境**: Linux Mint 22.1 (Xia) / X11 / Intel Haswell + NVIDIA GeForce GTX 970M / Jiusion USB デジタル顕微鏡

---

## ライセンス

[MIT License](LICENSE)

---

## ディレクトリ構成

```text
.
├── pyproject.toml              # プロジェクト定義
├── config.example.toml         # 設定ファイルテンプレート (TOML)
├── README.md
├── scripts/
│   ├── run.sh                  # 起動スクリプト
│   └── install-desktop.sh      # デスクトップメニュー登録スクリプト
└── src/
    └── microscope_tool/
        ├── __init__.py
        ├── __main__.py         # `python3 -m microscope_tool`
        ├── cli.py              # CLI引数パース
        ├── config.py           # TOML設定ローダ
        ├── camera.py           # V4L2デバイス検出・エラー判定・解像度/モード選定
        ├── lighting.py         # UVC/V4L2 照明制御検出・操作
        ├── zoom.py             # デジタルズーム座標計算・クロップ領域算出
        ├── capture.py          # 静止画エンコード（PNG/JPEG）・一意保存
        ├── recorder.py         # 動画録画・HW/SWエンコーダ選択・EOS確定処理
        ├── clipboard.py        # クリップボード連携（フルパス／ファイル本体）
        ├── hotkeys.py          # X11 グローバルホットキー登録・競合検出
        ├── notifications.py    # デスクトップ通知 (libnotify)
        ├── pipeline.py         # GStreamer低遅延プレビューパイプライン
        └── app.py              # GTK 3 メインウィンドウ・トレイ・操作UI
```
