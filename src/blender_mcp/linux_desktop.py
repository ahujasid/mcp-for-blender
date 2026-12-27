"""Opt-in desktop registration for a portable Linux Blender installation."""
import os
from pathlib import Path


def _exec_arg(path: Path) -> str:
    # Desktop Entry values are unescaped before the Exec field is parsed.
    value = str(path).replace("%", "%%")
    value = value.replace("\\", "\\\\\\\\")
    for char in ('"', "`", "$"):
        value = value.replace(char, "\\\\" + char)
    return '"' + value + '"'


def register_desktop(blender: Path, data_home: Path | None = None) -> Path:
    """Write blender.desktop for an explicit portable install; preserve existing files."""
    blender = blender.expanduser().absolute()
    icon = blender.parent / "blender.svg"
    if not blender.is_file() or not os.access(blender, os.X_OK):
        raise ValueError(f"Blender executable not found or not executable: {blender}")
    if not icon.is_file():
        raise ValueError(f"Blender icon not found beside executable: {icon}")
    if any(c in str(p) for p in (blender, icon) for c in ("\n", "\r", "\0")):
        raise ValueError("Desktop entry paths must not contain control characters")
    if data_home is None:
        xdg = os.environ.get("XDG_DATA_HOME", "")
        data_home = Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".local/share"
    dest = data_home / "applications/blender.desktop"
    content = (
        "[Desktop Entry]\nType=Application\nName=Blender\n"
        f"Exec={_exec_arg(blender)} %f\n"
        f"Icon={str(icon).replace(chr(92), chr(92) * 2)}\n"
        "Terminal=false\nCategories=Graphics;3DGraphics;\nStartupWMClass=Blender\n"
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with dest.open("x", encoding="utf-8") as f:
            f.write(content)
    except FileExistsError:
        if dest.read_text(encoding="utf-8") != content:
            raise ValueError(f"Desktop entry already exists; preserve or move it first: {dest}") from None
    return dest
