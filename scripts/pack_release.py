#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import layers as L  # noqa: E402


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


def package_version() -> str:
    env = str(os.environ.get("SCOUT_VERSION") or "").strip()
    if env:
        return env.lstrip("v")
    return L.package_version()


def os_name() -> str:
    return {"Darwin": "darwin", "Windows": "win32", "Linux": "linux"}[platform.system()]


def arch_name() -> str:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return "x64"


def frozen_dir() -> Path:
    return ROOT / "build" / "dist" / "mino-scout"


def frozen_exe(dist: Path) -> Path:
    name = "mino-scout.exe" if platform.system() == "Windows" else "mino-scout"
    return dist / name


def _looks_executable(path: Path) -> bool:
    if not path.is_file():
        return False
    name = path.name.lower()
    if name in {"mino-scout", "mino-scout.exe", "node", "node.exe", "adb", "adb.exe", "chrome", "chrome.exe", "chromium", "ffmpeg", "ffmpeg.exe"}:
        return True
    if path.suffix.lower() in {".sh", ".exe", ".bin", ".command"}:
        return True
    try:
        if os.access(path, os.X_OK):
            return True
    except OSError:
        pass
    try:
        magic = path.read_bytes()[:4]
    except OSError:
        return False
    if magic == b"\x7fELF":
        return True
    if magic[:2] == b"MZ":
        return True
    if magic[:2] == b"#!":
        return True
    if magic in {
        b"\xcf\xfa\xed\xfe",
        b"\xce\xfa\xed\xfe",
        b"\xfe\xed\xfa\xcf",
        b"\xfe\xed\xfa\xce",
        b"\xca\xfe\xba\xbe",
        b"\xbe\xba\xfe\xca",
    }:
        return True
    return False


def chmod_payload(root: Path) -> None:
    if not root.is_dir():
        return
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if _looks_executable(path):
            try:
                path.chmod(path.stat().st_mode | 0o111)
            except OSError:
                pass


def _add_file(zf: zipfile.ZipFile, src: Path, arcname: str, *, executable: bool = False) -> None:
    info = zipfile.ZipInfo(arcname.replace("\\", "/"))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    mode = 0o755 if executable else 0o644
    info.external_attr = ((0o100000 | mode) & 0xFFFF) << 16
    data = src.read_bytes()
    if src.suffix == ".sh" or src.name in ("install.sh",):
        data = data.replace(b"\r\n", b"\n")
    zf.writestr(info, data)


def _add_bytes(zf: zipfile.ZipFile, data: bytes, arcname: str) -> None:
    info = zipfile.ZipInfo(arcname.replace("\\", "/"))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = ((0o100000 | 0o644) & 0xFFFF) << 16
    zf.writestr(info, data)


def _add_tree(zf: zipfile.ZipFile, src: Path, prefix: str) -> None:
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        if path.name == ".DS_Store" or path.suffix == ".pyc":
            continue
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(src).as_posix()
        _add_file(zf, path, f"{prefix}/{rel}", executable=_looks_executable(path))


def _ensure_binary() -> Path:
    from build_binary import build  # noqa: E402

    return build(clean=False)


def _self_check_binary(dist: Path) -> None:
    from build_binary import check as check_binary  # noqa: E402

    if check_binary(dist) != 0:
        raise SystemExit("frozen binary self-check failed (probe)")


def _ensure_browser_payload(frozen: Path) -> None:
    root = frozen / "ms-playwright"
    if L.browser_dir_names(root):
        return
    from build_binary import install_playwright_chromium  # noqa: E402

    print("→ 打包前安装 Chromium（仅用于 browser 层 zip，不进 bootstrap 合并包）")
    install_playwright_chromium(frozen)


def layer_keys(frozen: Path, ver: str, osn: str, arch: str) -> dict[str, str]:
    return {
        "app": ver,
        "runtime": L.runtime_key(osn, arch, frozen=frozen),
        "browser": L.browser_key(frozen / "ms-playwright"),
    }


def _layer_meta(layer: str, keys: dict[str, str], frozen: Path) -> dict:
    meta: dict = {"key": keys[layer]}
    if layer == "app":
        meta["requires_runtime"] = keys["runtime"]
        meta["requires_browser"] = keys["browser"]
    if layer == "browser":
        meta["dirs"] = L.browser_dir_names(frozen / "ms-playwright")
        meta["optional"] = True
    return meta


def _layers_txt(include: tuple[str, ...], keys: dict[str, str], frozen: Path) -> bytes:
    lines = [
        "# 本 zip 携带的层。格式：<层> <指纹> [k=v ...]",
        "# 安装后的已装状态在 <bin>/layers.txt，只有 <层> <指纹> 两列。",
    ]
    for layer in include:
        meta = _layer_meta(layer, keys, frozen)
        extras: list[str] = []
        if layer == "app":
            extras = [
                f"requires_runtime={meta['requires_runtime']}",
                f"requires_browser={meta['requires_browser']}",
            ]
        if layer == "browser":
            extras = ["optional=1"]
        lines.append(" ".join([layer, meta["key"], *extras]))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _write_zip(
    zip_path: Path,
    root_name: str,
    frozen: Path,
    buckets: dict[str, list[Path]],
    include: tuple[str, ...],
    *,
    ver: str,
    osn: str,
    arch: str,
    keys: dict[str, str],
) -> dict:
    if zip_path.exists():
        zip_path.unlink()
    doc = {
        "version": ver,
        "os": osn,
        "arch": arch,
        "layers": {name: _layer_meta(name, keys, frozen) for name in include},
    }
    with zipfile.ZipFile(zip_path, "w") as zf:
        _add_bytes(zf, (json.dumps(doc, indent=2) + "\n").encode("utf-8"),
                   f"{root_name}/layers.json")
        _add_bytes(zf, _layers_txt(include, keys, frozen), f"{root_name}/layers.txt")
        saw_version = False
        for layer in include:
            for path in buckets[layer]:
                rel = L.payload_relpath(layer, path, frozen)
                arc = f"{root_name}/{layer}/{rel}"
                norm = rel.replace("\\", "/")
                if layer == "app" and norm.endswith("mino_scout/VERSION"):
                    _add_bytes(zf, f"{ver.strip()}\n".encode("utf-8"), arc)
                    saw_version = True
                else:
                    _add_file(
                        zf,
                        path,
                        arc,
                        executable=_looks_executable(path),
                    )
            if layer == "app" and not saw_version:
                _add_bytes(
                    zf,
                    f"{ver.strip()}\n".encode("utf-8"),
                    f"{root_name}/app/mino_scout/VERSION",
                )
        _add_file(zf, ROOT / "packaging" / "install.sh", f"{root_name}/install.sh", executable=True)
        _add_file(zf, ROOT / "packaging" / "install.ps1", f"{root_name}/install.ps1")
        _add_file(zf, ROOT / "packaging" / "README.txt", f"{root_name}/README.txt")
    blob = zip_path.read_bytes()
    return {
        "filename": zip_path.name,
        "sha256": hashlib.sha256(blob).hexdigest(),
        "bytes": len(blob),
    }


def _pack_source(out_dir: Path, name: str, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w") as zf:
        for path in (ROOT / "mino_scout").rglob("*"):
            if not path.is_file():
                continue
            if path.suffix in {".pyc"} or path.name == ".DS_Store":
                continue
            if "__pycache__" in path.parts:
                continue
            rel = path.relative_to(ROOT).as_posix()
            _add_file(zf, path, f"{name}/{rel}")
        _add_file(zf, ROOT / "pyproject.toml", f"{name}/pyproject.toml")
        _add_file(zf, ROOT / "packaging" / "install.sh", f"{name}/install.sh", executable=True)
        _add_file(zf, ROOT / "packaging" / "install.ps1", f"{name}/install.ps1")
        _add_file(zf, ROOT / "packaging" / "README.txt", f"{name}/README.txt")


def pack(
    out_dir: Path,
    *,
    require_binary: bool = False,
    check_binary: bool = False,
) -> tuple[Path, dict]:
    ver = package_version()
    osn, arch = os_name(), arch_name()
    name = f"MinoScout-{ver}-{osn}-{arch}"
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{name}.zip"

    frozen = frozen_dir()
    use_binary = frozen_exe(frozen).is_file()
    if require_binary:
        frozen = _ensure_binary()
        use_binary = frozen_exe(frozen).is_file()
    if require_binary and not use_binary:
        raise SystemExit(f"frozen binary missing: {frozen_exe(frozen)}")

    if not use_binary:
        _pack_source(out_dir, name, zip_path)
        item = {
            "os": osn, "arch": arch, "filename": zip_path.name,
            "sha256": hashlib.sha256(zip_path.read_bytes()).hexdigest(),
            "bytes": zip_path.stat().st_size,
            "installer": "zip", "version": ver, "payload": "source",
        }
        (out_dir / f"item-{osn}-{arch}.json").write_text(
            json.dumps(item, indent=2) + "\n", encoding="utf-8")
        return zip_path, item

    chmod_payload(frozen)
    _ensure_browser_payload(frozen)
    buckets = L.split_frozen(frozen)
    if not buckets["app"]:
        raise SystemExit(
            f"冻结产物缺 app 层：{frozen / 'app' / 'mino_scout'}\n"
            "app 层是纯源码、不进 PYZ（见 build_binary.py 的模块 docstring）。"
            "重跑 build_binary.py 生成。"
        )
    commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    dirty = bool(subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain"], text=True).strip())
    build = {"build_id":ver + "-" + commit[:12] + ("-local" if dirty else ""), "source_commit":commit, "dirty":dirty}
    (frozen / "app/mino_scout/BUILD.json").write_text(json.dumps(build))
    buckets = L.split_frozen(frozen)
    if require_binary and check_binary:
        _self_check_binary(frozen)
    keys = layer_keys(frozen, ver, osn, arch)

    combined = _write_zip(zip_path, name, frozen, buckets, L.BOOTSTRAP_LAYERS,
                          ver=ver, osn=osn, arch=arch, keys=keys)

    layer_items: dict[str, dict] = {}
    for layer in L.LAYERS:
        if not buckets[layer]:
            continue
        lname = f"MinoScout-{layer}-{keys[layer]}-{osn}-{arch}"
        lzip = out_dir / f"{lname}.zip"
        info = _write_zip(lzip, lname, frozen, buckets, (layer,),
                          ver=ver, osn=osn, arch=arch, keys=keys)
        layer_items[layer] = {**_layer_meta(layer, keys, frozen), **info}

    item = {
        "os": osn, "arch": arch, "filename": zip_path.name,
        "sha256": combined["sha256"], "bytes": combined["bytes"],
        "installer": "zip", "version": ver, "payload": "binary",
        "layers": layer_items,
        **build, "validated": bool(require_binary and check_binary),
    }
    (out_dir / f"item-{osn}-{arch}.json").write_text(
        json.dumps(item, indent=2) + "\n", encoding="utf-8")

    return zip_path, item


def _print_sizes(item: dict) -> None:
    mb = lambda n: f"{n / 1024 / 1024:.1f} MB"  # noqa: E731
    print(f"\n合并包  {item['filename']}  {mb(item['bytes'])}")
    for layer, info in (item.get("layers") or {}).items():
        print(f"  {layer:<8} {info['key']:<16} {mb(info['bytes']):>10}  {info['filename']}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Pack Mino Scout zips for this OS")
    ap.add_argument("--print-version", action="store_true")
    ap.add_argument("--print-platform", action="store_true")
    ap.add_argument("--print-keys", action="store_true", help="print this platform's layer keys")
    ap.add_argument("--binary", action="store_true", help="freeze with PyInstaller, then pack")
    ap.add_argument(
        "--no-check",
        action="store_true",
        help="skip probe self-check after freeze (default with --binary is to check)",
    )
    ap.add_argument("--out", default="", help="output directory (default dist/)")
    args = ap.parse_args(argv)

    if args.print_version:
        print(package_version())
        return 0
    if args.print_platform:
        print(f"{os_name()} {arch_name()}")
        return 0
    if args.print_keys:
        keys = layer_keys(frozen_dir(), package_version(), os_name(), arch_name())
        for layer in L.LAYERS:
            print(f"{layer}\t{keys[layer] or '(no payload)'}")
        return 0

    out = Path(args.out).expanduser() if args.out else Path(os.environ.get("SCOUT_DIST") or ROOT / "dist")
    zip_path, item = pack(
        out,
        require_binary=args.binary,
        check_binary=args.binary and not args.no_check,
    )
    print(zip_path)
    print(item["sha256"])
    print(item["payload"])
    _print_sizes(item)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyError:
        print(f"unsupported platform: {platform.system()}", file=sys.stderr)
        raise SystemExit(2)
