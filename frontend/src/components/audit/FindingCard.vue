<template><a-card size="small" class="finding"><strong>{{ finding.severity }} · {{ finding.target_label }}</strong><p>{{ finding.message }}</p></a-card></template>
<script setup lang="ts">
import type { AuditFinding } from '@/types/audit'
defineProps<{ finding: AuditFinding }>()
</script>
