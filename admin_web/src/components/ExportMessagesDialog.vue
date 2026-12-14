<template>
  <el-dialog
    :model-value="modelValue"
    title="导出聊天记录"
    width="560px"
    destroy-on-close
    @update:model-value="(val: boolean) => emit('update:modelValue', val)"
  >
    <el-form label-width="96px">
      <el-form-item label="目标会话">
        <div class="export-session-summary">
          <el-tag size="small" :type="sessionType === 'group' ? 'primary' : 'success'">
            {{ sessionType === 'group' ? '群聊' : '私聊' }}
          </el-tag>
          <span class="export-session-name">{{ sessionName || '-' }}</span>
          <span class="export-session-id">（{{ sessionId || '-' }}）</span>
        </div>
      </el-form-item>

      <el-form-item label="快捷时间">
        <el-radio-group v-model="quickRange" @change="applyQuickRange">
          <el-radio-button value="last_24h">近24小时</el-radio-button>
          <el-radio-button value="last_7d">近7天</el-radio-button>
          <el-radio-button value="last_30d">近30天</el-radio-button>
          <el-radio-button value="this_month">本月</el-radio-button>
          <el-radio-button value="all">全部</el-radio-button>
          <el-radio-button value="custom">自定义</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item label="时间范围">
        <el-date-picker
          v-model="dateRange"
          type="datetimerange"
          range-separator="至"
          start-placeholder="开始时间（留空不限）"
          end-placeholder="结束时间（留空不限）"
          value-format="YYYY-MM-DD HH:mm:ss"
          :default-time="defaultRangeTime"
          style="width: 100%"
          clearable
          @change="handleManualRangeChange"
        />
      </el-form-item>

      <el-form-item label="导出格式">
        <el-radio-group v-model="form.format">
          <el-radio-button value="md">Markdown (.md)</el-radio-button>
          <el-radio-button value="csv">CSV 表格 (.csv)</el-radio-button>
          <el-radio-button value="json">JSON 数据 (.json)</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item label="排序方式">
        <el-radio-group v-model="form.order">
          <el-radio-button value="asc">按时间正序（从早到晚）</el-radio-button>
          <el-radio-button value="desc">按时间倒序（从晚到早）</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <el-form-item label="消息状态">
        <el-select v-model="form.deletedMode" style="width: 220px">
          <el-option label="仅正常消息（推荐）" value="normal" />
          <el-option label="全部消息（含已删除）" value="all" />
          <el-option label="仅已删除消息" value="deleted" />
        </el-select>
      </el-form-item>

      <el-form-item label="工具消息">
        <el-checkbox v-model="form.includeTools">包含工具调用记录（role = tool）</el-checkbox>
      </el-form-item>

      <el-form-item v-if="hasExtraFilterSummary" label="附加筛选">
        <div class="export-extra-filter">
          <el-checkbox v-model="form.inheritCurrentFilters">
            沿用当前列表筛选条件（{{ extraFilterSummary }}）
          </el-checkbox>
        </div>
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="exporting" :disabled="!sessionId" @click="handleExport">
        确认导出
      </el-button>
    </template>
  </el-dialog>
</template>

<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { adminApi } from '../api/admin'

export interface ExportInitialFilters {
  start_at?: string
  end_at?: string
  sender_user_id?: number
  role?: string
  keyword?: string
  is_reply?: boolean
  is_tool?: boolean
  is_deleted?: boolean
}

const props = defineProps<{
  modelValue: boolean
  sessionType: 'group' | 'private'
  sessionId?: number
  sessionName?: string
  initialFilters?: ExportInitialFilters
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: boolean): void
}>()

const exporting = ref(false)
const quickRange = ref<'last_24h' | 'last_7d' | 'last_30d' | 'this_month' | 'all' | 'custom'>('last_7d')
const dateRange = ref<[string, string] | null>(null)
const defaultRangeTime: [Date, Date] = [
  new Date(2000, 0, 1, 0, 0, 0),
  new Date(2000, 0, 1, 23, 59, 59),
]

const form = reactive({
  format: 'md' as 'md' | 'csv' | 'json',
  order: 'asc' as 'asc' | 'desc',
  deletedMode: 'normal' as 'normal' | 'all' | 'deleted',
  includeTools: false,
  inheritCurrentFilters: true,
})

const formatDateTime = (date: Date) => {
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

const extraFilterSummary = computed(() => {
  const f = props.initialFilters
  if (!f) return ''
  const parts: string[] = []
  if (f.role) parts.push(`角色=${f.role}`)
  if (f.keyword?.trim()) parts.push(`关键词="${f.keyword.trim()}"`)
  if (f.sender_user_id) parts.push(`QQ=${f.sender_user_id}`)
  if (f.is_reply !== undefined) parts.push(`引用=${f.is_reply ? '是' : '否'}`)
  if (f.is_tool !== undefined) parts.push(`工具=${f.is_tool ? '是' : '否'}`)
  return parts.join('，')
})

const hasExtraFilterSummary = computed(() => Boolean(extraFilterSummary.value))

const applyQuickRange = () => {
  const now = new Date()
  if (quickRange.value === 'all') {
    dateRange.value = null
  } else if (quickRange.value === 'last_24h') {
    dateRange.value = [
      formatDateTime(new Date(now.getTime() - 24 * 60 * 60 * 1000)),
      formatDateTime(now),
    ]
  } else if (quickRange.value === 'last_7d') {
    dateRange.value = [
      formatDateTime(new Date(now.getTime() - 7 * 24 * 60 * 60 * 1000)),
      formatDateTime(now),
    ]
  } else if (quickRange.value === 'last_30d') {
    dateRange.value = [
      formatDateTime(new Date(now.getTime() - 30 * 24 * 60 * 60 * 1000)),
      formatDateTime(now),
    ]
  } else if (quickRange.value === 'this_month') {
    const monthStart = new Date(now.getFullYear(), now.getMonth(), 1, 0, 0, 0)
    dateRange.value = [formatDateTime(monthStart), formatDateTime(now)]
  }
}

const handleManualRangeChange = () => {
  quickRange.value = dateRange.value ? 'custom' : 'all'
}

const initFromProps = () => {
  const f = props.initialFilters
  form.format = 'md'
  form.order = 'asc'
  form.inheritCurrentFilters = true

  if (f?.is_deleted === true) {
    form.deletedMode = 'deleted'
  } else if (f?.is_deleted === false) {
    form.deletedMode = 'normal'
  } else {
    form.deletedMode = 'normal'
  }

  form.includeTools = f?.is_tool === true || f?.role === 'tool'

  if (f?.start_at && f?.end_at) {
    quickRange.value = 'custom'
    dateRange.value = [f.start_at, f.end_at]
  } else if (f?.start_at) {
    quickRange.value = 'custom'
    dateRange.value = [f.start_at, formatDateTime(new Date())]
  } else if (f?.end_at) {
    quickRange.value = 'custom'
    dateRange.value = ['2020-01-01 00:00:00', f.end_at]
  } else {
    quickRange.value = 'last_7d'
    applyQuickRange()
  }
}

watch(
  () => props.modelValue,
  (visible) => {
    if (visible) {
      initFromProps()
    }
  },
)

const triggerBlobDownload = (blob: Blob, filename: string) => {
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  document.body.removeChild(link)
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

const handleExport = async () => {
  if (!props.sessionId) return
  exporting.value = true
  try {
    const startAt = dateRange.value?.[0] || ''
    const endAt = dateRange.value?.[1] || ''
    const params: Record<string, unknown> = {
      format: form.format,
      order: form.order,
      start_at: startAt,
      end_at: endAt,
      is_deleted:
        form.deletedMode === 'normal'
          ? false
          : form.deletedMode === 'deleted'
            ? true
            : undefined,
      is_tool: form.includeTools ? undefined : false,
    }
    if (form.inheritCurrentFilters && props.initialFilters) {
      const f = props.initialFilters
      if (f.sender_user_id) params.sender_user_id = f.sender_user_id
      if (f.role) params.role = f.role
      if (f.keyword?.trim()) params.keyword = f.keyword.trim()
      if (f.is_reply !== undefined) params.is_reply = f.is_reply
      if (f.is_tool !== undefined) params.is_tool = f.is_tool
    }

    const result =
      props.sessionType === 'group'
        ? await adminApi.exportGroupMessages(Number(props.sessionId), params)
        : await adminApi.exportPrivateMessages(Number(props.sessionId), params)

    triggerBlobDownload(result.blob, result.filename)
    if (result.truncated) {
      ElMessage.warning(
        `已导出 ${result.count} 条记录（共命中 ${result.total} 条，已达到单次导出上限，可缩小时间范围分批导出）`,
      )
    } else {
      ElMessage.success(`导出成功，共 ${result.count} 条聊天记录`)
    }
    emit('update:modelValue', false)
  } finally {
    exporting.value = false
  }
}
</script>

<style scoped>
.export-session-summary {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.export-session-name {
  font-weight: 600;
  color: #111827;
}

.export-session-id {
  color: #64748b;
  font-size: 13px;
}

.export-extra-filter {
  line-height: 1.5;
}
</style>
