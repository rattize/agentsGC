import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { VoxelPreview } from "./VoxelViewer";
import { voxelDocument } from "../../test/fixtures";

describe("VoxelPreview", () => {
  it("shows a visible thinning notice above the 4096-cell display cap", () => {
    render(<VoxelPreview doc={voxelDocument(5000)} />);

    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent(
      "Showing the first 4,096 of 5,000 cells (thinned for display).",
    );
    expect(screen.getByText("5,000")).toBeInTheDocument();
    expect(
      screen.getByText(/instanced 3D preview is not available in this browser/i),
    ).toBeInTheDocument();
  });

  it("does not claim thinning at or below the cap", () => {
    render(<VoxelPreview doc={voxelDocument(4096)} />);

    expect(screen.queryByText(/thinned/i)).not.toBeInTheDocument();
    expect(screen.getByText("4,096")).toBeInTheDocument();
  });
});
