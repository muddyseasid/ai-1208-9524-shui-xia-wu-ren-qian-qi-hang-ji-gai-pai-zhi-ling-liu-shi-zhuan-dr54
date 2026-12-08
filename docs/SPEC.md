# 协议与接口契约规范 (`auv_mission_fsm`)

## 1. 水声分帧协议语法

### 1.1 帧结构

每条可执行指令帧以 `$AUV[` 开始，以 `$END` 结束；流首允许携带 UTF-8 BOM（`\xef\xbb\xbf`），帧间可含空白或中段 BOM：

```text
$AUV[seq=<int> auv=<id> chart=<ver> mode=<phase> idem=<key> expect_ver=<int>]
  <SONAR ping=<num>kHz floor="<utf8>" temp=<num>C clarity=<float>>
  <WP lat=<deg|dms> lon=<deg|dms> depth=<num> phase=<phase> heading=<deg> speed=<kn> site="<utf8>">
  { <nested key=value / key:value / array metadata> }
$END
```

- **必填帧头字段**：`seq`（整数帧序号）。
- **可选帧头字段**：`auv`（默认继承会话潜器编号）、`chart`（默认继承会话绑定海图版本）、`mode`（默认航段阶段提示）、`idem`（幂等键，默认 `{auv}:{chart}:seq-{seq}`）、`expect_ver`（潜器水位乐观锁期望版本号）。
- **坐标与数值格式**：
  - `lat` / `lon` 支持十进制度（如 `11.3520`、`-14.25`）与度分秒标记（如 `11°21.5′N`、`142°11′54″E`、`142°15.0′W`），纬度范围 `[-90, 90]`，经度范围 `[-180, 180]`。
  - `depth` 支持千分位逗号与可选单位后缀 `m`（如 `3,850.5`、`2,450.25m`）。
- **嵌套元数据**：`{...}` 与 `[...]` 支持 `:` 或 `=` 分隔，支持字符串内 `\"`、`\\`、`\n`、`\t` 转义；默认最大嵌套深度 `8`，超限立即触发 `NESTING_DEPTH_EXCEEDED` 并隔离当前帧。

### 1.2 潜航阶段合法状态转移表

| 当前阶段 | 允许转移至 | 阻断动作说明 |
|---|---|---|
| `SURFACE` | `DIVE`, `CRUISE` | 禁止水面直接悬停采样或上浮 |
| `DIVE` | `DIVE`, `CRUISE`, `HOVER_SAMPLE`, `ASCENT` | 允许正常转入各水下工况 |
| `CRUISE` | `DIVE`, `CRUISE`, `HOVER_SAMPLE`, `ASCENT` | 允许自由切入下潜、采样或上浮 |
| `HOVER_SAMPLE` | `HOVER_SAMPLE`, `CRUISE`, `ASCENT` | 禁止机械臂悬停态直接下潜，须先切入 `CRUISE` 回收 |
| `ASCENT` | `ASCENT`, `CRUISE`, `SURFACE` | 禁止上浮配平态直接下潜或悬停采样，须先切入 `CRUISE` |

## 2. 安全校验与提交语义

1. **增量早吐 vs 缓冲提交**：
   - `<SONAR ...>` 标签闭合且海图版本未失效时，立即产出 `early_emit_sonar`，不修改任何潜器航迹状态。
   - `<WP ...>` 标签与 `{meta}` 缓冲至 `$END` 完整到达后，由 `no_dive_zone_guard` 逐段检查禁潜区点面、安全缓冲带、跨段光缆走廊穿行、潜器耐压上限与航速上限。
2. **原子性与幂等性**：
   - 同帧内多个 `<WP ...>` 航段在同一 SQLite WAL 事务内全成功或全回滚。
   - 重复提交相同 `idempotency_key` 返回 `idempotent_replay`，不重复写入航点也不递增 `lock_version`。
   - 携带过时 `expect_ver` 时返回 `OPTIMISTIC_LOCK_CONFLICT` 并隔离，保留最新已提交深度水位。
3. **常见隔离错误码**：
   - 截断类：`TRUNCATED_EOF_FRAME`、`TRUNCATED_IN_HEADER`、`UNCLOSED_PRIOR_FRAME`、`UNCLOSED_STRING`、`UNCLOSED_TAG`、`UNCLOSED_META_BLOCK`
   - 语法与状态类：`NESTING_DEPTH_EXCEEDED`、`ILLEGAL_PHASE_TRANSITION`、`WAYPOINT_LOOP_LIMIT`、`MALFORMED_HEADER`、`MALFORMED_WAYPOINT`、`MALFORMED_METADATA`
   - 几何与安全类：`NO_DIVE_ZONE_BREACH`、`CABLE_CORRIDOR_CROSSING`、`CRUSH_DEPTH_EXCEEDED`、`NEGATIVE_DEPTH`、`OVERSPEED_LIMIT`
   - 版本与并发类：`STALE_CHART_VERSION`、`OPTIMISTIC_LOCK_CONFLICT`

### 2.1 三维几何与米制净距裁决

1. **三维航段保护体判定**：禁潜区被建模为多边形足迹沿 `min_depth_m`–`max_depth_m` 深度带拉伸的保护体。航段按参数 `t∈[0,1]` 插值深度，仅当足迹穿越点的插值深度落入深度带时才计为 `CABLE_CORRIDOR_CROSSING`。因此浅航越过深埋光缆后再下潜不会误拦；斜穿或在带内擦碰（米制/度制净距内）一律拒收。
2. **纬度感知米制投影**：净距在以参考纬度锚定的等距圆柱局部投影（`LocalMetricProjection`）中以米计算，经度尺度乘 `cos(lat)` 修正，高纬地区不再把一经度误算为约 111.3 km。区域可同时声明 `clearance_m`（米制）与 `clearance_deg`（度制），任一被突破即拒收。
3. **零坐标合法锚点**：潜器水位位于 `(0.0, 0.0)` 时仍是合法起始锚点，首条航段照常参与三维穿行检测；仅当显式不存在历史水位时才跳过航段检查。
4. **海图精度系统裁定**：海图版本携带 `horizontal_uncertainty_m`（测绘水平不确定度，米）。当不确定度达到低精度阈值（默认 100 m）时，守卫进入 `system_arbitrated_low_accuracy` 策略，自动把每个保护带的米制净距叠加该不确定度；贴近保护带的航段被保守拒收，离带足够远的航段不受影响，避免“拦多耽误科考、放宽碰缆”的两难。
5. **改派回执可核对**：每帧产出确定性 `frame_receipt`，逐航段给出 `leg_adjudications`（起止坐标/深度、航段米制长度、最近净距、实际叠加的海图不确定度、违规码与保护带 ID），并与 SQLite WAL 的原子入库结果（`committed` / `idempotent_replay` / `quarantined`、幂等键、水位锁版本）配对。回执不含时间戳，逐字节、随机分块与整包输入产生逐条一致的回执。

## 3. HTTP API 契约

基础服务由标准库 `ThreadingHTTPServer` 提供，默认容器内端口 `8000`（宿主机映射 `18353`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、激活海图版本、SQLite WAL 模式与裁决计数 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `GET` | `/api/v1/charts` | 查询所有海图版本与当前激活版本 |
| `POST` | `/api/v1/charts` | 发布新海图版本并隔离所有绑定旧版本的在途会话；可携带 `horizontal_uncertainty_m` 声明测绘精度，区域可声明 `clearance_m` 米制净距 |
| `POST` | `/api/v1/charts/rollback` | 回滚激活海图至指定历史版本并隔离在途旧会话 |
| `GET` | `/api/v1/sessions` | 查询全部水声会话状态与有界缓冲指标 |
| `POST` | `/api/v1/sessions` | 创建潜器水声流会话并锁定激活海图版本 |
| `POST` | `/api/v1/sessions/{session_id}/chunks` | 投递 `chunk_text` 或 `chunk_b64` 分块并返回增量事件 |
| `POST` | `/api/v1/sessions/{session_id}/finish` | 刷新 EOF 缓冲、隔离未闭合残帧并关闭会话 |
| `POST` | `/api/v1/sessions/{session_id}/rebind` | 将失效会话重绑定至当前激活海图 |
| `GET` | `/api/v1/sessions/{session_id}/receipts` | 查询逐航段判定与原子入库结果配对的确定性改派回执 |
| `GET` | `/api/v1/vehicles/{auv_id}/waypoints` | 查询潜器当前深度水位与已提交可执行航路点 |
| `GET` | `/api/v1/quarantine` | 查询隔离事件列表与按错误码汇总统计 |

状态码约定：`200/201` 成功，`400` 请求格式非法，`404` 会话或海图不存在，`409` 会话已关闭或海图版本已失效，`429` 触发有界缓冲背压上限。
