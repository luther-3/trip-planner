<template>
  <article class="candidate">
    <header><span class="slot">{{ slotLabel }}</span><strong>{{ name }}</strong></header>
    <div class="metrics"><span>新酒店：{{ candidate.newness_tier===0?'已验证':'未进入新酒店层' }}</span><span>地铁步行：{{ value(candidate.metro_entrance_walk_meters,'m') }}</span><span>全程通勤：{{ minutes(candidate.total_commute_seconds) }}</span><span>最差日：{{ minutes(candidate.worst_day_commute_seconds) }}</span><span>价格：{{ price }}</span></div>
    <p v-if="candidate.maturity_risk" class="risk">新开不足 90 天，存在运营磨合风险</p>
    <p>{{ candidate.explanation }}</p>
  </article>
</template>
<script setup lang="ts">
import { computed } from 'vue';import type{HotelDecisionCandidate}from '@/types/hotels'
const props=defineProps<{candidate:HotelDecisionCandidate}>();const slotLabel=computed(()=>({strict_1:'按优先级排名第一',strict_2:'严格候选二',alternative:'差异候选',unselected:'未选候选'}[props.candidate.candidate_slot]));const name=computed(()=>String((props.candidate as any).hotel_name||(props.candidate.fixed_facts as any).hotel_name||`酒店 ${props.candidate.property_id.slice(0,8)}`));const price=computed(()=>props.candidate.normalized_total_price_minor==null?'未知':`¥${(props.candidate.normalized_total_price_minor/100).toFixed(0)}`);const value=(v?:number,u='')=>v==null?'未知':`${v}${u}`;const minutes=(v?:number)=>v==null?'未知':`${Math.round(v/60)} 分钟`
</script>
<style scoped>.candidate{border:1px solid #d9d9d9;border-radius:12px;padding:16px;background:white}header{display:flex;gap:10px;align-items:center}.slot{background:#e6f4ff;color:#0958d9;padding:3px 8px;border-radius:10px}.metrics{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:14px 0}.risk{color:#ad6800}@media(max-width:420px){.metrics{grid-template-columns:1fr}}</style>
