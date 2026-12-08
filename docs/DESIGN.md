# 系统架构设计 (`auv_mission_fsm`)

## 1. 设计目标与工程约束

深海科考 AUV 通过低带宽、高误码的水声信道接收母船下发的航迹改派帧。链路分包极不稳定，单个 UTF-8 多字节地名、度分秒坐标、千分位深度值、转义引号或 `$AUV[` / `$END` 帧定界符均可能在任意字节边界被劈断。同时，母船在任务中途可能发布新版海底光缆禁潜区海图或回滚海图版本。

系统围绕以下工程目标展开：

1. **任意切分严格等价**：相同字节流无论按 1 字节逐字节输入、按 1..17 字节随机块输入，还是整包一次性输入，解码字符流、偏移量、早吐遥测、提交航点与隔离事件必须逐条一致。
2. **有界内存与线性吞吐**：流接入缓冲采用 `bytearray` + 读游标延迟压缩，词法器与状态机按单字符/单记号步进，杜绝重复拷贝导致的二次时间退化与无界内存增长。
3. **读写分级与安全隔离**：只读 `<SONAR ...>` 遥测标签在闭合瞬间即时发出；涉及操舵与下潜深度的 `<WP ...>` 标签及 `{meta}` 完整缓冲至 `$END`，经几何禁潜区、耐压极限、海图版本及乐观锁联合校验后方可原子提交。
4. **海图切版零脏写**：海图升版或回滚时，立即隔离并清空绑定旧版本的在途会话残帧，防止旧版多边形或旧深度上限的半帧污染新版航迹。

## 2. 模块边界与无环依赖拓扑（DAG）

八个业务子包按单向分层组织，禁止循环导入与跨模块访问内部私有文件（模块间仅通过子包门面、`contracts.py`、`service.py` 衔接）：

```text
auv_chart_wal                (基础持久层：SQLite WAL、海图版本、水位乐观锁、幂等与隔离台账)
utf8_seafloor_stitch         (基础解码层：逐字节 UTF-8/BOM/GB18030 状态机与精确字符-字节跨度)
   │
   ├── acoustic_link_intake  -> 依赖 auv_chart_wal
   ├── waypoint_token_lexer  -> 依赖 utf8_seafloor_stitch
   │      └── dive_mission_fsm -> 依赖 waypoint_token_lexer
   │             ├── no_dive_zone_guard -> 依赖 dive_mission_fsm, auv_chart_wal
   │             ├── garbled_sonar_jail -> 依赖 dive_mission_fsm, auv_chart_wal
   │             └── helm_commit_policy -> 依赖 dive_mission_fsm, no_dive_zone_guard,
   │                                            garbled_sonar_jail, auv_chart_wal
   └── coordinator / cli / http_api (顶层编排与对外协议入口)
```

## 3. 跨模块状态与海图版本传播机制

1. **版本锚定**：`auv_chart_wal` 维护当前唯一激活的 `SeaChartRevision`（含禁潜区多边形列表、最大允许深度与规范化 SHA-256 校验摘要）。`acoustic_link_intake` 在创建会话时读取激活海图并固化 `bound_chart_version`。
2. **全链路协同校验**：
   - `utf8_seafloor_stitch` 将分块字节流解码为 `CharByteSpan` 序列，每个字符附带全局 `[char_index, byte_start, byte_end)`。
   - `waypoint_token_lexer` 按单字符推进，不向前偷看后续分块，输出带精确字符与字节起止偏移的 `WaypointLexToken`。
   - `dive_mission_fsm` 维护两层状态：已提交的潜器阶段 `committed_phase` 与当前帧内推演阶段 `speculative_phase`。帧未最终提交前绝不改写 `committed_phase`。
   - `no_dive_zone_guard` 依据激活海图与潜器上次提交水位，同时检验目标航点落入禁潜区/安全缓冲带、跨段航线穿越光缆走廊、以及耐压极限深度。几何判定在纬度感知的等距圆柱米制投影中运行：航段作为三维线段，仅在足迹穿越点的插值深度落入区域深度带时才判穿越，浅航越过深埋光缆不误拦、斜穿/擦碰保护带拒收；海图 `horizontal_uncertainty_m` 达到低精度阈值时由系统自动叠加净距缓冲。
   - `helm_commit_policy` 调用 `auv_chart_wal.commit_waypoint_batch` 在单个 `BEGIN IMMEDIATE` SQLite 事务内校验激活海图版本、幂等键去重与 `WHERE auv_id = ? AND lock_version = ?` 乐观锁更新；`helm_commit_policy.receipts` 把逐航段几何裁决与原子入库结果配对成无时间戳的确定性 `FrameReassignmentReceipt`，供水声链路回执核对与切分等价校验。
3. **海图升版与回滚隔离**：
   - 调用 `publish_chart_and_isolate` 或 `rollback_chart_and_isolate` 后，WAL 事务切换激活版本。
   - `acoustic_link_intake` 扫描并标记旧版本会话为 `CHART_STALE` 且丢弃其未读缓冲字节。
   - `dive_mission_fsm.invalidate_in_flight` 销毁在途未闭合帧，`garbled_sonar_jail` 持久化 `STALE_CHART_VERSION` 隔离记录。
   - 后续若向旧会话继续投递字节流，立即触发 `ChartBindingStaleError`（HTTP 409），直至显式调用 `rebind_session` 重新绑定新版海图。

## 4. 异常恢复与性能保障

- **重同步机制**：当某帧发生词法错误、嵌套超限、非法阶段跃迁或缺少 `$END` 时，状态机进入 `RESYNC_WAIT` 并安全跳过受损片段，遇到下一个 `$AUV[` 立即恢复；`AcousticResyncScanner` 同步提供独立的逐字节 DFA 定位任意切分流中的 `$AUV[` 偏移。
- **缓冲与时延控制**：`BoundedAcousticBuffer` 仅在已消费游标达到压缩阈值且过半时执行一次切片前移，均摊复杂度为 $O(1)$；单会话最大缓冲字节、单块最大字节与并发会话数均通过 `config/defaults.json` 有界限制。
