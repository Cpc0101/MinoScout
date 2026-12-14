#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
DIST = BUILD / "dist"
WORK = BUILD / "work"
NAME = "mino-scout"
PKG = "mino_scout"


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not reconfigure:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_configure_utf8_stdio()

COLLECT_ALL = ["adbutils", "uiautomator2", "playwright", "zeroconf", "certifi"]

EXTRA_HIDDEN = [
    "websockets", "websockets.client", "websockets.legacy",
    "PIL", "PIL.Image",
    "numpy",
    "pydantic", "pydantic.deprecated.decorator",
    "psutil",
    "wda",
    "encodings.idna",
]

EXCLUDES = [
    "torch", "torchvision", "transformers", "open_clip",
    "paddle", "paddleocr", "cv2", "onnxruntime", "ultralytics",
    "matplotlib", "scipy", "pandas", "IPython", "tkinter",
    "sqlalchemy",
    "fastapi", "uvicorn",
    "av", "imageio", "imageio_ffmpeg",
    "uiautomator2.screenrecord",
]

_ENTRY_SRC = '''\
# PyInstaller 入口。真正的实现在外挂的 app/mino_scout/cli.py。
import importlib
import os
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    _base = Path(sys.executable).resolve().parent
    _browsers = _base / "ms-playwright"
    if _browsers.is_dir():
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_browsers))
    # app 层是纯源码，与可执行文件同级。缺了就是安装/更新没落地完整，
    # 明确报错，别让它变成一句难认的 ModuleNotFoundError。
    _app = _base / "app"
    if not (_app / "mino_scout" / "cli.py").is_file():
        sys.stderr.write(
            "mino-scout: app layer missing at %s\\n"
            "The install is incomplete - reinstall from Mino Workbench.\\n" % _app
        )
        sys.exit(2)
    sys.path.insert(0, str(_app))

for _stream in (sys.stdout, sys.stderr):
    _reconfigure = getattr(_stream, "reconfigure", None)
    if not _reconfigure:
        continue
    try:
        _reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_cli = importlib.import_module("mino_scout.cli")
sys.exit(_cli.main())
'''


def scan_external_imports(pkg: str) -> list[str]:
    found: set[str] = set()
    base = ROOT / pkg
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as exc:
            raise SystemExit(f"{path} 语法错误，无法扫描 import：{exc}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found.add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                if node.module:
                    found.add(node.module)
    found = {name for name in found if name != pkg and not name.startswith(pkg + ".")}
    return sorted(found)


def hidden_imports(pkg: str) -> list[str]:
    names = set(scan_external_imports(pkg)) | set(EXTRA_HIDDEN)
    out: list[str] = []
    for name in sorted(names):
        try:
            if importlib.util.find_spec(name) is None:
                continue
        except (ImportError, AttributeError, ValueError):
            continue
        out.append(name)
    return out


def app_dir(dist_dir: Path) -> Path:
    return dist_dir / "app"


def write_runtime_lock(dist_dir: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "freeze"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
        timeout=120,
    )
    if proc.returncode != 0:
        print("→ 警告：pip freeze 失败，未写入 runtime.lock")
        return
    path = dist_dir / "runtime.lock"
    path.write_text(proc.stdout, encoding="utf-8")
    print(f"→ runtime.lock ({len(proc.stdout.splitlines())} packages)")


def materialize_app(dist_dir: Path) -> Path:
    dest = app_dir(dist_dir) / PKG
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        ROOT / PKG, dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    return dest


def build(*, clean: bool) -> Path:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        raise SystemExit(
            "需要 PyInstaller：pip install pyinstaller\n"
            "（它只在打包时用，不进 pyproject 的运行依赖）"
        )

    if clean and BUILD.exists():
        shutil.rmtree(BUILD)
    BUILD.mkdir(parents=True, exist_ok=True)

    entry = BUILD / "_entry.py"
    entry.write_text(_ENTRY_SRC, encoding="utf-8")

    hidden = hidden_imports(PKG)
    argv = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", NAME,
        "--distpath", str(DIST),
        "--workpath", str(WORK),
        "--specpath", str(BUILD),
        "--console",
        "--paths", str(ROOT),
    ]
    for mod in hidden:
        argv += ["--hidden-import", mod]
    if importlib.util.find_spec("cua_driver") is not None:
        argv += ["--collect-all", "cua_driver", "--copy-metadata", "cua-driver"]
    for pkg in COLLECT_ALL:
        argv += ["--collect-all", pkg]
    argv += ["--copy-metadata", "uiautomator2"]
    for pkg in list(EXCLUDES) + [PKG]:
        argv += ["--exclude-module", pkg]
    argv.append(str(entry))

    print(f"→ 冻结 {NAME}（{len(hidden)} 个 hidden-import，{len(COLLECT_ALL)} 个 collect-all，"
          f"{PKG} 走 app 层不进 PYZ）")
    proc = subprocess.run(argv, cwd=str(ROOT))
    if proc.returncode != 0:
        raise SystemExit(f"PyInstaller 失败，rc={proc.returncode}")

    out = DIST / NAME
    if not out.is_dir():
        raise SystemExit(f"产物目录没生成：{out}")
    _assert_pkg_not_frozen(out)
    materialize_app(out)
    write_runtime_lock(out)
    if not str(os.environ.get("MINO_SCOUT_SKIP_BROWSER") or "").strip():
        install_playwright_chromium(out)
    else:
        print("→ MINO_SCOUT_SKIP_BROWSER：跳过打包 Chromium（首次安装后由 Scout 拉 browser 层）")
    chmod_frozen_payload(out)
    return out


def _assert_pkg_not_frozen(dist_dir: Path) -> None:
    exe = dist_dir / (f"{NAME}.exe" if platform.system() == "Windows" else NAME)
    if not exe.is_file():
        return
    needle = f"{PKG}.cli".encode("utf-8")
    try:
        blob = exe.read_bytes()
    except OSError:
        return
    if needle in blob:
        raise SystemExit(
            f"{PKG} 似乎被编进了可执行文件的 PYZ（在 {exe.name} 里找到 {PKG}.cli）。\n"
            "FrozenImporter 优先级高于文件系统，app 层会被无声忽略。\n"
            "检查入口是否用了 importlib，以及 --exclude-module 是否生效。"
        )


def browsers_dir(dist_dir: Path) -> Path:
    return dist_dir / "ms-playwright"


def install_playwright_chromium(dist_dir: Path) -> None:
    dest = browsers_dir(dist_dir)
    dest.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(dest)
    print(f"→ playwright install chromium → {dest}")
    proc = subprocess.run(
        [sys.executable, "-m", "playwright", "install", "chromium"],
        env=env,
        cwd=str(ROOT),
        timeout=15 * 60,
    )
    if proc.returncode != 0:
        raise SystemExit(f"playwright install chromium 失败，rc={proc.returncode}")


def chmod_frozen_payload(dist_dir: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    from pack_release import chmod_payload  # noqa: E402

    chmod_payload(dist_dir)


def binary_path(dist_dir: Path) -> Path:
    exe = dist_dir / (f"{NAME}.exe" if platform.system() == "Windows" else NAME)
    if not exe.is_file():
        raise SystemExit(f"找不到可执行文件：{exe}")
    return exe


def dir_size_mb(path: Path) -> int:
    total = sum(p.stat().st_size for p in path.rglob("*") if p.is_file())
    return round(total / 1024 / 1024)


def report_layers(dist_dir: Path) -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    import layers as L  # noqa: E402

    buckets = L.split_frozen(dist_dir)
    print("\n层        文件数   体积")
    for name in L.LAYERS:
        files = buckets[name]
        size = round(sum(p.stat().st_size for p in files) / 1024 / 1024, 1)
        print(f"{name:<9} {len(files):>6}   {size:>7} MB")


def check(dist_dir: Path) -> int:
    exe = binary_path(dist_dir)
    print(f"\n→ 自检：{exe} probe")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    browsers = browsers_dir(dist_dir)
    if browsers.is_dir():
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    proc = subprocess.run(
        [str(exe), "probe"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
        cwd=str(dist_dir),
        stdin=subprocess.DEVNULL,
    )
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    print(f"rc={proc.returncode}")
    print("--- stdout ---")
    print(stdout[-2000:] or "(empty)")
    print("--- stderr ---")
    print(stderr[-2000:] or "(empty)")
    if proc.returncode not in (0, 1):
        print(f"\n自检失败 rc={proc.returncode}")
        return 1
    if '"node_id"' not in stdout and '"node_id"' not in stderr:
        print("自检失败：probe 没有输出 manifest")
        return 1
    worker = subprocess.run([str(exe), "worker-check"], capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, timeout=180, cwd=str(dist_dir), stdin=subprocess.DEVNULL)
    print("--- frozen worker submit check ---")
    print(worker.stdout if worker.returncode else worker.stdout[-4000:])
    print(worker.stderr if worker.returncode else worker.stderr[-4000:])
    if worker.returncode != 0 or 'PASS: real ScriptRecords.submit' not in worker.stdout:
        print(f"自检失败：frozen worker submit rc={worker.returncode}")
        return 1
    print(f"自检通过。产物大小：{dir_size_mb(dist_dir)} MB")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="冻结 Scout 为免 Python 的可执行文件")
    ap.add_argument("--check", action="store_true", help="冻结后跑一次 probe 自检")
    ap.add_argument("--clean", action="store_true", help="先清掉 build/")
    args = ap.parse_args()

    dist_dir = build(clean=args.clean)
    print(f"\n产物：{dist_dir}（{dir_size_mb(dist_dir)} MB）")
    print(f"可执行：{binary_path(dist_dir)}")
    report_layers(dist_dir)
    if args.check:
        return check(dist_dir)
    print("\n提示：加 --check 会真跑一次 probe —— PyInstaller 最常见的失败是"
          "『打包成功但一跑就 ModuleNotFoundError』，只有真跑才看得出来。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
