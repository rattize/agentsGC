import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type ReactNode,
} from "react";
import type { JsonSchema, JsonValue } from "../api/types";
import {
  fieldControlId,
  fieldKind,
  getValueAtPath,
  humanizeLabel,
  isJsonObject,
  isObjectSchema,
  resolveRef,
  schemaEnum,
  schemaProperties,
  schemaRequired,
  schemaType,
  serializeDraft,
  setValueAtPath,
  type FormState,
} from "../lib/schemaForm";

function cloneJson(value: unknown): JsonValue {
  return JSON.parse(JSON.stringify(value)) as JsonValue;
}

function sameValue(left: JsonValue | undefined, right: unknown): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function formatOption(value: unknown): string {
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

function optionValue(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value);
}

function NumberInput({
  id,
  value,
  integer,
  minimum,
  maximum,
  describedBy: describedById,
  invalid,
  disabled,
  onChange,
}: {
  id: string;
  value: JsonValue | undefined;
  integer: boolean;
  minimum?: number;
  maximum?: number;
  describedBy: string;
  invalid: boolean;
  disabled: boolean;
  onChange: (value: JsonValue) => void;
}) {
  const [text, setText] = useState(() =>
    typeof value === "number" ? String(value) : "",
  );
  const last = useRef<JsonValue | undefined>(value);

  useEffect(() => {
    if (value !== last.current) {
      setText(typeof value === "number" ? String(value) : "");
      last.current = value;
    }
  }, [value]);

  return (
    <input
      id={id}
      type="number"
      step={integer ? 1 : "any"}
      min={minimum}
      max={maximum}
      value={text}
      onChange={(event) => {
        const raw = event.target.value;
        setText(raw);
        if (raw.trim() === "") {
          last.current = null;
          onChange(null);
          return;
        }
        const parsed = Number(raw);
        if (Number.isFinite(parsed)) {
          last.current = parsed;
          onChange(parsed);
        } else {
          last.current = raw;
          onChange(raw);
        }
      }}
      aria-invalid={invalid ? true : undefined}
      aria-describedby={describedById}
      disabled={disabled}
    />
  );
}

function ArrayScalarInput({
  id,
  value,
  itemType,
  describedBy: describedById,
  invalid,
  disabled,
  onChange,
}: {
  id: string;
  value: JsonValue | undefined;
  itemType: string | null;
  describedBy: string;
  invalid: boolean;
  disabled: boolean;
  onChange: (value: JsonValue) => void;
}) {
  const toText = (current: JsonValue | undefined): string =>
    Array.isArray(current) ? current.map((item) => String(item)).join(", ") : "";
  const [text, setText] = useState(() => toText(value));
  const last = useRef<JsonValue | undefined>(value);

  useEffect(() => {
    if (JSON.stringify(value) !== JSON.stringify(last.current)) {
      setText(toText(value));
      last.current = value;
    }
  }, [value]);

  return (
    <input
      id={id}
      type="text"
      value={text}
      onChange={(event) => {
        const raw = event.target.value;
        setText(raw);
        const parts = raw
          .split(",")
          .map((part) => part.trim())
          .filter((part) => part !== "");
        let next: JsonValue;
        if (itemType === "number" || itemType === "integer") {
          next = parts.map((part) => {
            const parsed = Number(part);
            return Number.isFinite(parsed) ? parsed : part;
          });
        } else if (itemType === "boolean") {
          next = parts.map(
            (part) => part.toLowerCase() === "true" || part === "1",
          );
        } else {
          next = parts;
        }
        last.current = next;
        onChange(next);
      }}
      aria-invalid={invalid ? true : undefined}
      aria-describedby={describedById}
      disabled={disabled}
    />
  );
}

function describedBy(id: string, hasError: boolean): string {
  return hasError ? `${id}-help ${id}-error` : `${id}-help`;
}

function FieldHelp({
  id,
  schema,
  error,
  children,
}: {
  id: string;
  schema: JsonSchema;
  error?: string;
  children?: ReactNode;
}) {
  const description =
    typeof schema.description === "string" ? schema.description : null;
  const hasDefault = schema.default !== undefined;
  return (
    <div className="field__help" id={`${id}-help`}>
      {description ? <p>{description}</p> : null}
      {hasDefault ? (
        <p>
          Default: <code>{JSON.stringify(schema.default)}</code>
        </p>
      ) : null}
      {children}
      {error ? (
        <p className="field__error" id={`${id}-error`}>
          <span aria-hidden="true">✕ </span>
          {error}
        </p>
      ) : null}
    </div>
  );
}

export interface JsonEditorProps {
  id: string;
  label: string;
  value: string;
  onChange: (text: string) => void;
  error?: string;
  help?: string;
  disabled?: boolean;
  rows?: number;
}

export function JsonEditor({
  id,
  label,
  value,
  onChange,
  error,
  help,
  disabled,
  rows = 8,
}: JsonEditorProps) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      <textarea
        id={id}
        className="json-editor"
        rows={rows}
        spellCheck={false}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={describedBy(id, Boolean(error))}
        disabled={disabled}
      />
      <div className="field__help" id={`${id}-help`}>
        {help ? <p>{help}</p> : null}
        {error ? (
          <p className="field__error" id={`${id}-error`}>
            <span aria-hidden="true">✕ </span>
            {error}
          </p>
        ) : null}
      </div>
    </div>
  );
}

interface FieldProps {
  root: JsonSchema;
  schema: JsonSchema;
  name: string;
  path: string[];
  state: FormState;
  errors: Record<string, string>;
  onChange: (next: FormState) => void;
  idPrefix: string;
  disabled: boolean;
  required: boolean;
}

function Field({
  root,
  schema,
  name,
  path,
  state,
  errors,
  onChange,
  idPrefix,
  disabled,
  required,
}: FieldProps) {
  const resolved = resolveRef(root, schema);
  const pathKey = path.join(".");
  const id = fieldControlId(idPrefix, pathKey);
  const error = errors[pathKey];
  const kind = fieldKind(root, name, schema);
  const label = humanizeLabel(name, resolved);
  const value = getValueAtPath(state.values, path);
  const requiredMark = required ? (
    <span className="required" aria-hidden="true">
      {" "}
      *
    </span>
  ) : null;

  const setValue = (next: JsonValue) => {
    onChange({ ...state, values: setValueAtPath(state.values, path, next) });
  };

  const setDraft = (text: string) => {
    const next: FormState = {
      ...state,
      drafts: { ...state.drafts, [pathKey]: text },
      parseErrors: { ...state.parseErrors },
    };
    if (text.trim() === "") {
      delete next.parseErrors[pathKey];
      next.values = setValueAtPath(state.values, path, null);
      onChange(next);
      return;
    }
    try {
      const parsed: JsonValue = JSON.parse(text) as JsonValue;
      delete next.parseErrors[pathKey];
      next.values = setValueAtPath(state.values, path, parsed);
      onChange(next);
    } catch {
      next.parseErrors[pathKey] = "Enter valid JSON.";
      onChange(next);
    }
  };

  if (kind === "object") {
    const properties = schemaProperties(resolved);
    const requiredNames = new Set(schemaRequired(resolved));
    return (
      <fieldset className="field field--group" aria-describedby={describedBy(id, Boolean(error))}>
        <legend>
          {label}
          {requiredMark}
        </legend>
        <div className="schema-form schema-form--nested">
          {properties.map(([childName, childSchema]) => (
            <Field
              key={childName}
              root={root}
              schema={childSchema}
              name={childName}
              path={[...path, childName]}
              state={state}
              errors={errors}
              onChange={onChange}
              idPrefix={idPrefix}
              disabled={disabled}
              required={requiredNames.has(childName)}
            />
          ))}
        </div>
        <FieldHelp id={id} schema={resolved} error={error} />
      </fieldset>
    );
  }

  if (kind === "boolean") {
    return (
      <div className="field">
        <label className="checkbox" htmlFor={id}>
          <input
            id={id}
            type="checkbox"
            checked={value === true}
            onChange={(event: ChangeEvent<HTMLInputElement>) =>
              setValue(event.target.checked)
            }
            aria-invalid={error ? true : undefined}
            aria-describedby={describedBy(id, Boolean(error))}
            disabled={disabled}
          />
          <span>
            {label}
            {requiredMark}
          </span>
        </label>
        <FieldHelp id={id} schema={resolved} error={error} />
      </div>
    );
  }

  if (kind === "array-enum") {
    const items = resolved.items;
    const itemSchema = isJsonObject(items) ? resolveRef(root, items as JsonSchema) : null;
    const options = itemSchema ? schemaEnum(itemSchema) : [];
    const selected = Array.isArray(value) ? value : [];
    const toggle = (option: unknown) => {
      const exists = selected.some((item) => sameValue(item, option));
      const next = exists
        ? selected.filter((item) => !sameValue(item, option))
        : [...selected, cloneJson(option)];
      setValue(next);
    };
    return (
      <fieldset className="field field--group" aria-describedby={describedBy(id, Boolean(error))}>
        <legend>
          {label}
          {requiredMark}
        </legend>
        <div className="checkbox-list">
          {options.map((option) => (
            <label className="checkbox" key={formatOption(option)}>
              <input
                type="checkbox"
                checked={selected.some((item) => sameValue(item, option))}
                onChange={() => toggle(option)}
                disabled={disabled}
              />
              <span>{formatOption(option)}</span>
            </label>
          ))}
        </div>
        <FieldHelp id={id} schema={resolved} error={error} />
      </fieldset>
    );
  }

  let control: ReactNode;
  switch (kind) {
    case "enum": {
      const options = schemaEnum(resolved);
      const current =
        value === undefined || value === null ? "" : optionValue(value);
      const known = options.some((option) => optionValue(option) === current);
      control = (
        <select
          id={id}
          value={known ? current : ""}
          onChange={(event) => {
            const raw = event.target.value;
            if (raw === "") {
              setValue(null);
              return;
            }
            const option = options.find(
              (item) => optionValue(item) === raw,
            );
            if (option !== undefined) setValue(cloneJson(option));
          }}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy(id, Boolean(error))}
          disabled={disabled}
        >
          {!required || !known ? (
            <option value="">{required ? "Select…" : "—"}</option>
          ) : null}
          {options.map((option) => (
            <option key={optionValue(option)} value={optionValue(option)}>
              {formatOption(option)}
            </option>
          ))}
        </select>
      );
      break;
    }
    case "integer":
    case "number": {
      control = (
        <NumberInput
          id={id}
          value={value}
          integer={kind === "integer"}
          minimum={
            typeof resolved.minimum === "number" ? resolved.minimum : undefined
          }
          maximum={
            typeof resolved.maximum === "number" ? resolved.maximum : undefined
          }
          describedBy={describedBy(id, Boolean(error))}
          invalid={Boolean(error)}
          disabled={disabled}
          onChange={setValue}
        />
      );
      break;
    }
    case "array-scalar": {
      const items = resolved.items;
      const itemSchema = isJsonObject(items) ? resolveRef(root, items as JsonSchema) : null;
      const itemType = itemSchema ? schemaType(itemSchema) : null;
      control = (
        <ArrayScalarInput
          id={id}
          value={value}
          itemType={itemType}
          describedBy={describedBy(id, Boolean(error))}
          invalid={Boolean(error)}
          disabled={disabled}
          onChange={setValue}
        />
      );
      break;
    }
    case "textarea":
      control = (
        <textarea
          id={id}
          rows={4}
          value={typeof value === "string" ? value : ""}
          onChange={(event) => setValue(event.target.value)}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy(id, Boolean(error))}
          disabled={disabled}
        />
      );
      break;
    case "json":
      return (
        <div className="field">
          <label htmlFor={id}>
            {label}
            {requiredMark}
          </label>
          <textarea
            id={id}
            className="json-editor"
            rows={6}
            spellCheck={false}
            value={state.drafts[pathKey] ?? serializeDraft(value)}
            onChange={(event) => setDraft(event.target.value)}
            aria-invalid={error ? true : undefined}
            aria-describedby={describedBy(id, Boolean(error))}
            disabled={disabled}
          />
          <FieldHelp id={id} schema={resolved} error={error}>
            <p>This part of the model schema has no dedicated control; edit it as JSON.</p>
          </FieldHelp>
        </div>
      );
    default:
      control = (
        <input
          id={id}
          type="text"
          value={typeof value === "string" ? value : ""}
          onChange={(event) => setValue(event.target.value)}
          aria-invalid={error ? true : undefined}
          aria-describedby={describedBy(id, Boolean(error))}
          disabled={disabled}
        />
      );
  }

  return (
    <div className="field">
      <label htmlFor={id}>
        {label}
        {requiredMark}
      </label>
      {control}
      <FieldHelp id={id} schema={resolved} error={error} />
    </div>
  );
}

export interface SchemaFormProps {
  schema: JsonSchema;
  state: FormState;
  onChange: (next: FormState) => void;
  errors?: Record<string, string>;
  idPrefix?: string;
  disabled?: boolean;
}

export function SchemaForm({
  schema,
  state,
  onChange,
  errors = {},
  idPrefix = "parameters",
  disabled = false,
}: SchemaFormProps) {
  const root = resolveRef(schema, schema);

  if (!isObjectSchema(root)) {
    const id = `${idPrefix}-root`;
    const error = errors[""] ?? state.parseErrors[""];
    return (
      <JsonEditor
        id={id}
        label="Parameters"
        value={state.drafts[""] ?? serializeDraft(state.values)}
        onChange={(text) => {
          const next: FormState = {
            ...state,
            drafts: { ...state.drafts, "": text },
            parseErrors: { ...state.parseErrors },
          };
          if (text.trim() === "") {
            delete next.parseErrors[""];
            next.values = {};
            onChange(next);
            return;
          }
          try {
            const parsed: JsonValue = JSON.parse(text) as JsonValue;
            if (!isJsonObject(parsed)) {
              next.parseErrors[""] = "Parameters must be a JSON object.";
            } else {
              delete next.parseErrors[""];
              next.values = parsed;
            }
          } catch {
            next.parseErrors[""] = "Enter valid JSON.";
          }
          onChange(next);
        }}
        error={error}
        help="This model's input schema is not an object; edit the parameters as JSON."
        disabled={disabled}
      />
    );
  }

  const required = new Set(schemaRequired(root));
  return (
    <div className="schema-form">
      {schemaProperties(root).map(([name, child]) => (
        <Field
          key={name}
          root={root}
          schema={child}
          name={name}
          path={[name]}
          state={state}
          errors={errors}
          onChange={onChange}
          idPrefix={idPrefix}
          disabled={disabled}
          required={required.has(name)}
        />
      ))}
    </div>
  );
}
