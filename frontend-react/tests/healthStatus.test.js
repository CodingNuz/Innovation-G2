import test from 'node:test'
import assert from 'node:assert/strict'

import { healthLabel } from '../src/healthStatus.js'

test('model ready when backend and models are loaded', () => {
  assert.equal(healthLabel({ status: 'ok', models_loaded: true }), 'model ready')
})

test('models not loaded is distinct from backend offline', () => {
  assert.equal(healthLabel({ status: 'ok', models_loaded: false }), 'models not loaded')
  assert.equal(healthLabel({ status: 'unreachable', models_loaded: false }), 'backend offline')
})

test('missing health data is unreachable', () => {
  assert.equal(healthLabel(null), 'backend offline')
})
