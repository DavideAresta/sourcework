#!/usr/bin/env python3
"""Repack the AppImage without the system libraries the host has to own.

linuxdeploy copies every shared library the shell and GTK pull in, minus the
AppImage project's excludelist. That list knows about libc, libGL and libEGL -
the libraries whose copy must come from the machine the app runs on - but not
about libwayland. So a build on ubuntu-22.04 ships wayland 1.20 inside the
AppDir, `AppRun` puts the AppDir first on ``LD_LIBRARY_PATH``, and *every*
process in the AppImage resolves ``libwayland-client.so.0`` there.

On the build's own distribution that is harmless. On a newer one it is not: the
host's Mesa is built against a newer wayland, and when the EGL vendor is
dlopened against the bundled 1.20 it fails on missing symbols -
``wl_fixes_interface``, ``wl_display_create_queue_with_name``,
``wl_display_dispatch_queue_timeout``. `eglInitialize` then has no vendor to
return, WebKit gives up with "Could not create default EGL display:
EGL_BAD_PARAMETER. Aborting...", and the user gets a window with nothing drawn
in it. The backend is running, the tray works, and the page never appears -
which is what Fedora 44 saw from the AppImage this step now repacks.

Mesa loads a *newer* wayland happily, so the fix is to ship none: drop the
libraries from the AppDir and pack it again with the tool that packed it the
first time.

    scripts/repack_appimage.py desktop/src-tauri/target/release/bundle/appimage

Run after `cargo tauri build --bundles appimage`, which leaves both the AppDir
and the AppImage in that directory. The AppImage is rewritten in place, so the
name the release attaches does not change.
"""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
from pathlib import Path

HOST_OWNED = ("libwayland-*.so.*",)
"""Globs, under the AppDir's ``usr/lib``, that must come from the host.

One entry for now. It is a list because the same reasoning applies to anything
the host's graphics stack also links: the copy that wins has to be the one the
host's drivers were built against."""

PACKER = "linuxdeploy-plugin-appimage.AppImage"
"""The tool that turned the AppDir into an AppImage, as Tauri's bundler names it.

Reused rather than downloaded again so the repacked file is produced by the
exact tool that produced the original."""


def tools_cache() -> Path:
    """The directory the bundler caches its Linux tools in.

    The bundler takes it from Rust's ``dirs::cache_dir()``, which honours
    ``XDG_CACHE_HOME`` when it is absolute - so this does too, or a developer
    with a relocated cache would be told the packer is missing while it sits in
    plain sight."""
    xdg = os.environ.get("XDG_CACHE_HOME", "")
    base = Path(xdg) if os.path.isabs(xdg) else Path.home() / ".cache"
    return base / "tauri"


def packer_candidates(
    bundle_dir: Path, cache: Path | None = None, arch: str | None = None
) -> list[Path]:
    """Every place a tauri-bundler 2.x release leaves the packer, best first.

    Where the packer lives is the bundler's private business, and it has moved
    once already: tauri-cli 2.13.0 (tauri-bundler 2.11.0) cost the release of
    2026-12-11 its AppImage, and so the whole release, because
    ``~/.cache/tauri/<packer>`` - the only place this used to look - stopped
    existing. The alternative was pinning
    tauri-cli in desktop.yml. That buys one known layout, but the CLI then lags
    the ``tauri`` crate the lockfile keeps moving, and the day someone bumps
    the pin this fails the same way again. So the layouts are listed instead,
    and a future move still fails loudly in :func:`find_packer`, naming each
    place it looked.

    1. ``<bundle_dir>/tools/`` - tauri-bundler >= 2.11 copies the cached tools
       next to the linuxdeploy it runs, inside the bundle directory it has just
       recreated. This is the copy this very build used, so it comes first.
    2. ``<cache>/linuxdeploy-plugin-appimage-<arch>/`` - the >= 2.11 cache,
       separated by architecture because the upstream release is a moving
       "continuous" build with no version to separate it by.
    3. ``<cache>/`` - tauri-bundler <= 2.10, flat.
    """
    cache = tools_cache() if cache is None else cache
    # The bundler names the directory after the target triple's first field;
    # for the triples it builds AppImages on, that is what `uname -m` says.
    arch = platform.machine() if arch is None else arch
    return [
        bundle_dir / "tools" / PACKER,
        cache / f"linuxdeploy-plugin-appimage-{arch}" / PACKER,
        cache / PACKER,
    ]


def find_packer(candidates: list[Path]) -> Path:
    """The first of ``candidates`` that exists.

    None of them existing is an error, not a reason to fetch a fresh copy: the
    bundler downloads the packer optionally and falls back to linuxdeploy's
    built-in one when it cannot, so a missing file may mean the original was
    packed by a different tool - or that a bundler release moved it again."""
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    looked = "\n".join(f"  {candidate}" for candidate in candidates)
    raise FileNotFoundError(
        f"{PACKER} is in none of the places tauri-bundler leaves it:\n{looked}\n"
        "`cargo tauri build --bundles appimage` puts it in one of them, so this runs after "
        "the bundle step, on the machine that built it. If it did run, a tauri-cli release "
        "has moved the packer again: see prepare_tools() in tauri-bundler's "
        "src/bundle/linux/appimage/linuxdeploy.rs and add the new place to "
        "packer_candidates()."
    )


def host_owned(appdir: Path, patterns: tuple[str, ...] = HOST_OWNED) -> list[Path]:
    """The host-owned libraries bundled in ``appdir``."""
    library = appdir / "usr" / "lib"
    return [path for pattern in patterns for path in sorted(library.glob(pattern))]


def unbundle(appdir: Path, patterns: tuple[str, ...] = HOST_OWNED) -> list[str]:
    """Delete the host-owned libraries from ``appdir``, returning their names."""
    removed: list[str] = []
    for path in host_owned(appdir, patterns):
        path.unlink(missing_ok=True)
        removed.append(path.name)
    return removed


def repack(appdir: Path, image: Path, packer: Path) -> None:
    """Pack ``appdir`` back into ``image`` with ``packer``."""
    if not packer.is_file():
        raise FileNotFoundError(f"{packer} is missing; find_packer() says where it should be")
    environment = dict(os.environ)
    # OUTPUT is how linuxdeploy-plugin-appimage is told what to write; without
    # it the file is named after the desktop entry and the release would attach
    # a differently named asset. It is resolved against the packer's working
    # directory, which is why that is the bundle directory and the name is bare
    # - the other way round writes the new AppImage wherever the build happened
    # to be invoked from and leaves the broken one in place. EXTRACT_AND_RUN
    # because the packer is itself an AppImage and CI runners have no FUSE, the
    # same reason the build sets it for linuxdeploy.
    environment["OUTPUT"] = image.name
    environment["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    # The packer resolved too, for the same reason as the AppDir: the bundler's
    # own copy sits under the bundle directory, CI names that directory
    # relatively, and a relative path read from inside it finds nothing.
    subprocess.run(
        [str(packer.resolve()), "--appdir", str(appdir.resolve())],
        check=True,
        cwd=image.parent.resolve(),
        env=environment,
    )


def only(directory: Path, pattern: str) -> Path:
    """The single ``pattern`` match in ``directory``.

    A second AppDir or AppImage means the build left something behind, and
    picking one of them is how the wrong file gets shipped. The glob does not
    recurse, on purpose: tauri-bundler >= 2.11 leaves its own tools in a
    ``tools/`` directory beside them, and two of those are ``.AppImage`` files
    too."""
    matches = sorted(directory.glob(pattern))
    if len(matches) != 1:
        raise LookupError(f"expected exactly one {pattern} in {directory}, found {len(matches)}")
    return matches[0]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "bundle_dir",
        type=Path,
        nargs="?",
        default=Path("desktop/src-tauri/target/release/bundle/appimage"),
        help="the bundler's appimage directory (default: %(default)s)",
    )
    args = parser.parse_args(argv[1:])

    appdir = only(args.bundle_dir, "*.AppDir")
    image = only(args.bundle_dir, "*.AppImage")

    if not host_owned(appdir):
        # Nothing to do is not success: it means the globs no longer match what
        # linuxdeploy bundles, and the next release would quietly ship the
        # blank window again.
        print(f"no host-owned libraries found in {appdir}; nothing was removed", file=sys.stderr)
        return 1

    # Found before anything is deleted. The other order leaves an AppDir with
    # its libwayland already gone when the packer is missing, and a second run,
    # once the packer is back, then reports "nothing was removed" - a failure
    # that blames the globs for what was the packer's absence.
    packer = find_packer(packer_candidates(args.bundle_dir))

    removed = unbundle(appdir)
    print(f"removed from the AppDir: {', '.join(removed)}", flush=True)
    print(f"repacking with {packer}", flush=True)
    repack(appdir, image, packer)
    print(f"repacked {image}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
