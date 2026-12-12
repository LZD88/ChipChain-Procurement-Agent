<template>
  <main class="preferences-page">
    <header class="page-header">
      <div class="header-location">
        <a class="back-link" href="#">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 5-7 7 7 7M5 12h14" /></svg>
          返回采购助手
        </a>
        <nav class="breadcrumb" aria-label="当前位置">
          <span>采购助手</span><span aria-hidden="true">/</span><strong aria-current="page">我的偏好</strong>
        </nav>
      </div>
      <button class="refresh-button" type="button" :disabled="busy" @click="load">刷新设置</button>
    </header>

    <section class="hero">
      <div>
        <p class="eyebrow">账号设置</p>
        <h1>让回答默认符合你的习惯</h1>
        <p>这里保存的是长期偏好。每次对话里的明确要求仍然优先，也不会改变业务规则和证据。</p>
      </div>
    </section>

    <p v-if="error" class="notice error" role="alert">{{ error }}</p>
    <p v-if="notice" class="notice success" role="status">{{ notice }}</p>
    <p v-if="loading" class="loading" role="status">正在读取偏好…</p>

    <section v-else class="settings-card" aria-labelledby="preference-heading">
      <div class="card-heading">
        <div>
          <span class="account-mark" aria-hidden="true">{{ user.username.slice(0, 1).toUpperCase() }}</span>
          <div><h2 id="preference-heading">默认展示方式</h2><p>账号：{{ user.username }}</p></div>
        </div>
        <span class="save-state">{{ dirty ? '有未保存的改动' : '已与账号同步' }}</span>
      </div>

      <div class="field-grid">
        <label>
          <span>回答形式</span>
          <select v-model="draft.preferred_output">
            <option value="">跟随系统默认（表格）</option>
            <option v-for="option in outputOptions" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
          <small>问题没有特别说明时，优先使用这个形式。</small>
        </label>

        <label>
          <span>默认图表</span>
          <select v-model="draft.preferred_chart_type" :disabled="draft.preferred_output !== 'chart'">
            <option value="">跟随系统推荐</option>
            <option v-for="option in chartOptions" :key="option" :value="option">{{ chartLabel(option) }}</option>
          </select>
          <small>选择图表回答后，系统优先尝试这里的图表类型。</small>
        </label>

        <label>
          <span>金额币种</span>
          <select v-model="draft.preferred_currency">
            <option value="">跟随系统默认（CNY）</option>
            <option v-for="currency in data.options.currencies" :key="currency" :value="currency">{{ currencyLabel(currency) }}</option>
          </select>
          <small>原始币种与换算证据仍会完整保留。</small>
        </label>

        <label>
          <span>回答语言</span>
          <select v-model="draft.preferred_language">
            <option value="">跟随系统默认（简体中文）</option>
            <option v-for="language in data.options.languages" :key="language" :value="language">{{ languageLabel(language) }}</option>
          </select>
          <small>只影响表达语言，不影响数据口径。</small>
        </label>
      </div>

      <div class="actions">
        <button type="button" class="secondary" :disabled="busy || !dirty" @click="restoreDraft">撤销修改</button>
        <button type="button" class="primary" :disabled="busy || !dirty" @click="save">{{ busy ? '正在保存…' : '保存偏好' }}</button>
        <button type="button" class="text-button" :disabled="busy || !hasSaved" @click="resetAll">全部恢复默认</button>
      </div>
    </section>

    <aside class="explain-card">
      <strong>偏好会保存在账号里</strong>
      <p>换浏览器或重新登录后仍然生效。若某次问题指定“用表格”或“用英文”，该次要求优先；需要重置单项时，选择“跟随系统推荐”后保存即可。</p>
    </aside>
  </main>
</template>

<script setup>
import { computed, onMounted, reactive, ref } from 'vue'
import { getPreferences, resetPreferences, updatePreferences } from '../api/preferences.js'

defineProps({ user: { type: Object, required: true } })

const outputOptions = [
  { value: 'table', label: '表格优先' },
  { value: 'chart', label: '图表优先' },
  { value: 'text', label: '连续文字' },
  { value: 'bullets', label: '要点列表' },
]
const data = reactive({ preferences: {}, effective: {}, defaults: {}, options: { chartTypes: [], currencies: [], languages: [] } })
const draft = reactive({})
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const notice = ref('')

const hasSaved = computed(() => Object.keys(data.preferences).length > 0)
const dirty = computed(() => Object.keys(data.defaults).some(key => draft[key] !== effectiveValue(data.effective[key])))
const chartOptions = computed(() => data.options.chartTypes)

function effectiveValue(value) {
  return value == null ? '' : String(value)
}

function applyPayload(payload) {
  Object.assign(data, payload)
  restoreDraft()
}

function restoreDraft() {
  for (const key of ['preferred_output', 'preferred_chart_type', 'preferred_currency', 'preferred_language']) {
    draft[key] = effectiveValue(data.effective[key])
  }
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    applyPayload(await getPreferences())
  } catch (cause) {
    error.value = cause.message
  } finally {
    loading.value = false
  }
}

async function save() {
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    const changes = {}
    for (const key of Object.keys(data.defaults)) {
      if (draft[key] !== effectiveValue(data.effective[key])) changes[key] = draft[key] || null
    }
    applyPayload(await updatePreferences(changes))
    notice.value = '偏好已保存，下一轮对话开始生效。'
  } catch (cause) {
    error.value = cause.message
  } finally {
    busy.value = false
  }
}

async function resetAll() {
  if (!window.confirm('确定恢复所有默认偏好吗？')) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    applyPayload(await resetPreferences())
    notice.value = '已恢复默认偏好。'
  } catch (cause) {
    error.value = cause.message
  } finally {
    busy.value = false
  }
}

function chartLabel(value) {
  return ({ bar: '柱状图', line: '折线图', pie: '饼图', area: '面积图', scatter: '散点图' })[value] || value
}
function currencyLabel(value) {
  return ({ CNY: '人民币（CNY）', USD: '美元（USD）', EUR: '欧元（EUR）', JPY: '日元（JPY）' })[value] || value
}
function languageLabel(value) {
  return ({ 'zh-CN': '简体中文', 'en-US': '英语', 'ja-JP': '日语' })[value] || value
}

onMounted(load)
</script>

<style scoped>
.preferences-page { min-height: 100dvh; padding: 24px clamp(18px, 4vw, 64px) 48px; background: #f3f6f8; color: #243b48; font: 15px/1.65 "Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", sans-serif; }
.preferences-page > * { max-width: 1120px; margin-inline: auto; }
.page-header { display: flex; align-items: center; justify-content: space-between; gap: 20px; padding-bottom: 20px; border-bottom: 1px solid #dce5e9; }
.header-location { display: flex; align-items: center; gap: 24px; min-width: 0; }
.back-link { display: inline-flex; align-items: center; gap: 10px; min-height: 44px; padding: 10px 16px; border: 1px solid #aecfc4; border-radius: 10px; background: #fff; color: #126b57; font-weight: 600; text-decoration: none; white-space: nowrap; }
.back-link:hover { background: #e8f4ef; border-color: #16866d; }
.back-link svg { width: 20px; height: 20px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
.breadcrumb { display: flex; align-items: center; gap: 12px; color: #536873; font-size: 14px; }
.breadcrumb strong { color: #243b48; font-weight: 600; }
.refresh-button { min-height: 44px; padding: 10px 16px; border: 1px solid #bdcdd4; border-radius: 9px; background: #fff; color: #304b58; cursor: pointer; font: inherit; font-weight: 600; }
.refresh-button:disabled { cursor: wait; opacity: .55; }
.hero { padding: 34px 0 26px; }
.hero h1 { margin: 7px 0 10px; font-size: clamp(27px, 3vw, 36px); font-weight: 600; line-height: 1.35; }
.hero p { max-width: 760px; margin: 0; color: #536873; line-height: 1.8; }
.eyebrow { color: #11765f !important; font-size: 14px; font-weight: 600; }
.notice { margin: 0 0 18px; padding: 15px 18px; border: 1px solid #c4dfd2; border-radius: 12px; background: #e7f3ed; }
.notice.error { border-color: #efd3ba; background: #fff0e6; color: #8e3e29; }
.loading { padding: 20px 0; color: #536873; }
.settings-card { padding: clamp(22px, 3vw, 34px); border: 1px solid #dce5e9; border-radius: 16px; background: #fff; box-shadow: 0 10px 30px rgba(31, 55, 66, .05); }
.card-heading { display: flex; align-items: center; justify-content: space-between; gap: 18px; padding-bottom: 22px; border-bottom: 1px solid #e3eaed; }
.card-heading > div { display: flex; align-items: center; gap: 13px; }
.account-mark { display: grid; width: 44px; height: 44px; place-items: center; border-radius: 12px; background: #e4f1eb; color: #11694f; font-size: 17px; font-weight: 700; }
.card-heading h2 { margin: 0; font-size: 20px; font-weight: 600; }
.card-heading p { margin: 2px 0 0; color: #647984; font-size: 13px; }
.save-state { padding: 5px 10px; border-radius: 999px; background: #edf4f1; color: #45665b; font-size: 12px; white-space: nowrap; }
.field-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 24px 26px; padding: 26px 0; }
.field-grid label { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.field-grid label > span { color: #304b58; font-weight: 600; }
.field-grid select { width: 100%; min-height: 46px; padding: 10px 38px 10px 12px; border: 1px solid #c6d3d9; border-radius: 9px; outline: none; background: #fff; color: #243b48; font: inherit; }
.field-grid select:focus { border-color: #16866d; box-shadow: 0 0 0 3px #16866d1f; }
.field-grid select:disabled { background: #f3f5f6; color: #82919a; }
.field-grid small { color: #647984; font-size: 13px; line-height: 1.6; }
.actions { display: flex; align-items: center; gap: 10px; padding-top: 22px; border-top: 1px solid #e3eaed; }
.actions button { min-height: 44px; padding: 10px 17px; border-radius: 9px; cursor: pointer; font: inherit; font-weight: 600; }
.actions button:disabled { cursor: not-allowed; opacity: .5; }
.primary { border: 1px solid #16866d; background: #16866d; color: #fff; }
.secondary { border: 1px solid #bdcdd4; background: #fff; color: #304b58; }
.text-button { margin-left: auto; border: 1px solid transparent; background: transparent; color: #8b4b38; }
.explain-card { margin-top: 20px; padding: 20px 22px; border: 1px solid #dce5e9; border-radius: 14px; background: #edf4f7; color: #405963; }
.explain-card strong { color: #243b48; }
.explain-card p { margin: 7px 0 0; line-height: 1.8; }
@media (max-width: 720px) { .header-location { gap: 12px; } .breadcrumb { display: none; } .field-grid { grid-template-columns: 1fr; } .card-heading { align-items: flex-start; flex-direction: column; } .actions { flex-wrap: wrap; } .text-button { width: 100%; margin-left: 0; } }
</style>
