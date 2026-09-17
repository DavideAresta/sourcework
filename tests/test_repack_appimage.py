"""The AppImage's repack step.

The failure these guard is the one Fedora 44 hit with 0.6.10: an AppImage that
carries the build machine's libwayland, shadows the host's, breaks the host
Mesa's EGL vendor and opens a window that never draws anything. The shell
starts, the backend answers, and the user sees an empty rectangle - so nothing
short of running it on a newer distribution reports it as broken.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "repack_appimage", Path(__file__).resolve().parent.parent / "scripts" / "repack_appimage.py"
)
repack_appimage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(repack_appimage)


def _appdir(root: Path) -> Path:
    """An AppDir with the libraries linuxdeploy actually bundles."""
    library = root / "SourceWork.AppDir" / "usr" / "lib"
    library.mkdir(parents=True)
    for name in (
        "libwayland-client.so.0",
        "libwayland-cursor.so.0",
        "libwayland-egl.so.1",
        "libwayland-server.so.0",
        "libwebkit2gtk-4.1.so.0",
        "libgtk-3.so.0",
        "libjavascriptcoregtk-4.1.so.0",
        "libayatana-appindicator3.so.1",
    ):
        (library / name).write_bytes(b"x")
    return root / "SourceWork.AppDir"


def test_the_host_owned_libraries_go_and_the_bundled_stack_stays(tmp_path):
    appdir = _appdir(tmp_path)

    removed = repack_appimage.unbundle(appdir)

    library = appdir / "usr" / "lib"
    assert sorted(removed) == [
        "libwayland-client.so.0",
        "libwayland-cursor.so.0",
        "libwayland-egl.so.1",
        "libwayland-server.so.0",
    ]
    assert not list(library.glob("libwayland-*"))
    # WebKit is the opposite case: the AppImage has to carry it, because the
    # host is not required to have webkit2gtk-4.1 at all.
    assert (library / "libwebkit2gtk-4.1.so.0").exists()
    assert (library / "libgtk-3.so.0").exists()
    assert (library / "libayatana-appindicator3.so.1").exists()


def test_an_appdir_with_nothing_to_remove_is_reported_as_a_failure(tmp_path):
    """Silence here would mean the globs stopped matching what linuxdeploy
    bundles, and the next release would ship the blank window again."""
    library = tmp_path / "SourceWork.AppDir" / "usr" / "lib"
    library.mkdir(parents=True)
    (library / "libwebkit2gtk-4.1.so.0").write_bytes(b"x")
    (tmp_path / "SourceWork_0.0.0_amd64.AppImage").write_bytes(b"x")

    assert repack_appimage.unbundle(tmp_path / "SourceWork.AppDir") == []
    assert repack_appimage.main(["repack_appimage.py", str(tmp_path)]) == 1


def test_the_appdir_and_the_image_are_found_by_shape_not_by_name(tmp_path):
    _appdir(tmp_path)
    (tmp_path / "SourceWork_1.2.3_amd64.AppImage").write_bytes(b"x")

    assert repack_appimage.only(tmp_path, "*.AppDir").name == "SourceWork.AppDir"
    assert repack_appimage.only(tmp_path, "*.AppImage").name == "SourceWork_1.2.3_amd64.AppImage"


def test_two_candidates_are_an_error_rather_than_a_guess(tmp_path):
    (tmp_path / "SourceWork_1.2.3_amd64.AppImage").write_bytes(b"x")
    (tmp_path / "SourceWork_1.2.2_amd64.AppImage").write_bytes(b"x")

    with pytest.raises(LookupError):
        repack_appimage.only(tmp_path, "*.AppImage")
    with pytest.raises(LookupError):
        repack_appimage.only(tmp_path, "*.AppDir")


def test_a_missing_packer_names_the_tool_instead_of_failing_in_a_subprocess(tmp_path):
    appdir = _appdir(tmp_path)
    image = tmp_path / "SourceWork_1.2.3_amd64.AppImage"
    image.write_bytes(b"x")

    with pytest.raises(FileNotFoundError, match="linuxdeploy-plugin-appimage"):
        repack_appimage.repack(appdir, image, packer=tmp_path / "linuxdeploy-plugin-appimage.AppImage")
