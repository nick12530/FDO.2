import { describe, expect, it } from 'vitest';
import type { Signal } from '../types/smc';
import { buildSignalId, BASELINE_STRATEGY_VERSION } from './signalIdentity';

const signal: Signal = {
  strategy: 'SMC POI Retest',
  direction: 'BUY',
  timeframe: 'M5',
  score: 82,
  scoringPolicyVersion: 3,
  generatedAt: '2026-06-20T09:05:00.000Z',
  availableAt: '2026-06-20T09:05:00.000Z',
  sourceCandleOpenTime: 1_782_000_000_000,
  sourceCandleCloseTime: 1_782_000_300_000,
  entry: 2300,
  sl: 2295,
  tp: 2310,
  reasons: [],
  atr: 2,
  timestamp: '2026-06-20T09:05:00.000Z',
};

describe('baseline signal identity', () => {
  it('is stable for the same setup and separates strategy, direction, timeframe, and source bar', () => {
    const identity = buildSignalId('XAUUSD', signal);

    expect(identity).toContain(BASELINE_STRATEGY_VERSION);
    expect(buildSignalId('XAUUSD', { ...signal, score: 95, entry: 2301 })).toBe(identity);
    expect(buildSignalId('XAUUSD', { ...signal, strategy: 'Trend Pullback' })).not.toBe(identity);
    expect(buildSignalId('XAUUSD', { ...signal, direction: 'SELL' })).not.toBe(identity);
    expect(buildSignalId('XAUUSD', { ...signal, sourceCandleOpenTime: signal.sourceCandleOpenTime + 1 })).not.toBe(identity);
  });
});
