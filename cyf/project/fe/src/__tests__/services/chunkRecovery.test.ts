import { afterEach, describe, expect, it, vi } from 'vitest'

// 模块内部有"本页只处理一次"的状态机，测试之间用 resetModules + 动态 import 隔离。
const loadModule = async () => {
  vi.resetModules()
  return import('@/services/chunkRecovery')
}

class MemoryStorage implements Storage {
  private store = new Map<string, string>()

  get length(): number {
    return this.store.size
  }

  clear(): void {
    this.store.clear()
  }

  getItem(key: string): string | null {
    return this.store.has(key) ? (this.store.get(key) as string) : null
  }

  key(index: number): string | null {
    return Array.from(this.store.keys())[index] ?? null
  }

  removeItem(key: string): void {
    this.store.delete(key)
  }

  setItem(key: string, value: string): void {
    this.store.set(key, String(value))
  }
}

const RELOAD_KEY = 'chunk_reload_attempted'

afterEach(() => {
  vi.resetModules()
  document.body.innerHTML = ''
})

describe('chunk 加载失败识别', () => {
  it('匹配三种动态 import 失败文案', async () => {
    const { isChunkLoadError } = await loadModule()
    expect(isChunkLoadError(new Error('Failed to fetch dynamically imported module: https://cdn/a.js'))).toBe(true)
    expect(isChunkLoadError(new Error('Importing a module script failed.'))).toBe(true)
    expect(isChunkLoadError(new Error('error loading dynamically imported module'))).toBe(true)
  })

  it('大小写不敏感，普通错误不匹配', async () => {
    const { isChunkLoadError } = await loadModule()
    expect(isChunkLoadError(new Error('FAILED TO FETCH DYNAMICALLY IMPORTED MODULE'))).toBe(true)
    expect(isChunkLoadError(new Error('boom'))).toBe(false)
    expect(isChunkLoadError(new TypeError('x is not a function'))).toBe(false)
    expect(isChunkLoadError(undefined)).toBe(false)
  })
})

describe('chunk 失败恢复状态机', () => {
  it('首次失败写入标记并只刷新一次', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = new MemoryStorage()
    const reload = vi.fn()
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('reloaded')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(storage.getItem(RELOAD_KEY)).not.toBeNull()
    expect(notify).not.toHaveBeenCalled()
  })

  it('同页重复触发只处理一次，第二次返回 ignored 且不重复提示', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = new MemoryStorage()
    const reload = vi.fn()
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('reloaded')
    expect(recoverFromChunkError({ storage, reload, notify })).toBe('ignored')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(notify).not.toHaveBeenCalled()
  })

  it('刷新后仍失败：新模块实例读到标记则不刷新，只提示手动刷新', async () => {
    const storage = new MemoryStorage()
    const reload = vi.fn()
    const notify = vi.fn()

    const first = await loadModule()
    expect(first.recoverFromChunkError({ storage, reload, notify })).toBe('reloaded')

    // 模拟页面重载后再次失败：模块重新求值，sessionStorage 标记仍在
    const second = await loadModule()
    expect(second.recoverFromChunkError({ storage, reload, notify })).toBe('blocked')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(notify).toHaveBeenCalledTimes(1)
  })

  it('标记值非法也按"已尝试"处理，不再自动刷新', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = new MemoryStorage()
    storage.setItem(RELOAD_KEY, 'not-a-timestamp')
    const reload = vi.fn()
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('blocked')
    expect(reload).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledTimes(1)
  })

  it('读取存储抛异常时不刷新，只提示', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = {
      getItem: () => {
        throw new Error('storage denied')
      },
      setItem: () => undefined,
    } as unknown as Storage
    const reload = vi.fn()
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('blocked')
    expect(reload).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledTimes(1)
  })

  it('写入存储抛异常时不刷新，只提示', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = {
      getItem: () => null,
      setItem: () => {
        throw new Error('quota exceeded')
      },
    } as unknown as Storage
    const reload = vi.fn()
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('blocked')
    expect(reload).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledTimes(1)
  })

  it('reload 抛异常时降级为提示手动刷新，不进入循环', async () => {
    const { recoverFromChunkError } = await loadModule()
    const storage = new MemoryStorage()
    const reload = vi.fn(() => {
      throw new Error('reload failed')
    })
    const notify = vi.fn()

    expect(recoverFromChunkError({ storage, reload, notify })).toBe('blocked')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(notify).toHaveBeenCalledTimes(1)
    // 标记已写入且保持不变：重载后不会再次自动刷新
    expect(storage.getItem(RELOAD_KEY)).not.toBeNull()
    expect(recoverFromChunkError({ storage, reload, notify })).toBe('ignored')
    expect(reload).toHaveBeenCalledTimes(1)
    expect(notify).toHaveBeenCalledTimes(1)
  })
})

describe('installChunkRecovery', () => {
  it('vite:preloadError 事件被 preventDefault 并触发恢复', async () => {
    const { installChunkRecovery } = await loadModule()
    const target = new EventTarget()
    const storage = new MemoryStorage()
    const reload = vi.fn()
    const notify = vi.fn()
    const router = { onError: vi.fn() }

    installChunkRecovery(router, { storage, reload, notify, target })

    const event = new Event('vite:preloadError', { cancelable: true })
    target.dispatchEvent(event)

    expect(event.defaultPrevented).toBe(true)
    expect(reload).toHaveBeenCalledTimes(1)
  })

  it('普通路由错误不触发恢复，但保留默认的 console.error 上报', async () => {
    const { installChunkRecovery } = await loadModule()
    const target = new EventTarget()
    const storage = new MemoryStorage()
    const reload = vi.fn()
    const notify = vi.fn()
    const router = { onError: vi.fn() }
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

    try {
      installChunkRecovery(router, { storage, reload, notify, target })

      const handler = router.onError.mock.calls[0][0] as (error: unknown) => void
      const normal = new Error('boom')
      handler(normal)
      expect(reload).not.toHaveBeenCalled()
      expect(notify).not.toHaveBeenCalled()
      // Vue Router 注册 onError 后不再执行默认 console.error，必须由我们自己上报
      expect(consoleError).toHaveBeenCalledWith(normal)

      handler(new Error('Failed to fetch dynamically imported module'))
      expect(reload).toHaveBeenCalledTimes(1)
      // chunk 错误走恢复流程，不按普通错误上报
      expect(consoleError).toHaveBeenCalledTimes(1)
    } finally {
      consoleError.mockRestore()
    }
  })

  it('真实 vue-router：守卫抛错时 console.error 被调用且不会自动刷新', async () => {
    const { createRouter, createMemoryHistory } = await import('vue-router')
    const { installChunkRecovery } = await loadModule()
    const reload = vi.fn()
    const notify = vi.fn()
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})

    try {
      const router = createRouter({
        history: createMemoryHistory(),
        routes: [{ path: '/', name: 'home', component: { template: '<div />' } }]
      })
      const guardError = new Error('guard boom')
      router.beforeEach(() => {
        throw guardError
      })

      installChunkRecovery(router, {
        storage: new MemoryStorage(),
        reload,
        notify,
        target: new EventTarget()
      })

      await expect(router.push('/')).rejects.toThrow('guard boom')
      // 必须由我们自己的 onError 回调上报（Vue Router 注册 onError 后不再走默认 console.error）
      expect(consoleError).toHaveBeenCalledWith(guardError)
      expect(reload).not.toHaveBeenCalled()
    } finally {
      consoleError.mockRestore()
    }
  })
})

describe('showReloadNotice', () => {
  it('未挂载应用时也能创建提示，按钮点击触发刷新', async () => {
    const { showReloadNotice } = await loadModule()
    const reload = vi.fn()

    showReloadNotice(reload)

    const root = document.getElementById('chunk-reload-notice')
    expect(root).not.toBeNull()
    expect(root?.getAttribute('role')).toBe('alertdialog')
    expect(root?.getAttribute('aria-modal')).toBe('true')
    expect(root?.textContent).toContain('页面需要刷新')
    expect(root?.textContent).toContain('当前页面加载的是旧版本资源，继续操作会失败。请刷新页面后再试。')

    const button = root?.querySelector('button') as HTMLButtonElement
    expect(button.textContent).toBe('刷新页面')
    button.click()
    expect(reload).toHaveBeenCalledTimes(1)
  })

  it('重复调用不重复插入，只聚焦已有提示', async () => {
    const { showReloadNotice } = await loadModule()
    const reload = vi.fn()

    showReloadNotice(reload)
    showReloadNotice(reload)

    expect(document.querySelectorAll('#chunk-reload-notice').length).toBe(1)
  })
})
