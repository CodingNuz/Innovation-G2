export const THREAT_VERDICTS = new Set(['spam', 'malware', 'suspicious'])
export const CLEAR_VERDICTS = new Set(['ham', 'benign'])
export const UNKNOWN_VERDICTS = new Set(['cannot_assess'])
export const VERDICT_ORDER = ['spam', 'ham', 'malware', 'benign', 'suspicious', 'cannot_assess']
export const VERDICT_LABELS = {
  spam: 'Spam',
  ham: 'Ham',
  malware: 'Malware',
  benign: 'Benign',
  suspicious: 'Suspicious',
  cannot_assess: 'Cannot assess',
}

/** Canonical verdict key used by filters, charts and the table. */
export function normaliseVerdict(value) {
  if (typeof value !== 'string') return 'unknown'
  const key = value.trim().toLowerCase().replace(/[\s_]+/g, '_')
  return key || 'unknown'
}

/** Bad, good, uncertain or neutral tone for a verdict chip. */
export function verdictTone(key) {
  if (THREAT_VERDICTS.has(key)) return 'bad'
  if (CLEAR_VERDICTS.has(key)) return 'good'
  if (UNKNOWN_VERDICTS.has(key)) return 'unknown'
  return 'neutral'
}

/** Human-readable label with a fallback for unknown values. */
export function verdictLabel(key) {
  if (VERDICT_LABELS[key]) return VERDICT_LABELS[key]
  return key.charAt(0).toUpperCase() + key.slice(1)
}
