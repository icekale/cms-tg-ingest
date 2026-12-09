<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { NButton, NCard, NPopconfirm, NSpace, NStatistic, NTag, useMessage } from 'naive-ui'
import { api } from '../api'
import { displayTaskTitle } from '../taskView'

const data = ref(null)
const error = ref('')
const loading = ref(false)
let requestInFlight = false
const message = useMessage()
const modeLabels = { shared: '自有分享', direct: '直链', source_shared: '原始分享' }
async function load({ silent = false } = {}) {
  if (requestInFlight) return
  requestInFlight = true
  if (!silent) loading.value = true
  try { data.value = await api.overview(); error.value = '' } catch (err) { error.value = err.message } finally { requestInFlight = false; if (!silent) loading.value = false }
}
async function clearHistory() {
  try {
    const result = await api.clearHistory()
    message.success(`已清理 ${result.cleared || 0} 条历史记录`)
    await load()
  } catch (err) { message.error(err.message) }
}
let refreshTimer = 0
onMounted(() => {
  load()
  refreshTimer = window.setInterval(() => {
    if (typeof document !== 'undefined' && document.hidden) return
    load({ silent: true })
  }, 15000)
})
onUnmounted(() => window.clearInterval(refreshTimer))
</script>

<template>
  <div class="page-title"><div><h1>运行概览</h1><p>把当前队列、风险和下一步操作放在一个页面。</p></div><div class="page-actions"><n-popconfirm @positive-click="clearHistory"><template #trigger><n-button secondary>清理历史</n-button></template>确认清理已完成历史任务？</n-popconfirm><n-button secondary :loading="loading" @click="load">刷新</n-button></div></div>
  <n-card v-if="error" type="error" class="section-card">{{ error }}</n-card>
  <template v-else-if="data">
    <div class="metric-grid">
      <n-card><n-statistic label="活跃任务" :value="data.health.pending_count + data.health.running_count" /></n-card>
      <n-card><n-statistic label="需处理" :value="data.health.problem_count" /></n-card>
      <n-card><n-statistic label="锁等待" :value="data.health.lock_wait_count" /></n-card>
      <n-card><n-statistic label="默认 STRM" :value="modeLabels[data.strm_default_mode] || data.strm_default_mode" /></n-card>
    </div>
    <n-card title="当前队列" class="section-card">
      <n-space vertical>
        <div v-for="task in data.tasks.items.slice(0, 8)" :key="task.id">
          <router-link class="task-link" :to="`/tasks/${task.id}`">#{{ task.id }} {{ displayTaskTitle(task) }}</router-link>
          <span class="muted"> · {{ task.stage }} · </span><n-tag size="small">{{ task.status }}</n-tag>
        </div>
        <span v-if="!data.tasks.items.length" class="muted">暂无进行中的任务</span>
      </n-space>
    </n-card>
  </template>
</template>
