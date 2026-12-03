<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { apiXiamenSaveSettings, apiXiamenBrowser, apiXiamenBrowserMode, apiXiamenRecover, apiXiamenResetWindow } from '../api'
import { isAdmin } from '../composables/auth'
defineProps({ state: { type: Object, default: () => ({}) } })
const emit = defineEmits(['saved'])
const form = reactive({ cookie: '', uds: '' })
const saving = ref(false), browser = ref({}), browserBusy = ref(false)
const recovering = ref(false)
const recoveryMessage = ref('')
async function resetWindow() {
  browserBusy.value = true
  try { ElMessage.success((await apiXiamenResetWindow()).message) }
  catch (e) { ElMessage.error(e.message) }
  finally { browserBusy.value = false }
}
async function recover() {
  recovering.value = true; recoveryMessage.value = ''
  try {
    const result = await apiXiamenRecover()
    recoveryMessage.value = result.message
    await refreshBrowser(); emit('saved')
    ElMessage.success('已恢复查询，可执行一次验证')
  } catch (e) { ElMessage.error(e.message) }
  finally { recovering.value = false }
}
async function refreshBrowser() {
  if (!isAdmin()) return
  try { browser.value = (await apiXiamenBrowser()).data } catch (e) { ElMessage.error(e.message) }
}
async function browserMode(maintenance) {
  browserBusy.value = true
  try {
    await apiXiamenBrowserMode(maintenance)
    await refreshBrowser(); emit('saved')
    ElMessage.success(maintenance ? '已进入登录维护模式' : '已交还自动采集，请执行一次任务验证会话')
  } catch (e) { ElMessage.error(e.message) }
  finally { browserBusy.value = false }
}
onMounted(refreshBrowser)
async function save() {
  if (!form.cookie.trim() || !form.uds.trim()) return ElMessage.warning('请同时填写 Cookie 和 uds')
  saving.value = true
  try {
    await apiXiamenSaveSettings(form)
    form.cookie = ''; form.uds = ''
    ElMessage.success('厦航会话已更新，未发送查询请求')
    emit('saved')
  } catch (e) { ElMessage.error(e.message) }
  finally { saving.value = false }
}
</script>

<template>
  <div style="max-width: 900px">
    <div v-if="isAdmin()" style="margin-bottom:20px">
      <el-button type="warning" :loading="recovering" :disabled="state.busy || browserBusy" @click="recover">清除错误并恢复</el-button>
      <p class="hint">修复问题、完成登录后，点击恢复可清除解析或网络错误的冷却，并交还浏览器采集。不会自动执行或启用定时任务；航司限流及验证冷却需等待结束。</p>
      <el-alert v-if="recoveryMessage" :title="recoveryMessage" type="success" :closable="false" show-icon />
    </div>
    <div v-if="state.collector === 'browser'">
      <el-alert title="服务器浏览器模式：由官网生成请求凭据，无需粘贴 Cookie 和 uds。" type="info" :closable="false" />
      <p>先进入维护模式，通过 SSH 隧道打开远程浏览器，完成登录或验证码后交还自动采集。交还不代表登录已验证，请执行一次任务确认。</p>
      <p v-if="isAdmin()">浏览器：{{ !browser.available ? '未连接' : browser.busy ? '正在采集' : browser.maintenance ? '登录维护中' : '已交还采集' }}</p>
      <el-alert v-if="browser.lastError" :title="browser.lastError" type="warning" :closable="false" />
      <div v-if="isAdmin()" style="margin:16px 0">
        <el-button :disabled="state.busy || browserBusy" @click="browserMode(true)">进入登录维护</el-button>
        <el-button type="primary" :disabled="state.busy || browserBusy || !browser.available" @click="browserMode(false)">完成登录，交还采集</el-button>
        <el-button @click="refreshBrowser">刷新浏览器状态</el-button>
        <el-button :disabled="state.busy || browserBusy || !browser.available" @click="resetWindow">重置浏览器窗口</el-button>
      </div>
      <p class="hint">远程浏览器默认只在服务器 127.0.0.1:6080 开放；连接方式见仓库 docs/server-browser.md。登录后需手动恢复已停用的定时任务。</p>
    </div>
    <template v-else>
    <el-alert :type="state.configured ? 'success' : 'warning'" :closable="false" show-icon
      :title="state.configured ? `已配置厦航会话 · 更新于 ${state.updatedAt?.replace('T', ' ')}` : '尚未配置厦航会话'" />
    <p class="hint">从厦航航班查询的同一条 shopping 请求中复制 Cookie 和 uds。两者独立于九旅行 Cookie；保存不会发送请求，也不会清除当天请求计数或冷却时间。保存后不回显凭据。</p>
    <el-form v-if="isAdmin()" label-position="top" @submit.prevent="save">
      <el-form-item label="厦航 Cookie"><el-input v-model="form.cookie" type="textarea" :rows="4" placeholder="粘贴完整 Cookie；更新时填写新值" /></el-form-item>
      <el-form-item label="uds 请求头"><el-input v-model="form.uds" type="password" show-password autocomplete="off" placeholder="粘贴同一请求的 uds 值" /></el-form-item>
      <el-button type="primary" :loading="saving" :disabled="state.busy" @click="save">保存厦航会话</el-button>
      <span v-if="state.busy" class="hint"> 请先停止任务，等待当前查询结束。</span>
    </el-form>
    <el-alert v-else title="请联系管理员更新厦航会话" type="info" :closable="false" />
    </template>
    <el-divider />
    <h3>采集规则</h3>
    <ul class="rules">
      <li>单成人现金报价，只保存明确标注“限时优惠”的整程产品；不把舱位价差当优惠金额。</li>
      <li>首次查询也等待。默认每次间隔 30–60 秒，可在任务中延长；所有厦航任务和手动查询共用单一队列。</li>
      <li>每 10 次请求额外休息 3–5 分钟；每日请求数量不限，失败请求也计数，重启不重置当日统计。</li>
      <li>同航线、同日期、同承运筛选的成功结果在 10 分钟内复用，减少重复请求。</li>
      <li>限流或验证要求触发至少 1 小时冷却，并尊重服务器要求的更长等待；会话失效停止采集，更新后手动恢复任务。</li>
      <li>网络或接口错误停止当次任务，冷却 15 分钟；无自动连续重试。这些措施降低请求频率，不能保证不会触发风控。</li>
    </ul>
  </div>
</template>
<style scoped>.hint { color: #606266; line-height: 1.8; font-size: 13px; }.rules { color: #606266; line-height: 2; padding-left: 20px; }</style>
