# Robot Control Monitor

ロボコン用のダメージパネル検出・操作画面です。同梱の `models/robot_panel/best.pt`（YOLO）で相手パネルを検出し、中央のガイド枠内のパネルに **ID・信頼度・推定距離** を重ねて表示します。

ラズパイ（Pi 4 / Pi 5 + 7インチ画面）への移植を見据えて、**カメラ取得・YOLO推論・UI描画を別スレッドに分離**し、画面サイズに追従するコンパクトUIへ変更しました。見た目は旧版と少し変わりますが、操作系はそのまま使えます。

---

## 主な最適化ポイント

- **UIスレッドの負荷を削減**  
  カメラ読込とYOLO推論をバックグラウンド化。UIは「最新フレームの表示・枠描画・ボタン処理」だけを担当します。
- **Piの発熱対策（電力モード＋温度制御）**  
  推論回数・描画fps・CPUスレッド数を `PERF` / `BAL` / `ECO` でまとめて制限します。Piの既定は `BAL` です。75℃を超えると自動で1段階ずつ省電力側に下げ、68℃まで冷えると戻します。詳しくは「[発熱対策と電力モード](#発熱対策と電力モード)」。
- **PyTorchを使わない軽量推論**  
  同梱の `best_ncnn_model/` を `detector.py` が `ncnn` だけで動かします。Pi 4 では1回の推論のCPU消費が約1/3になります。
- **Pi向けプリセット**  
  `--profile pi` で `640×480 / AI 320px / 電力モード BAL / 全画面 / 手ブレ補正OFF`。
- **画面サイズに追従するUI**  
  1440×900固定をやめ、上部ステータスバー＋下部操作バー＋右側設定オーバーレイに再構成。800×480でも操作できます。
- **表示パイプラインの軽量化**  
  OpenCVで画面サイズへ直接リサイズしてからTkへ渡します。旧版の巨大なPIL画像リサイズを廃止。
- **手ブレ補正の軽量化**  
  カメラスレッドで幅320px以下の画像から動きを推定し、補正と拡大を1回で処理します。Piでは初期OFFです。`STAB` を有効にすると各辺の約2.5%が補正用の余白になります。距離校正時と同じ設定で使用してください。
- **暗い映像の自動補正**
  設定の `Auto shadow lift`（初期ON）でプレビューの暗部を徐々に明るくします。AI入力には適用しません。暗所でノイズが目立つ場合はOFFにできます。
- **推論の待ち時間と負荷を削減**
  `PERF` では推論中も次の入力を最新の1枚に更新します。同梱NCNNモデルでは、推論に不要な余白を削減し、候補が出た縮尺だけ検出枠を計算します。別の構造のモデルでは通常の一括推論を使います。スレッド数変更時は初回のみ追加のモデルを読み込み、以降はメモリに保持します。
- **モデル読込の非同期化**  
  起動直後にカメラ画面が出ます。モデル読込中・失敗時もUIは落ちません。
- **NCNN / ONNX の自動選択**  
  `best_ncnn_model/`（同梱）→ `best.onnx` → `best.pt` の順で自動使用。`ncnn` がない環境では `best.pt` に戻ります。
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

起動スクリプトが専用の Xorg セッションを立ち上げ、モニターを枠なしの全画面で表示します。デスクトップ環境は不要です。セッション中は画面のブランクと省電力による消灯を無効にします。**Ctrl+Q** または **SETTINGS → QUIT** で終了すると、元のテキストコンソールに戻ります。

同梱の NCNN 版モデル（`models/robot_panel/best_ncnn_model/`）を `ncnn` で動かします。`setup-pi.sh` と接続ランチャーの準備処理が `ncnn` もインストールします。

### Raspberry Pi の電源投入時に HDMI へ全画面表示

`admin` ユーザーで `/home/admin/Robot_Control_Monitor` に配置し、初回セットアップを済ませてから、SSH で以下を実行します。既存の仮想画面は停止します。tty1 はモニター専用になります。

```bash
cd /home/admin/Robot_Control_Monitor
sudo apt-get install -y tigervnc-scraping-server
sudo install -m 644 robot-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
./launch-pi-remote.sh --stop
# カメラ単独表示を導入済みの場合のみ停止
if systemctl cat camera-hdmi.service >/dev/null 2>&1; then
    sudo systemctl disable --now camera-hdmi.service
fi
sudo systemctl disable --now getty@tty1.service
sudo systemctl enable --now robot-monitor.service
./launch-pi-remote.sh --status
```

HDMI 表示中は SSH 経由の VNC でも同じ画面を操作できます。VNC の TCP ポートは開きません。ビューアを閉じてもカメラは動作し、アプリを終了すると約5秒後に再起動します。以下の仮想画面用メニューの停止・再起動操作は HDMI 表示には使えません。

起動時に接続された最初の HDMI ディスプレイの縦横比に合う解像度を選択します。画面の物理サイズが取得できない場合などは推奨解像度を使います。16:9の大画面では、1280×720（50Hz以上）が使える場合に描画負荷を抑えるため720pを選びます。起動環境に `ROBOT_MONITOR_NATIVE_HDMI=1` を指定すると、この制限を解除できます。この専用画面では他の映像出力を無効にします。ディスプレイを後から接続した場合はサービスを再起動してください。画面の端が切れる場合はディスプレイ側のオーバースキャン設定も確認してください。

- 再起動するには `sudo systemctl restart robot-monitor.service` を実行します。
- 自動起動を解除するには `sudo systemctl disable --now robot-monitor.service` を実行し、`sudo systemctl enable --now getty@tty1.service` でコンソールに戻します。以前のカメラ単独表示へ戻す場合は tty1 のコンソールの代わりに `sudo systemctl enable --now camera-hdmi.service` を実行します。

### 操作PCからPiを更新

Linux / Mac のプロジェクトフォルダで実行します。保存済みのローカルファイルが対象で、コミットは不要です。

```bash
./update-pi.sh                 # 差分転送、テスト、反映
./update-pi.sh --dry-run       # 差分一覧だけを表示
./update-pi.sh --check         # Piの一時領域でテスト。本体の更新・再起動なし
./update-pi.sh admin@192.168.1.50  # 今回だけ接続先を変更
```

`connect-pi-remote.sh` の接続先・ポート・鍵を共用します。未設定時は `admin@extimsah.local` の22番ポートです。Piにセットアップ済みの `~/Robot_Control_Monitor` と `.venv` を使います。

アプリ・モデル・起動スクリプトなどの差分をSHA-256で照合し、テスト成功後に更新します。更新前のファイルはPiの `~/Archive/monitor-日時.識別子/` に保存します。設定、仮想環境、オフライン資材には触れません。OSやPythonパッケージのインストールは行いません。

稼働中のHDMI版で本体やモデルが変わった場合は、画面を閉じてサービスの自動再起動を待ちます。VNCは一時的に切断されます。画面とVNCソケットの復帰を確認できなければファイルを復元します。差分がないときは再起動しません。HDMIサービスが停止中の場合は次回起動時に反映されます。

### オフラインでセットアップ

Pi 向けの `.deb` を `offline/debs/` に、対応する Python の wheel を `offline/wheels/` に置いた状態で `./setup-offline.sh` を実行します。手元のファイルを直接インストールするので、セットアップは SSH からでも実行できます。

### SSHから仮想画面に接続

操作PCのプロジェクトフォルダで接続ランチャーを実行すると、メニューが開きます。

```bash
./connect-pi-remote.sh          # Linux / Mac
```

```powershell
.\connect-pi-remote.ps1         # Windows PowerShell
```

初回だけ、接続先の `user@hostname`（例: `admin@extimsah.local`）、SSHポート、Piのパスワードを聞きます。パスワードでログインしたときに、このPC専用のSSH鍵をPiの `~/.ssh/authorized_keys` に登録します。次回からはパスワードなしで自動接続します。パスワード自体は保存しません。Linux で Avahi が使える場合は、同じネットワークでSSHを広告している機器を番号で選べます。

```text
  Robot Control Monitor  リモート操作
  ────────────────────────────────────────────────
  接続先    admin@extimsah.local
  ログイン  ✓ 自動（SSH鍵）
  Piの画面  ● 稼働中  PID 46452
  画面転送  127.0.0.1:5901 (このメニューを開いている間)
  ────────────────────────────────────────────────
   ▸ 1  画面を開く（VNCビューア）
     2  Pi側を再起動
     3  Pi側を停止
     4  状態を更新
     5  Piのログを見る
     6  Piでのダウンロード: 許可 → 禁止にする
     7  接続先を変更
     q  終了
```

**↑↓** で選んで **Enter**、または数字キーで直接実行します。**q** でメニューを閉じます。

- **起動して画面を開く**: 必要なファイルをPiに転送し、依存を確認して、仮想画面をバックグラウンドで起動します。その後、SSH転送を張ってVNCビューアを開きます。初回はPi側で `sudo` のパスワードを聞かれる場合があります。
- **Piでのダウンロード**: 禁止にすると、Pi側では `offline/debs/` と `offline/wheels/` だけを使って準備します。
- Linux では Remmina または TigerVNC Viewer、Mac では TigerVNC Viewer（なければ標準の画面共有）を、映像向けの Tight + JPEG 設定で開きます。Windows では TigerVNC / RealVNC / TightVNC のビューアを探して開きます。見つからない場合は、アドレスをクリップボードにコピーします。VNCビューアに `127.0.0.1::5901` を入力して接続してください。

設定はLinux / Macでは `~/.config/robot-control-monitor/`、Windowsでは `%APPDATA%\robot-control-monitor\` に保存します。接続先はメニューの **接続先を変更** から変更できます。

#### 映像がカクつく・遅れる場合（VNCの画質設定）

VNCビューアの転送方式によって、カメラ映像の滑らかさが大きく変わります。Pi 4 から Wi-Fi 経由で実測した値です。

| 転送方式 | ビューアに届くfps | 遅延（中央値） |
| --- | --- | --- |
| Hextile（Remmina の既定「Best」） | 4.2fps | 233ms |
| Tight + JPEG（品質7） | 19.9fps（アプリの描画上限） | 51ms |

Hextile は映像を1フレーム約0.75MBのほぼ無圧縮で送るため、Wi-Fi が詰まります。接続ランチャーは、ビューアに Tight + JPEG を指定して開きます。Remmina は品質「Good」のプロファイルを生成し、TigerVNC Viewer は `-PreferredEncoding=Tight -QualityLevel=7` を付けて開きます。Windows の TightVNC Viewer にも同様の指定をします。ビューアを自分で開く場合は、Remmina なら品質を「Good」か「Medium」に、TigerVNC なら自動選択を切って Tight と JPEG を選んでください。Mac の標準の画面共有は転送方式を選べないため、TigerVNC Viewer を推奨します。インストールされていれば、ランチャーが自動で使います。

#### 切断と停止

メニューを閉じても止まるのはSSH転送だけです。**Piの仮想画面とモニターはバックグラウンドで動き続けます。** 次にランチャーを開くと、動いている画面にそのまま接続できます。Pi側を止めるには、メニューの **Pi側を停止** を選びます。

Pi に直接ログインしている場合は、Pi側でも同じようなメニューを使えます。

```bash
cd ~/Robot_Control_Monitor
./launch-pi-remote.sh           # 起動・再起動・停止・ログ表示のメニュー
```

Pi本体の画面（tty1 など）から開いた場合は、メニューに **この画面（HDMI）に全画面表示** も表示されます。

メニューを使わない場合は、次のコマンドでも操作できます。

| 操作 | Linux / Mac | Windows PowerShell | Pi の端末 |
| --- | --- | --- | --- |
| 起動・接続 | `./connect-pi-remote.sh --connect` | `.\connect-pi-remote.ps1 -Connect` | `./launch-pi-remote.sh --start` |
| 状態確認 | `./connect-pi-remote.sh --status` | `.\connect-pi-remote.ps1 -Status` | `./launch-pi-remote.sh --status` |
| ログ | `./connect-pi-remote.sh --logs` | `.\connect-pi-remote.ps1 -Logs` | `./launch-pi-remote.sh --logs` |
| 停止 | `./connect-pi-remote.sh --stop` | `.\connect-pi-remote.ps1 -Stop` | `./launch-pi-remote.sh --stop` |
| 接続先の再設定 | `./connect-pi-remote.sh --configure` | `.\connect-pi-remote.ps1 -Configure` | |

`--connect` / `-Connect` は **Ctrl+C** を押すまで転送を続けます。そのほか、`--offline`（`-Offline`）で Pi でのダウンロードを禁止し、`--no-viewer`（`-NoViewer`）でビューアを自動で開かないようにできます。Pi のVNC画面からは **SETTINGS → QUIT** または **Ctrl+Q** でも停止できます。

Windows では OpenSSH Client が必要です。`ssh` が見つからない場合は Windows のオプション機能から追加してください。[MicrosoftのOpenSSHセットアップ手順](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse)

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
| `● LIVE` / `● LINK` / `● OFFLINE` / `● STANDBY` | カメラ接続状態。`STANDBY` は見ている人がいないため停止中 |
| `FPS` | 画面描画FPS |
| `AI 38ms` | YOLO推論時間（`AI LOAD` / `AI ERR` も表示） |
| `TGT 2` | 現在のターゲット数 |
| `SEL 01` | 選択中ID |
| `DIST 1.23m` | 選択中パネルまでの推定距離 |
| `PAD ●` | コントローラー接続 |
| `PWR BAL` | 電力モード。クリックまたは `P` で切替。温度で下げたときは `▼HOT` を赤で表示 |
| `48°C` | PiのCPU温度（取得できる場合）。75℃以上で黄、80℃以上で赤 |

### 下部操作バー

| ボタン | 動作 |
|---|---|
| `DETECT` | YOLO検出ON/OFF |
| `STAB` | 電子手ブレ補正ON/OFF |
| `GUIDE` | 中央ガイド枠の表示＋ガイド内フィルタON/OFF |
| `AI 320` | 推論解像度を `256 → 320 → 480 → 640 → 960` で切替（同梱のNCNN版でも変更可能） |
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
- `POWER` : `PERF` / `BAL` / `ECO`。下に推論回数・描画fps・スレッド数を表示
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
| `P` | 電力モードを切替 |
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
- **照準** : 中央のクロスヘアにパネルが重なると、ガイド枠とそのパネルの枠が赤くなります。
- **照準ライン** : クロスヘアから選択中のパネル枠まで細い線を毎フレーム描画。照準が枠内にあるときは表示しません。
- **ピッチラダー** : クロスヘアを0°として上下±5/10/15/20°の目盛りを表示。目標の仰角マーカー（▲）が、射出機構を上下どちらへ向けるべきかを示します。角度は距離校正で求めた焦点距離を使い、未校正時は水平画角62°として計算します。
- **方位テープ** : 画面上部に左右±45°の方位テープ。中央の▽が現在の正面、オレンジの▲が目標の方位です。下に `AZ L12.4 EL +3.2` のように数値を表示します。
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

320px の NCNN 版（fp32）は同梱済みです。`best.pt` と同じ入力に対する出力の差は最大0.002pxで、検出結果は一致しました。`best.pt` を差し替えたときは再変換が必要です。変換には `pnnx` が必要です（`.venv/bin/python -m pip install pnnx`）。

同梱モデルでは `SETTINGS → AI RESOLUTION`、下部の `AI` ボタン、または `F` キーで推論の長辺を変更できます。モデルの再読み込みは不要です。設定欄の `INPUT` は推論が完了した画像の実寸と処理時間です。640×480のカメラでは320を選ぶと320×256、960を選ぶと960×736になります。縦横比を維持し、短辺は32の倍数になるように余白を追加します。

Pi 4ではまず320を使い、動きへの追従と見え方を確認しながら変更してください。960では320より計算量が大きくなります。カメラの取り込み解像度は変わりません。解像度を切り替えると以前の検出枠と待機中の画像は破棄されます。

独自に変換した別構造のNCNNモデルは、変換時の入力サイズで動作します。別のサイズで使う場合は `--imgsz` を変えて変換し直してください。256px にすると推論のCPU消費は約2/3になります。ただし、`best.pt` は512pxで学習しているため、小さくすると遠くのパネルを見逃しやすくなります。検出を確認してから切り替えてください。fp16（`half=True`）にすると枠が数px動き、Pi 4 では速くならないため、fp32 を使います。

接続ランチャーは、Piの `app.py` やモデルが手元と違えば自動で送ります。ONNXで推論する場合は `onnxruntime` をインストールします。

---

## Raspberry Pi のカメラと負荷調整

Pi版の `SETTINGS → CAMERA` で、USBカメラの取り込み解像度と形式を変更できます。変更するとカメラだけ再接続し、選択を保存します。下の行には実際の解像度、形式、カメラの設定fps、フレーム取得後の変換時間（移動平均）を表示します。画面上部のFPSは実際の描画回数です。

- **640×480 YUYV（初期値）** はJPEGの展開を省きます。USB帯域を多く使うため、機器が非対応の場合や30fpsを設定できない場合はMJPGに戻します。
- **320×240** は入力画素数が4分の1になります。遠くの細部が見えにくくなるので、必要に応じて640×480に戻してください。AIモデルの入力サイズは変わりません。
- **MJPG** はUSBハブや複数カメラで帯域が不足する場合に使います。

距離表示は校正した解像度でのみ有効です。解像度を変更した場合は元に戻すか、変更後の設定で再校正してください。

USB カメラを想定しています。CSI カメラを使う場合は、Pi 側でカメラを認識できていても OpenCV の `VideoCapture` から直接使えない場合があります。

### 発熱対策と電力モード

Piの発熱は、ほぼ「1秒あたりの推論回数 × 1回の推論コスト」で決まります。そのため、推論回数・描画fps・CPUスレッド数を電力モードでまとめて制限します。

| モード | AI推論 | 描画 | 推論スレッド | 用途 |
| --- | --- | --- | --- | --- |
| `PERF` | 上限なし | 30fps | 2 | 冷却が十分なとき |
| `BAL` | 5回/秒 | 20fps | 1 | Piの既定 |
| `ECO` | 2回/秒 | 12fps | 1 | 高温時 |

描画1フレームのCPU時間は約20msで、推論1回（約190ms）よりずっと軽い処理です。そのため、映像は滑らかに保ち、推論の回数で負荷を抑えます。

- **温度で自動調整**: 75℃以上が続くと10秒ごとに1段階ずつ `ECO` 側へ下げます。68℃以下に戻ると、20秒ごとに選んだモードへ戻します。80℃以上ではAIを1回/秒に抑えます。上部の `PWR` 表示が赤の `▼HOT` になります。
- **見ている人がいないときは止める**: SSHの仮想画面（`launch-pi-remote.sh`）では、VNCビューアが5秒間1台もつながっていないと、カメラ・AI・描画を止めて `STANDBY` にします。ビューアがつながると自動で再開します。
- **必要な分だけデコード**: カメラは受信を続けますが、JPEGの展開は描画するフレームだけに絞ります。展開したフレームは、5ms以内に描画します。
- **暗くてもfpsを落とさない**: UVCカメラが暗い場所で自動的にfpsを下げる設定（`exposure_dynamic_framerate`）を、起動時に切ります。C270 は暗い室内で15fpsまで落ちていましたが、20fpsになりました。明るい会場では30fpsです。映像は少し暗くなります。
- **AIは最新フレームだけ**: 推論が終わってから次のフレームを渡します。古いフレームを溜めて連続推論することはありません。

#### Pi 4 での実測（USBカメラ 640×480、ファンなし）

| 状態 | モニターのCPU使用量 | 温度 |
| --- | --- | --- |
| 旧版（PyTorch、連続推論） | 2.72コア | 3分半で66.7℃ → 77.4℃（上昇中） |
| 新版 `BAL`（NCNN、描画12fps時）、ビューア接続中 | 0.89コア | 70〜72℃付近。75℃を超えると `ECO` に下がって約70℃へ |
| 新版 `BAL`（描画20fps、現在の設定）、JPEGビューア接続中 | 1.36コア | 67℃ → 69〜70℃ |
| 新版、ビューア未接続（`STANDBY`） | 0.01コア | 65℃ → 58℃（低下中） |

推論1回あたりのCPU時間は、旧版の約637msから約190ms（NCNN、1スレッド、320px）になりました。VNCサーバーのCPU使用量は、JPEGで受け取るビューアなら約0.25コア、無圧縮系なら約0.45コアです。温度は室温と冷却によって変わります。ヒートシンクやファンを付けると、`PERF` でも温度で下がりにくくなります。

## 設定ファイル

`monitor_settings.json` に以下を保存します（プロジェクト直下、`.gitignore` 済み）。

- 信頼度 / 最大縦横比
- AI解像度 / 電力モード
- ガイド表示 / 手ブレ補正 / 暗部の自動補正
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

1. `PWR` 表示が `▼HOT` なら、温度で自動的に下げています。冷却を見直してください。
2. 冷却に余裕があれば `P` で `PERF` に切り替える。
3. `STAB` をOFF。
4. `SETTINGS → CAMERA` で320×240を試してください。
5. 電源・冷却を確認（Pi 4は熱でクロックが落ちます）。

---

## 旧版との違い

| 旧版 | 新版 |
|---|---|
| 1440×900固定 | 画面サイズに追従（Piは全画面） |
| 右側に常時パネル | 設定は右オーバーレイ、`STOP` は常時表示 |
| クラス別ボタン | 1クラスモデルでは非表示、複数クラス時はコンボ |
| `LONG RANGE` ボタン | `AI` 解像度ボタン（256〜960） |
| 毎フレーム960px推論 | PiはNCNN 320px・電力モードで回数を制限 |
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
launch-pi-remote.sh        # Pi側の仮想画面の起動・停止（メニュー付き）
update-pi.sh               # 操作PCからSSHで差分更新・テスト・HDMI版の再起動
connect-pi-remote.sh       # 操作PCからPiを準備し、仮想画面に接続
connect-pi-remote.ps1      # Windows PowerShell用の接続ランチャー
prepare-pi-remote.sh       # Pi側の仮想画面の依存を確認・導入
tui.sh                     # 接続ランチャーとPi側メニュー共通の端末UI
setup-pi.sh                # Pi OS Liteの初回セットアップ
setup-offline.sh           # .deb と wheel を使ったオフラインセットアップ
controller_diagnostics.py  # コントローラー確認用
export_pi_model.py         # NCNN / ONNX 変換
detector.py                # PyTorchなしでNCNNモデルを動かす軽量検出器
merge_damage_panel_coco.py # 学習データ統合ユーティリティ
models/robot_panel/        # 学習済みモデル
requirements.txt           # Mac / 開発PC向け
requirements-pi.txt        # Pi向けPython依存パッケージ
monitor_settings.json      # 自動生成（設定）
```
