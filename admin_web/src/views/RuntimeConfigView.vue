<template>
  <div class="runtime-page">
    <div class="page-header runtime-header">
      <div>
        <div class="page-title">AI 运行配置</div>
        <div class="page-subtitle">
          管理模型、摘要策略、图片缓存、消息窗口和外部通知配置
          <span class="runtime-updated">最后同步：{{ lastUpdatedText }}</span>
        </div>
      </div>
      <div class="runtime-actions">
        <el-button :loading="loading" @click="loadData">刷新</el-button>
        <el-button :loading="testingAi" @click="testAiConnection">测试连接</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存配置</el-button>
      </div>
    </div>

    <div class="runtime-overview">
      <div class="runtime-overview-item">
        <span>默认回复率</span>
        <strong>{{ form.default_reply_rate }}%</strong>
      </div>
      <div class="runtime-overview-item">
        <span>最大历史条数</span>
        <strong>{{ form.max_history }}</strong>
      </div>
      <div class="runtime-overview-item">
        <span>工具调用</span>
        <div class="state-pill" :class="{ active: form.enable_tools }">
          <i class="state-dot" />
          <span>{{ toolStateText }}</span>
        </div>
        <small>允许模型访问已注册工具链路</small>
      </div>
      <div class="runtime-overview-item">
        <span>摘要范围</span>
        <div class="scope-toggle">
          <button
            type="button"
            class="scope-option"
            :class="{ active: form.summary_only_group }"
            @click="setSummaryScope(true)"
          >
            仅群聊
          </button>
          <button
            type="button"
            class="scope-option"
            :class="{ active: !form.summary_only_group }"
            @click="setSummaryScope(false)"
          >
            群聊+私聊
          </button>
        </div>
        <small>当前生效：{{ summaryScopeText }}</small>
      </div>
    </div>

    <el-form label-position="top" :model="form">
      <div class="runtime-layout">
        <el-card class="page-card runtime-panel connection-panel">
          <template #header>
            <div class="panel-title">模型与连接</div>
          </template>
          <div class="connection-banner">
            <div class="banner-title">
              <el-icon><Connection /></el-icon>
              <span>模型连接状态</span>
            </div>
            <div class="banner-status" :class="{ active: !!form.ai_base_url.trim() }">
              <i class="state-dot" />
              <span>{{ form.ai_base_url.trim() ? "连接地址已配置" : "待配置连接地址" }}</span>
            </div>
            <div v-if="aiTestResult" class="test-result" :class="{ ok: aiTestResult.ok }">
              <strong>{{ aiTestResult.ok ? "连接正常" : "连接失败" }}</strong>
              <span>{{ aiTestResult.message || aiTestResult.error || "-" }}</span>
              <small v-if="aiTestResult.latency_ms">耗时 {{ aiTestResult.latency_ms }} ms</small>
              <small v-if="aiTestResult.tools_supported !== null && aiTestResult.tools_supported !== undefined">
                工具参数：{{ aiTestResult.tools_supported ? "可用" : "不可用" }}
              </small>
            </div>
          </div>
          <el-form-item label="AI Base URL" class="connection-form-item">
            <el-input v-model="form.ai_base_url" placeholder="例如 http://127.0.0.1:8317/v1" />
          </el-form-item>
          <div class="model-grid">
            <el-form-item label="文本模型" class="connection-form-item">
              <el-select
                v-model="form.text_model"
                filterable
                allow-create
                default-first-option
                placeholder="选择或输入文本模型"
                style="width: 100%"
              >
                <el-option
                  v-for="model in textModelOptions"
                  :key="model"
                  :label="model"
                  :value="model"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="视觉模型" class="connection-form-item">
              <el-select
                v-model="form.vision_model"
                filterable
                allow-create
                default-first-option
                placeholder="选择或输入视觉模型"
                style="width: 100%"
              >
                <el-option
                  v-for="model in visionModelOptions"
                  :key="model"
                  :label="model"
                  :value="model"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="生图模型" class="connection-form-item">
              <el-select
                v-model="form.image_model"
                filterable
                allow-create
                default-first-option
                placeholder="选择或输入生图模型"
                style="width: 100%"
              >
                <el-option
                  v-for="model in imageModelOptions"
                  :key="model"
                  :label="model"
                  :value="model"
                />
              </el-select>
            </el-form-item>
          </div>
          <div class="fallback-head">
            <div class="fallback-head-item">
              <el-icon><MagicStick /></el-icon>
              <span>文本回滚候选：{{ fallbackTextCount }} 个</span>
            </div>
            <div class="fallback-head-item">
              <el-icon><CircleCheckFilled /></el-icon>
              <span>视觉回滚候选：{{ fallbackVisionCount }} 个</span>
            </div>
          </div>
          <div class="fallback-grid">
            <el-form-item label="文本回滚链" class="connection-form-item">
              <el-input
                v-model="textFallbackRaw"
                type="textarea"
                :rows="5"
                placeholder="每行一个模型，也支持逗号分隔"
              />
            </el-form-item>
            <el-form-item label="视觉回滚链" class="connection-form-item">
              <el-input
                v-model="visionFallbackRaw"
                type="textarea"
                :rows="5"
                placeholder="每行一个模型，也支持逗号分隔"
              />
            </el-form-item>
          </div>
          <el-form-item label="日志级别" class="connection-form-item">
            <el-select v-model="form.log_level" style="width: 100%">
              <el-option label="DEBUG" value="DEBUG" />
              <el-option label="INFO" value="INFO" />
              <el-option label="WARNING" value="WARNING" />
              <el-option label="ERROR" value="ERROR" />
            </el-select>
          </el-form-item>
        </el-card>

        <el-card class="page-card runtime-panel">
          <template #header>
            <div class="panel-title">对话与摘要策略</div>
          </template>
          <div class="runtime-metrics">
            <el-form-item label="默认回复率">
              <el-input-number v-model="form.default_reply_rate" :min="0" :max="100" />
            </el-form-item>
            <el-form-item label="最大历史条数">
              <el-input-number v-model="form.max_history" :min="1" :max="500" />
            </el-form-item>
            <el-form-item label="摘要触发条数">
              <el-input-number v-model="form.summary_trigger_rounds" :min="1" :max="2000" />
            </el-form-item>
            <el-form-item label="摘要保留最近消息数">
              <el-input-number v-model="form.summary_keep_recent_messages" :min="1" :max="500" />
            </el-form-item>
            <el-form-item label="摘要冷却秒数">
              <el-input-number v-model="form.summary_cooldown_seconds" :min="0" :max="86400" />
            </el-form-item>
            <el-form-item label="摘要最少新增消息数">
              <el-input-number v-model="form.summary_min_new_messages" :min="1" :max="500" />
            </el-form-item>
          </div>

          <div class="switch-section">
            <div class="switch-title">功能开关</div>
            <div class="switch-list">
              <div class="switch-row" :class="{ active: form.enable_tools }">
                <div>
                  <div class="switch-label">工具调用</div>
                  <div class="switch-help">允许模型调用已注册工具</div>
                </div>
                <el-switch v-model="form.enable_tools" />
              </div>
              <div class="switch-row" :class="{ active: form.enable_summary_memory }">
                <div>
                  <div class="switch-label">摘要记忆</div>
                  <div class="switch-help">自动压缩历史对话为摘要</div>
                </div>
                <el-switch v-model="form.enable_summary_memory" />
              </div>
              <div class="switch-row" :class="{ active: form.summary_only_group }">
                <div>
                  <div class="switch-label">摘要仅群聊</div>
                  <div class="switch-help">私聊不触发摘要生成</div>
                </div>
                <el-switch v-model="form.summary_only_group" />
              </div>
              <div class="switch-row" :class="{ active: form.enable_image_group }">
                <div>
                  <div class="switch-label">群聊生图</div>
                  <div class="switch-help">允许群聊使用 /image 生图命令</div>
                </div>
                <el-switch v-model="form.enable_image_group" />
              </div>
              <div class="switch-row" :class="{ active: form.enable_thinking }">
                <div>
                  <div class="switch-label">深度思考 (Reasoning)</div>
                  <div class="switch-help">启用后支持模型深度推理链，并自动过滤思维链标签</div>
                </div>
                <el-switch v-model="form.enable_thinking" />
              </div>
            </div>
          </div>
        </el-card>

        <el-card class="page-card runtime-panel">
          <template #header>
            <div class="panel-title">模型生成与推理参数</div>
          </template>
          <div class="runtime-metrics">
            <el-form-item label="单次最大Token (max_tokens)">
              <el-input-number
                v-model="form.max_tokens"
                :min="64"
                :max="32768"
                :step="128"
                placeholder="默认 1024"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="采样温度 (temperature)">
              <el-input-number
                v-model="form.temperature"
                :min="0"
                :max="2"
                :step="0.05"
                :precision="2"
                placeholder="留空即默认"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="核采样阈值 (top_p)">
              <el-input-number
                v-model="form.top_p"
                :min="0"
                :max="1"
                :step="0.05"
                :precision="2"
                placeholder="留空即默认"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="话题存在惩罚 (presence_penalty)">
              <el-input-number
                v-model="form.presence_penalty"
                :min="-2"
                :max="2"
                :step="0.1"
                :precision="2"
                placeholder="留空即默认"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="频率重复惩罚 (frequency_penalty)" style="grid-column: 1 / -1">
              <el-input-number
                v-model="form.frequency_penalty"
                :min="-2"
                :max="2"
                :step="0.1"
                :precision="2"
                placeholder="留空即默认"
                style="width: 100%"
              />
            </el-form-item>
          </div>
          <div class="panel-footnote">
            提示：温度与惩罚参数留空（清空输入框）时，不向模型接口传参，完全遵循模型服务商官方预设。
          </div>
        </el-card>

        <el-card class="page-card runtime-panel runtime-panel-full">
          <template #header>
            <div class="panel-header-bar">
              <div class="panel-header-left">
                <div class="panel-title">图片本地缓存</div>
                <div class="banner-status image-status-pill" :class="{ active: form.enable_image_cache }">
                  <i class="state-dot" />
                  <span>{{ imageCacheSummaryText }}</span>
                </div>
              </div>
              <div class="panel-header-actions">
                <el-button size="small" :loading="loadingImageStats" @click="loadImageCacheStats">
                  刷新统计
                </el-button>
                <el-button
                  size="small"
                  :loading="cleaningImages"
                  @click="handleCleanupImageCache"
                >
                  立即清理过期
                </el-button>
                <el-button
                  size="small"
                  type="danger"
                  plain
                  :loading="clearingImages"
                  @click="handleClearImageCache"
                >
                  清空全部缓存
                </el-button>
                <el-button
                  size="small"
                  type="primary"
                  :loading="savingImageCache"
                  @click="saveImageCacheConfig"
                >
                  保存图片配置
                </el-button>
              </div>
            </div>
          </template>

          <div class="image-stats-banner">
            <div class="image-stats-grid">
              <div class="image-stat-cell">
                <span>当前已缓存图片</span>
                <strong>
                  {{ imageCacheStats.file_count }} 张
                  <el-tag
                    v-if="imageCacheStats.expired_count > 0"
                    size="small"
                    type="warning"
                    style="margin-left: 6px; vertical-align: middle"
                  >
                    含 {{ imageCacheStats.expired_count }} 张待清理
                  </el-tag>
                </strong>
              </div>
              <div class="image-stat-cell">
                <span>已占用磁盘空间</span>
                <strong>
                  {{ formatBytes(imageCacheStats.total_bytes) }} / {{ imageCacheStats.max_total_mb }} MB
                </strong>
                <el-progress
                  class="image-usage-bar"
                  :percentage="imageUsagePercent"
                  :stroke-width="6"
                  :status="imageUsageStatus"
                />
              </div>
              <div class="image-stat-cell">
                <span>缓存目录</span>
                <code class="image-dir-code" :title="imageCacheStats.cache_dir">
                  {{ imageCacheStats.cache_dir || "-" }}
                </code>
              </div>
              <div class="image-stat-cell">
                <span>最近清理时间</span>
                <strong>{{ imageCacheStats.last_cleanup_at || "尚未执行" }}</strong>
                <small>当前定时每 {{ imageCacheStats.cleanup_interval_minutes }} 分钟检查一次</small>
              </div>
            </div>
          </div>

          <div class="image-cache-controls">
            <div class="switch-row" :class="{ active: form.enable_image_cache }">
              <div>
                <div class="switch-label">自动落盘保存收到图片</div>
                <div class="switch-help">
                  开启后自动在后台保存 QQ 图片到本地磁盘，支持后台消息详情直接预览与模型复用；关闭后不再新写入磁盘
                </div>
              </div>
              <el-switch v-model="form.enable_image_cache" />
            </div>

            <div class="image-scope-box">
              <div>
                <div class="switch-label">缓存生效范围</div>
                <div class="switch-help">控制哪些会话收到的图片会自动保存到本地</div>
              </div>
              <div class="scope-toggle scope-toggle-3">
                <button
                  type="button"
                  class="scope-option"
                  :class="{ active: form.image_cache_scope === 'all' }"
                  @click="form.image_cache_scope = 'all'"
                >
                  全部会话
                </button>
                <button
                  type="button"
                  class="scope-option"
                  :class="{ active: form.image_cache_scope === 'group' }"
                  @click="form.image_cache_scope = 'group'"
                >
                  仅群聊
                </button>
                <button
                  type="button"
                  class="scope-option"
                  :class="{ active: form.image_cache_scope === 'private' }"
                  @click="form.image_cache_scope = 'private'"
                >
                  仅私聊
                </button>
              </div>
            </div>
          </div>

          <div class="image-cache-metrics">
            <el-form-item label="保存天数（天）">
              <el-input-number
                v-model="form.image_cache_ttl_days"
                :min="1"
                :max="365"
                :step="1"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="单张图片上限（MB）">
              <el-input-number
                v-model="form.image_cache_max_mb"
                :min="1"
                :max="100"
                :step="1"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="总容量上限（MB）">
              <el-input-number
                v-model="form.image_cache_max_total_mb"
                :min="50"
                :max="10240"
                :step="50"
                style="width: 100%"
              />
            </el-form-item>
            <el-form-item label="定时清理间隔（分钟）">
              <el-input-number
                v-model="form.image_cache_cleanup_interval_minutes"
                :min="5"
                :max="1440"
                :step="15"
                style="width: 100%"
              />
            </el-form-item>
          </div>
          <div class="panel-footnote">
            生效规则：保存后立即热更新生效并同步调整后台定时清理间隔；超过保存天数或超出总容量上限时，系统会按最早缓存时间自动清理旧图片。关闭后已存在且未过期的本地缓存仍可在消息详情中预览。
          </div>
        </el-card>

        <el-card class="page-card runtime-panel runtime-panel-full">
          <template #header>
            <div class="panel-title">Minecraft 通知</div>
          </template>
          <el-form-item label="通知群白名单">
            <el-input
              v-model="minecraftNotifyGroupsRaw"
              type="textarea"
              :rows="4"
              placeholder="每行一个群号，也支持逗号分隔"
            />
          </el-form-item>
          <div class="panel-footnote">
            生效规则：仅在配置了重启通知并通过密钥校验时向这些群推送消息。
          </div>
        </el-card>
      </div>
    </el-form>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { CircleCheckFilled, Connection, MagicStick } from '@element-plus/icons-vue'

import { adminApi } from '../api/admin'

const loading = ref(false)
const saving = ref(false)
const savingImageCache = ref(false)
const loadingImageStats = ref(false)
const cleaningImages = ref(false)
const clearingImages = ref(false)
const testingAi = ref(false)
const textFallbackRaw = ref('')
const visionFallbackRaw = ref('')
const minecraftNotifyGroupsRaw = ref('')
const lastUpdatedAt = ref<Date | null>(null)
const aiTestResult = ref<any | null>(null)

const textModelOptions = [
  'gpt-5.4-mini',
  'gpt-5.4',
  'gpt-5.2',
  'qwen/qwen3.6-plus:free',
  'bytedance-seed/dola-seed-2.0-pro:free',
  'x-ai/grok-code-fast-1:optimized:free',
  'kilo-auto/free',
  'openrouter/free',
]

const visionModelOptions = [
  'gpt-5.4-mini',
  'gpt-5.4',
  'gpt-5.2',
  'qwen/qwen3.6-plus:free',
  'bytedance-seed/dola-seed-2.0-pro:free',
  'openrouter/free',
]

const imageModelOptions = [
  'gpt-image-2',
  'gpt-image-1',
]

const form = reactive({
  ai_base_url: '',
  text_model: '',
  vision_model: '',
  image_model: '',
  default_reply_rate: 100,
  enable_tools: true,
  enable_summary_memory: true,
  summary_only_group: true,
  enable_image_group: true,
  enable_thinking: false,
  max_tokens: 1024,
  temperature: null as number | null,
  top_p: null as number | null,
  presence_penalty: null as number | null,
  frequency_penalty: null as number | null,
  summary_trigger_rounds: 150,
  summary_keep_recent_messages: 16,
  summary_cooldown_seconds: 90,
  summary_min_new_messages: 12,
  max_history: 100,
  enable_image_cache: true,
  image_cache_scope: 'all' as 'all' | 'group' | 'private',
  image_cache_ttl_days: 3,
  image_cache_max_mb: 10,
  image_cache_max_total_mb: 500,
  image_cache_cleanup_interval_minutes: 60,
  log_level: 'INFO',
})

const imageCacheStats = reactive({
  cache_dir: '',
  enabled: true,
  scope: 'all',
  ttl_days: 3,
  max_mb: 10,
  max_total_mb: 500,
  cleanup_interval_minutes: 60,
  file_count: 0,
  expired_count: 0,
  orphan_count: 0,
  valid_bytes: 0,
  total_bytes: 0,
  max_total_bytes: 500 * 1024 * 1024,
  usage_percent: 0,
  last_cleanup_at: null as string | null,
})

const parseLines = (raw: string) =>
  raw
    .split(/\n|,/)
    .map((item) => item.trim())
    .filter(Boolean)

const lastUpdatedText = computed(() => {
  if (!lastUpdatedAt.value) return "-"
  return lastUpdatedAt.value.toLocaleString("zh-CN", { hour12: false })
})

const toolStateText = computed(() => (form.enable_tools ? "工具调用已开启" : "工具调用已关闭"))
const summaryScopeText = computed(() => (form.summary_only_group ? "仅群聊" : "群聊 + 私聊"))
const imageCacheScopeText = computed(() => {
  if (form.image_cache_scope === 'group') return '仅群聊'
  if (form.image_cache_scope === 'private') return '仅私聊'
  return '全部会话'
})
const imageCacheSummaryText = computed(() =>
  form.enable_image_cache
    ? `已开启 · ${imageCacheScopeText.value} · 保留 ${form.image_cache_ttl_days} 天`
    : '已关闭自动落盘',
)
const imageUsagePercent = computed(() =>
  Math.max(0, Math.min(100, Math.round(Number(imageCacheStats.usage_percent || 0)))),
)
const imageUsageStatus = computed(() => {
  if (imageUsagePercent.value >= 95) return 'exception'
  if (imageUsagePercent.value >= 80) return 'warning'
  return undefined
})
const fallbackTextCount = computed(() => parseLines(textFallbackRaw.value).length)
const fallbackVisionCount = computed(() => parseLines(visionFallbackRaw.value).length)

const formatBytes = (bytes?: number | null) => {
  const safe = Number(bytes || 0)
  if (safe <= 0) return '0 B'
  if (safe < 1024) return `${safe} B`
  if (safe < 1024 * 1024) return `${(safe / 1024).toFixed(1)} KB`
  return `${(safe / (1024 * 1024)).toFixed(2)} MB`
}

const applyImageStats = (stats: any) => {
  if (!stats || typeof stats !== 'object') return
  imageCacheStats.cache_dir = String(stats.cache_dir || '')
  imageCacheStats.enabled = Boolean(stats.enabled)
  imageCacheStats.scope = String(stats.scope || 'all')
  imageCacheStats.ttl_days = Number(stats.ttl_days ?? 3)
  imageCacheStats.max_mb = Number(stats.max_mb ?? 10)
  imageCacheStats.max_total_mb = Number(stats.max_total_mb ?? 500)
  imageCacheStats.cleanup_interval_minutes = Number(stats.cleanup_interval_minutes ?? 60)
  imageCacheStats.file_count = Number(stats.file_count ?? 0)
  imageCacheStats.expired_count = Number(stats.expired_count ?? 0)
  imageCacheStats.orphan_count = Number(stats.orphan_count ?? 0)
  imageCacheStats.valid_bytes = Number(stats.valid_bytes ?? 0)
  imageCacheStats.total_bytes = Number(stats.total_bytes ?? 0)
  imageCacheStats.max_total_bytes = Number(stats.max_total_bytes ?? 500 * 1024 * 1024)
  imageCacheStats.usage_percent = Number(stats.usage_percent ?? 0)
  imageCacheStats.last_cleanup_at = stats.last_cleanup_at ? String(stats.last_cleanup_at) : null
}

const loadImageCacheStats = async () => {
  loadingImageStats.value = true
  try {
    const stats = await adminApi.getImageCacheStats()
    applyImageStats(stats)
  } finally {
    loadingImageStats.value = false
  }
}

const setSummaryScope = (onlyGroup: boolean) => {
  form.summary_only_group = onlyGroup
}

const loadData = async () => {
  loading.value = true
  try {
    const [data, stats] = await Promise.all([
      adminApi.getRuntimeConfig(),
      adminApi.getImageCacheStats().catch(() => null),
    ])
    form.ai_base_url = data.ai_base_url || ''
    form.text_model = data.text_model || ''
    form.vision_model = data.vision_model || ''
    form.image_model = data.image_model || ''
    form.default_reply_rate = Number(data.default_reply_rate ?? 100)
    form.enable_tools = Boolean(data.enable_tools)
    form.enable_summary_memory = Boolean(data.enable_summary_memory)
    form.summary_only_group = Boolean(data.summary_only_group)
    form.enable_image_group = Boolean(data.enable_image_group)
    form.enable_thinking = Boolean(data.enable_thinking)
    form.max_tokens = data.max_tokens !== null && data.max_tokens !== undefined ? Number(data.max_tokens) : 1024
    form.temperature = data.temperature !== null && data.temperature !== undefined ? Number(data.temperature) : null
    form.top_p = data.top_p !== null && data.top_p !== undefined ? Number(data.top_p) : null
    form.presence_penalty = data.presence_penalty !== null && data.presence_penalty !== undefined ? Number(data.presence_penalty) : null
    form.frequency_penalty = data.frequency_penalty !== null && data.frequency_penalty !== undefined ? Number(data.frequency_penalty) : null
    form.summary_trigger_rounds = Number(data.summary_trigger_rounds ?? 150)
    form.summary_keep_recent_messages = Number(data.summary_keep_recent_messages ?? 16)
    form.summary_cooldown_seconds = Number(data.summary_cooldown_seconds ?? 90)
    form.summary_min_new_messages = Number(data.summary_min_new_messages ?? 12)
    form.max_history = Number(data.max_history ?? 100)
    form.enable_image_cache = data.enable_image_cache !== undefined ? Boolean(data.enable_image_cache) : true
    const rawScope = String(data.image_cache_scope || 'all').toLowerCase()
    form.image_cache_scope = rawScope === 'group' || rawScope === 'private' ? rawScope : 'all'
    form.image_cache_ttl_days = Number(data.image_cache_ttl_days ?? 3)
    form.image_cache_max_mb = Number(data.image_cache_max_mb ?? 10)
    form.image_cache_max_total_mb = Number(data.image_cache_max_total_mb ?? 500)
    form.image_cache_cleanup_interval_minutes = Number(data.image_cache_cleanup_interval_minutes ?? 60)
    form.log_level = data.log_level ?? 'INFO'
    minecraftNotifyGroupsRaw.value = Array.isArray(data.minecraft_notify_groups)
      ? data.minecraft_notify_groups.join('\n')
      : ''
    textFallbackRaw.value = Array.isArray(data.text_model_fallback)
      ? data.text_model_fallback.join('\n')
      : ''
    visionFallbackRaw.value = Array.isArray(data.vision_model_fallback)
      ? data.vision_model_fallback.join('\n')
      : ''
    if (stats) {
      applyImageStats(stats)
    }
    lastUpdatedAt.value = new Date()
  } finally {
    loading.value = false
  }
}

const validateImageCacheConfig = () => {
  if (Number(form.image_cache_max_total_mb) < Number(form.image_cache_max_mb)) {
    ElMessage.warning('图片缓存总容量上限不能小于单张图片上限')
    return false
  }
  return true
}

const saveImageCacheConfig = async () => {
  if (!validateImageCacheConfig()) return
  savingImageCache.value = true
  try {
    await adminApi.updateRuntimeConfig({
      enable_image_cache: form.enable_image_cache,
      image_cache_scope: form.image_cache_scope,
      image_cache_ttl_days: Number(form.image_cache_ttl_days || 3),
      image_cache_max_mb: Number(form.image_cache_max_mb || 10),
      image_cache_max_total_mb: Number(form.image_cache_max_total_mb || 500),
      image_cache_cleanup_interval_minutes: Number(form.image_cache_cleanup_interval_minutes || 60),
    })
    ElMessage.success('图片缓存配置已保存并热更新生效')
    await loadData()
  } finally {
    savingImageCache.value = false
  }
}

const handleCleanupImageCache = async () => {
  cleaningImages.value = true
  try {
    const res = await adminApi.cleanupImageCache()
    applyImageStats(res.stats)
    const removed = Number(res.removed_count || 0)
    const freed = formatBytes(res.freed_bytes)
    ElMessage.success(
      removed > 0
        ? `已清理 ${removed} 个过期/超限文件，释放 ${freed}`
        : '当前没有需要清理的过期或超限图片',
    )
  } finally {
    cleaningImages.value = false
  }
}

const handleClearImageCache = async () => {
  try {
    await ElMessageBox.confirm(
      '确认清空服务器本地保存的全部图片缓存吗？清空后历史消息中已过期或原链接已失效的图片将无法继续预览。',
      '清空图片缓存',
      {
        type: 'warning',
        confirmButtonText: '确认清空',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  clearingImages.value = true
  try {
    const res = await adminApi.clearImageCache()
    applyImageStats(res.stats)
    ElMessage.success(
      `已清空 ${Number(res.removed_count || 0)} 条缓存，释放 ${formatBytes(res.freed_bytes)}`,
    )
  } finally {
    clearingImages.value = false
  }
}

const save = async () => {
  if (!validateImageCacheConfig()) return
  saving.value = true
  try {
    await adminApi.updateRuntimeConfig({
      ...form,
      max_tokens: form.max_tokens ? Number(form.max_tokens) : 1024,
      temperature: form.temperature !== null && form.temperature !== undefined && (form.temperature as any) !== '' ? Number(form.temperature) : null,
      top_p: form.top_p !== null && form.top_p !== undefined && (form.top_p as any) !== '' ? Number(form.top_p) : null,
      presence_penalty: form.presence_penalty !== null && form.presence_penalty !== undefined && (form.presence_penalty as any) !== '' ? Number(form.presence_penalty) : null,
      frequency_penalty: form.frequency_penalty !== null && form.frequency_penalty !== undefined && (form.frequency_penalty as any) !== '' ? Number(form.frequency_penalty) : null,
      minecraft_notify_groups: parseLines(minecraftNotifyGroupsRaw.value)
        .map((item) => Number(item))
        .filter((item) => Number.isFinite(item) && item > 0),
      text_model_fallback: parseLines(textFallbackRaw.value),
      vision_model_fallback: parseLines(visionFallbackRaw.value),
    })
    ElMessage.success('运行配置已更新')
    await loadData()
  } finally {
    saving.value = false
  }
}

const testAiConnection = async () => {
  testingAi.value = true
  try {
    aiTestResult.value = await adminApi.testRuntimeAi({
      ai_base_url: form.ai_base_url,
      text_model: form.text_model,
      enable_tools: form.enable_tools,
    })
    if (aiTestResult.value?.ok) {
      ElMessage.success('模型连接正常')
    } else {
      ElMessage.warning(aiTestResult.value?.message || '模型连接失败')
    }
  } finally {
    testingAi.value = false
  }
}

onMounted(loadData)
</script>

<style scoped>
.runtime-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.runtime-header {
  margin-bottom: 0;
}

.runtime-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.runtime-updated {
  margin-left: 8px;
  color: #475569;
  font-weight: 500;
}

.runtime-overview {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.runtime-overview-item {
  padding: 12px 14px;
  border: 1px solid rgba(148, 163, 184, 0.22);
  border-radius: 10px;
  background: linear-gradient(160deg, #ffffff 0%, #f8fafc 100%);
  box-shadow: 0 8px 20px rgba(15, 23, 42, 0.05);
  animation: cardLiftIn 380ms ease both;
}

.runtime-overview-item span {
  display: block;
  color: #64748b;
  font-size: 12px;
}

.runtime-overview-item strong {
  display: block;
  margin-top: 6px;
  color: #0f172a;
  font-size: 22px;
  line-height: 1;
}

.runtime-overview-item small {
  display: block;
  margin-top: 8px;
  color: #64748b;
  font-size: 12px;
}

.state-pill {
  margin-top: 8px;
  height: 30px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 0 12px;
  border: 1px solid rgba(244, 63, 94, 0.25);
  background: rgba(244, 63, 94, 0.08);
  color: #be123c;
  transition: all 180ms ease;
}

.state-pill.active {
  border-color: rgba(22, 163, 74, 0.3);
  background: rgba(22, 163, 74, 0.1);
  color: #166534;
}

.state-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
  box-shadow: 0 0 0 0 currentColor;
  animation: pulseDot 1.8s ease-out infinite;
}

.scope-toggle {
  margin-top: 8px;
  display: inline-grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 4px;
  border-radius: 10px;
  background: #e5e7eb;
}

.scope-option {
  border: none;
  min-width: 94px;
  height: 26px;
  border-radius: 8px;
  display: grid;
  place-items: center;
  font-size: 12px;
  color: #64748b;
  background: transparent;
  cursor: pointer;
  user-select: none;
  transition: all 180ms ease;
}

.scope-option.active {
  color: #0f172a;
  background: #ffffff;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.14);
}

.runtime-layout {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 14px;
}

.runtime-panel {
  border-radius: 12px;
  animation: cardLiftIn 420ms ease both;
}

.runtime-panel-full {
  grid-column: 1 / -1;
}

.panel-title {
  font-size: 14px;
  font-weight: 700;
  color: #0f172a;
}

.connection-banner {
  border: 1px solid rgba(148, 163, 184, 0.24);
  border-radius: 10px;
  background: #f8fafc;
  padding: 10px 12px;
  margin-bottom: 12px;
}

.banner-title {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: #475569;
  font-weight: 600;
}

.banner-status {
  margin-top: 8px;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 28px;
  padding: 0 10px;
  border-radius: 999px;
  color: #9f1239;
  background: rgba(244, 63, 94, 0.08);
  border: 1px solid rgba(244, 63, 94, 0.26);
  transition: all 180ms ease;
}

.banner-status.active {
  color: #166534;
  background: rgba(22, 163, 74, 0.1);
  border-color: rgba(22, 163, 74, 0.3);
}

.test-result {
  margin-top: 10px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid rgba(244, 63, 94, 0.24);
  background: rgba(244, 63, 94, 0.07);
  color: #9f1239;
  font-size: 12px;
}

.test-result.ok {
  border-color: rgba(22, 163, 74, 0.28);
  background: rgba(22, 163, 74, 0.08);
  color: #166534;
}

.test-result strong {
  color: inherit;
}

.test-result span {
  color: #334155;
}

.test-result small {
  color: #64748b;
}

.model-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0 12px;
}

.fallback-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0 12px;
}

.fallback-head {
  margin: 2px 0 10px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.fallback-head-item {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 26px;
  padding: 0 10px;
  border-radius: 999px;
  font-size: 12px;
  color: #334155;
  background: #eef2ff;
  border: 1px solid rgba(99, 102, 241, 0.18);
}

.runtime-metrics {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0 10px;
}

.switch-section {
  margin-top: 4px;
  padding: 10px 12px;
  border-radius: 10px;
  background: #f8fafc;
  border: 1px solid rgba(148, 163, 184, 0.2);
}

.switch-title {
  font-size: 12px;
  font-weight: 600;
  color: #475569;
  margin-bottom: 8px;
}

.switch-list {
  display: grid;
  gap: 10px;
}

.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 10px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid rgba(148, 163, 184, 0.2);
  transition: all 180ms ease;
}

.switch-row.active {
  border-color: rgba(var(--theme-primary-rgb), 0.36);
  background: linear-gradient(100deg, rgba(239, 246, 255, 0.8), rgba(232, 250, 245, 0.8));
}

.switch-label {
  color: #0f172a;
  font-size: 13px;
  font-weight: 600;
}

.switch-help {
  color: #64748b;
  font-size: 12px;
  margin-top: 3px;
}

.panel-footnote {
  margin-top: 2px;
  color: #64748b;
  font-size: 12px;
  line-height: 1.5;
}

.panel-header-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.panel-header-left {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.panel-header-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.image-status-pill {
  margin-top: 0;
  min-height: 24px;
  font-size: 12px;
}

.image-stats-banner {
  border: 1px solid rgba(148, 163, 184, 0.24);
  border-radius: 10px;
  background: #f8fafc;
  padding: 12px 14px;
  margin-bottom: 14px;
}

.image-stats-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

.image-stat-cell {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.image-stat-cell span {
  color: #64748b;
  font-size: 12px;
}

.image-stat-cell strong {
  color: #0f172a;
  font-size: 15px;
  font-weight: 700;
  line-height: 1.3;
}

.image-stat-cell small {
  color: #64748b;
  font-size: 11px;
}

.image-usage-bar {
  margin-top: 2px;
}

.image-dir-code {
  display: block;
  padding: 4px 8px;
  border-radius: 6px;
  background: #ffffff;
  border: 1px solid rgba(148, 163, 184, 0.22);
  color: #334155;
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.image-cache-controls {
  display: grid;
  grid-template-columns: 1.2fr 1fr;
  gap: 12px;
  margin-bottom: 14px;
}

.image-scope-box {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid rgba(148, 163, 184, 0.2);
}

.scope-toggle-3 {
  margin-top: 0;
  grid-template-columns: repeat(3, 1fr);
}

.scope-toggle-3 .scope-option {
  min-width: 72px;
  padding: 0 8px;
}

.image-cache-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 0 12px;
}

.connection-panel :deep(.el-form-item__label) {
  color: #334155;
  font-size: 12px;
  font-weight: 600;
}

.connection-form-item :deep(.el-input__wrapper),
.connection-form-item :deep(.el-select__wrapper),
.connection-form-item :deep(.el-textarea__inner) {
  border-radius: 10px;
  border: 1px solid rgba(148, 163, 184, 0.28);
  background: linear-gradient(180deg, #ffffff, #f8fbff);
  box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
  transition: border-color 180ms ease, box-shadow 180ms ease, background 180ms ease;
}

.connection-form-item :deep(.el-textarea__inner) {
  line-height: 1.45;
  min-height: 108px;
}

.connection-form-item :deep(.el-input__wrapper.is-focus),
.connection-form-item :deep(.el-select__wrapper.is-focused),
.connection-form-item :deep(.el-textarea__inner:focus) {
  border-color: rgba(var(--theme-primary-rgb), 0.46);
  box-shadow: 0 0 0 3px rgba(var(--theme-primary-rgb), 0.14);
  background: #ffffff;
}

@keyframes pulseDot {
  0% {
    box-shadow: 0 0 0 0 rgba(15, 23, 42, 0.22);
  }
  70% {
    box-shadow: 0 0 0 7px rgba(15, 23, 42, 0);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(15, 23, 42, 0);
  }
}

@keyframes cardLiftIn {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}

@media (max-width: 1320px) {
  .runtime-overview {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .runtime-layout {
    grid-template-columns: 1fr;
  }

  .runtime-panel-full {
    grid-column: auto;
  }

  .model-grid {
    grid-template-columns: 1fr;
  }

  .fallback-grid {
    grid-template-columns: 1fr;
  }

  .image-stats-grid,
  .image-cache-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .image-cache-controls {
    grid-template-columns: 1fr;
  }
}
</style>
