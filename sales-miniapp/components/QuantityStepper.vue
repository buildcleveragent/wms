<template>
  <view class="stepper">
    <button class="step" @click="stepBy(-1)">-</button>
    <input class="qty" type="digit" :value="draft ?? modelValue" @input="edit" @blur="finishEdit" />
    <button class="step" @click="stepBy(1)">+</button>
  </view>
</template>

<script setup>
import { ref } from 'vue'
import { quantityError, steppedQty } from '../utils/qty'

const props = defineProps({
  modelValue: {
    type: [String, Number],
    default: 1,
  },
  min: {
    type: [String, Number],
    default: 1,
  },
  step: {
    type: [String, Number],
    default: 1,
  },
  rules: { type: Object, default: () => ({}) },
})

const emit = defineEmits(['update:modelValue', 'change'])
const draft = ref(null)

function edit(event) {
  // Keep partial decimal input local to the stepper until the cart edit is committed.
  draft.value = event.detail.value
  emit('update:modelValue', draft.value)
}

function finishEdit() {
  if (draft.value === null) return
  const value = draft.value
  draft.value = null
  emitChange(value)
}

function stepBy(direction) {
  const next = steppedQty(props.modelValue, props.step, props.min, direction)
  if (next !== Number(props.modelValue)) emitChange(next)
}

function emitChange(value) {
  const error = quantityError(value, props.rules)
  if (error) {
    uni.showToast({ title: error, icon: 'none' })
    return
  }
  const next = Number(value)
  emit('update:modelValue', next)
  emit('change', next)
}
</script>

<style scoped>
.stepper {
  width: 214rpx;
  height: 64rpx;
  display: flex;
  border: 1rpx solid #d7dde8;
  border-radius: 8rpx;
  overflow: hidden;
  background: #fff;
}

.step {
  width: 64rpx;
  height: 64rpx;
  line-height: 64rpx;
  padding: 0;
  border: 0;
  border-radius: 0;
  background: #f8fafc;
  color: #17202a;
  font-size: 32rpx;
}

.step::after {
  border: 0;
}

.qty {
  width: 86rpx;
  height: 64rpx;
  text-align: center;
  border-left: 1rpx solid #d7dde8;
  border-right: 1rpx solid #d7dde8;
  font-size: 26rpx;
}
</style>
