# Unified AI Agent API (`/api/v1/agent/*`)

面向纯视觉 AI Agent 的跨系统（Android + iOS + Remote Worker）统一 HTTP 接口：支持静态 Bearer Token 无状态鉴权、按需自动抢占与连接设备，以及跨分辨率 `0.0 ~ 1.0` 归一化坐标。

## 1. 鉴权配置

在服务端 `.env` 中配置强随机密钥即可启用：

```env
AGENT_API_TOKEN=replace-with-random-secret
```

请求时任选其一传入请求头（当 `AGENT_API_TOKEN` 为空时静态 Token 鉴权禁用）：

```http
Authorization: Bearer <AGENT_API_TOKEN>
```

或：

```http
X-Agent-Token: <AGENT_API_TOKEN>
```

> 仍兼容常规登录 Cookie 会话，同一端点可在本地测试或远程 Agent 服务复用。

---

## 2. 核心端点一览

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /api/v1/agent/devices` | 发现并列出全部在线 Android / iOS / Worker 设备（含 `platform`、`node_id`、分辨率与连接状态） |
| `GET /api/v1/agent/devices/<udid>/screenshot` | 获取 JPEG 截图；默认返回 `image/jpeg` 二进制流（Header 含 `X-Device-Width` / `X-Device-Height`），传 `?format=json` 或用 `POST` 返回 JSON Base64 |
| `POST /api/v1/agent/devices/<udid>/tap` | 点击：支持归一化 `{"nx": 0.5, "ny": 0.5}`，或像素 `{"x": 540, "y": 1200}`（默认执行点击前锁屏/系统弹窗预检，支持 `skip_guard`、`allow_dismiss_update_popup`、`fail_closed`） |
| `POST /api/v1/agent/devices/<udid>/doubletap` | 双击：同上（带点击前锁屏/系统弹窗预检） |
| `POST /api/v1/agent/devices/<udid>/longpress` | 长按：`nx`/`ny`（或 `x`/`y`）+ 可选 `"duration": 0.8`（带点击前预检） |
| `POST /api/v1/agent/devices/<udid>/swipe` | 滑动：`{"nx1": 0.5, "ny1": 0.8, "nx2": 0.5, "ny2": 0.2, "duration": 0.3}`（亦支持 `x1,y1,x2,y2`，带点击前预检） |
| `POST /api/v1/agent/devices/<udid>/text` | 输入文本：`{"text": "你好", "enter": false}`（`method=paste/auto` 默认强制前后帧 diff 校验防假阳性，详见 §6） |
| `POST /api/v1/agent/devices/<udid>/key` | 按键/系统动作：`{"name": "home"}`（支持 `home`/`back`/`recent`/`lock`/`unlock`/`power`/`enter`/`backspace`/`tab`/`space`/`volumeup`/`volumedown`）；Zero-WDA/HID 下 `back` 映射为左边缘右滑返回手势（`method:"hid_edge_swipe"`），HID 通道无法表达的操作返回 HTTP 400 而非 500 |
| `POST /api/v1/agent/devices/<udid>/find` | OCR 文本定位并可点击：`{"query": "设置", "tap": true}`；支持 `offset_x`/`offset_y`/`auto_icon_offset` 主屏图标标签自动上移（详见 §7） |
| `POST /api/v1/agent/devices/<udid>/batch` | 单请求多步执行：`{"steps": [...]}`；支持 `step_images`、单步 `step_delay`/`wait_stable` 覆盖（详见 §8） |
| `GET /api/v1/agent/devices/<udid>/apps` | 列出已安装应用（`?system=1` 包含系统应用） |
| `POST /api/v1/agent/devices/<udid>/tap_check` | 闭环点击校验：before→预检→tap→wait→after 画面 diff；`status` 支持 `ok` / `unchanged` / `recovered` / `device_touch_dead` / `app_touch_dead` / `page_frozen` / `stream_stale` / `locked` / `system_popup` / `update_popup_dismissed`，复用 `before_raw` 避免重复抓帧；连续 2 次 `changed:false` 自动分层判定并按三阶梯恢复（支持 `auto_recover`、`app`/`bundle_id`、`skip_guard`、`allow_dismiss_update_popup`、`fail_closed`） |
| `POST /api/v1/agent/devices/<udid>/hid/heal` | ESP32-HID 自愈：默认 `verify_touch=true`，BLE 重连后执行无害真实触摸复测；复测无变化时返回 `ok:false`、`touch_verified:false`、`status:"heal_retest_failed"`（禁止假 `ok`），同时返回 `hid_ok`、`ble_ok`、`retest` |
| `POST /api/v1/agent/devices/<udid>/touch/recover` | 手动触发分层触摸诊断与三级自动恢复阶梯（① `hid_heal`+复测 → ② `combo cmd h` 回主屏重进 App+复测 → ③ `restart_app` 重启 App+复测 → 均失败输出 `needs_human:true` 与蓝牙总开关人工指引） |
| `GET /api/v1/agent/devices/<udid>/touch/diagnostics` | 只读查询设备近期结构化触摸诊断日志（`logs/touch_diagnostics.jsonl`，支持 `?limit=50`） |
| `POST /api/v1/agent/devices/<udid>/open_app` | 启动应用：`{"app": "com.tencent.mm"}`（兼容 `bundle_id` / `package`；Zero-WDA 自动走 `go-ios launch` 或 HID Spotlight 兜底，不再因无 WDA 返回 409，响应含 `method`） |
| `POST /api/v1/agent/devices/<udid>/close_app` | 结束应用：`{"app": "com.tencent.mm"}`（Zero-WDA 自动走 `go-ios kill` 或 HID 回主屏兜底，响应含 `method`） |

---

## 3. Curl 调用示例

```bash
export HUB="http://127.0.0.1:5001"
export TOKEN="your-agent-token"

# 1. 列出全平台设备
curl -s -H "Authorization: Bearer $TOKEN" "$HUB/api/v1/agent/devices" | jq .

# 2. 抓取截图到 /tmp/screen.jpg
curl -s -H "Authorization: Bearer $TOKEN" \
  "$HUB/api/v1/agent/devices/<UDID>/screenshot" -o /tmp/screen.jpg

# 3. 归一化中心点击（兼容任意 Android / iOS 分辨率）
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"nx": 0.5, "ny": 0.5}' \
  "$HUB/api/v1/agent/devices/<UDID>/tap"

# 4. 输入并回车
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "uni-mobile-hub", "enter": true}' \
  "$HUB/api/v1/agent/devices/<UDID>/text"
```

---

## 4. 点击前预检（锁屏检测、系统弹窗硬停与安全推迟）

全部点击与手势端点（`tap`、`tap_check`、`doubletap`、`longpress`、`swipe`、`find(tap=true)`、`batch` 中的点击/滑动步骤，以及 `hid/heal` 复测与三级触摸恢复阶梯）在发送触摸前均会经由 `services/screen_guard.py` 对当前帧执行快速预检（macOS 下默认调用 Apple Vision `level="fast"`，支持 `zh-Hans`/`zh-Hant`/`en-US`；非 macOS 或 OCR 不可用时默认优雅降级放行）：

| 状态 (`status`) | 语义与行为 |
| :--- | :--- |
| `locked` | 识别到锁屏或锁屏密码页（中英简繁强信号、顶部大时钟+日期/键盘、密码键盘+紧急呼叫/取消/输入密码）。首步立即硬停（`ok:false`, `locked:true`, `blocked:true`, `hard_stop:true`, `tap_executed:false`），严禁发送点击并提示人工解锁；不累加触摸失效计数。`/hid/unlock` 等显式解锁端点不拦截。 |
| `system_popup` | 识别到系统级弹窗（高危凭据/验证类如 `今晚更新`/`输入密码以在今晚更新`/`Apple ID 验证`/`信任此电脑`，或系统更新提示类如 `软件更新`/`iOS Beta`/`现在更新`）。默认原地硬停（`ok:false`, `blocked:true`, `hard_stop:true`, `tap_executed:false`），附带内联 `screenshot`（data URL）、落盘截图与 JSON 报告（`logs/guard/<udid>-<ts>.jpg|.json`）及中文 `report`。 |
| `update_popup_dismissed` | 仅在纯系统更新提示弹窗（不含任何密码/Apple ID/验证/锁屏信号）、开启 `allow_dismiss_update_popup`、且识别到**唯一**高置信度（`>= 0.85`）白名单推迟按钮（`稍后`/`稍后提醒`/`稍后再说`/`以后`/`关闭`/`Later`/`Remind Me Later`/`Not Now`/`Close`）时，点击该按钮中心并抓帧复核；弹窗消失则返回 `ok:true`, `status:"update_popup_dismissed"`, `action_taken:"tapped_safe_defer"`, `tapped_button` 及文字 `report`。若复核弹窗仍在或出现新弹窗/锁屏，立即硬停。 |

**可选请求参数与环境变量**：
- `skip_guard`（布尔，默认 `false`）：单次请求跳过预检。
- `allow_dismiss_update_popup`（布尔，默认 `false`；环境变量 `AGENT_ALLOW_DISMISS_UPDATE_POPUP=1`）：允许对纯更新提示弹窗执行唯一高置信度安全推迟点击；对高危凭据/密码/验证弹窗（含 `今晚更新`/`输入密码以在今晚更新`/`Apple ID 验证`）即使开启仍强制硬停。
- `fail_closed`（布尔，默认 `false`；环境变量 `AGENT_PRECHECK_FAIL_CLOSED=1`）：当非 macOS / OCR 不可用 / 无帧时开启严格硬停（`guard_status:"ocr_unavailable"` 或 `"no_frame"`, `blocked:true`）。

---

## 5. `mobile-control` Skill 联动

当环境变量设置 `UNI_HUB_URL` 与 `UNI_HUB_TOKEN` 时，`mobile-control` Skill 中的 `mobile_ctl.py` 会自动经由 `/api/v1/agent/*` 统一操作本机及远程 Worker 上的全部 Android / iOS 设备；未设置时自动保持原有直连 ADB + iOS Console 模式。

---

## 6. `text` / `paste` 防假阳性校验

`POST /devices/<udid>/text` 在 `method` 为 `paste` 或 `auto` 时**默认开启**前后帧 diff 校验（`verify` 默认 `true`；`keystroke` 默认不校验，可显式 `verify: true` 开启）：

- 校验采用对文字输入敏感的阈值（`diff_score >= 0.15` 或 `changed_pct >= 0.25` 或局部 `local_changed_pct >= 0.8`），并用首 6 字符 OCR 探针补强判定。
- 当校验运行且画面无任何变化（`verified:false`），响应强制 `ok:false`、`verified:false`、`status` 为 `paste_unverified`（paste）或 `input_unverified`（keystroke），附带 `diff_score`/`changed_pct`/`local_changed_pct` 与中文原因提示（字未进入输入框，请确认焦点/剪贴板同步）；HTTP 仍为 200 以便读取诊断字段。
- HID 键入路径会校验固件返回的 `sent` 字符数：非空输入但 `sent == 0` 时强制 `ok:false`、`status:"type_failed"`；`sent` 少于可映射字符数时标记 `partial:true`、固件原始响应 `ok` 置为 `false`，杜绝静默成功。
- `_paste_via_hid` 响应附带 `clipboard_method`（`wda_pasteboard` / `host_clipboard`）、`clipboard_error`（WDA pasteboard 失败原因，不再静默吞掉）与 `clipboard_verified`（宿主剪贴板走 Universal Clipboard 异步同步、无法确证，恒为 `false`）。
- paste 首次无变化会自动补发一次 Cmd+V 重试（`paste_attempts` 计数），`auto` 模式非 ASCII 文本还会回退拼音键入后再校验。

## 7. `find` 主屏图标偏移点击

`POST /devices/<udid>/find`（`tap:true` 时）新增可选参数：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `offset_x` / `offset_y` | `0.0` | 显式归一化偏移，直接叠加在命中文字中心上（夹紧至 `[0.01, 0.99]`）；传非零值时优先于自动检测 |
| `auto_icon_offset` | `true` | 高置信主屏图标标签自动检测：命中文字满足短标签（≤12 字符）、窄宽（`w≤0.24`）、小高（`h≤0.045`）、`cy≥0.14`、正上方区域无其他 OCR 文字、且同一水平行存在至少 2 个对齐的同类标签（共 ≥3 个，避免误伤 App 内普通按钮/列表文字）时，点击坐标自动上移 `-0.055`（即点图标而非文字标签死区） |

响应新增字段（向后兼容）：`tap_adjusted`（bool）、`tap_offset: {"dx","dy"}`、`original_point: {"nx","ny"}`、`tap_point: {"nx","ny"}`。`batch` 的 `tap_text` 步骤透传同名参数。`tap:false` 纯查找永不改变坐标。

## 8. `batch` 增强参数

`POST /devices/<udid>/batch` 新增/调整：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `include_final_image` | `true` | 末尾返回一张压缩最终帧 `final_image`（行为不变） |
| `step_images` | `"none"` | `"none"` / `"failed"` / `"all"`：在 `results[]` 对应步骤附 `image`（压缩小图 data URL，可用 `step_images_max_dim` 控制尺寸，默认 480）；`"failed"` 仅失败/被拦步骤附图，便于排查 |
| `stable_timeout` | `2.0` | `wait_stable` 单步稳定等待上限，上限放宽至 `5.0s` |
| `step_delay` / `wait_stable` | 批量级 | 单个 step 可覆写：`{"action":"tap","nx":..,"ny":..,"step_delay":0}` 或 `"wait_stable":true` 控制该步后的等待行为 |

`tap_text` 步骤同时支持 `offset_x`/`offset_y`/`auto_icon_offset`（同 §7）。
