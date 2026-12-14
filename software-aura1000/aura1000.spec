# PyInstaller configuration for the Windows 32-bit AURA 1000 application.
# Build from this directory with:
#   ..\.venv32\Scripts\pyinstaller.exe --clean aura1000.spec

from pathlib import Path
import struct


project_dir = Path(SPECPATH).resolve()
entry_point = project_dir / "main.py"
assets_dir = project_dir / "assets"
recipes_dir = project_dir / "recipies"
icon_path = assets_dir / "plasma_asher_app.png"


def make_windows_icon(png_path, ico_path):
    """Wrap the supplied PNG as a PNG-backed Windows ICO without extra tools."""
    png_bytes = png_path.read_bytes()
    if png_bytes[:8] != b"\x89PNG\r\n\x1a\n" or png_bytes[12:16] != b"IHDR":
        raise ValueError(f"No es un archivo PNG válido: {png_path}")

    width, height = struct.unpack(">II", png_bytes[16:24])
    icon_width = 0 if width >= 256 else width
    icon_height = 0 if height >= 256 else height
    directory = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack(
        "<BBBBHHII",
        icon_width,
        icon_height,
        0,
        0,
        1,
        32,
        len(png_bytes),
        22,
    )
    ico_path.parent.mkdir(parents=True, exist_ok=True)
    ico_path.write_bytes(directory + entry + png_bytes)


build_icon_path = project_dir / "build" / "plasma_asher_app.ico"
make_windows_icon(icon_path, build_icon_path)

a = Analysis(
    [str(entry_point)],
    pathex=[str(project_dir)],
    binaries=[],
    datas=[
        (str(assets_dir), "assets"),
        (str(recipes_dir), "recipies"),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Plasma Asher AURA 1000",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(build_icon_path),
    contents_directory=".",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Plasma Asher AURA 1000",
)
