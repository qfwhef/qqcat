import http from './http'

export interface PagedResult<T = any> {
  items: T[]
  page: number
  page_size: number
  total: number
}

export interface ChatExportResult {
  blob: Blob
  filename: string
  count: number
  total: number
  truncated: boolean
}

const cleanParams = (params: Record<string, unknown>) =>
  Object.fromEntries(
    Object.entries(params).filter(([, value]) => value !== '' && value !== null && value !== undefined),
  )

const parseExportFilename = (disposition: string | undefined, fallback: string) => {
  if (!disposition) return fallback
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim())
    } catch {
      return utf8Match[1].trim()
    }
  }
  const plainMatch = disposition.match(/filename="?([^";]+)"?/i)
  if (plainMatch?.[1]) {
    return plainMatch[1].trim()
  }
  return fallback
}

export const adminApi = {
  login(payload: { qq: number; token: string }) {
    return http.post('/auth/login', payload).then((res) => res.data)
  },
  logout() {
    return http.post('/auth/logout').then((res) => res.data)
  },
  me() {
    return http.get('/auth/me').then((res) => res.data)
  },
  getOverview() {
    return http.get('/overview').then((res) => res.data)
  },
  getHealth() {
    return http.get('/health').then((res) => res.data)
  },
  checkHealth() {
    return http.post('/health/check').then((res) => res.data)
  },
  getScheduledTasks(params: Record<string, unknown>) {
    return http.get<PagedResult>('/scheduled-tasks', { params: cleanParams(params) }).then((res) => res.data)
  },
  createScheduledTask(payload: Record<string, unknown>) {
    return http.post('/scheduled-tasks', payload).then((res) => res.data)
  },
  updateScheduledTask(taskId: number, payload: Record<string, unknown>) {
    return http.put(`/scheduled-tasks/${taskId}`, payload).then((res) => res.data)
  },
  deleteScheduledTask(taskId: number) {
    return http.delete(`/scheduled-tasks/${taskId}`).then((res) => res.data)
  },
  runScheduledTaskNow(taskId: number) {
    return http.post(`/scheduled-tasks/${taskId}/run`).then((res) => res.data)
  },
  getRuntimeConfig() {
    return http.get('/runtime-config').then((res) => res.data)
  },
  updateRuntimeConfig(payload: Record<string, unknown>) {
    return http.put('/runtime-config', payload).then((res) => res.data)
  },
  testRuntimeAi(payload: Record<string, unknown>) {
    return http.post('/runtime-config/test-ai', payload).then((res) => res.data)
  },
  getImageCacheStats() {
    return http.get('/image-cache/stats').then((res) => res.data)
  },
  cleanupImageCache() {
    return http.post('/image-cache/cleanup').then((res) => res.data)
  },
  clearImageCache() {
    return http.post('/image-cache/clear').then((res) => res.data)
  },
  getPrompts() {
    return http.get('/prompts').then((res) => res.data)
  },
  getPromptDefaults() {
    return http.get('/prompts/defaults').then((res) => res.data)
  },
  updatePrompts(payload: Record<string, unknown>) {
    return http.put('/prompts', payload).then((res) => res.data)
  },
  getSecrets() {
    return http.get<PagedResult>('/secrets').then((res) => res.data)
  },
  getTools() {
    return http.get<PagedResult>('/tools').then((res) => res.data)
  },
  createHttpTool(payload: Record<string, unknown>) {
    return http.post('/tools/http', payload).then((res) => res.data)
  },
  createPythonTool(payload: Record<string, unknown>) {
    return http.post('/tools/python', payload).then((res) => res.data)
  },
  updateTool(toolName: string, payload: Record<string, unknown>) {
    return http.put(`/tools/${toolName}`, payload).then((res) => res.data)
  },
  deleteTool(toolName: string) {
    return http.delete(`/tools/${toolName}`).then((res) => res.data)
  },
  getMcpServers() {
    return http.get<PagedResult>('/mcp-servers').then((res) => res.data)
  },
  createMcpServer(payload: Record<string, unknown>) {
    return http.post('/mcp-servers', payload).then((res) => res.data)
  },
  updateMcpServer(serverName: string, payload: Record<string, unknown>) {
    return http.put(`/mcp-servers/${serverName}`, payload).then((res) => res.data)
  },
  deleteMcpServer(serverName: string) {
    return http.delete(`/mcp-servers/${serverName}`).then((res) => res.data)
  },
  testMcpServer(serverName: string) {
    return http.post(`/mcp-servers/${serverName}/test`).then((res) => res.data)
  },
  refreshMcpTools(serverName: string) {
    return http.post(`/mcp-servers/${serverName}/refresh-tools`).then((res) => res.data)
  },
  installMcpPreset(presetName: string) {
    return http.post(`/mcp-presets/${presetName}/install`).then((res) => res.data)
  },
  downloadMcpNpmPackage(payload: { package_name: string }) {
    return http.post('/mcp-downloads/npm', payload).then((res) => res.data)
  },
  getMcpTools(params: Record<string, unknown> = {}) {
    return http.get<PagedResult>('/mcp-tools', { params: cleanParams(params) }).then((res) => res.data)
  },
  getMcpToolCallLogs(params: Record<string, unknown> = {}) {
    return http.get<PagedResult>('/mcp-tool-call-logs', { params: cleanParams(params) }).then((res) => res.data)
  },
  updateMcpTool(exposedToolName: string, payload: Record<string, unknown>) {
    return http.put(`/mcp-tools/${exposedToolName}`, payload).then((res) => res.data)
  },
  updateSecret(secretKey: string, payload: { secret_value: string; value_hint?: string }) {
    return http.put(`/secrets/${secretKey}`, payload).then((res) => res.data)
  },
  getAdminUsers() {
    return http.get<PagedResult>('/admin-users').then((res) => res.data)
  },
  createAdminUser(payload: { user_id: number; nickname?: string; is_active: boolean }) {
    return http.post('/admin-users', payload).then((res) => res.data)
  },
  updateAdminUser(userId: number, payload: { nickname?: string; is_active?: boolean }) {
    return http.put(`/admin-users/${userId}`, payload).then((res) => res.data)
  },
  getBlocklist() {
    return http.get('/blocklist').then((res) => res.data)
  },
  updateBlocklist(payload: { blocked_groups?: number[]; blocked_users?: number[] }) {
    return http.put('/blocklist', payload).then((res) => res.data)
  },
  getGroupConfigs(params: Record<string, unknown>) {
    return http.get<PagedResult>('/group-configs', { params: cleanParams(params) }).then((res) => res.data)
  },
  updateGroupConfig(groupId: number, payload: Record<string, unknown>) {
    return http.put(`/group-configs/${groupId}`, payload).then((res) => res.data)
  },
  getPrivateConfigs(params: Record<string, unknown>) {
    return http.get<PagedResult>('/private-configs', { params: cleanParams(params) }).then((res) => res.data)
  },
  updatePrivateConfig(userId: number, payload: Record<string, unknown>) {
    return http.put(`/private-configs/${userId}`, payload).then((res) => res.data)
  },
  getGroupMessages(params: Record<string, unknown>) {
    return http.get<PagedResult>('/messages/group', { params: cleanParams(params) }).then((res) => res.data)
  },
  exportGroupMessages(sessionId: number, params: Record<string, unknown>): Promise<ChatExportResult> {
    const ext = String(params.format || 'md')
    return http
      .get<Blob>(`/messages/group/${sessionId}/export`, {
        params: cleanParams(params),
        responseType: 'blob',
        timeout: 60000,
      })
      .then((res) => ({
        blob: res.data,
        filename: parseExportFilename(res.headers['content-disposition'], `chat_group_${sessionId}.${ext}`),
        count: Number(res.headers['x-export-count'] || 0),
        total: Number(res.headers['x-export-total'] || 0),
        truncated: String(res.headers['x-export-truncated'] || '0') === '1',
      }))
  },
  getGroupMessageDetail(sessionId: number, messageId: number) {
    return http.get(`/messages/group/${sessionId}/${messageId}`).then((res) => res.data)
  },
  updateGroupMessage(sessionId: number, messageId: number, payload: Record<string, unknown>) {
    return http.put(`/messages/group/${sessionId}/${messageId}`, payload).then((res) => res.data)
  },
  deleteGroupMessages(sessionId: number, messageIds: number[]) {
    return http.post(`/messages/group/${sessionId}/batch-delete`, { message_ids: messageIds }).then((res) => res.data)
  },
  restoreGroupMessages(sessionId: number, messageIds: number[]) {
    return http.post(`/messages/group/${sessionId}/restore`, { message_ids: messageIds }).then((res) => res.data)
  },
  clearGroupMessages(sessionId: number) {
    return http.post(`/messages/group/${sessionId}/clear`).then((res) => res.data)
  },
  getGroupMessageSessions(params: Record<string, unknown> = {}) {
    return http.get<PagedResult>('/message-sessions/group', { params: cleanParams(params) }).then((res) => res.data)
  },
  deleteGroupMessageSession(sessionId: number) {
    return http.delete(`/message-sessions/group/${sessionId}`).then((res) => res.data)
  },
  getPrivateMessages(params: Record<string, unknown>) {
    return http.get<PagedResult>('/messages/private', { params: cleanParams(params) }).then((res) => res.data)
  },
  exportPrivateMessages(sessionId: number, params: Record<string, unknown>): Promise<ChatExportResult> {
    const ext = String(params.format || 'md')
    return http
      .get<Blob>(`/messages/private/${sessionId}/export`, {
        params: cleanParams(params),
        responseType: 'blob',
        timeout: 60000,
      })
      .then((res) => ({
        blob: res.data,
        filename: parseExportFilename(res.headers['content-disposition'], `chat_private_${sessionId}.${ext}`),
        count: Number(res.headers['x-export-count'] || 0),
        total: Number(res.headers['x-export-total'] || 0),
        truncated: String(res.headers['x-export-truncated'] || '0') === '1',
      }))
  },
  getPrivateMessageDetail(sessionId: number, messageId: number) {
    return http.get(`/messages/private/${sessionId}/${messageId}`).then((res) => res.data)
  },
  updatePrivateMessage(sessionId: number, messageId: number, payload: Record<string, unknown>) {
    return http.put(`/messages/private/${sessionId}/${messageId}`, payload).then((res) => res.data)
  },
  deletePrivateMessages(sessionId: number, messageIds: number[]) {
    return http.post(`/messages/private/${sessionId}/batch-delete`, { message_ids: messageIds }).then((res) => res.data)
  },
  restorePrivateMessages(sessionId: number, messageIds: number[]) {
    return http.post(`/messages/private/${sessionId}/restore`, { message_ids: messageIds }).then((res) => res.data)
  },
  clearPrivateMessages(sessionId: number) {
    return http.post(`/messages/private/${sessionId}/clear`).then((res) => res.data)
  },
  getPrivateMessageSessions(params: Record<string, unknown> = {}) {
    return http.get<PagedResult>('/message-sessions/private', { params: cleanParams(params) }).then((res) => res.data)
  },
  deletePrivateMessageSession(sessionId: number) {
    return http.delete(`/message-sessions/private/${sessionId}`).then((res) => res.data)
  },
  getGroupSummaries(params: Record<string, unknown>) {
    return http.get<PagedResult>('/summaries/group', { params: cleanParams(params) }).then((res) => res.data)
  },
  createGroupSummary(payload: Record<string, unknown>) {
    return http.post('/summaries/group', payload).then((res) => res.data)
  },
  updateGroupSummary(summaryId: number, payload: Record<string, unknown>) {
    return http.put(`/summaries/group/${summaryId}`, payload).then((res) => res.data)
  },
  deleteGroupSummary(summaryId: number) {
    return http.delete(`/summaries/group/${summaryId}`).then((res) => res.data)
  },
  getPrivateSummaries(params: Record<string, unknown>) {
    return http.get<PagedResult>('/summaries/private', { params: cleanParams(params) }).then((res) => res.data)
  },
  createPrivateSummary(payload: Record<string, unknown>) {
    return http.post('/summaries/private', payload).then((res) => res.data)
  },
  updatePrivateSummary(summaryId: number, payload: Record<string, unknown>) {
    return http.put(`/summaries/private/${summaryId}`, payload).then((res) => res.data)
  },
  deletePrivateSummary(summaryId: number) {
    return http.delete(`/summaries/private/${summaryId}`).then((res) => res.data)
  },
  getAiCallLogs(params: Record<string, unknown>) {
    return http.get<PagedResult>('/ai-call-logs', { params: cleanParams(params) }).then((res) => res.data)
  },
}
