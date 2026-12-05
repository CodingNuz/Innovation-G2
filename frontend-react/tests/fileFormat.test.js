import test from 'node:test'
import assert from 'node:assert/strict'

import { formatLabel, platformLabel, percentLabel } from '../src/fileFormat.js'

test('every format the scanner can report has a name, not just PE and APK', () => {
  assert.equal(formatLabel('pe'), 'Windows PE')
  assert.equal(formatLabel('apk'), 'Android APK')
  assert.equal(formatLabel('pdf'), 'PDF')
  assert.equal(formatLabel('elf'), 'Linux ELF')
  assert.equal(formatLabel('macho'), 'macOS Mach-O')
  assert.equal(formatLabel('script'), 'Script')
})

test('an unknown or missing format is not passed off as an Android APK', () => {
  assert.equal(formatLabel('unknown'), 'Unknown file type')
  assert.equal(formatLabel(undefined), 'Unknown file type')
  assert.equal(formatLabel('zzz'), 'ZZZ')
})

test('history platform follows the real format', () => {
  assert.equal(platformLabel('pe'), 'Windows')
  assert.equal(platformLabel('apk'), 'Android')
  assert.equal(platformLabel('pdf'), 'PDF')
  assert.equal(platformLabel('elf'), 'Linux')
  assert.equal(platformLabel(undefined), 'Unknown')
})

test('a verdict with no probability is shown as n/a, not 0.0%', () => {
  assert.equal(percentLabel(0.5), '50.0%')
  assert.equal(percentLabel(0), '0.0%')
  assert.equal(percentLabel(null), 'n/a')
  assert.equal(percentLabel(undefined), 'n/a')
})
