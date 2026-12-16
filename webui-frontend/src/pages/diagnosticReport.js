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

function label(value, labels) {
  return typeof value === 'string' && Object.hasOwn(labels, value) ? labels[value] : '待确认'
}

function count(value, min = 0) {
  return Number.isSafeInteger(value) && value >= min ? value : '待确认'
}

export function desktopReport(desktop) {
  if (desktop?.ok !== true) return '桌面状态：待确认（获取失败）'
  const { desktop_open, selection, process_state, candidate_count, windows_build, wechat_version, last_capture: shot } = desktop
  const validVersion = typeof wechat_version === 'string' && /^\d{1,5}(?:\.\d{1,5}){1,3}$/.test(wechat_version)
  const preview = label(selection, {
    selected: '已选定', absent: '无窗口', hidden: '已隐藏', minimized: '已最小化',
    ambiguous: '多个窗口', unrecognized: '无法识别', unknown: '未知',
  })
  const lines = [
    `隔离桌面：${desktop_open === true ? '已打开' : desktop_open === false ? '未打开' : '待确认'}`,
    `预览窗口：${preview}`,
    `微信进程：${label(process_state, { running: '运行中', exited: '未运行', unknown: '未知' })}`,
    `登录依据：${label(desktop.login_evidence, { uia: '控件', size: '尺寸推测' })}`,
    `Windows 构建：${count(windows_build, 1)}`,
    `微信版本：${validVersion ? wechat_version : '待确认'}`,
    `候选窗口数：${count(candidate_count)}`,
    `当前取帧：${desktop.capture_in_progress === true ? '进行中' : desktop.capture_in_progress === false ? '空闲' : '待确认'}`,
  ]
  if (!shot || typeof shot !== 'object' || Array.isArray(shot)) {
    lines.push(`最近取帧：${shot === null ? '暂无记录' : '待确认'}`)
  } else {
    const stage = label(shot.stage, {
      ok: '完成', busy: '繁忙', timeout: '超时', changed: '窗口变化', draw: '绘制', read: '读取',
      encode: '编码', switch: '切换桌面', restore: '恢复桌面', occluded: '遮挡', prepare: '准备',
    })
    lines.push(
      `最近取帧：${label(shot.result, { ok: '成功', failed: '失败' })}`,
      `取帧方法：${label(shot.method, { printwindow: 'PrintWindow', screen: '屏幕取帧' })}`,
      `取帧阶段：${stage}`,
      `读取行数：${count(shot.lines)} / ${count(shot.height)}`,
      `取帧时间：${logTime(shot.ts)}`,
    )
  }
  return lines.join('\n')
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
    `发送器绑定：${facts.window}`,
    `OneBot：${facts.ob}`,
    `收件：${facts.inbound}`,
    `最近异常：${latestIssue(logs)}`,
    send && `最近发送异常：${send.send_issue}（${logTime(send.ts)}）`,
    media && `最近媒体降级：${media.media_issue}（${logTime(media.ts)}）`,
  ].filter(Boolean).join('\n')
}
