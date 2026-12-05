export const MAX_NEWS_AGE_MS = 24 * 60 * 60 * 1000;
const MAX_FUTURE_NEWS_SKEW_MS = 5 * 60 * 1000;

export function isFreshNewsTimestamp(publishedAt: string, now = Date.now()): boolean {
  const publishedAtMs = Date.parse(publishedAt);
  return (
    Number.isFinite(publishedAtMs) &&
    publishedAtMs >= now - MAX_NEWS_AGE_MS &&
    publishedAtMs <= now + MAX_FUTURE_NEWS_SKEW_MS
  );
}
