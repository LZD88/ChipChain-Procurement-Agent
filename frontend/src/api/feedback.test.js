import test from 'node:test'
import assert from 'node:assert/strict'
import { feedbackQuote, submitFeedback, requestEvidence } from './feedback.js'

test('feedback quotes only the selected request main answer and question', () => {
  const messages = [{ role: 'user', content: '问题一' }, { role: 'assistant', requestId: 'one', content: '正文一', source: 'main' },
    { role: 'user', content: '问题二' }, { role: 'assistant', requestId: 'two', content: '中间说明', source: 'analyst' },
    { role: 'assistant', requestId: 'two', content: '过程说明', source: 'main' },
    { role: 'assistant', requestId: 'two', content: '正文二', source: 'main' }]
  assert.deepEqual(feedbackQuote(messages, 'two'), { requestId: 'two', question: '问题二', answer: '正文二' })
  assert.equal(feedbackQuote(messages, 'missing').answer, '')
})

test('feedback uses authenticated CSRF transport and never retries a write', async () => {
  const original = global.fetch, calls = []
  global.fetch = async (url, options) => { calls.push({ url, options }); return { ok: true, json: async () => ({ feedbackId: 'saved' }) } }
  try {
    await submitFeedback({ requestId: 'fixture', question: 'q', answer: 'a', category: 'incorrect' })
    assert.equal(calls[0].options.credentials, 'same-origin')
    assert.equal(calls[0].options.headers['X-Requested-With'], 'DeepAgent')
    const controller = new AbortController(); await requestEvidence('fixture/id', controller.signal)
    assert.match(calls[1].url, /fixture%2Fid/); assert.equal(calls[1].options.signal, controller.signal)
    global.fetch = async () => { throw new TypeError('offline') }
    await assert.rejects(submitFeedback({}), /offline/)
  } finally { global.fetch = original }
})
