/**
 * Turns a provenance value into something a reviewer can read.
 *
 * Extracted and generated values arrive as whatever the Company field holds:
 * plain text (which AI generation writes as markdown), or JSON for structured
 * fields such as `marketing_budget_range` and `sales_channels`. The review
 * card used to print JSON verbatim. `describeValue` classifies a value into
 * one of a few display shapes; the component decides how each shape looks.
 *
 * Pure functions only, so the shapes are testable without rendering.
 */

import { formatCurrency } from '@/lib/utils/iso-formatters';

/** Wizard labels for `Company.sales_channels[].channel`. */
export const SALES_CHANNEL_OPTIONS = [
  { value: 'online_store', label: 'Online Store' },
  { value: 'marketplace', label: 'Marketplace' },
  { value: 'retail', label: 'Retail' },
  { value: 'wholesale', label: 'Wholesale' },
  { value: 'direct', label: 'Direct Sales' },
  { value: 'social', label: 'Social Commerce' },
] as const;

const PERIOD_WORDS: Record<string, string> = {
  weekly: 'per week',
  monthly: 'per month',
  quarterly: 'per quarter',
  annually: 'per year',
  annual: 'per year',
  yearly: 'per year',
};

export interface ValueItem {
  label?: string;
  text: string;
}

export type DescribedValue =
  | { kind: 'empty' }
  | { kind: 'text'; text: string }
  | { kind: 'budget'; text: string }
  | { kind: 'items'; items: ValueItem[] }
  | { kind: 'pairs'; pairs: [string, string][] }
  | { kind: 'json'; text: string };

type JsonObject = Record<string, unknown>;

function isObject(v: unknown): v is JsonObject {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function isScalar(v: unknown): v is string | number | boolean {
  return (
    typeof v === 'string' ||
    (typeof v === 'number' && Number.isFinite(v)) ||
    typeof v === 'boolean'
  );
}

function scalarText(v: string | number | boolean): string {
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  return String(v);
}

/** `online_store` → `Online Store`. */
export function humanize(raw: string): string {
  return raw
    .replace(/[_-]+/g, ' ')
    .trim()
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function money(amount: number, currency: string): string {
  try {
    return formatCurrency(amount, currency);
  } catch {
    // Missing, or not an ISO 4217 code Intl knows; still readable.
    return `${amount.toLocaleString('en-US')} ${currency}`.trim();
  }
}

function asAmount(v: unknown): number | null {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  if (typeof v === 'string' && v.trim() !== '' && Number.isFinite(Number(v))) {
    return Number(v);
  }
  return null;
}

/**
 * `{min, max?, currency, period?}` → "$5,000 per month", "$2,000 – $5,000
 * per month", "From $2,000 per month". Null when `v` is not budget-shaped,
 * so the caller falls back to the generic shapes.
 */
export function formatBudget(v: unknown): string | null {
  if (!isObject(v)) return null;
  const min = asAmount(v.min);
  const max = asAmount(v.max);
  if (min === null && max === null) return null;
  const currency = typeof v.currency === 'string' ? v.currency : '';

  let amount: string;
  if (min !== null && max !== null) {
    amount =
      min === max
        ? money(min, currency)
        : `${money(min, currency)} – ${money(max, currency)}`;
  } else if (min !== null) {
    amount = `From ${money(min, currency)}`;
  } else {
    amount = `Up to ${money(max as number, currency)}`;
  }

  const period =
    typeof v.period === 'string' && v.period.trim() !== ''
      ? (PERIOD_WORDS[v.period.toLowerCase()] ?? `per ${v.period}`)
      : '';
  return period ? `${amount} ${period}` : amount;
}

/** `[{channel, notes?}]` → labelled items. Null when not channel-shaped. */
export function formatChannels(v: unknown): ValueItem[] | null {
  if (!Array.isArray(v) || v.length === 0) return null;
  const items: ValueItem[] = [];
  for (const entry of v) {
    if (!isObject(entry) || typeof entry.channel !== 'string') return null;
    const known = SALES_CHANNEL_OPTIONS.find((o) => o.value === entry.channel);
    const label = known ? known.label : humanize(entry.channel);
    const notes = typeof entry.notes === 'string' ? entry.notes.trim() : '';
    items.push(notes ? { label, text: notes } : { text: label });
  }
  return items;
}

const LABEL_KEYS = ['name', 'title', 'type', 'channel'];

/** One line for an object inside a list, e.g. a product or a testimonial. */
function objectLine(o: JsonObject): ValueItem | null {
  const parts: string[] = [];
  let label: string | undefined;
  for (const [k, val] of Object.entries(o)) {
    if (val === null || val === undefined || val === '') continue;
    if (!isScalar(val)) return null;
    // The first name-like key labels the line; the rest are its text.
    if (label === undefined && LABEL_KEYS.includes(k)) {
      label = scalarText(val);
      continue;
    }
    parts.push(scalarText(val));
  }
  if (label === undefined && parts.length === 0) return null;
  if (label !== undefined && parts.length === 0) return { text: label };
  return { label, text: parts.join(' · ') };
}

function asJson(value: unknown): DescribedValue {
  return { kind: 'json', text: JSON.stringify(value, null, 2) };
}

export function describeValue(fieldName: string, value: unknown): DescribedValue {
  if (value === null || value === undefined) return { kind: 'empty' };
  if (typeof value === 'string') {
    return value.trim() === '' ? { kind: 'empty' } : { kind: 'text', text: value };
  }
  if (isScalar(value)) return { kind: 'text', text: scalarText(value) };

  if (fieldName.endsWith('budget_range')) {
    const text = formatBudget(value);
    if (text) return { kind: 'budget', text };
  }
  if (fieldName === 'sales_channels') {
    const items = formatChannels(value);
    if (items) return { kind: 'items', items };
  }

  if (Array.isArray(value)) {
    const items: ValueItem[] = [];
    for (const entry of value) {
      if (entry === null || entry === undefined || entry === '') continue;
      if (isScalar(entry)) {
        items.push({ text: scalarText(entry) });
        continue;
      }
      const line = isObject(entry) ? objectLine(entry) : null;
      if (!line) return asJson(value);
      items.push(line);
    }
    return items.length ? { kind: 'items', items } : { kind: 'empty' };
  }

  if (isObject(value)) {
    const pairs: [string, string][] = [];
    for (const [k, val] of Object.entries(value)) {
      if (val === null || val === undefined || val === '') continue;
      if (!isScalar(val)) return asJson(value);
      pairs.push([humanize(k), scalarText(val)]);
    }
    return pairs.length ? { kind: 'pairs', pairs } : { kind: 'empty' };
  }

  // NaN / Infinity: not JSON, but still shown plainly.
  return { kind: 'text', text: String(value) };
}
