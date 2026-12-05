import type { Signal } from '../types/smc';

export const BASELINE_STRATEGY_VERSION = 'baseline-v1';

function identityPart(value: string): string {
  return value.trim().replace(/[^a-zA-Z0-9_-]+/g, '_').slice(0, 40) || 'unknown';
}

export function buildSignalId(
  symbol: string,
  signal: Pick<Signal, 'strategy' | 'timeframe' | 'direction' | 'sourceCandleOpenTime' | 'generatedAt' | 'availableAt' | 'timestamp' | 'entry' | 'sl' | 'tp'>
): string {
  const sourceTime = Number.isFinite(signal.sourceCandleOpenTime)
    ? Math.trunc(signal.sourceCandleOpenTime)
    : Date.parse(signal.availableAt || signal.generatedAt || signal.timestamp);
  const sourceKey = Number.isFinite(sourceTime)
    ? String(sourceTime)
    : `levels_${signal.entry}_${signal.sl}_${signal.tp}`;
  const strategy = identityPart(signal.strategy || 'SMC_POI_Retest');
  return [
    BASELINE_STRATEGY_VERSION,
    identityPart(symbol.toUpperCase()),
    strategy,
    signal.timeframe,
    signal.direction,
    sourceKey,
  ].join(':');
}

export function withSignalIdentity<T extends Signal>(symbol: string, signal: T): T {
  return { ...signal, signalId: buildSignalId(symbol, signal) };
}
