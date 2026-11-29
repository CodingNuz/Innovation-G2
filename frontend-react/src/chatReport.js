// Shared logic for turning a streamed assistant answer into a report card.

export const VERDICT_WORDS = [
  'SPAM', 'HAM', 'MALWARE', 'BENIGN', 'SUSPICIOUS', 'CANNOT_ASSESS',
]
const VERDICT_RE = /\b(SPAM|HAM|MALWARE|BENIGN|SUSPICIOUS|CANNOT_ASSESS)\b/gi

/**
 * Choose the tool result behind the answer. A verdict named in the reply
 * outranks a tool result that disagrees with it. When the reply names several
 * verdicts, the last one is the conclusion. */
function pickScored(text, calls) {
  const matches = [...text.matchAll(VERDICT_RE)].map((match) => match[1].toUpperCase())
  const named = matches.at(-1) ?? null
  const scored = calls
    .map((call) => call?.result)
    .filter((result) => result && typeof result.probability === 'number')

  if (named) {
    const matching = scored.filter((result) => String(result.verdict ?? '').toUpperCase() === named)
    if (matching.length > 0) return matching.at(-1)
    return null
  }
  return scored.at(-1) ?? null
}

/** One tool result with word evidence, or null. */
function findSpamResult(calls) {
  return calls
    .map((call) => call?.result)
    .filter((result) => result && Array.isArray(result.suspicious_words))
    .at(-1) ?? null
}

/** Verdict, probability, evidence words and scan metadata for one answer. */
export function parseReport(text, tools) {
  const calls = tools || []
  const fromTool = pickScored(text, calls)
  const match = VERDICT_RE.exec(text)
  VERDICT_RE.lastIndex = 0
  const proseVerdict = match ? match[1].toUpperCase() : null
  const verdict = fromTool?.verdict ? String(fromTool.verdict).toUpperCase() : proseVerdict
  const probability = fromTool?.probability ?? null

  const spam = findSpamResult(calls)
  const words = spam
    ? [
        ...spam.suspicious_words.slice(0, 6).map((w) => ({ ...w, toward: 'spam' })),
        ...(Array.isArray(spam.safe_words) ? spam.safe_words : []).slice(0, 4)
          .map((w) => ({ ...w, toward: 'ham' })),
      ]
    : []

  const scanResult = calls
    .map((call) => call?.result)
    .filter((result) => result && Array.isArray(result.evidence))
    .at(-1) ?? null
  const scan = scanResult
    ? {
        format: scanResult.format,
        decidingLayer: scanResult.deciding_layer,
        coverageTier: scanResult.coverage_tier,
        evidence: (scanResult.evidence || []).slice(0, 4),
        details: (scanResult.details || []).slice(0, 3),
        filename: scanResult.filename,
      }
    : null

  return {
    verdict: VERDICT_WORDS.includes(verdict) ? verdict : null,
    probability,
    words,
    scan,
  }
}
