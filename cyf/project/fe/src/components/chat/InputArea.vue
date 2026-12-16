<template>
  <div :class="['input-area', {'input-area-mobile': props.isMobile, 'always-fixed-bottom': props.isMobile}]">
    <div class="input-container">
      <!-- 文件预览区域 -->
      <div v-if="displayFiles.length > 0" class="file-preview-area">
        <div
          v-for="file in displayFiles"
          :key="file.key"
          :class="['file-preview-tag', { 'is-uploading': file.status === 'pending' || file.status === 'uploading', 'is-error': file.status === 'error' }]"
          :title="file.error || file.name"
        >
          <!-- 图片预览 -->
          <img v-if="file.isImage && file.url" :src="file.url" class="file-preview-thumb" alt="preview" />
          <!-- 非图片文件图标：上传中显示加载动画 -->
          <div v-else class="file-preview-icon">
            <el-icon v-if="file.status === 'pending' || file.status === 'uploading'" class="is-loading"><Loading /></el-icon>
            <el-icon v-else><Document /></el-icon>
          </div>
          <!-- 文件名 -->
          <span class="file-preview-name">{{ file.name }}</span>
          <!-- 删除按钮 -->
          <el-button class="file-delete-btn" :icon="Close" size="small" circle :aria-label="t('chat.removeFile')" :title="t('chat.removeFile')" @click="removeFile(file)" />
        </div>
      </div>

      <el-input
        v-model="inputMessage"
        type="textarea"
        :rows="3"
        :placeholder="`${t('chat.inputPlaceholder')} (${sendPreference === 'enter' ? t('chat.enterToSendHint') : t('chat.enterToNewlineHint')})`"
        class="message-input"
        @keydown="handleKeydown"
      />
      <div class="input-addons">
        <!-- 图片模型尺寸选择下拉框 -->
        <div v-if="isImageModel" class="image-size-control">
          <el-select
            v-model="selectedImageSize"
            placeholder="选择图片尺寸"
            class="image-size-select"
            size="default"
          >
            <el-option
              v-for="size in imageSizeOptions"
              :key="size.value"
              :label="size.label"
              :value="size.value"
            />
          </el-select>
        </div>

          <div class="input-actions">
            <!-- 将按钮放入编组容器中 -->
            <div class="button-group">
            <!-- 文件上传按钮移到输入框上方，右侧 -->
            <el-popover v-if="canUploadAttachment" placement="top-start" :width="280" trigger="click" v-model:visible="showUploadPopover">
              <template #reference>
                <el-button class="upload-trigger-btn" :icon="Plus" size="large" :aria-label="t('chat.uploadFile')" :title="t('chat.uploadFile')" />
              </template>
              <div class="upload-popover-content">
                <div class="upload-popover-header">
                  <span>{{ t('chat.uploadFile') }}<template v-if="attachments.length > 0">（{{ attachments.length }}/{{ MAX_ATTACHMENTS }}）</template></span>
                  <el-button v-if="attachments.length > 0" type="danger" size="small" text @click="clearFiles">{{ t('chat.clear') }}</el-button>
                </div>
                <el-upload ref="uploadRef" drag multiple :auto-upload="false" :show-file-list="false" :on-change="handleFileChange"
                  :accept="UPLOAD_ACCEPT">
                  <el-icon><upload-filled /></el-icon>
                  <div class="el-upload__text">{{ t('chat.dragDropOrClickUpload') }}</div>
                </el-upload>
                <div class="upload-popover-hint">{{ t('chat.uploadMultipleHint', { max: MAX_ATTACHMENTS }) }}</div>
              </div>
            </el-popover>

            <!-- 服务端本地搜索工具，不依赖模型原生联网能力 -->
            <el-popover v-if="canUseWebSearch" placement="top-start" :width="180" trigger="click">
              <template #reference>
                <el-button
                  class="tool-trigger-btn"
                  :type="webSearchEnabled ? 'primary' : 'default'"
                  :icon="Search"
                  size="large"
                  :aria-label="t('chat.webSearch')"
                  :title="t('chat.webSearch')"
                />
              </template>
              <el-checkbox v-model="webSearchEnabled">{{ t('chat.webSearch') }}</el-checkbox>
              <div class="tool-hint">{{ t('chat.webSearchHint') }}</div>
            </el-popover>

            <el-button
              v-if="props.isLoading && props.streamEnabled"
              type="danger"
              class="stop-stream-btn"
              :icon="CircleClose"
              @click="emit('stop-stream')"
            >
              {{ t('chat.stopStream') }}
            </el-button>
            <el-button
              type="success"
              class="send-message-btn"
              :icon="Position"
              :disabled="(!inputMessage.trim() && readyAttachments.length === 0 && pastedFiles.length === 0) || isLoading || isUploading"
              @click="sendMessage"
            >
              {{ t('chat.send') }}
            </el-button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { ElMessage } from 'element-plus'
import {
  UploadFilled,
  Position,
  Plus,
  Document,
  Close,
  CircleClose,
  Search,
  Loading
} from '@element-plus/icons-vue'
import { fileAPI } from '@/services/api'
import { normalizeFileUrl } from '@/services/backendUrl'
import { Props, FileUploadResponse } from '@/components/chat/types'

// 上传队列里的单个附件
type AttachmentStatus = 'pending' | 'uploading' | 'success' | 'error'

interface Attachment {
  id: string
  dedupeKey: string
  name: string
  url: string
  isImage: boolean
  status: AttachmentStatus
  error: string
  raw: File
}

// 从输入框粘贴的 [FILE_URL:...] 标记还原出的附件
interface ExtractedFile {
  url: string
  name: string
  isImage: boolean
}

// 预览区统一展示的条目
interface DisplayFile {
  key: string
  name: string
  url: string
  isImage: boolean
  status: AttachmentStatus
  error: string
  attachment?: Attachment
  pasted?: ExtractedFile
}

const MAX_ATTACHMENTS = 20
const MAX_CONCURRENT_UPLOADS = 3
/** 与后端 /download 的单文件上限保持一致（20MB） */
const MAX_FILE_SIZE = 20 * 1024 * 1024

/**
 * 允许上传的附件类型，与后端 runtime.ALLOWED_UPLOAD_EXTENSIONS 保持一致：
 * 图片（模型直接看图）、文档（后端提取文本/扫描页转图片）、文本与代码（内联文本）。
 */
const UPLOAD_ACCEPT = [
  // 图片
  '.png', '.jpg', '.jpeg', '.gif', '.webp',
  // 文档
  '.pdf', '.pptx', '.ppt', '.docx', '.xlsx',
  // 文本 / 代码 / 数据
  '.txt', '.md', '.markdown', '.json', '.csv', '.tsv', '.xml', '.yaml', '.yml', '.ipynb',
  '.log', '.ini', '.cfg', '.conf', '.toml', '.properties',
  '.py', '.js', '.ts', '.jsx', '.tsx', '.html', '.htm', '.css', '.scss', '.less',
  '.sh', '.bash', '.zsh', '.sql', '.java', '.c', '.cpp', '.h', '.hpp', '.go', '.rs',
  '.rb', '.php', '.r', '.m', '.swift', '.kt', '.scala', '.vue', '.svelte',
].join(',')

const props = withDefaults(defineProps<Props>(), {
  sendPreference: 'enter',
  isLoading: false,
  contextCount: 0,
  enhancedRoleEnabled: false,
  systemPrompt: '',
  activeEnhancedGroup: '',
  selectedEnhancedRole: '',
  selectedModel: '',
  selectedModelType: 1,  // 默认为1（非图片模型）
  streamEnabled: true,
  maxResponseChars: 1000,
  dialogTitle: '',
  currentDialogId: null,
  isScrolledToBottom: true,
  isMobile: false,
  fontSize: 'medium',
  enabledTools: () => [],
})

// 定义 emits
interface Emits {
  'update:modelValue': [value: string]
  'send-message': [message: string]
  'update:enabled-tools': [value: string[]]
  'stop-stream': []
}

const emit = defineEmits<Emits>()

// 国际化
const { t } = useI18n()

// 图片尺寸选项
const imageSizeOptions = [
  { value: '1024x1024', label: '1024x1024 (标准)' },
  { value: '1024x1792', label: '1024x1792 (纵向)' },
  { value: '1792x1024', label: '1792x1024 (横向)' },
  { value: '512x512', label: '512x512 (小)' },
  { value: '1280x1280', label: '1280x1280 (较大)' },
  { value: '1536x1536', label: '1536x1536 (大)' },
  { value: '2048x2048', label: '2048x2048 (2k超大)' },
  { value: '4096x4096', label: '4096x4096 (4k极大)' },
]

// 响应式数据
const inputMessage = computed({
  get: () => props.modelValue,
  set: (value) => emit('update:modelValue', value)
})

const showUploadPopover = ref(false)
const uploadRef = ref()
const selectedImageSize = ref('1024x1024') // 默认尺寸
const isNormalizingInput = ref(false)

// 上传队列：逐个文件走 /download 接口，限制并发，避免一次性打满后端
const attachments = ref<Attachment[]>([])
const pastedFiles = ref<ExtractedFile[]>([])
let activeUploads = 0

const readyAttachments = computed(() => attachments.value.filter(item => item.status === 'success'))
const isUploading = computed(() => attachments.value.some(item => item.status === 'pending' || item.status === 'uploading'))

const displayFiles = computed<DisplayFile[]>(() => {
  const seen = new Set<string>()
  const result: DisplayFile[] = []
  for (const item of attachments.value) {
    result.push({
      key: `attachment:${item.id}`,
      name: item.name,
      url: item.url,
      isImage: item.isImage,
      status: item.status,
      error: item.error,
      attachment: item,
    })
    if (item.url) seen.add(item.url)
  }
  for (const file of pastedFiles.value) {
    if (seen.has(file.url)) continue
    seen.add(file.url)
    result.push({
      key: `pasted:${file.url}`,
      name: file.name,
      url: file.url,
      isImage: file.isImage,
      status: 'success',
      error: '',
      pasted: file,
    })
  }
  return result
})

// 计算属性：判断是否为图片模型（仅图片生成类，type=2）
const isImageModel = computed(() => {
  return props.selectedModelType === 2
})

// 计算属性：判断是否为多模态模型（支持图片输入，type=3）
const isMultimodalModel = computed(() => {
  return props.selectedModelType === 3
})

// 文件上传权限：图片模型、多模态模型或允许联网的模型
const canUploadAttachment = computed(() => isImageModel.value || isMultimodalModel.value || props.selectedModelAllowNet !== false)
const canUseWebSearch = computed(() => !isImageModel.value)
const webSearchEnabled = computed({
  get: () => (props.enabledTools || []).includes('web_search'),
  set: (enabled: boolean) => emit('update:enabled-tools', enabled ? ['web_search'] : [])
})

// 添加键盘可见性检测
const isKeyboardVisible = ref(false)
const originalViewportHeight = ref(window.innerHeight)

// 检测视口高度变化以判断软键盘是否弹出
const checkKeyboardVisibility = () => {
  const currentHeight = window.innerHeight
  const heightDifference = originalViewportHeight.value - currentHeight

  // 如果视口高度减少超过150px，我们认为键盘弹出了
  isKeyboardVisible.value = heightDifference > 150
}

// 监听视口变化以检测键盘状态
const handleViewportChange = () => {
  if (props.isMobile) {
    checkKeyboardVisibility()
  }
}

// 组件挂载时添加事件监听
onMounted(() => {
  if (props.isMobile) {
    // 初始化时检测当前键盘状态
    originalViewportHeight.value = window.innerHeight;
    checkKeyboardVisibility();
    window.addEventListener('resize', handleViewportChange)
  }
})

// 组件卸载时移除事件监听
onUnmounted(() => {
  if (props.isMobile) {
    window.removeEventListener('resize', handleViewportChange)
  }
})

// 方法
const sendMessage = () => {
  const ready = readyAttachments.value
  if (!inputMessage.value.trim() && ready.length === 0 && pastedFiles.value.length === 0) return

  if (!props.selectedModel) {
    ElMessage.warning('请先选择一个模型')
    return
  }

  if (isUploading.value) {
    ElMessage.warning(t('chat.uploadInProgress'))
    return
  }

  if (!canUploadAttachment.value && (attachments.value.length > 0 || pastedFiles.value.length > 0)) {
    ElMessage.warning('当前模型不支持附件上传')
    clearFiles()
    pastedFiles.value = []
    return
  }

  // 构建要发送的消息
  let messageToSend = inputMessage.value

  // 把已上传文件和粘贴的标记转换为 [FILE_URL:...] 追加到消息，已有的不重复追加
  const existingUrls = new Set(
    extractFileMarkers(messageToSend).map(marker => normalizeFileUrl(marker.rawUrl))
  )
  const allFiles = [...ready, ...pastedFiles.value]
  const fileMarkers = allFiles
    .filter(file => !existingUrls.has(file.url))
    .map(file => `\n[FILE_URL:${file.url}]`)
  messageToSend = messageToSend + fileMarkers.join('')

  // 如果是图片模型，添加尺寸信息到消息中
  if (isImageModel.value) {
    // 在消息末尾添加图片尺寸信息
    messageToSend = `${messageToSend}\n[IMAGE_SIZE:${selectedImageSize.value}]`
  }

  const failedCount = attachments.value.filter(item => item.status === 'error').length
  if (failedCount > 0) {
    ElMessage.warning(t('chat.someFilesFailed', { count: failedCount }))
  }

  emit('send-message', messageToSend)

  // 清空输入框和文件
  inputMessage.value = ''
  attachments.value = []
  pastedFiles.value = []
  uploadRef.value?.clearFiles()
}

const handleKeydown = (event: KeyboardEvent) => {
  if (props.sendPreference === 'ctrl_enter') {
    // 如果用户选择Ctrl+Enter发送
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
      event.preventDefault()
      sendMessage()
    }
    // 普通回车不阻止默认行为，允许换行
  } else if (props.sendPreference === 'enter') {
    // 如果用户选择Enter发送
    if (event.key === 'Enter' && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
      event.preventDefault()
      sendMessage()
    }
    // Shift+Enter 或其他组合键仍然允许换行
  }
}

const resolveUploadError = (error: any): string => {
  if (error?.response?.data?.msg) return error.response.data.msg
  if (error?.response?.data?.content) return error.response.data.content
  if (typeof error === 'string') return error
  if (error?.msg) return error.msg
  return error?.message || t('chat.fileUploadFailed')
}

// MD / Markdown 文件转成 TXT 上传：后端白名单只认 md，且上游对纯文本更稳
const MARKDOWN_EXT_RE = /\.(md|markdown)$/i

const toUploadFile = async (raw: File): Promise<File> => {
  if (raw.type !== 'text/markdown' && !MARKDOWN_EXT_RE.test(raw.name)) return raw
  if (typeof raw.text !== 'function') {
    throw new Error('无法读取文件内容')
  }
  const txtFileName = raw.name.replace(MARKDOWN_EXT_RE, '.txt')
  ElMessage.info(t('chat.markdownConverted', { name: txtFileName }))
  return new File([await raw.text()], txtFileName, { type: 'text/plain' })
}

const uploadAttachment = async (item: Attachment) => {
  try {
    const fileToUpload = await toUploadFile(item.raw)
    const response: FileUploadResponse = await fileAPI.upload(fileToUpload)
    if (!response || typeof response !== 'object' || !response.content) {
      throw new Error(response?.msg || t('chat.fileUploadFailed'))
    }
    item.url = normalizeFileUrl(response.content)
    item.name = fileToUpload.name
    item.isImage = isImageUrl(item.url)
    item.status = 'success'
  } catch (error: any) {
    console.error('文件上传错误:', error)
    item.status = 'error'
    item.error = resolveUploadError(error)
    ElMessage.error(`${item.name}: ${item.error}`)
  }
}

// el-upload 在 multiple 下会对每个文件各触发一次 on-change，这里入队后按并发上限调度
const pumpUploadQueue = () => {
  while (activeUploads < MAX_CONCURRENT_UPLOADS) {
    const next = attachments.value.find(item => item.status === 'pending')
    if (!next) return
    next.status = 'uploading'
    activeUploads += 1
    uploadAttachment(next).finally(() => {
      activeUploads -= 1
      pumpUploadQueue()
    })
  }
}

const handleFileChange = (file: any) => {
  const raw: File | undefined = file?.raw || file
  if (!raw || typeof raw.name !== 'string') {
    ElMessage.error(t('chat.fileUploadFailed'))
    return
  }

  // 后端单文件上限 20MB，这里先拦一道，避免白跑一次上传
  if (raw.size > MAX_FILE_SIZE) {
    ElMessage.error(t('chat.fileTooLarge', { max: Math.round(MAX_FILE_SIZE / 1024 / 1024) }))
    return
  }

  const dedupeKey = `${raw.name}|${raw.size}|${raw.lastModified}`
  if (attachments.value.some(item => item.dedupeKey === dedupeKey && item.status !== 'error')) {
    ElMessage.warning(t('chat.fileDuplicate', { name: raw.name }))
    return
  }
  if (attachments.value.length >= MAX_ATTACHMENTS) {
    ElMessage.warning(t('chat.tooManyFiles', { max: MAX_ATTACHMENTS }))
    return
  }

  attachments.value.push({
    id: String(file?.uid ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`),
    dedupeKey,
    name: raw.name,
    url: '',
    isImage: false,
    status: 'pending',
    error: '',
    raw,
  })
  pumpUploadQueue()
}

const clearFiles = () => {
  attachments.value = []
  uploadRef.value?.clearFiles()
}

watch(canUploadAttachment, (allowNet) => {
  if (allowNet) return
  showUploadPopover.value = false
  clearFiles()
  pastedFiles.value = []
})

// 判断是否为图片
const isImageUrl = (url: string): boolean => {
  return /\.(png|jpg|jpeg|gif|webp|bmp|svg)(\?.*)?$/i.test(url)
}

// 删除文件
const removeFile = (fileToRemove: DisplayFile) => {
  if (fileToRemove.pasted) {
    pastedFiles.value = pastedFiles.value.filter(file => file.url !== fileToRemove.pasted!.url)
    return
  }
  if (fileToRemove.attachment) {
    attachments.value = attachments.value.filter(item => item.id !== fileToRemove.attachment!.id)
  }
}

const extractFileMarkers = (content: string) => {
  const markers: Array<{ rawMarker: string; rawUrl: string }> = []
  if (!content) return markers
  const regex = /\[FILE_URL:([^\]]+)\]/g
  let match: RegExpExecArray | null
  while ((match = regex.exec(content)) !== null) {
    const rawUrl = (match[1] || '').trim()
    if (!rawUrl) continue
    markers.push({ rawMarker: match[0], rawUrl })
  }
  return markers
}

const getFileNameFromUrl = (url: string) => {
  if (!url) return ''
  const cleanUrl = url.split('?')[0]
  const parts = cleanUrl.split('/')
  return parts[parts.length - 1] || cleanUrl
}

const stripFileMarkersFromMessage = (content: string) => {
  return content.replace(/\[FILE_URL:[^\]]+\]/g, '').replace(/\n{3,}/g, '\n\n')
}

const addPastedFilesFromMarkers = (markers: Array<{ rawUrl: string }>) => {
  if (markers.length === 0) return
  const existing = new Set(pastedFiles.value.map(file => file.url))
  const next = [...pastedFiles.value]
  for (const marker of markers) {
    const normalizedUrl = normalizeFileUrl(marker.rawUrl)
    if (!normalizedUrl || existing.has(normalizedUrl)) continue
    next.push({
      url: normalizedUrl,
      name: getFileNameFromUrl(normalizedUrl),
      isImage: isImageUrl(normalizedUrl),
    })
    existing.add(normalizedUrl)
  }
  pastedFiles.value = next
}

const syncPastedFiles = (content: string) => {
  const markers = extractFileMarkers(content)
  if (markers.length === 0) return
  addPastedFilesFromMarkers(markers)
}

watch(() => inputMessage.value, (value) => {
  if (isNormalizingInput.value) return
  const rawValue = value || ''
  const markers = extractFileMarkers(rawValue)
  if (markers.length === 0) return
  syncPastedFiles(rawValue)
  const cleaned = stripFileMarkersFromMessage(rawValue)
  if (cleaned !== rawValue) {
    isNormalizingInput.value = true
    inputMessage.value = cleaned
    Promise.resolve().then(() => {
      isNormalizingInput.value = false
    })
  }
}, { immediate: true })
</script>

<style scoped>
@import '@/styles/input-area.css';

.tool-hint {
  margin-top: 6px;
  color: var(--text-secondary, #909399);
  font-size: 12px;
  line-height: 1.4;
}

.upload-popover-hint {
  margin-top: 8px;
  color: var(--text-secondary, #909399);
  font-size: 12px;
  line-height: 1.4;
}

.file-preview-tag.is-uploading {
  opacity: 0.7;
}

.file-preview-tag.is-error,
body.dark-theme .file-preview-tag.is-error {
  border-color: rgba(239, 68, 68, 0.75);
}
</style>
