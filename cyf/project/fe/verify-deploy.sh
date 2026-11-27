#!/usr/bin/env bash
# 校验线上前端部署是否正常。
#
# 背景：EdgeOne 的 SPA fallback（rewrites: /* → /index.html）在静态资源
# 尚未就位、或旧版 index.html 仍引用已被新部署删除的 chunk 时，会把缺失的
# /assets/*.js 返回成 200 + text/html，浏览器因此报
# "Expected a JavaScript-or-Wasm module script" /
# "Failed to fetch dynamically imported module"。
#
# 2026-11-27 实测：缺失的 /assets/*.js 仍返回 200 + text/html，
# 边缘响应 Age 已达约 1,212,339 秒（约 14 天）、EO-Cache-Status: Cache Hit，
# 即 EdgeOne 的全路径回退并未收敛，max-age=600 也没有让它自动恢复。
#
# 因此第 3 步断言的是"不变式"：缺失的 /assets/* 路径不得返回 2xx/3xx，
# 只有 404 / 403 / 410 才算通过。
# 当前 EdgeOne 全路径回退未收敛时本项会红 —— 这是真实缺陷，不是误报，
# 不要为了让脚本变绿而放宽断言。
#
# 用法：
#   bash cyf/project/fe/verify-deploy.sh [站点地址]
#   bash cyf/project/fe/verify-deploy.sh https://preview.chat-h.cc
#
# 注意：
#   1) 变量展开一律写成 ${VAR} 形式 —— bash 会把紧跟在 $VAR 后面的全角标点
#      （如中文括号）当成变量名的一部分，写成 $VAR（）会报 unbound variable。
#   2) MIME 一律取自"最后一个响应头块"。跟随重定向时 -D 会写出整条响应链，
#      从整条链里 grep 会把"上一跳的 Content-Type"当成最终 MIME，从而漏判
#      "最终 200 但没有 Content-Type、正文却是 HTML"的情况。
#      注意：curl 的 %{content_type} 同样不可信 —— 实测它返回的是重定向链上
#      "第一个带 Content-Type 的响应"的值（302 的 application/javascript 会
#      盖住最终 200 的空 Content-Type），因此它只作诊断参考，不作判定依据。
#   3) 需要诊断用的响应头（Cache-Control / Age / EO-Cache-Status）时，只取
#      最后一个响应头块，不能跨整条重定向链取值。
set -uo pipefail

SITE="${1:-https://chat-h.cc}"
SITE="${SITE%/}"
FAILED=0

TMP_DIR=$(mktemp -d)
cleanup() {
    rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

# 统一的重定向策略：跟随跳转（http→https、边缘 302→首页）但限制跳数，
# 避免无限跳转把校验拖死（curl 退出码 47）。
CURL_COMMON=(-sS -L --max-redirs 5 --max-time 25)
# curl -w 的换行分隔输出：状态码 / 最终 URL / 跳转次数 / 最终 Content-Type
# 用换行而非 "|" 分隔：最终 URL 里可能含 "|"。
WRITE_OUT='%{http_code}\n%{url_effective}\n%{num_redirects}\n%{content_type}\n'

echo "🔍 校验站点: ${SITE}"

# ── 工具函数 ──
# 解析 curl -w 的换行分隔输出（bash 3.2 可用）
META_STATUS=""
META_URL=""
META_REDIRECTS=""
META_CTYPE=""
parse_meta() {
    META_STATUS=""
    META_URL=""
    META_REDIRECTS=""
    META_CTYPE=""
    {
        IFS= read -r META_STATUS || true
        IFS= read -r META_URL || true
        IFS= read -r META_REDIRECTS || true
        IFS= read -r META_CTYPE || true
    } <<< "${1}"
}

# 只取最后一个响应头块（跟随重定向时 -D 里是整条链，块之间空行分隔）
final_header_block() {
    tr -d '\r' < "${1}" 2>/dev/null | awk 'BEGIN{RS=""; ORS="\n"}{block=$0}END{print block}'
}

# 取响应头中某个头的值（去掉头名与首尾空白）
header_value() {
    printf '%s' "${1}" | grep -i "^${2}:" | tail -1 | sed -E 's/^[^:]*:[[:space:]]*//' | tr -d '\r'
}

# 最终响应的 Content-Type：只从最后一个响应头块取。
# 最终响应没有该头时返回空 —— 这正是"上一跳 MIME 污染"要挡住的情况。
final_content_type() {
    header_value "$(final_header_block "${1}")" 'content-type'
}

# 归一化 MIME：去掉 "; charset=..." 之类的参数并转小写
normalize_mime() {
    printf '%s' "${1}" | cut -d';' -f1 | tr -d '[:space:]' | tr 'A-Z' 'a-z'
}

# JS 的合法 MIME：application/javascript（历史常见）与 text/javascript（标准/当前常见）
is_js_mime() {
    case "${1}" in
        application/javascript|text/javascript) return 0 ;;
        *) return 1 ;;
    esac
}

is_css_mime() {
    case "${1}" in
        text/css) return 0 ;;
        *) return 1 ;;
    esac
}

# 取 URL 的 origin（scheme://host:port）；无 scheme 时返回空
url_origin() {
    case "${1}" in
        *://*) printf '%s' "${1}" | sed -E 's#^([a-zA-Z][a-zA-Z0-9+.-]*://[^/?#]*).*$#\1#' | tr 'A-Z' 'a-z' ;;
        *) printf '' ;;
    esac
}

# ── 1. 首页可达且返回 HTML ──
# 单次 GET 同时拿到状态码、响应头和响应体：分开发 HEAD 与 GET 会漏掉
# "响应体传输中断" 这类只在 GET 才暴露的故障。
INDEX_HEADERS_FILE="${TMP_DIR}/index_headers"
INDEX_BODY_FILE="${TMP_DIR}/index_body"
INDEX_ERR="${TMP_DIR}/index_err"
INDEX_META=$(curl "${CURL_COMMON[@]}" -D "${INDEX_HEADERS_FILE}" -o "${INDEX_BODY_FILE}" \
    -w "${WRITE_OUT}" "${SITE}/" 2>"${INDEX_ERR}")
INDEX_RC=$?

if [ "${INDEX_RC}" -ne 0 ]; then
    echo "❌ 首页请求失败（curl 退出码 ${INDEX_RC}）"
    echo "   $(cat "${INDEX_ERR}" 2>/dev/null)"
    exit 1
fi

parse_meta "${INDEX_META}"
INDEX_STATUS="${META_STATUS}"
INDEX_URL="${META_URL}"
INDEX_REDIRECTS="${META_REDIRECTS}"
# MIME 取最终响应的头块，不从整条重定向链里推断
INDEX_TYPE=$(normalize_mime "$(final_content_type "${INDEX_HEADERS_FILE}")")
INDEX_FINAL_HEADERS=$(final_header_block "${INDEX_HEADERS_FILE}")
INDEX_CC=$(header_value "${INDEX_FINAL_HEADERS}" 'cache-control')
INDEX_ORIGIN=$(url_origin "${INDEX_URL}")
echo "ℹ️  首页 ${INDEX_TYPE:-未知类型} | ${INDEX_CC:-无 Cache-Control} | HTTP ${INDEX_STATUS} | 跳转 ${INDEX_REDIRECTS} 次 → ${INDEX_URL}"

if [ "${INDEX_STATUS}" != "200" ]; then
    echo "❌ 首页 HTTP ${INDEX_STATUS}（期望 200）"
    exit 1
fi
if [ "${INDEX_TYPE}" != "text/html" ]; then
    echo "❌ 首页最终 Content-Type 为 ${INDEX_TYPE:-空}，期望 text/html"
    exit 1
fi
if [ ! -s "${INDEX_BODY_FILE}" ]; then
    echo "❌ 首页响应体为空"
    exit 1
fi

# ── 2. 逐个校验 HTML 引用的静态资源 ──
# 用 GET（而不是 HEAD）校验：浏览器实际发的是 GET，HEAD 的响应头不代表真实分发结果
INDEX_BODY=$(cat "${INDEX_BODY_FILE}")
ASSETS=$(printf '%s' "${INDEX_BODY}" | grep -oE '(src|href)="/assets/[^"]+"' | sed -E 's/.*"(\/assets\/[^"]+)"/\1/' | sort -u)
if [ -z "${ASSETS}" ]; then
    echo "❌ 首页没有引用任何 /assets/ 资源，页面结构异常"
    exit 1
fi

TOTAL=0
while IFS= read -r asset; do
    [ -z "${asset}" ] && continue
    TOTAL=$((TOTAL + 1))
    # 判断扩展名前先去掉查询串与片段：/assets/main.js?v=1 的扩展名仍是 js
    ASSET_PATH="${asset%%\?*}"
    ASSET_PATH="${ASSET_PATH%%#*}"
    ASSET_HEADERS="${TMP_DIR}/asset_headers"
    ASSET_META=$(curl "${CURL_COMMON[@]}" -o /dev/null -D "${ASSET_HEADERS}" \
        -w "${WRITE_OUT}" "${SITE}${asset}" 2>/dev/null)
    ASSET_RC=$?
    if [ "${ASSET_RC}" -ne 0 ]; then
        echo "❌ ${asset} → 请求失败（curl 退出码 ${ASSET_RC}）"
        FAILED=1
        continue
    fi
    parse_meta "${ASSET_META}"
    ASSET_STATUS="${META_STATUS}"
    ASSET_URL="${META_URL}"
    ASSET_REDIRECTS="${META_REDIRECTS}"
    # MIME 取最终响应的头块，不从整条重定向链里推断
    TYPE=$(normalize_mime "$(final_content_type "${ASSET_HEADERS}")")
    ASSET_ORIGIN=$(url_origin "${ASSET_URL}")

    if [ "${ASSET_STATUS}" != "200" ]; then
        echo "❌ ${asset} → HTTP ${ASSET_STATUS}"
        FAILED=1
        continue
    fi
    # 跨域资产需要显式 CORS 校验，当前脚本不放行
    if [ -n "${INDEX_ORIGIN}" ] && [ "${ASSET_ORIGIN}" != "${INDEX_ORIGIN}" ]; then
        echo "❌ ${asset} → 跨域资产需要显式 CORS 校验，当前脚本不放行（首页 origin ${INDEX_ORIGIN}，资产 origin ${ASSET_ORIGIN}）"
        FAILED=1
        continue
    fi
    case "${ASSET_PATH}" in
        *.js)
            if [ -z "${TYPE}" ]; then
                echo "❌ ${asset} → 最终响应缺少 Content-Type（期望 application/javascript 或 text/javascript）"
                [ -n "${META_CTYPE}" ] && echo "   注意：curl 报告的 content_type 是 ${META_CTYPE}，那是重定向链上"上一跳"的值，不是最终响应的"
                FAILED=1
            elif ! is_js_mime "${TYPE}"; then
                echo "❌ ${asset} → Content-Type: ${TYPE}（期望 application/javascript 或 text/javascript；命中 SPA 回退，浏览器会缓存成错误资源）"
                FAILED=1
            fi
            ;;
        *.css)
            if [ -z "${TYPE}" ]; then
                echo "❌ ${asset} → 最终响应缺少 Content-Type（期望 text/css）"
                [ -n "${META_CTYPE}" ] && echo "   注意：curl 报告的 content_type 是 ${META_CTYPE}，那是重定向链上"上一跳"的值，不是最终响应的"
                FAILED=1
            elif ! is_css_mime "${TYPE}"; then
                echo "❌ ${asset} → Content-Type: ${TYPE}（期望 text/css；命中 SPA 回退，浏览器会缓存成错误资源）"
                FAILED=1
            fi
            ;;
    esac
done <<< "${ASSETS}"
echo "ℹ️  已校验 ${TOTAL} 个静态资源"

# ── 3. 不变式：缺失的 /assets/* 不得返回 2xx / 3xx ──
PROBE="/assets/__verify_missing_$(date +%s).js"
PROBE_URL="${SITE}${PROBE}"
PROBE_HEADERS="${TMP_DIR}/probe_headers"
PROBE_BODY="${TMP_DIR}/probe_body"
PROBE_ERR="${TMP_DIR}/probe_err"

PROBE_META=$(curl "${CURL_COMMON[@]}" -D "${PROBE_HEADERS}" -o "${PROBE_BODY}" \
    -w "${WRITE_OUT}" "${PROBE_URL}" 2>"${PROBE_ERR}")
PROBE_RC=$?

if [ "${PROBE_RC}" -ne 0 ]; then
    # 含重定向过多（47）、超时（28）等
    echo "❌ 探测缺失资源失败（curl 退出码 ${PROBE_RC}）: ${PROBE_URL}"
    echo "   $(cat "${PROBE_ERR}" 2>/dev/null)"
    FAILED=1
else
    parse_meta "${PROBE_META}"
    PROBE_STATUS="${META_STATUS}"
    PROBE_FINAL_URL="${META_URL}"
    PROBE_REDIRECTS="${META_REDIRECTS}"
    PROBE_TYPE=$(normalize_mime "$(final_content_type "${PROBE_HEADERS}")")
    PROBE_FINAL_HEADERS=$(final_header_block "${PROBE_HEADERS}")
    PROBE_AGE=$(header_value "${PROBE_FINAL_HEADERS}" 'age')
    PROBE_EO=$(header_value "${PROBE_FINAL_HEADERS}" 'eo-cache-status')
    PROBE_CC=$(header_value "${PROBE_FINAL_HEADERS}" 'cache-control')
    PROBE_SIZE=$(wc -c < "${PROBE_BODY}" 2>/dev/null | tr -d ' ')

    echo "ℹ️  探测 URL: ${PROBE_URL}"
    echo "ℹ️  最终 URL: ${PROBE_FINAL_URL} | 跳转 ${PROBE_REDIRECTS} 次"
    echo "ℹ️  HTTP ${PROBE_STATUS} | Content-Type: ${PROBE_TYPE:-未知} | Age: ${PROBE_AGE:-未知} | EO-Cache-Status: ${PROBE_EO:-未知}"
    echo "ℹ️  Cache-Control: ${PROBE_CC:-无} | 响应体大小: ${PROBE_SIZE:-未知} 字节"

    case "${PROBE_STATUS}" in
        404|403|410)
            echo "✅ 缺失资源正确返回 HTTP ${PROBE_STATUS}（SPA 回退未覆盖 /assets/*）"
            ;;
        *)
            echo "❌ 缺失资源返回 HTTP ${PROBE_STATUS} —— 不变式被破坏：缺失的 /assets/* 路径只能返回 404 / 403 / 410"
            if [ "${PROBE_TYPE}" = "text/html" ]; then
                echo "   Content-Type 是 text/html：这就是浏览器报 MIME type of \"text/html\" 的来源；"
                echo "   边缘还可能长期缓存这份 HTML（实测 Age 可达约 14 天），清站点缓存前无法靠刷新恢复。"
            fi
            echo "   根治方向：收敛 EdgeOne 的 SPA 回退（让 /assets/* 不落到 /index.html），或保留历史产物。"
            FAILED=1
            ;;
    esac
fi

if [ "${FAILED}" = "0" ]; then
    echo "✅ 部署校验通过：${SITE}"
else
    echo "❌ 部署校验未通过，见上方明细"
fi
exit "${FAILED}"
