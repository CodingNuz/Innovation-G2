import test from 'node:test'
import assert from 'node:assert/strict'

import { api } from '../src/api/client.js'
import { spamFileResult } from '../src/spamFile.js'

test('the Spam tab sends a PDF to the spam upload route, not the malware scanner', async () => {
  const calls = []
  const realFetch = globalThis.fetch
  globalThis.fetch = async (url) => {
    calls.push(url)
    return new Response(
      JSON.stringify({ files: [{ filename: 'x.pdf', verdict: 'SPAM', kind: 'spam' }] }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    )
  }
  try {
    const reply = await api.spamUpload(new File(['%PDF'], 'x.pdf'))
    assert.deepEqual(calls, ['/api/spam/upload'])
    assert.equal(reply.kind, 'spam')
  } finally {
    globalThis.fetch = realFetch
  }
})

test('a spam reply is passed through', () => {
  const reply = { verdict: 'SPAM', kind: 'spam', probability: 0.9 }
  assert.equal(spamFileResult(reply, 'x.pdf'), reply)
})

test('a per-file error is shown as the error', () => {
  assert.throws(() => spamFileResult({ error: 'x.pdf has no text to score' }, 'x.pdf'), /no text to score/)
})

test('the spam route reports a PE or APK with the older file_type field', () => {
  assert.throws(() => spamFileResult({ kind: 'malware', file_type: 'pe' }, 'a.exe'), /a\.exe is a Windows PE file/)
  assert.throws(() => spamFileResult({ kind: 'malware', file_type: 'apk' }, 'a.apk'), /an Android APK file/)
})

test('a malware reply names the real format (the scanner reports it as format)', () => {
  assert.throws(() => spamFileResult({ kind: 'malware', format: 'pe' }, 'a.exe'), /a\.exe is a Windows PE file.*Malware tab/)
  assert.throws(() => spamFileResult({ kind: 'malware', format: 'apk' }, 'a.apk'), /an? Android APK file/)
  assert.throws(() => spamFileResult({ kind: 'malware', format: 'elf' }, 'a.out'), /a\.out is a Linux ELF file/)
})
