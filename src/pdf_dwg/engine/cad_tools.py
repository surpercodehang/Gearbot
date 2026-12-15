import hashlib
import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import winreg

from . import ENGINE_DIR


def cad_installation():
    override = os.getenv("PDF2PARAM_CAD_DIR")
    override = Path(override).resolve() if override and (Path(override) / "accoreconsole.exe").is_file() else None
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Autodesk\AutoCAD") as root:
        versions = [winreg.EnumKey(root, i) for i in range(winreg.QueryInfoKey(root)[0])]
        for version in sorted(versions, reverse=True):
            with winreg.OpenKey(root, version) as release:
                for i in range(winreg.QueryInfoKey(release)[0]):
                    with winreg.OpenKey(release, winreg.EnumKey(release, i)) as product:
                        try:
                            folder = Path(winreg.QueryValueEx(product, "AcadLocation")[0])
                        except OSError:
                            continue
                        if (folder / "accoreconsole.exe").is_file() and (override is None or folder.resolve()==override):
                            return folder, version
    if override:
        return override,None
    raise RuntimeError("未找到 AutoCAD 核心控制台，请安装 AutoCAD 或设置 PDF2PARAM_CAD_DIR。")


CAD_DIR, CAD_SERIES = cad_installation()
ACCORE_EXE = str(CAD_DIR / "accoreconsole.exe")

_SLOT_POOL: "queue.LifoQueue[int]" = queue.LifoQueue()
_SLOT_LOCK = threading.Lock()
_NEXT_SLOT = 0
_DLL_LOCK = threading.Lock()
_DLL_CACHE: dict[bool, Path] = {}


def _acquire_slot() -> int:
    global _NEXT_SLOT
    try:
        return _SLOT_POOL.get_nowait()
    except queue.Empty:
        with _SLOT_LOCK:
            slot = _NEXT_SLOT
            _NEXT_SLOT += 1
            return slot


def _release_slot(slot: int) -> None:
    _SLOT_POOL.put(slot)


def _data_root():
    override = os.getenv("GEARBOT_DATA_DIR")
    return Path(override) if override else Path(os.environ["LOCALAPPDATA"]) / "GearBot"


def run_accore(input_drawing, script_path, log_path, timeout=300, extra_env=None):
    slot = _acquire_slot()
    try:
        base_profile = _data_root() / "CadProfile"
        profile = base_profile if slot == 0 else base_profile / f"slot_{slot}"
        profile.mkdir(parents=True, exist_ok=True)
        isolate_name = "GearBotPdfDwg" if slot == 0 else f"GearBotPdfDwg_{slot}"
        command = [ACCORE_EXE, "/i", str(input_drawing), "/s", str(script_path),
                   "/isolate", isolate_name, str(profile)]
        with Path(log_path).open("wb") as log:
            result = subprocess.run(command, cwd=Path(script_path).parent, env={**os.environ, **(extra_env or {})},
                                    stdout=log, stderr=subprocess.STDOUT, timeout=timeout,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
        text = Path(log_path).read_bytes().decode("utf-16-le", errors="replace")
        if result.returncode:
            raise RuntimeError(f"AutoCAD 进程退出（{result.returncode}）。请检查本机 AutoCAD 是否可以打开图纸。")
        return text
    finally:
        _release_slot(slot)


def ensure_engine_dll(desktop=False):
    cached = _DLL_CACHE.get(desktop)
    if cached is not None and cached.is_file():
        return cached
    with _DLL_LOCK:
        cached = _DLL_CACHE.get(desktop)
        if cached is not None and cached.is_file():
            return cached
        sources = [ENGINE_DIR / name for name in ("ParametricEngine.cs","DimensionLayout.cs","LiveReadouts.cs","SolidEngine.cs")]
        runtime_config = (CAD_DIR / "acdbmgd.runtimeconfig.json").read_bytes()
        major = json.loads(runtime_config)["runtimeOptions"]["tfm"].removeprefix("net").split(".")[0]
        base = Path(os.environ["ProgramFiles"]) / "dotnet/shared/Microsoft.NETCore.App"
        runtimes = sorted(base.glob(major + ".*"), key=lambda p: tuple(map(int, p.name.split("."))))
        if not runtimes:
            raise RuntimeError(f"参数化需要与 AutoCAD 匹配的 .NET {major} 运行时。")
        sdk = [CAD_DIR / n for n in ("acdbmgd.dll", "accoremgd.dll", "acmgd.dll")]
        variant=b"desktop" if desktop else b"worker"
        key = hashlib.sha256(b"".join(p.read_bytes() for p in sources) + runtime_config + str(sdk[0].stat().st_mtime_ns).encode()+variant).hexdigest()[:20]
        cache = _data_root() / "CadEngine" / key
        dll = cache / ("GearBotDimensionLive.dll" if desktop else "ParametricEngine.dll")
        if dll.is_file():
            _DLL_CACHE[desktop] = dll
            return dll
        cache.mkdir(parents=True, exist_ok=True)
        names = ("System.Private.CoreLib System.Runtime System.Runtime.Extensions System.Collections System.Collections.NonGeneric System.Linq "
                 "System.Linq.Expressions System.ObjectModel System.ComponentModel.Primitives System.Console "
                 "System.Text.Json System.Memory System.IO.FileSystem System.Linq.Queryable System.Text.RegularExpressions netstandard")
        refs = [runtimes[-1] / (n + ".dll") for n in names.split()] + sdk
        csc = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            built = Path(staging) / dll.name
            flags=["/define:GEARBOT_DESKTOP_READOUTS"] if desktop else []
            compile_result = subprocess.run([csc, "/nologo", "/nostdlib+", "/noconfig", "/target:library", *flags,
                                             "/optimize+", "/out:" + str(built), *["/r:" + str(p) for p in refs], *sources],
                                            capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
            if compile_result.returncode:
                raise RuntimeError("无法为当前 AutoCAD 编译参数化组件：" + compile_result.stdout.decode(errors="replace")[-800:])
            try:
                built.rename(dll)
            except FileExistsError:
                pass
        _DLL_CACHE[desktop] = dll
        return dll
