import { useEffect, useRef, useState } from "react";
import { contentUrl } from "../../api/client";
import type { Asset } from "../../api/types";
import { describeLoadLimit, formatBytes } from "../../lib/format";
import { supportsWebGL } from "../../lib/webgl";

const MAX_GLB_BYTES = 32 * 1024 * 1024;

let modelViewerPromise: Promise<void> | null = null;

function ensureModelViewer(): Promise<void> {
  if (modelViewerPromise === null) {
    modelViewerPromise = import("@google/model-viewer")
      .then(() => undefined)
      .catch((error: unknown) => {
        modelViewerPromise = null;
        throw error;
      });
  }
  return modelViewerPromise;
}

type Status = "loading" | "ready" | "unsupported" | "error";

export function GlbViewer({ asset }: { asset: Asset }) {
  const [status, setStatus] = useState<Status>("loading");
  const elementRef = useRef<HTMLElement | null>(null);
  const limitMessage = describeLoadLimit(asset.bytes, MAX_GLB_BYTES, "GLB file");

  useEffect(() => {
    if (limitMessage !== null) {
      setStatus("unsupported");
      return;
    }
    if (!supportsWebGL()) {
      setStatus("unsupported");
      return;
    }
    let cancelled = false;
    setStatus("loading");
    ensureModelViewer()
      .then(() => {
        if (!cancelled) setStatus("ready");
      })
      .catch(() => {
        if (!cancelled) setStatus("error");
      });
    return () => {
      cancelled = true;
    };
  }, [asset.id, limitMessage]);

  useEffect(() => {
    if (status !== "ready") return;
    const element = elementRef.current;
    if (element === null) return;
    const onError = () => setStatus("error");
    element.addEventListener("error", onError);
    return () => element.removeEventListener("error", onError);
  }, [status]);

  return (
    <figure className="viewer">
      <figcaption>
        3D model · {asset.filename} · {formatBytes(asset.bytes)}
      </figcaption>
      {status === "ready" ? (
        <model-viewer
          ref={elementRef}
          className="viewer__model"
          src={contentUrl(asset.id)}
          alt={`3D model ${asset.filename}`}
          camera-controls=""
          touch-action="pan-y"
          interaction-prompt="auto"
          shadow-intensity="1"
          exposure="1"
        />
      ) : null}
      {status === "loading" ? (
        <p className="viewer__status" role="status">
          Loading the 3D viewer…
        </p>
      ) : null}
      {status === "unsupported" ? (
        <p className="viewer__status">
          {limitMessage ??
            "The 3D viewer is not available in this browser. Download the file to inspect it."}
        </p>
      ) : null}
      {status === "error" ? (
        <p className="viewer__status" role="alert">
          The GLB file could not be rendered. Download it and open it in a 3D
          application.
        </p>
      ) : null}
      {status === "ready" ? (
        <p className="viewer__hint">
          Drag to orbit and scroll or pinch to zoom. The download link is always
          available.
        </p>
      ) : null}
      <a href={contentUrl(asset.id, true)} download={asset.filename}>
        Download {asset.filename}
      </a>
    </figure>
  );
}
