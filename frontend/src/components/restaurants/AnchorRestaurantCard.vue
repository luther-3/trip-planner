<template>
  <a-card class="restaurant-card" :title="anchor.display_name || anchor.candidate?.display_name || '餐厅锚点'">
    <p>{{ anchor.day_pointer }} · {{ anchor.meal_segment }} · 绕行 {{ anchor.detour_seconds }} 秒</p>
    <p>{{ anchor.reason }}</p>
    <a-tag :color="anchor.choice === 'dismiss' ? 'default' : anchor.choice ? 'green' : 'blue'">{{ choiceLabel }}</a-tag>
    <a-alert v-if="anchor.dynamic_status==='unknown'||anchor.reservation_status==='unknown'||anchor.candidate?.dynamic_status==='unknown'||anchor.candidate?.reservation_status==='unknown'" type="warning" show-icon message="营业或预约状态未知，请重新核查" />
    <a-space>
      <a-button :disabled="readonly" @click="$emit('choice','accept')">接受</a-button>
      <a-button :disabled="readonly" @click="$emit('choice','dismiss')">忽略</a-button>
      <a-button v-if="anchor.choice === 'dismiss'" :disabled="readonly" @click="$emit('choice','reopen')">重新打开</a-button>
    </a-space>
  </a-card>
</template>
<script setup lang="ts">
import { computed } from 'vue'
import type { RestaurantAnchor } from '@/types/restaurants'
const props = defineProps<{ anchor: RestaurantAnchor; readonly?: boolean }>()
defineEmits<{ choice: [event: 'accept' | 'dismiss' | 'reopen'] }>()
const choiceLabel = computed(() => ({ accept: '已接受', dismiss: '已忽略', reopen: '已重新打开' } as Record<string, string>)[props.anchor.choice || ''] || '系统建议')
</script>
