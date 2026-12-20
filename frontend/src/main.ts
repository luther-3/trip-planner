import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import { Capacitor } from '@capacitor/core'
import Antd from 'ant-design-vue'
import 'ant-design-vue/dist/reset.css'
import App from './App.vue'
import Home from './views/Home.vue'
import Login from './views/Login.vue'
import { hasSession } from './services/api'

const Result = () => import('./views/Result.vue')
const Knowledge = () => import('./views/Knowledge.vue')
const KnowledgeDetail = () => import('./views/KnowledgeDetail.vue')
const KnowledgeReviews = () => import('./views/KnowledgeReviews.vue')
const KnowledgeRecycleBin = () => import('./views/KnowledgeRecycleBin.vue')
const AuditDetail = () => import('./views/AuditDetail.vue')
const HotelWorkspace = () => import('./views/HotelWorkspace.vue')
const HotelImportReview = () => import('./views/HotelImportReview.vue')
const HotelDecisionDetail = () => import('./views/HotelDecisionDetail.vue')
const HotelReviews = () => import('./views/HotelReviews.vue')
const HotelListBatch = () => import('./views/HotelListBatch.vue')
const HotelShortlist = () => import('./views/HotelShortlist.vue')
const HotelThinFlow = () => import('./views/HotelThinFlow.vue')
const ReadinessList = () => import('./views/ReadinessList.vue')
const RestaurantPlan = () => import('./views/RestaurantPlan.vue')
const TicketReadiness = () => import('./views/TicketReadiness.vue')
const MobileHome = () => import('./views/MobileHome.vue')
const MobileInbox = () => import('./views/MobileInbox.vue')
const MobileTripDetail = () => import('./views/MobileTripDetail.vue')
const MobileBackup = () => import('./views/MobileBackup.vue')

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', name: 'Home', component: Home },
    { path: '/mobile', name: 'MobileHome', component: MobileHome, meta: { public: true, mobileShell: true } },
    { path: '/mobile/inbox', name: 'MobileInbox', component: MobileInbox, meta: { public: true, mobileShell: true } },
    { path: '/mobile/trips/:serverId/:tripId', name: 'MobileTripDetail', component: MobileTripDetail, meta: { public: true, mobileShell: true } },
    { path: '/mobile/backup', name: 'MobileBackup', component: MobileBackup, meta: { public: true, mobileShell: true } },
    { path: '/login', name: 'Login', component: Login, meta: { public: true } },
    { path: '/trips/:tripId', name: 'SavedTrip', component: Result },
    { path: '/trips/:tripId/audits/:auditId', name: 'AuditDetail', component: AuditDetail },
    { path: '/trips/:tripId/readiness', name: 'ReadinessList', component: ReadinessList },
    { path: '/trips/:tripId/restaurants', name: 'RestaurantPlan', component: RestaurantPlan },
    { path: '/trips/:tripId/tickets', name: 'TicketReadiness', component: TicketReadiness },
    { path: '/trips/:tripId/hotels', name: 'HotelWorkspace', component: HotelWorkspace },
    { path: '/hotel-imports/:importId/review', name: 'HotelImportReview', component: HotelImportReview },
    { path: '/trips/:tripId/hotels/decisions/:decisionId', name: 'HotelDecisionDetail', component: HotelDecisionDetail },
    { path: '/hotel-reviews', name: 'HotelReviews', component: HotelReviews },
    { path: '/hotel-list-batches/:batchId', name: 'HotelListBatch', component: HotelListBatch },
    { path: '/hotel-shortlists/:shortlistId', name: 'HotelShortlist', component: HotelShortlist },
    { path: '/hotel-flow/:sessionId', name: 'HotelThinFlow', component: HotelThinFlow },
    { path: '/result', name: 'LegacyResult', component: Result },
    { path: '/knowledge', name: 'Knowledge', component: Knowledge },
    { path: '/knowledge/reviews', name: 'KnowledgeReviews', component: KnowledgeReviews },
    { path: '/knowledge/recycle-bin', name: 'KnowledgeRecycleBin', component: KnowledgeRecycleBin },
    { path: '/knowledge/:itemId', name: 'KnowledgeDetail', component: KnowledgeDetail }
  ]
})

router.beforeEach(async to => {
  // A pending cross-store restore is a device-local lock. Probe the durable
  // journal before every mobile route; unreadable state fails closed so no
  // ordinary page can mistake it for an empty device.
  const leavingOrEnteringMobileShell = to.meta.mobileShell || router.currentRoute.value.meta.mobileShell || Capacitor.isNativePlatform()
  if (leavingOrEnteringMobileShell && to.name !== 'MobileBackup') {
    try {
      const { personalBackupService } = await import('./mobile/backup-service')
      const state = await personalBackupService.getState()
      if (state.pending || state.restoring || state.recovery_required) {
        return { name: 'MobileBackup', query: { resume: '1' }, replace: true }
      }
    } catch {
      return { name: 'MobileBackup', query: { state: 'unavailable' }, replace: true }
    }
  }
  // The native bundle always opens its local companion screen, even offline.
  // Do this before hasSession() so no auth or health request is required at boot.
  if (Capacitor.isNativePlatform()) {
    if (to.meta.mobileShell) return true
    return { path: '/mobile', replace: true }
  }
  if (to.meta.public) return true
  let authenticated: boolean
  try {
    authenticated = await hasSession()
  } catch {
    return { path: '/login', query: { redirect: to.fullPath, session: 'unavailable' }, replace: true }
  }
  if (authenticated) return true
  return { path: '/login', query: { redirect: to.fullPath }, replace: true }
})

window.addEventListener('auth-required', () => {
  if (router.currentRoute.value.meta.mobileShell) return
  if (router.currentRoute.value.path !== '/login') {
    void router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } })
  }
})

createApp(App).use(router).use(Antd).mount('#app')
