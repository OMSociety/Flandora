// 本地账号记录不是登录证明；本地库视图存在也不代表消息已送达。
export function accessStatus(wizard, desktop, runtime) {
  const saved = wizard.db_key || {}
  const image = wizard.image_key || {}
  const chat = desktop?.enabled && desktop.running && desktop.state === 'chat' && desktop.logged_in
  const account = chat && desktop.wxid || ''
  const ids = [account, runtime?.self?.wxid, saved.current_wxid, saved.wxid].filter(Boolean)
  const conflict = !!(chat && new Set(ids).size > 1)
  const matched = !!(account && !conflict && !saved.error && saved.present && saved.matches_current &&
    saved.wxid === account && runtime?.self?.wxid === account && saved.current_wxid === account)
  const imageConflict = account && image.present && [image.wxid, image.current_wxid].some(id => id && id !== account)
  const imageState = imageConflict ? 'conflict' : wizard.imagekey_running ? 'running'
    : image.error || image.works === false ? 'failed' : !image.present ? 'empty'
      : matched && image.matches_current && image.wxid === account && image.works === true ? 'verified' : 'pending'
  const facts = { account, conflict, matched, imageState, loggedIn: !!chat }
  const show = (title, hint, ready = false) => ({ ...facts, title, hint, ready })
  if (!runtime || !desktop) return show('暂时无法确认接入状态', '请检查服务连接，恢复后会自动更新。')
  if (conflict) return show('账号不一致', '请核对当前微信和已保存的账号。原配置已保留。')
  if (!desktop.enabled) return show('请在本机核对微信', '隔离桌面未开启，无法从面板确认登录状态。')
  if (!desktop.running && !desktop.exe_found) return show('未找到微信程序', '请检查微信是否已安装，以及系统设置中的程序路径。')
  if (!desktop.running) return show('微信尚未启动', '点击下方「启动微信」，再核对登录账号。')
  if (desktop.state === 'absent') return show('等待微信窗口', '隔离桌面已启动，正在等待窗口出现。')
  if (desktop.state === 'login') return show('等待微信登录', '请按微信提示完成身份确认，登录后这里会自动更新。')
  if (!chat) return show('暂时无法确认登录状态', '请核对微信窗口，无需重置配置。')
  if (saved.error) return show('无法读取已保存的配置', '请查看下方错误，先核对本机环境。')
  if (!saved.present && wizard.keytool_running) return show('微信已登录，基础配置尚未完成', '基础配置还没有保存。若进度一直不变，可取消本次任务，查看「诊断信息与维护」。')
  if (!saved.present) return show('尚未配置基础接入', '请先核对微信账号，再查看下方「基础配置」。只收文字可以跳过图片支持。')
  if (!matched) return show('等待账号确认', '已有配置，但尚未确认它与当前账号一致。')
  if (!runtime.running) return show('桥接未运行', '可在仪表盘启动桥接，无需重新配置。')
  if (runtime.paused) return show('桥接已暂停', '可在仪表盘恢复运行，无需重新配置。')
  if (typeof runtime.paused !== 'boolean' || typeof runtime.inbound?.ready !== 'boolean') return show('暂时无法确认接入状态', '桥接状态信息不完整，稍后会自动更新。无需重新配置。')
  if (!runtime.inbound.ready) return show('等待本地收件源', '收件源尚未就绪。若长时间没有变化，请查看诊断信息。')
  if (wizard.steps?.verify?.state === 'failed') return show('最近一次校验未通过', '收件源已初始化，请核对下方校验结果。')
  if (typeof runtime.ob?.connected !== 'boolean') return show('基础接入就绪', '本地收件源已初始化。OneBot 连接状态待确认，稍后会自动更新。', true)
  if (!runtime.ob.connected) return show('基础接入就绪', '本地收件源已初始化。OneBot 客户端尚未连接，请到「节点配置」核对连接。', true)
  if (runtime.window === undefined) return show('基础接入就绪', '本地收件源已初始化。发送窗口状态待确认，稍后会自动更新。', true)
  if (!runtime.window) return show('基础接入就绪', '本地收件源已初始化。尚未检测到发送窗口，请到「微信画面」核对。', true)
  return show('基础接入就绪', '账号匹配，本地收件源已初始化。无需重复配置。', true)
}
