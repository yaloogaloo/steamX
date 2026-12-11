from pathlib import Path

root = Path(SPECPATH).resolve().parent
engine = root / "vendor" / "ludusavi"
a = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    binaries=[(str(engine / "ludusavi.exe"), "vendor/ludusavi")],
    datas=[
        (str(engine / "LICENSE.txt"), "vendor/ludusavi"),
        (str(root / "docs" / "third-party"), "licenses"),
        (str(root / "resourcemgr" / "assets"), "resourcemgr/assets"),
        (str(root / "build" / "drive-licenses"), "licenses/drive"),
    ],
    excludes=["tkinter", "PySide6.QtWebEngineCore", "PySide6.QtPdf", "PySide6.QtQuick", "PySide6.QtQml"],
)

# QtGui's plugin discovery can pull in unrelated Qt modules via DLL dependencies.
qt_modules = {"qt6core.dll", "qt6gui.dll", "qt6widgets.dll", "qt6network.dll", "qt6svg.dll"}
excluded_plugins = {"qpdf.dll", "qtvirtualkeyboardplugin.dll"}
a.binaries = [
    (dest, source, kind)
    for dest, source, kind in a.binaries
    if Path(dest).name.casefold() not in excluded_plugins
    and (not Path(dest).name.casefold().startswith("qt6") or Path(dest).name.casefold() in qt_modules)
    and "windowsapps" not in {part.casefold() for part in Path(source).parts}
]
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="steamX", console=False, upx=False,
          icon=str(root / "resourcemgr" / "assets" / "brand" / "steamX.ico"),
          version=str(root / "scripts" / "file_version_info.txt"))
