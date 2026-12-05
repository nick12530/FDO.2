import { describe, expect, it } from 'vitest';
import {
  buildSignalRationale,
  closedTradeDayKey,
  findCorrespondingOrderBlock,
  localDayKey,
  readStoredJournalSignals,
  readStoredJournalTrades,
  reconcileBrokerOpenPositionsInJournal,
  reconcileFilledJournalSignals,
  recordJournalSignal,
} from './tradeJournal';
import type { ClosedTrade, Position, Signal, Zone } from '../types/smc';

const exampleSignal: Signal = {
  direction: 'BUY',
  timeframe: 'M15',
  score: 50,
  scoringPolicyVersion: 3,
  entry: 2300,
  sl: 2295,
  tp: 2310,
  reasons: ['Bullish structure break', 'Discount-zone retest'],
  atr: 2,
  timestamp: '2026-06-20T09:00:00.000Z',
  actionReason: 'Liquidity sweep and displacement confirmed.',
};

const exampleTrade: ClosedTrade = {
  ticket: 10,
  openTime: '09:00:00',
  closeTime: '09:30:00',
  closedAt: '2026-06-20T09:30:00.000Z',
  type: 'BUY',
  volume: 0.01,
  openPrice: 2300,
  closePrice: 2305,
  profit: 5,
  pips: 50,
  reason: 'TP',
  comment: 'SMC',
};

const zones: Zone[] = [
  { kind: 'OB', top: 102, bottom: 100, bullish: true, born: 1, filled: false, tests: 0 },
  { kind: 'OB', top: 95, bottom: 93, bullish: true, born: 2, filled: false, tests: 0 },
  { kind: 'OB', top: 101, bottom: 99, bullish: false, born: 3, filled: false, tests: 0 },
  { kind: 'OB', top: 100, bottom: 98, bullish: true, born: 4, filled: true, tests: 0 },
];

describe('trade journal helpers', () => {
  it('keeps signal confluence details in the recorded rationale', () => {
    expect(buildSignalRationale(exampleSignal)).toContain('Liquidity sweep and displacement confirmed.');
    expect(buildSignalRationale(exampleSignal)).toContain('Bullish structure break');
    expect(buildSignalRationale(exampleSignal)).toContain('BUY M15 signal (score 50)');
  });

  it('uses the device-local calendar date for closes', () => {
    const date = new Date(2026, 5, 20, 12);
    expect(localDayKey(date)).toBe('2026-06-20');
    expect(closedTradeDayKey(exampleTrade)).toBe(localDayKey(exampleTrade.closedAt!));
  });

  it('leaves historical trades without a close timestamp unassigned to a calendar day', () => {
    expect(closedTradeDayKey({ ...exampleTrade, closedAt: undefined })).toBe('');
  });

  it('links a trade to the nearest active order block on its side', () => {
    expect(findCorrespondingOrderBlock('BUY', 99.5, zones)?.born).toBe(1);
    expect(findCorrespondingOrderBlock('SELL', 99.5, zones)?.born).toBe(3);
    expect(findCorrespondingOrderBlock('BUY', 150, [])).toBeUndefined();
  });

  it('marks a pending signal executed only after its broker ticket appears as a position', () => {
    const ticket = 987654321;
    const pending = recordJournalSignal({
      id: `pending-test-${ticket}`,
      symbol: 'XAUUSD',
      direction: 'BUY',
      strategy: 'SMC',
      timeframe: 'M1',
      score: 80,
      entry: 2300,
      sl: 2295,
      tp: 2310,
      status: 'PENDING',
      ticket,
      volume: 0.01,
    });

    reconcileFilledJournalSignals([]);
    expect(readStoredJournalSignals().find((signal) => signal.id === pending.id)?.status).toBe('PENDING');

    reconcileFilledJournalSignals([ticket]);
    expect(readStoredJournalSignals().find((signal) => signal.id === pending.id)?.status).toBe('EXECUTED');
  });

  it('keeps one signal identity and appends only distinct lifecycle transitions', () => {
    const id = `baseline-v1-journal-test-${Date.now()}`;
    const record = {
      id,
      symbol: 'XAUUSD',
      direction: 'BUY' as const,
      strategy: 'SMC POI Retest',
      timeframe: 'M5',
      score: 82,
      entry: 2300,
      sl: 2295,
      tp: 2310,
    };

    recordJournalSignal({ ...record, status: 'REJECTED', rejectionReason: 'spread' });
    recordJournalSignal({ ...record, status: 'PENDING', ticket: 987654322, volume: 0.01 });
    recordJournalSignal({ ...record, status: 'PENDING', ticket: 987654322, volume: 0.01 });
    recordJournalSignal({ ...record, status: 'EXECUTED', ticket: 987654322, volume: 0.01 });

    const matches = readStoredJournalSignals().filter((signal) => signal.id === id);
    expect(matches).toHaveLength(1);
    expect(matches[0].status).toBe('EXECUTED');
    expect(matches[0].lifecycleEvents?.map((event) => event.state)).toEqual([
      'REJECTED',
      'PENDING',
      'EXECUTED',
    ]);
  });

  it('journals broker-confirmed open positions once and records missing protection', () => {
    const ticket = Date.now();
    const signalId = `baseline-v1-open-position-${ticket}`;
    const position: Position = {
      ticket,
      symbol: 'XAUUSD',
      time: '2026-06-20T09:00:00.000Z',
      type: 'BUY',
      volume: 0.01,
      price_open: 2300,
      sl: 0,
      tp: 2310,
      profit: 1,
      pips: 10,
      magic: 123,
      comment: 'manual',
    };

    recordJournalSignal({
      id: signalId,
      symbol: 'XAUUSD',
      direction: 'BUY',
      strategy: 'SMC POI Retest',
      timeframe: 'M1',
      score: 80,
      entry: 2300,
      sl: 2295,
      tp: 2310,
      status: 'PENDING',
      ticket: ticket - 1,
      positionTicket: ticket,
    });
    reconcileFilledJournalSignals([ticket]);
    reconcileBrokerOpenPositionsInJournal([{ ...position, sl: 2295 }]);
    reconcileBrokerOpenPositionsInJournal([position]);

    const matches = readStoredJournalTrades().filter((trade) => trade.ticket === ticket);
    expect(matches).toHaveLength(1);
    expect(matches[0].signalId).toBe(signalId);
    expect(matches[0].executionState).toBe('BROKER_CONFIRMED');
    expect(matches[0].initialSl).toBe(2295);
    expect(matches[0].sl).toBe(0);
    expect(matches[0].protectionState).toBe('UNPROTECTED');
  });
});
