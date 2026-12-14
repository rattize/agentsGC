import type * as React from "react";

declare module "react" {
  namespace JSX {
    interface IntrinsicElements {
      "model-viewer": React.DetailedHTMLProps<
        React.HTMLAttributes<HTMLElement>,
        HTMLElement
      > & {
        src?: string;
        alt?: string;
        poster?: string;
        loading?: string;
        "camera-controls"?: string;
        "touch-action"?: string;
        "interaction-prompt"?: string;
        exposure?: string;
        "shadow-intensity"?: string;
        "environment-image"?: string;
      };
    }
  }
}

declare module "@google/model-viewer";
