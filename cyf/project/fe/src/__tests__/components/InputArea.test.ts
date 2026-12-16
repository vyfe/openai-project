import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import messages from '@/locales'

const fileApiMock = vi.hoisted(() => ({ upload: vi.fn() }))
vi.mock('@/services/api', () => ({ fileAPI: fileApiMock }))

import InputArea from '@/components/chat/InputArea.vue'

const i18n = createI18n({ legacy: false, locale: 'zh', messages: messages as never })
const uploadClearFiles = vi.fn()

const stubs = {
  'el-input': {
    props: ['modelValue'],
    emits: ['update:modelValue'],
    template: '<textarea :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />',
  },
  'el-popover': { template: '<div><slot /><slot name="reference" /></div>' },
  'el-upload': {
    name: 'ElUpload',
    props: {
      multiple: Boolean,
      autoUpload: Boolean,
      showFileList: Boolean,
      onChange: Function,
      accept: String,
    },
    setup: () => ({ clearFiles: uploadClearFiles }),
    template: '<div class="upload-stub" />',
  },
  'el-button': { template: '<button><slot /></button>' },
  'el-icon': { template: '<i><slot /></i>' },
  'el-select': { template: '<div><slot /></div>' },
  'el-option': { template: '<div />' },
  'el-checkbox': { template: '<label><slot /></label>' },
}

function mountInputArea(modelValue = '', overrides: Record<string, unknown> = {}) {
  return mount(InputArea, {
    props: {
      modelValue,
      selectedModel: 'test-model',
      selectedModelType: 1,
      selectedModelAllowNet: true,
      isLoading: false,
      enabledTools: [],
      ...overrides,
    },
    global: { plugins: [i18n], stubs },
  })
}

function makeFile(name: string, content = 'x', type = 'text/plain') {
  return new File([content], name, { type })
}

/** 模拟 el-upload 的 multiple 选择：每个文件各触发一次 on-change。 */
function selectFiles(wrapper: ReturnType<typeof mountInputArea>, files: File[]) {
  const onChange = wrapper.findComponent({ name: 'ElUpload' }).props('onChange') as (file: unknown, list: unknown[]) => void
  files.forEach((raw, index) => onChange({ uid: index + 1, name: raw.name, raw }, []))
}

function mockUploadByName() {
  fileApiMock.upload.mockImplementation(async (file: File) => ({
    content: `https://api.chat-h.cc/download/1700000000.1-${file.name}`,
  }))
}

function sentMessage(wrapper: ReturnType<typeof mountInputArea>) {
  const emitted = wrapper.emitted('send-message')
  return emitted?.[0]?.[0] as string | undefined
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('InputArea 多文件上传', () => {
  it('上传控件开启多选且不展示组件自带文件列表', () => {
    const upload = mountInputArea().findComponent({ name: 'ElUpload' })
    expect(upload.props('multiple')).toBe(true)
    expect(upload.props('showFileList')).toBe(false)
  })

  it('上传控件接受图片、PDF、Word/Excel/PPT 与文本/代码文件', () => {
    const accept = mountInputArea().findComponent({ name: 'ElUpload' }).props('accept') as string
    for (const ext of ['.png', '.webp', '.pdf', '.docx', '.xlsx', '.pptx', '.ppt', '.csv', '.json', '.py', '.md']) {
      expect(accept).toContain(ext)
    }
  })

  it('一次选择多个文件时逐个上传，并把全部标记写入消息', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('总结这些文件')
    selectFiles(wrapper, [makeFile('a.txt'), makeFile('b.png', 'img', 'image/png'), makeFile('c.pdf', 'pdf', 'application/pdf')])
    await flushPromises()

    expect(fileApiMock.upload).toHaveBeenCalledTimes(3)
    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(3)

    await wrapper.find('.send-message-btn').trigger('click')

    expect(sentMessage(wrapper)).toBe(
      '总结这些文件'
      + '\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-a.txt]'
      + '\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-b.png]'
      + '\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-c.pdf]',
    )
    const modelUpdates = wrapper.emitted('update:modelValue') || []
    expect(modelUpdates[modelUpdates.length - 1]).toEqual([''])
    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(0)
    expect(uploadClearFiles).toHaveBeenCalled()
  })

  it('只上传文件、不输入文字也能发送', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    selectFiles(wrapper, [makeFile('a.txt'), makeFile('b.txt')])
    await flushPromises()

    await wrapper.find('.send-message-btn').trigger('click')

    expect(sentMessage(wrapper)).toBe(
      '\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-a.txt]'
      + '\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-b.txt]',
    )
  })

  it('上传未完成时不能发送', async () => {
    let resolveUpload: (value: { content: string }) => void = () => {}
    fileApiMock.upload.mockImplementation(() => new Promise((resolve) => { resolveUpload = resolve }))
    const wrapper = mountInputArea('你好')
    selectFiles(wrapper, [makeFile('a.txt')])
    await flushPromises()

    expect((wrapper.find('.send-message-btn').element as HTMLButtonElement).disabled).toBe(true)
    await wrapper.find('textarea').trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('send-message')).toBeUndefined()
    expect(ElMessage.warning).toHaveBeenCalled()

    resolveUpload({ content: 'https://api.chat-h.cc/download/a.txt' })
    await flushPromises()

    expect((wrapper.find('.send-message-btn').element as HTMLButtonElement).disabled).toBe(false)
    await wrapper.find('.send-message-btn').trigger('click')
    expect(sentMessage(wrapper)).toBe('你好\n[FILE_URL:https://api.chat-h.cc/download/a.txt]')
  })

  it('并发上传数不超过 3', async () => {
    const resolvers: Array<(value: { content: string }) => void> = []
    fileApiMock.upload.mockImplementation(() => new Promise((resolve) => { resolvers.push(resolve) }))
    const wrapper = mountInputArea('')
    selectFiles(wrapper, [1, 2, 3, 4, 5].map((n) => makeFile(`f${n}.txt`)))
    await flushPromises()

    expect(fileApiMock.upload).toHaveBeenCalledTimes(3)

    resolvers[0]({ content: 'https://api.chat-h.cc/download/f1.txt' })
    await flushPromises()
    expect(fileApiMock.upload).toHaveBeenCalledTimes(4)

    resolvers.slice(1).forEach((resolve) => resolve({ content: 'https://api.chat-h.cc/download/x.txt' }))
    await flushPromises()
    expect(fileApiMock.upload).toHaveBeenCalledTimes(5)
  })

  it('重复选择同一文件不会重复上传', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    const file = makeFile('a.txt')
    selectFiles(wrapper, [file, file])
    await flushPromises()

    expect(fileApiMock.upload).toHaveBeenCalledTimes(1)
    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(1)
    expect(ElMessage.warning).toHaveBeenCalled()
  })

  it('超过 20 个文件的部分不再入队', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    selectFiles(wrapper, Array.from({ length: 21 }, (_, i) => makeFile(`f${i}.txt`)))
    await flushPromises()

    expect(fileApiMock.upload).toHaveBeenCalledTimes(20)
    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(20)
    expect(ElMessage.warning).toHaveBeenCalled()
  })

  it('上传失败的文件不随消息发送，并提示失败数量', async () => {
    fileApiMock.upload.mockImplementation(async (file: File) => {
      if (file.name === 'bad.txt') {
        throw new Error('文件格式不支持')
      }
      return { content: `https://api.chat-h.cc/download/${file.name}` }
    })
    const wrapper = mountInputArea('分析')
    selectFiles(wrapper, [makeFile('good.txt'), makeFile('bad.txt')])
    await flushPromises()

    expect(wrapper.findAll('.file-preview-tag.is-error')).toHaveLength(1)
    expect(ElMessage.error).toHaveBeenCalledWith('bad.txt: 文件格式不支持')

    await wrapper.find('.send-message-btn').trigger('click')

    expect(sentMessage(wrapper)).toBe('分析\n[FILE_URL:https://api.chat-h.cc/download/good.txt]')
    expect(ElMessage.warning).toHaveBeenCalled()
  })

  it('可以移除单个文件', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('分析')
    selectFiles(wrapper, [makeFile('a.txt'), makeFile('b.txt')])
    await flushPromises()

    await wrapper.findAll('.file-delete-btn')[0].trigger('click')
    await wrapper.find('.send-message-btn').trigger('click')

    expect(sentMessage(wrapper)).toBe('分析\n[FILE_URL:https://api.chat-h.cc/download/1700000000.1-b.txt]')
  })

  it('可以一键清空全部文件', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    selectFiles(wrapper, [makeFile('a.txt'), makeFile('b.txt')])
    await flushPromises()

    await wrapper.find('.upload-popover-header button').trigger('click')

    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(0)
    expect(uploadClearFiles).toHaveBeenCalled()
    expect((wrapper.find('.send-message-btn').element as HTMLButtonElement).disabled).toBe(true)
  })

  it('MD 文件转成 TXT 上传', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    selectFiles(wrapper, [makeFile('note.md', '# 标题', 'text/markdown')])
    await flushPromises()

    const uploaded = fileApiMock.upload.mock.calls[0][0] as File
    expect(uploaded.name).toBe('note.txt')
    expect(uploaded.type).toBe('text/plain')
    expect(await uploaded.text()).toBe('# 标题')
  })

  it('markdown 后缀同样转成 TXT（后端白名单只认 md/txt）', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    selectFiles(wrapper, [makeFile('note.markdown', '# 标题', '')])
    await flushPromises()

    const uploaded = fileApiMock.upload.mock.calls[0][0] as File
    expect(uploaded.name).toBe('note.txt')
  })

  it('超过 20MB 的文件直接拒绝，不发上传请求', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('')
    const big = new File([new Uint8Array(21 * 1024 * 1024)], 'big.txt', { type: 'text/plain' })
    selectFiles(wrapper, [big])
    await flushPromises()

    expect(fileApiMock.upload).not.toHaveBeenCalled()
    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(0)
    expect(ElMessage.error).toHaveBeenCalledWith('文件超过 20MB 上限')
  })

  it('粘贴的附件标记与已上传文件一起发送且不重复', async () => {
    mockUploadByName()
    const wrapper = mountInputArea('看这个 [FILE_URL:https://api.chat-h.cc/download/pasted.png]')
    await flushPromises()
    selectFiles(wrapper, [makeFile('a.txt')])
    await flushPromises()

    expect(wrapper.findAll('.file-preview-tag')).toHaveLength(2)
    await wrapper.find('.send-message-btn').trigger('click')

    const message = sentMessage(wrapper) || ''
    expect(message).toContain('[FILE_URL:https://api.chat-h.cc/download/pasted.png]')
    expect(message).toContain('[FILE_URL:https://api.chat-h.cc/download/1700000000.1-a.txt]')
    expect(message.match(/pasted\.png/g)).toHaveLength(1)
  })

  it('模型不支持附件时不展示上传控件', () => {
    const wrapper = mountInputArea('', { selectedModelAllowNet: false })
    expect(wrapper.findComponent({ name: 'ElUpload' }).exists()).toBe(false)
  })
})
