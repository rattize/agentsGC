"""Opt-in read-only physical GPU admission probe; no real service is controlled."""
import asyncio
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from studio.contracts.runtime import RuntimeFault
from studio.runtime.fake import FakeAdapter, fake_plan
from studio.runtime.nvml import NvidiaSmiObserver
from studio.runtime.runtime import AdmissionWithdrawn, RuntimeService
from studio.runtime.units import FakeUnitController


async def noop_emit(_progress):
    pass


async def main():
    device = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], text=True
    ).splitlines()[0].strip()
    observer = NvidiaSmiObserver(device)
    before = observer.sample()
    assert before is not None and before.complete
    assert before.compute_pids, "requires an existing external GPU compute process"
    with TemporaryDirectory(prefix="creation-a16-") as directory:
        settings = {
            "mode": "nvml",
            "device_uuid": device,
            "lock_path": str(Path(directory) / "gpu.lock"),
            "unit": "creation-a16-observation-fixture.service",
            "auto_monitor": False,
        }
        adapter = FakeAdapter()
        unit = FakeUnitController(settings["unit"])
        runtime = RuntimeService(settings, {"mock": adapter}, units=unit, auto_monitor=False)
        await runtime.start()
        try:
            unit.stop_calls.clear()
            status = await runtime.status()
            print(json.dumps({k: status[k] for k in (
                "state", "simulated", "total_mib", "free_mib", "temperature_c",
                "external_compute_count"
            )}, sort_keys=True))
            assert status["state"] == "BLOCKED_EXTERNAL"
            assert status["simulated"] is False
            assert status["external_compute_count"] > 0
            plan = fake_plan()
            assert await runtime.admit(plan) == "gpu_external"
            try:
                await runtime.execute(plan, noop_emit)
            except AdmissionWithdrawn as fault:
                assert fault.wait_reason == "gpu_external"
            else:
                raise AssertionError("external GPU activity did not withdraw execution")
            assert not unit.start_calls and not unit.stop_calls
            assert not adapter.load_calls and not adapter.run_calls
            print("PASS external admission and execute withdrawal; no unit or adapter action")
            cpu = fake_plan(lane="cpu", fence="cpu-probe")
            assert await runtime.admit(cpu) is None
            await runtime.execute(cpu, noop_emit)
            assert len(adapter.run_calls) == 1 and adapter.run_calls[0].lane == "cpu"
            print("PASS CPU execution while GPU is blocked")
            other = RuntimeService(settings, {"mock": FakeAdapter()},
                                   units=FakeUnitController(settings["unit"]), auto_monitor=False)
            try:
                await other.start()
            except RuntimeFault as fault:
                assert fault.code == "CONFLICT"
            else:
                await other.close()
                raise AssertionError("second runtime acquired GPU lock")
            print("PASS second runtime refused by isolated host lock")
        finally:
            await runtime.close()
    after = observer.sample()
    assert after is not None and after.complete
    print("GPU contexts before/after:", len(before.compute_pids), len(after.compute_pids or ()))
    print("Previously observed contexts still present:", before.compute_pids <= (after.compute_pids or frozenset()))


if __name__ == "__main__":
    asyncio.run(main())
