# wips sender — バスデータ管理PC 導入・運用手順

microSD の `/wips` を NAS（ラズパイ）へ SSH で送るデスクトップアプリ。
1回の送信で次の2つを作る（`yyyymm` は送信した年月、バス→HDD は対応表で自動決定）。

| 種類 | NAS 上のパス |
|---|---|
| 生データ | `/mnt/raw/hddN/Bus_X/Bus_X_yyyymm/` |
| 圧縮アーカイブ | `/mnt/archive/hddN-arch/Bus_X/Bus_X_yyyymm.tar.gz` |

## 1. インストール（初回のみ）

対象: Ubuntu Desktop 22.04 / 24.04。インターネット接続と sudo 権限が必要。

```bash
# 1) ソースを取得（置き場所は任意。パスに空白を含めないこと）
git clone https://github.com/highcle/blitcp.git ~/apps/blitcp
cd ~/apps/blitcp

# 2) インストール（必要なパッケージ・Python環境・アプリ一覧への登録まで自動）
./install_wips.sh            # デスクトップにもアイコンを置くなら --desktop
```

`install_wips.sh` が行うこと:
- 既存の `python3` / `ssh` をそのまま使う。足りない場合だけ `apt` で
  `python3.X-venv`（venv が作れないとき）・`pigz`・`libxcb-cursor0` を導入
- `apt-get update` が一部のリポジトリで失敗（404 など）しても止まらず、警告して続行
- 失敗したときは原因の行・コマンドを表示し、Enter を押すまで画面を閉じない。
  出力はすべて `install_wips.log` に残る
- `.venv` を作り `requirements-wips.txt`（PySide6 / paramiko / keyring / xxhash）を導入
- `~/.local/share/applications/wips-sender.desktop` を、このフォルダのパスで生成

## 2. NAS との初回接続（初回のみ）

ホスト鍵を登録する（アプリは未登録のホストには接続しない＝なりすまし対策）。

```bash
ssh senmobi@192.168.33.126
# 「Are you sure you want to continue connecting (yes/no)?」→ yes
# パスワードを入力してログインできたら exit
```

NAS 側では、送信するバスのフォルダ（例 `/mnt/raw/hdd1/Bus_A` と
`/mnt/archive/hdd1-arch/Bus_A`）が事前に存在している必要がある。

## 3. 初期設定（初回のみ）

1. アクティビティで「wips」と検索して起動（Dock に固定するなら右クリック →「お気に入りに追加」）
2. **接続設定** タブ: パスワードを入力 →「設定を保存」
   - ホスト `192.168.33.126` / ユーザー `senmobi` / ルート `/mnt/raw`・`/mnt/archive` は初期値で入っている
   - パスワードは GNOME キーリングに暗号化保存される（設定ファイルには書かれない）
3. **送信** タブに NAS の容量が表示されれば接続OK

## 4. 毎回の操作

1. microSD を挿す →「再スキャン」で `/media/<ユーザー>/<ボリューム>/wips` が選ばれる
2. バスを選ぶ → 送信先が自動表示される
3. 「送信開始」→ 確認ダイアログで「Yes」
4. 「事前チェック → 圧縮 → 生データ転送 → アーカイブ転送 → 確定」で完了

- 同じバスの同じ月をもう一度送ろうとするとエラーで止まる（上書きしない）
- 途中でキャンセル・エラー・ウィンドウを閉じた場合、NAS 上の不完全データは削除される。
  PC の電源断などで削除できなかった分は、次にそのバスへ送信したときに自動削除される

## 5. 更新

```bash
cd ~/apps/blitcp
git pull
./install_wips.sh            # 依存パッケージの更新とアプリ登録の更新
```

## 6. 困ったとき

| 症状 | 対処 |
|---|---|
| 「ホスト鍵が未登録です」 | 手順2の `ssh` を一度実行する |
| 「SSH認証に失敗しました」 | 接続設定のユーザー名・パスワードを確認して「設定を保存」 |
| 「送信先フォルダが存在しません」 | NAS に `Bus_X` フォルダを作る／ルートパスを確認 |
| 起動のたびにキーリングのパスワードを聞かれる | 自動ログインを使っている場合に起きる。自動ログインを切るか、キーリングのパスワードを空にする（「パスワードとキー」アプリ） |
| アプリ一覧に出ない | 一度ログアウト→ログイン。それでも出なければ `./install_wips.sh` を再実行 |
| 画面が出ない／原因を見たい | 端末で `.venv/bin/python wips_gui.py` を実行してエラーを確認 |

- 設定ファイル: `~/.config/blitcp/wips_sender.json`（初期値から変えた項目だけ保存）
- 一時ファイル: `/tmp/wips_sender/`（送信後に自動削除）
- アンインストール: `./install_wips.sh --uninstall` の後、フォルダを削除
