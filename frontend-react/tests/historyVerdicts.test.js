import test from 'node:test'
import assert from 'node:assert/strict'

import { normaliseVerdict } from '../src/historyVerdicts.js'

test('history flags a suspicious scan verdict', () => {
  assert.equal(normaliseVerdict('SUSPICIOUS'), 'suspicious')
})

test('history marks cannot_assess as unknown', () => {
  assert.equal(normaliseVerdict('CANNOT_ASSESS'), 'cannot_assess')
})

test('history keeps existing verdict labels unchanged', () => {
  assert.equal(normaliseVerdict(' Spam '), 'spam')
  assert.equal(normaliseVerdict('BENIGN'), 'benign')
})
