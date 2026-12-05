import { computed, markRaw, reactive, ref } from 'vue'
import { createToolCallbacks, settleToolCalls } from './toolCalls.js'

function newRequestId() {
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}

const ACTIVE_RUNS = new Set(['claimed', 'running'])
const RECOVERY_OUTCOMES = {
  success: ['complete', '已恢复', '回复已回到原会话。'],
  interrupted: ['complete', '已恢复', '本轮曾等待确认，当前没有可处理的确认事项。'],
  partial: ['complete', '已恢复部分结果', '可以查看已保存的会话记录。'],
  cancelled: ['stopped', '已停止生成', '可以查看已保存的内容。'],
  failure: ['error', '处理失败', '可以查看已保存的会话记录。'],
  needs_review: ['needs_review', '结果待核对', '请先查看会话记录，确认本轮是否已完成。'],
  missing: ['error', '未找到处理记录', '请核对会话后再提交。'],
  missing_session: ['error', '原会话已不可用', '无法读取这次任务的会话记录。'],
}

function waitForStatus(delay, signal) {
  return new Promise(resolve => {
    if (signal.aborted) { resolve(); return }
    const timer = setTimeout(done, delay)
    signal.addEventListener('abort', done, { once: true })
    globalThis.addEventListener?.('online', done, { once: true })
    function done() {
      clearTimeout(timer)
      signal.removeEventListener('abort', done)
      globalThis.removeEventListener?.('online', done)
      resolve()
    }
  })
}

async function readChatState(read, signal) {
  const attempt = new AbortController()
  const abort = () => attempt.abort(signal.reason)
  if (signal?.aborted) abort()
  else signal?.addEventListener('abort', abort, { once: true })
  const timer = setTimeout(() => attempt.abort(), 10_000)
  try { return await read(attempt.signal) }
  finally {
    clearTimeout(timer)
    signal?.removeEventListener('abort', abort)
  }
}

/** 页面选择与请求生命周期分开；回调始终写入发起请求的会话。 */
export function createConversations({
  streamChat, resumeChat, cancelChatRun, getMessages, getChatRunStatus, runJournal, onSessionsChanged = () => {},
}) {
  const conversations = reactive(new Map())
  const currentKey = ref(null)
  let disposed = false
  let serial = 0
  const id = prefix => `${prefix}-${Date.now()}-${++serial}`

  function create(threadId = null, projectId = null) {
    const key = id('conversation')
    conversations.set(key, {
      key, threadId, projectId, messages: [], draft: '', interruptData: null, promptVersion: null,
      isStreaming: false, isResuming: false, processingStatus: '', status: 'idle',
      unread: false, loaded: !threadId, loading: false, revision: 0, run: null,
      updatedAt: new Date().toISOString(),
      requestId: null, requestSummary: null, recoveryLabel: '', recoveryNotice: '', pausedRun: null, reviewRequestId: null,
    })
    return conversations.get(key)
  }
  const current = computed(() => conversations.get(currentKey.value))
  const find = threadId => [...conversations.values()].find(state => state.threadId === threadId)

  function newChat(projectId = null) {
    const previous = current.value
    if (previous && !previous.threadId && !previous.run && !previous.messages.length && !previous.draft && !previous.recoveryNotice) {
      conversations.delete(previous.key)
    }
    const state = create(null, projectId)
    activate(state)
    return state
  }

  function activate(state) {
    currentKey.value = state.key
    state.unread = false
    runJournal?.selectThread(state.threadId)
  }

  function applyHistory(state, history) {
    state.messages = history.messages || []
    state.interruptData = state.reviewRequestId ? null : history.interrupt_data || null
    state.promptVersion = history.prompt_version || null
    state.loaded = true
  }

  async function select(threadId) {
    const state = find(threadId) || conversations.get(threadId) || create(threadId)
    activate(state)
    if (state.loaded || state.loading || state.run) return
    state.loading = true
    const revision = state.revision
    try {
      const response = await getMessages(threadId)
      // 历史请求可能晚于新一轮回复返回，不能覆盖已经更新的消息。
      if (!disposed && conversations.has(state.key) && state.revision === revision && !state.run) {
        applyHistory(state, response)
        if (state.interruptData) state.status = 'waiting'
      }
    } catch (error) {
      if (state.revision === revision && !disposed) state.processingStatus = error.message || '加载会话失败，请重试'
    } finally {
      state.loading = false
    }
  }

  function bindThread(state, threadId) {
    if (!threadId || state.threadId === threadId) return
    const existing = find(threadId)
    if (existing && existing !== state && !existing.run) {
      state.draft ||= existing.draft
      if (existing.messages.length) state.loaded = false
      conversations.delete(existing.key)
      if (currentKey.value === existing.key) activate(state)
    }
    state.threadId = threadId
    if (currentKey.value === state.key) runJournal?.selectThread(threadId)
    onSessionsChanged()
  }

  function isActive(state, run) {
    return !disposed && state.run === run && conversations.has(state.key)
  }

  function beginRun(state, entry) {
    const resuming = entry.kind === 'resume'
    state.run = markRaw({
      ...entry, controller: new AbortController(), ready: false, stopRequested: false, stopFailed: false,
      recovering: false, stopSent: false,
    })
    state.isStreaming = !resuming
    state.isResuming = resuming
    state.status = 'running'
    state.recoveryLabel = ''
    state.recoveryNotice = ''
    state.pausedRun = null
    return state.run
  }

  function releaseRun(state) {
    state.isStreaming = false
    state.isResuming = false
    state.run = null
  }

  function persistThread(run, state) {
    if (!state.threadId || run.threadId === state.threadId) return
    run.threadId = state.threadId
    runJournal?.save(run)
  }

  function notifyResult(state) {
    state.updatedAt = new Date().toISOString()
    state.unread = currentKey.value !== state.key
    onSessionsChanged()
  }

  function pauseRecovery(state, run, notice = '暂时无法查询结果，可以用原编号重试。') {
    state.recoveryLabel = '查询已暂停'
    state.recoveryNotice = notice
    state.processingStatus = ''
    state.status = 'error'
    state.interruptData = null
    state.pausedRun = run
    releaseRun(state)
    notifyResult(state)
  }

  async function recoverRun(state, run, status = null) {
    if (!isActive(state, run) || run.recovering) return
    run.recovering = true
    state.processingStatus = '正在找回本次处理进度…'
    const signal = run.controller.signal
    let delay = 1000
    let missing = 0
    let failures = 0
    let readInitialHistory = state.loaded && state.messages.length > 0
    while (isActive(state, run)) {
      try {
        status ??= await readChatState(querySignal => getChatRunStatus(run.id, querySignal), signal)
        if (!isActive(state, run)) return
        missing = 0
        bindThread(state, status.thread_id)
        persistThread(run, state)
        run.ready = status.status === 'running'
        if (run.ready && run.stopRequested && !run.stopSent) void requestStop(state, run)
        if (Object.hasOwn(RECOVERY_OUTCOMES, status.status)) {
          if (!status.thread_id && run.threadId) {
            state.interruptData = null
            finishRecovery(state, run, status.status === 'needs_review' ? status.status : 'missing_session')
            return
          }
          if (status.thread_id) {
            try {
              const history = await readChatState(querySignal => getMessages(status.thread_id, querySignal), signal)
              if (!isActive(state, run)) return
              applyHistory(state, history)
            } catch (error) {
              if (!isActive(state, run)) return
              if (error.status !== 404) throw error
              if (status.status === 'needs_review') {
                state.loaded = false
                finishRecovery(state, run, status.status)
                return
              }
              state.interruptData = null
              finishRecovery(state, run, 'missing_session')
              return
            }
          }
          finishRecovery(state, run, status.status)
          return
        }
        if (!ACTIVE_RUNS.has(status.status)) {
          pauseRecovery(state, run, '服务返回了暂时无法识别的状态，可以用原编号重试查询。')
          return
        }
        if (status.thread_id && !readInitialHistory) {
          readInitialHistory = true
          try {
            const history = await readChatState(querySignal => getMessages(status.thread_id, querySignal), signal)
            if (isActive(state, run)) {
              state.messages = history.messages || []
              state.promptVersion = history.prompt_version || null
            }
          } catch { /* Keep polling. The final history read determines the recovered state. */ }
          if (!isActive(state, run)) return
        }
        status = null
        failures = 0
        delay = 2000
        if (!run.stopRequested && !run.stopFailed) state.processingStatus = '任务仍在处理，完成后会自动显示结果…'
      } catch (error) {
        if (!isActive(state, run)) return
        if (error.status === 401) { releaseRun(state); return }
        if (error.status === 404 && ++missing >= 5) {
          if (state.threadId) {
            try {
              const history = await readChatState(querySignal => getMessages(state.threadId, querySignal), signal)
              if (!isActive(state, run)) return
              applyHistory(state, history)
            } catch {
              if (!isActive(state, run)) return
              state.interruptData = null
            }
          }
          finishRecovery(state, run, 'missing')
          return
        }
        if (error.status !== 404 && globalThis.navigator?.onLine !== false && ++failures >= 5) {
          if (status?.status === 'needs_review') {
            state.loaded = false
            finishRecovery(state, run, status.status)
          } else pauseRecovery(state, run)
          return
        }
        state.processingStatus = '暂时连不上服务，正在重试查询…'
        delay = Math.min(delay * 2, 8000)
      }
      await waitForStatus(delay, signal)
    }
  }

  function finishRecovery(state, run, outcome) {
    if (!isActive(state, run)) return
    const [nextStatus, label, notice] = RECOVERY_OUTCOMES[outcome]
    if (outcome === 'needs_review') {
      state.reviewRequestId = run.id
      state.interruptData = null
    }
    if (['missing', 'failure', 'cancelled'].includes(outcome) && state.threadId && !state.interruptData) state.loaded = false
    state.status = state.interruptData ? 'waiting' : nextStatus
    state.recoveryLabel = state.interruptData ? '等待确认' : label
    state.recoveryNotice = state.interruptData ? '已恢复待确认事项，可以在下方继续处理。' : notice
    if (outcome === 'needs_review' && run.kind === 'resume') {
      state.recoveryNotice = '请先在 ERP 核对这次审批是否已生成采购单，再继续会话。'
    }
    state.processingStatus = ''
    settleToolCalls(state.messages, state.interruptData ? 'waiting' : 'ended')
    if (outcome !== 'needs_review') runJournal?.remove(run.id)
    releaseRun(state)
    notifyResult(state)
  }

  function restorePending() {
    if (disposed || !runJournal || !getChatRunStatus) return Promise.resolve()
    const selected = runJournal.getSelectedThread()
    const pending = runJournal.list()
    const started = []
    let selectedRun = null
    for (const entry of pending) {
      if ([...conversations.values()].some(state => (
        state.run?.id === entry.id || state.pausedRun?.id === entry.id || state.reviewRequestId === entry.id
      ))) continue
      const state = (entry.threadId && find(entry.threadId)) || create(entry.threadId, entry.projectId)
      if (state.run || state.pausedRun || state.reviewRequestId) continue
      if (!selectedRun) selectedRun = state
      started.push(recoverRun(state, beginRun(state, entry)))
    }
    const selectedState = selected && find(selected)
    const currentState = current.value
    if (currentState && !currentState.run && !currentState.messages.length && !currentState.draft && !currentState.threadId) {
      if (selectedState) activate(selectedState)
      else if (selected) started.push(select(selected))
      else if (selectedRun) activate(selectedRun)
    }
    return Promise.allSettled(started)
  }

  function retryRecovery() {
    const state = current.value
    if (state?.pausedRun && !state.run) {
      const entry = state.pausedRun
      return recoverRun(state, beginRun(state, entry))
    }
  }

  async function acknowledgeReview() {
    const state = current.value
    const requestId = state?.reviewRequestId
    if (!requestId || state.loading) return
    let history = null
    if (state.threadId) {
      state.loading = true
      try {
        history = await readChatState(signal => getMessages(state.threadId, signal))
      } catch (error) {
        if (error.status !== 404) {
          state.recoveryNotice = '暂时无法查看最新会话记录，请稍后再试。'
          return
        }
      } finally {
        state.loading = false
      }
    }
    if (disposed || !conversations.has(state.key) || state.reviewRequestId !== requestId) return
    runJournal?.remove(requestId)
    state.reviewRequestId = null
    state.recoveryLabel = ''
    state.recoveryNotice = ''
    // The history API only returns current unresolved approvals. A consumed approval stays hidden.
    if (history) applyHistory(state, history)
    state.status = state.interruptData ? 'waiting' : 'idle'
  }

  function disconnect(state) {
    if (!state?.run) return
    const run = state.run
    state.run = null // 先失效回调，停止后的迟到事件不能修改下一轮。
    state.isStreaming = false
    state.isResuming = false
    state.status = 'stopped'
    state.processingStatus = ''
    settleToolCalls(state.messages, 'stopped')
    run.controller.abort()
  }

  async function requestStop(state, run) {
    run.stopSent = true
    try {
      await cancelChatRun(run.id)
    } catch {
      if (state.run === run) {
        run.stopRequested = false
        run.stopSent = false
        run.stopFailed = true
        state.processingStatus = '暂时无法确认是否已停止，可再点一次停止'
      }
    }
  }

  function stop(state = current.value) {
    const run = state?.run
    if (!run || state.isResuming || run.stopRequested) return
    run.stopRequested = true
    run.stopFailed = false
    state.processingStatus = '正在停止生成…'
    // 首个会话事件到达后，服务端才能按请求编号停止生成。
    if (run.ready) void requestStop(state, run)
  }

  async function execute(state, payload, resuming) {
    if (disposed || state.run || state.loading || state.reviewRequestId) return
    if (state.pausedRun) {
      state.recoveryNotice = '请先重试查询上一轮的处理结果。'
      return
    }
    if (!resuming && state.interruptData) return
    if (resuming && (!state.threadId || !state.interruptData)) return
    state.revision++
    state.loaded = true
    state.unread = false
    const run = beginRun(state, {
      id: newRequestId(), kind: resuming ? 'resume' : 'chat',
      threadId: state.threadId, projectId: state.projectId, createdAt: Date.now(),
    })
    runJournal?.save(run)
    state.processingStatus = resuming ? '正在核对确认信息…' : '正在安全检查…'
    state.requestId = null
    state.requestSummary = null
    state.updatedAt = new Date().toISOString()
    if (!resuming) {
      state.messages.push({ id: id('user'), role: 'user', content: payload })
      state.interruptData = null
    }
    let refreshInterrupt = false
    let recover = false
    const active = () => isActive(state, run)
    const notify = () => { if (currentKey.value !== state.key) state.unread = true }
    const callbacks = {
      onRequestId: value => { state.requestId = value },
      onUsage: data => { state.requestSummary = data.usage },
      onPromptVersion: data => { state.promptVersion = data },
      onSession(data) {
        bindThread(state, data.thread_id)
        persistThread(run, state)
        run.ready = true
        if (run.stopRequested) void requestStop(state, run)
      },
      onProgress: data => {
        if (!run.stopRequested && !run.stopFailed) state.processingStatus = data.message || '正在处理采购任务…'
      },
      onToken(content, source = 'main') {
        if (!run.stopRequested && !run.stopFailed) state.processingStatus = '正在生成采购建议…'
        const last = state.messages.at(-1)
        if (last?.role === 'assistant' && last.source === source && last.requestId === state.requestId) last.content += content
        else state.messages.push({ id: id('assistant'), role: 'assistant', content, source, requestId: state.requestId })
      },
      ...createToolCallbacks(() => state.messages),
      onInterrupt(data) {
        bindThread(state, data.thread_id)
        settleToolCalls(state.messages, 'waiting')
        state.messages = state.messages.filter(message => message.role !== 'assistant' || message.content)
        state.interruptData = data
        state.status = 'waiting'
        runJournal?.remove(run.id)
        notify()
      },
      onDone(data) {
        bindThread(state, data.thread_id)
        state.processingStatus = ''
        settleToolCalls(state.messages, data.aborted ? 'stopped' : data.interrupted ? 'waiting' : 'ended')
        state.messages = state.messages.filter(message => message.role !== 'assistant' || message.content)
        if (!data.interrupted) state.interruptData = null
        state.status = data.aborted ? 'stopped' : data.interrupted ? 'waiting' : 'complete'
        runJournal?.remove(run.id)
        state.updatedAt = new Date().toISOString()
        if (!data.aborted) notify()
        onSessionsChanged()
      },
      onError(error) {
        if (error.recoverable && getChatRunStatus) {
          recover = true
          state.processingStatus = '连接中断，正在查找本次请求…'
          return
        }
        runJournal?.remove(run.id)
        const inputRejected = resuming && error.code?.startsWith('input_')
        refreshInterrupt = resuming && !inputRejected
        settleToolCalls(state.messages, inputRejected ? 'waiting' : 'ended')
        if (!inputRejected && !refreshInterrupt) state.interruptData = null
        state.status = inputRejected ? 'waiting' : 'error'
        state.processingStatus = ''
        state.messages.push({ id: id('assistant'), role: 'assistant', source: 'main', content: `发生了错误：${error.message}` })
        notify()
      },
    }
    const guarded = Object.fromEntries(Object.entries(callbacks).map(([name, callback]) => [
      name, (...args) => { if (active()) callback(...args) },
    ]))
    let result
    try {
      result = resuming ? await resumeChat(state.threadId, payload, guarded, run.controller.signal, run.id)
        : await streamChat(payload, state.threadId, guarded, run.controller.signal, state.projectId, run.id)
      recover ||= Boolean(result?.run_status && getChatRunStatus)
    } catch (error) {
      recover ||= Boolean(error.recoverable && getChatRunStatus)
    }
    finally {
      if (active() && refreshInterrupt) {
        state.loaded = false
        try {
          const history = await readChatState(querySignal => getMessages(state.threadId, querySignal), run.controller.signal)
          if (active()) {
            state.interruptData = history.interrupt_data || null
            if (state.interruptData) state.status = 'waiting'
            state.loaded = true
          }
        } catch {
          if (active()) {
            state.interruptData = null
            state.messages.push({
              id: id('assistant'), role: 'assistant', source: 'system',
              content: '暂时无法核对确认结果，请重新打开此会话查看最新状态。',
            })
          }
        }
      }
      if (active() && !recover) releaseRun(state)
    }
    if (active() && recover) await recoverRun(state, run, result?.run_status)
  }

  function remove(threadId) {
    const state = find(threadId)
    if (!state) return
    const requestId = (state.run || state.pausedRun)?.id || state.reviewRequestId
    if (requestId) runJournal?.remove(requestId)
    disconnect(state)
    conversations.delete(state.key)
    if (currentKey.value === state.key) newChat()
  }

  function dispose() {
    disposed = true
    for (const state of conversations.values()) disconnect(state)
  }

  currentKey.value = create().key
  return { conversations, current, find, newChat, select, stop, remove, dispose,
    restorePending, retryRecovery, acknowledgeReview,
    send: message => execute(current.value, message, false),
    resume: data => execute(current.value, data, true) }
}
