<template>
  <div class="login-page">
    <a-card class="login-card">
      <template #title><h1 class="login-title">访问旅行助手</h1></template>
      <template v-if="sessionUnavailable">
        <a-alert
          class="connection-error"
          data-testid="session-connection-error"
          message="连接失败，暂时无法确认登录状态"
          description="恢复网络或电脑服务后重试，将继续打开原页面。"
          type="error"
          show-icon
        />
        <a-button
          data-testid="retry-session-check"
          type="primary"
          size="large"
          block
          :loading="retryingSession"
          @click="retryOriginalRoute"
        >重试进入原页面</a-button>
      </template>
      <template v-else>
        <a-alert message="请输入此设备部署时设置的共享密码" type="info" show-icon />
        <a-form :model="{ password }" layout="vertical" @finish="submit">
          <a-form-item label="共享密码" name="password" :rules="[{ required: true, message: '请输入密码' }]">
            <a-input-password v-model:value="password" autocomplete="current-password" size="large" />
          </a-form-item>
          <a-button type="primary" html-type="submit" size="large" block :loading="loading">登录</a-button>
        </a-form>
      </template>
    </a-card>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { message } from 'ant-design-vue'
import { login } from '@/services/api'

const password = ref('')
const loading = ref(false)
const retryingSession = ref(false)
const route = useRoute()
const router = useRouter()
const sessionUnavailable = computed(() => route.query.session === 'unavailable')
const redirectTarget = computed(() => typeof route.query.redirect === 'string' && route.query.redirect.startsWith('/')
  ? route.query.redirect : '/')

async function retryOriginalRoute() {
  if (retryingSession.value) return
  retryingSession.value = true
  try { await router.replace(redirectTarget.value) }
  catch { /* Keep the explicit connection error visible if navigation cannot retry. */ }
  finally { retryingSession.value = false }
}

async function submit() {
  loading.value = true
  try {
    await login(password.value)
    await router.replace(redirectTarget.value)
  } catch (error) { message.error(error instanceof Error ? error.message : '登录失败') }
  finally { loading.value = false }
}
</script>

<style scoped>
.login-page { min-height: calc(100vh - 180px); display: grid; place-items: center; padding: 24px; }
.login-card { width: min(100%, 420px); }
.ant-alert { margin-bottom: 20px; }
.connection-error { margin-bottom: 20px; }
.login-title { margin: 0; font-size: 20px; }
.login-card :deep(.ant-input-affix-wrapper),
.login-card :deep(button[type="submit"]) { min-height: 44px; }
</style>
