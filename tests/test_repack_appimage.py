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


def test_the_bundlers_own_tools_are_not_mistaken_for_the_image(tmp_path):
    """tauri-bundler >= 2.11 leaves linuxdeploy and the packer - both
    ``.AppImage`` files - in ``tools/`` beside the real one. A recursive glob
    would refuse to pick, or worse, ship the packer as the release."""
    _appdir(tmp_path)
    (tmp_path / "SourceWork_1.2.3_amd64.AppImage").write_bytes(b"x")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "linuxdeploy-07333c6-x86_64.AppImage").write_bytes(b"x")
    (tools / "linuxdeploy-plugin-appimage.AppImage").write_bytes(b"x")

    assert repack_appimage.only(tmp_path, "*.AppImage").name == "SourceWork_1.2.3_amd64.AppImage"


# Where each tauri-bundler 2.x release leaves the packer, relative to the bundle
# directory ("bundle") or the tools cache ("cache"). 2.11 (tauri-cli 2.13) moved
# it out of the flat cache, which is what cost 0.6.15 its release.
_LAYOUTS = {
    "bundler >= 2.11, the copy the build ran": ("bundle", "tools"),
    "bundler >= 2.11, the cache": ("cache", "linuxdeploy-plugin-appimage-x86_64"),
    "bundler <= 2.10, the flat cache": ("cache", ""),
}


def _place_packer(tmp_path: Path, root: str, subdirectory: str) -> Path:
    base = tmp_path / ("bundle" if root == "bundle" else "cache")
    packer = base / subdirectory / repack_appimage.PACKER
    packer.parent.mkdir(parents=True, exist_ok=True)
    packer.write_bytes(b"x")
    return packer


@pytest.mark.parametrize("layout", list(_LAYOUTS), ids=list(_LAYOUTS))
def test_every_bundler_layout_of_the_packer_is_found(tmp_path, layout):
    """A tauri-cli the runner picks up on its own must not cost a release
    again, whichever 2.x layout it brings."""
    packer = _place_packer(tmp_path, *_LAYOUTS[layout])

    candidates = repack_appimage.packer_candidates(
        tmp_path / "bundle", cache=tmp_path / "cache", arch="x86_64"
    )

    assert repack_appimage.find_packer(candidates) == packer


def test_the_packer_this_build_ran_wins_over_any_cached_copy(tmp_path):
    """The cache can hold a copy an older CLI downloaded; the bundle directory
    holds the one that packed this AppImage, and "repacked by the same tool"
    is the point of reusing it."""
    for root, subdirectory in _LAYOUTS.values():
        _place_packer(tmp_path, root, subdirectory)

    candidates = repack_appimage.packer_candidates(
        tmp_path / "bundle", cache=tmp_path / "cache", arch="x86_64"
    )

    assert repack_appimage.find_packer(candidates) == (
        tmp_path / "bundle" / "tools" / repack_appimage.PACKER
    )


def test_the_tools_cache_follows_xdg_cache_home_as_the_bundler_does(tmp_path, monkeypatch):
    """The bundler asks Rust's ``dirs::cache_dir()``. Looking only in
    ``~/.cache`` would call a packer missing that sits in a relocated cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert repack_appimage.tools_cache() == tmp_path / "xdg" / "tauri"

    # A relative value is ignored by dirs, so it is ignored here too.
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    assert repack_appimage.tools_cache() == Path.home() / ".cache" / "tauri"


def test_a_missing_packer_names_every_place_it_looked(tmp_path):
    """The next layout change must fail the build with somewhere to start,
    not as an opaque error from a subprocess."""
    candidates = repack_appimage.packer_candidates(
        tmp_path / "bundle", cache=tmp_path / "cache", arch="x86_64"
    )

    with pytest.raises(FileNotFoundError) as caught:
        repack_appimage.find_packer(candidates)

    message = str(caught.value)
    assert "linuxdeploy-plugin-appimage" in message
    for candidate in candidates:
        assert str(candidate) in message


def test_a_missing_packer_fails_before_the_appdir_is_touched(tmp_path, monkeypatch):
    """0.6.15's run deleted libwayland and only then found no packer. A rerun
    after fixing that would report "nothing was removed" and blame the globs."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "empty-cache"))
    appdir = _appdir(tmp_path)
    (tmp_path / "SourceWork_1.2.3_amd64.AppImage").write_bytes(b"x")

    with pytest.raises(FileNotFoundError):
        repack_appimage.main(["repack_appimage.py", str(tmp_path)])

    assert (appdir / "usr" / "lib" / "libwayland-client.so.0").exists()


def test_the_image_is_repacked_in_place_by_the_packer_the_build_left(tmp_path, monkeypatch):
    """End to end over the bundle directory tauri-bundler 2.11 leaves, named
    relatively as CI names it, with the packer's process recorded instead of
    spawned. The packer runs from inside the bundle directory, so a relative
    path to it - which is what a relative bundle directory yields - finds
    nothing there; the first local run of this fix failed exactly that way."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "empty-cache"))
    bundle = tmp_path / "bundle" / "appimage"
    bundle.mkdir(parents=True)
    appdir = _appdir(bundle)
    image = bundle / "SourceWork_1.2.3_amd64.AppImage"
    image.write_bytes(b"x")
    packer = bundle / "tools" / repack_appimage.PACKER
    packer.parent.mkdir()
    packer.write_bytes(b"x")
    calls = []
    monkeypatch.setattr(
        repack_appimage.subprocess, "run", lambda argv, **kwargs: calls.append((argv, kwargs))
    )
    monkeypatch.chdir(tmp_path)

    assert repack_appimage.main(["repack_appimage.py", "bundle/appimage"]) == 0

    [(argv, kwargs)] = calls
    assert argv == [str(packer.resolve()), "--appdir", str(appdir.resolve())]
    # Bare name, resolved against the bundle directory: the release attaches
    # the same file name it always has.
    assert kwargs["env"]["OUTPUT"] == image.name
    assert kwargs["cwd"] == bundle.resolve()
    assert not list((appdir / "usr" / "lib").glob("libwayland-*"))
