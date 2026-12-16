// 状态只说明本次采样观测到的条件，不替代实际收发结果。
export function runtimeFacts(runtime) {
  const connected = runtime?.ob?.connected
  const clients = runtime?.ob?.clients
  const ready = runtime?.inbound?.ready
  return {
    bridge: !runtime ? '待确认' : !runtime.running ? '未运行' : runtime.paused === true ? '已暂停'
      : runtime.paused === false ? '运行中' : '暂停状态待确认',
    inbound: ready === true ? '已初始化' : ready === false ? '未就绪' : '待确认',
    ob: connected === true ? (clients > 0 ? `${clients} 个连接` : '已连接') : connected === false ? '未连接' : '待确认',
    window: runtime?.window === undefined ? '待确认' : runtime.window === null ? '未检测到' : '已检测到',
  }
}

export function hasPreviewTarget(d) {
  // 候选数包含隐藏窗口，只有后端的选择结果能确认唯一可见目标。
  return d?.ok === true && d.enabled === true && d.desktop_open === true && d.running === true &&
    d.process_state === 'running' && d.selection === 'selected' && typeof d.window_id === 'string' &&
    !!d.window_id && ['chat', 'login', 'unknown'].includes(d.state)
}

export function privilegeHint(d) {
  const p = d?.privilege
  if (!hasPreviewTarget(d) || p?.blocked === false) return ''
  if (p?.wechat_elevated === true && p.self_elevated === false) {
    return '微信权限高于 Flandora，无法发送消息或转发点击。请改用普通权限启动微信。'
  }
  return '暂时无法核实微信与 Flandora 的权限，画面仅供查看。请检查两者的运行权限后刷新。'
}

export const restoreHint = '尚未确认已切回原桌面，已暂停获取画面。请先在本机检查桌面状态。'

export function needsInspection(d) {
  return d?.enabled === true && ['unprobed', 'unknown'].includes(d.process_state)
}

export function previewIssue(d) {
  if (!d?.enabled) return null
  if (d.process_state === 'unprobed') return { title: '尚未探测隔离微信', hint: '请先核实隔离桌面上的微信实例。' }
  if (d.process_state === 'exited') return { title: '微信尚未启动', hint: '启动微信后请核对登录账号。' }
  if (d.selection === 'ambiguous') return {
    title: d.process_state === 'running' ? '检测到多个微信窗口' : '微信进程状态未知，检测到多个微信窗口',
    hint: '请只保留一个可见的微信主窗口，然后刷新画面。',
  }
  if (d.process_state !== 'running') return { title: '微信进程状态未知', hint: '暂时无法确认微信归属，已暂停预览。请重新核实。' }
  if (!d.desktop_open) return { title: '隔离桌面未打开', hint: '请检查桥接服务后刷新状态。' }
  if (hasPreviewTarget(d)) return null
  switch (d.selection) {
    case 'absent': return { title: '等待微信窗口', hint: '微信进程正在运行，暂未发现窗口。请稍后刷新。' }
    case 'hidden': return { title: '微信窗口已隐藏', hint: '请让微信窗口重新显示，然后刷新画面。' }
    case 'minimized': return { title: '微信窗口已最小化', hint: '请还原微信窗口，然后刷新画面。' }
    case 'unrecognized': return { title: '无法识别微信窗口', hint: '请确认微信主窗口已打开，然后刷新画面。' }
    default: return { title: '微信窗口待确认', hint: '暂时无法确认预览目标，请稍后刷新。' }
  }
}

export function loginLabel(desktop) {
  if (!desktop || desktop.enabled !== true || typeof desktop.running !== 'boolean') return '待确认'
  const issue = previewIssue(desktop)
  if (issue) return issue.title
  if (desktop.state === 'login') return '等待登录'
  if (desktop.state === 'chat' && desktop.logged_in === true) {
    if (desktop.login_evidence === 'size') return '推测已登录，需核对'
    if (desktop.login_evidence === 'uia') return '已登录'
  }
  return '状态未知'
}
