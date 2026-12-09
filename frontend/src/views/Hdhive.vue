<script setup>
import { computed, onMounted, ref } from 'vue'
import { NButton, NCard, NDataTable, NForm, NFormItem, NInput, NPopconfirm, NSpace, NSwitch, NTag, useMessage } from 'naive-ui'
import { api } from '../api'

const message = useMessage()
const data = ref({ subscriptions: [], account: null, schedule: {}, background_job: null })
const settings = ref({ enabled: true, time: '01:30', timezone: 'Asia/Shanghai' })
const filterDraft = ref({})
const createDraft = ref({ url: '', tmdb_id: '', title: '' })
const creating = ref(false)
const HIGHLIGHT_STATUSES = new Set(['unparsed', 'pending_confirmation', 'failed', 'unlocking', 'unlocked'])

function syncFilterDraft() {
  const next = {}
  for (const subscription of data.value.subscriptions || []) next[subscription.id] = subscription.episode_filter || ''
  filterDraft.value = next
}

async function load() {
  try {
    data.value = await api.hdhive()
    settings.value = { ...settings.value, ...(data.value.schedule || {}) }
    syncFilterDraft()
  } catch (err) { message.error(err.message) }
}

async function waitForHdhiveJob(key = 'hdhive:run') {
  for (let i = 0; i < 20; i++) {
    await new Promise(resolve => setTimeout(resolve, 1000))
    try {
      const { job } = await api.hdhiveJobStatus(key)
      if (!job || !['queued', 'running'].includes(job.state)) break
    } catch (err) {
      if (err.message.includes('(404)')) break
      throw err
    }
  }
  await load()
}

async function createSubscription() {
  const url = createDraft.value.url.trim()
  const tmdbId = createDraft.value.tmdb_id.trim()
  const title = createDraft.value.title.trim()
  const payload = url ? { url } : { tmdb_id: tmdbId, title }
  creating.value = true
  try {
    await api.hdhiveCreateSubscription(payload)
    message.success('订阅已添加')
    createDraft.value = { url: '', tmdb_id: '', title: '' }
    await load()
  } catch (err) {
    message.error(err.message)
  } finally {
    creating.value = false
  }
}

async function subscriptionAction(id, action) {
  try {
    await api.hdhiveSubscriptionAction(id, action)
    message.success(action === 'check' ? '检查已提交' : '操作已提交')
    if (action === 'check') await waitForHdhiveJob(`hdhive:subscription:${id}`)
    else await load()
  } catch (err) { message.error(err.message) }
}

async function saveFilter(subscription) {
  try {
    await api.hdhiveSubscriptionFilter(subscription.id, filterDraft.value[subscription.id] || '')
    message.success('集数过滤已保存')
    await load()
  } catch (err) { message.error(err.message) }
}

async function toggleUpgradeMode(subscription) {
  const next = !subscription.upgrade_mode
  try {
    await api.hdhiveSubscriptionUpgradeMode(subscription.id, next)
    message.success(next ? '洗版模式已开启：发现更高质量资源会自动替换' : '洗版模式已关闭')
    await load()
  } catch (err) { message.error(err.message) }
}

async function confirmItem(id) {
  try {
    await api.hdhiveItemConfirm(id)
    message.success('解锁已提交')
    await waitForHdhiveJob(`hdhive:item:${id}`)
  } catch (err) { message.error(err.message) }
}

async function saveSettings() {
  try { await api.hdhiveSettings(settings.value); message.success('订阅设置已保存'); await load() } catch (err) { message.error(err.message) }
}

async function run() {
  try {
    await api.hdhiveRun()
    message.success('订阅检查已启动')
    await waitForHdhiveJob()
  } catch (err) { message.error(err.message) }
}

function statusLabel(status) {
  return { active: '运行中', paused: '已暂停', error: '异常', completed: '已完结' }[status] || status || '未知'
}

function statusType(status) {
  return { active: 'success', paused: 'warning', error: 'error', completed: 'success' }[status] || 'default'
}

function itemStatusLabel(status) {
  return {
    unparsed: '无法识别',
    pending_confirmation: '待确认',
    failed: '失败',
    unlocking: '解锁中',
    unlocked: '已解锁未入队',
    enqueued: '已入队',
    filtered: '已过滤',
    emby_exists: 'Emby已有',
    discovered: '已发现',
  }[status] || status || '未知'
}

function summaryText(summary) {
  if (!summary || !Object.keys(summary).length) return ''
  return [
    summary.discovered == null ? '' : `发现 ${summary.discovered}`,
    summary.enqueued == null ? '' : `入队 ${summary.enqueued}`,
    summary.emby_exists == null ? '' : `Emby已有 ${summary.emby_exists}`,
    summary.filtered == null ? '' : `过滤 ${summary.filtered}`,
    summary.unparsed == null ? '' : `无法识别 ${summary.unparsed}`,
    summary.pending_confirmation == null ? '' : `待确认 ${summary.pending_confirmation}`,
    summary.failed == null ? '' : `失败 ${summary.failed}`,
    summary.blocked == null ? '' : `阻塞 ${summary.blocked}`,
  ].filter(Boolean).join(' · ')
}

function formatTime(value) {
  if (!value) return '-'
  return new Date(Number(value) * 1000).toLocaleString()
}

const pendingItems = computed(() => data.value.subscriptions.flatMap(subscription => (subscription.items || []).filter(item => item.status === 'pending_confirmation').map(item => ({ ...item, subscriptionTitle: subscription.title }))))
const diagnosticItems = computed(() => data.value.subscriptions.flatMap(subscription => (subscription.items || []).filter(item => HIGHLIGHT_STATUSES.has(item.status)).map(item => ({ ...item, subscriptionTitle: subscription.title }))))
const unlockedItems = computed(() => data.value.subscriptions.flatMap(subscription => (subscription.items || []).filter(item => item.status === 'enqueued').map(item => ({ ...item, subscriptionTitle: subscription.title }))))
const diagnosticColumns = [
  { title: '剧集', key: 'subscriptionTitle' },
  { title: '集数', key: 'episode_key' },
  { title: '资源', key: 'title' },
  { title: '状态', key: 'status', render: row => itemStatusLabel(row.status) },
  { title: '原因', key: 'reason', render: row => row.skip_reason || row.last_error || '-' },
  { title: '任务', key: 'task_id' },
]
const unlockedColumns = [
  { title: '剧集', key: 'subscriptionTitle' },
  { title: '集数', key: 'episode_key' },
  { title: '资源', key: 'title' },
  { title: '积分', key: 'unlock_points_spent' },
  { title: '解锁时间', key: 'unlocked_at', render: row => formatTime(row.unlocked_at) },
  { title: '任务', key: 'task_id' },
]
onMounted(load)
</script>

<template>
  <div class="page-title"><div><h1>HDHive 订阅</h1><p>添加剧集订阅，管理集数过滤、确认解锁并查看积分和时间。</p></div><div class="page-actions"><n-button secondary @click="run">立即检查</n-button><n-button secondary @click="load">刷新</n-button></div></div>
  <n-card v-if="data.account" title="账号状态"><n-space><n-tag type="success">{{ data.account.nickname || '已授权' }}</n-tag><span>积分：{{ data.account.points }}</span><span>免费次数：{{ data.account.weekly_free_quota_unlimited ? '无限' : data.account.weekly_free_quota_remaining }}</span></n-space></n-card>
  <n-card title="自动检查" class="section-card">
    <n-form class="compact-form" label-placement="top">
      <n-form-item label="启用" :show-feedback="false">
        <n-switch v-model:value="settings.enabled" />
      </n-form-item>
      <n-form-item label="时间" :show-feedback="false">
        <n-input v-model:value="settings.time" aria-label="订阅检查时间" style="width: 96px" />
      </n-form-item>
      <n-form-item label="时区" :show-feedback="false">
        <n-input v-model:value="settings.timezone" aria-label="订阅检查时区" style="width: 200px" />
      </n-form-item>
      <n-form-item label="操作" :show-feedback="false">
        <n-button @click="saveSettings">保存设置</n-button>
      </n-form-item>
    </n-form>
    <p class="muted">状态：{{ data.schedule.status || 'idle' }}，下次：{{ data.schedule.next_run_at || '-' }}</p>
  </n-card>
  <n-card title="添加订阅" class="section-card">
    <n-form class="compact-form" label-placement="top" @submit.prevent="createSubscription">
      <n-form-item label="HDHive 剧集链接" :show-feedback="false">
        <n-input v-model:value="createDraft.url" aria-label="HDHive 剧集链接" placeholder="https://re0.me/tv/..." style="min-width: min(280px, 100%)" />
      </n-form-item>
      <n-form-item label="或 TMDB ID" :show-feedback="false">
        <n-input v-model:value="createDraft.tmdb_id" aria-label="TMDB 剧集 ID" placeholder="255358" style="width: 120px" />
      </n-form-item>
      <n-form-item label="剧名" :show-feedback="false">
        <n-input v-model:value="createDraft.title" aria-label="剧名" placeholder="可选" style="width: 200px" />
      </n-form-item>
      <n-form-item label="操作" :show-feedback="false">
        <n-button type="primary" :loading="creating" :disabled="!createDraft.url.trim() && !createDraft.tmdb_id.trim()" @click="createSubscription">添加订阅</n-button>
      </n-form-item>
    </n-form>
    <p class="muted">只接受剧集。粘贴 HDHive 剧集页，或填写 TMDB 剧集 ID。创建后不会立即解锁，可再点检查。</p>
  </n-card>
  <n-card title="当前订阅" class="section-card">
    <div v-for="subscription in data.subscriptions" :key="subscription.id" class="subscription-row">
      <div class="subscription-copy">
        <strong>#{{ subscription.id }} {{ subscription.title }}</strong>
        <div class="muted"><n-tag size="small" :type="statusType(subscription.status)">{{ statusLabel(subscription.status) }}</n-tag> · TMDB {{ subscription.tmdb_id }} · {{ (subscription.items || []).length }} 个资源</div>
        <div v-if="subscription.episode_filter" class="muted">当前过滤：{{ subscription.episode_filter }}</div>
        <div v-if="summaryText(subscription.last_summary)" class="muted">最近检查：{{ summaryText(subscription.last_summary) }}</div>
        <div v-if="subscription.diagnosis && subscription.diagnosis.conclusion" class="muted">{{ subscription.diagnosis.conclusion }}</div>
        <div v-if="subscription.diagnosis && subscription.diagnosis.reasons && subscription.diagnosis.reasons.length" class="muted">{{ subscription.diagnosis.reasons.join('；') }}</div>
      </div>
      <div class="subscription-actions">
        <div class="action-row">
          <n-button v-if="subscription.status === 'active'" secondary @click="subscriptionAction(subscription.id, 'pause')">暂停</n-button>
          <n-button v-else secondary @click="subscriptionAction(subscription.id, 'resume')">恢复</n-button>
          <n-button secondary @click="subscriptionAction(subscription.id, 'check')">检查</n-button>
          <n-popconfirm @positive-click="subscriptionAction(subscription.id, 'delete')">
            <template #trigger><n-button type="error" secondary>删除</n-button></template>
            删除后不再检查新集，已入队任务不受影响。确定删除此订阅？
          </n-popconfirm>
        </div>
        <div class="action-row">
          <n-input v-model:value="filterDraft[subscription.id]" class="subscription-filter-input" aria-label="集数过滤" placeholder="S01E01-S01E10,S02" />
          <n-button secondary @click="saveFilter(subscription)">设置集数过滤</n-button>
          <n-popconfirm @positive-click="toggleUpgradeMode(subscription)">
            <template #trigger>
              <n-button :type="subscription.upgrade_mode ? 'success' : 'default'" secondary>
                {{ subscription.upgrade_mode ? '洗版模式：开' : '洗版模式：关' }}
              </n-button>
            </template>
            {{ subscription.upgrade_mode ? '关闭后，已入库的集不再自动替换更高质量版本。' : '开启后，订阅检查发现严格更高质量的资源（如 1080p→2160p、WEB-DL→REMUX）会自动解锁入库并清理旧版本。' }}
          </n-popconfirm>
        </div>
      </div>
    </div>
    <div v-if="!data.subscriptions.length" class="muted">暂无订阅。可在上方粘贴 HDHive 剧集链接或填写 TMDB ID。</div>
  </n-card>
  <n-card title="资源状态" class="section-card">
    <div class="desktop-table">
      <n-data-table :columns="diagnosticColumns" :data="diagnosticItems" :pagination="{ pageSize: 20 }" :scroll-x="760" />
    </div>
    <div class="mobile-cards" aria-label="资源状态">
      <article v-for="item in diagnosticItems" :key="item.id" class="issue-card">
        <strong>{{ item.subscriptionTitle }} · {{ item.episode_key }}</strong>
        <div class="issue-card-meta">{{ itemStatusLabel(item.status) }} · {{ item.skip_reason || item.last_error || item.title || '-' }}</div>
      </article>
    </div>
    <div v-if="!diagnosticItems.length" class="muted">没有需要关注的资源</div>
  </n-card>
  <n-card title="待确认资源" class="section-card">
    <div v-for="item in pendingItems" :key="item.id" class="subscription-row">
      <span class="subscription-copy">{{ item.subscriptionTitle }} · {{ item.episode_key }} · {{ item.title || item.resource_slug }} · {{ item.unlock_points ?? '未知' }} 积分</span>
      <div class="action-row">
        <n-popconfirm @positive-click="confirmItem(item.id)">
          <template #trigger><n-button type="primary">确认解锁</n-button></template>
          将花费 {{ item.unlock_points ?? '未知' }} 积分解锁该资源，确定继续？
        </n-popconfirm>
      </div>
    </div>
    <div v-if="!pendingItems.length" class="muted">暂无待确认资源</div>
  </n-card>
  <n-card title="解锁记录">
    <div class="desktop-table">
      <n-data-table :columns="unlockedColumns" :data="unlockedItems" :pagination="{ pageSize: 20 }" :scroll-x="760" />
    </div>
    <div class="mobile-cards" aria-label="解锁记录">
      <article v-for="item in unlockedItems" :key="item.id" class="issue-card">
        <strong>{{ item.subscriptionTitle }} · {{ item.episode_key }}</strong>
        <div class="issue-card-meta">任务 {{ item.task_id || '-' }} · {{ item.unlock_points_spent ?? '-' }} 积分 · {{ formatTime(item.unlocked_at) }}</div>
      </article>
    </div>
  </n-card>
</template>
