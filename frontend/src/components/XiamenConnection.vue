<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { apiXiamenSaveSettings, apiXiamenBrowser, apiXiamenBrowserMode, apiXiamenRecover, apiXiamenResetWindow, apiXiamenLoginConfig, apiXiamenLoginTest, apiXiamenLoginSms } from '../api'
import { isAdmin } from '../composables/auth'
const props = defineProps({ state: { type: Object, default: () => ({}) }, endpoint: { type: String, default: 'server' } })
const showHelp = ref(false)
const emit = defineEmits(['saved'])
const form = reactive({ cookie: '', uds: '' })
const saving = ref(false), browser = ref({}), browserBusy = ref(false)
const recovering = ref(false)
const recoveryMessage = ref('')
const loginForm = reactive({ enabled: false, account: '', password: '', consent: false })
const loginMessage = ref('')
const loginResultType = ref('info')
const smsCode = ref(''), smsMessage = ref('')
const queryAvailable = computed(() => browser.value.query?.success && !props.state.blocked && !browser.value.maintenance && !browser.value.lastError && !browserBusy.value)
const loginNotice = computed(() => {
  const type = loginMessage.value ? loginResultType.value
    : ({ failed: 'warning', verified: 'success' }[browser.value.login?.status] || 'info')
  const message = loginMessage.value || browser.value.login?.message
  if (!message || (type === 'success' && browser.value.lastError)) return null
  return { type, message }
})
let refreshTimer, refreshing = false
async function submitSms() {
  if (!/^[0-9]{4,8}$/.test(smsCode.value.trim())) return ElMessage.warning('请输入 4–8 位数字短信验证码')
  browserBusy.value = true; smsMessage.value = '正在提交验证码并验证登录…'
  const code = smsCode.value.trim()
  smsCode.value = ''
  try {
    const result = await apiXiamenLoginSms({ challengeId: browser.value.sms.challengeId, code })
    smsMessage.value = result.message
    await refreshBrowser(false); emit('saved')
  } catch (e) { smsMessage.value = e.message }
  finally { browserBusy.value = false }
}
async function saveLogin(clear = false) {
  browserBusy.value = true; loginMessage.value = ''
  try {
    await apiXiamenLoginConfig({ ...loginForm, clear })
    loginForm.account = ''; loginForm.password = ''; loginForm.consent = false
    await refreshBrowser()
    ElMessage.success(clear ? '已删除保存的账号密码' : '已保存，请点击登录厦航')
  } catch (e) { ElMessage.error(e.message) }
  finally { browserBusy.value = false }
}
async function testLogin() {
  const hasNewCredentials = !!(loginForm.account.trim() || loginForm.password)
  if (hasNewCredentials && !loginForm.consent) return ElMessage.warning('请先确认官网协议及登录授权')
  browserBusy.value = true; loginResultType.value = 'info'
  loginMessage.value = '正在接管浏览器并登录；如有采集请求，先等待它结束。登录不会启动采集。'
  try {
    const result = await apiXiamenLoginTest(hasNewCredentials ? { ...loginForm } : {})
    loginMessage.value = result.message
    loginResultType.value = result.success ? 'success' : 'warning'
    loginForm.account = ''; loginForm.password = ''
    await refreshBrowser(); emit('saved')
  } catch (e) { loginMessage.value = e.message; loginResultType.value = 'error' }
  finally { browserBusy.value = false }
}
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
async function refreshBrowser(syncForm = true) {
  if (!isAdmin() || refreshing) return
  refreshing = true
  try {
    const data = (await apiXiamenBrowser()).data
    if (data.sms?.challengeId !== browser.value.sms?.challengeId) smsCode.value = ''
    browser.value = data
    if (loginResultType.value === 'success' && data.login?.status && data.login.status !== 'verified') loginMessage.value = ''
    if (syncForm) loginForm.enabled = !!browser.value.autoLogin?.enabled
  } catch (e) { if (syncForm) ElMessage.error(e.message) }
  finally { refreshing = false }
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
onMounted(() => {
  refreshBrowser()
  refreshTimer = setInterval(() => { if (!browserBusy.value) refreshBrowser(false) }, 5000)
})
onUnmounted(() => clearInterval(refreshTimer))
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
  <div style="max-width: 900px" :class="{ 'compact': !showHelp }">
    <el-button text type="primary" @click="showHelp = !showHelp">{{ showHelp ? '收起说明' : '操作说明' }}</el-button>
    <div v-if="isAdmin()" style="margin-bottom:20px">
      <el-button type="warning" :loading="recovering" :disabled="state.busy || browserBusy || browser.sms?.waiting" @click="recover">清除错误并恢复</el-button>
      <p class="hint">修复问题、完成登录后，点击恢复可清除解析或网络错误的冷却，并交还浏览器采集。不会自动执行或启用定时任务；航司限流及验证冷却需等待结束。</p>
      <el-alert v-if="recoveryMessage" :title="recoveryMessage" type="success" :closable="false" show-icon />
    </div>
    <div v-if="state.collector === 'browser'">
      <div v-if="isAdmin()" style="margin:20px 0">
        <h3>厦航账号登录</h3>
        <p class="hint">使用下方已保存账号登录；需要短信验证时会显示输入框。</p>
        <el-button type="primary" :loading="browserBusy" :disabled="!browser.available || browser.sms?.waiting" @click="testLogin">{{ state.busy ? '暂停采集并登录厦航' : '登录厦航' }}</el-button>
        <el-button @click="refreshBrowser(false)">刷新登录状态</el-button>
        <p v-if="state.busy" class="hint">登录将暂停正在执行及排队的厦航任务，保留进度，等待当前请求结束后操作浏览器。登录完成后自行恢复任务。</p>
        <el-alert v-if="queryAvailable" title="最近一次官网查询成功，可继续采集" type="success" :closable="false" show-icon />
        <el-alert v-else-if="loginNotice" :title="'最近登录操作：' + loginNotice.message" :type="loginNotice.type" :closable="false" show-icon />
        <p class="hint"><template v-if="browser.login?.verifiedAt">最近验证成功于 {{ new Date(browser.login.verifiedAt * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai' }) }}（北京时间）。</template>任务日志记录当次执行的结果。手动登录成功后，可从暂停的记录继续。</p>
      </div>
      <p class="hint">图形验证请进入登录维护，在{{ endpoint === 'local' ? '本机' : '远程' }}浏览器完成。</p>
      <p v-if="isAdmin()">浏览器：{{ !browser.available ? '未连接' : browser.busy ? '正在采集' : browser.maintenance ? '登录维护中' : '已交还采集' }}</p>
      <el-alert v-if="browser.lastError && browser.lastError !== loginNotice?.message" :title="browser.lastError" type="warning" :closable="false" />
      <div v-if="isAdmin() && browser.sms?.waiting" style="margin:20px 0">
        <el-alert title="等待新设备短信验证：验证码已由厦航发送到绑定手机，请在下方填写" type="warning" :closable="false" show-icon />
        <el-form label-position="top" @submit.prevent="submitSms">
          <el-form-item label="短信验证码">
            <el-input v-model="smsCode" inputmode="numeric" maxlength="8" autocomplete="one-time-code" placeholder="输入手机收到的短信验证码" style="max-width:300px" :disabled="browserBusy" />
          </el-form-item>
          <el-button type="primary" :loading="browserBusy" :disabled="state.busy || browser.busy || browser.sms.attemptsLeft === 0" @click="submitSms">提交验证码并验证登录</el-button>
        </el-form>
        <p class="hint">在当前官网页面提交，不刷新页面，也不会重复发送短信。验证成功后到任务页继续执行；验证码错误或过期请检查提示。本页最多提交三次。</p>
      </div>
      <el-alert v-if="smsMessage" :title="smsMessage" type="info" :closable="false" />
      <div v-if="isAdmin()" style="margin:16px 0">
        <el-button :disabled="state.busy || browserBusy" @click="browserMode(true)">进入登录维护</el-button>
        <el-button type="primary" :disabled="state.busy || browserBusy || browser.sms?.waiting || !browser.available" @click="browserMode(false)">完成登录，交还采集</el-button>
        <el-button @click="refreshBrowser">刷新浏览器状态</el-button>
        <el-button :disabled="state.busy || browserBusy || !browser.available" @click="resetWindow">重置浏览器窗口</el-button>
      </div>
      <p v-if="endpoint === 'server'" class="hint">远程浏览器连接方式见 docs/server-browser.md。手动维护完成后交还采集，再续跑已暂停的任务。</p>
      <p v-else class="hint">在本机专用浏览器完成验证后交还采集，再续跑已暂停的任务。</p>
      <el-collapse v-if="isAdmin()" style="margin-top:24px"><el-collapse-item title="会员账号设置" name="account">
      <el-form label-position="top" @submit.prevent="saveLogin()">
        <h3>会员账号设置</h3>
        <p class="hint">开启后，采集中登录失效会自动重登。临时故障最多再试一次，两次自动登录至少间隔 15 分钟。若密码可能已提交，只复核登录状态。</p>
        <el-form-item label="采集掉线后自动重登"><el-switch v-model="loginForm.enabled" :disabled="browserBusy" /></el-form-item>
        <el-form-item label="白鹭卡号 / 证件号码 / 手机号">
          <el-input v-model="loginForm.account" autocomplete="off" :placeholder="browser.autoLogin?.configured ? `已保存 ${browser.autoLogin.accountHint}；留空保留` : '填写会员登录账号'" />
        </el-form-item>
        <el-form-item label="会员登录密码">
          <el-input v-model="loginForm.password" type="password" show-password autocomplete="new-password" :placeholder="browser.autoLogin?.configured ? '已保存；留空保留，修改账号时须重新填写' : '填写密码'" />
        </el-form-item>
        <el-form-item>
          <el-checkbox v-model="loginForm.consent">我已阅读并同意官网会员手册和隐私通知，授权使用此账号自动登录</el-checkbox>
          <p class="hint"><a href="https://ffp.xiamenair.com/zh-cn/handbook" target="_blank" rel="noopener noreferrer">会员手册</a> · <a href="https://www.xiamenair.com/brandnew_CN/travel-transport-clause.html" target="_blank" rel="noopener noreferrer">隐私通知</a></p>
        </el-form-item>
        <el-button :disabled="state.busy || browserBusy || !browser.available" @click="saveLogin()">保存账号设置</el-button>
        <el-button type="primary" :disabled="browserBusy || browser.sms?.waiting || !browser.available" @click="testLogin">{{ state.busy ? '暂停采集并登录厦航' : '登录厦航' }}</el-button>
        <el-button type="danger" plain :disabled="state.busy || browserBusy" @click="saveLogin(true)">删除已保存账号密码</el-button>
        <p class="hint">密码加密保存。手动登录成功后可续跑已暂停的任务，定时任务需自行启用。</p>
        <el-alert v-if="browser.autoLogin?.needsAttention" :title="browser.autoLogin.message || '请检查会员账号设置和官网验证提示后再登录'" type="warning" :closable="false" />
      </el-form>
      </el-collapse-item></el-collapse>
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
    <el-collapse style="margin-top:24px"><el-collapse-item title="采集规则" name="rules">
    <h3>采集规则</h3>
    <ul class="rules">
      <li>单成人现金报价，只保存明确标注“限时优惠”的整程产品；不把舱位价差当优惠金额。</li>
      <li>任务请求间隔可设为 0 至 3600 秒，默认 30–60 秒，首次查询也按此设置执行。厦航任务和手动查询共用同一队列。</li>
      <li>任务默认每 10 次请求休息 3–5 分钟，可在编辑任务时调整次数、时长或关闭额外休息。触发时按休息和普通请求间隔中较长的时间等待。每日计数包含失败的请求。</li>
      <li>单次手动查询复用近 10 分钟的结果。任务默认复用近 30 天同渠道、同航线、同航班日期和承运筛选的成功结果，可在编辑任务时开启「重复采集」。</li>
      <li>限流或验证要求触发至少 1 小时冷却，并尊重服务器要求的更长等待；会话失效停止采集，更新后手动恢复任务。</li>
      <li>网络或接口错误停止当次任务，冷却 15 分钟；无自动连续重试。这些措施降低请求频率，不能保证不会触发风控。</li>
    </ul>
    </el-collapse-item></el-collapse>
  </div>
</template>
<style scoped>.hint { color: #606266; line-height: 1.8; font-size: 13px; }.compact .hint { display: none; }.rules { color: #606266; line-height: 2; padding-left: 20px; }</style>
