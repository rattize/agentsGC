"""Independent, opt-in shared-policy test with real NVML and systemd.

The adapter is a controlled fixture; its managed child has a genuine CUDA
context and a descendant. No existing service is contacted or controlled.
"""
import asyncio
import os
import subprocess
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from studio.contracts.runtime import RuntimeFault
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import NvidiaSmiObserver
from studio.runtime.runtime import RuntimeService
from studio.runtime.units import SystemdUnitController


WORKER = """
import subprocess, time, torch
torch.cuda.set_per_process_memory_fraction(0.05)
x = torch.ones(4 * 1024 * 1024, device='cuda')
torch.cuda.synchronize()
child = subprocess.Popen(['/usr/bin/sleep', '90'])
time.sleep(90)
"""


def ctl(*args):
    return subprocess.run(["systemctl", "--user", *args], check=True,
                          capture_output=True, text=True, timeout=30)


async def noop_emit(_progress):
    pass


class LiveFixture(FakeAdapter):
    def __init__(self, unit, observer):
        super().__init__()
        self.unit = unit
        self.observer = observer
        self.contexts = []

    async def load(self, plan):
        await super().load(plan)
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            sample = self.observer.sample()
            owned = set(self.unit.cgroup_pids())
            if sample and sample.complete and len(owned) >= 2:
                contexts = sample.compute_pids & owned
                if contexts:
                    self.contexts.append(contexts)
                    return
            await asyncio.sleep(.1)
        raise AssertionError("CUDA context not observed")


async def wait_until(predicate, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(.1)
    raise AssertionError("condition not reached")


async def main():
    device = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], text=True
    ).splitlines()[0].strip()
    observer = NvidiaSmiObserver(device)
    baseline = observer.sample()
    assert baseline and baseline.complete and baseline.compute_pids
    assert baseline.free_mib > 8192 and baseline.temperature_c < 75
    unit_name = f"creation-a16-independent-{uuid.uuid4().hex}.service"
    unit_dir = Path(f"/run/user/{os.getuid()}/systemd/user")
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / unit_name
    python = Path.home() / "ComfyUI/.venv/bin/python"
    with TemporaryDirectory(prefix="creation-a16-independent-") as folder:
        root = Path(folder)
        worker = root / "worker.py"
        worker.write_text(WORKER)
        with unit_path.open("x") as stream:
            stream.write(f"""[Unit]
Description=Creation Studio independent shared-policy probe
[Service]
Type=simple
ExecStart={python} -B {worker}
Environment=CUDA_VISIBLE_DEVICES={device}
Environment=PYTHONDONTWRITEBYTECODE=1
KillMode=control-group
Restart=no
TimeoutStopSec=5
RuntimeMaxSec=90
""")
        unit = SystemdUnitController(unit_name)
        adapter = LiveFixture(unit, observer)
        settings = {"mode": "nvml", "device_uuid": device, "unit_scope": "user",
                    "unit": unit_name, "lock_path": str(root / "gpu.lock"),
                    "external_compute_policy": "shared", "idle_seconds": 2,
                    "sample_interval_seconds": .25, "stop_grace_seconds": 5,
                    "recovery_grace_seconds": 10}
        runtime = RuntimeService(settings, {"mock": adapter})
        try:
            ctl("daemon-reload")
            await runtime.start()
            initial = await runtime.status()
            assert initial["state"] == "IDLE" and initial["external_compute_count"] > 0
            first = fake_plan(peak_vram_mib=1024, timeout_seconds=45)
            assert await runtime.admit(first) is None
            await runtime.execute(first, noop_emit)
            await runtime.finish(first.fence, keep_warm=True)
            first_pid = unit.main_pid()
            assert first_pid and (await runtime.status())["state"] == "RESIDENT_IDLE"
            second = fake_plan(fence="second", job_id="00000000-0000-4000-8000-000000000002",
                               peak_vram_mib=1024)
            assert await runtime.admit(second) is None
            await runtime.execute(second, noop_emit)
            await runtime.finish(second.fence, keep_warm=True)
            assert unit.main_pid() == first_pid and len(adapter.load_calls) == 1
            print("PASS cold admission and warm reuse, external contexts:",
                  initial["external_compute_count"])
            await wait_until(lambda: not unit.is_active())
            await wait_until(lambda: not unit.cgroup_pids())
            after_idle = observer.sample()
            assert after_idle and after_idle.complete
            assert not adapter.contexts[0] & after_idle.compute_pids
            assert (await runtime.status())["state"] == "IDLE"
            print("PASS idle stop and CUDA context disappearance")
            third = fake_plan(fence="third", job_id="00000000-0000-4000-8000-000000000003",
                              peak_vram_mib=1024, timeout_seconds=45)
            adapter.run_gate = asyncio.Event()
            task = asyncio.create_task(runtime.execute(third, noop_emit))
            await wait_until(lambda: len(adapter.run_calls) == 3, seconds=30)
            await runtime.cancel(third.fence)
            try:
                await task
            except RuntimeFault as exc:
                assert exc.code == "CANCELLED"
            else:
                raise AssertionError("cancelled execute returned successfully")
            await runtime.finish(third.fence, keep_warm=False)
            assert not unit.is_active() and not unit.cgroup_pids()
            final = observer.sample()
            assert final and final.complete
            assert not adapter.contexts[-1] & final.compute_pids
            assert (await runtime.status())["state"] == "IDLE"
            print("PASS cancel, verified CUDA/cgroup cleanup")
            print("External contexts preserved:", baseline.compute_pids <= final.compute_pids)
            print("VRAM before/after MiB:", baseline.free_mib, final.free_mib)
        finally:
            await runtime.close()
            ctl("stop", unit_name)
            unit_path.unlink()
            ctl("daemon-reload")
            print("Temporary unit removed")


if __name__ == "__main__":
    asyncio.run(main())
