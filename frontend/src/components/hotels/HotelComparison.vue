<template><section class="comparison"><HotelCandidateCard v-for="item in candidates" :key="item.id" :candidate="item" /></section></template>
<script setup lang="ts">
import HotelCandidateCard from './HotelCandidateCard.vue'
import type { HotelDecisionCandidate } from '@/types/hotels'
defineProps<{ candidates: HotelDecisionCandidate[] }>()
</script>
<style scoped>.comparison{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}@media(max-width:900px){.comparison{grid-template-columns:1fr}}</style>
