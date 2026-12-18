"""Offline inference using Motius's public safetensors repackaging of MDM."""
import argparse
import os
from pathlib import Path

os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", type=Path, required=True)
    args = parser.parse_args()
    import numpy as np
    import torch
    from motius.models.mdm import MDMBundle
    from motius.pipelines.mdm.pipeline import MDMPipeline
    from motius.motion.representation.humanml import recover_from_ric

    assert torch.cuda.is_available()
    assert torch.cuda.mem_get_info()[0] >= 4 * 1024**3
    torch.cuda.set_per_process_memory_fraction(.33)
    torch.manual_seed(42)
    bundle = MDMBundle.from_pretrained(str(args.lab / "weights/mdm"))
    pipeline = MDMPipeline(bundle, device="cuda")
    motion = pipeline.infer_t2m(["a person walks forward and waves their right hand"], [80])[0]
    assert motion.shape == (80, 263) and np.isfinite(motion).all()
    joints = recover_from_ric(torch.from_numpy(motion), 22).numpy()
    assert joints.shape == (80, 22, 3) and np.isfinite(joints).all()
    assert np.max(np.abs(np.diff(joints, axis=0))) > 0
    np.savez_compressed(args.lab / "mdm-motion.npz", features=motion, joints=joints, fps=np.array(20))
    print("MDM: 80 frames, 22 joints, 20 fps, finite coordinates; peak CUDA",
          torch.cuda.max_memory_allocated() // 2**20, "MiB", flush=True)

if __name__ == "__main__":
    main()
