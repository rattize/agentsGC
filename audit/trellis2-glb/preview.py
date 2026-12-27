import numpy as np
import torch
import nvdiffrast.torch as dr
import trimesh
from PIL import Image

scene = trimesh.load("crown.glb", force="scene", process=False)
mesh, = scene.geometry.values()
assert np.isfinite(mesh.vertices).all() and mesh.faces.min() >= 0 and mesh.faces.max() < len(mesh.vertices)
assert np.isfinite(mesh.visual.uv).all()
mat = mesh.visual.material
for image in (mat.baseColorTexture, mat.metallicRoughnessTexture):
    image.load()
    print("texture",image.size, image.mode, np.asarray(image).std(axis=(0,1)))
print("mesh",len(mesh.vertices),len(mesh.faces), "bounds",mesh.bounds, "area",mesh.area)
v = torch.tensor(mesh.vertices-mesh.bounds.mean(0),device="cuda",dtype=torch.float32)
faces = torch.tensor(mesh.faces,device="cuda",dtype=torch.int32)
normals = torch.tensor(mesh.vertex_normals.copy(),device="cuda",dtype=torch.float32)
uv = torch.tensor(mesh.visual.uv,device="cuda",dtype=torch.float32)
tex = torch.tensor(np.array(mat.baseColorTexture.convert("RGB"))[::-1].copy(),device="cuda",dtype=torch.float32)[None]/255
ctx = dr.RasterizeCudaContext()
views = []
for angle in (0.35, 2.6):
    c,s = np.cos(angle), np.sin(angle)
    rot = torch.tensor([[c,0,-s],[.32*s,.947,.32*c],[.947*s,-.32,.947*c]],device="cuda",dtype=torch.float32)
    xyz = v @ rot.T
    xyz = xyz * (0.9/xyz.abs().max())
    xyz[:,2] *= -1
    clip = torch.cat([xyz,torch.ones_like(xyz[:,:1])],dim=1)
    rast,_ = dr.rasterize(ctx,clip[None],faces,[768,768])
    coords,_ = dr.interpolate(uv[None],rast,faces)
    rgb = dr.texture(tex,coords,filter_mode="linear")
    n,_ = dr.interpolate((normals @ rot.T)[None],rast,faces)
    light = (n * n.new_tensor([-.42,.65,.64])).sum(-1,keepdim=True).clamp(0,1)
    rgb = torch.where(rast[...,3:] > 0,rgb*(.52+.48*light),.16)
    views.append((rgb[0].flip(0).clamp(0,1)*255).byte().cpu().numpy())
Image.fromarray(np.concatenate(views,1)).save("crown-preview.png")
