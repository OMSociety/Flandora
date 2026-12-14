import { runtimeFacts } from './runtimeFacts.js'

// 诊断只接受完整匹配的分类，不截取错误详情、文件名或日志正文。
const sendIssues = new Set([
  ...['发送通道', '发送准备', '窗口定位', '会话定位', '输入准备', '群提及', '正文输入', '附件输入', '草稿检查', '按钮定位'].map(stage => `${stage}：未发送`),
  ...['按钮点击', '发送确认'].map(stage => `${stage}：结果不确定，请核对会话，勿重复发送`),
])
const mediaIssues = new Set([
  '图片：缺少媒体标识', '图片：图片配置未就绪', '图片：读取异常', '图片：无可用的本地副本',
  '表情：缺少媒体标识', '表情：未能还原', '语音：未取得本地文件', '视频：未取得本地文件', '文件：未取得本地文件',
])

function logTime(seconds) {
  // LogRelay 的 ts 为 Unix 秒。不能从日志正文猜时间，也不能把无效输入原样带出。
  if (!Number.isFinite(seconds) || seconds < 1_000_000_000 || seconds >= 10_000_000_000) return '时间待确认'
  return new Date(seconds * 1000).toISOString().slice(0, 19).replace('T', ' ') + ' UTC'
}

function latestIssue(logs) {
  if (!logs.length) return '暂无日志'
  for (let i = logs.length - 1; i >= 0; i--) {
    const entry = logs[i]
    const level = entry?.level
    if (level === 'ERROR' || level === 'WARNING' || level === 'CRITICAL') {
      const category = level === 'WARNING' ? '警告' : level === 'ERROR' ? '错误' : '严重错误'
      return `${category}（${logTime(entry.ts)}）`
    }
  }
  return '现有日志中未见警告或错误'
}

export function diagnosticReport(runtime, meta, logs) {
  // 只投影状态判断所需字段，不传连接数、窗口内容或节点详情给展示层。
  const available = !meta.stale && typeof runtime?.running === 'boolean'
  const hwnd = available ? runtime.window?.hwnd : undefined
  const facts = runtimeFacts(available ? {
    running: runtime.running,
    paused: runtime.paused,
    ob: { connected: runtime.ob?.connected },
    inbound: { ready: runtime.inbound?.ready },
    window: runtime.window === null ? null : Number.isSafeInteger(hwnd) && hwnd > 0 ? true : undefined,
  } : null)
  const version = available ? runtime.version : null
  const validVersion = typeof version === 'string' && /^\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(version)
  const sample = available ? '已获取' : meta.receivedAt ? '已过时' : meta.stale ? '获取失败' : '等待获取'
  const send = logs.findLast(entry => sendIssues.has(entry?.send_issue))
  const media = logs.findLast(entry => mediaIssues.has(entry?.media_issue))
  return [
    'Flandora 诊断信息',
    `状态采样：${sample}`,
    `程序版本：${validVersion ? version : '待确认'}`,
    `桥接：${facts.bridge}`,
    `微信窗口：${facts.window}`,
    `OneBot：${facts.ob}`,
    `收件：${facts.inbound}`,
    `最近异常：${latestIssue(logs)}`,
    send && `最近发送异常：${send.send_issue}（${logTime(send.ts)}）`,
    media && `最近媒体降级：${media.media_issue}（${logTime(media.ts)}）`,
  ].filter(Boolean).join('\n')
}
