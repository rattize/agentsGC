import type { ReactNode } from "react";
import { contentUrl } from "../../api/client";
import type { Asset } from "../../api/types";
import { describeLoadLimit, formatBytes } from "../../lib/format";
import { GlbViewer } from "./GlbViewer";
import { VoxelViewer } from "./VoxelViewer";

const MAX_MEDIA_BYTES = 64 * 1024 * 1024;

function DownloadLink({ asset }: { asset: Asset }) {
  return (
    <a href={contentUrl(asset.id, true)} download={asset.filename}>
      Download {asset.filename}
    </a>
  );
}

function MediaFigure({
  asset,
  kind,
  children,
}: {
  asset: Asset;
  kind: string;
  children: ReactNode;
}) {
  return (
    <figure className="viewer">
      <figcaption>
        {kind} · {asset.filename} · {formatBytes(asset.bytes)}
      </figcaption>
      {children}
      <DownloadLink asset={asset} />
    </figure>
  );
}

export function AssetViewer({ asset }: { asset: Asset }) {
  const format = asset.format.toLowerCase();
  const mediaType = asset.media_type.toLowerCase();

  if (format === "glb" || mediaType === "model/gltf-binary") {
    return <GlbViewer asset={asset} />;
  }

  if (
    format === "voxel-json" ||
    format === "voxel" ||
    mediaType === "application/vnd.creation-studio.voxel+json"
  ) {
    return <VoxelViewer asset={asset} />;
  }

  const limitMessage = describeLoadLimit(asset.bytes, MAX_MEDIA_BYTES, "file");

  if (mediaType.startsWith("image/") || ["png", "jpg", "jpeg", "webp", "gif"].includes(format)) {
    return (
      <MediaFigure asset={asset} kind="Image">
        {limitMessage === null ? (
          <img
            className="viewer__image"
            src={contentUrl(asset.id)}
            alt={`Preview of ${asset.filename}`}
            loading="lazy"
            decoding="async"
          />
        ) : (
          <p className="viewer__status">{limitMessage}</p>
        )}
      </MediaFigure>
    );
  }

  if (mediaType.startsWith("audio/") || ["wav", "ogg", "mp3", "flac"].includes(format)) {
    return (
      <MediaFigure asset={asset} kind="Audio">
        {limitMessage === null ? (
          <audio
            className="viewer__audio"
            controls
            preload="metadata"
            src={contentUrl(asset.id)}
            aria-label={`Audio preview of ${asset.filename}`}
          />
        ) : (
          <p className="viewer__status">{limitMessage}</p>
        )}
      </MediaFigure>
    );
  }

  if (mediaType.startsWith("video/") || ["mp4", "webm"].includes(format)) {
    return (
      <MediaFigure asset={asset} kind="Video">
        {limitMessage === null ? (
          <video
            className="viewer__video"
            controls
            preload="metadata"
            playsInline
            src={contentUrl(asset.id)}
            aria-label={`Video preview of ${asset.filename}`}
          />
        ) : (
          <p className="viewer__status">{limitMessage}</p>
        )}
      </MediaFigure>
    );
  }

  return (
    <MediaFigure asset={asset} kind="Unsupported preview">
      <p className="viewer__status">
        This format ({asset.format}, {asset.media_type}) cannot be displayed in
        the browser. Download the file to inspect it.
      </p>
    </MediaFigure>
  );
}
