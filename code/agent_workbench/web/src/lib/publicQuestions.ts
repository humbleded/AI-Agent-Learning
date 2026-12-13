export const publicQuestions = [
  {
    file: 'quickstart.md',
    label: '工单服务的默认端口',
    question: '工单服务的默认端口是多少？',
  },
  {
    file: 'ops-gateway-topology.png',
    label: '网关拓扑图的监听端口与 P95 告警阈值',
    question: '《ops-gateway-topology.png》网关监听哪个端口？P95 延迟的告警阈值是多少？',
  },
  {
    file: 'maintenance-notice.wav',
    label: '语音通知的维护时间与备用端口',
    question: '《maintenance-notice.wav》语音通知里说的维护时间和备用端口是什么？',
  },
] as const

type Inventory = { available: boolean; public_samples?: string[] } | null

export function publicExamples(status: Inventory) {
  return publicQuestions.map(example => ({
    ...example,
    disabled: !status?.available || !status.public_samples?.includes(example.file),
  }))
}

export function sampleNotice(status: Inventory) {
  if (!status?.public_samples) return '公开样本状态待确认，示例暂不可用。'
  if (!status.available || !status.public_samples.length) return '暂无可用的公开样本。可以先看首页的历史案例回放，不占问答额度。'
  const missing = publicExamples(status).filter(item => item.disabled)
  return missing.length ? '尚未完成解析或入库的示例已停用：' + missing.map(item => item.label).join('、') + '。' : ''
}

export function blockedQuestion(status: Inventory, text: string) {
  if (!status?.available || !status.public_samples?.length) return true
  const input = text.trim()
  const named = input.match(/^《([^》]+)》/)?.[1]
  // A free-form question can quote a book title. Gate only the bundled sample files.
  if (named && (named === 'checkout-slo-card.jpg' || publicQuestions.some(item => item.file === named)))
    return !status.public_samples.includes(named)
  return publicExamples(status).some(item => item.disabled && input === item.question)
}
