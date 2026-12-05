/**
 * Shapes of the JSON-typed Company fields, as forms edit them (#712).
 *
 * Shared by wizard page 4 (AssetUploadForm) and the review card's editors, so
 * the two surfaces parse and serialise a budget or a channel list the same
 * way. The server-side rules these must satisfy live in
 * `onboarding/serializers.py` (MarketingBudgetSerializer, SalesChannelSerializer).
 */

/** The seven `JSONField`s on Company; every other reviewable field is text. */
export const STRUCTURED_FIELDS: ReadonlySet<string> = new Set([
  'competitors',
  'products_services',
  'marketing_budget_range',
  'digital_presence',
  'customer_proof',
  'sales_channels',
  'audience_languages',
]);

export const CURRENCY_OPTIONS = ['INR', 'USD', 'EUR', 'GBP', 'AUD', 'CAD'] as const;

/** Must match MarketingBudgetSerializer.PERIODS. The wizard used to offer
 * "annually", which the server refuses. */
export const PERIOD_OPTIONS = ['monthly', 'quarterly', 'annual'] as const;

const PERIOD_LABELS: Record<string, string> = {
  monthly: 'Monthly',
  quarterly: 'Quarterly',
  annual: 'Annual',
};

export function periodLabel(period: string): string {
  return PERIOD_LABELS[period] ?? period;
}

/** A budget as a form holds it: amounts are the inputs' strings. */
export interface BudgetRange {
  currency: string;
  min: string;
  max: string;
  period: string;
  /** Keys the form doesn't edit, carried through unchanged on save. */
  extra?: Record<string, unknown>;
}

export interface SalesChannel {
  channel: string;
  notes: string;
  /** Keys the form doesn't edit, carried through unchanged on save. */
  extra?: Record<string, unknown>;
}

function extraKeys(
  v: Record<string, unknown>,
  edited: readonly string[],
): Record<string, unknown> | undefined {
  const rest = Object.fromEntries(Object.entries(v).filter(([k]) => !edited.includes(k)));
  return Object.keys(rest).length > 0 ? rest : undefined;
}

/** The select's options: the shortlist, plus *current* first when it isn't
 * in it — a controlled select whose value has no option shows the first
 * option while sending the hidden value. */
export function optionsWith(options: readonly string[], current: string): string[] {
  return options.includes(current) || !current ? [...options] : [current, ...options];
}

export const emptyBudget = (): BudgetRange => ({
  currency: 'INR',
  min: '',
  max: '',
  period: 'monthly',
});

/** Spellings extraction has produced for the server's periods. */
const PERIOD_ALIASES: Record<string, string> = {
  month: 'monthly',
  monthly: 'monthly',
  quarter: 'quarterly',
  quarterly: 'quarterly',
  annual: 'annual',
  annually: 'annual',
  yearly: 'annual',
  year: 'annual',
};

/** The server's period for *raw*, or *raw* unchanged when there is none
 * (e.g. "weekly"), so an editor can show it rather than mask it. */
export function normalisePeriod(raw: string): string {
  return PERIOD_ALIASES[raw.trim().toLowerCase()] ?? raw;
}

export function isKnownPeriod(period: string): boolean {
  return (PERIOD_OPTIONS as readonly string[]).includes(period);
}

export function parseBudget(val: unknown): BudgetRange {
  if (!val || typeof val !== 'object' || Array.isArray(val)) return emptyBudget();
  const v = val as Record<string, unknown>;
  return {
    currency: String(v.currency || 'INR'),
    min: v.min != null ? String(v.min) : '',
    max: v.max != null ? String(v.max) : '',
    period: normalisePeriod(String(v.period || 'monthly')),
    extra: extraKeys(v, ['currency', 'min', 'max', 'period']),
  };
}

/** `null` when there is no usable min — the form has no budget to save. */
export function serializeBudget(b: BudgetRange): Record<string, unknown> | null {
  const min = b.min.trim() ? Number(b.min) : null;
  if (min == null || isNaN(min)) return null;
  const obj: Record<string, unknown> = {
    ...b.extra,
    currency: b.currency,
    min,
    period: b.period,
  };
  const max = b.max.trim() ? Number(b.max) : null;
  if (max != null && !isNaN(max)) obj.max = max;
  return obj;
}

export function parseSalesChannels(val: unknown): SalesChannel[] {
  if (!Array.isArray(val)) return [];
  return val
    .filter((s): s is Record<string, unknown> => !!s && typeof s === 'object')
    .map((s) => ({
      channel: String(s.channel || ''),
      notes: String(s.notes || ''),
      extra: extraKeys(s, ['channel', 'notes']),
    }));
}

/** `null` for an empty list: the wizard stores "no channels" as null. */
export function serializeSalesChannels(
  items: SalesChannel[],
): Array<Record<string, unknown>> | null {
  if (items.length === 0) return null;
  return items.map((s) => {
    const obj: Record<string, unknown> = { ...s.extra, channel: s.channel };
    if (s.notes.trim()) obj.notes = s.notes.trim();
    return obj;
  });
}
