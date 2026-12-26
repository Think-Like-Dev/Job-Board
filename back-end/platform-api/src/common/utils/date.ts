/** Current UTC calendar date as YYYY-MM-DD for deadline comparisons. */
export function todayIsoDate(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10);
}
