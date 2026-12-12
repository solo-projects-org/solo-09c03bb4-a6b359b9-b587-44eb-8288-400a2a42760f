# 广播剧流式领稿 API（radio-play-claim）

广播剧导演仍在试音，语音合成端希望**先领取音色已经确定的台词**。
本服务接收模型分块输出的 UTF-8 XML 剧本，维护「角色 ↔ 音色」的一一配法，
在导演随时指定/撤销的过程中，只把**已闭合且该角色音色在所有可行配法中都唯一**
的台词按原序号顺序发给合成端；并发操作等价于串行，每句只发一次。

纯 Python 标准库实现（`http.server` + `xml.parsers.expat` + `sqlite3`），
无第三方依赖，可用 Docker Compose 一键启动。

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| 分块接收 UTF-8 XML，`<play>` 下 `<line role="甲">台词</line>` | `radio_play/parser.py` 基于 expat 的增量解析，字节块任意切分（含多字节 UTF-8、标签名、属性、实体跨块） |
| 开场给出各角色可选音色，每人一种、不能共用 | `GET /api/state`（别名 `/api/opening`、`/api/voices`）返回 `voices` 目录与 `role_voices`；配法是角色到音色的**覆盖全部角色的单射匹配** |
| 导演随时指定/撤销；无解拒绝并保持原状 | `POST /api/assign`、`POST /api/revoke`；每次指定后用二分图匹配校验全局可行性，失败返回 `409 NO_FEASIBLE_ASSIGNMENT` 并回滚 |
| 合成端随时领稿 | `GET/POST /api/claim`，非阻塞返回一句；支持 `?wait=` 长轮询 |
| 只领已闭合且音色在所有可行配法中相同的台词 | 每条角色的候选音色通过「逐边强制 + 可行性匹配」求其在全部可行配法中的可能集合；恰有一个才视为已定 |
| 每次取最靠前的可领句，返回原序号、角色、音色、解码台词 | 台词按文档顺序编号 `seq`；领取时 `ORDER BY seq` 取最早满足条件者；expat 已解码 XML 实体与 UTF-8 |
| 领过台词的角色不能再换音色 | 领取瞬间把该角色当前确定音色固化为不可变 `lock`；此后 assign/revoke 一律 `409 ROLE_LOCKED` |
| 并发改配与领取等效串行、每句只发一次 | 每个会话一把条件锁，所有状态迁移在锁内完成；领取用 `UPDATE ... WHERE delivered=0` 条件更新 + rowcount 校验 |
| 逐字节/拆开标签实体与整块一致 | 增量解析等价性由 28 个单测 + 57 项黑盒自检覆盖（逐字节、每一切点、随机切分对比 `ElementTree` 整块结果） |
| XML 出错或收尾截断即报错停收；已闭合台词仍可领取 | 解析错误置会话 `error` 状态，后续喂入返回 409；已闭合行落库，claim 不受影响 |
| `<line>` 内可插多个 `<mark name="关门"/>`，claim 的 text 仍是解码后台词 | `parser.py` 把空 `<mark>` 读成 `(name, 字符偏移)`，不进入文本；`/api/claim` 的 `text` 完全不变 |
| 合成端按已领 seq 分块回传 Polly word 标记（UTF-8 JSON Lines），收尾报句长 | `POST /api/timing`：`timing.JsonLinesDecoder` 增量解析，`duration` 记录报毫秒句长 |
| 词按原文排列，`[start,end)` 须与 value 的 UTF-8 字节相符 | 每个词区间按台词字节解码校验 `value`，并校验非降序/不重叠 |
| 首录每收齐一行即可按 seq 查音效名与句内时间 | 收到某句 `duration` 立即写入 `timing_current`，`GET /api/timing/lines/<seq>` 可查 |
| 标在词内取该词 time，否则取下一词，无则取句长 | `store.align_marks`：字符偏移→字节，命中 `[start,end)` 取本词，否则取后继词，末词之后取句长 |
| 按 seq 无缝拼接，本句及此前各句都收尾后才给全剧时间 | 全剧时间按句长前缀求和；前缀不完整（有更早句未收尾）时返回 null |
| 重录期间仍查旧版，收尾成功才整句替换，同步调整后句时间 | 重录写 `timing_pending`，成功 `finish` 后一次性并入；后句全剧时间读取时重算 |
| 逐字节或任意切分与整块结果一致 | JSON Lines 按 `\n` 切分（不可能切断多字节字符），尾行跨请求续接；多组切分对比整块 |
| 输入有误或断尾报错，剧本保留已闭合句，回传只撤销本次结果 | 校验失败的流落 `timing_undo`/`timing_pending` 撤销记录；已闭合台词与既有对时不变 |
| 固定块长和单句大小，内存不随句数增长 | 词标记即时落库，运行时仅保留当前句的词与解码尾行；对时/撤销均为定长 SQLite 行 |
| Docker Compose 启动 | 根目录 `Dockerfile` + `docker-compose.yml`，健康检查内置 |

---

## 2. 快速开始

### 方式 A：Docker Compose（推荐）

```bash
docker compose up --build -d
docker compose ps            # 健康状态
curl http://127.0.0.1:8080/healthz
```

服务监听容器内 `8080`，宿主机映射 `${PORT:-8080}`（可 `PORT=9000 docker compose up`）。
SQLite 队列位于命名卷 `radio-data:/app/data`。

### 方式 B：本地直接运行（Python 3.11+，仅标准库）

```bash
python3 run.py                         # 监听 0.0.0.0:8080
# 或
python3 -m radio_play.server --port 8080 --spool-dir ./data
```

### 自定义角色与音色

编辑 `config.json`（Compose 已把它复制进镜像并通过 `RADIO_CONFIG` 指向），
或挂载自己的配置并设置 `RADIO_CONFIG=/path/config.json`；
也可用环境变量 `RADIO_VOICES=v1,v2,v3`、`RADIO_ROLES=甲,乙` 快速覆盖。

```json
{
  "voices": [
    { "id": "v1", "label": "音色 A（清亮女声）" },
    { "id": "v2", "label": "音色 B（沉稳男声）" }
  ],
  "roles": [
    { "role": "甲", "voices": ["v1", "v2"] },
    { "role": "乙", "voices": ["v1", "v2"] }
  ]
}
```

- `voices[].id` 是 API 中使用的稳定标识；`label` 仅用于展示。
- 角色可省略 `voices`，表示可选全部音色。
- 配置在启动/建会话时即校验「存在一一配法」，否则启动失败或建会话返回 `400 INVALID_CONFIG`。
- 剧本中出现配置外的新角色时，会自动注册并允许使用全部音色（角色表是固定演员表的补充）。

---

## 3. API 契约

所有响应均为 `application/json; charset=utf-8`。错误体形如
`{"error": {"code": "...", "message": "...", ...}}`。

不带会话前缀的路由操作**默认会话 `default`**；同样的动作都可加前缀
`/api/sessions/<sid>` 操作隔离会话（`POST /api/sessions` 可建会话，body 为可选配置）。

### 3.1 开场状态

```
GET /api/state            # 别名：/api/opening  /api/voices  /api/roles
```

返回（节选）：

```json
{
  "session_id": "default",
  "status": "receiving",          // receiving | finished | error
  "error": null,
  "feasible": true,
  "voices": [{"id": "v1", "label": "音色 A（清亮女声）"}, "..."],
  "role_voices": {"甲": ["v1", "v2", "v3", "v4"], "乙": ["..."], "丙": ["..."]},
  "roles": [
    {
      "role": "甲",
      "candidate_voices": ["v1", "v2", "v3", "v4"],
      "pin": null,                // 导演当前指定
      "locked_voice": null,       // 领稿后固化的音色（不可改）
      "determined_voice": null,   // 所有可行配法中唯一的音色；null=仍未定
      "settled": false,
      "line_count": 12,
      "delivered_count": 3,
      "pending_count": 9
    }
  ],
  "stats": {"received_bytes": 1234, "closed_lines": 40,
            "delivered_lines": 7, "pending_lines": 33, "claimable_pending": 0}
}
```

`GET /` 返回端点目录 + 默认会话快照，便于自动发现。

### 3.2 流式送入剧本

两种等价方式：

**分块追加（推荐，模型侧每产出一块就 POST 一次）：**

```
POST /api/feed
Content-Type: application/octet-stream
Body: <本块的原始 UTF-8 字节>      # 一块可以是 1 个字节，也可以切断标签/实体
```

每块在服务端立即增量解析；响应为最新会话快照。块边界无任何要求。

**单请求流式上传（服务端边读边解析，读完自动收尾）：**

```
POST /api/script
Content-Type: application/xml
Body: 整段 XML（支持 Content-Length 或 Transfer-Encoding: chunked）
```

**显式收尾：**

```
POST /api/finish
```

收尾时 expat flush 并校验：缺少 `</play>`、`<line>` 未闭合、标签不匹配等
截断/XML 错误返回 `400`（`code=XML_TRUNCATED` 或 `XML_PARSE_ERROR`），
会话进入 `error` 并停止收数（之后 feed/finish 返回 `409`）；
**此前已闭合的台词保留，仍可正常领取**。

### 3.3 导演指定 / 撤销

```
POST /api/assign
{"role": "甲", "voice": "v1"}
```

- 成功 `200`：`{"ok": true, "role": "甲", "voice": "v1", "changed": true, "locked": false, "session": {...}}`
- 未知角色会自动登记；未知音色 `404 UNKNOWN_VOICE`；角色候选不含该音色 `422 VOICE_NOT_ALLOWED`
- 指定后不存在可行配法（例如把两个角色指到同一音色、或使剩余角色无法匹配）：
  `409 NO_FEASIBLE_ASSIGNMENT`，**本次指定回滚，状态不变**
- 角色已有台词被领过：`409 ROLE_LOCKED`（指定别的音色或撤销均被拒；重复指定同一锁定音色幂等成功）

```
POST /api/revoke
{"role": "甲"}
```

撤销导演指定；已领稿角色返回 `409 ROLE_LOCKED`；角色无指定时幂等返回 `changed:false`。

REST 别名：`PUT /api/roles/<role>/voice`（body `{"voice":"v1"}`）、
`DELETE /api/roles/<role>/voice`；会话级路径为
`/api/sessions/<sid>/roles/<role>/voice`。

### 3.4 合成端领稿

```
GET  /api/claim?wait=0          # wait>0 时长轮询，最多 30 秒，有可领句立即返回
POST /api/claim                 # body 可选 {"wait": 0}
```

有可领句时（每次最多一句，取序号最小者）：

```json
{
  "ok": true,
  "line": {
    "seq": 1, "original_seq": 1, "index": 1,
    "role": "甲",
    "voice": "v1", "voice_id": "v1", "voice_label": "音色 A（清亮女声）",
    "text": "甲：今天试音的人真多，& 热闹。"
  }
}
```

`text` 是**解码后的台词**（`&amp;`→`&`、`&#20013;`→`中` 等）。

暂无可领句时 HTTP `200`：

```json
{"ok": true, "line": null, "reason": "NO_SETTLED_ROLE_LINE", "session": {...}}
```

`reason` 取值：`NO_CLOSED_LINE`（还没有闭合句）、
`NO_SETTLED_ROLE_LINE`（有闭合句但相关角色音色尚未在所有配法中确定）、
`ALL_LINES_DELIVERED`（全部领完）、`NO_FEASIBLE_ASSIGNMENT`（当前配法无解）。

领稿的原子性：在会话锁内计算确定性 → 选最早可领行 →
`UPDATE lines SET delivered=1 ... WHERE seq=? AND delivered=0`，
rowcount 必须为 1；随后把该角色音色固化为锁。并发领取不会重复发送。

### 3.5 音效对时（Sound-effect timing）

拟音师要在台词某处插入关门声等音效。剧本里用空的 `<mark/>` 标出位置：

```xml
<play>
  <line role="甲">他推开门，<mark name="关门"/>屋里一片安静。</line>
</play>
```

- `<line>` 内可插入**任意多个** `<mark name="音效名"/>`；`name` 非空，`<mark>`
  不能含文本或嵌套元素。
- 标记**不产生任何字符**：`/api/claim` 的 `text` 仍是解码后的纯台词
  （`他推开门，屋里一片安静。`），标记只在内部连同其字符偏移一起落库。

合成端按已领的 `seq` 分块回传 Amazon Polly 的 word 标记（UTF-8 JSON Lines），
每句最后一条记录报句长（毫秒）：

```jsonl
{"type": "word", "time": 120, "start": 0, "end": 6, "value": "他推"}
{"type": "word", "time": 340, "start": 6, "end": 9, "value": "开门"}
{"type": "duration", "duration": 1530}
```

- 词按原文顺序回传；`[start,end)` 是**原文 `text` 的 UTF-8 字节区间**，
  必须与 `value` 完全相符（`value` 即该区间的字节解码结果）。
- `duration`（别名 `duration_ms`）以毫秒报句长，结束当前句。可选 `seq`
  字段若出现，必须等于当前正在接收的句号。
- 也接受省略 `type` 的记录（有 `value` 即 word，有 `duration` 即 duration）。

**回传方式（两种，任意字节切分结果一致）：**

```
# 一次性：整个 body 就是这条接收流，读完即收尾提交
POST /api/timing?first_seq=1
Content-Type: application/x-ndjson
<JSON Lines 全文>

# 可续传：同一 stream_id 的 body 追加到同一条流；最后一段带 final=1
POST /api/timing?stream_id=job1&first_seq=1            -> 202 {"receiving": true, ...}
POST /api/timing?stream_id=job1&first_seq=1&final=1     -> 200 收尾摘要
```

可续传模式允许把同一段字节拆成任意多块、甚至逐字节发送，结果与整块完全一致
（未完成的尾行会跨请求续接）。`POST /api/timing/abort?stream_id=job1`
可显式放弃一条进行中的流。

**一致性与替换语义：**

- **首录**：每收齐一行（其 `duration` 到达）即可按 `seq` 查询对齐结果。
- **重录**：流进行期间，查询仍返回旧版；整条流**收尾成功**后，本流覆盖的各句
  才整句替换，且后句全剧时间随之同步调整（全剧时间在读取时按句长前缀重算）。
- **错误/断尾**：非法 JSON、字节区间与 `value` 不符、越界或未对齐 UTF-8
  字符边界、词序错乱、句长缺失（断尾）等一律报错；本次回传写入的结果全部
  撤销，**此前已成功的结果不受影响**。

**按 `seq` 查对时：**

```
GET /api/timing/lines/<seq>
```

```json
{
  "ok": true,
  "timing": {
    "seq": 1,
    "aligned": true,
    "duration_ms": 1530,
    "marks": [{"name": "关门", "offset": 4, "time": 340}],
    "timing_start": 0, "timing_end": 1530,
    "play_start": 0, "play_end": 1530
  }
}
```

- `marks[].time` 是**句内时间（毫秒）**：标记落在某个词内取该词的 `time`；
  否则取**下一个**词的 `time`；若其后已无词，取本句**句长**。
  `offset` 是标记在解码台词中的字符下标。
- `play_start` / `play_end` 是**全剧时间**：仅当本句及此前各句都已收尾时给出，
  否则为 `null`（`timing_start`/`timing_end` 同理）。
- 尚未对时的句返回 `aligned: false`、`marks: []`。

```
GET /api/timing        # 摘要：已对齐句数 timing_lines、全剧时长 play_duration_ms、play_complete
```

错误码（HTTP 400，除注明外）：`TIMING_BAD_JSON`、`TIMING_BAD_UTF8`、
`TIMING_BAD_RECORD`、`TIMING_BAD_RANGE`（区间越界/未对齐字符边界）、
`TIMING_RANGE_MISMATCH`（区间与 `value` 不符）、`TIMING_OUT_OF_ORDER`、
`TIMING_BAD_SEQ`、`TIMING_UNKNOWN_SEQ`、`TIMING_TRUNCATED`（断尾）、
`TIMING_EMPTY`、`TIMING_BAD_FORMAT`、`TIMING_INVALID`；
`TIMING_NO_LINES`(409)、`TIMING_BUSY`(409 已有另一路流进行中)。
错误响应里 `rolled_back` 表示本次是否改动过旧结果（正常为 `false`）。

### 3.6 观察与维护

```
GET  /api/lines?status=all|pending|delivered&after_seq=0&limit=100
GET  /api/lines/<seq>
POST /api/reset                 # 清空默认会话的台词/指定/锁/错误，恢复 receiving
GET  /api/sessions              # 列出隔离会话
POST /api/sessions              # 建隔离会话，body 可选 {"voices": [...], "roles": [...]}
GET  /api/sessions/<sid>/state
GET  /healthz
```

---

## 4. 音色确定性是怎么算的

设角色集合 `R`、音色目录 `V`，每个角色有候选集 `A_r ⊆ V`；
当前硬约束 `F` = 导演 `pin` 与领稿固化 `lock` 的并集（lock 优先）。

1. **可行性**：强制边先占位（校验候选合法、强制音色不重复），
   剩余角色与剩余音色做二分图增广匹配（Kuhn），覆盖全部角色即有解。
2. **某角色的可能音色集**：对 `A_r` 中每个音色 `v`，临时加入 `r→v` 再做可行性判定；
   可行的 `v` 构成该角色在**所有可行配法**中可能使用的音色集合。
3. 集合恰有一个元素 `v` ⇒ 该角色音色已定 ⇒ 其所有未领闭合句进入可领集合；
   否则继续等待导演指定（或等待匹配约束自然收窄，例如 3 角色 3 音色、
   甲=v1、乙=v2 时丙被唯一逼到 v3）。
4. 一旦该角色的某句被领取，把当时的确定音色写入 `lock`，
   等价于新增一条不可撤销硬约束——这正是「领过台词的角色不能再换音色」，
   也保证已录音色不会因后续改配而漂移。

典型节奏（默认配置 甲乙丙 + v1..v4）：初始无人确定；导演 `甲→v1` 后
甲的句子可领（哪怕序号不是 1 的句子夹在中间，仍按「最靠前的可领句」返回）；
若角色数等于音色数且其余角色被 pin 满，未指定角色也会被匹配唯一逼定。

---

## 5. 流式与内存设计

- 解析器是 expat 的增量包装：`Parse(chunk, False)` 可接受任意字节切分，
  多字节 UTF-8、跨块标签名/属性/实体引用均由 expat 内部缓冲正确拼接；
  收尾 `Parse(b"", True)` 暴露截断。解析器不构建文档树，
  单句文本只在 `_ActiveLine.parts` 中累积（上限即「最长句长」）。
- 每条 `</line>` 闭合后立即把 `(seq, role, text)` 写入 SQLite
  （`data/<session>.db`，WAL、2 MiB 缓存），内存中不保留台词列表；
  领取只做单行/索引点查。因此在块长与最长句长固定时，进程内存与积压句数无关。
- HTTP 层以 64 KiB 循环读取请求体，支持 `Content-Length` 与
  `Transfer-Encoding: chunked`；`/api/script` 边收边解析，不缓存整段剧本。
- 压测：`scripts/memory_check.py 100000`（固定 8 KiB 块、约 90 字节/句）：
  2 万句时 VmRSS 25.1 MiB，10 万句时 25.2 MiB，增长 0.1 MiB，结论 PASS。

---

## 6. 并发模型

- 每个 `Session` 持有一个 `threading.Condition`（底层可重入锁）；
  所有 feed/finish/assign/revoke/claim/reset 与快照都在该锁内完成，
  因此「并发改配 + 领取」与任意串行交错等价（linearizable）。
- HTTP 服务为 `ThreadingHTTPServer`（每连接一线程，daemon）。
- 跨进程的额外保护由 SQLite 条件更新承担；当前单服务进程模型下锁已足够。
- 解析回调在持锁状态下触发，不会出现「行已闭合但状态未更新」的窗口。

---

## 7. 测试与自检

```bash
# 单元/集成测试（66 个，含解析等价性、求解器、顺序/锁定/并发、重启恢复、
# 音效对时（标记解析、对齐、切分不变性、重录/回滚）、HTTP）
python3 -m unittest discover -s tests -p "test_*.py" -v

# 先启动服务（8080），再跑黑盒场景自检
python3 run.py &
python3 scripts/selftest.py http://127.0.0.1:8080

# 内存有界性压测（会自行在 18091 端口拉起临时服务）
python3 scripts/memory_check.py 100000
```

`tests/test_core.py` 的解析等价性把同一剧本按整块、逐字节、
固定 1..8 字节块、60 组随机切点喂入，与 `xml.etree.ElementTree` 整块解析结果逐句比对；
`tests/test_http.py` 用真实 HTTP 覆盖逐字节 POST、chunked 上传、
409/400 错误路径、会话隔离与长轮询。`tests/test_timing.py` 覆盖 `<mark>` 解析、
音效对时算法、逐字节/随机切分的回传等价性、重录旧版可见性、失败回滚与 HTTP 路径。

---

## 8. 手工 curl 走查

```bash
BASE=http://127.0.0.1:8080

# 1) 开场：角色与可选音色
curl -s $BASE/api/state | python3 -m json.tool | less

# 2) 分块喂剧本（这里用整块；实际可把文件切成任意小块逐块 POST /api/feed）
curl -s -X POST $BASE/api/feed --data-binary @script.xml -H 'Content-Type: application/xml'
curl -s -X POST $BASE/api/finish

# 3) 未定音色，领不到
curl -s $BASE/api/claim

# 4) 导演指定
curl -s -X POST $BASE/api/assign -H 'Content-Type: application/json' \
  -d '{"role":"甲","voice":"v1"}'

# 5) 领取（每次一句）
curl -s $BASE/api/claim

# 6) 制造无解：把乙也指到 v1 -> 409 且状态不变
curl -s -i -X POST $BASE/api/assign -H 'Content-Type: application/json' \
  -d '{"role":"乙","voice":"v1"}'

# 7) 已领稿的甲不能换音色
curl -s -X POST $BASE/api/assign -H 'Content-Type: application/json' \
  -d '{"role":"甲","voice":"v2"}'
```

## 9. 目录结构

```
.
├── Dockerfile              # python:3.11-slim，无 pip 依赖，内置 healthcheck
├── docker-compose.yml      # 8080 端口 + radio-data 卷 + 健康检查
├── config.json             # 默认演员表/音色（可挂载覆盖）
├── run.py                  # 本地启动入口
├── radio_play/
│   ├── config.py           # 配置加载/归一化/开场可行性校验
│   ├── assignment.py       # 二分图匹配 + 全可行配法确定性判定
│   ├── parser.py            # 增量 UTF-8/XML 解析与剧本语法校验（含 <mark> 音效标记）
│   ├── store.py            # SQLite 磁盘队列（有界内存）+ 音效对时/标记存储
│   ├── timing.py           # Polly word 标记的增量 JSON Lines 解码与校验
│   ├── session.py          # 会话状态机、串行锁、领取/锁定/拒绝语义、音效对时
│   └── server.py           # stdlib HTTP 路由与请求体分块读取
├── tests/                  # 66 个 unittest（核心 + HTTP + 音效对时）
└── scripts/
    ├── selftest.py         # 57 项黑盒场景自检
    └── memory_check.py     # 10 万句内存增长压测
```
