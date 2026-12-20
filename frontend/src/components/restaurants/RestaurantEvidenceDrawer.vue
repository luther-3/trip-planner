<template>
  <a-collapse v-if="anchors.length">
    <a-collapse-panel v-for="anchor in anchors" :key="anchor.id" :header="`${anchor.candidate?.display_name || anchor.display_name || '餐厅'} · 证据`">
      <p v-if="!anchor.candidate?.evidence?.length">暂无可展示的证据摘要。</p>
      <a-list v-else size="small" :data-source="anchor.candidate.evidence">
        <template #renderItem="{ item }">
          <a-list-item>
            <span>{{ item.predicate }}：{{ formatValue(item.value_summary) }}</span>
            <small>{{ item.source_kind }} · {{ item.captured_at || 'captured time unknown' }} · {{ item.valid_until || 'validity unknown' }}</small>
          </a-list-item>
        </template>
      </a-list>
    </a-collapse-panel>
  </a-collapse>
</template>
<script setup lang="ts">
import type { RestaurantAnchor } from '@/types/restaurants'
defineProps<{ anchors: RestaurantAnchor[] }>()
function formatValue(value: unknown): string { return typeof value === 'string' ? value : JSON.stringify(value) }
</script>
<style scoped>
.ant-list-item { display: flex; gap: 12px; flex-wrap: wrap; }
.ant-list-item small { color: #777; }
</style>
