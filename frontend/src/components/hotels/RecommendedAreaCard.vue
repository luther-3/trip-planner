<template>
  <article class="area" :class="{ accepted }">
    <div><strong>{{ area.name }}</strong><p>半径 {{ area.radius_meters }}m · {{ area.source_kind === 'custom' ? '用户指定' : '高德推导' }}</p></div>
    <button type="button" @click="$emit('toggle', area.id)">{{ accepted ? '已接受' : '接受此区域' }}</button>
  </article>
</template>
<script setup lang="ts">
import type { HotelArea } from '@/types/hotels'
defineProps<{ area: HotelArea & { source_kind?: string }; accepted: boolean }>()
defineEmits<{ toggle: [id: string] }>()
</script>
<style scoped>
.area{border:1px solid #d9d9d9;border-radius:10px;padding:14px;display:flex;justify-content:space-between;gap:12px}.accepted{border-color:#1677ff;background:#f0f7ff}p{margin:4px 0 0;color:#666}button{min-height:44px;border-radius:8px;border:1px solid #1677ff;background:white;color:#1677ff;padding:0 12px}
</style>
