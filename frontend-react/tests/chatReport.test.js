import test from 'node:test'
import assert from 'node:assert/strict'

import { parseReport } from '../src/chatReport.js'

test('multi-tool answer uses the verdict stated last in the reply', () => {
  const report = parseReport('Verdict: SPAM. The attached file also looks suspicious.', [
    {
      tool: 'check_spam',
      result: { verdict: 'SPAM', probability: 0.99, suspicious_words: [], safe_words: [] },
    },
    {
      tool: 'scan_uploaded_file',
      result: { verdict: 'SUSPICIOUS', probability: 0.8, format: 'pdf' },
    },
  ])

  assert.equal(report.verdict, 'SUSPICIOUS')
  assert.equal(report.probability, 0.8)
})

test('spam result without safe_words still renders its evidence', () => {
  const report = parseReport('Verdict: SPAM', [
    {
      tool: 'check_spam',
      result: {
        verdict: 'SPAM',
        probability: 0.97,
        suspicious_words: [{ word: 'free', weight: 0.3 }],
      },
    },
  ])

  assert.equal(report.verdict, 'SPAM')
  assert.deepEqual(report.words, [{ word: 'free', weight: 0.3, toward: 'spam' }])
})

test('reply with no matching scored tool keeps the prose verdict', () => {
  const report = parseReport('The file is CANNOT_ASSESS.', [
    { tool: 'check_spam', result: { verdict: 'SPAM', probability: 0.9 } },
  ])

  assert.equal(report.verdict, 'CANNOT_ASSESS')
  assert.equal(report.probability, null)
})
