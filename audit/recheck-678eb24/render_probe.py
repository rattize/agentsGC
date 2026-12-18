"""Create local visual inspection artifacts from actual model outputs."""
import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation, PillowWriter
import numpy as np


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", type=Path, required=True)
    args = parser.parse_args()
    lab = args.lab
    model = json.loads((lab / "trellis-studio.voxel.json").read_text())
    grid = np.zeros(model["dimensions"], dtype=bool)
    cells = np.asarray(model["cells"])[:, :3]
    grid[tuple(cells.T)] = True
    fig = plt.figure(figsize=(8, 8))
    ax = fig.add_subplot(projection="3d")
    ax.voxels(grid.transpose(0, 2, 1), facecolors="#bc966c", edgecolor=None)
    ax.set_box_aspect((1, 1, 1))
    ax.view_init(elev=24, azim=38)
    ax.set_axis_off()
    ax.set_title("TRELLIS v1 stage 1 • actual occupancy (8,234 cells)")
    fig.savefig(lab / "trellis-preview.png", dpi=130, bbox_inches="tight")
    plt.close(fig)

    with np.load(lab / "mdm-motion.npz", allow_pickle=False) as motion:
        joints = motion["joints"]
        fps = int(motion["fps"])
    chains = ((0, 2, 5, 8, 11), (0, 1, 4, 7, 10), (0, 3, 6, 9, 12, 15),
              (9, 14, 17, 19, 21), (9, 13, 16, 18, 20))
    fig = plt.figure(figsize=(6, 6))
    ax = fig.add_subplot(projection="3d")
    points = joints[..., [0, 2, 1]]
    low = points.min(axis=(0, 1))
    high = points.max(axis=(0, 1))
    center = (low + high) / 2
    radius = max(high - low) * .6
    ax.set_xlim(center[0] - radius, center[0] + radius)
    ax.set_ylim(center[1] - radius, center[1] + radius)
    ax.set_zlim(center[2] - radius, center[2] + radius)
    ax.set_box_aspect((1, 1, 1))
    ax.view_init(elev=17, azim=-65)
    ax.set_title("MDM • actual 22-joint motion")
    lines = [ax.plot([], [], [], marker="o", markersize=3, lw=2)[0] for _ in chains]

    def frame(i):
        for line, chain in zip(lines, chains):
            line.set_data_3d(*points[i, chain].T)
        return lines

    animation = FuncAnimation(fig, frame, frames=len(points), interval=1000 / fps, blit=False)
    animation.save(lab / "mdm-preview.gif", writer=PillowWriter(fps=fps), dpi=90)
    plt.close(fig)
    print("Previews written")


if __name__ == "__main__":
    main()
