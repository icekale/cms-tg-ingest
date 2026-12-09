<script setup>
import { computed, onMounted, ref } from 'vue'
import { NAlert, NButton, NCard, NDescriptions, NDescriptionsItem, NModal, NPopconfirm, NSelect, NTag, NText, useMessage } from 'naive-ui'
import { useRoute } from 'vue-router'
import { api } from '../api'
import { displayTaskTitle, taskActionLabel } from '../taskView'

const route = useRoute()
const message = useMessage()
const task = ref(null)
const busyAction = ref('')
const modeOptions = [
  { label: '自有分享 STRM', value: 'shared' },
  { label: '直链 STRM', value: 'direct' },
  { label: '原始分享 STRM', value: 'source_shared' },
]
const actionSet = () => new Set(Array.isArray(task.value?.available_actions) ? task.value.available_actions : [])

async function load() {
  try { task.value = await api.task(route.params.id) } catch (err) { message.error(err.message) }
}

async function changeMode(mode) {
  try {
    task.value = (await api.setTaskMode(route.params.id, mode)).task
    message.success('任务 STRM 模式已保存')
  } catch (err) { message.error(err.message); await load() }
}

const canRetry = computed(() => actionSet().has('retry'))
const canEmby = computed(() => actionSet().has('emby'))
const canRestore = computed(() => actionSet().has('restore'))
const canReprocess = computed(() => actionSet().has('reprocess'))
const canWash = computed(() => task.value?.status === 'succeeded' && !!task.value?.tmdb_id)

async function runAction(action) {
  busyAction.value = action
  try {
    task.value = await api.taskAction(route.params.id, action)
    message.success('操作已入队')
  } catch (err) { message.error(err.message); await load() } finally { busyAction.value = '' }
}

// ---------- 洗版 ----------
const washOpen = ref(false)
const washLoading = ref(false)
const washUnlocking = ref('')
const washConfirming = ref({})
const wash = ref(null) // { current, candidates }

async function openWash() {
  washOpen.value = true
  washLoading.value = true
  wash.value = null
  washConfirming.value = {}
  try {
    wash.value = await api.taskWash(route.params.id)
  } catch (err) {
    message.error(err.message)
    washOpen.value = false
  } finally { washLoading.value = false }
}

async function washUnlock(candidate) {
  const confirmation = washConfirming.value[candidate.slug]
  if (!candidate.is_unlocked && candidate.unlock_points == null) {
    message.info('HDHive 未返回费用；请刷新候选报价后再解锁')
    return
  }
  washUnlocking.value = candidate.slug
  try {
    const expected = confirmation?.points ?? (candidate.is_unlocked ? 0 : candidate.unlock_points)
    const result = (await api.taskWashUnlock(
      route.params.id,
      candidate.slug,
      !!confirmation?.token,
      expected,
      confirmation?.token || '',
    )).wash
    if (result.enqueued) {
      message.success(`洗版任务已入队：#${result.task_id}，完成入库后将自动清理旧版本 STRM`)
      washOpen.value = false
    } else if (result.requires_confirmation) {
      if (result.quote_unavailable) {
        candidate.unlock_points = null
        delete washConfirming.value[candidate.slug]
        message.warning('HDHive 当前未返回明确费用；请刷新候选列表后再试')
      } else {
        candidate.unlock_points = result.unlock_points
        washConfirming.value = {
          ...washConfirming.value,
          [candidate.slug]: { points: result.unlock_points, token: result.quote_id },
        }
        message.info(result.price_changed
          ? `报价已变为 ${result.unlock_points} 积分，请核对后再次确认`
          : `本次消耗 ${result.unlock_points} 积分；再次点击才会解锁`)
      }
    } else {
      delete washConfirming.value[candidate.slug]
      message.warning('已解锁，但未取得任务 ID。请先检查任务列表，避免重复操作。')
    }
  } catch (err) { message.error(err.message) } finally { washUnlocking.value = '' }
}

function eventTime(value) { return value ? new Date(value * 1000).toLocaleString() : '-' }
onMounted(load)
</script>

<template>
  <div v-if="task" class="page-title"><div><h1>{{ displayTaskTitle(task) }}</h1><p>#{{ task.id }} · {{ task.stage }}</p></div>
    <div style="display: flex; gap: 8px; align-items: center">
      <n-tag v-if="task.quality" type="info">{{ task.quality.label }}</n-tag>
      <n-tag>{{ task.status }}</n-tag>
    </div>
  </div>
  <n-card v-if="task" title="任务详情">
    <n-alert v-if="task.completion_drift" type="warning" title="入库状态需要复核" style="margin-bottom: 18px">
      <div>{{ task.completion_drift.message }}</div>
      <div class="muted">{{ task.completion_drift.recommendation }}</div>
    </n-alert>
    <n-descriptions bordered :column="2">
      <n-descriptions-item label="STRM 模式"><n-select style="width: 170px" :value="task.strm_mode" :options="modeOptions" :input-props="{ 'aria-label': 'STRM 模式' }" @update:value="changeMode" /></n-descriptions-item>
      <n-descriptions-item label="分类">{{ task.category || '-' }}</n-descriptions-item>
      <n-descriptions-item label="为什么慢">{{ task.why_slow || '-' }}</n-descriptions-item>
      <n-descriptions-item label="阶段耗时">{{ task.stage_elapsed || '-' }}</n-descriptions-item>
      <n-descriptions-item label="115 调用">{{ task.stage_p115_calls || '-' }}</n-descriptions-item>
      <n-descriptions-item label="TMDB">{{ task.tmdb_id || '-' }}</n-descriptions-item>
    </n-descriptions>
    <div class="action-row" style="margin-top: 18px">
      <n-button v-if="canRetry" type="primary" :loading="busyAction === 'retry'" @click="runAction('retry')">{{ taskActionLabel('retry') }}</n-button>
      <n-button v-if="canEmby" :loading="busyAction === 'emby'" @click="runAction('emby')">{{ taskActionLabel('emby') }}</n-button>
      <n-popconfirm v-if="canRestore" @positive-click="runAction('restore')">
        <template #trigger>
          <n-button :loading="busyAction === 'restore'">{{ taskActionLabel('restore') }}</n-button>
        </template>
        将按当前任务恢复 STRM 文件，确定继续？
      </n-popconfirm>
      <n-popconfirm v-if="canReprocess" @positive-click="runAction('reprocess')">
        <template #trigger>
          <n-button type="warning" :loading="busyAction === 'reprocess'">{{ taskActionLabel('reprocess') }}</n-button>
        </template>
        将从头重跑该任务，已完成阶段会再走一遍，确定继续？
      </n-popconfirm>
      <n-button v-if="canWash" secondary type="info" :loading="washLoading && washOpen" @click="openWash">尝试洗版</n-button>
      <n-button secondary @click="load">刷新</n-button>
    </div>
    <n-card title="处理时间线" embedded style="margin-top: 18px">
      <div v-for="event in task.events || []" :key="event.id" class="event-row"><n-tag size="small">{{ event.stage }}</n-tag><span>{{ event.message }}</span><span class="muted">{{ eventTime(event.created_at) }}</span></div>
      <div v-if="!(task.events || []).length" class="muted">暂无事件</div>
    </n-card>
    <n-card v-if="task.metadata?.assistant_diagnosis" title="AI 诊断" embedded style="margin-top: 18px">
      <div class="detail-text" style="white-space: pre-wrap">{{ task.metadata.assistant_diagnosis.reply || task.metadata.assistant_diagnosis.error || '' }}</div>
      <div class="muted" style="margin-top: 8px">
        由 pi 智能助手在任务进入 needs_action 时自动生成（{{ eventTime(task.metadata.assistant_diagnosis.diagnosed_at) }}），仅供参考；实际操作以页面按钮为准。
      </div>
    </n-card>
    <n-card title="错误与技术详情" embedded style="margin-top: 18px">
      <div v-if="task.error?.summary" class="error-text">{{ task.error.summary }}</div>
      <pre class="detail-text">{{ JSON.stringify(task.metadata || {}, null, 2) }}</pre>
    </n-card>
  </n-card>
  <n-card v-else>正在加载任务…</n-card>

  <n-modal v-model:show="washOpen" preset="card" title="尝试洗版" style="max-width: 760px">
    <n-text depth="3">当前版本：{{ wash?.current?.label || '未知质量' }}。只列出严格优于当前版本的资源；付费项先核对服务端报价，确认后才解锁。入库成功会清理旧版本 STRM。</n-text>
    <n-button v-if="wash" secondary size="small" style="margin-top: 12px" :loading="washLoading" @click="openWash">刷新资源与报价</n-button>
    <div v-if="washLoading" class="muted" style="margin-top: 14px">正在搜索 HDHive 资源…</div>
    <template v-else-if="wash">
      <div v-if="!(wash.candidates || []).length" class="muted" style="margin-top: 14px">暂无更优质量的资源。</div>
      <div v-for="candidate in wash.candidates || []" :key="candidate.slug" style="display: flex; gap: 10px; align-items: center; padding: 10px 0; border-bottom: 1px solid var(--border)">
        <div style="flex: 1; min-width: 0">
          <div style="overflow-wrap: anywhere">{{ candidate.title }}</div>
          <div class="muted">
            <n-tag size="small" :type="candidate.is_upgrade ? 'success' : 'default'">{{ candidate.quality?.label || '未知质量' }}</n-tag>
            {{ candidate.pan_type.toUpperCase() }} · {{ candidate.size || '大小未知' }}
            <template v-if="candidate.unlock_points != null"> · {{ candidate.unlock_points }} 积分</template>
            <template v-if="candidate.is_unlocked"> · 已拥有</template>
          </div>
        </div>
        <n-button
          size="small"
          :type="washConfirming[candidate.slug] ? 'warning' : 'primary'"
          :disabled="!candidate.upgrade_eligible || (candidate.unlock_points == null && !candidate.is_unlocked)"
          :loading="washUnlocking === candidate.slug"
          @click="washUnlock(candidate)"
        >{{ washConfirming[candidate.slug] ? `确认消耗 ${washConfirming[candidate.slug].points} 积分` : candidate.unlock_points == null && !candidate.is_unlocked ? '费用未知' : candidate.unlock_points > 0 && !candidate.is_unlocked ? `申请解锁 · ${candidate.unlock_points} 积分` : '解锁入库' }}</n-button>
      </div>
    </template>
  </n-modal>
</template>
