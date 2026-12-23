from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

_SWP_NOSIZE = 0x0001
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWCP_DONOTROUND = 1
_DWMWCP_ROUND = 2
_WINDOW_TITLE = "研数 AI · 考研数学定制学习系统"
_SINGLE_INSTANCE_MUTEX = "Local\\YaoshuAI_Desktop_SingleInstance_Mutex"
_ERROR_ALREADY_EXISTS = 183
_SW_RESTORE = 9


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _log_path() -> Path:
    data_dir = _app_base_dir() / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "app.log"


def _setup_windowed_stdio(log_file: Path) -> None:
    """PyInstaller --windowed 下 stdout/stderr 为 None，避免 uvicorn/库调用 isatty 崩溃。"""
    if sys.stdout is None or sys.stderr is None:
        fh = open(log_file, "a", encoding="utf-8", errors="replace", buffering=1)
        if sys.stdout is None:
            sys.stdout = fh
        if sys.stderr is None:
            sys.stderr = fh
    else:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                try:
                    stream.reconfigure(encoding="utf-8", errors="replace")
                except Exception:
                    pass


def _show_error_dialog(title: str, message: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    try:
        sys.stderr.write(f"\n[{title}] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _enable_dpi_awareness() -> None:
    """在计算窗口几何前提前启用 Per-Monitor DPI v2，避免逻辑与物理像素基准不一致。"""
    if os.name != "nt":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def _acquire_single_instance_mutex() -> tuple[int | None, bool]:
    """返回 (mutex_handle, already_running)。若已有实例运行则唤醒原窗口。"""
    if os.name != "nt":
        return None, False
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = ctypes.wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, _SINGLE_INSTANCE_MUTEX)
        if not handle:
            return None, False
        already = int(kernel32.GetLastError()) == _ERROR_ALREADY_EXISTS
        if already:
            try:
                hwnd = ctypes.windll.user32.FindWindowW(None, _WINDOW_TITLE)
                if hwnd:
                    ctypes.windll.user32.ShowWindow(hwnd, _SW_RESTORE)
                    ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
            kernel32.CloseHandle(handle)
            return None, True
        return int(handle), False
    except Exception:
        return None, False


def _release_single_instance_mutex(handle: int | None) -> None:
    if os.name != "nt" or not handle:
        return
    try:
        ctypes.windll.kernel32.CloseHandle(ctypes.wintypes.HANDLE(handle))
    except Exception:
        pass


def _set_dwm_corner(hwnd: int, round_corners: bool) -> None:
    if os.name != "nt" or not hwnd:
        return
    try:
        pref = ctypes.c_int(_DWMWCP_ROUND if round_corners else _DWMWCP_DONOTROUND)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            ctypes.wintypes.HWND(hwnd),
            _DWMWA_WINDOW_CORNER_PREFERENCE,
            ctypes.byref(pref),
            ctypes.sizeof(pref),
        )
    except Exception:
        pass


def _get_cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rc = _RECT()
    ctypes.windll.user32.GetWindowRect(ctypes.wintypes.HWND(hwnd), ctypes.byref(rc))
    return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)


def _set_window_pos(hwnd: int, x: int, y: int, w: int, h: int, move_only: bool = False) -> None:
    if os.name != "nt" or not hwnd:
        return
    flags = _SWP_NOZORDER | _SWP_NOACTIVATE
    if move_only:
        flags |= _SWP_NOSIZE
    ctypes.windll.user32.SetWindowPos(
        ctypes.wintypes.HWND(hwnd),
        None,
        int(x),
        int(y),
        int(w),
        int(h),
        flags,
    )


class DesktopWindowApi:
    """暴露给前端苹果风标题栏的原生窗口控制 API（前缀 _ 属性不暴露给 JS）。"""

    def __init__(self, log_file: Path) -> None:
        self._window = None
        self._log_file = log_file
        self._is_maximized = False
        self._saved_bounds = None
        self._drag_ctx = None

    def _attach(self, window: object) -> None:
        self._window = window

    def _get_form_and_hwnd(self) -> tuple[object | None, int]:
        win = self._window
        if win is None:
            return None, 0
        form = getattr(win, "native", None)
        if form is None:
            return None, 0
        try:
            # 64 位 Windows 上 HWND 可能超过有符号 32 位范围，必须使用 ToInt64()
            return form, int(form.Handle.ToInt64())
        except Exception:
            try:
                return form, int(form.Handle.ToInt32())
            except Exception:
                return form, 0

    def minimize(self) -> dict[str, bool]:
        if self._window is not None:
            self._window.minimize()
        return {"ok": True}

    def close(self) -> dict[str, bool]:
        if self._window is not None:
            self._window.destroy()
        return {"ok": True}

    def toggle_maximize(self) -> dict[str, bool]:
        form, hwnd = self._get_form_and_hwnd()
        if form is None:
            return {"maximized": self._is_maximized}

        result = [self._is_maximized]

        def _do_toggle() -> None:
            try:
                import System.Windows.Forms as WinForms  # type: ignore[import-not-found]
                from System import Drawing  # type: ignore[import-not-found]

                if not self._is_maximized:
                    self._saved_bounds = (
                        int(form.Location.X),
                        int(form.Location.Y),
                        int(form.Size.Width),
                        int(form.Size.Height),
                    )
                    area = WinForms.Screen.FromControl(form).WorkingArea
                    form.Location = Drawing.Point(area.X, area.Y)
                    form.Size = Drawing.Size(area.Width, area.Height)
                    self._is_maximized = True
                    _set_dwm_corner(hwnd, round_corners=False)
                else:
                    if self._saved_bounds is not None:
                        x, y, w, h = self._saved_bounds
                        form.Location = Drawing.Point(x, y)
                        form.Size = Drawing.Size(w, h)
                    self._is_maximized = False
                    _set_dwm_corner(hwnd, round_corners=True)
                result[0] = self._is_maximized
            except Exception:
                _log_line(self._log_file, f"toggle_maximize failed:\n{traceback.format_exc()}")

        try:
            if form.InvokeRequired:
                from System import Action  # type: ignore[import-not-found]

                form.Invoke(Action(_do_toggle))
            else:
                _do_toggle()
        except Exception:
            _log_line(self._log_file, f"form.Invoke failed:\n{traceback.format_exc()}")

        return {"maximized": result[0]}

    def _get_min_size(self, form: object) -> tuple[int, int]:
        try:
            return max(400, int(form.MinimumSize.Width)), max(300, int(form.MinimumSize.Height))
        except Exception:
            return 780, 540

    def begin_move(self) -> dict[str, object]:
        form, hwnd = self._get_form_and_hwnd()
        if not hwnd or form is None:
            return {"ok": False}

        cx, cy = _get_cursor_pos()
        if self._is_maximized:
            # 最大化状态下开始拖动时，按比例还原到鼠标下方并恢复圆角
            def _restore_for_drag() -> None:
                try:
                    import System.Windows.Forms as WinForms  # type: ignore[import-not-found]
                    from System import Drawing  # type: ignore[import-not-found]

                    l0, t0, r0, b0 = _get_window_rect(hwnd)
                    old_w = max(1, r0 - l0)
                    ratio = max(0.1, min(0.9, (cx - l0) / old_w))
                    if self._saved_bounds is not None:
                        _, _, nw, nh = self._saved_bounds
                    else:
                        nw, nh = 1220, 725
                    screen_area = WinForms.Screen.FromPoint(Drawing.Point(cx, cy)).WorkingArea
                    new_x = int(cx - nw * ratio)
                    new_y = max(int(screen_area.Y), int(cy - 18))
                    form.Location = Drawing.Point(new_x, new_y)
                    form.Size = Drawing.Size(int(nw), int(nh))
                    self._is_maximized = False
                    _set_dwm_corner(hwnd, round_corners=True)
                except Exception:
                    _log_line(self._log_file, f"restore_for_drag failed:\n{traceback.format_exc()}")

            try:
                if form.InvokeRequired:
                    from System import Action  # type: ignore[import-not-found]

                    form.Invoke(Action(_restore_for_drag))
                else:
                    _restore_for_drag()
            except Exception:
                _log_line(self._log_file, f"form.Invoke restore failed:\n{traceback.format_exc()}")

        l, t, r, b = _get_window_rect(hwnd)
        min_w, min_h = self._get_min_size(form)
        self._drag_ctx = ("move", "", cx, cy, l, t, r, b, min_w, min_h)
        return {"ok": True, "maximized": self._is_maximized}

    def step_move(self) -> dict[str, bool]:
        ctx = self._drag_ctx
        if not ctx or ctx[0] != "move":
            return {"ok": False}
        _, hwnd = self._get_form_and_hwnd()
        if not hwnd:
            return {"ok": False}
        _, _, cx0, cy0, l, t, _, _, _, _ = ctx
        cx, cy = _get_cursor_pos()
        _set_window_pos(hwnd, l + (cx - cx0), t + (cy - cy0), 0, 0, move_only=True)
        return {"ok": True}

    def begin_resize(self, edge: str) -> dict[str, bool]:
        if self._is_maximized:
            return {"ok": False}
        edge_clean = str(edge).lower()
        if not edge_clean or any(ch not in "nsew" for ch in edge_clean):
            return {"ok": False}
        form, hwnd = self._get_form_and_hwnd()
        if not hwnd or form is None:
            return {"ok": False}
        cx, cy = _get_cursor_pos()
        l, t, r, b = _get_window_rect(hwnd)
        min_w, min_h = self._get_min_size(form)
        self._drag_ctx = ("resize", edge_clean, cx, cy, l, t, r, b, min_w, min_h)
        return {"ok": True}

    def step_resize(self) -> dict[str, bool]:
        ctx = self._drag_ctx
        if not ctx or ctx[0] != "resize":
            return {"ok": False}
        _, hwnd = self._get_form_and_hwnd()
        if not hwnd:
            return {"ok": False}
        _, edge, cx0, cy0, l, t, r, b, min_w, min_h = ctx
        cx, cy = _get_cursor_pos()
        dx = cx - cx0
        dy = cy - cy0

        new_l, new_t, new_r, new_b = l, t, r, b
        if "e" in edge:
            new_r = max(new_l + min_w, r + dx)
        if "s" in edge:
            new_b = max(new_t + min_h, b + dy)
        if "w" in edge:
            new_l = min(new_r - min_w, l + dx)
        if "n" in edge:
            new_t = min(new_b - min_h, t + dy)

        _set_window_pos(hwnd, new_l, new_t, new_r - new_l, new_b - new_t, move_only=False)
        return {"ok": True}

    def end_window_action(self) -> dict[str, bool]:
        self._drag_ctx = None
        return {"ok": True}


def _find_free_port(host: str, preferred: int = 18321, span: int = 100) -> int:
    for port in range(preferred, preferred + span + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _wait_for_server(base_url: str, timeout_s: float = 20.0) -> bool:
    health_url = base_url.rstrip("/") + "/api/health"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def _run_smoke_test(base_url: str, out_path: str | None) -> int:
    checks: dict[str, dict[str, object]] = {}
    ok_all = True
    targets = [
        ("health", "GET", "/api/health"),
        ("index", "GET", "/"),
        ("katex_css", "GET", "/vendor/katex/katex.min.css"),
        ("map", "GET", "/api/map"),
        ("models", "POST", "/api/settings/models"),
    ]
    for name, method, path in targets:
        url = base_url.rstrip("/") + path
        req = urllib.request.Request(
            url,
            data=b"{}" if method == "POST" else None,
            headers={"Content-Type": "application/json"} if method == "POST" else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                entry: dict[str, object] = {"status": resp.status, "bytes": len(body)}
                if name in ("health", "map"):
                    entry["json"] = json.loads(body)
                elif name == "models":
                    parsed = json.loads(body)
                    models = parsed.get("models", [])
                    entry["model_count"] = len(models)
                checks[name] = entry
        except Exception as err:
            ok_all = False
            checks[name] = {"error": str(err)}

    core_ok = all("error" not in checks[k] for k in ("health", "index", "katex_css", "map"))
    result = {
        "ok": core_ok,
        "all_ok": ok_all,
        "frozen": bool(getattr(sys, "frozen", False)),
        "base_url": base_url,
        "checks": checks,
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if out_path:
        Path(out_path).write_text(text, encoding="utf-8")
    else:
        print(text, flush=True)
    return 0 if core_ok else 1


def _start_backend_thread(host: str, port: int) -> tuple[object, threading.Thread, dict[str, BaseException]]:
    import uvicorn
    from backend.main import app

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        reload=False,
        log_config=None,
        access_log=False,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    error_box: dict[str, BaseException] = {}

    def _run() -> None:
        try:
            server.run()
        except BaseException as exc:  # pragma: no cover
            error_box["error"] = exc

    thread = threading.Thread(target=_run, name="yaoshu-backend", daemon=True)
    thread.start()
    return server, thread, error_box


def _stop_backend(server: object, thread: threading.Thread) -> None:
    try:
        setattr(server, "should_exit", True)
        thread.join(timeout=2.0)
    except Exception:
        pass


def _log_line(log_file: Path, text: str) -> None:
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(f"[{ts}] {text}\n")
    except Exception:
        pass


def _get_work_area() -> tuple[int, int, int, int]:
    """返回主屏物理像素 WorkingArea (left, top, right, bottom)。"""
    if os.name == "nt":
        try:
            rc = _RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
                return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
        except Exception:
            pass
    return 0, 0, 1920, 1080


def _compute_initial_geometry() -> tuple[int, int, int, int]:
    """根据当前屏幕物理工作区与 DPI 缩放计算舒适的逻辑窗口尺寸与居中坐标。"""
    wa_l, wa_t, wa_r, wa_b = _get_work_area()
    wa_w = max(800, wa_r - wa_l)
    wa_h = max(600, wa_b - wa_t)
    scale = 1.0
    if os.name == "nt":
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem())
            if dpi >= 96:
                scale = dpi / 96.0
        except Exception:
            scale = 1.0

    work_w = wa_w / scale
    work_h = wa_h / scale
    init_w = max(840, min(1220, int(work_w * 0.82)))
    init_h = max(580, min(760, int(work_h * 0.84)))
    init_x = int(wa_l / scale + (work_w - init_w) / 2)
    init_y = int(wa_t / scale + (work_h - init_h) / 2)
    return init_w, init_h, init_x, init_y


def _clamp_window_to_work_area(hwnd: int) -> None:
    """在窗口显示后校验物理矩形是否完全位于 WorkingArea 内，若越界则居中钳制。"""
    if os.name != "nt" or not hwnd:
        return
    try:
        wa_l, wa_t, wa_r, wa_b = _get_work_area()
        wa_w = max(400, wa_r - wa_l)
        wa_h = max(300, wa_b - wa_t)
        l, t, r, b = _get_window_rect(hwnd)
        w, h = r - l, b - t
        max_w = int(wa_w * 0.94)
        max_h = int(wa_h * 0.94)
        new_w = min(w, max_w)
        new_h = min(h, max_h)
        need_fix = (
            l < wa_l
            or t < wa_t
            or r > wa_r
            or b > wa_b
            or new_w != w
            or new_h != h
        )
        if need_fix:
            new_x = wa_l + max(0, (wa_w - new_w) // 2)
            new_y = wa_t + max(0, (wa_h - new_h) // 2)
            _set_window_pos(hwnd, new_x, new_y, new_w, new_h, move_only=False)
    except Exception:
        pass


def _resolve_initial_bg() -> str:
    try:
        from backend.user_settings import get_public_settings

        theme = str(get_public_settings().get("theme", "light")).lower()
        return "#0b1220" if theme == "dark" else "#eaf0f7"
    except Exception:
        return "#eaf0f7"


def main() -> None:
    parser = argparse.ArgumentParser(description="研数 AI · 独立桌面客户端")
    parser.add_argument("--host", default="127.0.0.1", help="内置服务监听地址")
    parser.add_argument("--port", type=int, default=18321, help="内置服务首选端口")
    parser.add_argument("--smoke-test", action="store_true", help="无头自检模式")
    parser.add_argument("--smoke-out", default=None, help="自检 JSON 输出路径")
    args = parser.parse_args()

    log_file = _log_path()
    _setup_windowed_stdio(log_file)
    _log_line(log_file, f"Starting 研数 AI (frozen={getattr(sys, 'frozen', False)}, smoke={args.smoke_test})")

    mutex_handle: int | None = None
    if not args.smoke_test:
        mutex_handle, already_running = _acquire_single_instance_mutex()
        if already_running:
            _log_line(log_file, "Another instance is already running; brought existing window to front and exited.")
            return
        _enable_dpi_awareness()

    server = None
    thread = None
    try:
        port = _find_free_port(args.host, args.port)
        url = f"http://{args.host}:{port}"

        server, thread, error_box = _start_backend_thread(args.host, port)
        if not _wait_for_server(url, timeout_s=20.0):
            err = error_box.get("error")
            raise RuntimeError(f"内置服务启动超时: {err or '未响应 /api/health'}")

        if args.smoke_test:
            code = _run_smoke_test(url, args.smoke_out)
            _log_line(log_file, f"Smoke test finished with exit code {code}")
            raise SystemExit(code)

        import webview
        from backend.config import SETTINGS

        storage_dir = SETTINGS.data_dir / "webview_cache"
        storage_dir.mkdir(parents=True, exist_ok=True)

        bg_color = _resolve_initial_bg()
        init_w, init_h, init_x, init_y = _compute_initial_geometry()
        api = DesktopWindowApi(log_file)

        window = webview.create_window(
            title=_WINDOW_TITLE,
            url=url,
            width=init_w,
            height=init_h,
            x=init_x,
            y=init_y,
            min_size=(780, 540),
            resizable=True,
            frameless=True,
            easy_drag=False,
            shadow=True,
            background_color=bg_color,
            text_select=True,
            js_api=api,
        )
        api._attach(window)

        def _ensure_external_drop() -> None:
            try:
                gui_obj = getattr(window, "gui", None)
                bv = getattr(gui_obj, "BrowserView", None)
                instances = getattr(bv, "instances", {}) if bv is not None else {}
                inst = instances.get(getattr(window, "uid", None))
                wv_ctrl = getattr(inst, "webview", None) if inst is not None else None
                if wv_ctrl is None:
                    form = getattr(window, "native", None)
                    if form is not None:
                        for ctrl in form.Controls:
                            if hasattr(ctrl, "AllowExternalDrop"):
                                wv_ctrl = ctrl
                                break
                if wv_ctrl is not None and hasattr(wv_ctrl, "AllowExternalDrop"):
                    wv_ctrl.AllowExternalDrop = True
                    _log_line(log_file, "Enabled WebView2 AllowExternalDrop=True")
            except Exception:
                _log_line(log_file, f"enable AllowExternalDrop failed:\n{traceback.format_exc()}")

        def _on_shown() -> None:
            _, hwnd = api._get_form_and_hwnd()
            _set_dwm_corner(hwnd, round_corners=True)
            _clamp_window_to_work_area(hwnd)
            _ensure_external_drop()

        def _on_loaded() -> None:
            try:
                window.evaluate_js(
                    "window.__YSC_DESKTOP__ = true; document.documentElement.classList.add('is-desktop');"
                )
            except Exception:
                pass

        window.events.shown += _on_shown
        window.events.loaded += _on_loaded

        _log_line(
            log_file,
            f"Opening frameless macOS-style desktop window at {url} "
            f"(bg={bg_color}, init={init_w}x{init_h}@{init_x},{init_y})",
        )
        webview.start(
            gui="edgechromium",
            private_mode=False,
            storage_path=str(storage_dir),
            user_agent="YaoshuDesktop/1.0",
        )
        _log_line(log_file, "Desktop window closed cleanly.")
    except SystemExit:
        raise
    except Exception:
        tb = traceback.format_exc()
        _log_line(log_file, f"FATAL:\n{tb}")
        if args.smoke_test:
            if args.smoke_out:
                Path(args.smoke_out).write_text(json.dumps({"ok": False, "error": tb}, ensure_ascii=False), encoding="utf-8")
            raise SystemExit(1)
        _show_error_dialog("研数 AI 启动失败", f"程序启动出现异常，详情已写入：\n{log_file}")
        raise SystemExit(1)
    finally:
        if server is not None and thread is not None:
            _stop_backend(server, thread)
        _release_single_instance_mutex(mutex_handle)


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    main()
