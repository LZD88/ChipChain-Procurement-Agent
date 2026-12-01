<template>
  <div class="feedback-backdrop" @click.self="$emit('close')">
    <section class="feedback-panel" role="dialog" aria-modal="true" aria-labelledby="feedback-title" @keydown.esc="$emit('close')">
      <header><div><small>本次处理</small><h2 id="feedback-title">回答反馈与业务证据</h2></div><button ref="closeButton" type="button" @click="$emit('close')">关闭</button></header>
      <p class="muted">编号 {{ context.requestId }}</p>
      <p v-if="loading">正在读取关联记录…</p>
      <div v-if="evidence" class="evidence-chain">
        <p>请求结果：{{ outcomeName[evidence.outcome] || '诊断已过保留期' }}</p>
        <a :href="centerLink" target="_blank" rel="noopener">查看处理时间轴 ↗</a>
        <button v-if="evidence.links?.decisionId" type="button" @click="$emit('decision', evidence.links.decisionId)">查看比价、审批与订单证据</button>
        <p v-else>本次没有关联采购决策。</p>
        <p v-if="evidence.orderClaim">订单认领：{{ evidence.orderClaim.claim_state }} · {{ evidence.orderClaim.order_number || '尚未确认订单号' }}</p>
        <ul v-if="evidence.events?.length"><li v-for="(event, index) in evidence.events" :key="index">{{ event.event_type }} · {{ event.created_at }}</li></ul>
        <p v-if="evidence.feedback">已提交反馈：{{ stateName[evidence.feedback.state] }}<span v-if="evidence.feedback.failureId"> · 已关联回归案例</span></p>
        <a v-if="evidence.feedback?.failureId" :href="regressionLink" target="_blank" rel="noopener">查看回归案例 ↗</a>
      </div>
      <form v-if="context.answer && !evidence?.feedback" @submit.prevent="submit">
        <h3>这个回答哪里需要改进？</h3>
        <label>问题类型<select v-model="category"><option value="incorrect">事实或结论错误</option><option value="missing_conditions">遗漏我的条件</option><option value="evidence_mismatch">与工具证据不一致</option><option value="unhelpful">没有解决问题</option></select></label>
        <label>补充说明<textarea v-model="note" maxlength="1000" rows="3" placeholder="说明哪里不对，以及你期望的结果。请勿填写密码、密钥或个人敏感信息。"></textarea></label>
        <details><summary>将提交的回答摘录</summary><p>{{ context.question }}</p><p>{{ context.answer }}</p></details>
        <p class="muted">摘录作为用户反馈保存并脱敏，审核后才进入固定数据回归；不会自动执行采购或改变原结果。</p>
        <button type="submit" :disabled="saving || loading">{{ saving ? '正在提交…' : '提交反馈' }}</button>
      </form>
      <p v-else-if="!context.answer" class="muted">旧会话缺少本次回答关联，可查看已有证据；新回答完成后可直接反馈。</p>
      <p role="status">{{ status }}</p>
    </section>
  </div>
</template>

<script setup>
import { computed, ref, onMounted, onBeforeUnmount } from 'vue'
import { submitFeedback, requestEvidence } from '../api/feedback.js'
const props = defineProps({ context: { type: Object, required: true } })
defineEmits(['close', 'decision'])
const evidence = ref(null), loading = ref(true), saving = ref(false), status = ref(''), category = ref('incorrect'), note = ref(''), closeButton = ref(null)
const controller = new AbortController()
const outcomeName = { success: '已完成', failure: '处理失败', interrupted: '等待确认', cancelled: '已停止' }
const stateName = { PENDING: '待审核', APPROVED: '已审核', REJECTED: '未采纳' }
const centerLink = computed(() => `http://${location.hostname}:3002/#overview?requestId=${encodeURIComponent(props.context.requestId)}`)
const regressionLink = computed(() => `http://${location.hostname}:3002/#evaluations?runId=${encodeURIComponent(evidence.value?.feedback?.sourceRunId || '')}`)
onMounted(async () => {
  closeButton.value?.focus()
  try { evidence.value = await requestEvidence(props.context.requestId, controller.signal) }
  catch (error) { if (error.name !== 'AbortError') status.value = error.message }
  finally { loading.value = false }
})
onBeforeUnmount(() => controller.abort())
async function submit() {
  saving.value = true; status.value = ''
  try {
    const feedback = await submitFeedback({ requestId: props.context.requestId, question: props.context.question.slice(0, 4000), answer: props.context.answer.slice(0, 8000), category: category.value, note: note.value })
    evidence.value = { ...(evidence.value || {}), feedback }; status.value = '反馈已保存，等待审核。'
  } catch (error) { status.value = error.message }
  finally { saving.value = false }
}
</script>

<style scoped>
.feedback-backdrop{position:fixed;inset:0;background:#10232b66;z-index:180;display:flex;justify-content:flex-end}.feedback-panel{width:min(560px,100vw);height:100dvh;overflow:auto;background:#fff;padding:24px;box-sizing:border-box;color:#203b42}.feedback-panel header{display:flex;align-items:center;justify-content:space-between;gap:16px}.feedback-panel h2{font-size:21px;margin:7px 0}.feedback-panel h3{font-size:17px;margin-top:26px}.feedback-panel button{padding:9px 13px;border:1px solid #c8dfd9;border-radius:8px;background:#edf7f3;color:#126956;cursor:pointer}.feedback-panel label{display:grid;gap:8px;margin:15px 0}.feedback-panel select,.feedback-panel textarea{font:inherit;border:1px solid #c2d5d4;border-radius:8px;padding:10px;box-sizing:border-box;width:100%}.feedback-panel p,.feedback-panel li{line-height:1.7;overflow-wrap:anywhere}.feedback-panel a{display:block;color:#087963;margin:12px 0}.muted{font-size:13px;color:#60787c}.evidence-chain{background:#f4f8f7;padding:14px;border-radius:10px}.evidence-chain ul{padding-left:20px;max-height:180px;overflow:auto}
</style>
