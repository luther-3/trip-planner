<template>
  <main>
    <header>
      <p class="eyebrow">三核心 + 两差异</p>
      <h1>待补证酒店集合</h1>
      <p>不是第一至第五名；正式排名只在详情硬门通过后生成。</p>
    </header>
    <a-alert
      v-if="shortlist?.kind === 'proposal'"
      type="info"
      message="新建议不会自动替换已确认候选"
      ><template #action
        ><button @click="adopt">显式采纳建议</button></template
      ></a-alert
    ><template v-if="shortlist"
      ><div class="slots">
        <HotelShortlistSlot
          v-for="entry in shortlist.entries"
          :key="entry.id"
          :entry="entry"
        />
      </div>
      <button v-if="!shortlist.confirmed" @click="confirm">确认这组候选</button>
      <section v-if="replacements.length">
        <h2>从完整列表替换一席</h2>
        <select v-model="replaceEntry" aria-label="被替换酒店">
          <option v-for="entry in shortlist.entries" :value="entry.id">
            {{ entry.candidate_summary.hotel_name }}
          </option></select
        ><select v-model="replacement" aria-label="替换候选">
          <option v-for="item in replacements" :value="item.candidate_id">
            {{ item.hotel_name }}
          </option></select
        ><button @click="replace">替换并创建新版本</button>
      </section>
      <HotelDetailProgress
        :complete="complete"
        :total="shortlist.entries.length"
      />
      <section>
        <h2>补充详情</h2>
        <select v-model="candidate" aria-label="详情酒店">
          <option
            v-for="entry in shortlist.entries"
            :value="entry.candidate_id"
          >
            {{ entry.candidate_summary.hotel_name }}
          </option></select
        ><input
          aria-label="详情截图"
          type="file"
          multiple
          accept="image/jpeg,image/png,image/webp"
          @change="pick"
        /><button :disabled="!candidate || !files.length" @click="uploadImages">
          上传最多三张详情截图</button
        ><textarea
          v-model="text"
          placeholder="也可以粘贴具体房型、当前价格、税费和可订状态"
        ></textarea
        ><button :disabled="!candidate || !text" @click="uploadText">
          保存详情文字
        </button>
      </section>
      <button v-if="complete >= 3" @click="decide">运行现有正式酒店决策</button>
      <p v-else>
        还需补证 {{ 3 - complete }} 家；不会用列表起价或未核验候选凑数。
      </p></template
    >
  </main>
</template>
<script setup lang="ts">
import { onMounted, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import HotelShortlistSlot from "@/components/hotels/HotelShortlistSlot.vue";
import HotelDetailProgress from "@/components/hotels/HotelDetailProgress.vue";
import {
  adoptHotelShortlist,
  confirmHotelShortlist,
  createHotelDecision,
  createLinkedHotelDetailImages,
  createLinkedHotelDetailText,
  getHotelShortlistProgress,
  replaceHotelShortlist,
} from "@/services/api";
import type { HotelShortlist } from "@/types/hotels";
import { createIdempotencyKey } from "@/utils/idempotency";
const id = String(useRoute().params.shortlistId),
  router = useRouter(),
  shortlist = ref<HotelShortlist>(),
  candidate = ref(""),
  text = ref(""),
  complete = ref(0),
  workflow = ref<any>(),
  files = ref<File[]>([]),
  replacements = ref<any[]>([]),
  replaceEntry = ref(""),
  replacement = ref("");
async function load() {
  const p = await getHotelShortlistProgress(id);
  workflow.value = p;
  shortlist.value = { ...p, entries: p.entries || [] } as HotelShortlist;
  complete.value = (p.completed_import_ids || []).length;
  replacements.value = p.replacement_candidates || [];
  candidate.value ||= shortlist.value.entries[0]?.candidate_id || "";
  replaceEntry.value ||= shortlist.value.entries[0]?.id || "";
  replacement.value ||= replacements.value[0]?.candidate_id || "";
}
async function confirm() {
  if (shortlist.value)
    await confirmHotelShortlist(
      id,
      shortlist.value.candidate_digest,
      createIdempotencyKey("shortlist"),
    );
  await load();
}
async function adopt() {
  if (shortlist.value)
    await adoptHotelShortlist(
      id,
      shortlist.value.candidate_digest,
      createIdempotencyKey("adopt"),
    );
  await load();
}
async function replace() {
  if (!shortlist.value) return;
  const base = {
    replaced_entry_id: replaceEntry.value,
    candidate_id: replacement.value,
    expected_digest: shortlist.value.candidate_digest,
  };
  try {
    await replaceHotelShortlist(id, { ...base, allow_protected: false });
  } catch (e) {
    const code = (e as any)?.response?.data?.detail?.error_code;
    if (code !== "hotel_shortlist_protected_detail") throw e;
    if (!window.confirm("该候选可能已有详情。资料会保留归档，确认替换吗？"))
      throw e;
    await replaceHotelShortlist(id, { ...base, allow_protected: true });
  }
  await load();
}
function pick(e: Event) {
  files.value = [...((e.target as HTMLInputElement).files || [])].slice(0, 3);
}
async function uploadImages() {
  const form = new FormData();
  files.value.forEach((f) => form.append("files", f));
  form.append("source_platform", workflow.value.source_platform);
  form.append("captured_at", new Date().toISOString());
  await createLinkedHotelDetailImages(id, candidate.value, form);
  files.value = [];
  await load();
}
async function uploadText() {
  await createLinkedHotelDetailText(id, candidate.value, {
    text: text.value,
    source_platform: workflow.value.source_platform,
    captured_at: new Date().toISOString(),
  });
  text.value = "";
  await load();
}
async function decide() {
  const r = await createHotelDecision(
    workflow.value.session_id,
    {
      confirmed_import_ids: workflow.value.completed_import_ids,
      accepted_area_ids: [],
      area_overrides: [],
      include_departure_calculation: false,
    },
    createIdempotencyKey("shortlist-decision"),
  );
  await router.push(
    `/trips/${workflow.value.trip_id}/hotels/decisions/${r.decision_id}`,
  );
}
onMounted(load);
</script>
<style scoped>
main {
  max-width: 900px;
  margin: auto;
  display: grid;
  gap: 16px;
}
.eyebrow {
  color: #1677ff;
  font-weight: 700;
}
.slots,
section {
  display: grid;
  gap: 10px;
}
textarea {
  min-height: 120px;
}
button,
input,
select {
  min-height: 44px;
  max-width: 100%;
}
@media (max-width: 500px) {
  .slots {
    grid-template-columns: 1fr;
  }
}
</style>
