"""Fixed portable Python bootstrap; bytecode never enters the release."""
import os
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parent
if len(sys.argv) > 1 and Path(sys.argv[1]).name == "owner_daemon.py":
    import ctypes
    import signal
    if ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != int(os.environ["CGCI_PARENT_PID"]):
        raise SystemExit("CIP_PARENT_PROCESS_CHANGED")
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "vendor/cgc/src"), str(ROOT / "site-packages")]
sys.executable = str(ROOT / "bin/python")
if os.environ.get("CGCI_PARSER_CACHE"):
    from tree_sitter_language_pack import configure, PackConfig
    configure(PackConfig(cache_dir=os.environ["CGCI_PARSER_CACHE"]))
args = sys.argv[1:]
if not args:
    raise SystemExit("CIP_FIXED_ENTRY_REQUIRED")
if args[:1] == ["-m"]:
    if len(args) < 2 or args[1] not in {"codegraphcontext.core.falkor_worker"}:
        raise SystemExit("CIP_MODULE_NOT_ALLOWED")
    sys.argv = [args[1], *args[2:]]
    runpy.run_module(args[1], run_name="__main__", alter_sys=True)
else:
    script = Path(args[0]).resolve()
    if script.parent != ROOT or script.name not in {"owner_mcp.py", "owner_daemon.py", "portable_probe.py"}:
        raise SystemExit("CIP_SCRIPT_NOT_ALLOWED")
    sys.argv = [str(script), *args[1:]]
    runpy.run_path(str(script), run_name="__main__")
