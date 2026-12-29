# ios-device-pilot

**面向真实 iOS 设备的极速、低功耗、不卡死通用自动化引擎（原生 MCP Server + 跨 Agent Skill）。**

[English](README.md) | [简体中文](README.zh-CN.md)

`ios-device-pilot` 专为 AI Agent 自动化操作 iOS 真机与双向数据传输打造：一次安装，即可在任意 iOS 项目与任意支持 MCP 的客户端（Codex、Claude Code、Antigravity、Cursor 等）中开箱即用。

---

## 核心特性

- **零运行期画质切换**：仅在创建 WDA 会话时写入一次平衡参数（`fps=12, quality=50, scaling=60, waitForIdleTimeout=0`）；纯坐标点击和切换应用**不连 MJPEG、0 次 settings 读写**。
- **持久 MJPEG 环形最新帧（热态 < 15ms）**：按需懒建连，后台线程持续丢弃旧帧只留内存最新 1 帧 raw JPEG，彻底消除短连接重连与旧帧积压。
- **三档动态功耗状态机（真机长跑不发烫）**：
  - `ACTIVE`：仅在取帧/定位期间维持单条 12 FPS MJPEG 连接。
  - `COOLDOWN`（空闲 > 3 秒自动触发）：**立即断开 MJPEG TCP 连接**，WDA 底层瞬间停止 GPU 编码推流（0 次 HTTP settings 读写）。
  - `DEEP_IDLE`（空闲 > 10 分钟自动触发）：自动卸载本机 VLM 释放宿主机 RAM/GPU；探活降频至 30 秒 1 次轻量 `GET /status`。
- **Skydive 式连续执行 + 安全闸门**：
  - `batch_actions` 一次热态连发多步，纯坐标点击链自动合并为单次 W3C `/actions` 请求。
  - `continuous_scroll` 本地紧凑连续滚动 + `< 5 ms` 内存帧差判底（0 Token）。
  - 遇到系统授权弹窗、删除/付费高危确认或非预期前台切换自动刹停并返回现场 OCR 上下文。
- **自愈极速宏（Tier 1）**：AI 首次探索跑通后自动固化成宏，后续 0 云端 Token 原生全速回放；界面改版时自动原地 L1/L2 自愈并更新宏，或附带压缩图交回宿主 AI。
- **跨电脑无感版本感知 + 一键升级**：`status` / `doctor` / MCP `device_status` 每 24 小时后台异步检查 GitHub Releases（0 热路径阻塞），有新版自动提示 `update_available`；任意电脑一行 `ios-pilot upgrade` 自动升级代码并同步 `SKILL.md`。
- **底层极限压榨（Tier 2）**：W3C `/actions` 单点点击与多段滑动合并、极速裁剪控件树 `mode="tree"`（专治纯图标，0 VLM / 0 视频流耗电）、局部 ROI 裁剪 OCR（提速 3–5×）、本地 VLM 448px 降维定位 + 后台异步预热。
- **多真机并发零死锁 + 生产级诊断黑匣子（v1.0.0）**：`ports.lock` 全局防撞自动分配多机端口、多真机跨进程共享单一本地 VLM 显存（防 OOM）、高频故障语义化错误码（`DEVICE_LOCKED` / `WDA_SIGNATURE_EXPIRED` / `DEVELOPER_MODE_OFF`）、出错自动零开销保存内存现场黑匣子。
- **通用 `#if DEBUG` 应用内直达路由桥（Tier 4）**：自带零依赖单文件 [IOSPilotDebugBridge.swift](sdk/IOSPilotDebugBridge.swift)（Release 构建自动完全剔除），自家 App 拖入即可 `< 10ms` 直达深层页面并内存直读状态 JSON。
- **智能连接降级（默认 `auto`）**：优先走 USB（极速稳定且供电），未插线时自动降级走局域网 Wi-Fi 并自适应降低 MJPEG 码率防发热；也支持 `--connection usb|wifi` 显式锁定。
- **四级视觉降本漏斗 + 双层跨用例缓存**：`L0a` 精确步骤缓存 + `L0b` 跨用例全局元素缓存（< 2ms、0 Token）→ `L1` 本机 Apple Vision OCR（~10–40ms、0 Token）→ `L2` 可选本机热常驻小模型（0 云端 Token，空闲自动卸载）→ `L3` 本地解决不了时 MCP 自动附带 1 张压缩图交回宿主大模型接力。
- **内置高速无损数据传输**：Lockdown + HouseArrest 常驻连接池（免重复握手）、SHA-256 字节级无损增量跳过（重复素材 0 字节跳过）、`#if DEBUG` 桥接智能选择性无损压缩（文本/JSON/日志自动 zlib 压缩，媒体文件零压缩直传）、以及 `syslog` 自动剔除陀螺仪刷屏噪音。

---

## 1 分钟快速安装

```zsh
uv tool install git+https://github.com/JmoVxia/ios-device-pilot.git
ios-pilot init
ios-pilot doctor
```

详细文档、实测基准、MCP 8 工具说明与配置项请参考英文主文档 [README.md](README.md)。
