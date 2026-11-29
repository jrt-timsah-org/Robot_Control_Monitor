# Robot Control Monitor

ロボコン用のダメージパネル検出・操作画面です。同梱の `models/robot_panel/best.pt`（YOLO）で相手パネルを検出し、中央のガイド枠内のパネルに **ID・信頼度・推定距離** を重ねて表示します。

ラズパイ（Pi 4 / Pi 5 + 7インチ画面）への移植を見据えて、**カメラ取得・YOLO推論・UI描画を別スレッドに分離**し、画面サイズに追従するコンパクトUIへ変更しました。見た目は旧版と少し変わりますが、操作系はそのまま使えます。

---

## 主な最適化ポイント

- **UIスレッドの負荷を削減**  
  カメラ読込とYOLO推論をバックグラウンド化。UIは「最新フレームの表示・枠描画・ボタン処理」だけを担当します。
- **Pi向けプリセット**  
  `--profile pi` で `640×480 / AI 320px / 2フレームに1回推論 / 全画面 / 手ブレ補正OFF`。
- **画面サイズに追従するUI**  
  1440×900固定をやめ、上部ステータスバー＋下部操作バー＋右側設定オーバーレイに再構成。800×480でも操作できます。
- **表示パイプラインの軽量化**  
  OpenCVで画面サイズへ直接リサイズしてからTkへ渡します。旧版の巨大なPIL画像リサイズを廃止。
- **手ブレ補正の軽量化**  
  動き推定を320px幅で実行。Piでは初期OFF（必要なら `STAB` でON）。
- **モデル読込の非同期化**  
  起動直後にカメラ画面が出ます。モデル読込中・失敗時もUIは落ちません。
- **NCNN / ONNX の自動選択**  
  `best_ncnn_model/` → `best.onnx` → `best.pt` の順で自動使用。PiではNCNNを推奨。
- **設定の永続化**  
  信頼度・AI解像度・クラス・距離校正値などを `monitor_settings.json` に自動保存。
- **現場向けの堅牢化**  
  カメラ切断時の自動再接続、`STOP` 後の `RESUME`、選択IDのトラック固定（左右の並び替えで選択が飛ばない）。

---

## 起動（Raspberry Pi OS Lite）

Pi 4 / Pi 5 と **Raspberry Pi OS Lite 64-bit（Bookworm / Trixie）** を想定しています。Pi にコピーしたプロジェクトのディレクトリでセットアップします。

```bash
# 初回セットアップ
./setup-pi.sh

# Pi 本体のテキストコンソール（tty1 など）で起動
./launch-pi.sh

# USBカメラの番号を指定する場合
./launch-pi.sh --camera 1
```

`setup-pi.sh` は Xorg、Tk、Python 仮想環境、CPU 版の PyTorch を含むアプリの依存パッケージをまとめてインストールします。一般ユーザーで実行すると、システムパッケージのインストール時だけ `sudo` を使います。途中で止まった場合は同じコマンドを再実行できます。

起動スクリプトが専用の Xorg セッションを立ち上げ、モニターを枠なしの全画面で表示します。デスクトップ環境は不要です。セッション中は画面のブランクと省電力による消灯を無効にします。**Ctrl+Q** または **SETTINGS → QUIT** で終了すると、元のテキストコンソールに戻ります。SSH からはセットアップまで実行できます。

同梱の `best.pt` で起動できます。変換済みの NCNN / ONNX が自動選択された場合、セットアップ時にその実行環境も入ります。推論が重い場合は、下の「Pi向けモデル変換」の手順で NCNN 版に切り替えられます。

### SD カードから Wi-Fi・有線設定を変更

Pi をシャットダウンして SD カードを Linux PC に挿し、`rootfs` をマウントします。PC 側に Python 3 と NetworkManager の `nmcli` があれば、番号で操作するメニューを開けます。Bookworm / Trixie の NetworkManager プロファイルが対象です。[Raspberry Pi のネットワーク設定](https://www.raspberrypi.com/documentation/computers/configuration.html)

```bash
# 自動検出
sudo python3 -I pi-network-tui.py

# rootfs を手動指定
sudo python3 -I pi-network-tui.py "/media/$USER/rootfs"
```

- Wi-Fi と有線接続の追加・編集・削除。Wi-Fi は WPA2 / WPA3 Personal、オープン、非公開 SSID に対応します。
- `優先Wi-Fi切替` で選んだプロファイルの自動接続をオンにし、ほかの自動接続 Wi-Fi より優先します。ほかの Wi-Fi は接続候補として残ります。
- プロファイルごとに自動接続、優先度、IPv4 の DHCP／固定 IP、ゲートウェイ、DNS を設定できます。

パスワードは端末に表示せず、SD の NetworkManager プロファイルに root 専用権限で保存します。作業後に SD を安全に取り外し、Pi を起動すると設定が反映されます。[NetworkManager のキーファイル形式](https://networkmanager.dev/docs/api/1.54.3/nm-settings-keyfile.html)

## 起動（Mac / 開発PC）

```bash
cd /Users/takaaki.h/Downloads/Robot_Control_Monitor

# 初回のみ
/opt/homebrew/bin/python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

# 起動
.venv/bin/python app.py
```

Homebrew の Python 3.14 を使う場合、Tk GUI は別途導入します。

```bash
brew install python-tk@3.14
```

`ModuleNotFoundError: No module named '_tkinter'` が出る場合は、上記を実行してターミナルを開き直してください。

### 起動オプション

```bash
# Pi向け設定をMacで確認（全画面）
.venv/bin/python app.py --profile pi

# Pi向け設定をウィンドウ表示（開発用）
.venv/bin/python app.py --profile pi --windowed

# カメラ番号を指定
.venv/bin/python app.py --camera 1

# 全画面を強制
.venv/bin/python app.py --fullscreen
```

`--profile auto`（既定）は、Linux + `aarch64` / `armv7l` ならPi、それ以外はデスクトップとして起動します。

---

## 画面と操作

### 上部ステータスバー

| 表示 | 内容 |
|---|---|
| `● LIVE` / `● LINK` / `● OFFLINE` | カメラ接続状態 |
| `FPS` | 画面描画FPS |
| `AI 38ms` | YOLO推論時間（`AI LOAD` / `AI ERR` も表示） |
| `TGT 2` | 現在のターゲット数 |
| `SEL 01` | 選択中ID |
| `DIST 1.23m` | 選択中パネルまでの推定距離 |
| `PAD ●` | コントローラー接続 |
| `48°C` | PiのCPU温度（取得できる場合） |

### 下部操作バー

| ボタン | 動作 |
|---|---|
| `DETECT` | YOLO検出ON/OFF |
| `STAB` | 電子手ブレ補正ON/OFF |
| `GUIDE` | 中央ガイド枠の表示＋ガイド内フィルタON/OFF |
| `AI 320` | 推論解像度を `256 → 320 → 480 → 640 → 960` で切替 |
| `SETTINGS` | 右側の設定オーバーレイを開閉 |
| `RESUME` | `STOP` 後にカメラを再開（STOP中のみ表示） |
| `STOP` | カメラを解放して緊急停止（`ESC` と同じ） |

`STOP` はカメラを解放するだけです。ロボットのモーター等は別系統で停止してください。

### 設定オーバーレイ

`SETTINGS` で映像の右側に開きます。映像の上に重なるだけで、下部の `STOP` は常に押せます。

- `CAMERA` : カメラ番号 / `RECONNECT`
- `CONFIDENCE` : YOLO検出しきい値（10〜95%）
- `MAX ASPECT` : 縦横比フィルタ（1.1〜3.0）
- `AI RESOLUTION` : 256 / 320 / 480 / 640 / 960
- `AI RATE` : 毎フレーム / 1/2 / 1/3
- `CLASS FILTER` : 複数クラスモデルのときだけ表示
- `DISTANCE CALIBRATION` : パネル実寸・既知距離・校正
- `SYSTEM` : 使用モデル、エラー、プロファイル

### キーボード

| キー | 動作 |
|---|---|
| `Space` | 検出ON/OFF |
| `G` | ガイドON/OFF |
| `S` | 手ブレ補正ON/OFF |
| `F` | AI解像度を切替 |
| `←` / `→` | ターゲット選択 |
| `Enter` | 選択ターゲットに `[HIT!]` |
| `C` | 選択ターゲットで距離校正 |
| `R` | カメラ再開（STOP後） |
| `Esc` | 緊急停止 |
| `F11` | 全画面切替（通常起動時） |
| `Ctrl+Q` | 終了してコンソールに戻る（Lite の全画面起動時） |

### USBコントローラー（Nintendo Switch Pro Controller）

- `L2 / ZL` : 前のターゲット
- `R2 / ZR` : 次のターゲット
- `A` : `[HIT!]`
- トリガーが軸で露出するドライバにも対応（軸4/5）。

---

## 表示の仕様

- **ガイド枠** : 画面の中央1/3（上1/3〜下2/3）に表示。パネルが入るとアンバー→グリーンに変化します。
- **ガイド内フィルタ** : `GUIDE ON` のとき、パネル中心が中央1/3に入っている検出だけを採用します。`GUIDE OFF` にすると画面全体を対象にします。
- **ID** : 画面左から右へ `01, 02, …` を毎フレーム割り当て。
- **選択** : アンバー枠＋`SELECT`。選択はトラックに固定されるため、パネルの左右順が入れ替わっても選択が飛びにくい。
- **HIT** : 選択パネルが緑/赤で点滅し、`[ HIT! ]` を表示。
- **距離** : 校正後、各枠と上部バーに表示。
- **枠の寿命** : 初回検出から表示。3回連続で見失うと消えます。縦横比が推論ごとに35%以上急変した枠は表示しません。

---

## 距離推定

パネル正面の一辺を **145 mm** として、検出枠の大きさから距離を推定します。初回のみ校正してください。

1. 正面をカメラへ向けたパネルを、既知距離（例: 1000 mm）に置く。
2. `SETTINGS` の `PANEL (mm)` が `145`、`KNOWN (mm)` が実測距離になっていることを確認。
3. パネルを選択（`←` / `→` またはコントローラー）。
4. `CALIBRATE SELECTED` を押す。

校正値（焦点距離）は `monitor_settings.json` に保存され、次回起動時も使われます。カメラ・解像度・レンズを変えた場合は再校正してください。

---

## YOLOモデル

既定では `models/robot_panel/best.pt` を読み込みます。次の順で自動選択します。

1. 環境変数 `ROBOT_PANEL_MODEL`
2. `models/robot_panel/best_ncnn_model/`
3. `models/robot_panel/best.onnx`
4. `models/robot_panel/best.pt`

```bash
# 別モデルを指定
ROBOT_PANEL_MODEL=/path/to/best.pt .venv/bin/python app.py
```

### Pi向けモデル変換（NCNN推奨）

```bash
# NCNN（Pi 4/5 推奨）
.venv/bin/python -m pip install ncnn
.venv/bin/python export_pi_model.py --format ncnn --imgsz 320

# ONNX も同時に作る場合
.venv/bin/python -m pip install onnx onnxslim
.venv/bin/python export_pi_model.py --format both --imgsz 320
```

`models/robot_panel/best_ncnn_model/` ができると、`app.py` が自動で優先します。開発PCで変換した場合は、モデルのディレクトリごとPiにコピーし、Piの仮想環境にも `ncnn` をインストールしてください。ONNXで推論する場合は `onnxruntime` をインストールします。

---

## Raspberry Pi のカメラと負荷調整

USB カメラを想定しています。CSI カメラを使う場合は、Pi 側でカメラを認識できていても OpenCV の `VideoCapture` から直接使えない場合があります。

まず `AI 320` / `1/2` を試してください。FPSが足りなければ `256` / `1/3`、`STAB OFF` に調整できます。

### 目安

| 設定 | Pi 4 の目安 |
|---|---|
| AI 256 / 1/3 / STAB OFF | 最も軽い |
| AI 320 / 1/2 / STAB OFF | 推奨バランス |
| AI 480 / 1/1 / STAB ON | 高負荷 |

実際のFPSはカメラ、モデル、冷却、電源に依存します。上部バーの `FPS` と `AI xxms` を見ながら調整してください。

---

## 設定ファイル

`monitor_settings.json` に以下を保存します（プロジェクト直下、`.gitignore` 済み）。

- 信頼度 / 最大縦横比
- AI解像度 / 推論頻度
- ガイド表示 / 手ブレ補正
- クラスフィルタ
- パネル実寸 / 既知距離 / 焦点距離
- カメラ番号

設定変更は0.8秒後に自動保存され、終了時にも保存されます。初期化したい場合はファイルを削除してください。

---

## トラブルシューティング

### カメラが映らない

- `SETTINGS` → `RECONNECT` を押す。
- `CAMERA` の番号を `0`〜`3` で試す。
- USBカメラの場合はデータ対応ケーブル・USBポートを確認。
- CSIカメラは「Raspberry Pi のカメラと負荷調整」を参照。

### モデルエラーになる

- `SETTINGS` → `SYSTEM` にエラー内容が出ます。カメラ画面自体は動きます。
- `models/robot_panel/best.pt` の存在を確認。
- 固定入力サイズの ONNX モデルを使う場合は、アプリの `AI` 設定を変換時の `imgsz` に合わせてください。

### コントローラーが検出されない

充電専用ではないUSB-Cデータケーブルで直接接続し、抜き差ししてから起動してください。

```bash
.venv/bin/python controller_diagnostics.py
```

`No controller detected` のままなら、macOS/Pi側がUSBゲームパッドとして認識していません。別のケーブル・ポートを試してください。

### FPSが低い

1. `AI` を `256` または `320` に下げる。
2. `SETTINGS` → `AI RATE` を `1/2` または `1/3` に。
3. `STAB` をOFF。
4. カメラ解像度を下げる（Piプロファイルは640×480）。
5. 電源・冷却を確認（Pi 4は熱でクロックが落ちます）。

---

## 旧版との違い

| 旧版 | 新版 |
|---|---|
| 1440×900固定 | 画面サイズに追従（Piは全画面） |
| 右側に常時パネル | 設定は右オーバーレイ、`STOP` は常時表示 |
| クラス別ボタン | 1クラスモデルでは非表示、複数クラス時はコンボ |
| `LONG RANGE` ボタン | `AI` 解像度ボタン（256〜960） |
| 毎フレーム960px推論 | Piは320px・2フレームに1回 |
| UIスレッドでカメラ読込 | カメラ専用スレッド |
| 手ブレ補正は常時ON | desktop ON / Pi OFF（切替可） |
| 設定は起動ごとに初期化 | `monitor_settings.json` に保存 |
| 選択IDは毎フレーム先頭基準 | トラックに固定して安定化 |
| ガイドは2本の線 | ガイド枠＋コーナー＋照準＋ガイド内フィルタ |

---

## ファイル構成

```text
app.py                     # メインアプリ
launch-pi.sh               # Pi OS Liteのローカルコンソールから全画面起動
setup-pi.sh                # Pi OS Liteの初回セットアップ
controller_diagnostics.py  # コントローラー確認用
export_pi_model.py         # NCNN / ONNX 変換
merge_damage_panel_coco.py # 学習データ統合ユーティリティ
models/robot_panel/        # 学習済みモデル
requirements.txt           # Mac / 開発PC向け
requirements-pi.txt        # Pi向けPython依存パッケージ
monitor_settings.json      # 自動生成（設定）
```
