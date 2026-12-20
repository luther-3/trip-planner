<template>
  <div id="app">
    <a-layout class="app-layout">
      <a-layout-header v-if="!isMobileShell" class="app-header">
        <router-link class="app-title" to="/" aria-label="行旅计划首页">
          <span class="brand-seal" aria-hidden="true">行</span>
          <span>行旅计划</span>
        </router-link>
        <nav class="app-nav" aria-label="主要导航">
          <router-link to="/">行程规划</router-link>
          <router-link to="/knowledge">知识收件箱</router-link>
          <router-link to="/hotel-reviews">酒店审核</router-link>
          <button
            v-if="showWebLogout"
            class="logout-action"
            type="button"
            data-testid="logout-web-session"
            :disabled="logoutPending"
            @click="logoutFromWeb"
          >
            {{ logoutPending ? '正在退出…' : '退出网页登录' }}
          </button>
        </nav>
      </a-layout-header>
      <div v-if="logoutError && !isMobileShell" class="logout-error" role="alert" data-testid="logout-error">
        {{ logoutError }}
      </div>
      <a-layout-content :class="['app-content', { 'app-content-mobile': isMobileShell }]">
        <router-view />
      </a-layout-content>
      <a-layout-footer v-if="!isMobileShell" class="app-footer">
        <span>行旅计划</span>
        <span class="footer-divider" aria-hidden="true"></span>
        <span>把想去的地方，排成一段好走的旅程</span>
      </a-layout-footer>
    </a-layout>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { logout } from './services/api'

const route = useRoute()
const router = useRouter()
const isMobileShell = computed(() => route.meta.mobileShell === true)
const isPublicRoute = computed(() => route.meta.public === true)
const showWebLogout = computed(() => !isMobileShell.value && !isPublicRoute.value)
const logoutPending = ref(false)
const logoutError = ref('')

async function logoutFromWeb(): Promise<void> {
  if (logoutPending.value) return
  logoutPending.value = true
  logoutError.value = ''
  try {
    await logout()
  } catch {
    logoutError.value = '退出失败：网页端未确认退出；当前状态未知，请重试或重新打开受保护页面核对。'
    logoutPending.value = false
    return
  }

  try {
    await router.replace('/login')
  } catch {
    logoutError.value = '网页退出已确认，但未能跳转到登录页；重新打开受保护页面会再次核对登录状态。'
  } finally {
    logoutPending.value = false
  }
}
</script>

<style>
#app {
  min-height: 100%;
}
html, body { min-height: 100%; margin: 0; }
:root {
  color: #1f2a26;
  background: #f6f1e8;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
  --journey-paper: #f6f1e8;
  --journey-paper-deep: #eee5d8;
  --journey-ink: #1f2a26;
  --journey-muted: #6f766f;
  --journey-green: #3f665a;
  --journey-green-dark: #29483f;
  --journey-terracotta: #c7774a;
  --journey-sand: #d8cbb8;
  --journey-card: rgba(255, 253, 248, .92);
  --journey-serif: "Songti SC", "STSong", "SimSun", serif;
  --journey-radius: 18px;
  --journey-shadow: 0 14px 34px rgba(49, 61, 54, .08);
}
body { color: var(--journey-ink); background: var(--journey-paper); }
.app-layout { min-height: 100vh; background: var(--journey-paper) !important; }
.app-header {
  position: sticky; top: 0; z-index: 100;
  height: 68px; padding: 0 clamp(18px, 4vw, 56px);
  display: flex; align-items: center; justify-content: space-between; gap: 24px;
  background: rgba(246, 241, 232, .94) !important;
  border-bottom: 1px solid rgba(128, 111, 89, .18);
  backdrop-filter: blur(14px);
}
.app-title {
  display: inline-flex; align-items: center; gap: 10px;
  color: var(--journey-ink) !important; font: 700 23px/1 var(--journey-serif);
  letter-spacing: .08em; white-space: nowrap;
}
.brand-seal {
  display: grid; place-items: center; width: 30px; height: 30px;
  border-radius: 9px; color: #fff; background: var(--journey-terracotta);
  font: 700 16px/1 var(--journey-serif); letter-spacing: 0;
}
.app-nav { display: flex; align-items: center; gap: 6px; }
.app-nav a {
  min-height: 40px; padding: 0 14px; display: inline-flex; align-items: center;
  border-radius: 12px; color: #59635e; white-space: nowrap; font-size: 14px; line-height: 1;
}
.app-nav a:hover { color: var(--journey-green-dark); background: rgba(63, 102, 90, .07); }
.app-nav a.router-link-active { color: #fff; background: var(--journey-green); font-weight: 650; }
.logout-action {
  min-height: 44px; padding: 0 14px; border: 0; border-radius: 12px;
  color: #59635e; background: transparent; font: inherit; font-size: 14px; white-space: nowrap;
}
.logout-action:hover:not(:disabled) { color: #8c4334; background: rgba(199, 119, 74, .08); }
.logout-action:disabled { opacity: .58; cursor: wait; }
.logout-error { margin: 12px clamp(12px, 3vw, 34px) 0; padding: 10px 12px; border-radius: 11px; color: #8c4334; background: #fbede8; font-size: 13px; line-height: 1.5; }
.app-content { min-height: calc(100vh - 136px); padding: clamp(14px, 2.6vw, 34px); }
.app-content-mobile { min-height: 100vh; padding: 0; }
.app-footer {
  display: flex; justify-content: center; align-items: center; gap: 12px;
  padding: 22px !important; color: #7d7c73; background: transparent !important;
  font-size: 13px; text-align: center;
}
.footer-divider { width: 28px; height: 1px; background: var(--journey-sand); }

button, a, input, textarea, .ant-select-selector, .ant-picker { -webkit-tap-highlight-color: transparent; }
.ant-btn-primary {
  background: var(--journey-green) !important; border-color: var(--journey-green) !important;
  box-shadow: none !important;
}
.ant-btn-primary:hover { background: var(--journey-green-dark) !important; border-color: var(--journey-green-dark) !important; }
.ant-card { border-color: rgba(128, 111, 89, .18) !important; }
.ant-input:focus, .ant-input-focused, .ant-picker-focused, .ant-select-focused .ant-select-selector {
  border-color: var(--journey-green) !important;
  box-shadow: 0 0 0 3px rgba(63, 102, 90, .10) !important;
}
@media (max-width: 480px) {
  .app-header {
    height: auto; min-height: 104px; padding: 10px 8px; gap: 6px;
    flex-wrap: wrap; justify-content: center; line-height: normal;
  }
  .app-title { width: 100%; justify-content: center; }
  .app-title { font-size: 18px; letter-spacing: .04em; }
  .brand-seal { width: 27px; height: 27px; border-radius: 8px; font-size: 14px; }
  .app-nav { width: 100%; justify-content: center; gap: 2px; }
  .app-nav a { min-height: 40px; padding: 0 8px; font-size: 12px; }
  .logout-action { min-height: 44px; padding: 0 8px; font-size: 12px; }
  .app-content { padding: 10px 8px 22px; }
  .app-footer { flex-direction: column; gap: 7px; padding: 18px 10px !important; font-size: 12px; }
  .footer-divider { width: 36px; }
}
</style>

