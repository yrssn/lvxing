<script setup>
import { computed, ref } from 'vue'
const props = defineProps({ modelValue: [Array, Number], routes: { type: Array, default: () => [] }, multiple: Boolean, disabled: Boolean })
const emit = defineEmits(['update:modelValue', 'change'])
const keyword = ref('')
const normalize = value => String(value || '').toUpperCase().replace(/[\s→\-–—>｜|]+/g, '')
const filtered = computed(() => props.routes.filter(r => normalize(`${r.dpt}${r.arr} ${r.name} ${r.remark}`).includes(normalize(keyword.value))))
const label = r => `${r.dpt} → ${r.arr}${r.name ? ` · ${r.name}` : ''}${r.remark ? ` · ${r.remark}` : ''}`
function update(value) { emit('update:modelValue', value); emit('change', value) }
</script>
<template>
  <el-select :model-value="modelValue" :multiple="multiple" :disabled="disabled" filterable clearable :filter-method="v => keyword = v" :reserve-keyword="false" placeholder="搜索三字码 / 中文名称 / 备注，如 XMN-LHR、厦门" style="width:100%" @update:model-value="update" @visible-change="keyword = ''">
    <el-option v-for="r in filtered" :key="r.id" :value="r.id" :label="label(r)" :title="label(r)" />
  </el-select>
</template>
