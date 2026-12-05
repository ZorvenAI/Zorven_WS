'use client';

/**
 * Editors for the two structured review fields (#712).
 *
 * The same inputs as wizard page 4, so a reviewer edits a budget or a channel
 * list exactly as the brand owner entered it. Both are controlled: the card
 * holds the value and serialises it on save via lib/structured-fields.
 */

import { SALES_CHANNEL_OPTIONS } from '@/lib/provenance-format';
import {
  CURRENCY_OPTIONS,
  PERIOD_OPTIONS,
  isKnownPeriod,
  periodLabel,
  type BudgetRange,
  type SalesChannel,
} from '@/lib/structured-fields';

export function BudgetEditor({
  value,
  onChange,
  label,
}: {
  value: BudgetRange;
  onChange: (next: BudgetRange) => void;
  label: string;
}) {
  // A stored currency outside the shortlist (any ISO code is valid) stays
  // selectable rather than silently switching to INR.
  const currencies: string[] = (CURRENCY_OPTIONS as readonly string[]).includes(
    value.currency,
  )
    ? [...CURRENCY_OPTIONS]
    : [value.currency, ...CURRENCY_OPTIONS];

  return (
    <fieldset className="grid grid-cols-2 gap-2 md:grid-cols-4">
      <legend className="sr-only">{label}</legend>
      <select
        aria-label="Currency"
        value={value.currency}
        onChange={(e) => onChange({ ...value, currency: e.target.value })}
        className="select-dark text-sm"
      >
        {currencies.map((c) => (
          <option key={c} value={c}>
            {c}
          </option>
        ))}
      </select>
      <input
        aria-label="Minimum"
        type="number"
        min="0"
        value={value.min}
        onChange={(e) => onChange({ ...value, min: e.target.value })}
        className="input-dark text-sm"
        placeholder="Min"
      />
      <input
        aria-label="Maximum"
        type="number"
        min="0"
        value={value.max}
        onChange={(e) => onChange({ ...value, max: e.target.value })}
        className="input-dark text-sm"
        placeholder="Max (optional)"
      />
      <select
        aria-label="Period"
        value={value.period}
        onChange={(e) => onChange({ ...value, period: e.target.value })}
        className="select-dark text-sm"
      >
        {/* A period the server doesn't accept (e.g. "weekly") is shown as it
            is, so the select doesn't claim "Monthly" while sending it. */}
        {!isKnownPeriod(value.period) && (
          <option value={value.period}>{value.period} (choose another)</option>
        )}
        {PERIOD_OPTIONS.map((p) => (
          <option key={p} value={p}>
            {periodLabel(p)}
          </option>
        ))}
      </select>
    </fieldset>
  );
}

export function SalesChannelsEditor({
  value,
  onChange,
  label,
}: {
  value: SalesChannel[];
  onChange: (next: SalesChannel[]) => void;
  label: string;
}) {
  const toggle = (channel: string) =>
    onChange(
      value.some((s) => s.channel === channel)
        ? value.filter((s) => s.channel !== channel)
        : [...value, { channel, notes: '' }],
    );
  const setNotes = (channel: string, notes: string) =>
    onChange(value.map((s) => (s.channel === channel ? { ...s, notes } : s)));

  // Entries outside the six channels (e.g. "b2b", or one with no channel)
  // are kept visible and removable: hidden, they would ride along on every
  // save and the server would refuse it with nothing on screen to fix.
  const known = new Set<string>(SALES_CHANNEL_OPTIONS.map((o) => o.value));
  const unknown = value.filter((s) => !known.has(s.channel));

  return (
    <fieldset className="space-y-2">
      <legend className="sr-only">{label}</legend>
      {unknown.length > 0 && (
        <div className="space-y-1 rounded border border-amber-500/30 bg-amber-500/5 p-2">
          <p className="text-xs text-amber-300">
            Not a recognised channel. Remove it and pick one below.
          </p>
          {unknown.map((s, i) => (
            <div key={`${s.channel}-${i}`} className="flex items-center gap-2 text-sm text-brand-silver">
              <span>{s.channel || '(no channel)'}</span>
              <button
                type="button"
                onClick={() => onChange(value.filter((entry) => entry !== s))}
                className="rounded px-1.5 text-xs text-red-400 hover:bg-red-500/10"
              >
                Remove {s.channel || 'blank channel'}
              </button>
            </div>
          ))}
        </div>
      )}
      {SALES_CHANNEL_OPTIONS.map((opt) => {
        const active = value.find((s) => s.channel === opt.value);
        return (
          <div key={opt.value}>
            <label className="flex cursor-pointer items-center gap-2 text-sm text-brand-silver">
              <input
                type="checkbox"
                checked={!!active}
                onChange={() => toggle(opt.value)}
                className="rounded border-white/20 bg-white/5 text-brand-electric focus:ring-brand-electric"
              />
              {opt.label}
            </label>
            {active && (
              <input
                type="text"
                aria-label={`Notes for ${opt.label}`}
                value={active.notes}
                onChange={(e) => setNotes(opt.value, e.target.value)}
                className="input-dark ml-6 mt-1 text-sm"
                placeholder="Notes (optional)"
              />
            )}
          </div>
        );
      })}
    </fieldset>
  );
}
