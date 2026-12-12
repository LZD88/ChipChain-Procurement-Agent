import test from 'node:test'
import assert from 'node:assert/strict'

import { getPreferences, resetPreferences, updatePreferences } from './preferences.js'

test('preference API uses authenticated same-origin transport for reads and writes', async () => {
  const original = global.fetch
  const calls = []
  global.fetch = async (url, options) => {
    calls.push({ url, options })
    return { ok: true, json: async () => ({ preferences: {}, effective: {} }) }
  }
  try {
    await getPreferences()
    await updatePreferences({ preferred_output: 'chart', preferred_chart_type: null })
    await resetPreferences()

    assert.deepEqual(calls.map(call => call.options.method || 'GET'), ['GET', 'PATCH', 'DELETE'])
    assert.ok(calls.every(call => call.options.credentials === 'same-origin'))
    assert.ok(calls.every(call => call.options.headers['X-Requested-With'] === 'DeepAgent'))
    assert.deepEqual(JSON.parse(calls[1].options.body), {
      preferred_output: 'chart', preferred_chart_type: null,
    })
  } finally {
    global.fetch = original
  }
})
