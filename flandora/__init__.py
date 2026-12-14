"""Flandora：把微信个人号接入 OneBot v11（任意 OneBot v11 客户端）。

入口是顶层 `run_bridge.py`，不要直接跑包内模块——包内一律用相对导入。

    main             入口与生命周期
    config           配置读取
    runtime          进程级状态（LIFECYCLE / RUNTIME 是唯一允许新建的进程级对象）
    ob_ids           OneBot 整数 ID ↔ 微信标识，机器人身份与名字索引
    single_instance  单实例判重（命名互斥量）
    stop_request     停止事件（管理器请桥接自己收尾）
    autostart        开机自启（当前用户 Run 项）
    update_check     启动时查一次新版本
    webui/           本地配置界面（FastAPI + 前端产物 dist/）
    wxkey/           数据库口令的取钥与还原
    wx_crypto        SQLCipher 4 页解密
    wx_store         读本地库
    wx_image         图片 .dat 还原
    wxgf             普通图片与表情的容器解析和 HEVC 解码
    wx_emoticon      表情缓存解密（seed 派生密钥 → wxgf/HEVC → GIF/PNG）
    wx_desktop       隔离桌面
"""

__version__ = "1.2.1"
