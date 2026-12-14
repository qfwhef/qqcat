import axios from 'axios'
import { ElMessage } from 'element-plus'

const http = axios.create({
  baseURL: '/admin',
  withCredentials: true,
  timeout: 15000,
})

const formatDetail = (detail: unknown, fallback: string) => {
  if (Array.isArray(detail)) {
    return detail
      .map((item) => item?.msg || item?.message || JSON.stringify(item))
      .join('；')
  }
  return detail ? String(detail) : fallback
}

http.interceptors.response.use(
  (response) => response,
  async (error) => {
    let detail = error?.response?.data?.detail
    if (!detail && error?.response?.data instanceof Blob) {
      try {
        const text = await error.response.data.text()
        const parsed = JSON.parse(text)
        detail = parsed?.detail || text
      } catch {
        // ignore parse failure
      }
    }
    const message = formatDetail(detail, error?.message || '请求失败')
    if (error?.response?.status !== 401) {
      ElMessage.error(message)
    }
    return Promise.reject(error)
  },
)

export default http
