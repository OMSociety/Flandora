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

export function loginLabel(desktop) {
  if (!desktop || desktop.enabled !== true || typeof desktop.running !== 'boolean') return '待确认'
  if (!desktop.running) return '微信尚未启动'
  if (desktop.state === 'absent') return '等待微信窗口'
  if (desktop.state === 'login') return '等待登录'
  if (desktop.state === 'chat' && desktop.logged_in === true) return '已登录'
  return '状态未知'
}
