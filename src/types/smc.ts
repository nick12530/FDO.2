import type { CandlestickAnalysis, CandlestickPatternMatch } from '../engine/candlestickPatterns';
import type { PairAnalysis } from '../engine/multiPairScanner';

export interface Candle {
  time: number; // Unix timestamp in seconds or ms
  timeStr: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface Swing {
  idx: number;
  price: number;
  kind: 'H' | 'L';
  time?: number;
}

export interface StructureEvent {
  kind: 'BOS' | 'CHoCH';
  direction: 'bullish' | 'bearish';
  price: number;
  bar: number;
  time?: number;
}

export interface Zone {
  kind: 'FVG' | 'OB';
  top: number;
  bottom: number;
  bullish: boolean;
  born: number; // bar index where formed
  bornTime?: number;
  filled: boolean;
  tests: number;
}

export interface DealingRange {
  low: number;
  high: number;
  equilibrium: number;
}

export interface SessionItem {
  id: 'london' | 'new_york' | 'asian' | 'sydney';
  name: string;
  active: boolean;
  hours: string;
}

export interface SessionInfo {
  london: boolean;
  new_york: boolean;
  asian: boolean;
  sydney: boolean;
  tradable: boolean;
  currentUtcTime: string;
  currentEatTime?: string; // East Africa Time (UTC+3)
  activeSessionName: string;
  londonOpenWindow?: boolean; // 07:00 – 10:00 UTC / 10:00 – 13:00 EAT
  newYorkSilverBullet?: boolean; // 13:00 – 16:00 UTC / 16:00 – 19:00 EAT
  asianConsolidation?: boolean; // 21:00 – 05:00 UTC / 00:00 – 08:00 EAT (suppressed)
  isHighVolumeWindow?: boolean; // true during London Open or NY Silver Bullet
  sessions: SessionItem[];
}

export interface LiquiditySweepInfo {
  hasSweep: boolean;
  type?: 'ASIAN_HIGH_SWEEP' | 'ASIAN_LOW_SWEEP' | 'SWING_HIGH_SFP' | 'SWING_LOW_SFP';
  sweptPrice?: number;
  rejectionConfirmed?: boolean;
  description?: string;
}

export interface TriggerPattern {
  name: string;
  bias: 'bullish' | 'bearish';
  timeframe: string;
  timeStr: string;
  open: number;
  high: number;
  low: number;
  close: number;
  wickRatio: string;
  explanation: string;
}

export type TradeDirection = 'BUY' | 'SELL';
export type InstrumentType = 'standard' | 'synthetic';
export type SignalSetupClass = 'A_EXECUTE' | 'B_WATCH' | 'C_BLOCKED' | 'D_INVALID';
export type SetupLifecycleStage =
  | 'NO_SWEEP'
  | 'SWEEP'
  | 'DISPLACEMENT'
  | 'STRUCTURE_BREAK'
  | 'POI_RETEST'
  | 'CONFIRMED';

export interface HumanSignalExplanation {
  headline: string;
  simpleSummary: string;
  marketCondition: string;
  tradeRationale: string;
  howToTrade: string;
  riskRewardSummary: string;
}

export interface Signal {
  signalId?: string;
  setupClass?: SignalSetupClass;
  strategy?: 'SMC POI Retest' | 'Trend Pullback' | 'Volatility Breakout';
  direction: TradeDirection;
  timeframe: 'M1' | 'M5' | 'M15';
  score: number; // Normalized score from 0 to 100 under scoringPolicyVersion
  scoringPolicyVersion: number;
  generatedAt: string;
  availableAt: string;
  sourceCandleOpenTime: number;
  sourceCandleCloseTime: number;
  entry: number;
  sl: number;
  tp: number;
  tp1?: number; // Target 1 (1:1.5 to 1:2 RR / Conservative / First pool)
  tp2?: number; // Target 2 (1:3 to 1:4 RR / Major structural swing / High pip)
  tp3?: number; // Target 3 (1:5 to 1:8+ RR / Dealing Range Extreme / Runner)
  slPips?: number;
  targetPips1?: number;
  targetPips2?: number;
  targetPips3?: number;
  targetPips?: number;
  expiryTimestamp?: number; // Unix timestamp in ms when entry window passes
  validitySeconds?: number; // Countdown seconds remaining for entry
  isSniper?: boolean;
  sniperQualityIndex?: number; // Legacy alias for normalized confluence score, not a probability.
  sniperGrade?: 'A+' | 'A' | 'B'; // Heuristic confluence tier.
  optimalTradeEntry?: number; // Pinpoint OTE Retest Price (62% fib / POI equilibrium)
  mitigationType?: string; // Type of institutional mitigation (+OB, -OB, FVG, SFP)
  recommendedLot?: number; // Auto-calculated safe lot size
  reasons: string[];
  atr: number;
  timestamp: string;
  actionReason?: string;
  perfectEntryReason?: string;
  triggerPattern?: TriggerPattern;
  candlestickPattern?: CandlestickPatternMatch;
  humanExplanation?: HumanSignalExplanation;
  liquiditySweep?: LiquiditySweepInfo;
  isOutOfSessionException?: boolean;
  executionMode?: 'MARKET' | 'PULLBACK_LIMIT';
  regime?: 'TRENDING' | 'EXPANSION' | 'CHOP' | 'LOW_VOL';
  volumeMetrics?: VolumeMetrics;
  confluenceBreakdown?: MultiFactorConfluenceBreakdown;
  setupLifecycleStage?: SetupLifecycleStage;
}

export interface Position {
  ticket: number;
  brokerTicket?: number;
  positionTicket?: number;
  symbol?: string;
  time: string;
  type: TradeDirection;
  volume: number; // lots
  initialVolume?: number;
  price_open: number;
  sl: number;
  initialSl?: number;
  tp: number;
  initialTp?: number;
  profit: number;
  pips: number;
  magic: number;
  comment: string;
  beLocked?: boolean;
  trailLocked?: boolean;
  partialTaken?: boolean; // 50% scale-out executed at 1.5R
  partialProfitLocked?: number;
  trailedOrderBlockId?: string; // ID of OB currently anchoring trailed SL
  strategyRationale?: string;
  strategyOrderBlock?: Zone;
}

export interface PendingOrder {
  ticket: number;
  symbol: string;
  type: 'BUY_LIMIT' | 'SELL_LIMIT';
  direction: TradeDirection;
  volume: number;
  entry: number;
  sl: number;
  tp: number;
  score: number;
  strategy: string;
  timeframe?: string;
  createdTime: number; // timestamp ms
  ttlSeconds: number; // total hold duration in seconds
  expiresAt: number; // timestamp ms
  remainingSeconds: number;
  maxDriftPips: number;
  currentDriftPips: number;
  status: 'PENDING' | 'TRIGGERED' | 'CANCELLED';
  isBrokerOrder?: boolean;
  strategyRationale?: string;
  strategyOrderBlock?: Zone;
}

export interface ClosedTrade {
  ticket: number;
  symbol?: string;
  orderTicket?: number;
  positionTicket?: number;
  openTime?: string;
  openedAt?: string;
  closeTime?: string;
  closedAt?: string;
  type: TradeDirection;
  volume: number;
  openPrice: number;
  closePrice: number;
  sl?: number;
  tp?: number;
  profit: number;
  pips: number;
  reason: 'TP' | 'SL' | 'Manual' | 'KillSwitch' | 'PARTIAL_TP';
  comment?: string;
  strategyRationale?: string;
  strategyOrderBlock?: Zone;
  status?: 'RUNNING' | 'CLOSED';
}

export interface JournalSignalRecord {
  id: string;
  strategyVersion?: string;
  sourceCandleOpenTime?: number;
  sourceCandleCloseTime?: number;
  scoringPolicyVersion?: number;
  setupClass?: SignalSetupClass;
  positionTicket?: number;
  timestamp: string; // ISO string
  symbol: string;
  direction: TradeDirection;
  strategy: string;
  timeframe: string;
  score: number;
  entry: number;
  sl: number;
  tp: number;
  status: 'PENDING' | 'EXECUTED' | 'REJECTED';
  rejectionReason?: string;
  ticket?: number;
  volume?: number;
  rationale?: string;
  lifecycleEvents?: Array<{
    timestamp: string;
    state: 'REJECTED' | 'PENDING' | 'EXECUTED';
    rejectionReason?: string;
    ticket?: number;
  }>;
}

export interface JournalTradeRecord extends ClosedTrade {
  status: 'RUNNING' | 'CLOSED';
  signalId?: string;
  initialSl?: number;
  initialVolume?: number;
  executionState?: 'BROKER_CONFIRMED' | 'PAPER' | 'CLOSED';
  protectionState?: 'PROTECTED' | 'UNPROTECTED' | 'UNKNOWN';
}

export interface EngineLog {
  id: string;
  t: string;
  msg: string;
  type?: 'info' | 'trade' | 'warn' | 'error' | 'signal';
}

export interface EconomicEvent {
  id: string;
  time: string;
  currency: 'USD' | 'EUR' | 'GBP' | 'JPY';
  event: string;
  impact: 'high' | 'medium' | 'low';
  forecast: string;
  previous: string;
  minutesRemaining: number;
  actual?: string;
  surpriseScore?: number; // Normalized deviation (-2.0 to +2.0)
  surpriseDirection?: 'BULLISH' | 'BEARISH' | 'INLINE' | 'PENDING';
}

export interface EconomicCalendarStatus {
  available: boolean;
  source?: string;
  updatedAt?: string;
  error?: string;
}

export interface EconomicCalendarSnapshot {
  events: EconomicEvent[];
  source: string;
  updatedAt: string;
}

export interface VolumeMetrics {
  available: boolean;
  currentVolume: number;
  avgVolume20: number;
  rvol: number; // e.g. 2.4 = 240% of 20-period baseline
  volumeType: 'DISPLACEMENT' | 'ABSORPTION' | 'NEUTRAL' | 'LOW_LIQUIDITY';
  cvdDelta: number; // Candle-direction tick-volume proxy, not exchange-side volume delta
  isInstitutionalSpike: boolean; // Legacy field name; only reflects elevated broker tick volume.
  isAbsorptionWick: boolean;
  pocPrice?: number; // Tick-volume-weighted price-bin proxy
}

export interface NewsSentimentItem {
  id: string;
  title: string;
  source: string;
  publishedAt: string;
  sentimentScore: number; // -1.0 (bearish) to +1.0 (bullish)
  urgency: 'FLASH' | 'BREAKING' | 'ROUTINE';
  catalystType: 'MACRO_DATA' | 'CENTRAL_BANK' | 'GEOPOLITICAL' | 'EARNINGS' | 'MARKET_FLOW';
  affectedAssets: string[]; // e.g. ['USD', 'XAUUSD', 'EURUSD']
  summary: string;
  link?: string;
}

export interface IntermarketStatus {
  hasLiveData?: boolean;
  dxyBias: 'bullish' | 'bearish' | 'neutral';
  dxyChangePct: number;
  vixLevel: number;
  vixRegime: 'CALM' | 'ELEVATED' | 'CRISIS';
  riskRegime: 'RISK_ON' | 'RISK_OFF' | 'NEUTRAL';
  goldDriver: string;
  recommendedStopBuffer: number; // ATR SL multiplier (e.g. 1.0 to 1.4)
}

export interface MultiFactorConfluenceBreakdown {
  smcStructureScore: number;
  volumeRvolScore: number;
  macroSurpriseScore: number;
  newsSentimentScore: number;
  intermarketScore: number;
  totalScore: number;
  verdict: 'PRIME_INSTITUTIONAL' | 'HIGH_CONFLUENCE' | 'MODERATE' | 'DISQUALIFIED';
  reasons: string[];
}


export interface MultiTimeframeAlignment {
  tf: 'M1' | 'M5' | 'M15' | 'H1' | 'H4';
  bias: 'bullish' | 'bearish' | 'ranging';
  lastEvent: 'BOS' | 'CHoCH' | 'SWING';
  status: string;
}

export interface Scenario {
  id: string;
  title: string;
  subtitle: string;
  description: string;
  expectedOutcome: string;
  expectedSignal: TradeDirection;
  expectedWinRate: string;
}

// ==========================================
// DECOUPLED SLICE INTERFACES (Priority 1 & 4)
// ==========================================

export interface TickerState {
  time: string;
  quoteUpdatedAt?: number;
  symbol: string;
  displayName?: string;
  brokerTimeStr?: string;
  kenyaTimeStr?: string;
  bid: number;
  ask: number;
  spread: number;
  equity: number;
  balance: number;
  high24h: number;
  low24h: number;
  change24h: number;
  change24hPct: number;
  volume24h: string;
  marketDataAvailable?: boolean;
}

export type ChartTimeframe = 'M1' | 'M5' | 'M15' | 'H1' | 'H4';

export interface TimeframeIndicatorData {
  timeframe: ChartTimeframe;
  zones: Zone[];
  dealing_range: DealingRange | null;
  bias: 'bullish' | 'bearish' | 'ranging';
  bos: StructureEvent | null;
  choch: StructureEvent | null;
  price_pos: number | null;
  atr: number;
}

export interface MarketState {
  activeSymbol?: string;
  bias: 'bullish' | 'bearish' | 'ranging';
  bos: StructureEvent | null;
  choch: StructureEvent | null;
  dealing_range: DealingRange | null;
  price_pos: number | null; // 0 to 1
  signal: Signal | null;
  signals: Signal[];
  instrumentType: InstrumentType;
  zones: Zone[];
  history: number[];
  brokerMarketData: boolean;
  accountMode: 'demo' | 'live' | 'contest' | 'unknown' | null;
  symbolSpec: SymbolTradingSpec | null;
  currentTimeframe: ChartTimeframe;
  candlesM1: Candle[];
  candlesM5: Candle[];
  candlesM15: Candle[];
  candlesH1: Candle[];
  candlesH4?: Candle[];
  timeframeData?: Record<ChartTimeframe, TimeframeIndicatorData>;
  mtfAlignment: MultiTimeframeAlignment[];
  candlestickAnalysis?: CandlestickAnalysis;
  scannerAnalyses?: PairAnalysis[];
  bestOpportunity?: PairAnalysis | null;
  lastExecutionError?: {
    symbol: string;
    message: string;
    timestamp: number;
    isTradeDisabled?: boolean;
  } | null;
}

export interface SymbolTradingSpec {
  point: number;
  tickSize: number;
  tickValue: number;
  contractSize: number;
  volumeMin: number;
  volumeMax: number;
  volumeStep: number;
  tradeStopsLevel: number;
  tradeFreezeLevel: number;
  tradeMode?: number;
  tradeDisabled?: boolean;
}

export interface PositionsState {
  positions: Position[];
  closedTrades: ClosedTrade[];
  pendingOrders?: PendingOrder[];
  selectedTicket?: number | null;
}

export interface CompoundingStageInfo {
  stage: number;
  name: string;
  minBal: number;
  maxBal: number;
  progressPct: number;
  recommendedLot: number;
  maxTrades: number;
  targetPnlPerTrade: string;
  nextMilestone: string;
}

import { MarketScheduleStatus } from '../engine/marketHours';

export interface EngineState {
  kill_switch: boolean;
  auto_trade: boolean;
  auto_be_enabled: boolean;
  news_blackout: boolean;
  session: SessionInfo;
  connected: boolean;
  circuit_breaker_enabled: boolean;
  max_spread_points: number;
  daily_loss_pct: number;
  daily_drawdown_pct: number;
  compoundingStage: CompoundingStageInfo;
  marketSchedule?: MarketScheduleStatus;
  mt5Account?: {
    connected: boolean;
    login: string;
    server: string;
    broker: string;
    currency?: string;
    balance: number;
    equity: number;
    freeMargin: number;
    leverage?: number;
  };
  leverage?: number;
  autoSelectBestScenario?: boolean;
  executionMode?: 'MARKET' | 'PULLBACK_LIMIT';
}

export interface MacroSentimentState {
  newsItems: NewsSentimentItem[];
  economicEvents: EconomicEvent[];
  intermarket: IntermarketStatus;
  globalSentimentScore: number; // -100 to +100
  globalSentimentLabel: 'EXTREME_BEARISH' | 'BEARISH' | 'NEUTRAL' | 'BULLISH' | 'EXTREME_BULLISH';
  activeCatalysts: string[];
  updatedAt: string;
}

export interface EventsState {
  log: EngineLog[];
  economicEvents: EconomicEvent[];
  economicCalendarStatus: EconomicCalendarStatus;
  macroSentiment?: MacroSentimentState;
}

export interface AccountRiskConfig {
  balance: number;
  equity: number;
  margin_free: number;
  margin_used: number;
  leverage?: number;
  initial_balance: number;
  daily_start_balance: number;
  max_daily_loss_pct: number;
  risk_pct: number;
  auto_rr: number;
  daily_drawdown_pct: number;
  daily_loss_hit: boolean;
  autoSelectBestScenario?: boolean;
}

export type AccountState = AccountRiskConfig;

// Composition of all slices for backwards compatibility
export interface TerminalSnapshot extends TickerState, MarketState, EngineState {
  margin_free: number;
  positions: Position[];
  log: EngineLog[];
  economicEvents: EconomicEvent[];
  macroSentiment?: MacroSentimentState;
}

export type StoreChannel = 'ticker' | 'market' | 'positions' | 'engine' | 'events' | 'scanner';

export interface SMCIndicatorConfig {
  orderBlocks: boolean;
  fairValueGaps: boolean;
  structure: boolean;
  signals: boolean;
  trades: boolean;
  tvEma?: boolean;
  tvRsi?: boolean;
  tvVwap?: boolean;
}

export const DEFAULT_INDICATOR_CONFIG: SMCIndicatorConfig = {
  orderBlocks: true,
  fairValueGaps: true,
  structure: true,
  signals: true,
  trades: true,
  tvEma: true,
  tvRsi: false,
  tvVwap: false,
};
