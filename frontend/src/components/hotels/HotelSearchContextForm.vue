<template>
  <form class="context-form" @submit.prevent="$emit('submit', model)">
    <label>入住日期<input v-model="model.check_in_date" type="date" required /></label>
    <label>退房日期<input v-model="model.check_out_date" type="date" required /></label>
    <label>成人<input v-model.number="model.adults" type="number" min="1" required /></label>
    <label>儿童<input v-model.number="model.children" type="number" min="0" required /></label>
    <label>房间<input v-model.number="model.rooms" type="number" min="1" required /></label>
    <label>总预算（元）<input v-model.number="budgetYuan" type="number" min="1" required /></label>
    <label>主要交通
      <select v-model="model.transportation">
        <option value="public_transit">公共交通（地铁入口实际步行不超过 1km）</option>
        <option value="taxi">打车</option>
      </select>
    </label>
    <label class="checkbox"><input v-model="model.center_preference" type="checkbox" />偏好中心区域</label>
    <button type="submit" :disabled="busy">{{ busy ? '正在创建…' : '开始筛选酒店' }}</button>
  </form>
</template>

<script setup lang="ts">
import { computed, reactive, watch } from 'vue'
import type { HotelSearchContext } from '@/types/hotels'

const props = defineProps<{ initial: HotelSearchContext; busy?: boolean }>()
defineEmits<{ submit: [value: HotelSearchContext] }>()
const model = reactive<HotelSearchContext>({ ...props.initial })
watch(() => props.initial, value => Object.assign(model, value), { deep: true })
const budgetYuan = computed({
  get: () => model.max_total_price_minor / 100,
  set: value => { model.max_total_price_minor = Math.round(Number(value) * 100) }
})
</script>

<style scoped>
.context-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
label { display:grid; gap:6px; font-weight:600; }
input,select,button { min-height:44px; width:100%; border:1px solid #d9d9d9; border-radius:8px; padding:8px 10px; }
.checkbox { display:flex; align-items:center; gap:8px; }.checkbox input{width:auto}
button { border:0; background:#1677ff; color:#fff; font-weight:700; cursor:pointer; }
@media(max-width:600px){.context-form{grid-template-columns:1fr}}
</style>
