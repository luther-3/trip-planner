<template>
  <div class="review-list">
    <article v-for="(offer,index) in offers" :key="index" class="offer-card">
      <label class="include"><input v-model="offer.include" type="checkbox" />纳入本批确认</label>
      <label>酒店名<input v-model="offer.hotel_name" /></label>
      <label>地址<input v-model="offer.address" /></label>
      <label>显示价格（分）<input v-model.number="offer.displayed_price_minor" type="number" min="1" /></label>
      <label>价格口径<select v-model="offer.price_scope"><option value="per_room_per_night">每间每晚</option><option value="all_rooms_per_night">全部房间每晚</option><option value="stay_total_all_rooms">全程全部房间</option></select></label>
      <label>税费<select v-model="offer.tax_status"><option value="included">已含</option><option value="excluded">未含</option><option value="unknown">未知</option></select></label>
      <label>可订状态<select v-model="offer.availability"><option value="available">可订</option><option value="unavailable">不可订</option><option value="unknown">未知</option></select></label>
    </article>
  </div>
</template>
<script setup lang="ts">
defineProps<{ offers: Array<Record<string, any>> }>()
</script>
<style scoped>
.review-list{display:grid;gap:14px}.offer-card{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;border:1px solid #ddd;border-radius:12px;padding:14px}label{display:grid;gap:5px}.include{display:flex;align-items:center;gap:8px;grid-column:1/-1}input,select{min-height:44px;border:1px solid #d9d9d9;border-radius:8px;padding:8px}@media(max-width:600px){.offer-card{grid-template-columns:1fr}}
</style>
