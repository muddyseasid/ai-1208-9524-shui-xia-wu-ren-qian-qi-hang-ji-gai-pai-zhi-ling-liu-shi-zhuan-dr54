> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 水下无人潜器航迹改派指令流式状态机与禁潜区阻断 (`auv_mission_fsm`)

面向深海科考水下无人潜器（AUV）水声链路的增量指令帧解析、海底光缆禁潜区多边形阻断、耐压极限校验与海图版本一致性提交服务。全工程基于 Python 3.11 标准库运行，零第三方依赖，支持单字节或任意分块切分下的逐事件严格等价输出与 SQLite WAL 持久化。

## 核心能力

- **水声分帧协议增量解析**：解析 `$AUV[seq=...] <SONAR ...> <WP lat=... lon=... depth=...> {meta} $END` 协议流，支持 UTF-8 BOM 剥离、跨块中文海沟地名、度分秒符号（`°′″`）、Emoji 与坏字节/GB18030 恢复，同时保留每个字段回溯原始字节流与解码文本的精确偏移区间。
- **四态潜航阶段约束**：强制校验 `SURFACE`、`DIVE`、`CRUISE`、`HOVER_SAMPLE`、`ASCENT` 之间的合法阶段切换，阻断悬停采样直切下潜、上浮直切下潜等越级动作，并限制元数据嵌套深度与单帧航点数。
- **早吐与缓冲双路裁决**：只读 `<SONAR ...>` 遥测摘要在标签闭合时即时早吐；高风险 `<WP ...>` 改派指令缓冲至 `$END` 闭合后，依次经海图版本一致性、禁潜区多边形点面与航段穿行检测、潜器耐压深度上限与乐观锁校验，通过后原子落盘并支持幂等键去重。
- **三维保护体与高纬米制净距**：禁潜区按多边形足迹 × 深度带建模为三维保护体，航段以参数化插值深度判定——浅航越过深埋光缆后再下潜不误拦，斜穿或带内擦碰保护带拒收；净距在纬度感知（`cos(lat)` 修正）的等距圆柱米制投影中计算，高纬净距精确，`(0,0)` 零经纬度起始锚点同样生效。
- **海图精度系统裁定**：海图版本携带 `horizontal_uncertainty_m` 测绘不确定度；低精度海图下自动为每个保护带叠加米制缓冲，贴近保护带保守拒收、离带足够远照常通行，由系统而非人工在“误拦科考”与“碰缆风险”间裁定。
- **确定性改派回执**：每帧产出无时间戳的 `frame_receipt`，逐航段给出几何证据（航段长度、最近净距、叠加的海图不确定度、违规码）并与 SQLite WAL 原子入库结果（提交/幂等重放/隔离、锁版本）配对；逐字节、随机分块与整包输入回执逐条一致，并经 `GET /api/v1/sessions/{id}/receipts` 可核对。
- **版本切版隔离与异常重同步**：海图升版或回滚时自动作废并隔离旧版会话未闭合残帧；截断尾帧、畸形语法与越界航点写入隔离台账，不影响后续 `$AUV[` 帧恢复解析。

## 快速运行

### 1. 运行测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令

```bash
# 端到端业务流、海图升版隔离与三态切分等价演示
PYTHONPATH=src python3 -m auv_mission_fsm.cli demo

# 吞吐、P95 时延与峰值内存基准测试
PYTHONPATH=src python3 -m auv_mission_fsm.cli bench --items 600

# 随机切分、畸形字节流与截断回放核验
PYTHONPATH=src python3 -m auv_mission_fsm.cli fuzz --seed 42 --iterations 40

# 启动标准库 HTTP API（默认监听 0.0.0.0:8000）
PYTHONPATH=src python3 -m auv_mission_fsm.cli serve --host 0.0.0.0 --port 8000
```

所有 CLI 命令默认将 SQLite WAL 数据文件写入 `DATA_DIR`（未设置时写入系统临时目录），不会向源码目录写入运行期文件。

### 3. 容器部署

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18353/healthz
curl -s http://127.0.0.1:18353/routes
```

## 目录结构

- `src/auv_mission_fsm/acoustic_link_intake/`：水声信道会话隔离、有界环形缓冲与海图版本绑定
- `src/auv_mission_fsm/utf8_seafloor_stitch/`：跨块 UTF-8 状态机拼接、BOM 剥离、字符-字节偏移映射与残字节恢复
- `src/auv_mission_fsm/waypoint_token_lexer/`：单字符步进增量词法扫描器与嵌套深度守卫
- `src/auv_mission_fsm/dive_mission_fsm/`：下潜/巡航/悬停采样/上浮四态协议状态机
- `src/auv_mission_fsm/no_dive_zone_guard/`：三维保护体射线检测、纬度感知米制净距、航段穿行判定与耐压极限校验
- `src/auv_mission_fsm/helm_commit_policy/`：声呐摘要早吐与航点原子提交裁决，`receipts.py` 产出逐航段可核对的确定性改派回执
- `src/auv_mission_fsm/garbled_sonar_jail/`：畸形/截断/越界帧隔离台账与 `$AUV[` 同步扫描器
- `src/auv_mission_fsm/auv_chart_wal/`：SQLite WAL 海图版本库、潜器水位乐观锁与航点幂等账本
- `docs/DESIGN.md`：架构分层、模块依赖 DAG 与状态传播设计
- `docs/SPEC.md`：水声帧协议语法、状态转移表、错误码与 HTTP 接口契约
