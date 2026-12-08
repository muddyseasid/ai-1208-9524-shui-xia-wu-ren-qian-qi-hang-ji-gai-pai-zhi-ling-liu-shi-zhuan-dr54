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

## 3. HTTP API 契约

基础服务由标准库 `ThreadingHTTPServer` 提供，默认容器内端口 `8000`（宿主机映射 `18353`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、激活海图版本、SQLite WAL 模式与裁决计数 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `GET` | `/api/v1/charts` | 查询所有海图版本与当前激活版本 |
| `POST` | `/api/v1/charts` | 发布新海图版本并隔离所有绑定旧版本的在途会话 |
| `POST` | `/api/v1/charts/rollback` | 回滚激活海图至指定历史版本并隔离在途旧会话 |
| `GET` | `/api/v1/sessions` | 查询全部水声会话状态与有界缓冲指标 |
| `POST` | `/api/v1/sessions` | 创建潜器水声流会话并锁定激活海图版本 |
| `POST` | `/api/v1/sessions/{session_id}/chunks` | 投递 `chunk_text` 或 `chunk_b64` 分块并返回增量事件 |
| `POST` | `/api/v1/sessions/{session_id}/finish` | 刷新 EOF 缓冲、隔离未闭合残帧并关闭会话 |
| `POST` | `/api/v1/sessions/{session_id}/rebind` | 将失效会话重绑定至当前激活海图 |
| `GET` | `/api/v1/vehicles/{auv_id}/waypoints` | 查询潜器当前深度水位与已提交可执行航路点 |
| `GET` | `/api/v1/quarantine` | 查询隔离事件列表与按错误码汇总统计 |

状态码约定：`200/201` 成功，`400` 请求格式非法，`404` 会话或海图不存在，`409` 会话已关闭或海图版本已失效，`429` 触发有界缓冲背压上限。
