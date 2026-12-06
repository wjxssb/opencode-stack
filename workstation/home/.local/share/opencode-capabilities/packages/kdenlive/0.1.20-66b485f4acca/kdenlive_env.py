"""Environment for the binaries bundled in the Kdenlive AppImage (melt 7.43, ffmpeg, kdenlive itself): the same
MLT that Kdenlive uses, never the host's older melt."""
import os
from pathlib import Path

ROOT = Path(os.environ.get("OPENCODE_KDENLIVE_ROOT", os.path.expanduser("~/.local/opt/kdenlive/26.08.3/root")))


def env(base: dict | None = None) -> dict:
    e = dict(base or os.environ)
    lib = ROOT / "usr/lib"
    e.update({"MLT_REPOSITORY": str(lib / "mlt-7"), "MLT_DATA": str(ROOT / "usr/share/mlt-7"), "MLT_ROOT_DIR": str(ROOT / "usr"),
              "MLT_APPDIR": str(ROOT / "usr"), "MLT_PROFILES_PATH": str(ROOT / "usr/share/mlt-7/profiles"),
              "MLT_PRESETS_PATH": str(ROOT / "usr/share/mlt-7/presets"), "LADSPA_PATH": str(lib / "ladspa"),
              "FREI0R_PATH": str(lib / "frei0r-1"), "PACKAGE_TYPE": "appimage",
              "LD_LIBRARY_PATH": f"{lib}:{e.get('LD_LIBRARY_PATH', '')}".rstrip(":"),
              "XDG_DATA_DIRS": f"{ROOT / 'usr/share'}:{e.get('XDG_DATA_DIRS', '/usr/local/share:/usr/share')}",
              "FONTCONFIG_PATH": "/etc/fonts", "SDL_AUDIODRIVER": "dummy", "QT_QPA_PLATFORM": e.get("QT_QPA_PLATFORM", "offscreen")})
    return e


def bin(name: str) -> str:
    return str(ROOT / "usr/bin" / name)


def apprun() -> str:
    return str(ROOT / "AppRun")
