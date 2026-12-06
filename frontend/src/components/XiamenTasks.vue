<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiXiamenTasks, apiXiamenTaskCreate, apiXiamenTaskUpdate, apiXiamenTaskRun, apiXiamenTaskStop, apiXiamenTaskToggle, apiXiamenTaskDelete, apiXiamenTaskLogs, apiXiamenTaskRestart, apiXiamenTaskLogDelete } from '../api'
import RouteSelect from './RouteSelect.vue'
import { apiXiamenLogPreview, apiXiamenLogExecute } from '../api'
const props = defineProps({
  routes: { type: Array, default: () => [] },
  todayCount: { type: Number, default: 0 },
})
const emit = defineEmits(['refresh'])
const tasks = ref([]), loading = ref(false), saving = ref(false), dialog = ref(false)
const logs = ref([]), logTask = ref(null), drawer = ref(false)
const logPage = ref(1), logTotal = ref(0)
const currentAction = ref('')
const operating = computed(() => !!currentAction.value)
const names = { idle: '空闲', queued: '排队中', running: '采集中', stopping: '正在停止', success: '完成', blocked: '已暂停', cancelled: '已停止', interrupted: '已中断', failed: '失败' }
const active = (t) => ['queued', 'running', 'stopping'].includes(t.status)
const restDefaults = { restEvery: 10, restMinSeconds: 180, restMaxSeconds: 300 }
const maxRestValue = 2147483647
const fresh = () => ({ id: null, name: '', routeIds: [], windowMode: 'rolling', daysAhead: 1, daysCount: 7, fixedDateRange: [], intervalDays: 1, timeOfDay: '09:00', minDelaySec: 30, maxDelaySec: 60, ...restDefaults, repeatCollection: false, failureRetryMinutes: 120, mfOnly: true, enabled: false })
const form = reactive(fresh())
const days = computed(() => form.windowMode === 'rolling' ? form.daysCount : form.fixedDateRange?.length === 2 ? Math.round((new Date(form.fixedDateRange[1]) - new Date(form.fixedDateRange[0])) / 86400000) + 1 : 0)
function restSummary(task) {
  const { restEvery, restMinSeconds, restMaxSeconds } = { ...restDefaults, ...task }
  if (restEvery === 0) return '额外休息已关闭'
  const minutes = restMinSeconds % 60 === 0 && restMaxSeconds % 60 === 0
  const divisor = minutes ? 60 : 1
  const duration = restMinSeconds === restMaxSeconds ? restMinSeconds / divisor : `${restMinSeconds / divisor}–${restMaxSeconds / divisor}`
  return `每 ${restEvery} 次休息 ${duration} ${minutes ? '分钟' : '秒'}`
}
function detailSource(item) {
  if (item.skipped) return '已跳过'
  if (item.error) return '查询失败'
  if (item.resumed) return '续跑沿用'
  if (item.reuse === 'history') return '近 30 天复用'
  return item.cached ? '10 分钟缓存' : '查询'
}
const timingError = computed(() => {
  if (![form.minDelaySec, form.maxDelaySec].every(Number.isInteger)) return '请填写请求间隔'
  if (form.minDelaySec > form.maxDelaySec) return '最小间隔不能大于最大间隔'
  if (!Number.isInteger(form.restEvery)) return '请填写休息频率，填 0 可关闭'
  if (form.restEvery === 0) return ''
  if (![form.restMinSeconds, form.restMaxSeconds].every(Number.isInteger)) return '请填写休息时长'
  if (form.restMinSeconds > form.restMaxSeconds) return '最短休息时长不能大于最长休息时长'
  return ''
})
const estimate = computed(() => {
  const n = form.routeIds.length * days.value
  if (timingError.value) return { count: n, minutes: null }
  const interval = (form.minDelaySec + form.maxDelaySec) / 2
  const rest = form.restEvery > 0 ? (form.restMinSeconds + form.restMaxSeconds) / 2 : 0
  const completed = props.todayCount
  const breaks = form.restEvery > 0
    ? Math.floor((completed + Math.max(0, n - 1)) / form.restEvery) - Math.floor(completed / form.restEvery)
    : 0
  const seconds = n * (interval + 5) + breaks * Math.max(0, rest - interval)
  return { count: n, minutes: Math.ceil(seconds / 60) }
})
async function load(quiet = false) {
  if (!quiet) loading.value = true
  try {
    tasks.value = (await apiXiamenTasks()).data
    if (logTask.value) logTask.value = tasks.value.find(t => t.id === logTask.value.id) || logTask.value
  }
  catch (e) { if (!quiet) ElMessage.error(e.message) }
  finally { loading.value = false }
}
function edit(task) {
  Object.assign(form, fresh(), task || {}, { routeIds: [...(task?.routeIds || [])], fixedDateRange: task?.fixedDateFrom ? [task.fixedDateFrom, task.fixedDateTo || task.fixedDateFrom] : [] })
  form.failureRetryMinutes = task?.failureRetryMinutes ?? (task?.failureRetryHours ?? 2) * 60
  delete form.failureRetryHours
  dialog.value = true
}
async function save() {
  if (!form.name.trim() || !form.routeIds.length) return ElMessage.warning('请填写名称并选择航线')
  if (estimate.value.count < 1 || days.value > 30) return ElMessage.warning('请选择航线及 1–30 天的日期范围')
  if (timingError.value) return ElMessage.warning(timingError.value)
  if (!Number.isInteger(form.failureRetryMinutes)) return ElMessage.warning('请填写失败重试分钟数')
  const payload = { ...form, fixedDateFrom: form.windowMode === 'fixed' ? form.fixedDateRange?.[0] : null, fixedDateTo: form.windowMode === 'fixed' ? form.fixedDateRange?.[1] : null }
  if (form.restEvery === 0 && (!Number.isInteger(form.restMinSeconds) || !Number.isInteger(form.restMaxSeconds) || form.restMinSeconds > form.restMaxSeconds)) {
    payload.restMinSeconds = restDefaults.restMinSeconds
    payload.restMaxSeconds = restDefaults.restMaxSeconds
  }
  saving.value = true
  try {
    if (form.id) await apiXiamenTaskUpdate(form.id, payload)
    else await apiXiamenTaskCreate(payload)
    ElMessage.success(form.enabled ? '任务已保存，将按时间执行' : '任务已保存为停用状态，可先执行一次验证')
    dialog.value = false; await load()
  } catch (e) { ElMessage.error(e.message) }
  finally { saving.value = false }
}
async function action(task, kind) {
  if (operating.value) return
  currentAction.value = kind
  try {
    if (kind === 'delete') {
      await ElMessageBox.confirm('删除此厦航任务？运行中的任务会先停止。已经采集的报价和日志会保留。', '删除任务', { type: 'warning' })
      await apiXiamenTaskDelete(task.id)
      if (logTask.value?.id === task.id) drawer.value = false
    } else if (kind === 'restart') {
      await ElMessageBox.confirm('从头重新执行当前任务？运行中的任务会先停止，不沿用断点；将按当前任务的重复采集设置执行。登录和冷却限制仍然生效。', '重新执行', { type: 'warning' })
      const result = await apiXiamenTaskRestart(task.id); ElMessage.success(result.message)
    } else if (kind === 'run') {
      const result = await apiXiamenTaskRun(task.id); ElMessage.success(result.message)
    } else if (kind === 'stop') {
      const result = await apiXiamenTaskStop(task.id); ElMessage.success(result.message)
    } else await apiXiamenTaskToggle(task.id, !task.enabled)
    await load(); emit('refresh')
    if (drawer.value && logTask.value) await showLogs(logTask.value)
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '操作失败') }
  finally { currentAction.value = '' }
}
async function deleteLog(row) {
  if (operating.value) return
  currentAction.value = 'deleteLog'
  try {
    await ElMessageBox.confirm('删除这条执行日志？优惠数据保留；删除最近一次日志会影响断点续跑。', '删除日志', { type: 'warning' })
    const result = await apiXiamenTaskLogDelete(logTask.value.id, row.id)
    ElMessage.success(result.message); await showLogs(logTask.value)
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '删除失败') }
  finally { currentAction.value = '' }
}
async function executeLog(row, kind) {
  if (operating.value) return
  currentAction.value = 'executeLog'
  try {
    const taskId = logTask.value.id
    const { data } = await apiXiamenLogPreview(taskId, row.id, kind)
    if (!data.remaining) return ElMessage.info('此记录没有待完成查询，可以选择重新执行此记录')
    const scope = `${data.routes.map(r => r.dpt + '→' + r.arr).join('、')}，${data.dates[0]} 至 ${data.dates[data.dates.length - 1]}。请求间隔 ${data.minDelaySec}–${data.maxDelaySec} 秒，${restSummary(data)}`
    const note = data.legacy ? '旧记录未保存完整参数：按当前任务配置及原执行日期恢复，不能保证未记录部分与当时完全相同。' : '使用该记录保存的参数，不改变当前任务配置。'
    await ElMessageBox.confirm(`选中：${row.startedAt.replace('T', ' ')}（#${row.id}）。${scope}。${note} 本次待查询 ${data.remaining} 项，保留已完成 ${data.total - data.remaining} 项。重复采集${data.repeatCollection ? '已开启' : '已关闭，复用近 30 天的结果'}。将生成新记录。`, kind === 'resume' ? '从此记录继续' : '重新执行此记录', { type: 'warning', confirmButtonText: '确认执行' })
    const result = await apiXiamenLogExecute(taskId, row.id, { action: kind, allowLegacy: data.legacy })
    ElMessage.success(result.message)
    await load(); await showLogs(logTask.value); emit('refresh')
  } catch (e) { if (e !== 'cancel' && e !== 'close') ElMessage.error(e.message || '执行失败') }
  finally { currentAction.value = '' }
}
async function showLogs(task) {
  if (!drawer.value || logTask.value?.id !== task.id) logPage.value = 1
  logTask.value = task; drawer.value = true
  try { const result = await apiXiamenTaskLogs(task.id, logPage.value); logs.value = result.data; logTotal.value = result.total }
  catch (e) { ElMessage.error(e.message) }
}
let timer
onMounted(() => {
  load()
  timer = setInterval(async () => {
    if (document.hidden) return
    await load(true)
    if (drawer.value && logTask.value) {
      try { const result = await apiXiamenTaskLogs(logTask.value.id, logPage.value); logs.value = result.data; logTotal.value = result.total } catch { /* 下次刷新恢复 */ }
    }
  }, 5000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <div class="toolbar"><div><strong>厦航采集任务</strong><p class="hint">独立调度和日志，只采集限时优惠。航线从已有列表选择，保存为出发/到达快照。</p></div><el-button type="primary" @click="edit()">新建厦航任务</el-button></div>
  <el-table :data="tasks" border v-loading="loading" empty-text="暂无厦航任务，建议先建一条航线、未来 3–7 天的小任务">
    <el-table-column label="任务" min-width="140"><template #default="{ row }">{{ row.name }}<div class="hint">{{ row.repeatCollection ? '重复采集已开启' : '近 30 天去重' }}</div></template></el-table-column>
    <el-table-column label="航线" min-width="160" show-overflow-tooltip><template #default="{ row }">{{ row.routes.map(r => `${r.dpt}→${r.arr}`).join('、') }}</template></el-table-column>
    <el-table-column label="航班日期" min-width="175"><template #default="{ row }">{{ row.windowMode === 'rolling' ? `从 ${row.daysAhead} 天后起，连续 ${row.daysCount} 天` : `${row.fixedDateFrom} 至 ${row.fixedDateTo}` }}</template></el-table-column>
    <el-table-column label="计划 / 间隔" width="175"><template #default="{ row }">每 {{ row.intervalDays }} 天 {{ row.timeOfDay }}<br><span class="hint">请求间隔 {{ row.minDelaySec }}–{{ row.maxDelaySec }} 秒</span><br><span class="hint">{{ restSummary(row) }}</span></template></el-table-column>
    <el-table-column label="状态" width="135">
      <template #default="{ row }">
        <el-tag :type="active(row) || row.retryLogId ? 'warning' : row.enabled ? 'success' : 'info'">{{ active(row) ? names[row.status] : row.retryLogId ? '等待重试' : row.enabled ? '已启用' : '已停用' }}</el-tag>
        <div v-if="row.status === 'stopping'" class="hint">等待当前操作结束</div>
        <div v-else-if="!active(row) && !row.retryLogId && names[row.lastStatus]" class="hint">上次{{ names[row.lastStatus] }}</div>
      </template>
    </el-table-column>
    <el-table-column label="下次执行" width="165"><template #default="{ row }">{{ row.nextRunAt?.replace('T', ' ') || '—' }}<div v-if="row.retryLogId" class="hint">等待续跑记录 #{{ row.retryLogId }}</div></template></el-table-column>
    <el-table-column label="操作" width="300" fixed="right"><template #default="{ row }">
      <el-button v-if="active(row)" link type="danger" :disabled="row.status === 'stopping'" @click="action(row, 'stop')">停止本次</el-button>
      <el-button v-else-if="row.retryLogId" link type="danger" @click="action(row, 'stop')">取消重试</el-button>
      <el-button v-else link type="success" :disabled="operating" @click="action(row, 'run')">执行 / 续跑</el-button>
      <el-button link type="warning" :disabled="operating" @click="action(row, 'restart')">重新执行</el-button>
      <el-button link type="primary" @click="showLogs(row)">进度 / 日志</el-button>
      <el-button link @click="action(row, 'toggle')">{{ row.enabled ? '停用' : '启用' }}</el-button>
      <el-button link :disabled="active(row)" @click="edit(row)">编辑</el-button>
      <el-button link type="danger" :disabled="operating" @click="action(row, 'delete')">删除任务</el-button>
    </template></el-table-column>
  </el-table>
  <el-dialog v-model="dialog" :title="form.id ? '编辑厦航任务' : '新建厦航任务'" width="720px">
    <el-form label-width="115px">
      <el-form-item label="任务名称"><el-input v-model="form.name" maxlength="100" placeholder="例如：上海至墨尔本限时优惠" /></el-form-item>
      <el-form-item label="航线"><RouteSelect v-model="form.routeIds" :routes="props.routes" multiple /><div class="hint">只使用机场三字码；不使用原航线的航班号、舱位或政策参数。需新增航线时前往“航班信息”。</div></el-form-item>
      <el-form-item label="航班日期"><el-radio-group v-model="form.windowMode"><el-radio-button value="rolling">未来 N 天</el-radio-button><el-radio-button value="fixed">固定日期段</el-radio-button></el-radio-group></el-form-item>
      <el-form-item v-if="form.windowMode === 'rolling'" label="日期范围"><div class="inline">从 <el-input-number v-model="form.daysAhead" :min="0" :max="90" style="width:110px" /> 天后起，连续 <el-input-number v-model="form.daysCount" :min="1" :max="30" style="width:110px" /> 天</div><div class="hint">例如从 1 天后起连续 7 天，就是明天至第 7 天；每次执行自动移动窗口。</div></el-form-item>
      <el-form-item v-else label="日期范围"><el-date-picker v-model="form.fixedDateRange" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" /><div class="hint">最多 30 天，已过去的日期自动跳过，整个日期段结束后自动停用。</div></el-form-item>
      <el-form-item label="执行计划"><div class="inline">每 <el-input-number v-model="form.intervalDays" :min="1" :max="30" style="width:110px" /> 天 <el-time-select v-model="form.timeOfDay" start="00:00" end="23:55" step="00:05" style="width:130px" /> 执行（北京时间）</div></el-form-item>
      <el-form-item label="请求间隔"><div class="inline"><el-input-number v-model="form.minDelaySec" :min="0" :max="3600" style="width:130px" /> 至 <el-input-number v-model="form.maxDelaySec" :min="0" :max="3600" style="width:130px" /> 秒</div><div class="hint">首次请求也使用此间隔。两项都填 0 可关闭常规间隔等待。</div></el-form-item>
      <el-form-item label="额外休息">
        <div class="inline">每 <el-input-number v-model="form.restEvery" aria-label="休息频率（请求次数）" :min="0" :max="maxRestValue" :precision="0" style="width:130px" /> 次请求</div>
        <div v-if="form.restEvery > 0" class="inline" style="width:100%;margin-top:8px">休息 <el-input-number v-model="form.restMinSeconds" aria-label="最短休息秒数" :min="0" :max="maxRestValue" :precision="0" style="width:130px" /> 至 <el-input-number v-model="form.restMaxSeconds" aria-label="最长休息秒数" :min="0" :max="maxRestValue" :precision="0" style="width:130px" /> 秒</div>
        <div class="hint">次数填 0 可关闭额外休息。所有厦航任务共用当日请求计数。</div>
      </el-form-item>
      <el-form-item label="重复采集"><el-switch v-model="form.repeatCollection" aria-label="重复采集" /><div class="hint">默认复用近 30 天同渠道、同航线、同航班日期和承运筛选的成功结果，含零优惠。开启后重新查询。</div></el-form-item>
      <el-form-item label="承运筛选"><el-checkbox v-model="form.mfOnly">仅保留每段均由厦航 MF 实际承运的优惠</el-checkbox></el-form-item>
      <el-form-item label="执行量"><el-alert :closable="false" :type="timingError ? 'warning' : 'info'" :title="timingError || `${form.routeIds.length} 条航线 × ${days} 天 = 最多 ${estimate.count} 次请求，约 ${estimate.minutes} 分钟（含休息，不含排队或冷却）`" /><div class="hint">不限制每日及单次任务的查询总数；按间隔串行执行，可随时停止。没有优惠的查询同样计入今日请求次数。</div></el-form-item>
      <el-form-item label="失败后重试"><el-input-number v-model="form.failureRetryMinutes" :min="0" :max="43200" :precision="0" /> 分钟后
        <div class="hint">自动重登后重查同一航线和日期。仍失败时按设定间隔反复重试，成功后继续。填 0 关闭延时重试。</div>
      </el-form-item>
      <el-form-item label="定时启用"><el-switch v-model="form.enabled" /><span class="hint" style="margin-left:12px">默认停用，可先“执行一次”验证后再启用定时。</span></el-form-item>
    </el-form>
    <template #footer><el-button @click="dialog=false">取消</el-button><el-button type="primary" :loading="saving" @click="save">保存任务</el-button></template>
  </el-dialog>
  <el-drawer v-model="drawer" :title="`${logTask?.name || ''} · 进度与日志`" size="75%">
    <div v-if="logTask" class="toolbar">
      <div>
        <el-button type="success" :disabled="operating || active(logTask)" @click="action(logTask, 'run')">自动续跑最近记录</el-button>
        <el-button type="warning" :disabled="operating" :loading="currentAction === 'restart'" @click="action(logTask, 'restart')">重新执行当前任务</el-button>
        <el-button v-if="active(logTask)" :loading="currentAction === 'stop'" :disabled="operating || logTask.status === 'stopping'" @click="action(logTask, 'stop')">停止任务</el-button>
        <el-button type="danger" plain :disabled="operating" @click="action(logTask, 'delete')">删除任务</el-button>
      </div>
    </div>
    <p class="hint">每 5 秒自动刷新。停止后保留已完成数据；请等待当前请求或登录操作结束。</p>
    <el-table :data="logs" row-key="id" border>
      <el-table-column type="expand"><template #default="{ row }">
        <el-table :data="row.detail" size="small">
          <el-table-column label="航线"><template #default="{ row: d }">{{ d.dpt }}→{{ d.arr }}</template></el-table-column>
          <el-table-column prop="flightDate" label="日期" />
          <el-table-column prop="rowCount" label="优惠数" />
          <el-table-column label="来源"><template #default="{ row: d }">{{ detailSource(d) }}</template></el-table-column>
          <el-table-column label="说明" min-width="220"><template #default="{ row: d }">
            <div v-if="d.pageRetryMessage">已自动恢复并查询成功。{{ d.pageRetryMessage }}</div>
            {{ d.error || (d.capturedAt ? '原采集时间 ' + d.capturedAt.replace('T', ' ') : '') || (d.retryCount ? '自动重试 ' + d.retryCount + ' 次后成功' : '') }}
          </template></el-table-column>
        </el-table>
      </template></el-table-column>
      <el-table-column label="开始时间" width="165"><template #default="{ row }">{{ row.startedAt.replace('T',' ') }}</template></el-table-column>
      <el-table-column label="触发" width="100"><template #default="{ row }">{{ ({retry:'失败后重试',restart:'重新执行',manual:'手动',schedule:'定时',resume_log:'指定续跑',rerun_log:'指定重跑'})[row.trigger] || row.trigger }}</template></el-table-column>
      <el-table-column label="状态" width="95"><template #default="{ row }">{{ logTask?.retryLogId === row.id ? '等待重试' : active(row) && logTask?.status === 'stopping' ? names.stopping : names[row.status] || row.status }}</template></el-table-column>
      <el-table-column label="进度" width="90"><template #default="{ row }">{{ row.completed }}/{{ row.total }}</template></el-table-column>
      <el-table-column prop="offerCount" label="优惠数" width="80" />
      <el-table-column prop="message" label="当前进度 / 原因" min-width="220" />
      <el-table-column label="操作" width="240" fixed="right"><template #default="{ row }">
        <template v-if="!active(row)">
          <el-button link type="success" :disabled="operating || active(logTask) || row.completed >= row.total" @click="executeLog(row, 'resume')">从此记录继续</el-button>
          <el-button link type="warning" :disabled="operating || active(logTask)" @click="executeLog(row, 'restart')">重新执行此记录</el-button>
        </template>
        <el-button v-else link type="warning" :disabled="operating || logTask?.status === 'stopping'" @click="action(logTask, 'stop')">停止本次</el-button>
        <el-button link type="danger" :disabled="operating || active(row) || (logTask && active(logTask))" @click="deleteLog(row)">删除记录</el-button>
      </template></el-table-column>
    </el-table>
    <el-pagination v-model:current-page="logPage" :page-size="50" :total="logTotal" layout="total, prev, pager, next" style="margin-top:16px" @current-change="showLogs(logTask)" />
  </el-drawer>
</template>
<style scoped>.toolbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px}.hint{font-size:12px;color:#606266;line-height:1.7;margin:6px 0 0;width:100%}.inline{display:flex;align-items:center;gap:8px;flex-wrap:wrap}</style>
