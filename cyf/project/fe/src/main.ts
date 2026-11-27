import { createApp } from 'vue'
import { createPinia } from 'pinia'
import './styles/tailwind.css'  // 新增：Tailwind CSS
import App from './App.vue'
import router from './router'
import { installAuthLifecycle } from './auth/lifecycle'
import { installChunkRecovery } from './services/chunkRecovery'
import i18n from './i18n' // 引入国际化配置
import { installElementPlus } from './plugins/element-plus'

const app = createApp(App)

app.use(createPinia())
installAuthLifecycle(router)
// 必须早于 app.use(router)：use(router) 会触发首次导航并开始加载路由懒加载 chunk
installChunkRecovery(router)
app.use(router)
installElementPlus(app)
app.use(i18n) // 添加国际化支持

app.mount('#app')
