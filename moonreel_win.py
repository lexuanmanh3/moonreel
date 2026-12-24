"""Mở, tắt và kết nối MoonReel trên Windows. Dùng qua các file .cmd cùng thư mục.

Bốn phần chạy ngầm, chỉ nghe trên máy này (127.0.0.1): PostgreSQL (5434),
cầu nối Muse (18610), trang web (3100) và bộ xử lý nền.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / "app" / "moonreel-studio"
BRIDGE = ROOT / "muse2api"
DATA = ROOT / "du-lieu"
LOGS = DATA / "nhat-ky"
PGDATA = DATA / "postgres"
PGBIN = ROOT / "pg-goi" / "node_modules" / "@embedded-postgres" / "windows-x64" / "native" / "bin"
PIDS = DATA / "dang-chay.json"
ENV = APP / ".env"
WEB = "http://localhost:3100"
HIDDEN = subprocess.CREATE_NO_WINDOW


def read_env():
    out = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def child_env():
    env = dict(os.environ, **read_env())
    env["PYTHONUTF8"] = "1"
    return env


def ok(url, timeout=3):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def wait(what, check, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        time.sleep(1)
    raise SystemExit(f"{what} chưa chạy lên được. Xem nhật ký trong {LOGS}")


def run(args, log, cwd=APP):
    """Chạy một lệnh đến khi xong, ghi ra nhật ký."""
    with open(LOGS / log, "ab") as f:
        code = subprocess.run(args, cwd=cwd, env=child_env(), stdin=subprocess.DEVNULL,
                              stdout=f, stderr=f, creationflags=HIDDEN).returncode
    if code:
        raise SystemExit(f"Lỗi khi chạy {log} (mã {code}). Xem {LOGS / log}")


def spawn(args, log, cwd, env):
    with open(LOGS / log, "ab") as f:
        return subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=f, stderr=f, creationflags=HIDDEN).pid


def pg(*args):
    # pg_ctl giữ ống ra của tiến trình con, nên phải ghi ra file chứ không đọc trực tiếp.
    with open(LOGS / "pg_ctl.log", "ab") as f:
        return subprocess.run([PGBIN / "pg_ctl.exe", "-D", PGDATA, *args], stdin=subprocess.DEVNULL,
                              stdout=f, stderr=f, creationflags=HIDDEN).returncode


def ours():
    """Các tiến trình đã mở lần trước mà vẫn đúng là của MoonReel (số PID có thể bị dùng lại)."""
    try:
        saved = json.loads(PIDS.read_text())
    except (OSError, ValueError):
        return {}
    if not saved:
        return {}
    where = " or ".join(f"ProcessId={int(p)}" for p in saved.values())
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         f"Get-CimInstance Win32_Process -Filter '{where}' | ForEach-Object {{ \"$($_.ProcessId)|$($_.CommandLine)\" }}"],
        capture_output=True, text=True, errors="replace", creationflags=HIDDEN).stdout
    live = {int(l.split("|", 1)[0]) for l in out.splitlines()
            if "|" in l and str(ROOT).lower() in l.lower()}
    return {k: p for k, p in saved.items() if p in live}


def setup():
    """Chỉ làm lần đầu: mật khẩu riêng, cơ sở dữ liệu, bản dựng của trang web."""
    LOGS.mkdir(parents=True, exist_ok=True)
    if not ENV.exists():
        ENV.write_text("\n".join([
            f"DATABASE_URL=postgres://moonreel:{secrets.token_hex(16)}@127.0.0.1:5434/moonreel",
            f"MUSE2API_KEY={secrets.token_hex(32)}",
            "MUSE2API_BASE_URL=http://127.0.0.1:18610",
            "MUSE_CONCURRENCY=1",
            f"STORAGE_DIR={(DATA / 'storage').as_posix()}",
            f"NICHES_DIR={(DATA / 'niches').as_posix()}",
            f"PYTHON_BIN={(ROOT / 'analyzer-venv/Scripts/python.exe').as_posix()}",
            "",
        ]), encoding="utf-8")
    if not (PGDATA / "PG_VERSION").exists():
        print("  Tạo cơ sở dữ liệu…", flush=True)
        pw = DATA / "pw.tmp"
        pw.write_text(read_env()["DATABASE_URL"].split(":")[2].split("@")[0])
        try:
            run([PGBIN / "initdb.exe", "-D", PGDATA, "-U", "moonreel", f"--pwfile={pw}",
                 "-A", "scram-sha-256", "-E", "UTF8", "--locale=C"], "initdb.log", ROOT)
        finally:
            pw.unlink(missing_ok=True)


def start_db():
    if pg("status") == 0:
        return
    if pg("-w", "-t", "60", "-l", LOGS / "postgres.log",
          "-o", "-p 5434 -c listen_addresses=127.0.0.1 -c shared_buffers=64MB -c max_connections=40", "start"):
        raise SystemExit(f"Cơ sở dữ liệu không mở được. Xem {LOGS / 'postgres.log'}")


def prepare():
    node = shutil.which("node")
    done = DATA / "da-chuan-bi"
    if not done.exists():
        print("  Tạo bảng và dữ liệu mẫu…", flush=True)
        run([node, "-e", "const{Client}=require('pg');(async()=>{const u=new URL(process.env.DATABASE_URL);"
             "u.pathname='/postgres';const c=new Client({connectionString:u.href});await c.connect();"
             "const r=await c.query(\"select 1 from pg_database where datname='moonreel'\");"
             "if(!r.rowCount)await c.query('create database moonreel');await c.end()})()"
             ".catch(e=>{console.error(e);process.exit(1)})"], "chuan-bi.log")
        run([node, "node_modules/drizzle-kit/bin.cjs", "push"], "chuan-bi.log")
        run([node, "node_modules/tsx/dist/cli.mjs", "scripts/seed.ts"], "chuan-bi.log")
        done.write_text("ok")
    if not (APP / ".next" / "BUILD_ID").exists():
        print("  Dựng trang web, mất vài phút…", flush=True)
        run([node, "node_modules/next/dist/bin/next", "build"], "dung-web.log")
    return node


def start(browser=True):
    print("Đang mở MoonReel…", flush=True)
    setup()
    start_db()
    node = prepare()
    pids = ours()
    env = child_env()
    if "bridge" not in pids:
        home = DATA / "muse2api"
        home.mkdir(exist_ok=True)
        pids["bridge"] = spawn(
            [BRIDGE / ".venv/Scripts/python.exe", "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "18610"],
            "cau-noi-muse.log", BRIDGE,
            dict(env, MUSE2API_HOME=str(home), MUSE2API_HOST="127.0.0.1", MUSE2API_EXTRA_PATH="",
                 MUSE2API_PROFILE_ROOT=str(DATA / "muse-chrome"),
                 MUSE2API_UPDATER_ENABLED="0", MUSE2API_ALLOW_WEB_PUSH="0"))
    if "web" not in pids:
        pids["web"] = spawn([node, APP / "node_modules/next/dist/bin/next", "start", "-H", "127.0.0.1", "-p", "3100"],
                            "web.log", APP, dict(env, NODE_ENV="production"))
    if "worker" not in pids:
        pids["worker"] = spawn([node, APP / "node_modules/tsx/dist/cli.mjs", "src/worker/index.ts"],
                               "xu-ly-nen.log", APP, dict(env, NODE_ENV="production"))
    PIDS.write_text(json.dumps(pids))
    wait("Cầu nối Muse", lambda: ok("http://127.0.0.1:18610/healthz"), 90)
    wait("Trang web", lambda: ok(WEB + "/", 20), 120)
    missing = set(pids) - set(ours())
    if missing:
        raise SystemExit(f"Phần {', '.join(sorted(missing))} vừa mở đã tắt. Xem nhật ký trong {LOGS}")
    print(f"Xong. MoonReel ở {WEB}\nCửa sổ này đóng được. Khi không dùng nữa, bấm đúp 3-TAT-MOONREEL để nhẹ máy.")
    if browser:
        webbrowser.open(WEB)


def stop():
    print("Đang tắt MoonReel…", flush=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    for pid in ours().values():
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=HIDDEN)
    PIDS.unlink(missing_ok=True)
    if (PGDATA / "PG_VERSION").exists() and pg("status") == 0:
        pg("-w", "-m", "fast", "stop")
    print("Đã tắt. Video và dữ liệu vẫn được giữ.")


def connect():
    if not ok("http://127.0.0.1:18610/healthz"):
        start(browser=False)
    webbrowser.open("http://127.0.0.1:18610/admin#proxy?key=" + read_env()["MUSE2API_KEY"])
    print("Đã mở Quản lý Proxy. Chọn hồ sơ, Test proxy rồi mở Chrome đăng nhập qua proxy.\n"
          "Đăng nhập xong, giữ Chrome mở và bấm Lưu phiên trong trang quản trị.")


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "start"
    if what == "stop":
        stop()
    elif what == "connect":
        connect()
    else:
        start(browser="--no-browser" not in sys.argv)
