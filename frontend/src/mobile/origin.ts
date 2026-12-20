/** Validate and normalize an explicitly entered computer origin. */
export function normalizeMobileServerOrigin(value: string): string {
  if (!value || value !== value.trim() || !/^https?:\/\//i.test(value)) {
    throw new Error('请输入完整的电脑地址，例如 http://192.168.1.20:8000')
  }

  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    throw new Error('电脑地址格式无效')
  }

  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('电脑地址仅支持 HTTP 或 HTTPS')
  }
  if (!parsed.hostname || parsed.username || parsed.password) {
    throw new Error('电脑地址不能包含账号或密码')
  }
  if (parsed.pathname !== '/' || parsed.search || parsed.hash) {
    throw new Error('请只填写电脑地址，不要包含路径、参数或片段')
  }
  if (parsed.origin === 'null') {
    throw new Error('电脑地址无效')
  }

  return parsed.origin
}
