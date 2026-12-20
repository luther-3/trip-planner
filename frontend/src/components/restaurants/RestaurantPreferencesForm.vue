<template>
  <a-form layout="vertical" @submit.prevent="submit">
    <a-form-item label="人均预算（元）"><a-input-number v-model:value="budgetYuan" :min="0" :precision="2" style="width:100%" /></a-form-item>
    <a-form-item label="同行人数"><a-input-number v-model:value="partySize" :min="1" :max="100" :precision="0" style="width:100%" /></a-form-item>
    <a-form-item label="饮食限制"><a-input v-model:value="dietaryText" placeholder="例如：不吃辣、素食（逗号分隔）" /></a-form-item>
    <a-form-item label="偏好标签"><a-input v-model:value="preferredText" placeholder="例如：清淡、川菜（逗号分隔）" /></a-form-item>
    <a-form-item label="避开标签"><a-input v-model:value="avoidText" placeholder="例如：排队、嘈杂（逗号分隔）" /></a-form-item>
    <a-button html-type="submit" type="primary" block>生成餐厅建议</a-button>
  </a-form>
</template>

<script setup lang="ts">
import { ref } from 'vue'

const emit = defineEmits<{ submit: [payload: {
  budget_per_person_minor?: number
  dietary_restrictions: string[]
  preferred_tags: string[]
  avoid_tags: string[]
  party_size?: number
}] }>()
const budgetYuan = ref<number>()
const partySize = ref<number>()
const dietaryText = ref('')
const preferredText = ref('')
const avoidText = ref('')

function splitTags(value: string): string[] { return value.split(/[,，、]/).map(item => item.trim()).filter(Boolean) }

function submit() {
  const payload: { budget_per_person_minor?: number; dietary_restrictions: string[]; preferred_tags: string[]; avoid_tags: string[]; party_size?: number } = {
    dietary_restrictions: splitTags(dietaryText.value), preferred_tags: splitTags(preferredText.value), avoid_tags: splitTags(avoidText.value),
  }
  if (budgetYuan.value !== undefined && budgetYuan.value !== null) payload.budget_per_person_minor = Math.round(budgetYuan.value * 100)
  if (partySize.value !== undefined && partySize.value !== null) payload.party_size = Math.trunc(partySize.value)
  emit('submit', payload)
}
</script>
