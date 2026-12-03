<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiMiniappSettings, apiMiniappSave, apiMiniappDelete, apiXiamenQuery, apiXiamenRecover } from '../api'
const props = defineProps({ active: Boolean, state: { type: Object, default: () => ({}) } })
const emit = defineEmits(['saved'])
const status = ref({}), busy = ref(false), message = ref('')
const form = reactive({ accessToken: '', uds: '', device: '', userAgent: '', av: '7.0.0', os: 'ios', referer: 'https://servicewechat.com/wxf1c98c0261d2bcf5/775/page-frame.html' })
const query = reactive({ dpt: 'SHA', arr: 'MEL', flightDate: '', mfOnly: true })
async function refresh() { status.value = await apiMiniappSettings() }
async function save() {
  if (['accessToken', 'uds', 'device', 'userAgent'].some(k => !form[k].trim())) return ElMessage.warning('请填写同一次抓包的四项凭据')
  busy.value = true
  try {
    await apiMiniappSave(form)
    for (const k of ['accessToken', 'uds', 'device', 'userAgent']) form[k] = ''
    await refresh(); emit('saved'); ElMessage.success('已保存，请启用小程序采集后试查一条航线')
  } catch (e) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
async function remove() {
  try { await ElMessageBox.confirm('删除已保存的小程序凭据？', '删除凭据', { type: 'warning' }) } catch { return }
  busy.value = true
  try { await apiMiniappDelete(); await refresh(); emit('saved') } catch (e) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
async function test() {
  if (!query.flightDate) return ElMessage.warning('请选择航班日期')
  busy.value = true; message.value = '等待查询间隔，成功后自动保存限时优惠。'
  try { message.value = (await apiXiamenQuery(query)).data.message }
  catch (e) { message.value = e.message }
  finally { busy.value = false; emit('saved') }
}
async function recover() {
  busy.value = true
  try { ElMessage.success((await apiXiamenRecover()).message); emit('saved') }
  catch (e) { ElMessage.error(e.message) }
  finally { busy.value = false }
}
onMounted(() => refresh().catch(e => ElMessage.error(e.message)))
</script>
<template>
  <p class="brief">试验功能：服务器直接查询小程序接口，不弹浏览器。先试查，再运行任务；凭据失效时需重新抓包更新。</p>
  <el-tag :type="status.configured ? 'success' : 'info'">{{ status.configured ? `凭据已保存 ${status.updatedAt || ''}` : '尚未保存凭据' }}</el-tag>
  <el-form label-position="top" class="credentials">
    <el-form-item v-for="key in ['accessToken', 'uds', 'device', 'userAgent']" :key="key" :label="key === 'userAgent' ? 'User-Agent' : key">
      <el-input v-model="form[key]" :type="key === 'userAgent' ? 'text' : 'password'" show-password autocomplete="off" :placeholder="status.configured ? '更新时请重新填写完整四项' : '复制 Reqable 中同一条 shopping 请求的请求头值'" />
    </el-form-item>
    <el-collapse><el-collapse-item title="请求头版本设置" name="headers">
      <el-form-item v-for="key in ['av', 'os', 'referer']" :key="key" :label="key"><el-input v-model="form[key]" /></el-form-item>
    </el-collapse-item></el-collapse>
    <div class="actions">
      <el-button type="primary" :loading="busy" :disabled="state.busy || state.loginBusy" @click="save">保存凭据</el-button>
      <el-button type="danger" plain :disabled="busy || active || state.busy || !status.configured" @click="remove">删除凭据</el-button>
      <el-button v-if="active" :disabled="busy || state.busy" @click="recover">清除错误并恢复</el-button>
    </div>
  </el-form>
  <template v-if="active">
    <h4>试查一条航线</h4>
    <div class="actions">
      <el-input v-model="query.dpt" placeholder="出发三字码" maxlength="3" style="width:130px" />
      <el-input v-model="query.arr" placeholder="到达三字码" maxlength="3" style="width:130px" />
      <el-date-picker v-model="query.flightDate" type="date" value-format="YYYY-MM-DD" placeholder="航班日期" />
      <el-button type="primary" :loading="busy" :disabled="state.busy || state.loginBusy" @click="test">查询并保存</el-button>
    </div>
    <p v-if="message" role="status">{{ message }}</p>
    <p class="brief">成功后可到“厦航采集任务”执行。切换采集端后，建议重新执行任务以验证当前渠道。</p>
  </template>
</template>
<style scoped>
.credentials { max-width: 720px; margin-top: 20px; }
.brief { color: #606266; font-size: 13px; line-height: 1.8; }
.actions { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 18px; }
.actions .el-button { margin-left: 0; }
</style>
