<template>
  <section class="import-panel">
    <label>来源平台<input v-model="platform" placeholder="例如：携程、美团" /></label>
    <label>酒店报价文字<textarea v-model="text" rows="6" placeholder="粘贴同一日期、人数和房间条件下的 OTA 搜索结果"></textarea></label>
    <label>来源链接（可选）<input v-model="sourceUrl" type="url" placeholder="https://…" /></label>
    <button type="button" :disabled="busy || !text.trim()" @click="submitText">保存文字并抽取</button>
    <template v-if="imageEnabled">
      <label>或上传截图（最多 4 张）<input type="file" accept="image/jpeg,image/png,image/webp" multiple @change="submitImages" /></label>
    </template>
    <p v-else class="hint">当前未启用 OCR，仍可直接粘贴文字。</p>
  </section>
</template>
<script setup lang="ts">
import { ref } from 'vue'
import { createHotelImageImport, createHotelTextImport } from '@/services/api'
const props=defineProps<{sessionId:string;imageEnabled:boolean;busy?:boolean}>()
const emit=defineEmits<{created:[id:string]}>()
const platform=ref('ctrip'),text=ref(''),sourceUrl=ref('')
async function submitText(){const r=await createHotelTextImport(props.sessionId,{text:text.value,source_platform:platform.value,captured_at:new Date().toISOString(),source_url:sourceUrl.value||undefined});emit('created',r.import_id)}
async function submitImages(event:Event){const files=Array.from((event.target as HTMLInputElement).files||[]).slice(0,4);if(!files.length)return;const form=new FormData();files.forEach(file=>form.append('files',file));form.append('source_platform',platform.value);form.append('captured_at',new Date().toISOString());if(sourceUrl.value)form.append('source_url',sourceUrl.value);const r=await createHotelImageImport(props.sessionId,form);emit('created',r.import_id)}
</script>
<style scoped>
.import-panel,label{display:grid;gap:8px}.import-panel{gap:14px}input,textarea,button{width:100%;border:1px solid #d9d9d9;border-radius:8px;padding:10px}button{min-height:44px;background:#1677ff;color:white;border:0}.hint{color:#666}
</style>
