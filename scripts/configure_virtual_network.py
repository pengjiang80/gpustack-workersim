"""Configure reachable node aliases on a dedicated Linux host, outside the simulator.

Native WorkerSim does this itself when started as root with --worker-ip-cidr. Use
this script to prepare a host once, e.g. before running the container unprivileged.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from workersim.host_network import ensure, plan, teardown  # noqa: E402

__all__ = ["plan"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cidr", default="10.250.0.0/24")
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--interface", default="workersim0")
    parser.add_argument("--persist", action="store_true")
    parser.add_argument("--remove", action="store_true", help="Delete the WorkerSim interface")
    args = parser.parse_args()
    if args.remove:
        print(json.dumps({"interface": args.interface, "removed": teardown(args.interface)}))
        return
    result = ensure(args.cidr, args.count, args.interface)
    if args.persist:
        script = Path(__file__).resolve()
        if any(char.isspace() for char in str(script)):
            raise RuntimeError("Install script in a path without whitespace before persisting")
        start = (
            f"/usr/bin/python3 {script} --cidr {args.cidr} "
            f"--count {args.count} --interface {args.interface}"
        )
        unit = f"""[Unit]
Description=GPUStack WorkerSim node IP aliases
After=network.target
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={start}

[Install]
WantedBy=multi-user.target
"""
        Path("/etc/systemd/system/workersim-network.service").write_text(unit)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "enable", "--now", "workersim-network.service"], check=True)
    print(json.dumps(result | {"persistent": args.persist}))


if __name__ == "__main__":
    main()
