"""桌面窗口版：在 cmd 里敲一条命令，弹出独立的应用窗口（Vue 前台）。

    python app_window.py            # 默认：Vue 前台（api.py 8600 + serve_web.py 8787）
    python app_window.py --legacy   # 旧版：Streamlit 界面（8501）

它做这几件事：
    1. 后台拉起 api.py（接口）和 serve_web.py（托管 web/dist 并代理 /api）
    2. 立刻用内联 HTML 建窗口并显示启动画面（约 1 秒就能看到窗口）
    3. 服务就绪后把窗口导航到真实地址，首屏画完再淡出品牌遮罩

关闭窗口时后台服务一起退出。已在运行的实例会直接复用。
"""

from __future__ import annotations

import atexit
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from src.term import bold, dim, green, hr, red, set_color, setup_console, yellow

BASE_DIR = Path(__file__).resolve().parent
APP_FILE = BASE_DIR / "app.py"
API_FILE = BASE_DIR / "api.py"
WEB_FILE = BASE_DIR / "serve_web.py"
DIST_INDEX = BASE_DIR / "web" / "dist" / "index.html"
LOG_DIR = BASE_DIR / "data" / "logs"
LOG_FILE = LOG_DIR / "window.log"
ICON_FILE = BASE_DIR / "assets" / "app.ico"

# 新版：接口 8600，静态托管 8787；旧版 Streamlit 走 8501
API_PORT = 8600
WEB_PORTS = (8787, 8788, 8791)
CANDIDATE_PORTS = (8501, 8502, 8503, 8511)
START_TIMEOUT = 120
RENDER_TIMEOUT = 25  # 等界面渲染出来的上限，超时也只影响提示文案，窗口早已可见
VEIL_TIMEOUT = 12  # 品牌遮罩最多盖这么久，之后无论是否画完都露出界面
WINDOW_TITLE = "MyRAG AI · 知识库问答"
WINDOW_WIDTH, WINDOW_HEIGHT = 1360, 900
WINDOW_MIN_SIZE = (960, 640)

# 启动遮罩：窗口一创建就先显示这块深色画面，服务就绪后再换成真正的界面。
# 之前是「窗口先隐藏、等界面画完再显示」，WebView2 冷启动 + Streamlit 首屏
# 要 6~9 秒，用户看到的就是「敲了命令半天没窗口」。
_SPLASH_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MyRAG AI</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body {
    display: flex; align-items: center; justify-content: center;
    background: #08090D; color: #F5F7FA;
    font-family: "PingFang SC", "Microsoft YaHei", "Segoe UI", system-ui, sans-serif;
    -webkit-font-smoothing: antialiased; overflow: hidden;
  }
  /* 深空底：暖橙 + 冷蓝两团极淡的光雾 */
  body::before {
    content: ""; position: fixed; inset: -20% -10%;
    background:
      radial-gradient(38% 30% at 22% 26%, rgba(255,146,60,.16), transparent 70%),
      radial-gradient(42% 34% at 78% 74%, rgba(96,132,255,.14), transparent 72%),
      radial-gradient(30% 26% at 62% 18%, rgba(255,92,180,.08), transparent 70%);
    filter: blur(2px); pointer-events: none;
  }
  .wrap { position: relative; text-align: center; padding: 24px; }
  .mark {
    width: 62px; height: 62px; margin: 0 auto 20px; border-radius: 18px;
    display: grid; place-items: center;
    background: linear-gradient(160deg, #FFB454, #FF6B6B 55%, #A46BFF);
    box-shadow: 0 0 0 1px rgba(255,255,255,.12), 0 18px 50px -18px rgba(255,140,80,.55);
  }
  .mark svg { width: 30px; height: 30px; }
  h1 { font-size: 19px; font-weight: 600; letter-spacing: .3px; margin: 0 0 8px; }
  p { margin: 0; font-size: 13px; line-height: 1.7; color: #9BA3B2; }
  .dots::after {
    content: ""; animation: dots 1.4s steps(4, end) infinite;
  }
  @keyframes dots {
    0% { content: ""; } 25% { content: "."; }
    50% { content: ".."; } 75% { content: "..."; }
  }
  .bar {
    width: 168px; height: 3px; margin: 22px auto 0; border-radius: 3px;
    background: rgba(255,255,255,.16); overflow: hidden;
  }
  .bar i {
    display: block; width: 46%; height: 100%; border-radius: 3px;
    background: linear-gradient(90deg, transparent, #FFC071, transparent);
    box-shadow: 0 0 10px rgba(255,180,84,.55);
    animation: slide 1.5s cubic-bezier(.4,0,.2,1) infinite;
  }
  @keyframes slide { from { transform: translateX(-110%); } to { transform: translateX(360%); } }
  .fail { max-width: 460px; margin: 18px auto 0; font-size: 12.5px;
          line-height: 1.8; color: #FF9E9E; white-space: pre-line; }
  .hint { margin-top: 14px; font-size: 12px; color: #6B7280; }
  @media (prefers-reduced-motion: reduce) {
    .dots::after { animation: none; content: "..."; }
    .bar i { animation: none; width: 100%; opacity: .35; }
  }
</style></head>
<body>
  <div class="wrap">
    <div class="mark" aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="#15181F" stroke-width="2"
           stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3v18M3 12h18M5.6 5.6l12.8 12.8M18.4 5.6L5.6 18.4"/>
      </svg>
    </div>
    <h1>MyRAG AI</h1>
    <p id="step">正在启动本地服务<span class="dots"></span></p>
    <div class="bar"><i></i></div>
    <div class="hint" id="hint">首次启动需要加载检索组件，通常几秒钟</div>
    <div class="fail" id="fail" hidden></div>
  </div>
<script>
  window.__mxStep = function (msg) {
    var el = document.getElementById("step");
    if (el) { el.textContent = msg; }
  };
  window.__mxHint = function (msg) {
    var el = document.getElementById("hint");
    if (el) { el.textContent = msg; }
  };
  window.__mxFail = function (msg) {
    var el = document.getElementById("fail");
    if (el) { el.hidden = false; el.textContent = msg; }
    var s = document.getElementById("step");
    if (s) { s.textContent = "启动失败"; }
    var h = document.getElementById("hint");
    if (h) { h.textContent = ""; }
  };
</script>
</body></html>
"""

# 切换到真实地址后，Streamlit 会先给一屏灰色骨架再出内容。
# 这里在页面里盖一层同样的品牌画面，等首屏画完再淡出，视觉上是一次连续过渡，
# 而不是「遮罩消失 → 灰屏 → 界面」。有硬超时兜底，遮罩绝不会卡住界面。
_VEIL_JS = """
(function () {
  try {
    if (document.getElementById("mx-boot-veil")) { return true; }
    if (!document.body) { return false; }
    var veil = document.createElement("div");
    veil.id = "mx-boot-veil";
    veil.setAttribute("aria-hidden", "true");
    veil.style.cssText = "position:fixed;inset:0;z-index:2147483000;display:flex;" +
      "align-items:center;justify-content:center;flex-direction:column;" +
      "background:#08090D;color:#F5F7FA;transition:opacity .22s ease;" +
      "font-family:'PingFang SC','Microsoft YaHei','Segoe UI',system-ui,sans-serif;" +
      "-webkit-font-smoothing:antialiased;";
    veil.innerHTML =
      '<div style="width:62px;height:62px;border-radius:18px;display:grid;' +
      'place-items:center;margin-bottom:20px;background:linear-gradient(160deg,' +
      '#FFB454,#FF6B6B 55%,#A46BFF);box-shadow:0 0 0 1px rgba(255,255,255,.12),' +
      '0 18px 50px -18px rgba(255,140,80,.55);">' +
      '<svg viewBox="0 0 24 24" width="30" height="30" fill="none" stroke="#15181F" ' +
      'stroke-width="2" stroke-linecap="round"><path d="M12 3v18M3 12h18M5.6 5.6l12.8 ' +
      '12.8M18.4 5.6L5.6 18.4"/></svg></div>' +
      '<div style="font-size:19px;font-weight:600;letter-spacing:.3px;' +
      'margin-bottom:8px;">MyRAG AI</div>' +
      '<div style="font-size:13px;color:#9BA3B2;">正在加载界面...</div>' +
      '<div style="width:168px;height:3px;margin-top:22px;border-radius:3px;' +
      'background:rgba(255,255,255,.16);overflow:hidden;">' +
      '<div style="width:46%;height:100%;border-radius:3px;background:' +
      'linear-gradient(90deg,transparent,#FFC071,transparent);box-shadow:' +
      '0 0 10px rgba(255,180,84,.55);animation:' +
      'mxveil 1.5s cubic-bezier(.4,0,.2,1) infinite;"></div></div>';
    var style = document.createElement("style");
    style.textContent = "@keyframes mxveil{from{transform:translateX(-110%)}" +
      "to{transform:translateX(360%)}}" +
      "@media (prefers-reduced-motion: reduce){#mx-boot-veil *{animation:none!important}}";
    document.body.appendChild(style);
    document.body.appendChild(veil);
    return true;
  } catch (e) { return false; }
})()
"""

_REMOVE_VEIL_JS = """
(function () {
  try {
    var veil = document.getElementById("mx-boot-veil");
    if (veil) {
      veil.style.opacity = "0";
      setTimeout(function () { if (veil.parentNode) { veil.parentNode.removeChild(veil); } }, 240);
    }
    return true;
  } catch (e) { return false; }
})()
"""
_RENDERED_JS = """
(function () {
  try {
    var text = document.body ? document.body.innerText : "";
    // Vue 前台：三栏骨架挂上 + 有一屏文字就算画完
    if (document.querySelector(".shell .work .side")) {
      return text.length > 60;
    }
    // 旧版 Streamlit
    var container = document.querySelector('[data-testid="stAppViewContainer"]');
    var painted =
      !!container && text.length > 200 && text.indexOf("MyRAG AI") >= 0;
    var login =
      text.indexOf("请登录后使用") >= 0 &&
      !!document.querySelector('[data-testid="stFormSubmitButton"]');
    var workspace =
      !!document.querySelector('[data-testid="stFileUploaderDropzone"]') &&
      !!document.querySelector('[data-testid="stChatInput"]');
    return painted || login || workspace;
  } catch (e) {
    return false;
  }
})()
"""

# 降级用：Edge 的「应用模式」窗口没有地址栏和标签页
EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)


# ---------------------------------------------------------------------------
# 服务进程
# ---------------------------------------------------------------------------


def _http_ok(url: str, want: bytes | None = None, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            return True if want is None else resp.read().strip() == want
    except Exception:
        return False


def _api_ready(timeout: float = 1.0) -> bool:
    """api.py 的就绪探针（/health 返回 200 即算起）。"""
    return _http_ok(f"http://127.0.0.1:{API_PORT}/health", timeout=timeout)


def _web_ready(port: int, timeout: float = 1.0) -> bool:
    """serve_web.py 的就绪探针：首页能返回 HTML 就说明静态托管起来了。"""
    return _http_ok(f"http://127.0.0.1:{port}/", timeout=timeout)


def _streamlit_ready(port: int, timeout: float = 1.0) -> bool:
    """旧版 Streamlit 的就绪探针。"""
    return _http_ok(f"http://127.0.0.1:{port}/_stcore/health", want=b"ok", timeout=timeout)


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_web_port() -> tuple[int, bool]:
    """返回 (端口, 是否已在运行)。已在跑的静态托管直接复用。"""
    for port in WEB_PORTS:
        if _web_ready(port):
            return port, True
        if _port_free(port):
            return port, False

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1], False


def _pick_streamlit_port(preferred: int | None = None) -> tuple[int, bool]:
    candidates = ([preferred] if preferred else []) + list(CANDIDATE_PORTS)
    for port in candidates:
        if _streamlit_ready(port):
            return port, True
        if _port_free(port):
            return port, False

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1], False


def _spawn(command: list[str], log_name: str, env: dict | None = None) -> subprocess.Popen:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log = (LOG_DIR / log_name).open("w", encoding="utf-8")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    return subprocess.Popen(
        command,
        cwd=str(BASE_DIR),
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
        creationflags=flags,
    )


def _start_api() -> subprocess.Popen:
    """接口服务。Vue 前台没有登录页，所以强制关掉鉴权（等价 AUTH_ENABLED=false）。"""
    env = dict(os.environ)
    env["AUTH_ENABLED"] = "false"
    return _spawn([sys.executable, str(API_FILE)], "api.log", env=env)


def _start_web(port: int) -> subprocess.Popen:
    return _spawn([sys.executable, str(WEB_FILE), "--port", str(port)], "web.log")


def _start_streamlit(port: int) -> subprocess.Popen:
    return _spawn(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(APP_FILE),
            "--server.port",
            str(port),
            "--server.address",
            "127.0.0.1",
            "--server.headless",
            "true",  # 关键：否则 Streamlit 会自己弹浏览器
            "--server.fileWatcherType",
            "none",
            "--browser.gatherUsageStats",
            "false",
        ],
        "window.log",
    )


def _wait_ready(check, procs: list[subprocess.Popen], timeout: int = START_TIMEOUT, label: str = "服务") -> None:
    started = time.time()
    while time.time() - started < timeout:
        for proc in procs:
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(f"{label}进程启动后立即退出")
        if check():
            return
        time.sleep(0.25)
    raise RuntimeError(f"等待{label}就绪超过 {timeout} 秒")


def _stop_procs(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        if proc is None or proc.poll() is not None:
            continue
        try:
            if os.name == "nt":
                # /T 连子进程一起杀，避免残留 python 进程占着端口
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------


def _open_window(
    url: str,
    ready,
    procs: list[subprocess.Popen],
    reused: bool,
    label: str = "服务",
) -> bool:
    """建窗口 → 立刻显示启动遮罩 → 后台等服务就绪后换成真正的界面。

    窗口不再等界面画完才出现：遮罩本身是内联 HTML，WebView2 一启动就能画，
    用户敲完命令基本马上就看到窗口，剩下的等待只是遮罩里的进度文案。
    """
    try:
        import webview
    except ImportError:
        print(yellow("  未安装 pywebview，改用系统窗口模式"))
        return _open_edge_app(url)

    try:
        window = webview.create_window(
            WINDOW_TITLE,
            html=_SPLASH_HTML,
            width=WINDOW_WIDTH,
            height=WINDOW_HEIGHT,
            min_size=WINDOW_MIN_SIZE,
            background_color="#08090D",
        )

        def _boot() -> None:
            """pywebview 的 GUI 线程里跑：等就绪 → 加载真实地址 → 报就绪。"""
            try:
                if not reused:
                    window.evaluate_js('window.__mxStep("正在启动本地服务...")')
                    _wait_ready(ready, procs, label=label)
                    print(green("  ✓ 服务就绪"))
                    window.evaluate_js(
                        'window.__mxStep("正在加载界面...");'
                        'window.__mxHint("界面就绪后会自动切换，无需操作")'
                    )
            except Exception as exc:
                print(red(f"  × 启动失败：{exc}"))
                print(dim(f"  详细日志：{LOG_FILE}"))
                try:
                    window.evaluate_js(
                        "window.__mxFail(%r)" % f"{exc}\n\n日志：{LOG_FILE}"
                    )
                except Exception:
                    pass
                return

            try:
                window.load_url(url)
            except Exception as exc:
                print(red(f"  × 界面加载失败：{type(exc).__name__}: {exc}"))
                return

            # 导航后先盖住 Streamlit 的灰色骨架（页面可能还在加载，重试几次）
            deadline = time.time() + 8
            while time.time() < deadline:
                try:
                    if window.evaluate_js(_VEIL_JS):
                        break
                except Exception:
                    pass
                time.sleep(0.08)

            started = time.time()
            while time.time() - started < RENDER_TIMEOUT:
                try:
                    rendered = bool(window.evaluate_js(_RENDERED_JS))
                except Exception:
                    rendered = False
                if rendered:
                    try:
                        window.evaluate_js(_REMOVE_VEIL_JS)
                    except Exception:
                        pass
                    print(green(f"  ✓ 界面已就绪（{time.time() - started:.1f}s）"))
                    return
                # 遮罩只在「还没画完」时留着，且最长 VEIL_TIMEOUT 秒；
                # 宁可露出骨架，也不让品牌遮罩挡住已经可用的界面。
                if time.time() - started >= VEIL_TIMEOUT:
                    try:
                        window.evaluate_js(_REMOVE_VEIL_JS)
                    except Exception:
                        pass
                    break
                time.sleep(0.15)

        if ICON_FILE.exists():
            webview.start(_boot, icon=str(ICON_FILE))
        else:
            webview.start(_boot)
        return True
    except Exception as exc:
        print(red(f"  原生窗口启动失败：{type(exc).__name__}: {exc}"))
        return _open_edge_app(url)


def _open_edge_app(url: str) -> bool:
    """兜底：Edge 应用模式，没有地址栏，看起来仍是一个独立窗口。"""
    for raw in EDGE_CANDIDATES:
        exe = Path(raw)
        if not exe.exists():
            continue
        profile = BASE_DIR / "data" / ".window-profile"
        try:
            proc = subprocess.Popen(
                [
                    str(exe),
                    f"--app={url}",
                    f"--window-size={WINDOW_WIDTH},{WINDOW_HEIGHT}",
                    f"--user-data-dir={profile}",
                    "--no-first-run",
                ]
            )
        except Exception:
            continue
        proc.wait()
        return True
    return False


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def _banner() -> None:
    from src.config import LLM_MODEL

    print()
    print(bold("  MyRAG AI · 桌面窗口版"))
    print(hr())
    print(dim(f"  生成模型  {LLM_MODEL}"))
    print(dim("  服务日志  data\\logs\\"))
    print(hr())


def main() -> int:
    import argparse

    # 用错解释器时（系统 python 而非 .venv）自动切回项目环境
    from src.bootstrap import ensure_venv

    ensure_venv(BASE_DIR)

    from src.logging_setup import setup as setup_logging

    setup_logging()

    parser = argparse.ArgumentParser(
        prog="app_window.py",
        description="启动 MyRAG 桌面窗口（不打开浏览器）",
    )
    parser.add_argument("--port", type=int, help="旧版 Streamlit 端口（配合 --legacy 使用）")
    parser.add_argument("--self-test", action="store_true", help="只检查服务能否启动，不弹窗口")
    parser.add_argument("--no-color", action="store_true", help="关闭彩色输出")
    parser.add_argument(
        "--legacy",
        action="store_true",
        help="回退到旧的 Streamlit 前台（app.py，默认 8501）",
    )
    args = parser.parse_args()

    setup_console()
    if args.no_color:
        set_color(False)

    _banner()

    return _run_legacy(args) if args.legacy else _run_vue(args)


def _run_vue(args) -> int:
    """默认前台：Vue 构建产物（web/dist）+ api.py。"""
    if not DIST_INDEX.exists():
        print(red("  × 找不到前端构建产物 web/dist/index.html"))
        print(dim("      cd web && npm install && npm run build"))
        return 1

    web_port, web_live = _pick_web_port()
    url = f"http://127.0.0.1:{web_port}"
    procs: list[subprocess.Popen] = []

    api_live = _api_ready()
    if api_live:
        print(dim(f"  接口服务已在运行（端口 {API_PORT}），直接复用"))
    else:
        print(dim(f"  正在启动接口服务（端口 {API_PORT}）…"))
        procs.append(_start_api())

    if web_live:
        print(dim(f"  静态服务已在运行（端口 {web_port}），直接复用"))
    else:
        print(dim(f"  正在启动静态服务（端口 {web_port}）…"))
        procs.append(_start_web(web_port))

    if procs:
        atexit.register(_stop_procs, procs)

    reused = api_live and web_live

    if args.self_test:
        try:
            _wait_ready(_api_ready, procs, label="接口服务")
            _wait_ready(lambda: _web_ready(web_port), procs, label="静态服务")
            print(green("  ✓ 服务就绪"))
        except Exception as exc:
            print(red(f"  × 启动失败：{exc}"))
            _stop_procs(procs)
            return 1
        print(dim(f"  自检模式，服务地址 {url}"))
        _stop_procs(procs)
        return 0

    print(dim("  窗口会立即打开，界面就绪后自动切换（关闭窗口即退出）\n"))

    try:
        opened = _open_window(
            url,
            lambda: _api_ready() and _web_ready(web_port),
            procs,
            reused,
            label="界面服务",
        )
    finally:
        _stop_procs(procs)

    if not opened:
        print(yellow(f"  没有找到可用的窗口组件，请手动访问：{url}"))
        return 1

    print(dim("  已退出。"))
    return 0


def _run_legacy(args) -> int:
    """旧前台：streamlit run app.py。"""
    port, reused = _pick_streamlit_port(args.port)
    proc = None

    if reused:
        print(dim(f"  检测到已在运行的 Streamlit（端口 {port}），直接打开窗口"))
    else:
        print(dim(f"  正在启动 Streamlit（端口 {port}）…"))
        proc = _start_streamlit(port)
        atexit.register(_stop_procs, [proc])

    url = f"http://127.0.0.1:{port}"

    if args.self_test:
        try:
            _wait_ready(lambda: _streamlit_ready(port), [proc], label="服务")
            print(green("  ✓ 服务就绪"))
        except Exception as exc:
            print(red(f"  × 启动失败：{exc}"))
            print(dim(f"  详细日志：{LOG_FILE}"))
            _stop_procs([proc])
            return 1
        print(dim(f"  自检模式，服务地址 {url}"))
        _stop_procs([proc])
        return 0

    print(dim("  窗口会立即打开，界面就绪后自动切换（关闭窗口即退出）\n"))

    try:
        opened = _open_window(
            url, lambda: _streamlit_ready(port), [proc], reused, label="服务"
        )
    finally:
        _stop_procs([proc])

    if not opened:
        print(yellow(f"  没有找到可用的窗口组件，请手动访问：{url}"))
        return 1

    print(dim("  已退出。"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
