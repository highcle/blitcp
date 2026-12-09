#!/usr/bin/env python3
"""wips sender — the pipeline behind wips_gui.py (no Qt here).

The NAS (a Raspberry Pi over SSH) keeps, for bus <B> on HDD <N> (from the
bus → HDD table), in month <YYYYMM> of the run:

    <raw_root>/hdd<N>/Bus_<B>/Bus_<B>_<YYYYMM>/             (the card's wips/)
    <archive_root>/hdd<N>-arch/Bus_<B>/Bus_<B>_<YYYYMM>.tar.gz

One send, for the card's /media/<USER>/<LABEL>/wips:

  1. checks, before anything is read: SSH login, both Bus_<B> folders exist,
     neither target exists yet (one send per bus per month), free space;
  2. tar | pigz → /tmp/wips_sender/Bus_<B>_<YYYYMM>.tar.gz;
  3. blitcp.py → <raw_root>/…/Bus_<B>/.wips_partial_Bus_<B>_<YYYYMM>  (verified)
  4. blitcp.py → <archive_root>/…/Bus_<B>/.wips_partial_….tar.gz.d/  (verified)
  5. both staged copies renamed to their real names in one remote command.

Nothing reaches its real name until both copies are complete and verified.
A failed or cancelled run removes its staged copies (and the local archive);
staged copies left by a run that was killed outright are removed by the next
send to that bus. The host must already be in ~/.ssh/known_hosts.

Headless:
    python3 wips_pipeline.py scan
    python3 wips_pipeline.py usage
    python3 wips_pipeline.py send --bus A [--source /media/me/SD/wips]
    python3 wips_pipeline.py receive /path/on/nas ~/Downloads
(the password comes from the keyring, WIPS_SSH_PASSWORD, or a prompt.)
"""

import ctypes
import datetime
import fcntl
import getpass
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ENGINE = os.path.join(HERE, "blitcp.py")
CONFIG_PATH = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
    "blitcp", "wips_sender.json")
TMP_DIR = "/tmp/wips_sender"
# blitcp keeps its dedup DB here instead of in the folders it writes to.
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
    "wips_sender")
STAGE_PREFIX = ".wips_partial_"
KEYRING_SERVICE = "wips-sender"
PW_ENV = "WIPS_SENDER_SSH_PASSWORD"     # how the engine gets the password
SOURCE_DIRNAME = "wips"
CHUNK = 1 << 20
HDDS = ("1", "2", "3", "4")

DEFAULT_BUS_MAP = {
    "1": ["A", "B", "C", "D", "E", "F", "G", "H"],
    "2": ["I", "J", "K", "L", "M", "N", "O", "P", "Q", "R"],
    "3": ["alpha", "delta", "eta", "iota", "theta",
          "beta", "epsilon", "gamma", "kappa", "zeta"],
    "4": ["PIG", "PIG2", "SALMON", "SHEEP", "SHIP", "SHISATSU"],
}

# The password is never in here: it lives in the OS keyring (or memory).
DEFAULT_CONFIG = {
    "host": "192.168.33.126",
    "user": "senmobi",
    "port": 22,
    "key_path": "",              # optional; password login is the norm
    "raw_root": "/mnt/raw",
    "archive_root": "/mnt/archive",
    "bus_map": DEFAULT_BUS_MAP,
    "pigz_level": 6,
    "pigz_threads": 0,           # 0 = pigz's default (all cores)
    "verify": True,
    "save_password": True,
    "last_source": "",
    "last_bus": "",
    "recv_remote": "",
    "recv_local": os.path.expanduser("~/Downloads"),
}


class Cancelled(Exception):
    pass


class PipelineError(Exception):
    pass


# ── configuration / password ────────────────────────────────────────────────
def load_config(path=CONFIG_PATH):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))       # deep copy
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        print(f"warning: could not read {path}: {e}", file=sys.stderr)
    return cfg


def save_config(cfg, path=CONFIG_PATH):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # Only what differs from DEFAULT_CONFIG: a default changed in this file
    # (host, bus table, …) then reaches users who never changed it themselves.
    changed = {k: cfg[k] for k, v in DEFAULT_CONFIG.items()
               if k in cfg and cfg[k] != v}
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(changed, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _keyring_account(cfg):
    return f"{cfg.get('user')}@{cfg.get('host')}:{cfg.get('port') or 22}"


def keyring_available():
    try:
        import keyring
        from keyring.backends import fail
        return not isinstance(keyring.get_keyring(), fail.Keyring)
    except Exception:
        return False


def load_password(cfg):
    """The saved password for cfg's user@host, or None."""
    if os.environ.get("WIPS_SSH_PASSWORD"):
        return os.environ["WIPS_SSH_PASSWORD"]
    if not cfg.get("host"):
        return None
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, _keyring_account(cfg))
    except Exception:
        return None


def store_password(cfg, password):
    """Save (or, for an empty password, forget) in the OS keyring."""
    import keyring
    acct = _keyring_account(cfg)
    if password:
        keyring.set_password(KEYRING_SERVICE, acct, password)
    else:
        try:
            keyring.delete_password(KEYRING_SERVICE, acct)
        except Exception:
            pass


# ── bus → paths ─────────────────────────────────────────────────────────────
_BUS_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def all_buses(cfg):
    return [b for h in HDDS for b in cfg["bus_map"].get(h, [])]


def hdd_for_bus(cfg, bus):
    for h in HDDS:
        if bus in cfg["bus_map"].get(h, []):
            return h
    raise PipelineError(f"バス {bus!r} は対応表にありません")


def _root(cfg, key, label):
    root = (cfg.get(key) or "").rstrip("/")
    if not root.startswith("/"):
        raise PipelineError(f"{label}は絶対パスで指定してください: {root!r}")
    return root


def plan_paths(cfg, bus, when=None):
    """Every remote path a send of `bus` touches, for the month of `when`."""
    if not _BUS_RE.match(bus or ""):
        raise PipelineError(f"不正なバス名です: {bus!r}")
    hdd = hdd_for_bus(cfg, bus)
    when = when or datetime.datetime.now()
    name = f"Bus_{bus}_{when:%Y%m}"
    raw_parent = posixpath.join(_root(cfg, "raw_root", "rawルート"),
                                f"hdd{hdd}", f"Bus_{bus}")
    arch_parent = posixpath.join(_root(cfg, "archive_root", "archiveルート"),
                                 f"hdd{hdd}-arch", f"Bus_{bus}")
    return {
        "bus": bus, "hdd": hdd, "name": name, "archive": name + ".tar.gz",
        "raw_parent": raw_parent, "arch_parent": arch_parent,
        "raw_final": posixpath.join(raw_parent, name),
        "arch_final": posixpath.join(arch_parent, name + ".tar.gz"),
        "raw_stage": posixpath.join(raw_parent, STAGE_PREFIX + name),
        "arch_stage": posixpath.join(arch_parent,
                                     STAGE_PREFIX + name + ".tar.gz.d"),
    }


def storage_paths(cfg):
    """([(label, path)] raw hdd1-4, [(label, path)] archive hdd1-4-arch)."""
    raw = _root(cfg, "raw_root", "rawルート")
    arc = _root(cfg, "archive_root", "archiveルート")
    return ([(f"hdd{h}", posixpath.join(raw, f"hdd{h}")) for h in HDDS],
            [(f"hdd{h}-arch", posixpath.join(arc, f"hdd{h}-arch")) for h in HDDS])


# ── child processes die with us ─────────────────────────────────────────────
def _die_with_parent():
    """preexec_fn: SIGTERM this child when the app dies, even by SIGKILL —
    so a killed app never leaves tar, pigz or a transfer running."""
    try:
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


# ── SSH (our own checks / renames; the transfers are blitcp's) ──────────────
class Remote:
    def __init__(self, cfg, password=None, timeout=15):
        try:
            import paramiko
        except ImportError:
            raise PipelineError("paramiko が必要です: .venv/bin/pip install paramiko")
        if not cfg.get("host"):
            raise PipelineError("リモートホストが設定されていません")
        self.p = paramiko
        self.c = paramiko.SSHClient()
        self.c.load_system_host_keys()
        self.c.set_missing_host_key_policy(paramiko.RejectPolicy())
        key = os.path.expanduser(cfg.get("key_path") or "") or None
        if key and not os.path.isfile(key):
            raise PipelineError(f"SSH秘密鍵が見つかりません: {key}")
        host, port, user = cfg["host"], int(cfg.get("port") or 22), cfg.get("user")
        try:
            self.c.connect(host, port=port, username=user, password=password,
                           key_filename=key, timeout=timeout,
                           banner_timeout=timeout, auth_timeout=timeout,
                           look_for_keys=not password, allow_agent=not password)
        except paramiko.AuthenticationException:
            raise PipelineError(f"SSH認証に失敗しました ({user}@{host})。"
                                "ユーザー名・パスワードを確認してください。")
        except paramiko.SSHException as e:
            if "not found in known_hosts" in str(e):
                raise PipelineError(
                    f"{host} のホスト鍵が未登録です。端末で一度 "
                    f"ssh -p {port} {user}@{host} を実行して登録してください。")
            raise PipelineError(f"SSH接続に失敗しました ({host}:{port}): {e}")
        except OSError as e:
            raise PipelineError(f"SSH接続に失敗しました ({host}:{port}): {e}")

    def run(self, cmd, timeout=120):
        try:
            _, out, err = self.c.exec_command(cmd, timeout=timeout)
            o = out.read().decode("utf-8", "replace")
            e = err.read().decode("utf-8", "replace")
            return out.channel.recv_exit_status(), o, e
        except (self.p.SSHException, OSError) as e:
            raise PipelineError(f"リモートコマンドに失敗しました: {e}")

    def test(self, flag, path):
        return self.run(f"test {flag} {shlex.quote(path)}")[0] == 0

    def df(self, path):
        """(used, total, avail) bytes of the filesystem holding path, or None."""
        rc, out, _ = self.run(f"df -PB1 -- {shlex.quote(path)}")
        lines = out.strip().splitlines()
        if rc != 0 or len(lines) < 2:
            return None
        f = lines[-1].split()
        try:
            return int(f[2]), int(f[1]), int(f[3])
        except (IndexError, ValueError):
            return None

    def listdir(self, path):
        """[(name, is_dir, size, mtime)] of path's entries — by exec, not
        SFTP, so a NAS with SFTP turned off can still be browsed. A symlink
        counts as what it points to (%Y)."""
        rc, out, err = self.run(
            f"cd -- {shlex.quote(path)} && "
            "find . -mindepth 1 -maxdepth 1 -printf '%Y\\t%s\\t%T@\\t%f\\0'",
            timeout=60)
        if rc != 0:
            raise PipelineError(f"フォルダを開けません: {path}: "
                                f"{err.strip() or f'exit {rc}'}")
        entries = []
        for rec in out.split("\0"):
            parts = rec.split("\t", 3)
            if len(parts) != 4:
                continue
            kind, size, mtime, name = parts
            try:
                entries.append((name, kind == "d", int(size), float(mtime)))
            except ValueError:
                continue
        return entries

    def close(self):
        self.c.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def storage_usage(cfg, password=None):
    """{"raw": [(label, path, (used,total,avail)|None)], "archive": [...]}"""
    raw, arc = storage_paths(cfg)
    with Remote(cfg, password) as r:
        return {kind: [(l, p, r.df(p) if r.test("-d", p) else None) for l, p in paths]
                for kind, paths in (("raw", raw), ("archive", arc))}


def _rm_stage(r, path):
    """rm -rf, but only ever a staging path this tool named."""
    if not posixpath.basename(path).startswith(STAGE_PREFIX):
        raise PipelineError(f"内部エラー: 削除対象が不正です: {path}")
    rc, _, err = r.run(f"rm -rf -- {shlex.quote(path)}", timeout=3600)
    if rc != 0:
        raise PipelineError(f"不完全データを削除できません: {path}: {err.strip()}")


def _stale_stages(r, parent, bus):
    """Staged copies a killed run left for this bus."""
    pat = shlex.quote(parent) + "/" + shlex.quote(STAGE_PREFIX + f"Bus_{bus}_") + "*"
    _, out, _ = r.run(f"for p in {pat}; do [ -e \"$p\" ] && printf '%s\\n' \"$p\"; done; true")
    return [l for l in out.splitlines() if l.strip()]


# ── source detection ────────────────────────────────────────────────────────
def find_wips_sources(user=None, roots=None):
    """Every <root>/<LABEL>/wips directory, for root in /media/<USER> and
    /run/media/<USER> (udisks2 uses either, by distribution)."""
    user = user or getpass.getuser()
    roots = roots or [f"/media/{user}", f"/run/media/{user}"]
    found = []
    for root in roots:
        try:
            labels = sorted(os.listdir(root))
        except OSError:
            continue
        for label in labels:
            cand = os.path.join(root, label, SOURCE_DIRNAME)
            if os.path.isdir(cand):
                found.append(cand)
    return found


def tree_size(path, cancel=None):
    """(bytes, files) under path; an unreadable folder is an error, not a
    silently smaller total."""
    total = files = 0

    def onerror(e):
        raise PipelineError(f"送信元を読み取れません: {e}")

    for dirpath, _, filenames in os.walk(path, onerror=onerror):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError as e:
                raise PipelineError(f"送信元を読み取れません: {e}")
            files += 1
            total += st.st_size
    return total, files


# ── tar | pigz ──────────────────────────────────────────────────────────────
def _sed_escape(s):
    return re.sub(r"([.\[\]*^$\\/,|&])", r"\\\1", s)


def make_archive(source, out_path, level=6, threads=0, total_bytes=None,
                 on_progress=None, cancel=None, arcname=None):
    """tar -cf - -C <parent> <name> | pigz -<level> > out_path.

    arcname: the top folder's name inside the archive (GNU tar --transform;
    symlink targets are left alone).

    Python sits between tar and pigz only to count bytes for the progress
    bar (the card, not this copy, is the bottleneck). Both exit codes are
    checked — a shell pipeline would only report pigz's."""
    if shutil.which("pigz") is None:
        raise PipelineError("pigz が見つかりません: sudo apt install -y pigz")
    if shutil.which("tar") is None:
        raise PipelineError("tar が見つかりません")
    source = os.path.abspath(source.rstrip("/"))
    parent, name = os.path.split(source)
    pigz_cmd = ["pigz", f"-{int(level)}"]
    if threads:
        pigz_cmd += ["-p", str(int(threads))]

    # stderr to files, not pipes: a tar that warns about thousands of
    # unreadable files would otherwise fill the pipe and stall the run.
    out = open(out_path, "wb")
    tar_errf, pigz_errf = tempfile.TemporaryFile(), tempfile.TemporaryFile()

    def errtext(f):
        f.seek(0)
        return f.read()[-4000:].decode("utf-8", "replace").strip()

    tar = pigz = None
    try:
        tar_cmd = ["tar", "-cf", "-", "-C", parent]
        if arcname and arcname != name:
            tar_cmd.append(f"--transform=s,^{_sed_escape(name)}\\(/\\|$\\),"
                           f"{_sed_escape(arcname)}\\1,S")
        tar = subprocess.Popen(tar_cmd + ["--", name],
                               stdout=subprocess.PIPE, stderr=tar_errf,
                               preexec_fn=_die_with_parent)
        pigz = subprocess.Popen(pigz_cmd, stdin=subprocess.PIPE, stdout=out,
                                stderr=pigz_errf, preexec_fn=_die_with_parent)
        done = 0
        t0 = last = time.monotonic()
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            buf = tar.stdout.read1(CHUNK)
            if not buf:
                break
            pigz.stdin.write(buf)
            done += len(buf)
            now = time.monotonic()
            if on_progress and now - last >= 0.25:
                last = now
                on_progress(done, total_bytes, done / max(now - t0, 1e-6))
        pigz.stdin.close()
        trc, prc = tar.wait(), pigz.wait()
        if trc != 0:
            raise PipelineError(f"tar が失敗しました (exit {trc}): {errtext(tar_errf)}")
        if prc != 0:
            raise PipelineError(f"pigz が失敗しました (exit {prc}): {errtext(pigz_errf)}")
        if on_progress:
            on_progress(done, done, done / max(time.monotonic() - t0, 1e-6))
        return done
    except BrokenPipeError:
        pigz.wait()
        raise PipelineError(f"pigz が途中で終了しました: {errtext(pigz_errf)}")
    except OSError as e:
        raise PipelineError(f"圧縮に失敗しました: {e}")
    finally:
        for p in (tar, pigz):
            if p is not None and p.poll() is None:
                p.kill()
                p.wait()
        out.close()
        tar_errf.close()
        pigz_errf.close()


# ── blitcp.py ───────────────────────────────────────────────────────────────
def _target(cfg, path):
    return f"{cfg.get('user') or getpass.getuser()}@{cfg['host']}:{path}"


def _ssh_args(cfg, side, password):
    a = [f"--ssh-{side}-port", str(int(cfg.get("port") or 22)),
         "--ssh-strict-host-key-checking"]
    key = os.path.expanduser(cfg.get("key_path") or "")
    if key:
        a += [f"--ssh-{side}-key", key]
    if password:
        a += [f"--ssh-{side}-password-env", PW_ENV]
    return a


def run_engine(argv, on_event=None, on_log=None, cancel=None, password=None):
    """Run blitcp.py argv --progress-json; JSON lines go to on_event, every
    other line to on_log. Returns the exit code (raises Cancelled). The
    password reaches the engine in its environment, never its argv."""
    if not os.path.isfile(ENGINE):
        raise PipelineError(f"blitcp.py が見つかりません: {ENGINE}")
    env = dict(os.environ, PYTHONUNBUFFERED="1", NO_COLOR="1")
    env.pop(PW_ENV, None)
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    env["BLITCP_DEDUP_DB_DIR"] = CACHE_DIR      # no .blitcp_dedup.db at the dest
    if password:
        env[PW_ENV] = password
    proc = subprocess.Popen(
        [sys.executable, ENGINE] + argv + ["--progress-json"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, env=env, start_new_session=True,
        preexec_fn=_die_with_parent)

    stop = threading.Event()

    def watch_cancel():
        while not stop.wait(0.2):
            if cancel is not None and cancel.is_set():
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                return

    threading.Thread(target=watch_cancel, daemon=True).start()
    try:
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            line = line.rsplit("\r", 1)[-1].strip()
            if not line:
                continue
            if line.startswith("{") and on_event:
                try:
                    on_event(json.loads(line))
                    continue
                except ValueError:
                    pass
            if on_log:
                on_log(line)
        rc = proc.wait()
    finally:
        stop.set()
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    return rc


class Callbacks:
    """Override what you need. Called from the worker thread."""
    def phase(self, name): pass
    def progress(self, pct, speed_bps, detail=""): pass   # current step
    def overall(self, pct): pass                            # whole job, 0-100
    def log(self, line): pass


class _Overall:
    """Whole-job percentage from weighted steps (weights ~ bytes each step
    moves). Never goes backwards, even when a weight is corrected later."""

    def __init__(self, cb, weights):
        self.cb, self.w, self.i, self.best = cb, list(weights), 0, 0.0

    def step(self, i):
        self.i = i
        self.update(0.0)

    def update(self, frac):
        tot = sum(self.w) or 1
        done = sum(self.w[:self.i]) + self.w[self.i] * min(max(frac, 0.0), 1.0)
        self.best = max(self.best, min(100.0, done / tot * 100))
        self.cb.overall(self.best)


# Share of a transfer step given to the post-copy verify pass.
VERIFY_SHARE = 0.15


def _engine_event_to_progress(cb, ev, sub=None, verify=False):
    t = ev.get("t")
    if sub is not None:
        pct = (ev.get("pct") or 0.0) / 100
        copy_w = 1 - VERIFY_SHARE if verify else 1.0
        if t in ("progress", "done"):
            sub(pct * copy_w)
        elif t == "verify":
            sub(copy_w + pct * VERIFY_SHARE)
    if t in ("progress", "done"):
        detail = ""
        if ev.get("files_total"):
            detail = f"{ev.get('files_done', 0)}/{ev['files_total']} files"
        cb.progress(ev.get("pct") or 0.0, ev.get("speed_bps") or 0.0, detail)
    elif t == "phase":
        cb.progress(ev.get("pct") or 0.0, ev.get("bytes_rate") or 0.0,
                    f"{ev.get('phase', '')} {ev.get('files_done', 0)}/"
                    f"{ev.get('files_total', 0)}")
    elif t == "verify":
        cb.progress(ev.get("pct") or 0.0, 0.0,
                    f"検証 {ev.get('files_done', 0)}/{ev.get('files_total', 0)}")


def _transfer(cfg, src, dst, side, cb, cancel, what, password, sub=None):
    # --no-cache: no .blitcp_dedup.db left in the NAS folders.
    argv = [src, dst, "--no-cache"] + _ssh_args(cfg, side, password)
    verify = cfg.get("verify", True)
    if not verify:
        argv.append("--no-verify")
    rc = run_engine(argv,
                    lambda ev: _engine_event_to_progress(cb, ev, sub, verify),
                    cb.log, cancel, password)
    if rc != 0:
        raise PipelineError(f"{what}に失敗しました (blitcp exit {rc})。"
                            "ログを確認してください。")


# ── one instance at a time ──────────────────────────────────────────────────
class _Lock:
    def __enter__(self):
        os.makedirs(TMP_DIR, mode=0o700, exist_ok=True)
        self.f = open(os.path.join(TMP_DIR, ".lock"), "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise PipelineError("別の送信処理が実行中です")
        return self

    def __exit__(self, *a):
        self.f.close()


def _clear_local_leftovers(cb):
    """Archives a killed run left in TMP_DIR (we hold the lock: no run owns them)."""
    for n in os.listdir(TMP_DIR):
        if n.endswith(".tar.gz"):
            try:
                os.remove(os.path.join(TMP_DIR, n))
                cb.log(f"前回の残骸を削除しました: {TMP_DIR}/{n}")
            except OSError:
                pass


def _gb(n):
    return f"{n / 1e9:.1f} GB"


# ── send ────────────────────────────────────────────────────────────────────
def check_send(cfg, source, bus, password, cb=None, when=None):
    """Everything that can be known before reading the card. Returns the plan.
    Leftover staged copies of this bus are removed here."""
    cb = cb or Callbacks()
    pl = plan_paths(cfg, bus, when)
    if not os.path.isdir(source):
        raise PipelineError(f"送信元フォルダがありません: {source}")
    if shutil.which("pigz") is None:
        raise PipelineError("pigz が見つかりません: sudo apt install -y pigz")
    with Remote(cfg, password) as r:
        for key, label in (("raw_parent", "raw"), ("arch_parent", "archive")):
            if not r.test("-d", pl[key]):
                raise PipelineError(
                    f"送信先フォルダが存在しません ({label}): {pl[key]}\n"
                    "接続設定のルートパスとNAS上のフォルダを確認してください。")
        for key in ("raw_final", "arch_final"):
            p = shlex.quote(pl[key])
            if r.run(f"test -e {p} || test -L {p}")[0] == 0:
                raise PipelineError(
                    f"既に存在します: {pl[key]}\n"
                    f"バス {bus} の {pl['name'][-6:]} 分は送信済みです。")
        for parent in (pl["raw_parent"], pl["arch_parent"]):
            for p in _stale_stages(r, parent, bus):
                cb.log(f"前回中断した不完全データを削除します: {p}")
                _rm_stage(r, p)
        pl["raw_df"] = r.df(pl["raw_parent"])
        pl["arch_df"] = r.df(pl["arch_parent"])
    return pl


def run_send(cfg, source, bus, password=None, cb=None, cancel=None):
    """Returns the plan of what was written (raw_final, arch_final)."""
    cb = cb or Callbacks()
    source = source.rstrip("/")
    when = datetime.datetime.now()           # the month is fixed at the start
    staged = committed = False
    pl = None
    with _Lock():
        _clear_local_leftovers(cb)
        tmp_path = None
        try:
            cb.phase("事前チェック中")
            pl = check_send(cfg, source, bus, password, cb, when)
            cb.log(f"バス {bus} → HDD {pl['hdd']}")
            cb.log(f"raw:     {pl['raw_final']}")
            cb.log(f"archive: {pl['arch_final']}")

            cb.phase("サイズ計算中")
            total, files = tree_size(source, cancel)
            cb.log(f"送信元: {source} ({files} files, {_gb(total)})")
            if files == 0:
                raise PipelineError(f"送信元にファイルがありません: {source}")
            if pl["raw_df"] and pl["raw_df"][2] < total:
                raise PipelineError(f"raw hdd{pl['hdd']} の空き容量が不足しています "
                                    f"(空き {_gb(pl['raw_df'][2])} < {_gb(total)})")
            free = shutil.disk_usage(TMP_DIR).free
            if free < total:
                raise PipelineError(f"{TMP_DIR} の空き容量が不足しています "
                                    f"(空き {_gb(free)} < 元データ {_gb(total)})")

            # Overall bar: compress (reads `total`), raw (`total`), archive
            # (estimated as `total` until its real size is known).
            ov = _Overall(cb, [total, total, total])
            ov.step(0)
            cb.phase("圧縮中 (1/3)")
            tmp_path = os.path.join(TMP_DIR, pl["archive"])
            cb.log(f"tar | pigz -{cfg.get('pigz_level', 6)} → {tmp_path}")

            def arc_prog(done, tot, speed):
                pct = min(99.9, done / tot * 100) if tot else 0.0
                ov.update(pct / 100)
                cb.progress(pct, speed, f"{done / 1e9:.2f} / {(tot or 0) / 1e9:.2f} GB")

            make_archive(source, tmp_path, cfg.get("pigz_level", 6),
                         cfg.get("pigz_threads", 0), total, arc_prog, cancel,
                         arcname=pl["name"])
            size = os.path.getsize(tmp_path)
            cb.progress(100.0, 0.0, "")
            ov.w[2] = size
            ov.update(1.0)
            cb.log(f"圧縮完了: {pl['archive']} ({_gb(size)}, "
                   f"{size / total * 100 if total else 0:.0f}%)")
            if pl["arch_df"] and pl["arch_df"][2] < size:
                raise PipelineError(f"archive hdd{pl['hdd']}-arch の空き容量が不足しています "
                                    f"(空き {_gb(pl['arch_df'][2])} < {_gb(size)})")

            staged = True               # from here on, failure means cleanup
            ov.step(1)
            cb.phase("生データ転送中 (2/3)")
            cb.log(f"{source}/ → {pl['raw_stage']} (一時名)")
            _transfer(cfg, source, _target(cfg, pl["raw_stage"]), "dst",
                      cb, cancel, "生データ転送", password, ov.update)

            ov.step(2)
            cb.phase("アーカイブ転送中 (3/3)")
            cb.log(f"{tmp_path} → {pl['arch_stage']}/ (一時名)")
            _transfer(cfg, tmp_path, _target(cfg, pl["arch_stage"] + "/"), "dst",
                      cb, cancel, "アーカイブ転送", password, ov.update)
            ov.update(1.0)
            if cancel is not None and cancel.is_set():
                raise Cancelled()

            cb.phase("確定処理中")
            _commit(cfg, pl, password)
            committed = True
            cb.log(f"確定: {pl['raw_final']}")
            cb.log(f"確定: {pl['arch_final']}")
            cb.phase("完了")
            return pl
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                    cb.log(f"一時ファイルを削除しました: {tmp_path}")
                except FileNotFoundError:
                    pass
                except OSError as e:
                    cb.log(f"警告: 一時ファイルを削除できません: {tmp_path}: {e}")
            if staged and not committed:
                _cleanup_remote(cfg, pl, password, cb)


def _commit(cfg, pl, password):
    """Both renames in one remote shell: they happen together or not at all
    (a failed second rename puts the first back)."""
    q = {k: shlex.quote(v) for k, v in pl.items() if isinstance(v, str)}
    staged_file = shlex.quote(posixpath.join(pl["arch_stage"], pl["archive"]))
    script = (
        f"test -d {q['raw_stage']} || exit 5; "
        f"test -f {staged_file} || exit 6; "
        f"if test -e {q['raw_final']} || test -e {q['arch_final']}; then exit 3; fi; "
        f"mv -T -- {q['raw_stage']} {q['raw_final']} || exit 4; "
        f"if ! mv -T -- {staged_file} {q['arch_final']}; then "
        f"mv -T -- {q['raw_final']} {q['raw_stage']}; exit 4; fi; "
        f"rm -rf -- {q['arch_stage']}; exit 0")
    with Remote(cfg, password) as r:
        rc, _, err = r.run(script)
    msg = {3: "確定直前に同名データが作成されていました",
           4: "リネームに失敗しました",
           5: "転送された生データが見つかりません",
           6: "転送されたアーカイブが見つかりません"}
    if rc != 0:
        raise PipelineError(f"確定処理に失敗しました: {msg.get(rc, f'exit {rc}')} "
                            f"{err.strip()}")


def _cleanup_remote(cfg, pl, password, cb):
    if not pl:
        return
    cb.log("不完全な送信データをリモートから削除しています…")
    try:
        with Remote(cfg, password) as r:
            for p in (pl["raw_stage"], pl["arch_stage"]):
                _rm_stage(r, p)
        cb.log("リモートの不完全データを削除しました")
    except PipelineError as e:
        cb.log(f"警告: リモートの不完全データを削除できませんでした ({e})。"
               f"隠しフォルダ {STAGE_PREFIX}… は次回このバスへ送信する際に"
               "自動削除されます。")


# ── receive ─────────────────────────────────────────────────────────────────
def run_receive(cfg, remote_path, local_dir, password=None, cb=None, cancel=None):
    """remote_path (on cfg's host) → local_dir, through blitcp.py."""
    cb = cb or Callbacks()
    if not remote_path or not remote_path.startswith("/"):
        raise PipelineError("受信するリモートパスを絶対パスで指定してください")
    remote_path = posixpath.normpath(remote_path)
    with Remote(cfg, password) as r:
        if not r.test("-e", remote_path):
            raise PipelineError(f"リモートにパスが存在しません: {remote_path}")
        is_dir = r.test("-d", remote_path)
    if not local_dir:
        raise PipelineError("保存先 (ローカル) を指定してください")
    local_dir = os.path.expanduser(local_dir)
    # A folder lands as <local_dir>/<its name>/, not spilled into local_dir
    # (blitcp copies a folder's contents into the destination it is given).
    dest = os.path.join(local_dir, posixpath.basename(remote_path)) if is_dir \
        else local_dir
    os.makedirs(dest, exist_ok=True)
    ov = _Overall(cb, [1])
    ov.step(0)
    cb.phase("受信中")
    cb.log(f"{remote_path} → {dest}")
    _transfer(cfg, _target(cfg, remote_path), dest, "src", cb, cancel,
              "受信", password, ov.update)
    ov.update(1.0)
    cb.phase("完了")


# ── CLI ─────────────────────────────────────────────────────────────────────
class _PrintCallbacks(Callbacks):
    def __init__(self):
        self._last = 0.0
        self._overall = 0.0

    def phase(self, name):
        print(f"\n== {name}", flush=True)

    def overall(self, pct):
        self._overall = pct

    def progress(self, pct, speed_bps, detail=""):
        now = time.monotonic()
        if now - self._last < 1.0 and pct < 100:
            return
        self._last = now
        print(f"  全体 {self._overall:5.1f}%  工程 {pct:5.1f}%  "
              f"{speed_bps / 1e6:7.1f} MB/s  {detail}", flush=True)

    def log(self, line):
        print(f"  {line}", flush=True)


def fmt_usage(u):
    if not u:
        return "（見つかりません）"
    used, total, _ = u
    pct = used / total * 100 if total else 0
    return f"{used / 1e12:.2f} TB / {total / 1e12:.2f} TB ({pct:.0f}%)"


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="list detected <media>/<label>/wips folders")
    sub.add_parser("usage", help="NAS raw/archive capacity")
    s = sub.add_parser("send", help="compress + send raw folder + archive")
    s.add_argument("--bus", required=True)
    s.add_argument("--source", help="wips folder (default: the only one found)")
    r = sub.add_parser("receive", help="download from the NAS")
    r.add_argument("remote")
    r.add_argument("local")
    a = ap.parse_args(argv)
    cfg = load_config()

    if a.cmd == "scan":
        for p in find_wips_sources():
            print(p)
        return 0
    pw = load_password(cfg)
    if pw is None and not cfg.get("key_path") and sys.stdin.isatty():
        pw = getpass.getpass(f"{cfg['user']}@{cfg['host']} password: ")
    cancel = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: cancel.set())
    signal.signal(signal.SIGTERM, lambda *_: cancel.set())
    try:
        if a.cmd == "usage":
            u = storage_usage(cfg, pw)
            for kind in ("raw", "archive"):
                for label, path, v in u[kind]:
                    print(f"{kind:8} {label:10} {fmt_usage(v)}  {path}")
        elif a.cmd == "send":
            src = a.source
            if not src:
                found = find_wips_sources()
                if len(found) != 1:
                    print(f"--source を指定してください (検出: {found})",
                          file=sys.stderr)
                    return 2
                src = found[0]
            pl = run_send(cfg, src, a.bus, pw, _PrintCallbacks(), cancel)
            print("送信完了:", pl["raw_final"], pl["arch_final"])
        else:
            run_receive(cfg, a.remote, a.local, pw, _PrintCallbacks(), cancel)
        return 0
    except Cancelled:
        print("キャンセルしました", file=sys.stderr)
        return 130
    except PipelineError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
