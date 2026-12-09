#!/usr/bin/env python3
"""wips sender — desktop window for wips_pipeline.py.

    python3 wips_gui.py

送信: microSD の /wips をバスを選んで NAS へ送る。送信先は バス→HDD 対応表
から自動で決まる (raw: hddN/Bus_X/Bus_X_yyyymm, archive: hddN-arch/Bus_X/
Bus_X_yyyymm.tar.gz)。受信: NAS からローカルへ。
接続設定は ~/.config/blitcp/wips_sender.json、パスワードは OS のキーリング。
"""

import datetime
import os
import posixpath
import signal
import sys
import threading
import time

from PySide6.QtCore import QThread, QTimer, Signal, QObject
from PySide6.QtGui import QFont, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QGridLayout, QGroupBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QSpinBox, QStyle, QTabWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

import wips_pipeline as wp

LOG_MAX_LINES = 5000


def fmt_speed(bps):
    if not bps:
        return "—"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024 or unit == "GB/s":
            return f"{bps:.1f} {unit}"
        bps /= 1024
    return "—"


def fmt_tb(n):
    return f"{n / 1e12:.2f} TB" if n >= 1e11 else f"{n / 1e9:.1f} GB"


class _Bridge(QObject, wp.Callbacks):
    """Pipeline callbacks (worker thread) → Qt signals (UI thread)."""
    sig_phase = Signal(str)
    sig_progress = Signal(float, float, str)
    sig_overall = Signal(float)
    sig_log = Signal(str)

    def phase(self, name):
        self.sig_phase.emit(name)

    def progress(self, pct, speed_bps, detail=""):
        self.sig_progress.emit(float(pct), float(speed_bps), detail)

    def overall(self, pct):
        self.sig_overall.emit(float(pct))

    def log(self, line):
        self.sig_log.emit(line)


class Worker(QThread):
    finished_ok = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, fn, bridge=None):
        super().__init__()
        self.fn = fn
        self.bridge = bridge
        self.cancel = threading.Event()

    def run(self):
        try:
            self.finished_ok.emit(self.fn(self.bridge, self.cancel))
        except wp.Cancelled:
            self.cancelled.emit()
        except wp.PipelineError as e:
            self.failed.emit(str(e))
        except Exception as e:                 # surface, never swallow
            self.failed.emit(f"{type(e).__name__}: {e}")


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


class RemoteBrowseDialog(QDialog):
    """Pick a file or folder on the NAS. One SSH connection for the dialog's
    lifetime; every listing runs off the UI thread."""

    def __init__(self, parent, cfg, password, start=""):
        super().__init__(parent)
        self.setWindowTitle("NAS のファイル / フォルダを選択")
        self.resize(760, 520)
        self.cfg, self.password = cfg, password
        self.remote = None
        self.worker = None
        self.cwd = None
        self.selected = None
        self.entries = []

        st = self.style()
        self.icon_dir = st.standardIcon(QStyle.SP_DirIcon)
        self.icon_file = st.standardIcon(QStyle.SP_FileIcon)

        bar = QHBoxLayout()
        self.up_btn = QPushButton(st.standardIcon(QStyle.SP_FileDialogToParent), "")
        self.up_btn.setToolTip("上のフォルダへ")
        self.up_btn.clicked.connect(lambda: self.load(posixpath.dirname(self.cwd or "/")))
        self.path_edit = QLineEdit()
        self.path_edit.returnPressed.connect(lambda: self.load(self.path_edit.text()))
        self.reload_btn = QPushButton(st.standardIcon(QStyle.SP_BrowserReload), "")
        self.reload_btn.setToolTip("再読み込み")
        self.reload_btn.clicked.connect(lambda: self.load(self.cwd or "/"))
        bar.addWidget(self.up_btn)
        bar.addWidget(self.path_edit, 1)
        bar.addWidget(self.reload_btn)

        places = QHBoxLayout()
        places.addWidget(QLabel("移動:"))
        for label, key in (("raw", "raw_root"), ("archive", "archive_root")):
            b = QPushButton(label)
            root = cfg.get(key) or "/"
            b.clicked.connect(lambda _=False, r=root: self.load(r))
            places.addWidget(b)
        self.hidden_chk = QCheckBox("隠しファイルを表示")
        self.hidden_chk.toggled.connect(lambda _: self._populate())
        places.addStretch(1)
        places.addWidget(self.hidden_chk)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["名前", "サイズ", "更新日時"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setSortingEnabled(False)
        h = self.tree.header()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        h.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        h.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.tree.itemDoubleClicked.connect(self._on_double)
        self.tree.itemSelectionChanged.connect(self._update_choice)

        self.status = QLabel("")
        self.choice = QLabel("")
        self.choice.setWordWrap(True)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("選択")
        self.buttons.button(QDialogButtonBox.Cancel).setText("キャンセル")
        self.buttons.accepted.connect(self._accept)
        self.buttons.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addLayout(bar)
        lay.addLayout(places)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.status)
        lay.addWidget(self.choice)
        lay.addWidget(self.buttons)

        QTimer.singleShot(0, lambda: self.load(start or cfg.get("archive_root") or "/"))

    # runs in the worker thread
    def _list(self, path):
        if self.remote is None:
            self.remote = wp.Remote(self.cfg, self.password)
        return path, self.remote.listdir(path)

    def load(self, path):
        if self.worker:
            return
        path = posixpath.normpath(path.strip() or "/")
        if not path.startswith("/"):
            path = "/" + path
        self._busy(True)
        self.status.setText(f"読み込み中… {path}")
        self.worker = Worker(lambda _cb, _c: self._list(path))
        self.worker.finished_ok.connect(self._on_listed)
        self.worker.failed.connect(self._on_list_failed)
        self.worker.finished.connect(self._on_worker_done)
        self.worker.start()

    def _busy(self, on):
        for w in (self.tree, self.up_btn, self.reload_btn, self.path_edit):
            w.setEnabled(not on)
        self.buttons.button(QDialogButtonBox.Ok).setEnabled(not on)

    def _on_listed(self, res):
        self.cwd, self.entries = res
        self.path_edit.setText(self.cwd)
        self._populate()

    def _on_list_failed(self, msg):
        self.status.setText("エラー: " + msg)
        self.path_edit.setText(self.cwd or "")
        if self.remote is None:                       # could not even connect
            QMessageBox.critical(self, "NAS に接続できません", msg)

    def _on_worker_done(self):
        self.worker = None
        self._busy(False)
        self._update_choice()

    def _populate(self):
        self.tree.clear()
        show_hidden = self.hidden_chk.isChecked()
        rows = [e for e in self.entries if show_hidden or not e[0].startswith(".")]
        rows.sort(key=lambda e: (not e[1], e[0].lower()))
        for name, is_dir, size, mtime in rows:
            it = QTreeWidgetItem([
                name, "" if is_dir else fmt_size(size),
                datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")])
            it.setIcon(0, self.icon_dir if is_dir else self.icon_file)
            it.setData(0, 256, (name, is_dir))            # Qt.UserRole
            self.tree.addTopLevelItem(it)
        hidden = len(self.entries) - len(rows)
        self.status.setText(f"{len(rows)} 項目" + (f"（隠し {hidden} 件）" if hidden else ""))
        self._update_choice()

    def _current_target(self):
        """The selected entry's path, or the open folder when nothing is."""
        items = self.tree.selectedItems()
        if items:
            name, _ = items[0].data(0, 256)
            return posixpath.join(self.cwd, name)
        return self.cwd

    def _update_choice(self):
        t = self._current_target()
        self.choice.setText(f"選択: {t}" if t else "")

    def _on_double(self, item, _col):
        name, is_dir = item.data(0, 256)
        path = posixpath.join(self.cwd, name)
        if is_dir:
            self.load(path)
        else:
            self.selected = path
            self.accept()

    def _accept(self):
        t = self._current_target()
        if t:
            self.selected = t
            self.accept()

    def done(self, r):
        if self.worker:
            self.worker.wait(20000)
        if self.remote is not None:
            self.remote.close()
            self.remote = None
        super().done(r)


class WipsWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("wips sender — NAS 圧縮転送")
        self.resize(880, 760)
        self.cfg = wp.load_config()
        self.worker = None
        self.usage_worker = None
        self.t_start = None
        self.closing = False

        tabs = QTabWidget()
        tabs.addTab(self._build_send_tab(), "送信")
        tabs.addTab(self._build_recv_tab(), "受信")
        tabs.addTab(self._build_settings_tab(), "接続設定")

        self.phase_lbl = QLabel("待機中")
        f = self.phase_lbl.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        self.phase_lbl.setFont(f)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setFormat("全体 %p%")
        self.speed_lbl = QLabel("速度: —")
        self.detail_lbl = QLabel("")
        self.elapsed_lbl = QLabel("")
        info = QHBoxLayout()
        info.addWidget(self.speed_lbl)
        info.addSpacing(20)
        info.addWidget(self.detail_lbl, 1)
        info.addWidget(self.elapsed_lbl)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(LOG_MAX_LINES)
        self.log.setFont(QFont("Monospace", 9))

        self.cancel_btn = QPushButton("キャンセル")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)

        prog = QGroupBox("進捗")
        pl = QVBoxLayout(prog)
        top = QHBoxLayout()
        top.addWidget(self.phase_lbl, 1)
        top.addWidget(self.cancel_btn)
        pl.addLayout(top)
        pl.addWidget(self.bar)
        pl.addLayout(info)
        pl.addWidget(QLabel("ログ"))
        pl.addWidget(self.log, 1)

        root = QVBoxLayout(self)
        root.addWidget(tabs)
        root.addWidget(prog, 1)

        self.clock = QTimer(self)
        self.clock.timeout.connect(self._tick)
        self.clock.start(1000)
        self.scan_sources()
        self._update_dest()
        if not wp.keyring_available():
            self._log("注意: OSのキーリングが使えないため、パスワードは保存されません"
                      "（起動のたびに入力が必要です）")
        QTimer.singleShot(0, self.refresh_usage)          # at start-up

    # ── send tab ────────────────────────────────────────────────────────────
    def _build_send_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        form = QFormLayout()

        src_row = QHBoxLayout()
        self.src_combo = QComboBox()
        self.src_combo.setEditable(True)
        self.src_combo.setMinimumWidth(380)
        rescan = QPushButton("再スキャン")
        rescan.clicked.connect(self.scan_sources)
        browse = QPushButton("参照…")
        browse.clicked.connect(self._browse_source)
        src_row.addWidget(self.src_combo, 1)
        src_row.addWidget(rescan)
        src_row.addWidget(browse)
        form.addRow("送信元 (SDカード /wips):", src_row)

        self.bus_combo = QComboBox()
        self.bus_combo.addItem("— バスを選択 —", "")
        for h in wp.HDDS:
            for b in self.cfg["bus_map"].get(h, []):
                self.bus_combo.addItem(f"{b}　(HDD {h})", b)
        i = self.bus_combo.findData(self.cfg.get("last_bus", ""))
        self.bus_combo.setCurrentIndex(max(i, 0))
        self.bus_combo.currentIndexChanged.connect(self._update_dest)
        form.addRow("バス:", self.bus_combo)

        self.raw_dest_view = QLineEdit()
        self.raw_dest_view.setReadOnly(True)
        self.arc_dest_view = QLineEdit()
        self.arc_dest_view.setReadOnly(True)
        form.addRow("生データ送信先:", self.raw_dest_view)
        form.addRow("アーカイブ送信先:", self.arc_dest_view)
        lay.addLayout(form)

        cap = QGroupBox("NAS 容量（使用量 / 総容量）")
        g = QGridLayout(cap)
        g.addWidget(QLabel(""), 0, 0)
        self.cap_cells = {}
        for col, h in enumerate(wp.HDDS, 1):
            g.addWidget(QLabel(f"<b>HDD {h}</b>"), 0, col)
        for row, kind in enumerate(("raw", "archive"), 1):
            g.addWidget(QLabel(f"<b>{kind}</b>"), row, 0)
            for col, h in enumerate(wp.HDDS, 1):
                c = QLabel("—")
                g.addWidget(c, row, col)
                self.cap_cells[(kind, h)] = c
        self.cap_status = QLabel("")
        self.cap_status.setWordWrap(True)
        g.addWidget(self.cap_status, 3, 0, 1, 5)
        lay.addWidget(cap)

        self.send_btn = QPushButton("送信開始")
        self.send_btn.setMinimumHeight(40)
        f = self.send_btn.font()
        f.setBold(True)
        self.send_btn.setFont(f)
        self.send_btn.clicked.connect(self.start_send)
        lay.addWidget(self.send_btn)
        return w

    def _build_recv_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        self.recv_remote = QLineEdit(self.cfg.get("recv_remote", ""))
        self.recv_remote.setPlaceholderText(
            "/mnt/archive/hdd1-arch/Bus_A/Bus_A_202612.tar.gz")
        rb = QPushButton("参照…")
        rb.clicked.connect(self._browse_remote)
        rr = QHBoxLayout()
        rr.addWidget(self.recv_remote, 1)
        rr.addWidget(rb)
        self.recv_local = QLineEdit(self.cfg.get("recv_local", ""))
        b = QPushButton("参照…")
        b.clicked.connect(lambda: self._pick_dir(self.recv_local))
        lr = QHBoxLayout()
        lr.addWidget(self.recv_local, 1)
        lr.addWidget(b)
        self.recv_btn = QPushButton("受信開始")
        self.recv_btn.clicked.connect(self.start_receive)
        form.addRow("リモートパス (NAS):", rr)
        form.addRow("保存先 (ローカル):", lr)
        form.addRow("", self.recv_btn)
        return w

    def _build_settings_tab(self):
        w = QWidget()
        form = QFormLayout(w)
        c = self.cfg
        self.host = QLineEdit(c["host"])
        self.user = QLineEdit(c["user"])
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        self.port.setValue(int(c["port"] or 22))
        self.password = QLineEdit(wp.load_password(c) or "")
        self.password.setEchoMode(QLineEdit.Password)
        self.save_pw = QCheckBox("パスワードを保存する（OSのキーリングに暗号化保存）")
        self.save_pw.setChecked(bool(c.get("save_password", True)))
        self.save_pw.setEnabled(wp.keyring_available())
        self.key = QLineEdit(c["key_path"])
        self.key.setPlaceholderText("（任意）鍵認証を使う場合のみ")
        kb = QPushButton("参照…")
        kb.clicked.connect(self._pick_key)
        kr = QHBoxLayout()
        kr.addWidget(self.key, 1)
        kr.addWidget(kb)
        self.raw_root = QLineEdit(c["raw_root"])
        self.arc_root = QLineEdit(c["archive_root"])
        self.level = QSpinBox()
        self.level.setRange(1, 9)
        self.level.setValue(int(c["pigz_level"]))
        self.threads = QSpinBox()
        self.threads.setRange(0, 256)
        self.threads.setSpecialValueText("自動 (全コア)")
        self.threads.setValue(int(c["pigz_threads"]))
        self.verify = QCheckBox("転送後にハッシュ検証する (推奨)")
        self.verify.setChecked(bool(c["verify"]))
        save = QPushButton("設定を保存")
        save.clicked.connect(self._on_save_clicked)

        form.addRow("NAS ホスト:", self.host)
        form.addRow("ユーザー名:", self.user)
        form.addRow("ポート:", self.port)
        form.addRow("パスワード:", self.password)
        form.addRow("", self.save_pw)
        form.addRow("SSH秘密鍵:", kr)
        form.addRow("rawルート:", self.raw_root)
        form.addRow("archiveルート:", self.arc_root)
        form.addRow("pigz 圧縮レベル:", self.level)
        form.addRow("pigz スレッド数:", self.threads)
        form.addRow("", self.verify)
        note = QLabel("送信先: {rawルート}/hddN/Bus_X/Bus_X_yyyymm と "
                      "{archiveルート}/hddN-arch/Bus_X/Bus_X_yyyymm.tar.gz\n"
                      "※ 初回は端末で一度 ssh ユーザー名@ホスト を実行し、"
                      "ホスト鍵を known_hosts に登録してください。")
        note.setWordWrap(True)
        form.addRow("", note)
        form.addRow("", save)
        for e in (self.raw_root, self.arc_root):
            e.textChanged.connect(self._update_dest)
        return w

    # ── helpers ─────────────────────────────────────────────────────────────
    def _collect_cfg(self):
        c = self.cfg
        c.update(host=self.host.text().strip(), user=self.user.text().strip(),
                 port=self.port.value(), key_path=self.key.text().strip(),
                 raw_root=self.raw_root.text().strip(),
                 archive_root=self.arc_root.text().strip(),
                 pigz_level=self.level.value(),
                 pigz_threads=self.threads.value(),
                 verify=self.verify.isChecked(),
                 save_password=self.save_pw.isChecked(),
                 last_source=self.src_combo.currentText().strip(),
                 last_bus=self.bus_combo.currentData() or "",
                 recv_remote=self.recv_remote.text().strip(),
                 recv_local=self.recv_local.text().strip())
        return c

    def _pw(self):
        return self.password.text() or None

    def _save_cfg(self):
        cfg = self._collect_cfg()
        try:
            wp.save_config(cfg)
        except OSError as e:
            self._log(f"警告: 設定を保存できません: {e}")
        if wp.keyring_available():
            try:
                wp.store_password(cfg, self.password.text()
                                  if self.save_pw.isChecked() else "")
            except Exception as e:
                self._log(f"警告: パスワードを保存できません: {e}")

    def _on_save_clicked(self):
        self._save_cfg()
        self._log("設定を保存しました: " + wp.CONFIG_PATH)
        self.refresh_usage()

    def _update_dest(self):
        if not hasattr(self, "raw_root"):
            return
        bus = self.bus_combo.currentData()
        hdd = None
        if bus:
            try:
                pl = wp.plan_paths(self._collect_cfg(), bus)
                self.raw_dest_view.setText(pl["raw_final"])
                self.arc_dest_view.setText(pl["arch_final"])
                hdd = pl["hdd"]
            except wp.PipelineError as e:
                self.raw_dest_view.setText(f"（{e}）")
                self.arc_dest_view.setText("")
        else:
            self.raw_dest_view.setText("")
            self.arc_dest_view.setText("")
        for (kind, h), cell in self.cap_cells.items():
            f = cell.font()
            f.setBold(h == hdd)
            cell.setFont(f)

    def scan_sources(self):
        cur = self.src_combo.currentText().strip() or self.cfg.get("last_source", "")
        found = wp.find_wips_sources()
        self.src_combo.clear()
        self.src_combo.addItems(found)
        if cur in found:
            self.src_combo.setCurrentText(cur)
        elif not found:
            self.src_combo.setCurrentText("")
        self._log(f"SDカード検出: {len(found)} 件" + (" — " + ", ".join(found) if found
                  else " (SDカードを挿入して再スキャンしてください)"))

    def _browse_source(self):
        d = QFileDialog.getExistingDirectory(self, "送信元フォルダ",
                                             self.src_combo.currentText() or "/media")
        if d:
            self.src_combo.setCurrentText(d)

    def _pick_dir(self, edit):
        d = QFileDialog.getExistingDirectory(self, "フォルダを選択", edit.text())
        if d:
            edit.setText(d)

    def _browse_remote(self):
        cfg = dict(self._collect_cfg())
        if not cfg["host"]:
            QMessageBox.warning(self, "受信", "接続設定で NAS ホストを設定してください。")
            return
        cur = self.recv_remote.text().strip()
        start = posixpath.dirname(cur.rstrip("/")) if cur.startswith("/") else ""
        dlg = RemoteBrowseDialog(self, cfg, self._pw(), start)
        if dlg.exec() == QDialog.Accepted and dlg.selected:
            self.recv_remote.setText(dlg.selected)

    def _pick_key(self):
        f, _ = QFileDialog.getOpenFileName(self, "SSH秘密鍵",
                                           os.path.expanduser("~/.ssh"))
        if f:
            self.key.setText(f)

    def _log(self, line):
        self.log.appendPlainText(f"[{time.strftime('%H:%M:%S')}] {line}")
        self.log.moveCursor(QTextCursor.End)

    def _tick(self):
        if self.worker and self.t_start:
            s = int(time.monotonic() - self.t_start)
            self.elapsed_lbl.setText(f"経過 {s // 3600:d}:{s // 60 % 60:02d}:{s % 60:02d}")

    # ── NAS capacity (start-up, after a send, after saving settings) ────────
    def refresh_usage(self):
        if self.usage_worker:
            return
        cfg = dict(self._collect_cfg())
        if not cfg["host"]:
            self.cap_status.setText("NASホストが未設定です（接続設定タブ）")
            return
        pw = self._pw()
        if not pw and not cfg.get("key_path"):
            self.cap_status.setText("パスワードを入力して「設定を保存」すると容量を表示します")
            return
        self.cap_status.setText("容量を取得中…")
        self.usage_worker = Worker(lambda _cb, _c: wp.storage_usage(cfg, pw))
        self.usage_worker.finished_ok.connect(self._on_usage)
        self.usage_worker.failed.connect(
            lambda m: self.cap_status.setText("容量を取得できません: " + m))
        self.usage_worker.finished.connect(self._on_usage_done)
        self.usage_worker.start()

    def _on_usage(self, u):
        missing = []
        for kind in ("raw", "archive"):
            for (label, path, v), h in zip(u[kind], wp.HDDS):
                cell = self.cap_cells[(kind, h)]
                if v:
                    used, total, _ = v
                    pct = used / total * 100 if total else 0
                    cell.setText(f"{fmt_tb(used)} / {fmt_tb(total)}  ({pct:.0f}%)")
                    cell.setStyleSheet("color: #c0392b;" if pct >= 90 else "")
                else:
                    cell.setText("（なし）")
                    missing.append(path)
        self.cap_status.setText(
            f"更新: {datetime.datetime.now():%Y-%m-%d %H:%M}"
            + (f"　見つからないパス: {', '.join(missing)}" if missing else ""))

    def _on_usage_done(self):
        self.usage_worker = None

    # ── runs ────────────────────────────────────────────────────────────────
    def _start(self, fn, label):
        if self.worker:
            return
        self._save_cfg()
        bridge = _Bridge()
        bridge.sig_phase.connect(self._on_phase)
        bridge.sig_progress.connect(self._on_progress)
        bridge.sig_overall.connect(self._on_overall)
        bridge.sig_log.connect(self._log)
        self.worker = Worker(fn, bridge)
        self.worker.finished_ok.connect(self._on_ok)
        self.worker.failed.connect(self._on_fail)
        self.worker.cancelled.connect(self._on_cancelled)
        self.worker.finished.connect(self._on_thread_done)
        self.worker.is_send = label == "送信"
        self._set_running(True)
        self._log(f"── {label} 開始 ──")
        self.worker.start()

    def start_send(self):
        src = self.src_combo.currentText().strip()
        bus = self.bus_combo.currentData()
        if not src:
            QMessageBox.warning(self, "送信", "送信元フォルダを選択してください。")
            return
        if not bus:
            QMessageBox.warning(self, "送信", "バスを選択してください。")
            return
        cfg = dict(self._collect_cfg())
        try:
            pl = wp.plan_paths(cfg, bus)
        except wp.PipelineError as e:
            QMessageBox.critical(self, "送信", str(e))
            return
        if QMessageBox.question(
                self, "送信確認",
                f"送信元: {src}\nバス: {bus} (HDD {pl['hdd']})\n\n"
                f"raw: {pl['raw_final']}\narchive: {pl['arch_final']}\n\n"
                "送信を開始しますか？") != QMessageBox.Yes:
            return
        pw = self._pw()
        self._start(lambda cb, cancel: wp.run_send(cfg, src, bus, pw, cb, cancel), "送信")

    def start_receive(self):
        cfg = dict(self._collect_cfg())
        remote, local, pw = cfg["recv_remote"], cfg["recv_local"], self._pw()
        self._start(lambda cb, cancel: wp.run_receive(cfg, remote, local, pw, cb, cancel),
                    "受信")

    def _cancel(self):
        if self.worker:
            self.worker.cancel.set()
            self.cancel_btn.setEnabled(False)
            self._log("キャンセル要求… 不完全データを削除してから停止します")

    def _set_running(self, on):
        self.send_btn.setEnabled(not on)
        self.recv_btn.setEnabled(not on)
        self.cancel_btn.setEnabled(on)
        if on:
            self.bar.setValue(0)
            self.speed_lbl.setText("速度: —")
            self.detail_lbl.setText("")
            self.elapsed_lbl.setText("")
            self.t_start = time.monotonic()

    def _on_phase(self, name):
        self.phase_lbl.setText(name)
        self.speed_lbl.setText("速度: —")
        self.detail_lbl.setText("")
        self._log(f"▶ {name}")

    def _on_overall(self, pct):
        self.bar.setValue(int(pct * 10))

    def _on_progress(self, pct, speed, detail):
        # The bar shows the whole job; the current step's % goes in the text.
        if speed:
            self.speed_lbl.setText("速度: " + fmt_speed(speed))
        self.detail_lbl.setText(f"この工程 {pct:.0f}%" + (f"  ·  {detail}" if detail else ""))

    def _on_ok(self, result):
        self.phase_lbl.setText("完了")
        self.bar.setValue(1000)
        if isinstance(result, dict):
            self._log(f"✔ 送信完了: {result['raw_final']} / {result['arch_final']}")
        else:
            self._log("✔ 完了")

    def _on_fail(self, msg):
        self.phase_lbl.setText("エラー（中止しました）")
        self._log("✘ エラー: " + msg)
        if not self.closing:
            QMessageBox.critical(self, "エラー", msg)

    def _on_cancelled(self):
        self.phase_lbl.setText("キャンセルしました")
        self._log("キャンセルしました")

    def _on_thread_done(self):
        was_send = getattr(self.worker, "is_send", False)
        self.worker = None
        self._set_running(False)
        if self.closing:
            self.close()
        elif was_send:
            self.refresh_usage()                    # after a send

    def request_quit(self):
        """SIGTERM / SIGINT / window close while running: cancel, let the
        worker remove partial data, then close."""
        if self.worker:
            self.closing = True
            self._cancel()
        else:
            self.close()

    def closeEvent(self, ev):
        if self.worker:
            if not self.closing and QMessageBox.question(
                    self, "終了", "処理中です。中断して終了しますか？\n"
                    "（NAS上の不完全データを削除してから終了します）") != QMessageBox.Yes:
                ev.ignore()
                return
            self.closing = True
            self._cancel()
            ev.ignore()                     # closes from _on_thread_done
            return
        self._save_cfg()
        ev.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("wips sender")
    app.setDesktopFileName("wips-sender")   # dock icon grouping (Wayland)
    w = WipsWindow()
    # Python only runs signal handlers when the interpreter gets control: a
    # timer gives it that inside Qt's event loop.
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda *_: QTimer.singleShot(0, w.request_quit))
    tick = QTimer()
    tick.timeout.connect(lambda: None)
    tick.start(250)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
