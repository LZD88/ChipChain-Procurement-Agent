function firstValue(source, ...keys) {
  for (const key of keys) {
    if (source?.[key] !== undefined && source?.[key] !== null) return source[key]
  }
  return null
}

function numberFrom(text, pattern) {
  const match = String(text || '').match(pattern)
  if (!match) return null
  const value = Number(match[1])
  return Number.isFinite(value) ? value : null
}

function textFrom(text, pattern) {
  const match = String(text || '').match(pattern)
  return match?.[1]?.trim() || ''
}

export function formatMoney(value) {
  if (value === null || value === undefined || value === '') return '—'
  const number = Number(value)
  if (!Number.isFinite(number)) return '—'
  return new Intl.NumberFormat('zh-CN', {
    style: 'currency', currency: 'CNY', minimumFractionDigits: 2
  }).format(number)
}

export function buildApprovalPresentation(action = {}) {
  const args = action.args || action.arguments || {}
  const summary = action.orderSummary || {}
  const isCreate = action.name === 'order_create'
  // Old create cards can lack structured evidence. Never parse a change of remark as a quote.
  const legacy = isCreate && !Object.keys(summary).length
  const remark = String(firstValue(args, 'remark') || '')
  const rawItems = firstValue(args, 'orderDetail', 'order_detail')
  const itemList = Array.isArray(rawItems) ? rawItems : []
  const metadataOnly = !isCreate && rawItems === null
  const notes = legacy ? remark : ''

  const supplier = summary.supplierName || textFrom(notes, /推荐\s*partId\s*=\s*\d+\s*[（(]\s*([^，,)]+)/i)
    || String(firstValue(args, 'supplierName', 'supplier_name') || '待确认供应商')
  const partName = summary.partName || textFrom(notes, /需求[：:]\s*\d+\s*[片个件颗套]\s*([^，,。]+)/)
    || String(firstValue(args, 'partName', 'part_name') || '采购物料')
  const unit = summary.unit || textFrom(notes, /需求[：:]\s*\d+\s*([片个件颗套])/)
  const budget = summary.budget ?? numberFrom(notes, /预算\s*([\d.]+)\s*元/i)
  const leadTimeDays = summary.leadTimeDays ?? numberFrom(notes, /推荐\s*partId[\s\S]*?交期\s*([\d.]+)\s*天/i)
  const score = summary.totalScore ?? numberFrom(notes, /推荐\s*partId[\s\S]*?评分\s*([\d.]+)/i)
  const decisionId = summary.decisionId || firstValue(args, 'decision_id', 'decisionId')
    || textFrom(notes, /比价决策\s*(DEC-[A-Z0-9-]+)/i)
  const policyVersion = summary.policyVersion || firstValue(args, 'policy_version', 'policyVersion')
    || textFrom(notes, /[（(](supplier-score-[^)）]+)[)）]/i)
  const applicant = textFrom(notes, /申请人\s*([^。；;\s]+)/)

  const items = itemList.map((item, index) => {
    const quantity = Number(firstValue(item, 'quantity') ?? NaN)
    const unitPrice = Number(firstValue(item, 'unitPrice', 'unit_price') ?? NaN)
    const subtotal = Number.isFinite(quantity) && Number.isFinite(unitPrice)
      ? quantity * Math.round(unitPrice * 100) / 100 : null
    return {
      index: index + 1,
      partId: firstValue(item, 'partId', 'part_id'),
      name: itemList.length === 1 ? partName : `采购物料 ${index + 1}`,
      quantity: Number.isFinite(quantity) ? quantity : null,
      unitPrice: Number.isFinite(unitPrice) ? unitPrice : null,
      subtotal
    }
  })

  const explicitTotal = firstValue(args, 'total_amount', 'totalAmount')
  const totalAmount = items.length
    ? items.reduce((sum, item) => sum + (item.subtotal || 0), 0)
    : (explicitTotal === null ? null : Number(explicitTotal))
  const quantity = items.reduce((sum, item) => sum + (item.quantity || 0), 0) || null
  const budgetRemaining = budget !== null && totalAmount !== null
    ? (Math.round(budget * 100) - Math.round(totalAmount * 100)) / 100 : null
  const expectedDate = firstValue(args, 'expected_delivery_date', 'expectedDeliveryDate')
  let blockedReason = summary.blockedReason || ''
  if (!metadataOnly && !legacy && !blockedReason) {
    if (!isCreate && (budget === null || !firstValue(args, 'decision_id', 'decisionId'))) {
      blockedReason = '缺少原预算或新报价，请先核对订单并重新比价。'
    } else if (items.length !== 1 || items[0].partId !== summary.partId ||
        items[0].quantity !== summary.quantity || items[0].unitPrice !== summary.unitPrice) {
      blockedReason = '申请明细与推荐报价不一致，请重新比价。'
    } else if (budgetRemaining < 0) {
      blockedReason = '金额超过采购预算，请调整数量后重新比价。'
    }
  }

  const checks = []
  if (!blockedReason && budgetRemaining !== null && budgetRemaining >= 0) checks.push({ label: '预算内', tone: 'success' })
  if (/交期[\s\S]*?通过/.test(notes)) checks.push({ label: '交期满足', tone: 'success' })
  if (/MOQ[\s\S]*?通过/i.test(notes)) checks.push({ label: '起订量满足', tone: 'success' })
  if (/供应商[\s\S]*?通过/.test(notes)) checks.push({ label: '供应商准入通过', tone: 'success' })

  return {
    isCreate,
    metadataOnly,
    blockedReason,
    unit,
    partCode: summary.partCode,
    remark: firstValue(args, 'remark'),
    title: isCreate ? '采购订单待确认' : '订单变更待确认',
    subtitle: isCreate
      ? '请核对关键业务信息。确认后仅创建一张待审核订单，不会直接采购或扣减库存。'
      : metadataOnly ? '仅更新下列信息，采购明细和金额保持不变。' : '按新报价修改原单明细，仍以建单时的预算为上限。',
    supplier,
    partName,
    quantity,
    unitPrice: items.length === 1 ? items[0].unitPrice : null,
    totalAmount,
    budget,
    budgetRemaining,
    leadTimeDays,
    expectedDate,
    score,
    checks,
    items,
    audit: {
      decisionId: decisionId || '—',
      policyVersion: policyVersion || '—',
      applicant: applicant || '—',
      orderNumber: summary.orderNumber || firstValue(args, 'order_number', 'orderNumber') || (isCreate ? '由系统生成' : '待核对'),
      partIds: items.map(item => item.partId).filter(value => value !== null).join('、') || '—'
    }
  }
}
