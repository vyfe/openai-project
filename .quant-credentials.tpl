# 量化 Agent 登录凭据模板（生产机密，请勿直接使用本文件）
#
# 用途：数据采集 Agent 用它登录后端 API 认领/上报采集任务。
# 调度 Worker（--scheduler）不需要本文件。
#
# 谁会读它：
#   - start-prod-quant：启动前校验凭据是否齐全，缺失就报错退出；
#     随后把值导出为环境变量 QUANT_LOGIN_USER / QUANT_LOGIN_PASSWORD 传给 Agent。
#   - quant_client/credentials.py：Agent 侧的兜底读取路径
#     （环境变量 → 凭据文件 → 命令行参数，优先级从高到低）。
#
# 为什么不再用命令行传密码：
#   命令行参数会出现在 /proc/<pid>/cmdline，同机任何用户都能读到明文密码。
#
# 生产部署步骤（在项目根目录 $HOME/openai-project 执行）：
#   cp .quant-credentials.tpl .quant-credentials
#   $EDITOR .quant-credentials      # 填入实际用户名与密码
#   chmod 600 .quant-credentials
#
# 也可用环境变量 QUANT_LOGIN_USER / QUANT_LOGIN_PASSWORD 覆盖本文件；
# 两者都缺失时 start-prod-quant --agent 与 Agent 都会明确报错退出。
#
# 账号来源：平台登录账号（与 conf.ini 的 [common] users 或 DB 用户表一致），
# 不是 API key、也不是飞书 token。
QUANT_LOGIN_USER=
QUANT_LOGIN_PASSWORD=
