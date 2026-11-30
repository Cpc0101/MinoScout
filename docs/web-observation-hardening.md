# Web 观察链路加固（2026-11-30）

本轮在工作区已有 iframe 修复上增量修改，不发布、不安装、不重启 Scout。

## 已实现

- Frame 路径缓存只保存从主文档开始的完整链，防止嵌套路径被污染。
- frame 元素优先 data-testid/id/name/title/src；序号后备同时覆盖 iframe/frame。
- DOM JS 不再跨文档递归。Python 分别进入所有子 Frame（包括同源、about:blank、srcdoc 和 sandbox），因此节点引用、快照和执行作用域一致。
- 指定 frame 的 hierarchy 只合并该 frame 的后代，不读取兄弟 frame。
- 子观察 missing/truncated 合并到父观察；新增 frames_collected/frames_hidden/frame_errors/frame_observations/complete。
- hierarchy 把 complete 和 observation 交给脚本层。确定性断言对不完整观察中的缺失返回 unknown，不将其作为否定断言的证据。
- CSS 重复目标、重复输入、重复上传不再静默选第一个；等待选择器保留 Playwright 严格性；显式 Shadow host/容器缺失或不唯一时不回落主页面。
- open Shadow DOM 保留递归采集；祖先隐藏检查穿过 shadow host；命中检查从顶层 document 穿入 open shadow root，能识别外部遮挡。
- 增加 attached/in_viewport/occluded/receives_events/readonly。这些是观察时刻的提示，不替代操作时的 Playwright actionability。
- Canvas 和不可穿透的自定义元素标记不完整，避免将结构缺失误判为内容不存在。
- 轴对齐 frame 缩放按布局尺寸换算坐标；旋转/斜切/透视不提供伪精确 bounds/center，并标记 coordinate_space_known=false、frame_coordinates_unknown。元素引用仍可以走原生操作。
- 点击节点的 handle 保留至实际点击结束，预检失败和操作结束均释放。

## 验证

遵守仓库不写 tests/test_*.py、不运行 pytest 的约束，使用临时文件 smoke。

- 14 项：嵌套缓存、同源和 opaque frame、隐藏 frame、祖先透明、open Shadow DOM、frame 链、节点解析和输入、重复 CSS、遮挡、子 missing、旧引用和不完整否定观察。
- 4 项：缩放坐标、旋转坐标未知、真实节点点击 handle 生命周期、Shadow DOM 外部遮挡。
- Python compileall、git diff --check。

以上隔离 Chromium smoke 共 18 项通过。固定 Playwright 所需的 Chromium 1148 未安装，验证使用本机已有 Chromium headless shell 1234；没有安装新浏览器，也不声称固定发布运行时或业务真机验收通过。

## 仍未完成

- frame 跨祖先裁剪、整页可见性与父文档遮挡的完整几何融合。
- 无稳定属性且位于 Shadow DOM 内的 frame 定位后备。
- 虚拟列表的业务 key、分页/滚动覆盖证明。
- Portal 触发器与浮层关联、自定义组件语义适配。
- 富文本编辑器模型写入和保存结果适配。
- Canvas/WebGL 对象语义层、PDF/视频内容验证。
- 浏览器原生弹窗、文件拖放及窗口生命周期的组件级验收。

本轮不是全组件兼容完成，也没有把只读观察或手势成功记为业务测试通过。

## 第二轮增量（2026-11-30）

### 可调用的组件能力

```python
# 小范围观察，避免无关节点占用预算。
tree = app.hierarchy(scope_css="#orders")
# 浮层可以挂在 body，不要求位于触发器的 DOM 容器中。
popup = app.hierarchy(related_to_css="#country-trigger")
# 从本次快照读取滚动容器，滚动后重新观察，不复用已重绘的业务节点。
container = tree.data["observation"]["scroll_containers"][0]
result = app.scroll_node(container, delta_y=300)
next_tree = app.hierarchy(scope_css="#orders")
```

上述片段依赖业务页面真实选择器，不是该业务的完整测试或全量扫描器。

- `collections` 暴露 total_count、rendered_count、visible_count、observed_indices、business_keys、coverage_complete。总数来自 aria-rowcount/data-total-count/aria-setsize；未知总数保持 null，不从当前挂载行数猜总数。滚动或虚拟集合未覆盖时返回 collection_coverage_incomplete。
- `scroll_containers` 携带本次 node_ref/snapshot_id、滚动位置与尺寸；frame 内元数据同时带 frame_selectors。
- `scroll_node` 校验当前引用、可见滚动容器和有界整数距离，通过现有写入连接守卫后滚动。返回 before/after/moved；到边界 moved=false，不等于业务断言通过。两个动画帧只用于读取滚动结果，不代表业务异步加载完成。
- 节点携带业务 key、行号、expanded 和 related_targets；Portal 作用域通过唯一触发器的 aria-controls/aria-owns 显式切换，缺失/多目标不猜测。作用域观察不会合并兄弟 iframe。
- 普通 input/textarea/contenteditable/plaintext-only 走浏览器原生 fill；原生 select 在写前唯一解析 label/value，按 index 一次选择。只读、禁用/重复选项在写前拒绝，不再 label 失败后尝试第二次写。
- contenteditable 的 DOM 文本可经确定性 value 观察读取；这不证明 Monaco/ProseMirror 等编辑器内部模型或服务器保存成功。
- 虚拟列表复用同一 DOM 节点时，节点引用校验 id/type/role 和最近业务 key，身份变化拒绝旧引用。
- frame 坐标同时裁剪祖先 frame、父文档视口、overflow 容器；父页面遮挡传播到 occluded/receives_events。无法确定的几何/命中不会冒充有效坐标或事件接收能力。
- 无稳定属性的 open Shadow DOM frame 增加经元素身份核对的 composed-tree 选择器后备。frame 解析按实际选择器逐层定位，支持调用方的 `#frame-id`，不要求与采集器生成的字符串完全一致。
- 动作区分写前失败和写后未知；写前拒绝有结果记录且 execution_started=no，不误隔离为 write_outcome_unknown。

### 验证与剩余边界

第二轮新增 28 项隔离浏览器 smoke；连同第一轮 18 项，共 46 项回归通过。仍使用已有 Chromium 1234，不是发布固定的 1148。

第二轮已覆盖前述普通 frame 裁剪/遮挡、匿名 Shadow frame、Portal 关联、虚拟集合观察和滚动、普通可编辑 DOM 的输入。

尚未完成的是：虚拟列表逐业务 key 的全量扫描及覆盖证明、框架专用编辑器模型/保存适配、Canvas/WebGL 对象语义、PDF/视频内容、原生弹窗和拖放专用流程。没有改动 tests/test_*.py、没有 pytest、没有业务真机验收或发布。

## 第三轮增量（2026-11-30）

### 全量集合扫描

新增 `app.scan_collection(...)`，调用方必须提供来源明确的 `expected_keys`，不能用当前挂载行数反推预期全集。

```python
result = app.scan_collection(
    scope_css="#orders", row_css="[data-row-key]",
    expected_keys=source_order_keys, key_attribute="data-row-key",
    scroll_css="#orders-scroll", next_page_css="#next-page",
    busy_css="#orders-loading", revision_attribute="data-dataset-version",
    timeout_ms=60000, max_steps=500, max_pages=100,
)
```

- 扫描从滚动顶部开始，步进重叠观察，按业务 key 去重；每次滚动重新获取容器引用。
- 每片读取等待有界稳定窗口和 aria-busy/显式 loading 结束。两次相同观察本身不等于覆盖完成。
- 分页显式点击唯一下一页控件，等待页面内容变化，并读取最后一页。下一页控件缺失、多义、页数/步数/时间超限均不能当作结束成功。
- 返回预期 key 清单哈希、缺失 key、逐 key 首次观察 ID、扫描片段哈希、页数及滚动步数。
- 缺 key、重复可见 key、未提供 key 的行、意外 key、版本变化、持续 loading、点击后页面不变化均拒绝完整覆盖。
- 指定版本属性时覆盖证据绑定该版本；不指定时只证明扫描时间区间内观察过全部预期 key，不声称某一瞬间集合的原子快照一致性。
- 当前遍历面向纵向内部滚动容器与显式分页。树的展开、横向虚拟列、页面自身滚动及业务专用加载协议不在此扫描器的完整覆盖声明内。
- 扫描完整不是业务断言通过，不会代替每一行的业务预期校验。

### 编辑器模型适配

新增 `app.edit_editor(scope_css=..., text=..., adapter=..., frame=...)`，支持显式 `contenteditable`、`codemirror5`、`monaco`。

- CodeMirror/Monaco 通过聚焦与键盘输入，不调用 setValue/setText 等接口伪造用户编辑。
- 输入后回读编辑器模型，核对内容；Monaco 同时核对模型 URI，模型被替换时拒绝确认。
- 未暴露适配 API、多个编辑器、只读、模型不接受文本均明确 blocked；写后结果未知保留隔离状态。
- 记录长度与哈希，不把输入正文写入新增适配结果；返回 saved_verified=false。
- 模型内容一致不证明服务端保存。保存按钮、请求/回执、刷新回读需要业务页面的明确契约；CodeMirror 6/ProseMirror 等仍需各自适配，不隐式套用 CodeMirror 5。

### 本轮验证

新增 24 项 smoke：集合扫描 9 项、扫描异常边界 6 项、contenteditable/真实 CodeMirror 5.65.21 六项、真实 Monaco 0.52.2 三项。

第三轮为验证固定运行时，将 Playwright 1148 headless shell 与 FFMPEG 下载到 `/tmp/mino-fixed-browser` 隔离目录，不改 Scout 安装、服务或全局浏览器配置。此前 46 项与新增 24 项合计 70 项全部在该固定浏览器复跑通过；Python 编译和 diff 检查通过。

## 第四轮增量（2026-11-30）

### 网页弹窗、窗口、拖放与媒体

新增脚本接口：

```python
app.tap_dialog(css="#delete", dialog_type="confirm",
               expected_message="确定删除？", accept=True)
app.open_popup(css="#details", expected_url="https://example.test/details")
app.drop_files(css="#drop-zone", paths=["/absolute/path/report.csv"])
state = app.observe_media(css="video")
app.control_media(css="video", action="play")
app.control_media(css="video", action="pause")
app.control_media(css="video", action="seek", position=3.0)
```

- `tap_dialog` 在真实点击前注册监听，精确校验 alert/confirm/prompt 的类型和文案，明确接受/取消。不匹配或额外弹窗取消并阻塞；finally 清理监听，回调错误不得被成功结果吞掉。prompt 正文参与脱敏，结果只记录长度。
- `open_popup` 捕获实际 popup Page，按对象身份切换，不靠 URL 子串或 tab 序号猜窗口。拒绝外部 context Page、关闭窗口、多个窗口和等待超时；支持明确 about:blank。未指定 expected_url 时不声称 URL 已匹配。
- `drop_files` 要求已有 file_upload 能力，接受 1..20 个普通文件，总量不超过 20 MiB；非阻塞打开后 fstat 校验，拒绝设备文件/FIFO。使用 DataTransfer/File 发送合成 drag 事件，返回文件大小和哈希。它不等于可信 OS 拖放，不证明服务端上传成功（upload_verified=false）。
- `observe_media` 读取 HTMLMediaElement 播放、缓冲、错误、音量、时间、视频尺寸和活动字幕 cue；输出集合和文本长度有界。
- `control_media` 通过媒体 API play/pause/seek 并回读状态，play 等待有界，未知时长/越界 seek 在写前拒绝。不是原生媒体控件点击或视频内容断言（content_verified=false）。
- 组件写入前校验操作期限、连接和当前 Page 租约身份。写后异常保留未知结果和运行隔离，不自动重试。

### 验证

使用临时隔离 smoke，不修改单元测试，不运行 pytest。第四轮新增 25 项：网页弹窗契约和取消、prompt 脱敏、监听清理、实际 Hub popup 绑定、外部 Page 拒绝、实际 DataTransfer 内容、普通文件校验，以及生成 WAV 的播放/暂停/seek、无弹窗/无窗口超时、重复目标和非媒体边界。

第四轮收尾已将此前 70 项和新增 25 项全部在隔离的固定 Chromium 1148 复跑，合计 **95 项通过**；Python compileall 和 git diff --check 通过。这是工程契约回归，不是目标业务验收。

## 第五轮：补齐通用契约适配（2026-11-30）

用户当前没有业务环境，要求按正常测试逻辑实现。此轮完成通用组件能力，并用隔离页面覆盖实际框架、正常流程和失败边界；不把 fixture 当业务验收。

### 编辑与保存

- `edit_editor` 增加 `codemirror6`、`prosemirror`。必须提供 `editor_ref`，指向应用显式暴露的真实 EditorView；不猜私有 DOM 字段，不修改模型。跨 frame 定位、键盘多行/段落输入、空文本、只读检查与模型回读均有实现。
- 每次键盘写入重新校验连接、期限和 Page 身份；CodeMirror 6/ProseMirror 回读检查 view 未替换、未销毁且仍挂载。文本参与出口脱敏。
- `save_editor` 必须提供精确 URL、POST/PUT/PATCH 方法、JSON 请求与预期 JSON 回执；只捕获点击后产生的匹配请求，排除旧在途响应，拒绝重复匹配请求，并等待请求完成。
- 保存前先确认当前模型内容符合预期；只有成功 HTTP 状态、回执匹配以及页面刷新后模型内容匹配全部成立，才返回 `saved_verified=true`。HTTP 成功但未持久化、错误回执、无请求、写后超时均拒绝确认并隔离；刷新后等待有界的页面/编辑器初始化，不自动重试保存。
- 该接口验证显式业务契约，不声称读回一定绕过业务 Service Worker/应用缓存，也不适配没有 JSON 回执的任意保存协议。

```python
app.edit_editor(scope_css="#editor", adapter="codemirror6",
                editor_ref="testViews.article", text="第一行\n第二行")
app.save_editor(save_css="#save", response_url="https://example.test/api/article",
                request_method="PUT", request_json={"text": "第一行\n第二行"},
                expected_response={"saved": True}, scope_css="#editor",
                adapter="codemirror6", editor_ref="testViews.article",
                expected_text="第一行\n第二行")
```

### 浮层、树和日期

- `select_component` 接受明确的 trigger/popup/option/value 选择器。浮层可以没有 ARIA 关联、挂在 body；唯一选项实际点击后，轮询值或指定属性回读。可用于明确定位的自定义 DatePicker、TreeSelect、列表浮层。
- `expand_tree` 读取唯一节点的 aria-expanded，明确展开/折叠并回读；已经满足目标时不重复写。`children_complete=false`，展开一个节点不等于全树覆盖。
- `fill_date` 支持原生 date input，要求规范有效日期；写前检查类型、只读、禁用和 min/max，写后检查值与 validity。不猜自定义日历布局。

### Canvas/WebGL、PDF 和视频证据

- `observe_canvas` 读取应用明确暴露的 `data-*` JSON 对象契约，按稳定 ID 校验完整预期列表及字段，拒绝重复 ID、缺契约、错误值和过大结果。返回语义来源和哈希，不把应用声明当实际像素验证。
- `capture_component` 获取真实组件 PNG，通过既有 `_report(image=CapturedScreen)` 持久化 artifact；支持 Canvas/WebGL、PDF 渲染 canvas 和视频等实际可见区域。
- 提供 PNG 基准时执行严格尺寸与 RGBA 全像素比较，不设置隐式容差；不匹配记录失败及实际图片。没有基准只取证，`content_verified=false`。基准/截图限制 400 万像素，基准文件限制 20 MiB。
- 视频取证要求暂停、seek 完成且已有解码数据；截图前后回读时间与播放状态，防止播放中截到无法绑定时间的帧。结果带当前媒体状态。字幕显示可纳入组件基准，但未实现自动字幕文字识别或逐帧全视频验收。
- `observe_pdf` 读取应用显式暴露的真实 PDF.js document，验证 1..50 个指定页的精确文本；保留文档指纹、页码、文本哈希，并检查读取期间文档身份不变。文本拼接规则为 item.str 加 hasEOL 换行；未覆盖页不声称全部页通过。
- PDF 渲染内容通过对应实际显示组件的 PNG 基准验证；文本通过不等于渲染通过。原生浏览器 PDF 插件没有 PDF.js 引用时明确阻塞，不解析伪造 DOM。

```python
app.observe_canvas(css="#chart", objects_attribute="data-test-objects",
                   expected_objects=[{"id": "sales", "value": 100}])
app.observe_pdf(pdf_ref="PDFViewerApplication.pdfDocument", expected_pages={1: "第一页预期文本"})
app.capture_component(css="#chart", baseline_path="/absolute/path/chart.png")
app.control_media(css="video", action="pause")
app.control_media(css="video", action="seek", position=3.0)
app.capture_component(css="video", baseline_path="/absolute/path/frame-at-3s.png")
```

这些示例的选择器、view/PDF 引用、业务 key 和基准必须来自调用方实际契约，不是默认注入应用的测试数据。

### 文件选择与权限边界

- `choose_files` 在真实点击前监听浏览器 filechooser，设置文件后回读 FileList，校验文件名/大小和多选约束；文件在写前非阻塞打开、校验普通文件并读取有界快照，避免路径变更后读取无界内容。
- 返回 `selection_verified=true`，但 `upload_verified=false`、`os_dialog_verified=false`。它覆盖浏览器选择文件流程，不冒充系统文件管理器或可信 OS 拖放。
- 浏览器权限前置继续使用既有 `set_permission(permission, "granted"/"prompt", origin=...)`，不自动接受 OS 权限弹窗；既有 denied 不可靠时明确 blocked 的合同保持不变。

### 打包

补齐 pyproject package-data 中 `platform/web/dom_collect.js`，避免 wheel 中漏掉运行时采集脚本。构建采用隔离 setuptools 构建环境，不安装/升级当前 Scout，也不重启服务。wheel 属于本地开发产物，不是冻结安装包或已发布版本。

### 第五轮验证结果

新增 46 项隔离 smoke（正常/真实框架 29 项，失败边界 17 项）。此前 95 项与本轮 46 项全部在固定 Chromium 1148 复跑，合计 **141 项通过**；Python compileall、DOM JS 语法检查、git diff --check 通过。

固定 fixture 使用 CodeMirror state 6.5.2/view 6.38.1、ProseMirror state 1.4.3/view 1.39.2、PDF.js 4.10.38；仅下载到隔离临时目录，不添加 Scout 产品依赖。包含真实 HTTP POST/PUT/PATCH 保存服务、旧在途/重复请求排除、错误回执和未持久化拒绝，以及真实 PDF 文本/渲染、WebGL 像素、暂停视频帧和浏览器 filechooser。

本地 wheel 已构建，逐项核对新增适配模块及 DOM JS 与工作区内容一致，并从解包目录导入运行时、采集脚本与新增 App API。产物和回归日志位于 `/Users/changpengcheng/code/MinoScout/build/web-component-hardening/`，机器可读报告为该目录的 `verification/report.json`。未运行 pytest，未修改既有单元测试及其他用户变更，未发布或重启 Scout。

## 第六轮：原生弹窗与冻结交付（2026-11-30）

### 原生弹窗接口

新增 `handle_native_dialog`，必须在显式选择的 mac/win App 上调用；Web App 调用直接拒绝，不隐式换执行器。

```python
native_app.handle_native_dialog(
    owner_package="com.example.NativeOwner", window_title="精确窗口标题",
    expected_texts=["精确请求文案"], button_label="允许", button_role="AXButton",
    window_id=explicit_window_id, timeout_ms=5000,
)
```

- 在既有桌面租约、session generation 和序列化 Cua runtime 下执行，沿用 `tap_element` 能力，不引入另一种驱动。
- 核对唯一 owner 进程、窗口 ID/标题、当前桌面可见性，读取同一窗口的结构化 AX/UIA 元素与 PNG；精确校验文案和唯一可用按钮。
- 只用当前观察的 element_token 点击，不根据按钮文字猜坐标，不匹配 Web 内容中的假弹窗按钮。缺 token/结构化元素、过大/截断结果、图像/窗口身份不一致都在写前拒绝。
- 点击前再次核对 owner/window、连接和取消状态；点击后等待该窗口真正从 owner 窗口列表消失。窗口不消失、owner 替换、写后异常或回执丢失均保留未知结果并隔离 native lane，不自动重试。
- 返回 `dialog_closed_verified=true` 仅证明观察到该窗口关闭，`permission_verified=false`；权限是否授予需要目标应用的后续状态断言。
- 原生 PNG 交给既有 Action 报告的 image/artifact 通道，动作 data 不塞 base64；保留捕获、快照、owner/窗口身份和图像哈希。失败后已经取得的图像也保留。
- 当前合同面向独立窗口，不把同一主窗口中不可区分的 sheet、隐藏弹窗或 Secure Desktop 当成已支持的独立窗口。
- Scout 自身尚无辅助功能/录屏授权时无法用这个接口自举授权；Windows UAC/Secure Desktop 仍受既有桌面 readiness 门禁阻塞。

### 本轮验证

新增 26 项隔离 native 合同 smoke：macOS/Windows 的真实 SDK 输入类型、准确窗口/token、PNG 和 artifact 报告、Executor/App 路径、重复目标、禁用、Web 假按钮、缺 token、文案/窗口/owner 变化、截断、取消/断线、无回执与窗口不关闭隔离，以及参数校验。

此前 141 项与新增 26 项全部复跑，合计 **167 项通过**；原生合同使用假的窗口/驱动回执，不声称真的 OS 弹窗通过。Web 回归仍使用固定 Chromium 1148。Python 编译、JS 语法和 diff 检查通过。

### 冻结产物

PyInstaller 6.16.0 仅安装到 `/tmp/mino-pack-tools`；没有安装/升级常驻 Scout。已在本机实际构建 darwin-arm64 冻结目录，并在隔离配置目录实际运行 probe 和 worker-check。worker-check 覆盖真实 ScriptRecords.submit、spawn、保留 debug fragments 与关闭流程，不操作业务设备。

固定 Chromium 1148、headless shell 1148、FFMPEG 1010 仅下载到冻结产物目录。复用本轮真实冻结目录调用既有打包/自检流程，不跳过真实 probe/worker-check。候选包使用当前工作区版本 `0.1.182`；工作区包含已有未提交源码，因此 build 标记 dirty/local，不是已发布版本。

产物位置：`/Users/changpengcheng/code/MinoScout/build/web-component-hardening/release-candidate/`。合并 bootstrap 包按既有合同包含 app/runtime，browser 层单独提供；不能把 bootstrap 包声称为已内嵌 browser 的全量合并包。

四个候选 zip 已核对 SHA256 和 ZIP CRC；app/合并包内新增 native/Web 模块与当前源码逐字节一致，最终 wheel 解包导入也通过。打包元数据 `validated=true` 来自实际自检，`dirty=true` 保留工作区事实；仅完成本地候选产物，没有上传、安装或重启。

## 当前尚未完成（以此节为准）

- 真实 OS 权限状态验收、原生文件管理器选文件及跨窗口可信文件拖放；接口与隔离 native 合同不能代替实际系统验收。
- Cua 0.34.1 的 DragInput 没有独立 source/destination 捕获引用参数。当前没有增加猜测跨窗口坐标或浏览器合成拖放的“可信 OS 拖放”兜底。
- 无公开 view/PDF/Canvas 契约的私有组件对象语义、业务视觉基准、全树/全视频字幕覆盖，以及实际业务保存协议验收。
- Windows/Linux 原生冻结构建和系统验收：当前执行宿主为 macOS ARM64，没有对应平台环境。
- 远程发布/部署和真实业务端到端验收：没有发布目标或业务环境，未执行；没有重启或覆盖现有 Scout。

原生通用弹窗实现和本机冻结交付已推进，以上项目仍保留未完成，不宣称全平台或业务测试通过。

## 第七轮：代码审查与缺陷修复（2026-11-30）

本轮仅检查、复现并修复现有代码，不扩展组件接口，不构建、发布、安装或重启 Scout。

### 已复现并修复的 7 个缺陷

1. Web 写后失败时先报告再设置停止闩：报告异常会丢失停止闩。现在先设置闩，报告失败保留 `report_failed`，不覆盖最初失败。
2. Canvas/保存契约使用 Python 普通相等比较，`true` 与 `1` 会被混同。现在递归比较 JSON 语义，布尔与数字严格分离；有限数字 `1`/`1.0` 仍兼容，拒绝非法 JSON 契约。
3. contenteditable 子节点已经脱离，但作用域祖先仍连接时，旧对象仍能被读取。现在校验编辑节点连接及所属作用域。
4. Monaco 模型被替换成同 URI 的新对象时，只比较 URI 会漏检。现在绑定模型对象身份，同时校验 editor/DOM 归属；CM5/CM6/ProseMirror 也检查实例和作用域。
5. 集合扫描读取旧 Page 后没有持续校验租约，可能返回错误页面的完整覆盖。现在在采样、记录和最终覆盖判断前核对同一 Page。
6. 原生元素观察 `elements_complete=false` 或数量不一致仍可点击。现在要求明确完整性，拒绝未知、过滤、截断、降级或数量不一致的快照。
7. 原生契约校验在异常回执边界之外，参数错误缺少执行前回执。现在参数、平台及 runtime 状态错误都返回 `execution_started=no`。

### 同步修复与边界加固

- 编辑器复用组件操作边界；写后取消保持 `ScriptHalt` 和原取消原因，写闩先于报告 I/O，结果超过期限不能通过。
- 桌面 Action 在报告前保留 executor 停止控制；原生截图载荷格式错误会记录 blocked，而不是直接抛出解析错误丢失动作结果。
- dialog 回调写门禁失败时关闭本例拥有的浏览器租约，不回答未知弹窗，释放模态阻塞并保留原失败原因。
- popup 增加有界静默观察，拒绝窗口稍后出现的第二个 popup；成功返回之前移除监听。监听清理失败会关闭本例资源并 blocked，finally 清理不能覆盖原回执。
- 媒体 play 的定时器在 finally 清理；seek 的未知 currentTime 不再触发 TypeError；字幕在分配数组前限制读取数量。
- 组件截图绑定实际 ElementHandle，校验捕获后的连接身份及实际 PNG 大小；基准以普通文件的有界快照读取。基准或后置校验失败仍保留已经取得的截图证据。
- 原生截图在 base64 解码前限制编码长度，验证 PNG 完整性并实际解码；损坏图片不能成为点击前证据。
- 保存在刷新模型回读成功前再次检查请求数量，不能忽略刷新/初始化期间出现的重复保存请求。
- Web 停止闩只证明本例禁止继续写入，不证明 browser context 已物理关闭。回执改为 `resource_isolated=false`、`write_blocked=true`、`isolation_scope=case_write_latch`，不再夸大资源隔离事实；异常 modal/监听清理有独立的本例资源关闭路径。

### 本轮实际验证

先运行临时反例脚本，7 个缺陷全部复现；修复后同一脚本 7 个反例均不再成立。最终重新运行既有 167 项和新增 30 项，合计 **197 项隔离工程 smoke 通过**，并运行 Python compileall、DOM JS 语法检查及 git diff --check。

新增回归脚本：`/tmp/mino_audit_smoke.py`，日志：`/tmp/mino_audit_smoke.py.log`；修复前反例日志：`/tmp/mino_audit_before.log`。原生正向 fake SDK fixture 补齐真实 SDK 的 `elements_complete=true` 回执；缺失该回执的场景另行验证为写前拒绝，不以假的完整性替代真实系统验收。

机器可读审查报告：`/Users/changpengcheng/code/MinoScout/build/web-component-hardening/verification/code-audit.json`，包含当前源码指纹、各脚本/日志指纹和通过数量。没有运行 pytest，没有修改已有单元测试或用户无关变更。

**产物有效性：** 第六轮 wheel、冻结目录及候选 zip 保留的是修复前源码，本轮未重建，不能用于验证本轮修复或声称与当前工作区一致。历史报告中的打包自检仅适用于当时产物；本轮报告明确标记 `artifacts_match_current_source=false`。真实业务环境与真实 OS 权限验收仍未执行。
