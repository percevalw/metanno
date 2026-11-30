import React, { useContext, useRef, useState } from "react";

// JSON schema of a nested recipe parameter, as recipe_parameters sends it from pydantic, reduced to the parts the
// fields below read
export type JsonSchema = {
  type?: string;
  enum?: unknown[];
  items?: JsonSchema;
  properties?: Record<string, JsonSchema>;
  required?: string[];
  anyOf?: JsonSchema[];
  // Union of TypedDicts told apart by one key, eg the kind of a FieldSpec, which resolve turns into `variants`
  oneOf?: JsonSchema[];
  discriminator?: { propertyName: string };
  variants?: JsonSchema[];
  $ref?: string;
  $defs?: Record<string, JsonSchema>;
  // Table whose columns a text names, and table whose fields a list of FieldSpec holds, see Column in recipes.py
  column_of?: string;
  column_fields?: string;
};

// Columns of the table picked for the Column table of a parameter, and the read only field of each column, as the
// table_columns request gives them, null until that table is picked
export const TableColumns = React.createContext<{ columns: string[]; fields: Record<string, unknown>[] } | null>(null);

type FieldProps = {
  schema: JsonSchema;
  defs: Record<string, JsonSchema>;
  value: unknown;
  label: string;
  required: boolean;
  onChange(value: unknown): void;
};

const SCALARS = ["string", "integer", "number", "boolean"];

// Schema of a value with its $ref followed. An unset field already means None or the default, so we drop the null
// branch of an Optional, and of other unions we keep the first branch with a type, eg the list of a FieldSpec
// `options`, whose callable branch has an empty schema
function resolve(schema: JsonSchema, defs: Record<string, JsonSchema>): JsonSchema {
  if (schema.$ref) return resolve(defs[schema.$ref.split("/").pop()!], defs);
  if (schema.oneOf && schema.discriminator)
    return {
      type: "object",
      variants: schema.oneOf.map((branch) => resolve(branch, defs)),
      discriminator: schema.discriminator,
    };
  if (!schema.anyOf) return schema;
  const branches = schema.anyOf.map((branch) => resolve(branch, defs));
  return branches.find((branch) => branch.enum || (branch.type && branch.type !== "null")) || {};
}

// Keys shown for a value of a union of TypedDicts: the key telling them apart offers the choices of every variant, and
// the other keys are those of the variant holding its value, eg only a choice FieldSpec has options, or the keys that
// every variant has while it is unset
function variantSchema(schema: JsonSchema, value: Record<string, unknown>): JsonSchema {
  if (!schema.variants) return schema;
  const tag = schema.discriminator!.propertyName;
  const current = schema.variants.find((variant) => variant.properties![tag].enum!.includes(value[tag]));
  const shown = current ? [current] : schema.variants;
  const keys = [...new Set(schema.variants.flatMap((variant) => Object.keys(variant.properties!)))];
  const properties = Object.fromEntries(
    keys
      .filter((key) => shown.every((variant) => key in variant.properties!))
      .map((key) => [
        key,
        key === tag
          ? {
              ...shown[0].properties![key],
              enum: schema.variants!.flatMap((variant) => variant.properties![tag].enum!),
            }
          : shown[0].properties![key],
      ])
  );
  return { type: "object", properties, required: shown[0].required };
}

/**
 * Field of a value of a nested recipe parameter, from its schema: a checkbox for a boolean, a select for a Literal,
 * an input for a text or a number, tags for a list of these, the fields of each key for a TypedDict, one box per
 * item for a list of TypedDicts, and JSON text for anything else. An empty field leaves the value unset, so that
 * the recipe default applies
 */
export function SchemaField({ schema, defs, value, label, required, onChange }: FieldProps): JSX.Element {
  const table = useContext(TableColumns);
  const [listId] = useState(() => `metanno-columns-${Math.random().toString(36).slice(2)}`);
  const resolved = resolve(schema, defs);
  if (resolved.enum) {
    // Choices are compared as JSON, since a Literal may hold numbers
    return (
      <select
        className="metanno-viewer__recipe-input"
        aria-label={label}
        value={value === undefined ? "" : JSON.stringify(value)}
        onChange={(event) => onChange(event.target.value ? JSON.parse(event.target.value) : undefined)}
      >
        <option value="" disabled={required}>
          {required ? "Required" : "Default"}
        </option>
        {resolved.enum.map((choice) => (
          <option key={JSON.stringify(choice)} value={JSON.stringify(choice)}>
            {String(choice)}
          </option>
        ))}
      </select>
    );
  }
  if (resolved.type === "boolean")
    return (
      <input
        type="checkbox"
        aria-label={label}
        checked={value === true}
        // An unset boolean shows as indeterminate, the recipe then decides
        ref={(node) => node && (node.indeterminate = value === undefined)}
        onChange={(event) => onChange(event.target.checked)}
      />
    );
  if (resolved.type && SCALARS.includes(resolved.type)) {
    const numeric = resolved.type !== "string";
    // A text naming a column suggests the columns of the table, and still takes a new name
    const columns = resolved.column_of && table ? table.columns : null;
    return (
      <>
        <input
          className="metanno-viewer__recipe-input"
          aria-label={label}
          type={numeric ? "number" : "text"}
          list={columns ? listId : undefined}
          placeholder={required ? "Required" : "Default"}
          value={value === undefined ? "" : String(value)}
          onChange={(event) => {
            const text = event.target.value;
            onChange(text === "" ? undefined : numeric ? Number(text) : text);
          }}
        />
        {columns && (
          <datalist id={listId}>
            {columns.map((column) => (
              <option key={column} value={column} />
            ))}
          </datalist>
        )}
      </>
    );
  }
  const list = Array.isArray(value) ? value : [];
  const items = resolve(resolved.items ?? {}, defs);
  if (resolved.type === "array" && items.type === "object" && (items.properties || items.variants))
    return (
      <ObjectList
        schema={items}
        defs={defs}
        values={list}
        label={label}
        fillable={Boolean(resolved.column_fields)}
        onChange={onChange}
      />
    );
  if (resolved.type === "array" && (!items.type || SCALARS.includes(items.type)))
    return (
      <TagsInput
        label={label}
        values={list}
        choices={items.enum ?? null}
        suggestions={items.column_of && table ? table.columns : null}
        numeric={items.type === "integer" || items.type === "number"}
        onChange={onChange}
      />
    );
  if (resolved.type === "object" && (resolved.properties || resolved.variants))
    return (
      <ObjectFields
        schema={resolved}
        defs={defs}
        value={(value as Record<string, unknown>) ?? {}}
        label={label}
        onChange={onChange}
      />
    );
  return <JsonInput label={label} value={value} onChange={onChange} />;
}

// The dict with one key changed, a key left empty being removed. A new variant drops the keys it does not have, eg
// the options of a field turned into a text
function withKey(schema: JsonSchema, value: Record<string, unknown>, key: string, next: unknown) {
  const { [key]: _, ...others } = value;
  const changed: Record<string, unknown> = next === undefined ? others : { ...others, [key]: next };
  const kept = variantSchema(schema, changed).properties!;
  return Object.fromEntries(Object.entries(changed).filter(([other]) => other in kept));
}

const isScalar = (schema: JsonSchema) => Boolean(schema.enum || (schema.type && SCALARS.includes(schema.type)));

// Fields of the keys of a TypedDict. Its texts, numbers, choices and checkboxes share lines, each with its label above,
// and wrap when the dict is too narrow, while its lists and dicts come below them
function ObjectFields({
  schema,
  defs,
  value,
  label,
  onChange,
}: Omit<FieldProps, "value" | "required"> & { value: Record<string, unknown> }) {
  const shown = variantSchema(schema, value);
  const keys = Object.entries(shown.properties!).map(([key, property]) => ({
    key,
    property,
    resolved: resolve(property, defs),
  }));
  const scalars = keys.filter(({ resolved }) => isScalar(resolved));
  const field = (key: string, property: JsonSchema) => (
    <SchemaField
      schema={property}
      defs={defs}
      value={value[key]}
      label={`${label} ${key}`}
      required={Boolean(shown.required?.includes(key))}
      onChange={(next) => onChange(withKey(schema, value, key, next))}
    />
  );
  return (
    <div className="metanno-viewer__schema-object">
      {scalars.length > 0 && (
        <div className="metanno-viewer__schema-line">
          {scalars.map(({ key, property, resolved }) => (
            <div
              key={key}
              className="metanno-viewer__schema-line-field"
              // A field grows from the width it needs to stay readable, or that of its label at about 6px per
              // character, and goes to the next line when the line has no room for it
              style={{
                flex:
                  resolved.type === "boolean"
                    ? "0 0 auto"
                    : `1 1 ${Math.max(resolved.enum ? 100 : resolved.type === "string" ? 120 : 80, 6 * key.length)}px`,
              }}
            >
              <span>{key}</span>
              {field(key, property)}
            </div>
          ))}
        </div>
      )}
      {keys
        .filter(({ resolved }) => !isScalar(resolved))
        .map(({ key, property }) => (
          <div key={key} className="metanno-viewer__recipe-field">
            <span>{key}</span>
            {field(key, property)}
          </div>
        ))}
    </div>
  );
}

// One box per TypedDict of a list, with the labels of its keys inside it like a dict, its handle to drag it elsewhere
// in the list and its remove button. A list of the fields of a table can add the field of every column, an item
// whose column is picked getting the kind of that column
function ObjectList({
  schema,
  defs,
  values,
  label,
  fillable,
  onChange,
}: Omit<FieldProps, "value" | "required"> & { values: unknown[]; fillable: boolean }) {
  const table = useContext(TableColumns);
  // Key naming a column, among the keys every item has whatever its variant
  const columnKey = Object.entries(variantSchema(schema, {}).properties!).find(
    ([, property]) => resolve(property, defs).column_of
  )?.[0];
  const columnField = (column: unknown) =>
    (fillable && table?.fields.find((field) => columnKey && field[columnKey] === column)) || null;
  const listed = values.map((item) => columnKey && (item as Record<string, unknown> | null)?.[columnKey]);
  const setItem = (idx: number, next: Record<string, unknown>) => {
    // The fields left unset take those of the column just picked, eg its kind
    const fields = (values[idx] as Record<string, unknown>) ?? {};
    const picked = columnKey && next[columnKey] !== fields[columnKey] ? columnField(next[columnKey]) : null;
    onChange(values.map((other, otherIdx) => (otherIdx === idx ? (picked ? { ...picked, ...next } : next) : other)));
  };
  // Index of the item dragged by its handle in this list, null for a drag started in a nested list, which the items of
  // this list then leave to that nested list
  const dragged = useRef<number | null>(null);
  const [target, setTarget] = useState<number | null>(null);
  return (
    <div className="metanno-viewer__schema-list">
      {values.map((item, idx) => (
        <div
          key={idx}
          className={`metanno-viewer__schema-item${target === idx ? " is-target" : ""}`}
          onDragOver={(event) => {
            if (dragged.current === null) return;
            event.preventDefault();
            event.stopPropagation();
            setTarget(idx);
          }}
          onDrop={(event) => {
            if (dragged.current === null) return;
            event.preventDefault();
            event.stopPropagation();
            const moved = [...values];
            moved.splice(idx, 0, ...moved.splice(dragged.current, 1));
            onChange(moved);
          }}
        >
          <span
            className="metanno-viewer__schema-handle"
            draggable
            role="button"
            aria-label={`Move ${label} ${idx + 1}`}
            title="Drag to reorder"
            onDragStart={(event) => {
              dragged.current = idx;
              event.dataTransfer.effectAllowed = "move";
              // Firefox only starts a drag that carries data, and the whole item follows the pointer
              event.dataTransfer.setData("text/plain", String(idx));
              event.dataTransfer.setDragImage(event.currentTarget.parentElement!, 0, 0);
            }}
            onDragEnd={() => {
              dragged.current = null;
              setTarget(null);
            }}
          >
            ⠿
          </span>
          <ObjectFields
            schema={schema}
            defs={defs}
            value={(item as Record<string, unknown>) ?? {}}
            label={`${label} ${idx + 1}`}
            onChange={(value) => setItem(idx, value as Record<string, unknown>)}
          />
          <button
            type="button"
            className="metanno-viewer__schema-remove"
            aria-label={`Remove ${label} ${idx + 1}`}
            onClick={() => onChange(values.filter((_, otherIdx) => otherIdx !== idx))}
          >
            ×
          </button>
        </div>
      ))}
      <div className="metanno-viewer__schema-buttons">
        <button type="button" className="metanno-viewer__toolbar-button" onClick={() => onChange([...values, {}])}>
          <svg className="metanno-viewer__schema-add" viewBox="0 0 10 10" aria-hidden>
            <path d="M5 1v8M1 5h8" />
          </svg>
          Add {label.split(" ").pop()}
        </button>
        {fillable && (
          <button
            type="button"
            className="metanno-viewer__toolbar-button"
            disabled={!table}
            title={table ? "Add the field of each column not listed yet" : "Pick its table first"}
            onClick={() =>
              onChange([...values, ...table!.fields.filter((field) => !listed.includes(field[columnKey!]))])
            }
          >
            <svg className="metanno-viewer__schema-add" viewBox="0 0 10 10" aria-hidden>
              <rect x="0.75" y="0.75" width="8.5" height="8.5" rx="1.5" />
              <path d="M5 3v4M3 5h4" />
            </svg>
            Add every column
          </button>
        )}
      </div>
    </div>
  );
}

// Tags of a list of texts or numbers: Enter or a comma adds the typed text, Backspace in the empty input removes the
// last tag. With choices, the input suggests the choices left and only adds one of them, while suggestions, eg the
// columns of a table, leave any text allowed
function TagsInput({
  label,
  values,
  choices,
  suggestions,
  numeric,
  onChange,
}: {
  label: string;
  values: unknown[];
  choices: unknown[] | null;
  suggestions: unknown[] | null;
  numeric: boolean;
  onChange(values: unknown[]): void;
}) {
  const [text, setText] = useState("");
  const [listId] = useState(() => `metanno-tags-${Math.random().toString(36).slice(2)}`);
  const left = (choices ?? suggestions)?.filter((choice) => !values.includes(choice)) ?? null;
  const add = (typed: string) => {
    const tag = choices ? left!.find((choice) => String(choice) === typed) : numeric ? Number(typed) : typed;
    if (typed && tag !== undefined) onChange([...values, tag]);
    setText("");
  };
  return (
    <div className="metanno-viewer__schema-tags">
      {values.map((tag, idx) => (
        <span key={idx} className="metanno-viewer__schema-tag">
          {String(tag)}
          <button
            type="button"
            aria-label={`Remove ${String(tag)}`}
            onClick={() => onChange(values.filter((_, otherIdx) => otherIdx !== idx))}
          >
            ×
          </button>
        </span>
      ))}
      <input
        aria-label={label}
        list={left ? listId : undefined}
        value={text}
        placeholder={values.length ? "" : "Type, then Enter"}
        onChange={(event) => {
          // Picking a suggestion of the browser list adds it at once
          const typed = event.target.value;
          if (left?.some((choice) => String(choice) === typed)) add(typed);
          else setText(typed);
        }}
        onKeyDown={(event) => {
          if (event.key === "Enter" || event.key === ",") {
            event.preventDefault();
            add(text.trim());
          } else if (event.key === "Backspace" && !text && values.length) onChange(values.slice(0, -1));
        }}
        onBlur={() => add(text.trim())}
      />
      {left && (
        <datalist id={listId}>
          {left.map((choice) => (
            <option key={String(choice)} value={String(choice)} />
          ))}
        </datalist>
      )}
    </div>
  );
}

// JSON text of a value whose schema has no field, eg a dict of lists, kept as typed until it parses
function JsonInput({ label, value, onChange }: { label: string; value: unknown; onChange(value: unknown): void }) {
  const [text, setText] = useState(value === undefined ? "" : JSON.stringify(value));
  const [invalid, setInvalid] = useState(false);
  return (
    <input
      className="metanno-viewer__recipe-input"
      aria-label={label}
      aria-invalid={invalid}
      placeholder="JSON"
      value={text}
      onChange={(event) => {
        setText(event.target.value);
        try {
          onChange(event.target.value === "" ? undefined : JSON.parse(event.target.value));
          setInvalid(false);
        } catch {
          setInvalid(true);
        }
      }}
    />
  );
}
