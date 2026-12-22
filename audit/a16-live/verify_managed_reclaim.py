"""Opt-in physical GPU/systemd startup reclaim probe.

Creates one private temporary user unit for a small CUDA allocation. It never
targets any existing unit or external process. Actual model admission is not
attempted while foreign compute contexts are present.
"""
import asyncio
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import NvidiaSmiObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import SystemdUnitController

WORKER = """
import os, subprocess, time, torch
torch.cuda.set_per_process_memory_fraction(0.05)
x = torch.ones(4 * 1024 * 1024, device='cuda')
torch.cuda.synchronize()
child = subprocess.Popen(['/usr/bin/sleep', '60'])
time.sleep(60)
"""


def ctl(*args):
    return subprocess.run(["systemctl", "--user", *args], check=True,
                          text=True, capture_output=True, timeout=25)


async def main():
    device = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], text=True
    ).splitlines()[0].strip()
    observer = NvidiaSmiObserver(device)
    baseline = observer.sample()
    assert baseline is not None and baseline.complete and baseline.free_mib > 8192
    assert baseline.temperature_c < 75
    unit_name = f"creation-a16-probe-{uuid.uuid4().hex}.service"
    manager_dir = Path(f"/run/user/{os.getuid()}/systemd/user")
    manager_dir.mkdir(parents=True, exist_ok=True)
    unit_file = manager_dir / unit_name
    python = Path.home() / "ComfyUI/.venv/bin/python"
    assert python.is_file()
    unit = SystemdUnitController(unit_name)
    with TemporaryDirectory(prefix="creation-a16-managed-") as folder:
        root = Path(folder)
        worker = root / "worker.py"
        worker.write_text(WORKER)
        with unit_file.open("x") as stream:
            stream.write(f"""[Unit]
Description=Creation Studio isolated A16 CUDA probe
[Service]
Type=simple
ExecStart={python} -B {worker}
Environment=CUDA_VISIBLE_DEVICES={device}
Environment=PYTHONDONTWRITEBYTECODE=1
KillMode=control-group
Restart=no
TimeoutStopSec=5
RuntimeMaxSec=60
""")
        try:
            ctl("daemon-reload")
            unit.start()
            deadline = time.monotonic() + 25
            owned = set()
            sample = None
            while time.monotonic() < deadline:
                owned = set(unit.cgroup_pids())
                sample = observer.sample()
                if sample and sample.complete and sample.compute_pids & owned and len(owned) >= 2:
                    break
                await asyncio.sleep(.2)
            else:
                raise AssertionError("test unit CUDA context and child were not observable")
            assert unit.is_active() and unit.main_pid() in owned
            baseline_pids = baseline.compute_pids or frozenset()
            own_compute = sample.compute_pids & owned
            assert own_compute and not (owned & baseline_pids)
            print("Active unit: cgroup processes", len(owned), "CUDA contexts", len(own_compute))
            print("VRAM before/active MiB", baseline.free_mib, sample.free_mib)
            settings = {
                "mode": "nvml", "device_uuid": device,
                "lock_path": str(root / "gpu.lock"), "unit_scope": "user",
                "unit": unit_name, "stop_grace_seconds": 5,
                "recovery_grace_seconds": 10,
            }
            runtime = RuntimeService(settings, {"mock": FakeAdapter()}, auto_monitor=False)
            try:
                await runtime.start()
                status = await runtime.status()
                after = observer.sample()
                assert after and after.complete
                assert not unit.is_active() and not unit.cgroup_pids()
                assert not own_compute & after.compute_pids
                assert status["state"] != "QUARANTINED", status["state"]
                print("PASS Runtime startup reclaim: inactive, empty cgroup, CUDA context absent")
                print("VRAM after reclaim MiB", after.free_mib)
                print("External contexts preserved:", baseline_pids <= after.compute_pids)
                print("GPU state after reclaim:", status["state"])
                if after.compute_pids:
                    assert await runtime.admit(fake_plan()) == "gpu_external"
                    print("PASS existing external compute prevents subsequent admission")
            finally:
                await runtime.close()
        finally:
            # Only the uniquely named unit created by this script is stopped.
            ctl("stop", unit_name)
            unit_file.unlink()
            ctl("daemon-reload")
            print("Temporary unit removed")


if __name__ == "__main__":
    asyncio.run(main())
