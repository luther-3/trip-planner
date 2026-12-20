<template>
  <main class="hotel-page">
    <header><div><p class="eyebrow">独立酒店决策工作区</p><h1>挑选酒店</h1><p>先固定行程版本与搜索条件，再导入同条件 OTA 报价。</p></div><router-link :to="`/trips/${tripId}`">返回行程</router-link></header>
    <a-alert v-if="error" type="error" show-icon :message="error" closable @close="error=''" />
    <a-card v-if="!session" title="1. 固定搜索条件"><HotelSearchContextForm v-if="context" :initial="context" :busy="busy" @submit="start" /></a-card>
    <template v-else>
      <a-card title="搜索状态"><a-tag :color="statusColor">{{ session.status }}</a-tag><span class="status-text">固定版本 {{ session.trip_version_id }}</span><a-button v-if="polling" @click="stopSession">取消</a-button></a-card>
      <a-card title="2. 接受推荐区域">
        <p v-if="!session.recommended_areas.length">区域尚未就绪；可以稍后刷新，或在创建决策时提供自定义区域。</p>
        <div class="areas"><RecommendedAreaCard v-for="area in session.recommended_areas" :key="area.id" :area="area" :accepted="accepted.has(area.id)" @toggle="toggleArea" /></div>
        <p v-if="session.discovered_hotels.length">高德待查询酒店 {{ session.discovered_hotels.length }} 家；它们没有价格快照，不会直接进入正式结果。</p>
      </a-card>
      <a-card title="3. 列表召回与少量详情补证"><HotelListUploadPanel v-if="listContext" :session-id="session.id" :context="listContext" @created="openBatch" /></a-card>
      <a-card title="兼容入口：直接导入完整详情报价"><HotelImportPanel :session-id="session.id" :image-enabled="!!session.capabilities?.image_import" @created="openImport" /></a-card>
      <a-card v-if="confirmedImports.length" title="4. 运行确定性决策">
        <p>已确认 {{ confirmedImports.length }} 批报价。排序严格执行预算、快照、物业、路线和地铁步行硬门。</p>
        <a-button type="primary" size="large" :loading="busy" @click="decide">生成酒店候选</a-button>
      </a-card>
    </template>
  </main>
</template>
<script setup lang="ts">
import{computed,onBeforeUnmount,onMounted,ref}from'vue';import{useRoute,useRouter}from'vue-router';import{message}from'ant-design-vue';import HotelSearchContextForm from '@/components/hotels/HotelSearchContextForm.vue';import RecommendedAreaCard from '@/components/hotels/RecommendedAreaCard.vue';import HotelImportPanel from '@/components/hotels/HotelImportPanel.vue';import HotelListUploadPanel from '@/components/hotels/HotelListUploadPanel.vue';import{cancelHotelSession,createHotelDecision,createHotelSession,getHotelSession,getSavedTrip}from'@/services/api';import type{HotelListQueryContext,HotelSearchContext,HotelSession}from'@/types/hotels';import{createIdempotencyKey}from'@/utils/idempotency'
const route=useRoute(),router=useRouter(),tripId=String(route.params.tripId),context=ref<HotelSearchContext>(),session=ref<HotelSession>(),busy=ref(false),error=ref(''),accepted=ref(new Set<string>()),timer=ref<number>(),confirmedImports=ref<string[]>([]);const polling=computed(()=>!!session.value&&['queued','discovering'].includes(session.value.status));const statusColor=computed(()=>session.value?.status==='ready'?'green':session.value?.status==='failed'?'red':'blue');const listContext=computed<HotelListQueryContext|undefined>(()=>session.value?{check_in_date:session.value.context.check_in_date,check_out_date:session.value.context.check_out_date,adults:session.value.context.adults,children:session.value.context.children,rooms:session.value.context.rooms,currency:'CNY',max_total_price_minor:session.value.context.max_total_price_minor,transportation:session.value.context.transportation,accepted_area_ids:[...accepted.value],sort_label:'用户确认的 OTA 排序',filter_claims:{}}:undefined)
onMounted(async()=>{try{const trip=await getSavedTrip(tripId);context.value={check_in_date:trip.start_date,check_out_date:trip.end_date,adults:2,children:0,rooms:1,currency:'CNY',max_total_price_minor:200000,transportation:'public_transit',center_preference:true};if(route.query.session)await load(String(route.query.session))}catch(e){error.value=e instanceof Error?e.message:'读取失败'}});onBeforeUnmount(()=>clear());
function clear(){if(timer.value)window.clearTimeout(timer.value)}async function load(id:string){clear();session.value=await getHotelSession(id);if(['queued','discovering'].includes(session.value.status))timer.value=window.setTimeout(()=>load(id).catch(show),1500)}function show(e:unknown){error.value=e instanceof Error?e.message:'操作失败'}
async function start(value:HotelSearchContext){busy.value=true;try{const r=await createHotelSession(tripId,value,createIdempotencyKey('hotel-session'));await router.replace({query:{session:r.session_id}});await load(r.session_id)}catch(e){show(e)}finally{busy.value=false}}
function toggleArea(id:string){const next=new Set(accepted.value);next.has(id)?next.delete(id):next.add(id);accepted.value=next}
async function stopSession(){if(session.value){await cancelHotelSession(session.value.id);await load(session.value.id)}}
async function openImport(id:string){await router.push(`/hotel-imports/${id}/review`)}
async function openBatch(id:string){await router.push(`/hotel-list-batches/${id}`)}
async function decide(){if(!session.value)return;busy.value=true;try{const r=await createHotelDecision(session.value.id,{confirmed_import_ids:confirmedImports.value,accepted_area_ids:[...accepted.value],area_overrides:[],include_departure_calculation:false},createIdempotencyKey('hotel-decision'));await router.push(`/trips/${tripId}/hotels/decisions/${r.decision_id}`)}catch(e){show(e);message.error(error.value)}finally{busy.value=false}}
</script>
<style scoped>.hotel-page{max-width:1100px;margin:auto;display:grid;gap:18px}.hotel-page>header{display:flex;justify-content:space-between;gap:16px;align-items:start}.eyebrow{color:#1677ff;font-weight:700;margin:0}h1{margin:4px 0}.areas{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.status-text{margin:0 12px}@media(max-width:600px){.hotel-page>header{display:block}.areas{grid-template-columns:1fr}}
</style>
