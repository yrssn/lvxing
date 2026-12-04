
<script setup>
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import XiamenConnection from './XiamenConnection.vue'
import XiamenMiniapp from './XiamenMiniapp.vue'
import { apiLocalBrowserSettings, apiLocalBrowserPair, apiLocalBrowserMode } from '../api'
import { isAdmin } from '../composables/auth'
const props = defineProps({ state: { type: Object, default: () => ({}) } })
const emit = defineEmits(['saved'])
const tab = ref('server'), connection = ref({ mode: 'server', online: false }), busy = ref(false)
const pairKey = ref(''), error = ref(''), loaded = ref(false)
let timer, refreshing = false
watch(() => props.state.browserEndpoint, (value) => {
  if (!isAdmin() && value) { connection.value.mode = value; tab.value = value }
}, { immediate: true })
async function refresh() {
  if (!isAdmin() || refreshing) return
  refreshing = true
  try {
    connection.value = await apiLocalBrowserSettings()
    if (!loaded.value) tab.value = connection.value.mode
    loaded.value = true; error.value = ''
  } catch (e) { error.value = e.message }
  finally { refreshing = false }
}
async function pair() {
  if (connection.value.paired) {
    try { await ElMessageBox.confirm('重新生成后，原本地端需使用新密钥连接。', '重新配对', { type: 'warning' }) }
    catch { return }
  }
  busy.value = true
  try { pairKey.value = (await apiLocalBrowserPair()).key; await refresh() }
  catch (e) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
async function activate(mode) {
  busy.value = true
  try {
    await apiLocalBrowserMode(mode)
    await refresh(); emit('saved')
    ElMessage.success('已切换采集端，请先试查再执行任务')
  } catch (e) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
onMounted(() => { refresh(); timer = setInterval(refresh, 5000) })
onUnmounted(() => clearInterval(timer))
</script>
<template>
  <el-alert v-if="error" :title="error" type="error" :closable="false" />
  <el-tabs v-model="tab">
    <el-tab-pane v-for="endpoint in ['server', 'local']" :key="endpoint" :name="endpoint" :label="endpoint === 'server' ? '服务器采集' : '本地采集'">
      <div class="connection-bar">
        <el-tag :type="connection.mode === endpoint ? 'success' : 'info'">{{ connection.mode === endpoint ? '当前采集端' : '未启用' }}</el-tag>
        <el-tag v-if="endpoint === 'local'" :type="connection.online ? 'success' : 'warning'">{{ connection.online ? '本机已连接' : '本机离线' }}</el-tag>
        <el-button v-if="isAdmin() && connection.mode !== endpoint" type="primary" :loading="busy" :disabled="!loaded || state.busy || state.loginBusy || (endpoint === 'local' && !connection.online)" @click="activate(endpoint)">启用{{ endpoint === 'local' ? '本地' : '服务器' }}采集</el-button>
      </div>
      <template v-if="endpoint === 'local' && isAdmin()">
        <p v-if="connection.paired && !connection.online && !pairKey" class="brief">本机离线。用原电脑连接同一服务器，已保存的密钥可留空。换电脑、密钥丢失或失效时可重新生成。</p>
        <p v-else-if="!pairKey" class="brief">本机浏览器查询，结果自动上传服务器。采集期间请保持本机程序运行。</p>
        <el-button :loading="busy" :disabled="!loaded" @click="pair">{{ connection.paired ? '重新生成连接密钥' : '生成连接密钥' }}</el-button>
        <el-input v-if="pairKey" v-model="pairKey" type="password" show-password readonly class="pair-key" />
        <p v-if="pairKey" class="brief">密钥仅本次显示。将它填入本机采集程序的“连接密钥”，然后连接。</p>
        <details class="help">
          <summary>首次连接说明</summary>
          <p>打开「厦航采集助手」，填系统 HTTPS 网址或点「连接服务器（SSH）」。在「本机采集」填入密钥并连接，看到「本机已连接」后启用本地采集。</p>
          <p>使用脚本时，在项目目录运行以下命令（需要 Python 3.11 或更新版本）。</p>
          <code>powershell -NoProfile -ExecutionPolicy Bypass -File .\start-local-browser.ps1</code>
        </details>
      </template>
      <XiamenConnection v-if="connection.mode === endpoint && tab === endpoint && (loaded || !isAdmin())" :key="endpoint" :endpoint="endpoint" :state="state" @saved="emit('saved')" />
      <p v-else class="brief">启用后可管理此端的登录及浏览器；原有任务和数据保留。</p>
    </el-tab-pane>
    <el-tab-pane name="miniapp" label="小程序采集（试验）">
      <div class="connection-bar">
        <el-tag :type="connection.mode === 'miniapp' ? 'success' : 'info'">{{ connection.mode === 'miniapp' ? '当前采集端' : '未启用' }}</el-tag>
        <el-button v-if="isAdmin() && connection.mode !== 'miniapp'" type="primary" :loading="busy" :disabled="!loaded || state.busy || state.loginBusy" @click="activate('miniapp')">启用小程序采集</el-button>
      </div>
      <XiamenMiniapp v-if="isAdmin() && tab === 'miniapp'" :active="connection.mode === 'miniapp'" :state="state" @saved="refresh(); emit('saved')" />
      <p v-else-if="!isAdmin()" class="brief">请联系管理员配置小程序凭据。</p>
    </el-tab-pane>
  </el-tabs>
</template>
<style scoped>
.connection-bar { display: flex; gap: 12px; align-items: center; margin: 0 0 20px; }
.brief, .help { color: #606266; font-size: 13px; margin: 16px 0; line-height: 1.8; }
.help summary { cursor: pointer; color: #409eff; }
.pair-key { display: block; max-width: 560px; margin: 12px 0; }
</style>
