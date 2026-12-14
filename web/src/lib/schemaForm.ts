/**
 * Derives a form from a JSON Schema (Draft 2020-12 subset).
 *
 * Supported: scalar strings, numbers/integers, booleans, enums, arrays of
 * scalars/enums and nested objects with declared properties.  Anything else
 * (oneOf/anyOf/allOf, free-form objects, arrays of objects, unknown types)
 * falls back to a JSON editor so no information is silently dropped.
 *
 * The module is intentionally framework-free so the same rules drive both the
 * rendered form and client-side validation.
 */
import type { JsonObject, JsonSchema, JsonValue } from "../api/types";

export interface FormState {
  values: JsonObject;
  /** Raw text for every field rendered as a JSON editor. */
  drafts: Record<string, string>;
  /** JSON syntax errors keyed by dotted path. */
  parseErrors: Record<string, string>;
}

export type FieldKind =
  | "enum"
  | "boolean"
  | "number"
  | "integer"
  | "text"
  | "textarea"
  | "array-enum"
  | "array-scalar"
  | "object"
  | "json";

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function isJsonObject(value: unknown): value is JsonObject {
  return isRecord(value);
}

function asSchema(value: unknown): JsonSchema | null {
  return isRecord(value) ? (value as JsonSchema) : null;
}

export function resolveRef(root: JsonSchema, schema: JsonSchema): JsonSchema {
  let current = schema;
  let hops = 0;
  while (
    typeof current.$ref === "string" &&
    current.$ref.startsWith("#/") &&
    hops < 20
  ) {
    const parts = current.$ref
      .slice(2)
      .split("/")
      .map((part) => part.replaceAll("~1", "/").replaceAll("~0", "~"));
    let target: unknown = root;
    for (const part of parts) {
      if (!isRecord(target)) return schema;
      target = target[part];
    }
    const next = asSchema(target);
    if (next === null) return schema;
    current = next;
    hops += 1;
  }
  return current;
}

export function schemaProperties(schema: JsonSchema): [string, JsonSchema][] {
  const properties = schema.properties;
  if (!isRecord(properties)) return [];
  const result: [string, JsonSchema][] = [];
  for (const [name, value] of Object.entries(properties)) {
    const child = asSchema(value);
    if (child !== null) result.push([name, child]);
  }
  return result;
}

export function schemaRequired(schema: JsonSchema): string[] {
  return Array.isArray(schema.required)
    ? schema.required.filter((item): item is string => typeof item === "string")
    : [];
}

export function schemaEnum(schema: JsonSchema): unknown[] {
  return Array.isArray(schema.enum) ? schema.enum : [];
}

export function schemaType(schema: JsonSchema): string | null {
  return typeof schema.type === "string" ? schema.type : null;
}

export function isObjectSchema(schema: JsonSchema): boolean {
  return schemaType(schema) === "object" && schemaProperties(schema).length > 0;
}

export function isFallbackField(root: JsonSchema, schema: JsonSchema): boolean {
  const resolved = resolveRef(root, schema);
  if (
    resolved.oneOf !== undefined ||
    resolved.anyOf !== undefined ||
    resolved.allOf !== undefined ||
    resolved.not !== undefined ||
    resolved.if !== undefined ||
    resolved.const !== undefined
  ) {
    return true;
  }
  if (schemaEnum(resolved).length > 0) return false;
  const type = schemaType(resolved);
  if (type === "object") return !isObjectSchema(resolved);
  if (type === "array") {
    const items = asSchema(resolved.items);
    if (items === null) return true;
    const itemResolved = resolveRef(root, items);
    if (schemaEnum(itemResolved).length > 0) return false;
    const itemType = schemaType(itemResolved);
    return !(
      itemType === "string" ||
      itemType === "number" ||
      itemType === "integer" ||
      itemType === "boolean"
    );
  }
  return !(
    type === "string" ||
    type === "number" ||
    type === "integer" ||
    type === "boolean"
  );
}

function isLongText(name: string, schema: JsonSchema): boolean {
  const maxLength =
    typeof schema.maxLength === "number" ? schema.maxLength : undefined;
  if (maxLength !== undefined && maxLength > 200) return true;
  return /prompt|description|text|notes?|caption/i.test(name);
}

export function fieldKind(
  root: JsonSchema,
  name: string,
  schema: JsonSchema,
): FieldKind {
  const resolved = resolveRef(root, schema);
  if (isFallbackField(root, schema)) return "json";
  if (schemaEnum(resolved).length > 0) return "enum";
  const type = schemaType(resolved);
  if (type === "boolean") return "boolean";
  if (type === "integer") return "integer";
  if (type === "number") return "number";
  if (type === "string") return isLongText(name, resolved) ? "textarea" : "text";
  if (type === "array") {
    const items = asSchema(resolved.items);
    if (items === null) return "json";
    const itemResolved = resolveRef(root, items);
    if (schemaEnum(itemResolved).length > 0) return "array-enum";
    const itemType = schemaType(itemResolved);
    if (
      itemType === "string" ||
      itemType === "number" ||
      itemType === "integer" ||
      itemType === "boolean"
    ) {
      return "array-scalar";
    }
    return "json";
  }
  if (type === "object") return isObjectSchema(resolved) ? "object" : "json";
  return "json";
}

export function humanizeLabel(name: string, schema: JsonSchema): string {
  if (typeof schema.title === "string" && schema.title.trim() !== "") {
    return schema.title;
  }
  const words = name.replaceAll(/[_-]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function cloneValue(value: unknown): JsonValue {
  if (value === undefined) return null;
  return JSON.parse(JSON.stringify(value)) as JsonValue;
}

function defaultValueFor(root: JsonSchema, schema: JsonSchema): JsonValue | undefined {
  const resolved = resolveRef(root, schema);
  if (resolved.default !== undefined) return cloneValue(resolved.default);
  if (isObjectSchema(resolved)) {
    const result: JsonObject = {};
    for (const [name, child] of schemaProperties(resolved)) {
      const childDefault = defaultValueFor(root, child);
      if (childDefault !== undefined) result[name] = childDefault;
    }
    return Object.keys(result).length > 0 ? result : undefined;
  }
  return undefined;
}

export function applyDefaults(schema: JsonSchema): JsonObject {
  const value = defaultValueFor(schema, schema);
  return isJsonObject(value) ? value : {};
}

function mergeObjects(base: JsonObject, override: JsonObject): JsonObject {
  const result: JsonObject = { ...base };
  for (const [key, value] of Object.entries(override)) {
    const current = result[key];
    if (isJsonObject(current) && isJsonObject(value)) {
      result[key] = mergeObjects(current, value);
    } else {
      result[key] = value;
    }
  }
  return result;
}

export function serializeDraft(value: JsonValue | undefined): string {
  if (value === undefined) return "";
  return JSON.stringify(value, null, 2);
}

function collectFallbackDrafts(
  root: JsonSchema,
  schema: JsonSchema,
  value: JsonValue | undefined,
  path: string[],
  drafts: Record<string, string>,
): void {
  const resolved = resolveRef(root, schema);
  if (isFallbackField(root, schema)) {
    drafts[path.join(".")] = serializeDraft(value);
    return;
  }
  const kind = fieldKind(root, path.at(-1) ?? "", resolved);
  if (kind === "object") {
    const object = isJsonObject(value) ? value : {};
    for (const [name, child] of schemaProperties(resolved)) {
      collectFallbackDrafts(root, child, object[name], [...path, name], drafts);
    }
  }
}

export function initialFormState(
  schema: JsonSchema,
  initial?: JsonObject,
): FormState {
  const root = resolveRef(schema, schema);
  if (!isObjectSchema(root)) {
    const value: JsonValue = initial ?? null;
    return {
      values: isJsonObject(value) ? value : {},
      drafts: { "": serializeDraft(value) },
      parseErrors: {},
    };
  }
  const base = applyDefaults(root);
  const values = initial ? mergeObjects(base, initial) : base;
  const drafts: Record<string, string> = {};
  collectFallbackDrafts(root, root, values, [], drafts);
  return { values, drafts, parseErrors: {} };
}

export function getValueAtPath(values: JsonObject, path: string[]): JsonValue | undefined {
  let current: JsonValue | undefined = values;
  for (const key of path) {
    if (!isJsonObject(current)) return undefined;
    current = current[key];
  }
  return current;
}

export function setValueAtPath(
  values: JsonObject,
  path: string[],
  value: JsonValue,
): JsonObject {
  if (path.length === 0) {
    return isJsonObject(value) ? value : {};
  }
  const [head, ...rest] = path;
  if (head === undefined) return values;
  if (rest.length === 0) {
    return { ...values, [head]: value };
  }
  const child = values[head];
  const nextChild = isJsonObject(child) ? child : {};
  return { ...values, [head]: setValueAtPath(nextChild, rest, value) };
}

function isEmptyValue(value: JsonValue | undefined): boolean {
  return value === undefined || value === null || value === "";
}

function joinPath(path: string[]): string {
  return path.join(".");
}

function describeExpected(schema: JsonSchema): string {
  if (schemaEnum(schema).length > 0) {
    return `one of: ${schemaEnum(schema).map((item) => String(item)).join(", ")}`;
  }
  const type = schemaType(schema);
  return type ?? "a valid value";
}

function validateValue(
  root: JsonSchema,
  schema: JsonSchema,
  value: JsonValue | undefined,
  path: string[],
  errors: Record<string, string>,
  required: boolean,
): void {
  const resolved = resolveRef(root, schema);
  if (isEmptyValue(value)) {
    if (required) errors[joinPath(path)] = "This field is required.";
    return;
  }
  if (isFallbackField(root, schema)) return;

  const enumValues = schemaEnum(resolved);
  if (enumValues.length > 0) {
    if (!enumValues.some((item) => JSON.stringify(item) === JSON.stringify(value))) {
      errors[joinPath(path)] = `Choose ${describeExpected(resolved)}.`;
    }
    return;
  }

  const type = schemaType(resolved);
  if (type === "string") {
    if (typeof value !== "string") {
      errors[joinPath(path)] = "Enter text.";
      return;
    }
    if (typeof resolved.minLength === "number" && value.length < resolved.minLength) {
      errors[joinPath(path)] = `Use at least ${resolved.minLength} characters.`;
    }
    if (typeof resolved.maxLength === "number" && value.length > resolved.maxLength) {
      errors[joinPath(path)] = `Use at most ${resolved.maxLength} characters.`;
    }
    if (typeof resolved.pattern === "string") {
      try {
        if (!new RegExp(resolved.pattern).test(value)) {
          errors[joinPath(path)] = "The value does not match the required format.";
        }
      } catch {
        // An invalid pattern in the schema is not the user's problem.
      }
    }
    return;
  }

  if (type === "number" || type === "integer") {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      errors[joinPath(path)] = "Enter a number.";
      return;
    }
    if (type === "integer" && !Number.isInteger(value)) {
      errors[joinPath(path)] = "Enter a whole number.";
    }
    if (typeof resolved.minimum === "number" && value < resolved.minimum) {
      errors[joinPath(path)] = `Use a value of at least ${resolved.minimum}.`;
    }
    if (typeof resolved.maximum === "number" && value > resolved.maximum) {
      errors[joinPath(path)] = `Use a value of at most ${resolved.maximum}.`;
    }
    if (
      typeof resolved.exclusiveMinimum === "number" &&
      value <= resolved.exclusiveMinimum
    ) {
      errors[joinPath(path)] = `Use a value greater than ${resolved.exclusiveMinimum}.`;
    }
    return;
  }

  if (type === "boolean") {
    if (typeof value !== "boolean") {
      errors[joinPath(path)] = "Choose true or false.";
    }
    return;
  }

  if (type === "array") {
    if (!Array.isArray(value)) {
      errors[joinPath(path)] = "Enter a list.";
      return;
    }
    if (typeof resolved.minItems === "number" && value.length < resolved.minItems) {
      errors[joinPath(path)] = `Add at least ${resolved.minItems} item(s).`;
    }
    if (typeof resolved.maxItems === "number" && value.length > resolved.maxItems) {
      errors[joinPath(path)] = `Add at most ${resolved.maxItems} item(s).`;
    }
    if (resolved.uniqueItems === true) {
      const seen = new Set<string>();
      for (const item of value) {
        const key = JSON.stringify(item);
        if (seen.has(key)) {
          errors[joinPath(path)] = "Remove duplicate items.";
          break;
        }
        seen.add(key);
      }
    }
    const items = asSchema(resolved.items);
    if (items !== null) {
      const childErrors: Record<string, string> = {};
      value.forEach((item, index) => {
        validateValue(root, items, item, [...path, `[${index}]`], childErrors, false);
      });
      const firstChildError = Object.values(childErrors)[0];
      if (firstChildError !== undefined) {
        errors[joinPath(path)] = firstChildError;
      }
    }
    return;
  }

  if (type === "object") {
    const object = isJsonObject(value) ? value : null;
    if (object === null) {
      errors[joinPath(path)] = "Enter a JSON object.";
      return;
    }
    validateObject(root, resolved, object, path, errors);
  }
}

function validateObject(
  root: JsonSchema,
  schema: JsonSchema,
  value: JsonObject,
  path: string[],
  errors: Record<string, string>,
): void {
  const required = new Set(schemaRequired(schema));
  const properties = schemaProperties(schema);
  const known = new Set(properties.map(([name]) => name));
  for (const [name, child] of properties) {
    validateValue(
      root,
      child,
      value[name],
      [...path, name],
      errors,
      required.has(name),
    );
  }
  if (schema.additionalProperties === false) {
    for (const name of Object.keys(value)) {
      if (!known.has(name)) {
        errors[joinPath([...path, name])] = "This field is not accepted by the model.";
      }
    }
  }
}

export function validateForm(schema: JsonSchema, state: FormState): Record<string, string> {
  const errors: Record<string, string> = { ...state.parseErrors };
  const root = resolveRef(schema, schema);
  if (!isObjectSchema(root)) {
    if (Object.keys(state.parseErrors).length === 0) {
      const draft = state.drafts[""];
      if (draft !== undefined && draft.trim() !== "") {
        try {
          const parsed: unknown = JSON.parse(draft);
          if (!isRecord(parsed)) {
            errors[""] = "Parameters must be a JSON object.";
          }
        } catch {
          errors[""] = "Enter valid JSON.";
        }
      }
    }
    return errors;
  }
  validateObject(root, root, state.values, [], errors);
  return errors;
}

export function fieldErrorId(idPrefix: string, path: string): string {
  return `${idPrefix}-${path.replaceAll(/[^A-Za-z0-9_-]+/g, "-")}-error`;
}

export function fieldControlId(idPrefix: string, path: string): string {
  return `${idPrefix}-${path.replaceAll(/[^A-Za-z0-9_-]+/g, "-")}`;
}
