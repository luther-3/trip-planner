<template><a-card class="restaurant-card" :title="area.label"><p>{{ area.day_pointer }} · {{ area.kind }} · 半径 {{ area.radius_meters }}m</p><p>附近餐饮 POI：{{ area.nearby_poi_count }}；知识命中：{{ area.knowledge_match_count }}</p><a-tag>当天实时选择</a-tag></a-card></template>
<script setup lang="ts">
import type { DiningArea } from '@/types/restaurants'
defineProps<{ area: DiningArea }>()
</script>
