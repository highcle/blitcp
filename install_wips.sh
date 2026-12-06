#!/usr/bin/env bash
# wips sender のインストール (Ubuntu Desktop 22.04 / 24.04)
#
#   ./install_wips.sh             アプリ一覧に登録
#   ./install_wips.sh --desktop   デスクトップにもアイコンを置く
#   ./install_wips.sh --uninstall 登録を解除 (このフォルダと設定は残す)
#
# 何度実行しても安全。リポジトリを移動したら再実行すればパスが更新される。
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ENTRY="$APPS/wips-sender.desktop"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -f "$ENTRY" "$DESKTOP_DIR/wips-sender.desktop"
    update-desktop-database "$APPS" 2>/dev/null || true
    echo "登録を解除しました。設定: ~/.config/blitcp/wips_sender.json (残しています)"
    exit 0
fi

case "$APP_DIR" in
    *[[:space:]]*) echo "エラー: インストール先のパスに空白を含めないでください: $APP_DIR" >&2; exit 1 ;;
esac

echo "== 1/4 システムパッケージ"
need=()
for p in python3-venv python3-pip pigz openssh-client libxcb-cursor0 gnome-keyring; do
    dpkg -s "$p" >/dev/null 2>&1 || need+=("$p")
done
if ((${#need[@]})); then
    echo "インストールします: ${need[*]}"
    sudo apt-get update
    sudo apt-get install -y "${need[@]}"
else
    echo "すべて導入済み"
fi

echo "== 2/4 Python 仮想環境 (.venv)"
[[ -x "$APP_DIR/.venv/bin/python" ]] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements-wips.txt"

echo "== 3/4 動作チェック"
"$APP_DIR/.venv/bin/python" - <<'PY'
import PySide6, paramiko, keyring, xxhash
from keyring.backends import fail
ok = not isinstance(keyring.get_keyring(), fail.Keyring)
print("PySide6", PySide6.__version__, "/ paramiko", paramiko.__version__)
print("キーリング:", "利用可" if ok else "利用不可 (パスワードは保存されません)")
PY
"$APP_DIR/.venv/bin/python" "$APP_DIR/wips_pipeline.py" scan >/dev/null

echo "== 4/4 アプリ一覧に登録"
mkdir -p "$APPS"
sed "s|@APP_DIR@|$APP_DIR|g" "$APP_DIR/wips-sender.desktop.in" > "$ENTRY"
chmod 644 "$ENTRY"
command -v desktop-file-validate >/dev/null && desktop-file-validate "$ENTRY"
update-desktop-database "$APPS" 2>/dev/null || true
echo "登録しました: $ENTRY"

if [[ "${1:-}" == "--desktop" ]]; then
    install -m 755 "$ENTRY" "$DESKTOP_DIR/wips-sender.desktop"
    gio set "$DESKTOP_DIR/wips-sender.desktop" metadata::trusted true 2>/dev/null || true
    echo "デスクトップにも置きました (初回は右クリック →「起動を許可する」)"
fi

echo
echo "完了。アクティビティで「wips」と検索して起動してください。"
