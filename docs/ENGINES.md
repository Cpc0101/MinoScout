# ENGINES — MinoScout 设备驱动层（现行）

## 1. 先纠正一个历史说法

上游 MiniOrangeServer 有一个 `driver/tentacle` 引擎层和 `EngineFactory`
（搬迁清单里的 **E3**）。**本仓从未搬迁它，现在也没有 `engines/` 目录或 `EngineFactory`。**

现行结构是：**executor 负责能力分派，`platform/<os>/` 负责该平台的原始动作。**
一个 executor 组合一个平台的一组函数，不再有“引擎对象”这一层。

| 平台目录 | 提供的原语 | 由谁使用 |
|---|---|---|
| `platform/android/` | `adb_command` / `adb_script` / `hierarchy` / `screen` / `low_level` / `script` | `adb` executor、脚本运行时 |
| `platform/ios/` | `wda_session`（纯 HTTP）/ `screen` / `script` | `ios_wda` executor、脚本运行时 |
| `platform/web/` | `playwright_hub` / `playwright_context` / `dom_hierarchy` / `screen` / `script` / `web_v5` | `playwright` executor、脚本运行时、V5 严格通道 |
| `platform/mac/`、`platform/win/` | `actions` / `focus` / `session` / `script` | macOS / Windows 原生 executor、脚本运行时 |

## 2. 为什么去掉引擎层

上游引擎对象同时承担三件事：建连接、缓存连接、把能力翻译成设备命令。
拆分后这三件事分别落到：

- 建连接 / 缓存 → executor 自己（adb 用 subprocess，Web 用 `playwright_hub` 的 lane，mac/win 用 Cua runtime）；
- 能力翻译 → executor 的 `execute()` + `low_level`；
- 连接形态选择 → Nexus 的 `executor_order`（唯一一个）。

多一层 `Engine` 只会让“谁持有连接”变成两处，和“Scout 可随时 kill”的约束冲突。

## 3. 多方案仍然必须可插拔

**硬规矩不变：不允许 `if backend == "appium"` 这类分叉。**
iOS 的 WDA 直连是当前唯一实现；如果以后加 Appium 或 simctl，做法是新增一个
executor / 平台模块，由 Nexus 选路，**不是**在 `WdaExecutor` 里加 `elif`。

iOS WDA 仅使用设备级 `MINO_WDA_URL_<udid>` / `config.wda_urls`、该设备的 CoreDevice 隧道，或 Scout 为该硬件 UDID 运行的 USB 转发。全局 `MINO_WDA_URL` 和默认 localhost 地址不参与选路。端口通过确定性候选和跨进程锁分配，只接受当前 `iproxy` 的本机监听；空闲、失效或退出时回收。WDA HTTP 不使用代理或跨地址跳转；失效 session 仅在下一次显式操作时重建，不重发原写入。

判据：**加第二种后端时，如果需要修改现有类的方法体，说明抽象错了。**

## 4. ClawNode 通道已删除

`remote` executor、`clawnode/` WS 服务端、mDNS 发现与配对流程已于 2026-11 一并删除。
`platform/android/adb_command.py` 仍保留“与 ClawNode 命令同名同结构”的实现，
那只是 adb 通道的命令层命名兼容，**不是一条远程通道**。

Scout 因此不再监听任何端口：它永远 dial 出去（Nexus），设备侧只做主动连接
（adb / USB、WDA HTTP、Playwright 进程内、桌面 SDK 进程内）。

## 5. 生命周期与崩溃

### Android UiAutomation 所有权

层级读取与点击使用 Scout 父进程按 ADB serial 管理的唯一 UiAutomation 会话；脚本 worker 只通过绑定 serial/run/attempt 的私有管道请求这两个原语。不同设备可并行；同一设备忙时立即不执行。所有者持有进程终身的本机 OS 锁，同一系统账号下的 dev/prod Scout 实例不会同时控制同一 serial；不同主机、系统账号或同一设备的不同 ADB 地址不在此锁范围。每台设备仍须只分配给一个 Scout 节点。

点击只发送一次，不调用会透明重试的 SDK 写接口，也不回退到 ADB tap/swipe。一次写入未获可靠回执时停止该 run；父进程保留设备 lane，直到原调用实际退出，之后必须显式读取新层级才允许下一次写入。自动锚点解析不解除未知状态，不能复用旧层级、旧坐标或在未确认点击后继续输入。层级读取不切换到 shell UiAutomation。

### 本机邮件验证码

直接插件调用和脚本使用同一个父进程 IMAP broker。一组本机插件归属、邮箱和凭据只保持一条只读连接；脚本通过现有私有管道提交已绑定账号的一次性请求，密码和邮件正文不走管道。预准备时读取当前 UIDVALIDITY/UIDNEXT，等待时合并搜索，同一邮箱至少间隔两秒；按实际收件人、配置的发件地址、主题和 UID 边界过滤。取消、超时或 worker 退出后退订，最后一个订阅结束即关闭连接。只有当前仍有效的一次性请求可以收到验证码，重试读取直接插件回执不会返回旧验证码。

### Playwright 并发

`MINO_WEB_PLAYWRIGHT_LANES`（默认 8，范围 1–64）是节点的请求上限。直连、v5、正式脚本和调试共用同一个 lane 池。宿主机可用内存预留 1 GiB，余量按每 lane 1 GiB 计算，低内存或无法读取指标时只允许单 lane。新准入会计入已占用（包括尚未启动的预留和隔离）的 lane；降额不关闭现有浏览器，只暂停超额的新准入。Nexus 的容量心跳保留已占用数，空闲数以当期内存上限为准。

| 事件 | 处理 |
|---|---|
| 设备掉线 | 下一次 probe 在 `HEARTBEAT.device_delta` 里如实报 `disconnected`；不自行反复重连 |
| 浏览器 / 桌面 runtime 卡死 | 超时后隔离 lane / 拒绝新输入，等下一次任务或重启进程 |
| Scout 进程重启 | 所有句柄重建。**这是可接受的** —— Scout 无持久状态，代价上限是当前那一步重跑 |

**不要为了保住连接而引入优雅关闭依赖。** Scout 必须能被随时 kill。
