const JOURNAL_PREFIX = 'prism.chat-runs.v1:'
const UUID = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i

/** Keep only recovery pointers. Each request has its own key so tabs can write independently. */
export function createChatRunJournal(account, storage) {
  const prefix = `${JOURNAL_PREFIX}${encodeURIComponent(account)}:`
  const selectionKey = `${prefix}selected`

  function list() {
    const entries = []
    try {
      for (let index = 0; index < storage.length; index++) {
        const key = storage.key(index)
        if (!key?.startsWith(prefix)) continue
        const id = key.slice(prefix.length)
        if (!UUID.test(id)) continue
        try {
          const entry = JSON.parse(storage.getItem(key))
          if (entry?.id === id && ['chat', 'resume'].includes(entry.kind) && Number.isFinite(entry.createdAt)) {
            entries.push(entry)
          }
        } catch { /* An unreadable entry does not affect other conversations. */ }
      }
    } catch { /* Storage can be unavailable in restricted browser sessions. */ }
    return entries.sort((left, right) => right.createdAt - left.createdAt)
  }

  return {
    list,
    save({ id, kind, threadId, projectId, createdAt }) {
      try { storage.setItem(`${prefix}${id}`, JSON.stringify({ id, kind, threadId, projectId, createdAt })) } catch {}
    },
    remove(id) {
      try { storage.removeItem(`${prefix}${id}`) } catch {}
    },
    getSelectedThread() {
      try { return storage.getItem(selectionKey) } catch { return null }
    },
    selectThread(threadId) {
      try {
        if (threadId) storage.setItem(selectionKey, threadId)
        else storage.removeItem(selectionKey)
      } catch {}
    },
  }
}
