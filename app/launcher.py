# -*- coding: utf-8 -*-
"""飞鸟复刻 启动器: 单 exe 入口, 后台起本地服务, 然后用 app 模式窗口显示界面."""
import ctypes, glob, os, socket, subprocess, sys, time, urllib.request

APP_NAME = "飞鸟复刻"
CREATE_NO_WINDOW = 0x08000000


def root_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


ROOT = root_dir()
TMP = os.path.join(ROOT, "_tmp")
PORT_FILE = os.path.join(TMP, "port.txt")


LOG_PATH = None


def log(*a):
    try:
        line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + chr(10))
    except Exception:
        pass


def msg(text, title=APP_NAME):
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)
    except Exception:
        pass


def alive(port):
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/state" % port, timeout=1.2) as r:
            return r.status == 200
    except Exception:
        return False


def pick_port():
    for p in range(8765, 8865):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            s.close()
            return p
        except OSError:
            s.close()
    return 8765


def read_port():
    try:
        with open(PORT_FILE) as fh:
            p = int(fh.read().strip())
        return p if alive(p) else 0
    except Exception:
        return 0


def chrome_exe():
    pat = os.path.join(ROOT, "ms-playwright", "chromium-*", "chrome-win64", "chrome.exe")
    hits = sorted(glob.glob(pat))
    return hits[-1] if hits else ""


def main():
    global LOG_PATH
    os.makedirs(TMP, exist_ok=True)
    LOG_PATH = os.path.join(TMP, "launcher.log")
    try:
        open(LOG_PATH, "w").close()
    except OSError:
        pass
    log("=== start root=" + ROOT)
    started = False
    port = read_port()

    if not port:
        py = os.path.join(ROOT, "python", "python.exe")
        srv = os.path.join(ROOT, "app", "gui_server.py")
        if not os.path.isfile(py) or not os.path.isfile(srv):
            msg("找不到运行文件, 请确认压缩包完整解压:\n" + ROOT)
            return 1
        port = pick_port()
        try:
            os.remove(PORT_FILE)
        except OSError:
            pass
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["FLY_NO_BROWSER"] = "1"
        env["PLAYWRIGHT_BROWSERS_PATH"] = os.path.join(ROOT, "ms-playwright")
        env["TEMP"] = TMP
        env["TMP"] = TMP
        env["TMPDIR"] = TMP
        log("spawn server port=" + str(port))
        subprocess.Popen([py, srv, "--port", str(port)], cwd=ROOT, env=env,
                         creationflags=CREATE_NO_WINDOW,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        started = True
        log("waiting server")
        for _ in range(80):
            if alive(port):
                break
            time.sleep(0.35)
        else:
            log("server timeout")
            msg("本地服务启动失败。\n可改用 命令行工具\\0-环境自检.cmd 排查。")
            return 1

    url = "http://127.0.0.1:%d/" % port
    chrome = chrome_exe()
    if not chrome:
        import webbrowser
        webbrowser.open(url)
        msg("没有找到内置浏览器, 已用系统默认浏览器打开。\n关闭浏览器后服务仍在, 可用任务管理器结束 python。")
        return 0

    profile = os.path.join(TMP, "ui-profile")
    base = [chrome, "--app=" + url,
            "--user-data-dir=" + profile,
            "--window-size=1240,880",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter"]
    log("open window " + url)
    proc = subprocess.Popen(base, cwd=ROOT)
    time.sleep(2.5)
    if proc.poll() is not None:
        # 某些环境(虚拟机/受限沙箱)里必须关掉 chrome 沙箱才能起窗口
        log("retry with --no-sandbox, prev code=" + str(proc.returncode))
        proc = subprocess.Popen(base + ["--no-sandbox", "--disable-dev-shm-usage",
                                        "--disable-gpu"], cwd=ROOT)
    proc.wait()

    if started:
        try:
            with open(os.path.join(TMP, "srv.pid")) as fh:
                subprocess.run(["taskkill", "/F", "/PID", fh.read().strip()], capture_output=True)
        except Exception:
            pass
        for name in ("srv.pid", "port.txt"):
            try:
                os.remove(os.path.join(TMP, name))
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        msg("启动器异常:\n%s" % e)
        sys.exit(1)
