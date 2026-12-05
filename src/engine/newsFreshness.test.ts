import { describe, expect, it } from 'vitest';
import { isFreshNewsTimestamp, MAX_NEWS_AGE_MS } from './newsFreshness';

describe('news timestamp freshness', () => {
  it('accepts current headlines and rejects stale, future, or invalid timestamps', () => {
    const now = Date.parse('2026-12-04T12:00:00.000Z');

    expect(isFreshNewsTimestamp(new Date(now).toISOString(), now)).toBe(true);
    expect(isFreshNewsTimestamp(new Date(now - MAX_NEWS_AGE_MS).toISOString(), now)).toBe(true);
    expect(isFreshNewsTimestamp(new Date(now - MAX_NEWS_AGE_MS - 1).toISOString(), now)).toBe(false);
    expect(isFreshNewsTimestamp(new Date(now + 5 * 60_000 + 1).toISOString(), now)).toBe(false);
    expect(isFreshNewsTimestamp('not-a-date', now)).toBe(false);
  });
});
