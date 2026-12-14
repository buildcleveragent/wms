<template>
  <view class="lookup">
    <view class="scan">
      <input class="scan-code" :value="code" placeholder="扫描或输入商品条码"
        @input="edit($event.detail.value)" @confirm="locate($event.detail.value)" />
      <button class="scan-trigger" size="mini" @click="$emit('scan')">扫码</button>
    </view>
    <view v-if="candidates.length" class="matches">
      <view>匹配到多条盘点明细，请选择实际库位和货品。</view>
      <scroll-view scroll-y class="choices">
        <button v-for="line in candidates" :key="line.id" class="count-candidate" @click="select(line)">
          {{ line.product_display_name || line.product_name }}　{{ countLayerLabel(line) }}
        </button>
      </scroll-view>
    </view>
  </view>
</template>

<script setup>
import { ref, shallowRef, watch } from 'vue'
import { countLayerLabel } from './lines'

const props = defineProps({ lines: { type: Array, required: true } })
defineEmits(['scan'])
const code = ref('')
const candidates = shallowRef([])
const selectedId = ref(null)

function clearSelection() {
  selectedId.value = null
  candidates.value = []
}
function edit(value) {
  // uni-app may deliver the last input after Enter. Keep the matching lot choices.
  const raw = String(value ?? '')
  if (raw.trim().toUpperCase() === code.value) return
  clearSelection()
  code.value = raw
}
function reset() {
  clearSelection()
  code.value = ''
}
function select(line) {
  selectedId.value = line.id
  candidates.value = []
  uni.pageScrollTo({ selector: `.count-line-${line.id}`, duration: 200 })
  uni.showToast({ title: `已定位 ${line.product_display_name || line.product_name}`, icon: 'none' })
}
function locate(value) {
  reset()
  code.value = String(value || '').trim().toUpperCase()
  if (!code.value) return
  const matches = props.lines.filter(line =>
    [line.product_sku, line.product_code, line.unit_barcode, line.carton_barcode, line.gtin]
      .some(id => id && String(id).trim().toUpperCase() === code.value))
  if (matches.length === 1) select(matches[0])
  else if (matches.length) candidates.value = matches
  else uni.showToast({ title: '条码不属于当前盘点任务', icon: 'none' })
}
function barcodeFor(line) {
  return selectedId.value === line.id ? code.value : ''
}
watch(() => props.lines, reset)
defineExpose({ locate, reset, barcodeFor })
</script>

<style scoped>
.lookup { background: white; border-radius: 16rpx; padding: 22rpx; margin-bottom: 18rpx; }
.scan { display: flex; align-items: center; gap: 16rpx; }
.scan .scan-code {
  flex: 1; min-width: 0; height: 44px; box-sizing: border-box;
  border: 1rpx solid #cbd5e1; border-radius: 10rpx; padding: 0 10px;
}
.scan .scan-trigger { margin: 0; min-height: 44px; line-height: 44px; }
.matches { margin-top: 16rpx; }
.choices { max-height: 36vh; }
.count-candidate { margin: 10rpx 0; text-align: left; font-size: 26rpx; line-height: 1.6; white-space: normal; overflow-wrap: anywhere; }
</style>
