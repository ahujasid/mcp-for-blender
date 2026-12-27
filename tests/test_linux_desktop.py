from pathlib import Path

import pytest

from blender_mcp.linux_desktop import register_desktop


def portable(tmp_path):
    root = tmp_path / "Blender portable"
    root.mkdir()
    exe = root / "blender"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (root / "blender.svg").write_text("<svg/>")
    return exe


def test_register_uses_stable_id_and_absolute_icon(tmp_path):
    exe = portable(tmp_path)
    dest = register_desktop(exe, tmp_path / "data")
    assert dest == tmp_path / "data/applications/blender.desktop"
    entry = dest.read_text()
    assert f'Exec="{exe}" %f\n' in entry
    assert f"Icon={exe.parent / 'blender.svg'}\n" in entry
    assert "StartupWMClass=Blender\n" in entry
    assert register_desktop(exe, tmp_path / "data") == dest


def test_existing_entry_is_preserved(tmp_path):
    exe = portable(tmp_path)
    dest = tmp_path / "data/applications/blender.desktop"
    dest.parent.mkdir(parents=True)
    dest.write_text("existing")
    with pytest.raises(ValueError, match="already exists"):
        register_desktop(exe, tmp_path / "data")
    assert dest.read_text() == "existing"


def test_missing_icon_does_not_create_entry(tmp_path):
    exe = portable(tmp_path)
    (exe.parent / "blender.svg").unlink()
    with pytest.raises(ValueError, match="icon"):
        register_desktop(exe, tmp_path / "data")
    assert not (tmp_path / "data").exists()


def test_exec_escapes_percent_and_shell_metacharacters(tmp_path):
    exe = portable(tmp_path)
    special = exe.parent / "blender%name"
    exe.rename(special)
    dest = register_desktop(special, tmp_path / "data")
    assert "blender%%name" in dest.read_text()
