// 前端 chunk 加载失败兜底。
//
// 背景：EdgeOne 的 SPA 全路径回退（/* → /index.html）会把已被新部署删除的
// /assets/<hash>.js 返回成 200 + text/html，浏览器因此报
// "Failed to fetch dynamically imported module" / MIME type of "text/html"。
// 实测这类响应的边缘 Age 可达约 14 天，靠刷新并不能保证自愈。
//
// 策略：会话内第一次遇到 chunk 加载失败自动 reload 一次；reload 后仍失败
// （sessionStorage 已记标记）则展示「页面需要刷新」的手动刷新提示，
// 绝不做第二次自动刷新，避免刷新循环。
//
// 判定"已尝试"用的是 sessionStorage 标记，而不是时间窗：慢重载（耗时超过
// 任何常见时间窗）同样会被正确识别为"已经重载过"。

const RELOAD_KEY = 'chunk_reload_attempted'
const NOTICE_ID = 'chunk-reload-notice'

// 动态 import 失败的常见文案（浏览器与打包器措辞不一，大小写不敏感匹配）
const CHUNK_ERROR_PATTERNS = [
  'failed to fetch dynamically imported module',
  'importing a module script failed',
  'error loading dynamically imported module',
]

export type ChunkReload = () => void
export type ChunkNotify = (reload?: ChunkReload) => void

export interface ChunkRecoveryDeps {
  /** 默认 window.sessionStorage；传 null 表示没有可用存储。 */
  storage?: Storage | null
  /** 默认 window.location.reload */
  reload?: ChunkReload
  /** 默认 showReloadNotice */
  notify?: ChunkNotify
  /** 默认 window；仅 installChunkRecovery 使用（监听 vite:preloadError） */
  target?: EventTarget
}

export interface ChunkRecoveryRouter {
  onError: (handler: (error: unknown) => void) => void
}

/** 同一页面内只处理第一次失败；vite:preloadError 与 router.onError 常同时触发。 */
let handled = false

/** 判断错误是否为"动态 chunk 加载失败"，是则需要兜底刷新。 */
export function isChunkLoadError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')
  const normalized = message.toLowerCase()
  return CHUNK_ERROR_PATTERNS.some((pattern) => normalized.includes(pattern))
}

function resolveStorage(deps: ChunkRecoveryDeps): Storage | null {
  if (deps.storage !== undefined) return deps.storage
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null
  } catch {
    // 隐私模式等场景下访问 sessionStorage 会抛异常
    return null
  }
}

function defaultReload(): void {
  window.location.reload()
}

/** 提示失败不能反过来打断恢复流程，否则会把原始错误盖掉。 */
function safeNotify(notify: ChunkNotify, reload: ChunkReload): void {
  try {
    notify(reload)
  } catch (err) {
    console.error('[chunkRecovery] 展示刷新提示失败', err)
  }
}

/**
 * chunk 加载失败的处理入口。
 * - reloaded：首次失败，已写入标记并触发一次自动刷新
 * - blocked：本次不再自动刷新（已重载过 / 存储不可用），已展示手动刷新提示
 * - ignored：同一页面内已经处理过，忽略（不重复提示）
 */
export function recoverFromChunkError(deps: ChunkRecoveryDeps = {}): 'reloaded' | 'blocked' | 'ignored' {
  if (handled) return 'ignored'
  handled = true

  const reload = deps.reload ?? defaultReload
  const notify = deps.notify ?? showReloadNotice
  const storage = resolveStorage(deps)

  if (!storage) {
    safeNotify(notify, reload)
    return 'blocked'
  }

  let alreadyAttempted = false
  try {
    // 标记存在即视为"已尝试"，不校验取值：慢重载后标记同样有效
    alreadyAttempted = storage.getItem(RELOAD_KEY) !== null
  } catch {
    safeNotify(notify, reload)
    return 'blocked'
  }

  if (alreadyAttempted) {
    safeNotify(notify, reload)
    return 'blocked'
  }

  try {
    // 先落标记再刷新：刷新失败时也不会退化成无限刷新循环
    storage.setItem(RELOAD_KEY, String(Date.now()))
  } catch {
    safeNotify(notify, reload)
    return 'blocked'
  }

  try {
    reload()
  } catch {
    // 刷新本身失败：标记已写入且保持不变（不再允许自动重试），
    // 降级为提示用户手动刷新。
    safeNotify(notify, reload)
    return 'blocked'
  }
  return 'reloaded'
}

/**
 * 展示"页面需要刷新"提示。
 * 用原生 DOM 实现，不依赖 Vue / Element Plus / app 是否已经 mount；
 * 固定 id 保证幂等，重复调用只把焦点移回按钮。
 */
export function showReloadNotice(reload?: ChunkReload): void {
  const doc = typeof document !== 'undefined' ? document : undefined
  if (!doc || !doc.body) return

  const existing = doc.getElementById(NOTICE_ID)
  if (existing) {
    const button = existing.querySelector('button')
    if (button instanceof HTMLElement) button.focus()
    return
  }

  const doReload = reload ?? defaultReload

  const overlay = doc.createElement('div')
  overlay.id = NOTICE_ID
  overlay.setAttribute('role', 'alertdialog')
  overlay.setAttribute('aria-modal', 'true')
  overlay.setAttribute('aria-labelledby', `${NOTICE_ID}-title`)
  overlay.setAttribute('aria-describedby', `${NOTICE_ID}-desc`)
  overlay.style.cssText = [
    'position:fixed',
    'inset:0',
    'z-index:99999',
    'display:flex',
    'align-items:center',
    'justify-content:center',
    'background:rgba(0,0,0,0.55)',
  ].join(';')

  const panel = doc.createElement('div')
  panel.style.cssText = [
    'max-width:420px',
    'margin:24px',
    'padding:24px',
    'border-radius:12px',
    'background:#ffffff',
    'color:#1f2329',
    'box-shadow:0 12px 40px rgba(0,0,0,0.25)',
    'font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif',
  ].join(';')

  const title = doc.createElement('h2')
  title.id = `${NOTICE_ID}-title`
  title.textContent = '页面需要刷新'
  title.style.cssText = 'margin:0 0 12px;font-size:18px;font-weight:600;'

  const description = doc.createElement('p')
  description.id = `${NOTICE_ID}-desc`
  description.textContent = '当前页面加载的是旧版本资源，继续操作会失败。请刷新页面后再试。'
  description.style.cssText = 'margin:0 0 20px;font-size:14px;line-height:1.6;color:#4e5969;'

  const button = doc.createElement('button')
  button.type = 'button'
  button.textContent = '刷新页面'
  button.style.cssText = [
    'padding:8px 20px',
    'border:none',
    'border-radius:8px',
    'background:#165dff',
    'color:#ffffff',
    'font-size:14px',
    'cursor:pointer',
  ].join(';')
  button.addEventListener('click', () => doReload())

  panel.appendChild(title)
  panel.appendChild(description)
  panel.appendChild(button)
  overlay.appendChild(panel)
  doc.body.appendChild(overlay)
  button.focus()
}

/**
 * 安装 chunk 加载失败兜底。
 * 必须在 app.use(router) 之前调用 —— use(router) 会触发首次导航，
 * 那时路由懒加载 chunk 就可能开始加载。
 */
export function installChunkRecovery(router: ChunkRecoveryRouter, deps: ChunkRecoveryDeps = {}): void {
  const target = deps.target ?? (typeof window !== 'undefined' ? window : undefined)
  if (!target) return

  target.addEventListener('vite:preloadError', (event: Event) => {
    // vite:preloadError 是可取消事件：preventDefault 可阻止它继续抛成未捕获异常
    event.preventDefault?.()
    recoverFromChunkError(deps)
  })

  router.onError((error) => {
    if (isChunkLoadError(error)) {
      recoverFromChunkError(deps)
      return
    }
    // Vue Router 只要注册了 onError 就不再执行默认的 console.error，
    // 普通路由 / 守卫异常必须由我们自己上报，否则错误会被静默吞掉。
    console.error(error)
  })
}
