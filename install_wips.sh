#!/usr/bin/env bash
# wips sender のインストール (Ubuntu Desktop 24.04)
#
#   ./install_wips.sh             アプリ一覧に登録
#   ./install_wips.sh --desktop   デスクトップにもアイコンを置く
#   ./install_wips.sh --uninstall 登録を解除 (このフォルダと設定は残す)
#
# 既に入っている python3 / ssh はそのまま使い、足りないものだけ apt で入れる。
# 何度実行しても安全。出力はすべて install_wips.log にも残る。

# `source install_wips.sh` だと exit で端末ごと閉じるので、実行し直してもらう。
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    echo "source ではなく、端末で  ./install_wips.sh  として実行してください。"
    return 1
fi

set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG="$APP_DIR/install_wips.log"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ENTRY="$APPS/wips-sender.desktop"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"

# 画面に出しつつログにも残す
exec > >(tee "$LOG") 2>&1

# 端末から実行されていれば、閉じる前に Enter を待つ (ダブルクリック起動対策)
pause() {
    if [[ -t 0 ]]; then
        read -rp "Enter キーを押すと終了します… " _ || true
    fi
}

on_error() {
    local rc=$? line=$1 cmd=$2
    trap - ERR
    echo
    echo "────────────────────────────────────────"
    echo "✘ インストールが失敗しました (exit $rc)"
    echo "  場所: install_wips.sh の $line 行目"
    echo "  コマンド: $cmd"
    echo "  ログ: $LOG"
    echo "────────────────────────────────────────"
    pause
    exit "$rc"
}
trap 'on_error $LINENO "$BASH_COMMAND"' ERR

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -f "$ENTRY" "$DESKTOP_DIR/wips-sender.desktop"
    update-desktop-database "$APPS" 2>/dev/null || true
    echo "登録を解除しました。設定: ~/.config/blitcp/wips_sender.json (残しています)"
    pause
    exit 0
fi

case "$APP_DIR" in
    *[[:space:]]*)
        echo "エラー: インストール先のパスに空白を含めないでください: $APP_DIR"
        false ;;
esac

echo "== 1/4 必要なコマンド・ライブラリの確認"
if ! command -v python3 >/dev/null; then
    echo "エラー: python3 が見つかりません"
    false
fi
PYVER="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
echo "python3 $PYVER: $(command -v python3)"

need=()
# venv を作れるか (Ubuntu では python3.X-venv が別パッケージ)
if python3 -c 'import venv, ensurepip' 2>/dev/null; then
    echo "venv:   OK"
else
    echo "venv:   なし → python${PYVER}-venv を入れます"
    need+=("python${PYVER}-venv")
fi
if command -v pigz >/dev/null; then
    echo "pigz:   OK"
else
    echo "pigz:   なし → 入れます"
    need+=(pigz)
fi
# Qt (PySide6) の画面表示に必要
if compgen -G '/usr/lib/*/libxcb-cursor.so.0*' >/dev/null \
   || compgen -G '/lib/*/libxcb-cursor.so.0*' >/dev/null; then
    echo "libxcb-cursor0: OK"
else
    echo "libxcb-cursor0: なし → 入れます"
    need+=(libxcb-cursor0)
fi
if command -v ssh >/dev/null; then
    echo "ssh:    OK (ホスト鍵の登録に使用)"
else
    echo "ssh:    なし (アプリ自体は動きます。ホスト鍵の登録には openssh-client が必要)"
fi

if ((${#need[@]})); then
    echo
    echo "apt で入れます: ${need[*]}"
    # update の失敗 (どこかのリポジトリの 404 など) では止めず、警告して続行する
    if ! sudo apt-get update; then
        echo
        echo "⚠ apt-get update で失敗したリポジトリがあります (上の Err / E: 行を参照)。"
        echo "  このまま手元のパッケージ一覧でインストールを試みます。"
        echo
    fi
    if ! sudo apt-get install -y "${need[@]}"; then
        echo
        echo "apt-get install に失敗しました。考えられる原因:"
        echo "  - 404 Not Found: パッケージ一覧が古い、またはミラー/PPA の設定が古い"
        echo "    → 上の 'Err:' 行の URL を確認し、/etc/apt/sources.list.d/ の該当設定を見直す"
        echo "  - プロキシ/ネットワーク: ブラウザで http://archive.ubuntu.com が開けるか確認"
        false
    fi
else
    echo "追加で入れるものはありません"
fi

echo
echo "== 2/4 Python 仮想環境 (.venv)"
[[ -x "$APP_DIR/.venv/bin/python" ]] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install -q --upgrade pip
"$APP_DIR/.venv/bin/python" -m pip install -q -r "$APP_DIR/requirements-wips.txt"
echo "OK"

echo
echo "== 3/4 動作チェック"
"$APP_DIR/.venv/bin/python" - <<'PY'
import PySide6, paramiko, keyring, xxhash
from keyring.backends import fail
ok = not isinstance(keyring.get_keyring(), fail.Keyring)
print("PySide6", PySide6.__version__, "/ paramiko", paramiko.__version__)
print("キーリング:", "利用可" if ok else "利用不可 (パスワードは保存されず、起動のたびに入力が必要)")
PY
"$APP_DIR/.venv/bin/python" "$APP_DIR/wips_pipeline.py" scan >/dev/null

echo
echo "== 4/4 アプリ一覧に登録"
mkdir -p "$APPS"
sed "s|@APP_DIR@|$APP_DIR|g" "$APP_DIR/wips-sender.desktop.in" > "$ENTRY"
chmod 644 "$ENTRY"
if command -v desktop-file-validate >/dev/null; then
    desktop-file-validate "$ENTRY"
fi
update-desktop-database "$APPS" 2>/dev/null || true
echo "登録しました: $ENTRY"

if [[ "${1:-}" == "--desktop" ]]; then
    install -m 755 "$ENTRY" "$DESKTOP_DIR/wips-sender.desktop"
    gio set "$DESKTOP_DIR/wips-sender.desktop" metadata::trusted true 2>/dev/null || true
    echo "デスクトップにも置きました (初回は右クリック →「起動を許可する」)"
fi

echo
echo "✔ 完了。アクティビティで「wips」と検索して起動してください。"
pause
