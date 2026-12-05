/**
 * #709 follow-up · review values read as a person would write them.
 */

import fc from 'fast-check';

import {
  describeValue,
  formatBudget,
  formatChannels,
} from '@/lib/provenance-format';

describe('formatBudget', () => {
  it('formats an equal min and max as one amount per period', () => {
    expect(
      formatBudget({ min: 5000, max: 5000, period: 'monthly', currency: 'USD' }),
    ).toBe('$5,000 per month');
  });

  it('formats a range', () => {
    expect(
      formatBudget({ min: 2000, max: 5000, period: 'monthly', currency: 'USD' }),
    ).toBe('$2,000 – $5,000 per month');
  });

  it('formats an open-ended range from either side', () => {
    expect(formatBudget({ min: 2000, currency: 'USD', period: 'annually' })).toBe(
      'From $2,000 per year',
    );
    expect(formatBudget({ max: 900, currency: 'USD' })).toBe('Up to $900');
  });

  it('uses the stored currency', () => {
    expect(formatBudget({ min: 50000, currency: 'INR', period: 'monthly' })).toBe(
      'From ₹50,000 per month',
    );
  });

  it('survives an unknown currency and an unknown period', () => {
    expect(
      formatBudget({ min: 10, max: 20, currency: 'ZZZZ', period: 'fortnightly' }),
    ).toBe('10 ZZZZ – 20 ZZZZ per fortnightly');
  });

  it('returns null for something that is not a budget', () => {
    expect(formatBudget({ currency: 'USD' })).toBeNull();
    expect(formatBudget('5000')).toBeNull();
    expect(formatBudget([5000])).toBeNull();
  });
});

describe('formatChannels', () => {
  it('labels known channels and keeps notes', () => {
    expect(
      formatChannels([
        { channel: 'direct', notes: 'Dine-in dining and corporate catering' },
        { channel: 'online_store', notes: 'Online ordering for takeout' },
        { channel: 'retail' },
      ]),
    ).toEqual([
      { label: 'Direct Sales', text: 'Dine-in dining and corporate catering' },
      { label: 'Online Store', text: 'Online ordering for takeout' },
      { text: 'Retail' },
    ]);
  });

  it('title-cases a channel the wizard does not know', () => {
    expect(formatChannels([{ channel: 'pop_up_events' }])).toEqual([
      { text: 'Pop Up Events' },
    ]);
  });

  it('returns null when an entry is not a channel', () => {
    expect(formatChannels([{ notes: 'x' }])).toBeNull();
    expect(formatChannels([])).toBeNull();
  });
});

describe('describeValue', () => {
  it('routes the budget field to a sentence', () => {
    expect(
      describeValue('marketing_budget_range', {
        max: 5000,
        min: 5000,
        period: 'monthly',
        currency: 'USD',
      }),
    ).toEqual({ kind: 'budget', text: '$5,000 per month' });
  });

  it('routes sales channels to a list', () => {
    expect(
      describeValue('sales_channels', [{ channel: 'direct', notes: 'Catering' }]),
    ).toEqual({
      kind: 'items',
      items: [{ label: 'Direct Sales', text: 'Catering' }],
    });
  });

  it('keeps text as text, so markdown can be rendered', () => {
    expect(describeValue('values', '1. **Integrity**')).toEqual({
      kind: 'text',
      text: '1. **Integrity**',
    });
  });

  it('turns a list of products into labelled lines', () => {
    expect(
      describeValue('products', [
        { name: 'Lasagna', description: 'Slow-simmered', price_range: '$$' },
      ]),
    ).toEqual({
      kind: 'items',
      items: [{ label: 'Lasagna', text: 'Slow-simmered · $$' }],
    });
  });

  it('turns a flat object into label/value pairs', () => {
    expect(
      describeValue('digital_presence', {
        website: 'pomodoro.example',
        instagram: '@pomo',
      }),
    ).toEqual({
      kind: 'pairs',
      pairs: [
        ['Website', 'pomodoro.example'],
        ['Instagram', '@pomo'],
      ],
    });
  });

  it('treats null, blank text and empty lists as empty', () => {
    expect(describeValue('tagline', null)).toEqual({ kind: 'empty' });
    expect(describeValue('tagline', '   ')).toEqual({ kind: 'empty' });
    expect(describeValue('audience_languages', [])).toEqual({ kind: 'empty' });
  });

  it('falls back to indented JSON only for nested shapes', () => {
    const nested = { a: { b: 1 } };
    expect(describeValue('custom', nested)).toEqual({
      kind: 'json',
      text: JSON.stringify(nested, null, 2),
    });
  });

  it('never throws and never shows [object Object], for any JSON value', () => {
    const field = fc.constantFrom(
      'marketing_budget_range',
      'sales_channels',
      'products',
      'values',
      'digital_presence',
    );
    fc.assert(
      fc.property(field, fc.jsonValue(), (name, value) => {
        const d = describeValue(name, value);
        expect(JSON.stringify(d)).not.toContain('[object Object]');
        if (d.kind === 'items') expect(d.items.length).toBeGreaterThan(0);
        if (d.kind === 'pairs') expect(d.pairs.length).toBeGreaterThan(0);
      }),
      { numRuns: 200 },
    );
  });
});
