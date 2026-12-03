# 图书定版排版 API（FastAPI）

部分章正文已印好、页码固定，排版员需要据此把卷首目录取版。本服务输入章序、各章正文页数、
已印章固定起页以及目录版式（每行字数、每页行数），求出**能排下全部目录条目的最少目录占页**，
返回逐页目录行、各章起止页与空白页；排不下时返回 `409` 并说明冲突，不出付印单。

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

## 目录结构

```
book-layout/
├── app/
│   ├── engine.py        # 纯函数排版引擎：折行、装页、正文定版、最小 P 搜索
│   └── main.py          # FastAPI 路由与请求/响应模型
├── tests/test_engine.py # 21 个自测（含页号跨位数、已印页冲突、API 409）
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000
# 交互式试排（Swagger UI）：http://localhost:8000/docs
# OpenAPI 文档：http://localhost:8000/openapi.json
# 健康检查：GET http://localhost:8000/health
```

在 `/docs` 页面找到 `POST /finalize`，点 **Try it out** 即可试排。

## 请求示例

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

## 响应要点

- `toc_total_pages`：最少目录占页 P；`toc_pages_used`：条目实际占用页数（≤ P，差值为预留空白目录面）。
- `toc[]`：逐页目录行（`lines` 为折行后的文字，`blank=true` 表示该目录面无条目）。
- `chapters[]`：每章 `start_page / end_page / fixed_start / blank_before`。
- `blank_pages`：全书空白页号（含目录预留空白面与正文补白页）。
- `body_pages[]`：正文区逐页归属，便于核对。

冲突时响应为 `409`：

```json
{"conflict": "第 1 章《甲》固定起页 8 是偶数页，各章必须从奇数页起"}
```

## 本地不用 Docker 的运行/自测方式

```bash
python3 -m pytest tests/ -q
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 算法说明

- `wrap_entry`：按字符宽度 1 逐字切片折行。
- `pack_toc`：贪心装页，条目整体不可分割；单条高于单页容量立即判无解。
- `layout_body`：维护「下一可用页」游标，未印章取不小于游标的最小奇数页，
  固定章校验合法后直接落到固定页，游标之前的空缺全部记为空白页。
- `finalize`：P 从 1 递增；每轮先排正文拿到各章起页，再折行装页，
  第一个 `toc_used ≤ P` 的 P 即最小解（有固定章时搜索上限为最小固定起页 − 1）。
