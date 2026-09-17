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
import subprocess
import sys
from pathlib import Path

HOST_OWNED = ("libwayland-*.so.*",)
"""Globs, under the AppDir's ``usr/lib``, that must come from the host.

One entry for now. It is a list because the same reasoning applies to anything
the host's graphics stack also links: the copy that wins has to be the one the
host's drivers were built against."""

PACKER = Path.home() / ".cache" / "tauri" / "linuxdeploy-plugin-appimage.AppImage"
"""Where Tauri's bundler leaves the tool that turned the AppDir into an AppImage.

Reused rather than downloaded again so the repacked file is produced by the
exact tool that produced the original. If a Tauri release moves this, the build
fails here with a name to look for - which is better than shipping the AppImage
that is still broken."""


def unbundle(appdir: Path, patterns: tuple[str, ...] = HOST_OWNED) -> list[str]:
    """Delete the host-owned libraries from ``appdir``, returning their names."""
    library = appdir / "usr" / "lib"
    removed: list[str] = []
    for pattern in patterns:
        for path in sorted(library.glob(pattern)):
            path.unlink(missing_ok=True)
            removed.append(path.name)
    return removed


def repack(appdir: Path, image: Path, packer: Path = PACKER) -> None:
    """Pack ``appdir`` back into ``image``."""
    if not packer.is_file():
        raise FileNotFoundError(
            f"{packer} is missing: `cargo tauri build --bundles appimage` leaves it there, "
            "so this runs after the bundle step, on the machine that built it"
        )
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
    subprocess.run(
        [str(packer), "--appdir", str(appdir.resolve())],
        check=True,
        cwd=image.parent.resolve(),
        env=environment,
    )


def only(directory: Path, pattern: str) -> Path:
    """The single ``pattern`` match in ``directory``.

    A second AppDir or AppImage means the build left something behind, and
    picking one of them is how the wrong file gets shipped."""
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

    removed = unbundle(appdir)
    if not removed:
        # Nothing to do is not success: it means the globs no longer match what
        # linuxdeploy bundles, and the next release would quietly ship the
        # blank window again.
        print(f"no host-owned libraries found in {appdir}; nothing was removed", file=sys.stderr)
        return 1

    print(f"removed from the AppDir: {', '.join(removed)}", flush=True)
    repack(appdir, image)
    print(f"repacked {image}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
