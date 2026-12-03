# 图书定版排版与封皮适配 API（FastAPI）

本服务分两部分：

1. **定版排版**：部分章正文已印好、页码固定，排版员据此把卷首目录取版。输入章序、各章正文页数、
   已印章固定起页以及目录版式（每行字数、每页行数），求出**能排下全部目录条目的最少目录占页**，
   返回逐页目录行、各章起止页与空白页；排不下时返回 `409` 并说明冲突，不出付印单。
2. **封皮适配**：纸库复测纸厚后，装订员按 `/finalize` 返回的**末页号**折算书芯叶数，结合各纸批
   单叶厚度区间与封皮允许的书芯厚度范围，一次查询多册书，判定备好的封皮还能用在哪些书上。

## 排版规则

1. 目录首面编第 1 页；目录占 P 页时，正文自第 P+1 页起编。
2. 各章一律从奇数页起：
   - **未印章**排到尽早可用的奇数页，前面空缺补空白页；
   - **已印章**（给 `fixed_start`）固定起页保持原页码，不被推算挪动；固定起页本身必须是奇数页。
3. 目录每条按 `章名 + 一个空格 + 该章起页号` **逐字折行**（每个汉字、数字、空格都算 1 字），
   整条条目**不得跨页**，当前页放不下就整条翻到下一页。
4. 目录占页 P 改变正文起始页 → 改变各章起页 → 页号位数变化又反过来改变条目折行行数，
   因此对 P 从 1 开始定点搜索，取第一个满足「条目实际占页数 ≤ P」的解。
5. 冲突情形（返回 409，不返回付印数据）：
   - 固定起页是偶数页；
   - 固定起页被目录占页覆盖（早于正文起始页）；
   - 固定章与前一章页码重叠、固定起页重复或章序倒挂；
   - 某条目录折行后超过单页行数，任何 P 都排不下；
   - 搜到上限（默认 1000 页，或最小固定起页 − 1）仍不满足。

## 封皮适配规则

1. **叶数折算**：从第 1 页起每两页算一叶，目录页与补白页一律计入；末页为奇数时最后一叶
   只有一面也算一整叶。即 `叶数 = (末页号 + 1) // 2`，末页号直接取 `/finalize` 响应的 `last_page`。
2. **连续叶段**：每册按 `[start_leaf, end_leaf]`（1 基闭区间）登记用纸，段必须从第 1 叶无缝
   铺到末叶——每叶恰好归一个纸批，无重叠、无空隙、不越界；同一纸批可在多段、多册间共用。
3. **厚度区间**：纸库按纸批登记单叶厚度闭区间 `[leaf_thickness_min, leaf_thickness_max]`（微米）；
   书芯厚度按各段「叶数 × 单叶厚度」求和，区间含端点。
4. **封皮判定**（封皮同样登记允许的书芯厚度闭区间）：
   - 书芯厚度区间**完全落在**封皮区间内（含端点重合）→ `usable` 封皮可用；
   - 两区间**完全不相交**（有间隙；仅端点相接不算不相交）→ `replace_cover` 更换封皮；
   - 其余部分相交 → `measure_block` 先量书芯。
5. **纸厚更正**：`PUT /paper-batches/corrections` 一次更正多个纸批；先全量校验，任一区间
   无效（非正整数、下限大于上限、批号未登记、同次重复）即整批退回，已生效数据原样保留；
   全部合法才在同一事务提交。更正期间查询不受阻塞，同一次查询的各册读到同一份已生效纸厚
   （同一只读快照）。数据落 SQLite 并挂载 Docker 卷，服务重启后仍可查询。

## 目录结构

```
book-layout/
├── app/
│   ├── engine.py        # 纯函数排版引擎：折行、装页、正文定版、最小 P 搜索
│   ├── binding.py       # 纯函数封皮适配引擎：叶数、叶段校验、厚度区间、封皮判定
│   ├── storage.py       # SQLite 持久化：原子更正、只读快照查询、重启恢复
│   └── main.py          # FastAPI 路由与请求/响应模型
├── tests/
│   ├── test_engine.py   # 排版自测（含页号跨位数、已印页冲突、API 409）
│   └── test_binding.py  # 封皮适配自测（叶数/叶段/判定/原子更正/快照/重启/API）
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式演示（Swagger UI）：http://localhost:8000/docs
# OpenAPI 文档：http://localhost:8000/openapi.json
# 健康检查：GET http://localhost:8000/health
```

SQLite 库文件位于容器内 `/data/book-layout.db`，由命名卷 `book-layout-data` 持久化；
可用环境变量 `BOOK_LAYOUT_DB` 覆盖库路径。

## /finalize 请求示例

```json
{
  "chapters": [
    {"name": "第一章 萌芽", "body_pages": 3},
    {"name": "第二章 生长", "body_pages": 5, "fixed_start": 9},
    {"name": "第三章 收获", "body_pages": 2}
  ],
  "chars_per_line": 12,
  "lines_per_page": 4
}
```

- `chapters` 按输入顺序排列；`fixed_start` 留空（或 `null`）表示未印章。
- `chars_per_line`：目录每行字数；`lines_per_page`：目录每页行数。

## 封皮适配接口一览（厚度单位均为微米，区间含端点）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/paper-batches` | 登记/更新单个纸批的单叶厚度上下限 |
| GET | `/paper-batches` | 查看全部纸批及最近更正时间 |
| PUT | `/paper-batches/corrections` | 一次更正多个纸批；一处无效整批退回（400，原数据照旧） |
| POST | `/volumes` | 按末页号登记书册：封皮厚度范围 + 连续叶段用纸 |
| GET | `/volumes` | 查看全部书册 |
| POST | `/cover-fit/query` | 一次查多册，返回各册书芯厚度区间与封皮判定 |

### 演示流程（可在 `/docs` 逐接口点 Try it out）

```bash
# 1. 定版，取 last_page（示例响应 last_page=13 -> 7 叶）
curl -X POST localhost:8000/finalize -H 'Content-Type: application/json' -d '{
  "chapters": [
    {"name": "第一章 萌芽", "body_pages": 3},
    {"name": "第二章 生长", "body_pages": 5, "fixed_start": 9}
  ],
  "chars_per_line": 12, "lines_per_page": 4
}'

# 2. 纸库登记纸批（单叶厚度区间）
curl -X POST localhost:8000/paper-batches -H 'Content-Type: application/json' \
  -d '{"batch_id":"PA","leaf_thickness_min":100,"leaf_thickness_max":120}'
curl -X POST localhost:8000/paper-batches -H 'Content-Type: application/json' \
  -d '{"batch_id":"PB","leaf_thickness_min":200,"leaf_thickness_max":240}'

# 3. 登记书册：末页 13 -> 7 叶，PA 铺 1-4 叶、PB 铺 5-7 叶；封皮允许 [900,1250]
curl -X POST localhost:8000/volumes -H 'Content-Type: application/json' -d '{
  "volume_id":"V-A","last_page":13,
  "cover_thickness_min":900,"cover_thickness_max":1250,
  "segments":[
    {"batch_id":"PA","start_leaf":1,"end_leaf":4},
    {"batch_id":"PB","start_leaf":5,"end_leaf":7}
  ]}'

# 4. 一次查多册（更正前：书芯 [1000,1200] -> usable）
curl -X POST localhost:8000/cover-fit/query -H 'Content-Type: application/json' \
  -d '{"volume_ids":["V-A"]}'

# 5. 无效更正：PB 下限大于上限 -> 400，PA/PB 原数据照旧
curl -X PUT localhost:8000/paper-batches/corrections -H 'Content-Type: application/json' \
  -d '{"corrections":[
    {"batch_id":"PA","leaf_thickness_min":105,"leaf_thickness_max":125},
    {"batch_id":"PB","leaf_thickness_min":300,"leaf_thickness_max":250}]}'

# 6. 有效更正后再查：书芯变为 [1035,1235]，判定随新纸厚重算
curl -X PUT localhost:8000/paper-batches/corrections -H 'Content-Type: application/json' \
  -d '{"corrections":[
    {"batch_id":"PA","leaf_thickness_min":105,"leaf_thickness_max":125},
    {"batch_id":"PB","leaf_thickness_min":205,"leaf_thickness_max":245}]}'
curl -X POST localhost:8000/cover-fit/query -H 'Content-Type: application/json' \
  -d '{"volume_ids":["V-A"]}'
```

`/cover-fit/query` 响应要点：

```json
{
  "volume_id": "V-A",
  "leaves": 7,
  "last_page": 13,
  "cover_thickness_range": [900, 1250],
  "block_thickness_min": 1035,
  "block_thickness_max": 1235,
  "segments": [{"ord": 1, "batch_id": "PA", "start_leaf": 1, "end_leaf": 4, "leaves": 4}],
  "decision": "usable",
  "decision_label": "封皮可用",
  "reason": "书芯厚度区间 [1035, 1235] 微米完全落在封皮允许区间 [900, 1250] 微米内（含端点），封皮可用"
}
```

业务校验失败统一返回 `400` 且带中文 `error`（如叶段未铺满、纸批未登记、更正区间无效）；
字段级约束失败返回 `422`。

## 本地不用 Docker 的运行/自测方式

```bash
pip install -r requirements-dev.txt
python3 -m pytest tests/ -q
BOOK_LAYOUT_DB=./book-layout.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 算法说明

- `wrap_entry`：按字符宽度 1 逐字切片折行。
- `pack_toc`：贪心装页，条目整体不可分割；单条高于单页容量立即判无解。
- `layout_body`：维护「下一可用页」游标，未印章取不小于游标的最小奇数页，
  固定章校验合法后直接落到固定页，游标之前的空缺全部记为空白页。
- `finalize`：P 从 1 递增；每轮先排正文拿到各章起页，再折行装页，
  第一个 `toc_used ≤ P` 的 P 即最小解（有固定章时搜索上限为最小固定起页 − 1）。
- `leaf_count / normalize_segments / block_thickness_range / cover_decision`：
  封皮适配纯函数，叶段无缝性与厚度区间判定均不依赖数据库。
- `Store`：写操作经进程内锁串行化并包在单事务里（失败即回滚）；查询在单个只读事务
  （同一 SQLite 快照）内完成，保证同次查询各册共用同一份已生效纸厚。
