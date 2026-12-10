"""为 Windows 安装包和绿色包准备相同的程序文件与许可证。"""
from __future__ import annotations

import argparse
from importlib.metadata import distribution
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile
import sys

from PyInstaller.archive.readers import CArchiveReader

from wechat_dl import __version__
from wechat_dl.updater import PORTABLE_FILENAME

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "dist" / "视频号采集器"
EXE = APP / "视频号采集器.exe"


def prepare_dist() -> list[Path]:
    if not EXE.is_file() or not (APP / "_internal" / "wechat_dl" / "compat.json").is_file():
        raise FileNotFoundError("请先运行 build_exe.ps1 生成完整的 Windows 程序目录")
    with EXE.open("rb") as file:
        if file.read(2) != b"MZ":
            raise ValueError("构建产物缺少 Windows 可执行文件头")
        file.seek(0x3C)
        file.seek(int.from_bytes(file.read(4), "little"))
        if file.read(6) != b"PE\x00\x00d\x86":
            raise ValueError("请使用 Windows x64 Python 构建程序")
    embedded = CArchiveReader(str(EXE)).open_embedded_archive("PYZ.pyz")
    if __version__ not in embedded.extract("wechat_dl").co_consts:
        raise ValueError("构建产物与源码版本不一致，请重新运行 build_exe.ps1")

    notices = APP / "third-party-licenses"
    notices.mkdir(exist_ok=True)
    sources = {
        "Python-LICENSE.txt": Path(sys.base_prefix) / "LICENSE.txt",
        "Tk-LICENSE.txt": APP / "_internal" / "_tk_data" / "license.terms",
        "Tcl-LICENSE.txt": ROOT / "licenses" / "Tcl-LICENSE.txt",
        "OpenSSL-LICENSE.txt": ROOT / "licenses" / "OpenSSL-LICENSE.txt",
    }
    for package, original, name in (
        ("Pillow", "LICENSE", "Pillow-LICENSE.txt"),
        ("PyInstaller", "COPYING.txt", "PyInstaller-COPYING.txt"),
    ):
        dist = distribution(package)
        entry = next(file for file in dist.files if file.name == original and "licenses" in file.parts)
        sources[name] = dist.locate_file(entry)

    packaged_notices = [APP / "LICENSE.txt"]
    copyfile(ROOT / "LICENSE", packaged_notices[0])
    for name, source in sources.items():
        destination = notices / name
        copyfile(source, destination)
        packaged_notices.append(destination)
    return packaged_notices


def package_zip(notices: list[Path]) -> None:
    filename = APP.parent / PORTABLE_FILENAME.format(__version__)
    internal = sorted(path for path in (APP / "_internal").rglob("*") if path.is_file())
    with NamedTemporaryFile(dir=APP.parent, suffix=".zip", delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        with ZipFile(temp_path, "w", ZIP_DEFLATED) as archive:
            for file in (EXE, *notices, *internal):
                archive.write(file, file.relative_to(APP.parent).as_posix())
        with ZipFile(temp_path) as archive:
            damaged = archive.testzip()
            if damaged is not None:
                raise ValueError(f"压缩包校验失败 {damaged}")
        temp_path.replace(filename)
    finally:
        temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", action="store_true", help="同时生成 Windows x64 绿色 ZIP")
    args = parser.parse_args()
    licenses = prepare_dist()
    if args.zip:
        package_zip(licenses)
    print(__version__)
