/**
 * #712 · the budget and channel helpers shared by wizard page 4 and the
 * review card. Opening an editor and saving without changes must never
 * alter a stored value.
 */

import fc from 'fast-check';

import {
  PERIOD_OPTIONS,
  optionsWith,
  STRUCTURED_FIELDS,
  parseBudget,
  parseSalesChannels,
  serializeBudget,
  serializeSalesChannels,
} from '@/lib/structured-fields';

describe('budget', () => {
  it('round-trips an open-ended budget (no max)', () => {
    const stored = { currency: 'INR', min: 50000, period: 'monthly' };
    expect(serializeBudget(parseBudget(stored))).toEqual(stored);
  });

  it.each([
    ['annually', 'annual'],
    ['Yearly', 'annual'],
    ['month', 'monthly'],
    ['weekly', 'weekly'],
  ])('normalises period %s to %s', (raw, expected) => {
    expect(parseBudget({ currency: 'USD', min: 1, period: raw }).period).toBe(expected);
  });

  it('has no budget to save without a minimum', () => {
    expect(serializeBudget(parseBudget(null))).toBeNull();
  });

  it('offers only the periods the server accepts', () => {
    // MarketingBudgetSerializer.PERIODS; "annually" used to be offered.
    expect([...PERIOD_OPTIONS]).toEqual(['monthly', 'quarterly', 'annual']);
  });

  it('round-trips any valid budget (property)', () => {
    const amount = fc.integer({ min: 0, max: 1_000_000_000 });
    fc.assert(
      fc.property(
        fc.constantFrom('INR', 'USD', 'EUR', 'JPY'),
        amount,
        fc.option(amount, { nil: undefined }),
        fc.constantFrom(...PERIOD_OPTIONS),
        (currency, min, extra, period) => {
          const stored: Record<string, unknown> = { currency, min, period };
          if (extra !== undefined) stored.max = min + extra;
          expect(serializeBudget(parseBudget(stored))).toEqual(stored);
        },
      ),
      { numRuns: 200 },
    );
  });
});

describe('sales channels', () => {
  it('ignores a non-list value', () => {
    expect(parseSalesChannels('online store')).toEqual([]);
  });

  it('round-trips any valid channel list (property)', () => {
    const channel = fc.record(
      {
        channel: fc.constantFrom(
          'online_store',
          'marketplace',
          'retail',
          'wholesale',
          'direct',
          'social',
        ),
        notes: fc.string({ minLength: 1 }).filter((s) => s.trim() === s && s !== ''),
      },
      { requiredKeys: ['channel'] },
    );
    fc.assert(
      fc.property(
        fc.uniqueArray(channel, { minLength: 1, selector: (c) => c.channel }),
        (stored) => {
          expect(serializeSalesChannels(parseSalesChannels(stored))).toEqual(stored);
        },
      ),
      { numRuns: 200 },
    );
  });
});

it('names exactly the seven JSON fields on Company', () => {
  expect([...STRUCTURED_FIELDS].sort()).toEqual([
    'audience_languages',
    'competitors',
    'customer_proof',
    'digital_presence',
    'marketing_budget_range',
    'products_services',
    'sales_channels',
  ]);
});

describe('optionsWith', () => {
  it('adds a value outside the shortlist first, so the select shows it', () => {
    expect(optionsWith(['INR', 'USD'], 'JPY')).toEqual(['JPY', 'INR', 'USD']);
  });

  it('leaves the shortlist alone for a listed or empty value', () => {
    expect(optionsWith(['INR', 'USD'], 'USD')).toEqual(['INR', 'USD']);
    expect(optionsWith(['INR', 'USD'], '')).toEqual(['INR', 'USD']);
  });
});

it('round-trips extra keys on budget and channels', () => {
  const budget = { currency: 'INR', min: 1, period: 'monthly', note: 'x' };
  expect(serializeBudget(parseBudget(budget))).toEqual(budget);
  const channels = [{ channel: 'retail', share: 0.4 }];
  expect(serializeSalesChannels(parseSalesChannels(channels))).toEqual(channels);
});
