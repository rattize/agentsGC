"""Offline 512px TRELLIS.2 pipeline with locally prepared alpha image."""
from pathlib import Path
import json
import sys
import time
import types
import torch
from PIL import Image

root = Path(__file__).resolve().parent
lab = root.parent
src = lab / "TRELLIS2/trellis2"
for name, path in (("trellis2", src), ("trellis2.pipelines", src / "pipelines")):
    pkg = types.ModuleType(name)
    pkg.__path__ = [str(path)]
    sys.modules[name] = pkg

from trellis2 import models
from trellis2.modules.image_feature_extractor import DinoV3FeatureExtractor
from trellis2.pipelines import samplers
from trellis2.pipelines.trellis2_image_to_3d import Trellis2ImageTo3DPipeline
import o_voxel

def stats(stage):
    torch.cuda.synchronize()
    print(stage, round(time.monotonic()-start, 2), "s, peak allocated/reserved MiB",
          torch.cuda.max_memory_allocated()/2**20, torch.cuda.max_memory_reserved()/2**20, flush=True)

@torch.no_grad()
def infer():
    weight = lab / "weights/trellis2-4b"
    cfg = json.loads((weight / "pipeline.json").read_text())["args"]
    loaded = {}
    for name, path in cfg["models"].items():
        if name.endswith("_1024"):
            continue
        if name == "sparse_structure_decoder":
            path = lab / "weights/trellis-shared-decoder/ckpts" / Path(path).name
        loaded[name] = models.from_pretrained(str(weight / path)).eval()
        print("loaded", name, flush=True)
    extractor = DinoV3FeatureExtractor(str(lab / "weights/dinov3-vitl16"), image_size=512)
    if not hasattr(extractor.model, "layer"):
        object.__setattr__(extractor.model, "layer", extractor.model.model.layer)
    args = {}
    for name in ("sparse_structure", "shape_slat", "tex_slat"):
        key = name + "_sampler"
        args[key] = getattr(samplers, cfg[key]["name"])(**cfg[key]["args"])
        args[key + "_params"] = cfg[key]["params"]
    pipe = Trellis2ImageTo3DPipeline(models=loaded, image_cond_model=extractor,
        shape_slat_normalization=cfg["shape_slat_normalization"],
        tex_slat_normalization=cfg["tex_slat_normalization"], low_vram=True, **args)
    pipe.cuda()
    stats("loaded")
    mesh = pipe.run(Image.open(lab/"trellis2-input.png").convert("RGB"), seed=42,
                    pipeline_type="512", preprocess_image=False)[0]
    stats("inference")
    print("raw", mesh.vertices.shape, mesh.faces.shape, mesh.attrs.shape)
    data = {k: getattr(mesh,k).cpu() for k in ("vertices","faces","attrs","coords")}
    data.update(layout=mesh.layout, voxel_size=mesh.voxel_size)
    torch.save(data,root/"mesh.pt")

@torch.no_grad()
def export():
    d = torch.load(root/"mesh.pt", map_location="cuda", weights_only=False)
    glb = o_voxel.postprocess.to_glb(vertices=d["vertices"], faces=d["faces"],
        attr_volume=d["attrs"], coords=d["coords"], attr_layout=d["layout"],
        voxel_size=d["voxel_size"], aabb=[[-.5]*3,[.5]*3], decimation_target=100000,
        texture_size=1024, remesh=False, verbose=True)
    glb.export(root/"crown.glb", extension_webp=False)
    stats("export")

if __name__ == "__main__":
    start = time.monotonic()
    torch.cuda.set_per_process_memory_fraction(.75)
    if "--export" not in sys.argv:
        infer()
        torch.cuda.empty_cache()
    export()
