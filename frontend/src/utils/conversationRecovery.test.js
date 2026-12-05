import test from 'node:test'
import assert from 'node:assert/strict'
import { getChatRunStatus, streamChat } from '../api/chat.js'
import { getMessages } from '../api/history.js'
import { createChatRunJournal } from './chatRunJournal.js'
import { createConversations } from './conversations.js'

function memoryStorage() {
  const values = new Map()
  return {
    get length() { return values.size },
    key: index => [...values.keys()][index] ?? null,
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: key => values.delete(key),
  }
}

const approval = {
  thread_id: 'procurement-thread',
  interrupt_type: 'hitl_approval',
  action_requests: [{ name: 'order_create', args: { decision_id: 'DEC-TEST' } }],
}

test('离开工作台时取消状态查询，刷新仍能读取原请求编号', async t => {
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = '0b841c86-9dad-47bf-8eb2-8b13013b8132'
  journal.save({ id, kind: 'chat', threadId: null, projectId: null, createdAt: Date.now() })
  let signal
  const store = createStore(t, journal, {
    getChatRunStatus: (requestId, querySignal) => {
      assert.equal(requestId, id)
      signal = querySignal
      return new Promise((_, reject) => querySignal.addEventListener('abort', () => reject(querySignal.reason), { once: true }))
    },
  })
  const restoring = store.restorePending()
  assert.equal(signal.aborted, false)
  store.dispose()
  await restoring
  assert.equal(signal.aborted, true)
  assert.deepEqual(journal.list().map(entry => entry.id), [id])
})

function createStore(t, runJournal, overrides = {}) {
  const unexpectedPost = async () => assert.fail('恢复过程中重新提交了请求')
  const store = createConversations({
    streamChat: unexpectedPost,
    resumeChat: unexpectedPost,
    cancelChatRun: unexpectedPost,
    getMessages: async () => ({ messages: [] }),
    runJournal,
    ...overrides,
  })
  t.after(() => store.dispose())
  return store
}

test('审批提交后刷新，只查原请求并恢复采购结果', { timeout: 2_000 }, async t => {
  const storage = memoryStorage()
  const journal = createChatRunJournal('alice', storage)
  const calls = []
  let liveSignal
  const before = createStore(t, journal, {
    getMessages: async () => ({ messages: [], interrupt_data: approval }),
    resumeChat: (threadId, decisions, callbacks, signal, requestId) => {
      calls.push(['POST', threadId, requestId])
      liveSignal = signal
      return new Promise(resolve => signal.addEventListener('abort', resolve, { once: true }))
    },
  })
  await before.select(approval.thread_id)
  const submitting = before.resume({ decisions: [{ type: 'approve' }] })
  const [{ id, threadId, kind }] = journal.list()
  assert.equal(threadId, approval.thread_id)
  assert.equal(kind, 'resume')
  assert.deepEqual(calls, [['POST', threadId, id]])
  const storedValues = Array.from({ length: storage.length }, (_, i) => storage.getItem(storage.key(i)))
  assert.equal(storedValues.some(value => /DEC-TEST|decisions|approve/.test(value)), false)
  before.dispose()
  await submitting
  assert.equal(liveSignal.aborted, true)
  assert.equal(journal.list()[0].id, id)

  const after = createStore(t, createChatRunJournal('alice', storage), {
    resumeChat: async (...args) => { calls.push(['POST', args[0]]) },
    getChatRunStatus: async requestId => {
      calls.push(['STATUS', requestId])
      return { request_id: id, kind, status: 'success', thread_id: threadId }
    },
    getMessages: async id => {
      calls.push(['HISTORY', id])
      return { messages: [{ id: 'completed-order', role: 'assistant', content: '采购单已创建' }], interrupt_data: null }
    },
  })
  await after.restorePending()
  assert.equal(after.current.value.messages.at(-1).id, 'completed-order')
  assert.equal(after.current.value.threadId, threadId)
  assert.equal(after.current.value.interruptData, null)
  assert.equal(after.current.value.isResuming, false)
  assert.equal(after.current.value.recoveryLabel, '已恢复')
  assert.deepEqual(calls, [['POST', threadId, id], ['STATUS', id], ['HISTORY', threadId]])
  assert.deepEqual(journal.list(), [])
})

test('新会话收到会话编号前断流，原页面用同一个请求编号找回回答', { timeout: 2_000 }, async t => {
  const storage = memoryStorage()
  const journal = createChatRunJournal('alice', storage)
  const calls = []
  const question = '查询仅本对话使用的库存关键词'
  const threadId = 'new-thread'
  const store = createStore(t, journal, { streamChat, getChatRunStatus, getMessages })
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    if (url === '/api/chat/stream') {
      const body = JSON.parse(options.body)
      calls.push(['POST', body.request_id])
      assert.equal(body.message, question)
      assert.equal(body.thread_id, null)
      assert.equal(journal.list()[0].id, body.request_id)
      const storedValues = Array.from({ length: storage.length }, (_, i) => storage.getItem(storage.key(i)))
      assert.equal(storedValues.some(value => value.includes(question)), false)
      return new Response('data: {"type":"progress","message":"正在查询"}\n\n', {
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }
    if (url.startsWith('/api/chat-runs/')) {
      assert.equal(options.method ?? 'GET', 'GET')
      const requestId = url.split('/').at(-1)
      calls.push(['STATUS', requestId])
      return Response.json({ request_id: requestId, kind: 'chat', status: 'success', thread_id: threadId })
    }
    assert.equal(url, `/api/history/${threadId}/messages`)
    calls.push(['HISTORY', threadId])
    return Response.json({ messages: [{ id: 'final-reply', role: 'assistant', content: '查询已完成' }] })
  })
  await store.send(question)
  assert.equal(store.current.value.messages.at(-1).id, 'final-reply')
  assert.equal(store.current.value.threadId, threadId)
  assert.equal(store.current.value.isStreaming, false)
  const requestId = calls[0][1]
  assert.deepEqual(calls, [['POST', requestId], ['STATUS', requestId], ['HISTORY', threadId]])
  assert.deepEqual(journal.list(), [])
})

test('登录账号各自恢复自己的请求，其他账号记录不被读取或清理', { timeout: 2_000 }, async t => {
  const storage = memoryStorage()
  const alice = createChatRunJournal('alice', storage)
  const bob = createChatRunJournal('bob', storage)
  const aliceRun = {
    id: '06161ed8-ef69-4ddc-9dbb-03bb3a8e8962', kind: 'chat', threadId: approval.thread_id, projectId: null, createdAt: Date.now(),
  }
  const bobRun = {
    id: '48ec71a1-c47b-43b4-858b-1dfde80d4450', kind: 'resume', threadId: 'bob-thread', projectId: null, createdAt: Date.now(),
  }
  alice.save(aliceRun)
  bob.save(bobRun)
  alice.selectThread(aliceRun.threadId)
  bob.selectThread(bobRun.threadId)

  const checkedIds = []
  const store = createStore(t, alice, {
    getChatRunStatus: async requestId => {
      checkedIds.push(requestId)
      return { request_id: requestId, kind: 'chat', status: 'interrupted', thread_id: approval.thread_id }
    },
    getMessages: async () => ({ messages: [], interrupt_data: approval }),
  })
  await store.restorePending()
  assert.deepEqual(store.current.value.interruptData, approval)
  assert.equal(store.current.value.status, 'waiting')
  assert.equal(store.current.value.recoveryLabel, '等待确认')
  assert.deepEqual(checkedIds, [aliceRun.id])
  assert.equal(store.find(bobRun.threadId), undefined)
  assert.deepEqual(alice.list(), [])
  assert.deepEqual(bob.list().map(({ id }) => id), [bobRun.id])
  assert.equal(bob.getSelectedThread(), bobRun.threadId)
})

test('发送接口返回已有请求的状态时，加载历史且不会再次提交', { timeout: 2_000 }, async t => {
  const journal = createChatRunJournal('alice', memoryStorage())
  const threadId = 'already-accepted'
  const submitted = []
  const checked = []
  const store = createStore(t, journal, {
    streamChat: async (message, thread, callbacks, signal, project, requestId) => {
      submitted.push(requestId)
      return { run_status: { request_id: requestId, kind: 'chat', status: 'success', thread_id: threadId } }
    },
    getChatRunStatus: async requestId => {
      checked.push(requestId)
      return { request_id: requestId, kind: 'chat', status: 'success', thread_id: threadId }
    },
    getMessages: async () => ({ messages: [{ id: 'existing-reply', role: 'assistant', content: '已有回复' }] }),
  })
  await store.send('查询库存')
  assert.equal(store.current.value.messages.at(-1).id, 'existing-reply')
  assert.equal(submitted.length, 1)
  assert.ok(checked.every(requestId => requestId === submitted[0]))
  assert.equal(store.current.value.threadId, threadId)
  assert.deepEqual(journal.list(), [])
})

test('刷新后保留原先选中的会话，同时找回另一条会话的后台结果', { timeout: 2_000 }, async t => {
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = '10f51ab2-2848-460c-bf7e-adfa4ce31397'
  journal.save({ id, kind: 'chat', threadId: 'background-thread', projectId: null, createdAt: Date.now() })
  journal.selectThread('reading-thread')

  const store = createStore(t, journal, {
    getChatRunStatus: async () => ({ request_id: id, kind: 'chat', status: 'success', thread_id: 'background-thread' }),
    getMessages: async threadId => ({ messages: [{ id: threadId, role: 'assistant', content: threadId }] }),
  })
  await store.restorePending()
  assert.equal(store.current.value.threadId, 'reading-thread')
  assert.equal(store.find('background-thread').messages.at(-1).id, 'background-thread')
  assert.equal(store.find('background-thread').unread, true)
  assert.equal(journal.getSelectedThread(), 'reading-thread')
})

test('重连时请求仍在后台运行，网络恢复后继续查原编号并补齐回复', { timeout: 2_000 }, async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = '0460fcef-1e51-4c75-b6c5-bb4fd31edc90'
  const threadId = 'background-thread'
  journal.save({ id, kind: 'chat', threadId, projectId: null, createdAt: Date.now() })
  const queried = []
  const store = createStore(t, journal, {
    getChatRunStatus: async requestId => {
      queried.push(requestId)
      if (queried.length === 1) throw new TypeError('network offline')
      return { request_id: id, kind: 'chat', status: queried.length === 2 ? 'running' : 'success', thread_id: threadId }
    },
    getMessages: async () => ({ messages: [{ id: 'recovered', role: 'assistant', content: '核验已完成' }] }),
  })

  const recovering = store.restorePending()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(store.current.value.isStreaming, true)
  assert.equal(journal.list()[0].id, id)
  t.mock.timers.runAll()
  await new Promise(resolve => setImmediate(resolve))
  assert.deepEqual(queried, [id, id])
  assert.equal(store.current.value.isStreaming, true)
  t.mock.timers.runAll()
  await recovering

  assert.deepEqual(queried, [id, id, id])
  assert.equal(store.current.value.isStreaming, false)
  assert.equal(store.current.value.messages.at(-1).id, 'recovered')
  assert.deepEqual(journal.list(), [])
})

test('旧请求曾中断，历史已无待审批时不会标成待确认', async t => {
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = 'caf7f9c4-9080-4021-8d01-630139c9676d'
  journal.save({ id, kind: 'chat', threadId: approval.thread_id, projectId: null, createdAt: Date.now() })
  const store = createStore(t, journal, {
    getChatRunStatus: async () => ({ request_id: id, kind: 'chat', thread_id: approval.thread_id, status: 'interrupted' }),
    getMessages: async () => ({ messages: [], interrupt_data: null }),
  })
  await store.restorePending()
  assert.equal(store.current.value.interruptData, null)
  assert.equal(store.current.value.status, 'complete')
})

test('重启后结果待核对，刷新保留原编号，核对后只解除当前会话限制', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const storage = memoryStorage()
  const journal = createChatRunJournal('alice', storage)
  const id = 'd06a5b5b-7113-4b67-a3ad-fbd7ae23b1ac'
  const otherId = '68a0bcfc-4d66-4d37-b704-61c23ad007af'
  const otherThread = 'other-approval-thread'
  const now = Date.now()
  journal.save({ id, kind: 'resume', threadId: approval.thread_id, projectId: null, createdAt: now })
  journal.save({ id: otherId, kind: 'resume', threadId: otherThread, projectId: null, createdAt: now - 1 })
  journal.selectThread(approval.thread_id)

  const queries = []
  const submitted = []
  let currentApproval = approval
  let historyUnavailable = false
  const api = {
    async getChatRunStatus(requestId) {
      queries.push(requestId)
      return { request_id: requestId, kind: 'resume', thread_id: requestId === id ? approval.thread_id : otherThread, status: 'needs_review' }
    },
    async getMessages() {
      if (historyUnavailable) throw Object.assign(new Error('请求失败'), { status: 503 })
      return { messages: [], interrupt_data: currentApproval }
    },
    async streamChat(message, threadId, callbacks, signal, projectId, requestId) {
      submitted.push({ kind: 'chat', requestId, threadId })
      callbacks.onDone({ thread_id: threadId })
    },
    async resumeChat(threadId, data, callbacks, signal, requestId) {
      submitted.push({ kind: 'resume', requestId, threadId })
    },
  }
  const store = createStore(t, journal, api)
  await store.restorePending()
  assert.equal(store.current.value.status, 'needs_review')
  assert.equal(store.current.value.isResuming, false)
  assert.equal(store.current.value.interruptData, null)
  assert.equal(store.current.value.reviewRequestId, id)
  assert.equal(store.current.value.recoveryLabel, '结果待核对')
  assert.ok(store.current.value.recoveryNotice)
  await store.select(otherThread)
  await store.select(approval.thread_id)
  await store.restorePending()
  t.mock.timers.runAll()
  assert.deepEqual(queries, [id, otherId])
  await store.resume({ decisions: [{ type: 'approve' }] })
  await store.send('继续采购')
  assert.deepEqual(submitted, [])
  store.dispose()

  const afterRefresh = createStore(t, createChatRunJournal('alice', storage), api)
  await afterRefresh.restorePending()
  assert.equal(afterRefresh.current.value.threadId, approval.thread_id)
  assert.equal(afterRefresh.current.value.status, 'needs_review')
  assert.equal(afterRefresh.current.value.reviewRequestId, id)
  historyUnavailable = true
  await afterRefresh.acknowledgeReview()
  assert.equal(afterRefresh.current.value.reviewRequestId, id)
  assert.deepEqual(submitted, [])
  historyUnavailable = false
  currentApproval = null
  await afterRefresh.acknowledgeReview()
  assert.equal(afterRefresh.current.value.reviewRequestId, null)
  assert.equal(afterRefresh.current.value.interruptData, null)
  assert.equal(afterRefresh.find(otherThread).status, 'needs_review')
  assert.deepEqual(journal.list().map(entry => entry.id), [otherId])
  await afterRefresh.resume({ decisions: [{ type: 'approve' }] })
  assert.deepEqual(submitted, [])

  await afterRefresh.send('查一下最新库存')
  assert.equal(submitted.length, 1)
  assert.equal(submitted[0].kind, 'chat')
  assert.equal(submitted[0].threadId, approval.thread_id)
  assert.notEqual(submitted[0].requestId, id)
})

test('会话历史已不可用时保留待核对请求', async t => {
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = '69b85f0f-917f-438a-9870-099144c6c669'
  const threadId = approval.thread_id
  journal.save({ id, kind: 'resume', threadId, projectId: null, createdAt: Date.now() })
  let queries = 0
  const store = createStore(t, journal, {
    async getChatRunStatus(requestId) {
      assert.equal(requestId, id)
      queries += 1
      return { request_id: id, kind: 'resume', thread_id: threadId, status: 'needs_review' }
    },
    async getMessages() { throw Object.assign(new Error('会话不存在'), { status: 404 }) },
  })
  await store.restorePending()
  assert.equal(store.current.value.status, 'needs_review')
  assert.equal(store.current.value.reviewRequestId, id)
  assert.equal(store.current.value.isResuming, false)
  assert.equal(journal.list()[0].id, id)
  await store.restorePending()
  assert.equal(queries, 1)
})

test('服务反复查询失败时保留原编号，重试查询后恢复结果', { timeout: 2_000 }, async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const journal = createChatRunJournal('alice', memoryStorage())
  const id = 'cddc8624-5f7a-4e41-8e02-9b4174a72234'
  journal.save({ id, kind: 'resume', threadId: approval.thread_id, projectId: null, createdAt: Date.now() })
  let reachable = false
  const store = createStore(t, journal, {
    getChatRunStatus: async requestId => {
      assert.equal(requestId, id)
      if (!reachable) throw Object.assign(new Error('service unavailable'), { status: 503 })
      return { request_id: id, kind: 'resume', thread_id: approval.thread_id, status: 'success' }
    },
    getMessages: async () => ({ messages: [{ id: 'completed', role: 'assistant', content: '已完成' }] }),
  })
  const recovery = store.restorePending()
  for (let index = 0; index < 4; index++) {
    await new Promise(resolve => setImmediate(resolve))
    t.mock.timers.runAll()
  }
  await recovery
  assert.equal(store.current.value.isResuming, false)
  assert.equal(store.current.value.pausedRun.id, id)
  assert.equal(journal.list()[0].id, id)
  reachable = true
  await store.retryRecovery()
  assert.equal(store.current.value.messages[0].id, 'completed')
  assert.deepEqual(journal.list(), [])
})
