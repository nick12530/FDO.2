import config from '../../risk-config.json';

import type { SymbolTradingSpec } from '../types/smc';

export type SymbolRiskSpec = SymbolTradingSpec;

export function validateRiskConfig(value: unknown): asserts value is typeof config {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new RangeError('Risk configuration must be a JSON object.');
  }
  const settings = value as Record<string, unknown>;
  const requireNumber = (key: string, minimum: number, maximum = Number.POSITIVE_INFINITY) => {
    const candidate = settings[key];
    if (
      typeof candidate !== 'number' ||
      !Number.isFinite(candidate) ||
      candidate < minimum ||
      candidate > maximum
    ) {
      throw new RangeError(`Risk configuration field "${key}" must be between ${minimum} and ${maximum}.`);
    }
    return candidate;
  };
  const requireBoolean = (key: string) => {
    if (typeof settings[key] !== 'boolean') {
      throw new RangeError(`Risk configuration field "${key}" must be a boolean.`);
    }
  };

  const perTrade = requireNumber('riskPercentPerTrade', Number.MIN_VALUE, 100);
  const portfolio = requireNumber('maxPortfolioRiskPercent', Number.MIN_VALUE, 100);
  requireNumber('maxDailyLossPercent', Number.MIN_VALUE, 100);
  if (perTrade > portfolio) {
    throw new RangeError('Per-trade risk cannot exceed the portfolio risk limit.');
  }
  for (const key of ['maxConsecutiveLosses', 'maxOpenPositions', 'maxTradesPerHour']) {
    const candidate = requireNumber(key, key === 'maxTradesPerHour' ? 0 : 1);
    if (!Number.isInteger(candidate)) {
      throw new RangeError(`Risk configuration field "${key}" must be an integer.`);
    }
  }
  for (const key of [
    'maxMicroFloorRiskDollar',
    'maxMicroFloorRiskPercent',
    'directionCooldownMinutes',
    'samePoiCooldownMinutes',
  ]) {
    requireNumber(key, 0, key === 'maxMicroFloorRiskPercent' ? 100 : Number.POSITIVE_INFINITY);
  }
  requireNumber('brokerLeverage', Number.MIN_VALUE);
  for (const key of [
    'adaptiveMicroFloorEnabled',
    'directionCooldownEnabled',
    'hourlyLimitEnabled',
  ]) {
    requireBoolean(key);
  }

  if (typeof settings.newsBlackoutTimeZone !== 'string' || !settings.newsBlackoutTimeZone) {
    throw new RangeError('Risk configuration field "newsBlackoutTimeZone" must be a valid time zone.');
  }
  new Intl.DateTimeFormat('en-US', { timeZone: settings.newsBlackoutTimeZone }).format(new Date(0));
  if (!Array.isArray(settings.newsBlackoutWindows)) {
    throw new RangeError('Risk configuration field "newsBlackoutWindows" must be an array.');
  }
  for (const [index, window] of settings.newsBlackoutWindows.entries()) {
    if (!window || typeof window !== 'object' || Array.isArray(window)) {
      throw new RangeError(`News blackout window ${index} must be an object.`);
    }
    const candidate = window as Record<string, unknown>;
    const validTime = (time: unknown): time is string =>
      typeof time === 'string' && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(time);
    if (!validTime(candidate.start) || !validTime(candidate.end) || candidate.start >= candidate.end) {
      throw new RangeError(`News blackout window ${index} must have valid start and end times.`);
    }
  }
}

validateRiskConfig(config);

export const RISK_CONFIG = {
  ...config,
  brokerLeverage: config.brokerLeverage,
  directionCooldownEnabled: config.directionCooldownEnabled,
  hourlyLimitEnabled: config.hourlyLimitEnabled,
  maxTradesPerHour: config.maxTradesPerHour,
  directionCooldownMs: config.directionCooldownMinutes * 60_000,
  samePoiCooldownMs: config.samePoiCooldownMinutes * 60_000,
} as const;

export function isAdaptiveMicroFloorAllowed(equity: number, minimumLotRisk: number): boolean {
  return (
    RISK_CONFIG.adaptiveMicroFloorEnabled &&
    Number.isFinite(equity) &&
    equity > 0 &&
    Number.isFinite(minimumLotRisk) &&
    minimumLotRisk >= 0 &&
    minimumLotRisk <= RISK_CONFIG.maxMicroFloorRiskDollar &&
    minimumLotRisk <= equity * (RISK_CONFIG.maxMicroFloorRiskPercent / 100)
  );
}

export function isWithinConfiguredNewsBlackout(date: Date): boolean {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: config.newsBlackoutTimeZone,
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date);
  const time = Number(parts.find((part) => part.type === 'hour')?.value) * 60
    + Number(parts.find((part) => part.type === 'minute')?.value);
  return config.newsBlackoutWindows.some(({ start, end }) => {
    const [startHour, startMinute] = start.split(':').map(Number);
    const [endHour, endMinute] = end.split(':').map(Number);
    return time >= startHour * 60 + startMinute && time < endHour * 60 + endMinute;
  });
}

export function calculateRiskBasedVolume(
  equity: number,
  riskPercent: number,
  stopDistancePrice: number,
  spec: Pick<SymbolRiskSpec, 'tickSize' | 'tickValue' | 'contractSize' | 'volumeMin' | 'volumeMax' | 'volumeStep'>,
  allowMicroFloor: boolean
): number | null {
  if (
    ![equity, riskPercent, stopDistancePrice, spec.tickSize, spec.tickValue, spec.volumeMin, spec.volumeMax, spec.volumeStep]
      .every(Number.isFinite) ||
    equity <= 0 ||
    riskPercent <= 0 ||
    stopDistancePrice <= 0 ||
    spec.tickSize <= 0 ||
    spec.tickValue <= 0 ||
    !Number.isFinite(spec.contractSize) ||
    spec.contractSize <= 0 ||
    spec.volumeMin <= 0 ||
    spec.volumeMax < spec.volumeMin ||
    spec.volumeStep <= 0
  ) {
    return null;
  }

  const riskAmount = equity * riskPercent / 100;
  const riskPerLot = stopDistancePrice / spec.tickSize * spec.tickValue;
  const rawVolume = riskAmount / riskPerLot;

  if (rawVolume < spec.volumeMin) {
    // Smart Adaptive Micro-Floor:
    // If raw volume is below broker minimum (e.g. 0.007 < 0.01L), don't block valid signals
    // on small or micro accounts if 0.01 lot dollar risk is <= $15.0 or <= 3.5% equity.
    if (allowMicroFloor && isAdaptiveMicroFloorAllowed(equity, riskPerLot * spec.volumeMin)) {
      return spec.volumeMin;
    }
    return null;
  }
  const steps = Math.floor((Math.min(rawVolume, spec.volumeMax) - spec.volumeMin) / spec.volumeStep + 1e-9);
  const volume = spec.volumeMin + Math.max(0, steps) * spec.volumeStep;
  const precision = Math.min(8, (String(spec.volumeStep).split('.')[1] || '').length);
  const normalized = Number(volume.toFixed(precision));
  return normalized >= spec.volumeMin && normalized <= spec.volumeMax ? normalized : null;
}
