import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import type { JsonSchema } from "../api/types";
import { SchemaForm } from "../components/SchemaForm";
import { initialFormState, validateForm } from "../lib/schemaForm";

function Harness({ schema }: { schema: JsonSchema }) {
  const [state, setState] = useState(() => initialFormState(schema));
  return (
    <SchemaForm
      schema={schema}
      state={state}
      onChange={setState}
      errors={validateForm(schema, state)}
    />
  );
}

const SCALAR_ENUM_SCHEMA: JsonSchema = {
  type: "object",
  required: ["prompt"],
  properties: {
    prompt: {
      type: "string",
      minLength: 1,
      maxLength: 2000,
      title: "Prompt",
    },
    seed: {
      type: "integer",
      minimum: 0,
      maximum: 4294967295,
      default: 0,
      title: "Seed",
    },
    simulate: {
      type: "string",
      enum: ["ok", "failure", "crash", "oom", "stall"],
      default: "ok",
      title: "Simulation",
    },
  },
};

describe("SchemaForm", () => {
  it("renders scalar and enum controls with schema defaults", async () => {
    const user = userEvent.setup();
    render(<Harness schema={SCALAR_ENUM_SCHEMA} />);

    const prompt = screen.getByLabelText(/prompt/i);
    expect(prompt.tagName).toBe("TEXTAREA");

    const seed = screen.getByLabelText(/seed/i);
    expect(seed).toHaveValue(0);

    const simulation = screen.getByLabelText(/simulation/i);
    expect(simulation).toHaveValue("ok");
    expect(screen.getByRole("option", { name: "failure" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: "oom" })).toBeInTheDocument();

    // Client-side validation is reported inline for a required scalar.
    expect(screen.getByText("This field is required.")).toBeInTheDocument();
    await user.type(prompt, "a red fox");
    expect(screen.queryByText("This field is required.")).not.toBeInTheDocument();

    // Defaults are visible, not just applied silently.
    expect(screen.getAllByText(/Default:/).length).toBeGreaterThanOrEqual(2);
  });

  it("falls back to a JSON editor for unknown schema constructs", () => {
    const schema: JsonSchema = {
      type: "object",
      properties: {
        advanced: {
          title: "Advanced",
          oneOf: [{ type: "string" }, { type: "number" }],
        },
      },
    };
    render(<Harness schema={schema} />);

    const editor = screen.getByLabelText(/advanced/i);
    expect(editor.tagName).toBe("TEXTAREA");
    expect(
      screen.getByText(/no dedicated control; edit it as JSON/i),
    ).toBeInTheDocument();

    fireEvent.change(editor, { target: { value: "{" } });
    expect(screen.getByText("Enter valid JSON.")).toBeInTheDocument();

    fireEvent.change(editor, { target: { value: '{"nested": true}' } });
    expect(screen.queryByText("Enter valid JSON.")).not.toBeInTheDocument();
  });

  it("renders arrays of scalars and arrays of enums", async () => {
    const user = userEvent.setup();
    const schema: JsonSchema = {
      type: "object",
      properties: {
        tags: {
          type: "array",
          items: { type: "string" },
          title: "Tags",
        },
        modes: {
          type: "array",
          items: { type: "string", enum: ["fast", "slow"] },
          title: "Modes",
        },
      },
    };
    render(<Harness schema={schema} />);

    const tags = screen.getByLabelText(/tags/i);
    expect(tags.tagName).toBe("INPUT");
    await user.type(tags, "one, two");
    expect(tags).toHaveValue("one, two");

    expect(screen.getByRole("checkbox", { name: "fast" })).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "slow" })).toBeInTheDocument();
  });
});
