import { useEffect, useRef, useState } from "react";
import { contentUrl, isAbortError } from "../../api/client";
import type { Asset, Voxel } from "../../api/types";
import { describeLoadLimit, formatBytes } from "../../lib/format";
import { isRecord } from "../../lib/schemaForm";
import { supportsWebGL } from "../../lib/webgl";

const MAX_VOXEL_BYTES = 8 * 1024 * 1024;
export const VOXEL_CELL_LIMIT = 4096;

function isVoxelDocument(value: unknown): value is Voxel {
  return (
    isRecord(value) &&
    value.version === 1 &&
    Array.isArray(value.cells) &&
    Array.isArray(value.palette) &&
    Array.isArray(value.dimensions) &&
    Array.isArray(value.origin) &&
    typeof value.voxel_size === "number"
  );
}

export function VoxelPreview({ doc }: { doc: Voxel }) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [webgl] = useState(() => supportsWebGL());
  const cells = doc.cells;
  const thinned = cells.length > VOXEL_CELL_LIMIT;

  useEffect(() => {
    if (!webgl) return;
    const canvas = canvasRef.current;
    if (canvas === null) return;

    let disposed = false;
    let frame = 0;
    let cleanup: (() => void) | undefined;

    const boot = async () => {
      const THREE = await import("three");
      const { OrbitControls } = await import(
        "three/examples/jsm/controls/OrbitControls.js"
      );
      if (disposed) return;

      const renderer = new THREE.WebGLRenderer({ canvas, antialias: true });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      const scene = new THREE.Scene();
      scene.background = new THREE.Color(0x15181c);

      const [dx = 1, dy = 1, dz = 1] = doc.dimensions;
      const size = doc.voxel_size;
      const spanX = dx * size;
      const spanY = dy * size;
      const spanZ = dz * size;
      const center = new THREE.Vector3(spanX / 2, spanY / 2, spanZ / 2);

      const camera = new THREE.PerspectiveCamera(45, 1, 0.01, 10000);
      const radius = Math.max(spanX, spanY, spanZ, size);
      camera.position.set(
        center.x + radius * 1.7,
        center.y + radius * 1.2,
        center.z + radius * 1.7,
      );
      camera.lookAt(center);

      const controls = new OrbitControls(camera, canvas);
      controls.target.copy(center);
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;

      scene.add(new THREE.AmbientLight(0xffffff, 0.85));
      const light = new THREE.DirectionalLight(0xffffff, 1.4);
      light.position.set(radius, radius * 2, radius);
      scene.add(light);

      const geometry = new THREE.BoxGeometry(size * 0.94, size * 0.94, size * 0.94);
      const material = new THREE.MeshStandardMaterial({
        vertexColors: true,
        roughness: 0.85,
        metalness: 0,
      });
      const visibleCells = doc.cells.slice(0, VOXEL_CELL_LIMIT);
      const mesh = new THREE.InstancedMesh(
        geometry,
        material,
        Math.max(visibleCells.length, 1),
      );
      const matrix = new THREE.Matrix4();
      const color = new THREE.Color();
      visibleCells.forEach((cell, index) => {
        const [x = 0, y = 0, z = 0, palette = 0] = cell;
        matrix.makeTranslation(
          (x + 0.5) * size,
          (y + 0.5) * size,
          (z + 0.5) * size,
        );
        mesh.setMatrixAt(index, matrix);
        const rgba = doc.palette[palette]?.rgba ?? [200, 200, 200, 255];
        color.setRGB(
          (rgba[0] ?? 200) / 255,
          (rgba[1] ?? 200) / 255,
          (rgba[2] ?? 200) / 255,
        );
        mesh.setColorAt(index, color);
      });
      mesh.instanceMatrix.needsUpdate = true;
      if (mesh.instanceColor !== null) mesh.instanceColor.needsUpdate = true;
      scene.add(mesh);

      const resize = () => {
        const width = canvas.clientWidth || 480;
        const height = canvas.clientHeight || 320;
        renderer.setSize(width, height, false);
        camera.aspect = width / height;
        camera.updateProjectionMatrix();
      };
      resize();
      const observer =
        typeof ResizeObserver !== "undefined" ? new ResizeObserver(resize) : null;
      observer?.observe(canvas);

      const loop = () => {
        if (disposed) return;
        controls.update();
        renderer.render(scene, camera);
        frame = window.requestAnimationFrame(loop);
      };
      loop();

      cleanup = () => {
        observer?.disconnect();
        window.cancelAnimationFrame(frame);
        controls.dispose();
        renderer.dispose();
        geometry.dispose();
        material.dispose();
      };
    };

    boot().catch(() => {
      // The textual summary and download link remain available.
    });

    return () => {
      disposed = true;
      cleanup?.();
    };
  }, [doc, webgl]);

  return (
    <div className="voxel-viewer">
      <dl className="meta-grid">
        <div>
          <dt>Cells</dt>
          <dd>{cells.length.toLocaleString("en-US")}</dd>
        </div>
        <div>
          <dt>Dimensions</dt>
          <dd>{doc.dimensions.join(" × ")}</dd>
        </div>
        <div>
          <dt>Voxel size</dt>
          <dd>{doc.voxel_size} m</dd>
        </div>
        <div>
          <dt>Representation</dt>
          <dd>{doc.representation}</dd>
        </div>
      </dl>
      {thinned ? (
        <p className="notice" role="status">
          Showing the first {VOXEL_CELL_LIMIT.toLocaleString("en-US")} of{" "}
          {cells.length.toLocaleString("en-US")} cells (thinned for display).
        </p>
      ) : null}
      {webgl ? (
        <canvas
          ref={canvasRef}
          className="voxel-viewer__canvas"
          aria-label="Voxel preview. Drag to orbit and scroll to zoom."
        />
      ) : (
        <p className="viewer__status">
          The instanced 3D preview is not available in this browser. Download
          the voxel file to inspect it.
        </p>
      )}
    </div>
  );
}

type LoadState =
  | { status: "loading" }
  | { status: "ready"; doc: Voxel }
  | { status: "unsupported" }
  | { status: "error" };

export function VoxelViewer({ asset }: { asset: Asset }) {
  const [state, setState] = useState<LoadState>({ status: "loading" });
  const limitMessage = describeLoadLimit(
    asset.bytes,
    MAX_VOXEL_BYTES,
    "voxel file",
  );

  useEffect(() => {
    if (limitMessage !== null) {
      setState({ status: "unsupported" });
      return;
    }
    let cancelled = false;
    const controller = new AbortController();
    const url = new URL(contentUrl(asset.id), window.location.origin).toString();
    fetch(url, { credentials: "same-origin", signal: controller.signal })
      .then((response) => {
        if (!response.ok) throw new Error("The voxel file could not be loaded.");
        return response.json() as Promise<unknown>;
      })
      .then((data) => {
        if (cancelled) return;
        if (!isVoxelDocument(data)) {
          throw new Error("The voxel file is not valid.");
        }
        setState({ status: "ready", doc: data });
      })
      .catch((error: unknown) => {
        if (cancelled || isAbortError(error)) return;
        setState({ status: "error" });
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [asset.id, limitMessage]);

  return (
    <figure className="viewer">
      <figcaption>
        Voxel document · {asset.filename} · {formatBytes(asset.bytes)}
      </figcaption>
      {state.status === "loading" ? (
        <p className="viewer__status" role="status">
          Loading the voxel preview…
        </p>
      ) : null}
      {state.status === "ready" ? <VoxelPreview doc={state.doc} /> : null}
      {state.status === "unsupported" ? (
        <p className="viewer__status">{limitMessage}</p>
      ) : null}
      {state.status === "error" ? (
        <p className="viewer__status" role="alert">
          The voxel file could not be previewed. Download it to inspect it.
        </p>
      ) : null}
      <a href={contentUrl(asset.id, true)} download={asset.filename}>
        Download {asset.filename}
      </a>
    </figure>
  );
}
