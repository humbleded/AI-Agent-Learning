<script setup lang="ts">
import { computed, ref } from 'vue'
import { ArrowRight, Files, GitPullRequest, SearchCheck } from '@lucide/vue'

// Only public teaching fixtures. No links to original tasks, credentials or live actions.
const cases = [
  {
    title: '知识库溯源与拒答', icon: SearchCheck, source: '工单服务 · quickstart.md',
    steps: [
      ['提出问题', '工单服务的默认端口是多少？'],
      ['定位原文', '关键词检索命中《工单服务：快速开始》。在“本地启动”一节找到“本地默认端口为 8000。”'],
      ['核对引用', '引用 [K1] 的原文同时给出 TICKET_PORT=8000。这个端口只适用于教学样本的本地配置。'],
      ['证据不足，拒绝猜测', '改问“海王星质量多少千克？”后，没有命中可用于回答的片段。系统返回 INSUFFICIENT_EVIDENCE，提示换用资料中的关键词。'],
    ],
  },
  {
    title: '支付服务诊断与人工审批', icon: GitPullRequest, source: '支付服务 · 内置故障快照',
    steps: [
      ['采集现场', '只读工具查到请求超时和连接池等待各 1 次。健康状态为 degraded，表示服务性能下降。'],
      ['交接与评审', '配置快照显示请求超时为 1000 ms，连接池上限为 20。评审建议先核对等待时间与慢查询，再评估延长超时的影响。'],
      ['等待人工审批', '工作流停在待审批检查点，保存了诊断依据和建议。此时还没有审批决定。'],
      ['历史决定 · 通过', '演练账号确认建议后，任务从检查点恢复，状态变为已完成。仅记录评审结论，未修改服务配置。'],
    ],
  },
  {
    title: '文档部分导入失败与恢复', icon: Files, source: '工程文档 · 本地故障演练',
    steps: [
      ['导入三份文档', '同时导入 quickstart.md、config.txt 和 handover.pdf。演练中故意损坏了 PDF 副本。'],
      ['定位失败文件', '两份文本已入库。handover.pdf 无法解析，返回 PARSE_FAILED，其他文件的索引仍可用。'],
      ['仅重试失败文件', '恢复完整的 PDF 副本，只重新提交 handover.pdf。'],
      ['核对恢复结果', 'PDF 已成功解析并建立索引，重试结果没有文件错误。三份文件均可检索。'],
    ],
  },
]
const selected = ref(0)
const index = ref(0)
const current = computed(() => cases[selected.value]!)
function choose(position: number) {
  selected.value = position
  index.value = 0
}
</script>

<template>
  <section class="panel control-panel replay" aria-labelledby="replay-title">
    <h2 id="replay-title">历史案例回放</h2>
    <p class="field-help">已核验的脱敏教学演练 · 只读，不发起问答、不执行审批，不占用共享额度。</p>
    <div class="layout">
      <div class="choices" role="group" aria-label="选择历史案例">
        <button v-for="(item, i) in cases" :key="item.title" type="button"
          :aria-pressed="i === selected" @click="choose(i)">
          <component :is="item.icon" :size="18" />{{ item.title }}
        </button>
      </div>
      <div class="record">
        <div aria-live="polite" aria-atomic="true">
          <small>{{ current.source }} · {{ index + 1 }} / {{ current.steps.length }}</small>
          <h3>{{ current.steps[index]![0] }}</h3>
          <p>{{ current.steps[index]![1] }}</p>
        </div>
        <div>
          <button :disabled="index === 0" @click="index--">上一步</button>
          <button class="action" @click="index = (index + 1) % current.steps.length">
            {{ index + 1 === current.steps.length ? '重新回放' : '下一步' }} <ArrowRight :size="14" />
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.layout { display: grid; grid-template-columns: minmax(230px, 30%) 1fr; gap: 1rem; }
.choices, .record { display: flex; flex-direction: column; gap: .6rem; }
.choices button { display: flex; align-items: center; text-align: left; padding: .85rem; min-height: 3rem; margin: 0; }
.choices [aria-pressed=true] { color: var(--el-color-primary-dark-2); background: var(--el-color-primary-light-9); border-color: var(--el-color-primary); font-weight: 600; }
.record { justify-content: space-between; padding: 1rem 1.2rem; border-left: 3px solid var(--el-color-primary); background: var(--el-fill-color-light); border-radius: .3rem; }
.record small { color: var(--el-color-primary-dark-2); }
.record h3 { margin: .6rem 0 .3rem; font-size: 1rem; }
.record p { line-height: 1.7; font-size: .92rem; }
.record button:disabled { cursor: not-allowed; }
.record svg { margin: 0 0 0 .3rem; vertical-align: middle; }
@media (max-width: 950px) { .layout { grid-template-columns: 1fr; } }
</style>
