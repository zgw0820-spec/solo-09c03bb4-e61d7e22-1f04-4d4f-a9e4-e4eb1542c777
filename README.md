# NFSv3 单文件写回演练（UNSTABLE WRITE + 按范围 COMMIT）

渲染节点向 NFSv3 共享写帧、合成前按字节范围刷盘的最小可运行模型。
用 FastAPI 同时实现**编排服务（渲染节点侧）**与**存储替身（NFSv3 服务端侧）**，
完整演练「UNSTABLE 写入 → 写验证器比对 → 验证器不符补写 → 补写期间再次重启返回待确认范围」。

## 语义与实现对照

| NFSv3 行为 | 本项目实现 |
| --- | --- |
| `WRITE` 带 `UNSTABLE`，数据先到易失存储，响应回写验证器 | 存储替身把数据放入进程内 overlay，响应回当前 `verifier`；编排侧把 `(偏移, 长度, 验证器, 载荷)` 记进 `FileLedger` |
| `COMMIT` 按字节范围刷盘 | `POST /files/{f}/commit` 按验证器分组、对所选范围发 COMMIT；存储端只把**同验证器**的 overlay 段 `fsync` 到磁盘文件 |
| 只有 WRITE 与 COMMIT 返回**同一写验证器**才确认字节落盘 | 编排侧逐组比对 `verifier_sent == verifier_returned`，匹配才 `mark_confirmed`；不匹配的段保持 pending |
| 验证器不符（服务重启）→ 补写待确认字节 | COMMIT 第 1 轮不匹配时，用 `rewrite_plan` 只重发**仍待确认**的字节，再走一轮 COMMIT |
| 重叠处取最后受理内容，保住后来已落盘的字节 | 台账/overlay 均在写入时把旧段被覆盖部分切开（last-write-wins）；补写计划先扣除 `confirmed` 区间，已落盘字节不会被旧内容重发覆盖 |
| 服务重启换验证器、丢未刷盘内容 | `POST /admin/restart`：重新生成 verifier、清空 overlay，磁盘文件保留 |
| 补写期间再次重启 → 返回仍待确认范围供重试 | 存储端演练钩子在补写 WRITE 受理后重启；编排侧返回 **HTTP 409** 与 `unconfirmed_ranges`，调用方可调 `/retry` 后重新 COMMIT |

## 目录结构

```
app/
  ranges.py          # 半开区间 [start,end) 的合并/相减/相交
  ledger.py          # 单文件写验证台账：pending 段 + confirmed 段、补写计划
  storage_server.py  # NFSv3 存储替身（overlay + 稳定文件 + 重启语义 + 演练钩子）
  storage_client.py  # 存储端 httpx 客户端
  coordinator.py     # 编排 API：write / commit / retry / readback / state / admin
tests/               # 区间&台账单元测试 + 真实 uvicorn 进程的端到端集成测试
examples/
  demo.py            # 标准库即可运行的完整剧情脚本（含可读回读）
  curl-demo.sh       # 等价 curl 样例
docker-compose.yml   # api(8080) + storage(8081)，稳定数据走命名卷
```

## 快速开始

### Docker Compose

```bash
docker compose up --build
# 另开终端
bash examples/curl-demo.sh
# 或
python3 examples/demo.py http://127.0.0.1:8080
```

### 本地进程（无 Docker 时）

```bash
pip install -r requirements.txt
STORAGE_DIR=./.data/stable uvicorn app.storage_server:app --port 8081
STORAGE_URL=http://127.0.0.1:8081 uvicorn app.coordinator:app --port 8080
python3 examples/demo.py
```

## API 一览（编排服务 :8080）

| 方法/路径 | 说明 |
| --- | --- |
| `POST /files/{f}/write` | body `{start, data_b64}`：UNSTABLE 写入，返回 WRITE 验证器与待确认范围 |
| `POST /files/{f}/commit` | body `{start, end}`：按范围刷盘；自动补写一轮；仍有待确认返回 409 + `unconfirmed_ranges` |
| `POST /files/{f}/retry` | body `{start, end}`：显式补写所选范围内待确认字节 |
| `GET  /files/{f}/readback?start&length` | 回读**已落盘**字节，含 `data_b64` 与可读 `data_text` |
| `GET  /files/{f}/state` | 台账快照：confirmed / pending（含各段验证器）/ unconfirmed |
| `GET  /health` | 编排 + 存储健康与当前验证器 |
| `POST /admin/reset` | 清空编排台账 |
| `POST /admin/storage/restart` | 触发存储替身重启（换验证器、丢未刷盘） |
| `POST /admin/storage/arm-restart-after-writes` | body `{count}`：演练钩子，后续 N 次 WRITE 受理后自动重启 |

存储替身（:8081）另提供 `GET /files/{f}?view=stable|unstable|merged`、
`GET /files/{f}/ranges` 便于直接观察易失/稳定两层数据。

### 409 响应样例（补写期间再次重启）

```json
{
  "detail": {
    "code": "storage_restarted_during_rewrite",
    "filename": "frame.restart-midrewrite",
    "verifier_after_restart": "bb6494e5ab1947f8",
    "selection": {"start": 0, "end": 10},
    "unconfirmed_ranges": [{"start": 0, "end": 10}],
    "retry_hint": "POST /files/frame.restart-midrewrite/retry then re-commit"
  }
}
```

## 自测

```bash
python3 -m pytest tests/ -v
```

集成测试会在临时目录真实拉起两个 uvicorn 子进程，覆盖：

1. 正常路径：WRITE/COMMIT 验证器一致 → 确认并可读回；
2. 提交前重启：overlay 丢失、验证器不符 → 自动补写后确认；
3. 部分确认后重启：已确认字节不补写、不丢失；
4. 重叠写入：后来受理且已落盘的 `XYZ` 在补写后仍保留（`01234XYZ89`）；
5. 补写期间再次重启：返回 409 与待确认范围，按范围 `/retry` + 重新 COMMIT 成功；
6. 未确认时 stable 视图读不到数据。

## 实测结果

本环境（Python 3.11.2，无 Docker 守护进程）实测：

- `pytest tests/ -v`：**15/15 通过**（9 个集成/单元用例 + 区间用例）；
- `examples/demo.py`：完整剧情通过，回读断言 `01234XYZ89` 与 `abcdefghij` 均成立；
- 直接对存储替身验证：重启后 `unstable_ranges` 清空、verifier 变化，COMMIT 刷盘文件在重启后仍可 stable 读回。

## 待完成项 / 已知边界

- **Docker Compose 配置已交付但本环境无 Docker 守护进程，未实机 `docker compose up` 验证**；已用等价的本地双 uvicorn 进程完成相同集成测试。
- 验证器为每服务端一个（NFSv3 语义），未模拟多客户端多状态者（stateid）/ 锁（NLM）。
- 台账只在编排进程内存中，编排服务自身重启会丢失待确认记录（真实场景应由渲染节点持有重放日志）；存储侧稳定数据在命名卷中持久化。
- 补写自动重试固定一轮（`MAX_COMMIT_ROUNDS=2`）；持续重启场景下依赖调用方凭 409 的 `unconfirmed_ranges` 外部重试。
- 未实现 TCP/真实 NFS 协议栈与认证，仅模拟 WRITE/COMMIT 的验证器与稳定性语义。
