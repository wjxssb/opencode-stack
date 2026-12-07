import sys
import os
import signal
import owner_binding

if len(sys.argv) != 3 or sys.argv[1] != "--binding":
    raise SystemExit("CIP_PRIVATE_BINDING_REQUIRED")
owner_binding.ACTIVE = owner_binding.OwnerBinding(sys.argv[2])
os.environ["CGCI_STATE_DIR"] = str(owner_binding.ACTIVE.root)
def stop(signum, frame):
    owner_binding.ACTIVE.close()
    raise SystemExit(128 + signum)
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
from cgci.mcp_server import main
main()
