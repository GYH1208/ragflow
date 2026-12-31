# RAGFlow 知识库对接接口文档

> 适用对象：业务系统、自动化入库程序、知识库问答应用、WorkBuddy / MCP 客户端。
> 源码基准：当前仓库提交 `b95864774`，整理日期：2026-12-09。所有地址、ID、凭据和响应数据均为示例；实际可用性以部署版本和授权为准。

## 1. 服务地址与调用约定

| 服务 | 示例地址 | 用途 |
| --- | --- | --- |
| HTTP API | `http://192.168.1.183:9380/api/v1` | 知识库管理、上传、解析、分块、图谱、检索、问答 |
| MCP（Streamable HTTP） | `http://192.168.1.183:9382/mcp` | 对接大模型客户端，调用知识库查询工具 |
| MCP（旧 SSE，可选） | `http://192.168.1.183:9382/sse` | 旧版客户端，通过服务器返回的消息地址发送请求 |

实际对外地址应由管理员提供，可能经过 HTTPS 网关。员工 WorkBuddy 入口可单独部署，不要求使用上述端口。

### 鉴权

HTTP 使用 `Authorization: Bearer <API_KEY>`；JSON 请求使用 `Content-Type: application/json`；文件上传使用 multipart/form-data（curl 的 `-F` 会自动设置 boundary）。

| 凭据 | 能力 |
| --- | --- |
| 完整 API Key | 账号及 Key 范围内的读写、解析、图谱、问答 |
| 只读检索 Key（ragflow-rk- 前缀） | 授权范围内的知识库列表、文档列表/搜索、检索、分块读取与分块图片 |
| WorkBuddy 员工 OneID 票据 | MCP 员工入口使用 `x-oneid-access-token`，仅限已授权的全公司、所属中心知识库，只读 |

不能通过指定任意 ID 获得额外权限。生产系统推荐查询、写入分别使用最小权限凭据，凭据从安全配置读取，不放入工具参数、URL 或日志。

通用 JSON 响应：`{"code":0,"data":...}`；失败一般包含 `code` 和 `message`。需同时判断 HTTP 状态和业务 code，不能仅依赖 HTTP 200。下载、图片、流式响应不遵循普通 JSON 结构。

示例环境变量（先设置实际值）：

```bash
export API='http://192.168.1.183:9380/api/v1'
export DATASET_ID='<知识库ID>'
export DOCUMENT_ID='<文档ID>'
export CHUNK_ID='<分块ID>'
# RAGFLOW_API_KEY 从安全配置注入环境变量
```

ID 关系：一个 dataset 包含多个 document，一个 document 包含多个 chunk。MCP 中 `dataset_id` 即知识库 ID，`document_id` 即文档 ID。

## 2. 接口速查

下表 REST 路径相对于 `/api/v1`，除明确标记只读的查询接口外，使用完整 API Key 并具备相应权限。

| 模块 | 方法 | 路径 | 用途 |
| --- | --- | --- | --- |
| 知识库 | POST | /datasets | 创建 |
| 知识库 | GET | /datasets | 列表（只读） |
| 知识库 | GET | /datasets/{dataset_id} | 详情 |
| 知识库 | PUT | /datasets/{dataset_id} | 修改配置 |
| 知识库 | DELETE | /datasets | 批量删除 |
| 文档 | POST | /datasets/{dataset_id}/documents | 上传/创建 |
| 文档 | GET | /datasets/{dataset_id}/documents | 列表、搜索及解析状态（只读） |
| 文档 | PATCH | /datasets/{dataset_id}/documents/{document_id} | 修改配置、名称及启停 |
| 文档 | GET | /datasets/{dataset_id}/documents/{document_id} | 下载原文件 |
| 文档 | DELETE | /datasets/{dataset_id}/documents | 删除 |
| 解析 | POST | /datasets/{dataset_id}/documents/parse | 批量启动解析 |
| 解析 | POST | /datasets/{dataset_id}/documents/stop | 停止解析 |
| 分块 | GET | /datasets/{dataset_id}/documents/{document_id}/chunks | 分块列表（只读） |
| 分块 | GET | /datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id} | 单个分块 |
| 分块 | POST | /datasets/{dataset_id}/documents/{document_id}/chunks | 新增 |
| 分块 | PATCH | /datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id} | 更新 |
| 分块 | DELETE | /datasets/{dataset_id}/documents/{document_id}/chunks | 删除 |
| 图片 | GET | /datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id}/image | 分块图片（只读） |
| Q&A | POST | /datasets/{dataset_id}/documents/{document_id}/qa | 外部问答回写 |
| 检索 | POST | /retrieval | 语义检索（只读） |
| 图谱 | POST | /datasets/{dataset_id}/index?type=graph | 启动图谱构建 |
| 图谱 | GET | /datasets/{dataset_id}/index?type=graph | 查询图谱任务 |
| 图谱 | GET | /datasets/{dataset_id}/graph | 获取图谱 |
| 图谱 | DELETE | /datasets/{dataset_id}/index?type=graph | 取消/删除图谱 |
| 聊天 | GET | /chats | 聊天助手列表 |
| 聊天 | POST | /chats | 创建助手 |
| 聊天 | POST | /chats/{chat_id}/sessions | 创建会话 |
| 聊天 | POST | /chat/completions | 知识库问答 |

详细的其他管理接口见 [完整 HTTP 参考](http_api_reference.md)。

## 3. 知识库创建与配置

### 3.1 创建知识库

`POST /api/v1/datasets`

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| name | string | 是 | 知识库名称 |
| description | string | 否 | 描述 |
| permission | string | 否 | me（默认）/ team |
| embedding_model | string | 否 | 服务端已配置的向量模型；省略使用租户默认模型 |
| chunk_method | string | 否 | naive（通用）、qa（问答）、table（表格）、paper（论文）、manual（手册）、book（书籍）、laws（法规）、presentation、picture、one、email、tag 等 |
| parser_config | object | 否 | 分块、OCR、关键词、父子分块及图谱配置 |

```bash
curl -sS -X POST "$API/datasets" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"企业知识库","description":"内部制度与技术文档","permission":"me","chunk_method":"naive","parser_config":{"chunk_token_num":512,"delimiter":"\\n","layout_recognize":"DeepDOC","auto_keywords":3}}'
```

成功响应（节选）：

```json
{"code":0,"data":{"id":"<dataset_id>","name":"企业知识库","chunk_method":"naive"}}
```

保存 `data.id` 供后续使用。常见配置：`chunk_token_num` 1～2048（模型化配置默认 512，实际随解析器配置不同），`auto_keywords` 0～32、`auto_questions` 0～10，`delimiter` 分隔符，`layout_recognize` 文档布局解析方式。创建时如使用入库流水线，应按完整参考的 `parse_type`、`pipeline_id` 规则配置，不与 chunk_method 混用。

### 3.2 查询与更新

```bash
curl -sS -G "$API/datasets" -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  --data-urlencode 'page=1' --data-urlencode 'page_size=20' --data-urlencode 'name=企业知识库'
curl -sS -X PUT "$API/datasets/$DATASET_ID" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d '{"description":"更新后的知识库说明"}'
```

列表返回 `data` 数组，可结合顶层 `total_datasets` 分页；GET /datasets/{dataset_id} 获取单库详情。删除知识库需显式传入待删除 ID 数组 `{"ids":["<dataset_id>"]}`，会影响库内文档与索引，生产操作需确认。

## 4. 上传、解析、状态查询

流程：创建或选择知识库 → 上传文件 → 保存 document_id → 提交解析任务 → 轮询解析状态 → 分块检查 → 检索验收。上传成功不等于解析成功，解析采用异步任务。

### 4.1 上传文件

`POST /api/v1/datasets/{dataset_id}/documents?type=local`

| 参数位置 | 参数 | 说明 |
| --- | --- | --- |
| path | dataset_id | 必填，目标库 |
| form | file | 必填，文件；重复此字段即可批量上传 |
| form | parent_id | 可选，目标知识库文件夹 ID |
| form | parent_path | 可选，父级下的相对目录，以 / 分隔 |
| form | relative_path | 可选，按 file 顺序逐个对应的相对路径 |
| form | parser_config | 可选，JSON 字符串；上传覆盖仅允许 table_column_mode、table_column_roles |
| query | return_raw_files | 默认 false，true 返回内部原始文档字段，不推荐外部系统依赖 |

```bash
curl -sS -X POST "$API/datasets/$DATASET_ID/documents" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -F 'file=@./操作手册.pdf' -F 'file=@./常见问题.xlsx'
```

响应（节选）：

```json
{"code":0,"data":[{"id":"<document_id>","dataset_id":"<dataset_id>","name":"操作手册.pdf","size":102400,"chunk_method":"naive","run":"UNSTART"}]}
```

文件默认沿用所属库的解析配置，部分文件类型可能自动选择相应解析方法。文件名最长 255 UTF-8 字节；格式支持及文件大小受解析器、服务端和代理配置限制。批量上传发生错误时可能已有部分文件成功，重试前先查询文档列表。

同一路径还支持：

- `?type=empty`：JSON `{"name":"常见问题"}` 创建空虚拟文档，返回单个文档对象；适用于手动添加分块或专用 Q&A 回写文档。
- `?type=web`：表单 `name`、`url`，将业务公开网页保存为文档。

### 4.2 修改文档配置

`PATCH /api/v1/datasets/{dataset_id}/documents/{document_id}`

示例 JSON：`{"name":"操作手册-v2.pdf","parser_config":{"chunk_token_num":512},"enabled":1}`。

可修改 `name`、`chunk_method`、`parser_config`、`pipeline_id`、`meta_fields`、`enabled`（0 禁用、1 启用）。解析方法须适配文件类型。修改解析配置后已有分块不会自动按新配置重建；重新解析前核对目标文档配置。

### 4.3 启动解析

`POST /api/v1/datasets/{dataset_id}/documents/parse`

```bash
curl -sS -X POST "$API/datasets/$DATASET_ID/documents/parse" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"document_ids\":[\"$DOCUMENT_ID\"]}"
```

```json
{"code":0,"data":{"success_count":1}}
```

`document_ids` 是非空字符串数组，必须属于该库。返回成功表示任务已发起，不代表文档可检索。批量提交可能伴随 `errors` 数组，部分失败也可能返回业务错误；务必按文档 ID 查询实际状态。重新解析会清除既有索引/分块（包括手工写入内容），不要盲目重试或对专用 Q&A 文档重复解析。

### 4.4 查询进度与文档列表

```bash
curl -sS -G "$API/datasets/$DATASET_ID/documents" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" --data-urlencode "id=$DOCUMENT_ID"
```

返回示例（节选）：

```json
{"code":0,"data":{"total":1,"docs":[{"id":"<document_id>","name":"操作手册.pdf","run":"RUNNING","progress":0.45,"progress_msg":"解析中","chunk_count":0,"token_count":0}]}}
```

| 字段 | 说明 |
| --- | --- |
| run | 文档解析状态，正常 REST 返回文字枚举 |
| progress | 进度通常为 0～1；失败可为 -1 |
| progress_msg | 任务阶段/错误详情 |
| chunk_count / token_count | 分块数/Token 数 |

| 状态值 | 内部编码 | 含义 |
| --- | --- | --- |
| UNSTART | 0 | 未开始 |
| RUNNING | 1 | 解析中 |
| CANCEL | 2 | 已取消 |
| DONE | 3 | 完成 |
| FAIL | 4 | 失败 |

内部另有 SCHEDULE（5）状态，但当前文档 REST 映射仅公开上述五种文字状态。

列表支持 page（默认 1）、page_size（默认 30，最大 100）、name、keywords（文件名搜索）、id、ids（重复 query 参数）、run、suffix、types、orderby、desc、metadata 等筛选。建议每 3～5 秒轮询，设置业务超时；DONE 后抽查分块和检索命中，FAIL 记录 progress_msg。

### 4.5 停止、下载和删除

- POST /api/v1/datasets/{dataset_id}/documents/stop：JSON `{"document_ids":["<document_id>"]}`，返回 success_count 及可能的 errors；停止时可清理解析索引。
- GET /api/v1/datasets/{dataset_id}/documents/{document_id}：返回原始文件二进制而非详情；详情查询用上一节列表的 id 参数。
- DELETE /api/v1/datasets/{dataset_id}/documents：JSON `{"ids":["<document_id>"]}`，删除原文件关联及索引，需确认目标。
- POST /api/v1/datasets/{dataset_id}/documents/batch-update-status：JSON `{"doc_ids":["<document_id>"],"status":"1"}` 批量启用（0 禁用）。

### 4.6 知识库目录管理

以下路径相对 /api/v1/datasets/{dataset_id}。均是管理接口，不是 MCP 工具。

| 方法 | 路径 | 参数 |
| --- | --- | --- |
| GET | /entries | parent_id、page、page_size、keywords |
| POST | /folders | parent_id、name |
| GET | /folders/{folder_id}/ancestors | 路径上的 folder_id |
| PATCH | /entries/{entry_id} | name |
| POST | /entries/move | ids、destination_id |
| POST | /entries/delete-preview | ids，返回受影响 document_count |
| DELETE | /entries | ids |

文件夹不是文档，entry_id 不应直接当作 document_id。

## 5. 分块管理与检索

### 5.1 分块读取

```bash
curl -sS -G "$API/datasets/$DATASET_ID/documents/$DOCUMENT_ID/chunks" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  --data-urlencode 'page=1' --data-urlencode 'page_size=20'
```

示例响应（节选）：

```json
{"code":0,"data":{"total":1,"doc":{"id":"<document_id>","name":"操作手册.pdf"},"chunks":[{"id":"<chunk_id>","content":"设备使用前应检查连接状态。","document_id":"<document_id>","dataset_id":"<dataset_id>","important_keywords":["设备"],"questions":[],"available":true,"image_id":"","positions":[]}]}}
```

可使用 `keywords`、`available=true`、`id=<chunk_id>` 筛选。记录实际返回的分块 ID 与来源关系；图片访问使用 chunk_id，不使用 image_id。

### 5.2 分块新增、修改与删除

路径基准：/api/v1/datasets/{dataset_id}/documents/{document_id}/chunks。

| 方法 | 路径后缀 | 示例请求体 |
| --- | --- | --- |
| POST | 无 | `{"content":"设备操作说明","important_keywords":["设备"]}` |
| PATCH | /{chunk_id} | `{"content":"更新后的说明","available":true}` |
| DELETE | 无 | `{"chunk_ids":["<chunk_id>"]}` |
| PATCH | 无 | `{"chunk_ids":["<chunk_id>"],"available":true}`（批量切换可用状态） |

新增或修改内容时需向量化；适用于手工补充内容，不必再次解析原始文件。启停用于控制是否参与有效检索。

### 5.3 语义检索

`POST /api/v1/retrieval`

可使用检索 Key 直接调用，无需接入 MCP。取精排前 N 条时传 `paginate: true`、`page: 1`、`page_size: N`。HTTP 请求不使用 `total` 控制条数，响应中的 `data.total` 表示命中数。

| 参数 | 类型 | 默认/约束 |
| --- | --- | --- |
| question | string | 必填，检索问题 |
| dataset_ids | string[] | 指定库；完整未限范围 Key 必须填，已限范围 Key 可默认授权范围 |
| document_ids | string[] | 可选，限制到指定文档 |
| paginate | boolean | true 在精排、过滤和父子分块合并后分页，false 返回全部命中，省略时沿用旧版分页逻辑 |
| page / page_size | integer | 1 / 30，page_size 最大 100 |
| similarity_threshold | number | 0.2，最小相似度 |
| vector_similarity_weight | number | 0.3，向量相似度权重 |
| top_k | integer | 1024，重排前候选数 |
| rerank_id | string | 可选，已配置的重排模型 |
| keyword | boolean | false，关键词扩展 |
| highlight | boolean | false，高亮 |
| metadata_condition | object | 可选，元数据筛选 |
| use_kg | boolean | false，知识图谱增强 |
| toc_enhance | boolean | false，目录增强 |
| cross_languages | string[] | 可选，跨语言检索 |

```bash
curl -sS -X POST "$API/retrieval" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"dataset_ids\":[\"$DATASET_ID\"],\"question\":\"设备使用前需要检查什么？\",\"page_size\":5,\"similarity_threshold\":0.2,\"vector_similarity_weight\":0.3}"
```

示例响应（节选）：

```json
{"code":0,"data":{"total":1,"chunks":[{"id":"<chunk_id>","document_id":"<document_id>","dataset_id":"<dataset_id>","content":"设备使用前应检查连接状态。","similarity":0.82,"vector_similarity":0.8,"term_similarity":0.83,"image_id":""}],"doc_aggs":[]}}
```

跨库 REST 检索要求所选库使用一致的 Embedding 模型。相似度越高不一定越适合最终业务答案，建议结合引用来源与人工抽查。此接口返回检索材料，不直接生成最终自然语言答案。

图片接口：GET /api/v1/datasets/{dataset_id}/documents/{document_id}/chunks/{chunk_id}/image。成功返回图片二进制及 Content-Type；仅当 chunk 存在关联图片时调用。

## 6. 父子分块（Parent-Child Chunking）

父子分块解决“小块命中精确、大块上下文完整”的矛盾。普通分块中，向量匹配和给 LLM 的文本往往是同一段；父子分块先形成较大的父块，再拆成较小的子块。

```text
原始文档
  └─ 父块：完整操作步骤、注意事项及条件
       ├─ 子块1：操作条件
       ├─ 子块2：操作步骤
       └─ 子块3：注意事项
问题 → 子块向量/关键词命中 → 按父块关联聚合 → 返回父块全文 → LLM 生成答案
```

### 6.1 启用配置

创建知识库时在 POST /datasets 的 parser_config 中设置下列配置，或对已有知识库调用 PUT /datasets/{dataset_id}。建议使用通用解析器 naive。

```json
{
  "chunk_method": "naive",
  "parser_config": {
    "chunk_token_num": 512,
    "delimiter": "\\n",
    "parent_child": {
      "use_parent_child": true,
      "children_delimiter": "\\n"
    }
  }
}
```

| 字段 | 作用 |
| --- | --- |
| chunk_token_num | 父级常规分块的目标 Token 数，不是对子块数量的保证 |
| delimiter | 常规切分使用的分隔符 |
| parent_child.use_parent_child | 是否启用二次分块，默认 false |
| parent_child.children_delimiter | 子块切分分隔符，默认换行 |

后端在知识库配置处理时将 children_delimiter 展平到解析执行配置，由 naive 解析器应用二次切分。现有文档可能保存了独立 parser_config；应先核对文档配置是否已同步，再重新解析（旧块不会因更新库配置而自动变化）。建议先用新上传的小型样本文档验证。不同解析器、布局及流水线不保证拥有相同行为。

### 6.2 检索表现

父子分块不需要单独的检索 API。正常调用 POST /retrieval，服务端将命中的子块按内部 `mom_id` 关联回父块；若多子块命中同一父块，可能合并为一项。父块缺失或文档绑定不一致时保留子块，而非使用未经确认的父块。WorkBuddy 有专门的父块展开及授权校验。

因此检索响应中的 content、id 可能对应父块；命中数量和最终返回数量不保证一致。外部系统无需自行拼接父子 ID，也不应把内部 mom_id 当作公开 API 合约。MCP ragflow_retrieval 同样继承后端父块展开能力，无独立父子分块工具。

推荐用于制度、产品手册、技术文档等长上下文；短 Q&A 记录可直接采用 qa 解析方式，避免把问答拆散。验收时用含唯一细节的子块问题检索，确认返回内容同时含完整相邻步骤或条件。

## 7. 知识图谱（GraphRAG）

知识图谱通过文档分块抽取实体及其关系，构建结构化关联，用于跨实体、跨文档的关联问题。它不同于普通向量检索，也不同于父子分块：父子分块扩展原文上下文，GraphRAG 扩展实体关系上下文。图谱构建需要可用的模型、索引服务及已解析的文档，耗时和模型开销随文档数量增加。

### 7.1 配置

PUT /api/v1/datasets/{dataset_id} 示例 JSON（也可用于创建库时的 parser_config）：

```json
{
  "parser_config": {
    "graphrag": {
      "use_graphrag": true,
      "entity_types": ["organization","person","geo","event","category"],
      "method": "light",
      "resolution": true,
      "community": false
    }
  }
}
```

| 字段 | 说明 |
| --- | --- |
| use_graphrag | 开启图谱配置 |
| entity_types | 抽取的实体类型列表，可按业务定义 |
| method | light / general / ner，默认 light |
| resolution | 是否启用实体消歧 |
| community | 是否生成社区分析 |
| batch_chunk_token_size | 批次 Token 大小，默认 4096（512～8196） |
| retry_attempts | 重试次数配置，默认 2 |

### 7.2 启动构建、查询状态、获取图谱

```bash
# 启动异步构建
curl -sS -X POST "$API/datasets/$DATASET_ID/index?type=graph" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY"
# 查询构建任务
curl -sS "$API/datasets/$DATASET_ID/index?type=graph" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY"
# 获取图谱
curl -sS "$API/datasets/$DATASET_ID/graph" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY"
```

启动响应：`{"code":0,"data":{"task_id":"<task_id>"}}`。状态接口返回任务对象，可看 `progress`（1 完成、-1 失败）、`progress_msg`；未创建或任务不存在返回空对象。存在进行中的图谱任务时，不要重复启动。

图谱响应示例（节选）：

```json
{"code":0,"data":{"graph":{"nodes":[{"id":"设备","pagerank":0.15},{"id":"检查","pagerank":0.1}],"edges":[{"source":"设备","target":"检查","weight":1}]},"mind_map":{}}}
```

图谱不存在时 graph 可能为空。当前接口为可视化展示裁剪后的结果，最多 256 个节点、128 条边，不是完整图数据库导出。

### 7.3 图谱增强检索

```bash
curl -sS -X POST "$API/retrieval" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"dataset_ids\":[\"$DATASET_ID\"],\"question\":\"设备和检查流程之间有什么关系？\",\"use_kg\":true}"
```

普通检索后，有可用图谱内容时会把图谱检索结果加入 chunks。客户端处理引用时，应兼容结构化图谱上下文而不假定每项均有原始文档信息。

### 7.4 取消及删除图谱

- DELETE /api/v1/datasets/{dataset_id}/index?type=graph&wipe=false：取消运行任务，保留已生成的图谱产物，可供后续恢复。
- DELETE /api/v1/datasets/{dataset_id}/index?type=graph：默认 wipe=true，清除图谱产物；请确认后使用。

同一 index 接口还支持 type=raptor（层次摘要）及 type=mindmap（思维导图），它们不是图谱的别名。

**MCP 限制：** 当前 MCP 工具没有 GraphRAG 构建、图谱读取或 use_kg 入参；WorkBuddy 员工 REST 检索也明确不支持 use_kg 与 toc_enhance。图谱相关操作应通过上述 HTTP 接口，由具备相应权限的完整 API Key 调用。

## 8. 外部 Q&A 回写与聊天

### 8.1 Q&A 回写

POST /api/v1/datasets/{dataset_id}/documents/{document_id}/qa，要求完整 API Key 及启用、非解析中的 qa 文档。可先创建 qa 知识库，再用 type=empty 创建专用文档。

```json
{
  "question": "设备无法正常启动怎么办？",
  "answer": "检查供电状态；仍无法启动时联系支持人员。",
  "source_system": "it_service",
  "external_id": "QA-001",
  "keyword_top_n": 5
}
```

question（最长 2000 字符）、answer（最长 20000）、source_system（最长 64）、external_id（最长 128）必填。important_keywords 可选；未传或为空则自动抽取，keyword_top_n 默认 5（1～10）。回写过程中已处理关键词、问题向量及索引，无需再解析文件。

成功返回 data.chunk_id、dataset_id、document_id、source_system、external_id、created、important_keywords、keyword_status。相同业务身份和内容重试为幂等成功，内容冲突返回 409；网络超时应保持原 external_id 重试，不应换 ID 产生重复。详见 [Q&A 写入专用文档](http_qa_writeback.md)。

### 8.2 知识库问答

如需由 RAGFlow 生成答案而非只返回检索材料，使用聊天助手。助手应已绑定目标知识库和配置聊天模型。

```bash
# 创建助手（已有助手可跳过此步）
curl -sS -X POST "$API/chats" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"name\":\"设备助手\",\"dataset_ids\":[\"$DATASET_ID\"]}"
curl -sS "$API/chats" -H "Authorization: Bearer $RAGFLOW_API_KEY"
# CHAT_ID 取自创建响应 data.id 或列表中的助手 id
curl -sS -X POST "$API/chats/$CHAT_ID/sessions" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d '{"name":"业务问答"}'
# SESSION_ID 取自创建会话的 data.id
curl -sS -X POST "$API/chat/completions" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" -H 'Content-Type: application/json' \
  -d "{\"chat_id\":\"$CHAT_ID\",\"session_id\":\"$SESSION_ID\",\"question\":\"设备使用前需要检查什么？\",\"stream\":false}"
```

chat_id 存在而 session_id 省略时自动创建会话；同时提供可继续已有会话。不提供 chat_id 则为默认模型直聊，不一定查询知识库。question 与 messages 二选一即可。stream=true 时按 SSE 解析增量返回，最后一条成功标志为 data:true；非流式响应的 data 通常含 answer、reference、session_id 及消息 id。参考资料依实际命中及助手配置返回。兼容 OpenAI 的接口另见 [完整 HTTP 参考](http_api_reference.md)。

## 9. MCP 对接

MCP 是独立协议服务，不是每个工具都有一个独立 HTTP 路由。所有工具通过 JSON-RPC 的 tools/call 调用；当前源码注册 **7 个工具**，均为读取、查询或导出，不支持上传、解析、Q&A 写入、图谱构建、聊天助手会话。

### 9.1 连接配置与协议

API Key host 模式的通用客户端配置示例（具体配置项与客户端版本有关）：

```json
{
  "mcpServers": {
    "ragflow": {
      "type": "streamable-http",
      "url": "https://mcp.example.com/mcp",
      "headers": {"Authorization": "Bearer <API_KEY>"}
    }
  }
}
```

self-host 模式由服务端预配单租户 Key；host 模式每次请求提供 Key，或 WorkBuddy 员工模式由客户端自动携带 x-oneid-access-token。WorkBuddy 选自建应用免授权、HTTP Transport、实际员工 MCP URL；不在客户端填写服务器 Secret。员工入口仅支持 Streamable HTTP。详见 [WorkBuddy 员工接入指南](../guides/workbuddy-center-access.md)。

Streamable HTTP 由当前服务设置为 stateless，支持 JSON 或 SSE 响应格式（由部署参数决定）。客户端通常通过 SDK 自动完成 initialize → notifications/initialized → tools/list → tools/call。以下为直接 HTTP 调用示例，采用常见的 2025-03-26 协议版本，后续请求使用 initialize 实际协商结果：

```bash
export MCP_URL='http://192.168.1.183:9382/mcp'
curl -sS -X POST "$MCP_URL" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"integration-client","version":"1.0"}}}'
# 若服务返回 Mcp-Session-Id 则后续请求携带它；当前实现为无状态模式。
curl -sS -X POST "$MCP_URL" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-03-26' \
  -d '{"jsonrpc":"2.0","method":"notifications/initialized"}'
curl -sS -X POST "$MCP_URL" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-03-26' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
curl -sS -X POST "$MCP_URL" \
  -H "Authorization: Bearer $RAGFLOW_API_KEY" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -H 'MCP-Protocol-Version: 2025-03-26' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ragflow_retrieval","arguments":{"question":"设备使用前需要检查什么？","page_size":5}}}'
```

tools/list 的 result.tools 提供实时 inputSchema。工具的业务结果通常位于 result.content 中的 text 项，其 text 是 JSON 字符串，需要再次 JSON 解析。检查 JSON-RPC error 或 result.isError；目录导出还需检查业务 status。初始化和发现工具成功不代表已获得任何知识库权限。

### 9.2 七个 MCP 工具总览

| 工具 | 必填参数 | 用途 | 对应 HTTP |
| --- | --- | --- | --- |
| list_knowledge_bases | 无 | 列举知识库 | GET /datasets |
| list_documents | dataset_id | 浏览文件目录 | GET /datasets/{dataset_id}/documents |
| search_documents | query | 按文件名称搜索，可跨库 | 同文档列表，加 keywords |
| ragflow_retrieval | question | 语义召回正文，可跨库 | POST /retrieval |
| get_document_chunks | dataset_id、document_id | 按文档原顺序分页阅读 | GET /datasets/{dataset_id}/documents/{document_id}/chunks |
| get_chunk_image | dataset_id、document_id、chunk_id | 获取关联图片 | 对应 chunks/{chunk_id}/image |
| export_document_catalog | dataset_id | 导出完整 XLSX 文档目录 | 无独立 REST 启动接口 |

以下 JSON 示例为 tools/call 的 params 对象；使用时套入 `{"jsonrpc":"2.0","id":4,"method":"tools/call","params":...}`。

### 9.3 list_knowledge_bases

```json
{"name":"list_knowledge_bases","arguments":{"page":1,"page_size":20}}
```

可选 name（精确知识库名称）、page（1 起）、page_size（默认 20，1～100）。返回 knowledge_bases 数组，每项 dataset_id、name、description、document_count，及 pagination（page、page_size、total、total_pages、has_more）。

### 9.4 list_documents

```json
{"name":"list_documents","arguments":{"dataset_id":"<dataset_id>","page":1,"page_size":20}}
```

dataset_id 必填，page=1、page_size=20（1～100）。返回 documents 和 pagination，每项包含 dataset_id、document_id、name、type、run、chunk_count、update_date、path、location。path 为空代表没有来源路径；location 是存储标识，不代表目录层级。需要完整大型目录时用导出工具。

### 9.5 search_documents

```json
{"name":"search_documents","arguments":{"query":"操作手册","dataset_ids":["<dataset_id>"],"limit":20}}
```

query 必填（非空文件名关键词），dataset_ids 可选（不传或为空时查全部有权库），metadata 可选（精确元数据筛选），limit 默认 20（1～100）。

返回 documents、total_matches、returned、query_info（包含 scan_truncated）。当前跨库搜索最多 32 个库，每库最多扫描 5 页；scan_truncated=true 表示未完整扫描，应缩小范围。该工具查名称，不进行正文语义检索。

### 9.6 ragflow_retrieval

```json
{"name":"ragflow_retrieval","arguments":{"question":"设备使用前需要检查什么？","dataset_ids":["<dataset_id>"],"top_k":50,"page":1,"page_size":5}}
```

| 参数 | 类型 | 默认/约束 |
| --- | --- | --- |
| question | string | 必填 |
| dataset_ids | string[] | 省略或空数组时解析全部可访问库 |
| document_ids | string[] | 可选 |
| total | integer | 可选，1～100。精排后最多返回前 N 条，覆盖 paginate、page 和 page_size |
| paginate | boolean | 默认 true。省略 total 且设为 false 时返回全部命中分块 |
| page | integer | 1，最小 1 |
| page_size | integer | 10，1～100 |
| similarity_threshold | number | 0.2，0～1 |
| vector_similarity_weight | number | 0.3，0～1 |
| keyword | boolean | false |
| top_k | integer | 粗排候选数上限，默认 1024，取值 1～1024 |
| rerank_id | string | 可选，填完整重排模型 ID，例如 `qwen3-rerank@Qwen@Tongyi-Qianwen` |
| force_refresh | boolean | false，是否刷新元数据缓存 |

若 `tools/list` 返回的工具参数包含 `total`，可将示例中的 `page` 和 `page_size` 替换为 `"total": 5`。

返回 total、chunks、pagination 和 query_info。请求中的 total 限制本次返回条数，响应中的 total 表示截取前的总命中数。不分页时 pagination 为 null。跨库检索要求嵌入模型一致。

### 9.7 get_document_chunks

```json
{"name":"get_document_chunks","arguments":{"dataset_id":"<dataset_id>","document_id":"<document_id>","page":1,"page_size":10}}
```

两个 ID 必填，page 默认 1、page_size 默认 10（1～50）。返回 document（来源摘要）、chunks（包括 id、content、positions、image_id、important_keywords、available 等字段）和 pagination（total_chunks、total_pages）。已知具体文档时优先用它阅读，而不是反复语义检索。

### 9.8 get_chunk_image

```json
{"name":"get_chunk_image","arguments":{"dataset_id":"<dataset_id>","document_id":"<document_id>","chunk_id":"<chunk_id>"}}
```

三个 ID 必填，只有相关 chunk 有非空 image_id 时才按需调用。返回 MCP TextContent（来源 ID）及原生 ImageContent（type=image、Base64 data、mimeType）；支持 PNG、JPEG、GIF、WebP、BMP。默认单图上限 10 MiB。若发布下载成功，文本还含 download_url、filename、size_bytes、sha256 等；download_error 不代表原生图片不可用。下载 URL 默认有效 15 分钟，客户端应直接下载并校验，不能向外传播。

### 9.9 export_document_catalog

首次调用：

```json
{"name":"export_document_catalog","arguments":{"dataset_id":"<dataset_id>"}}
```

返回文本中的 JSON 示例：`{"export_id":"<export_id>","dataset_id":"<dataset_id>","status":"processing","retry_after_seconds":2}`。

轮询同一任务：

```json
{"name":"export_document_catalog","arguments":{"dataset_id":"<dataset_id>","export_id":"<export_id>"}}
```

状态为 processing 等待 retry_after_seconds；ready 返回 download_url、filename、document_count、size_bytes、sha256、expires_at 和最多 5 条预览；failed 返回 message。下载返回 URL 对应的 Excel 文件，并校验大小与 SHA-256，不应每次轮询重新创建导出任务。

当前限制：单库最多 50,000 文档、每文件 10 MiB、120 秒生成超时、最多 2 个活跃导出。下载文件有效期 15 分钟、服务重启后失效。下载链接本身是一项短期文件访问凭据，请保密。导出的是文档名称、类型、状态、更新时间等目录元数据，并非文档正文。下载路由为 GET /mcp/catalog-download/{token} 和 GET /mcp/image-download/{token}，应使用工具返回的完整 URL，不自行构造 token。

### 9.10 MCP 典型业务流程

- 不知道答案位于哪份文档：ragflow_retrieval → 引用来源 → 客户端模型生成回答。
- 已知文件名称：search_documents → get_document_chunks → 按需 get_chunk_image。
- 浏览库：list_knowledge_bases → list_documents。
- 获取完整库目录：list_knowledge_bases → export_document_catalog → 轮询 → 下载 XLSX。

补充：[MCP 工具详细文档](../develop/mcp/mcp_tools.md)、[MCP 启动方式](../develop/mcp/launch_mcp_server.md)。

### 9.11 RAGFlow 作为 MCP 客户端的管理接口

以下接口管理 RAGFlow 主系统连接的外部 MCP 服务，**不是** 上述知识库服务对外的工具调用接口。路径相对于 /api/v1。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | /mcp/servers | 配置列表 |
| GET | /mcp/servers/{mcp_id} | 配置详情；mode=download 可导出 |
| POST | /mcp/servers | 添加（name、url、server_type 必填） |
| PUT | /mcp/servers/{mcp_id} | 修改 |
| DELETE | /mcp/servers/{mcp_id} | 删除配置 |
| POST | /mcp/servers/import | 导入配置 |
| POST | /mcp/servers/{mcp_id}/test | 测试连接 |
| GET | /mcp-analytics | MCP 调用分析（仅超管可查看全进程统计） |

这些管理操作由有权限的管理客户端执行，完整字段及权限见对应源码。

## 10. 错误处理与联调清单

| HTTP / 业务 code | 含义及处理 |
| --- | --- |
| code=0 | 成功；异步任务仍需查询状态 |
| 100 / 500 | 服务异常，记录 message、请求时间和目标 ID |
| 101 / 400 | 参数错误，修正后再提交 |
| 102 | 数据错误，检查模型、文件、文档状态及归属 |
| 106 | 处理中，延迟查询 |
| 108 / 109 | 权限/鉴权错误 |
| 401 / 403 | Key 无效、超范围或无操作资格 |
| 404 | 不存在或不可访问 |
| 409 | 冲突，核对 Q&A 幂等身份或任务状态 |
| 429 | 限流，遵守 Retry-After 或退避 |
| 503 / 网络超时 | 暂时不可用；确认写入状态后有限重试 |

只读检索 Key 的 POST /retrieval 使用令牌桶（容量 60，每秒补充 1），其他查询不共用这一固定检索额度，部署网关另有限制。上传/解析/删除不是通用幂等接口，勿盲目自动重放。Q&A 采用业务 ID 幂等；目录导出采用 export_id 轮询。

联调验收：

1. 用目标凭据列出授权知识库，确认未授权库不可访问。
2. 上传样本文档，核对 document_id 和 UNSTART 状态。
3. 发起解析并轮询至 DONE，检查异常状态与部分失败。
4. 查询分块，确认内容、标题和图片关联。
5. 用已知问题检索，验收相似度、来源和正文；测试父子分块返回完整上下文。
6. 有图谱需求时构建索引、查询进度、读取图谱及调用 use_kg=true 检索。
7. Q&A 专用文档验证回写与相同业务 ID 重试。
8. MCP initialize、tools/list，逐项测试工具，检查分页、图片及 Excel 下载。
9. 用无权凭据、非法参数、空查询、超时等测试失败处理。避免在生产库进行删除、清空或重新解析的试验。

## 11. 源码与维护参考

| 内容 | 实现 |
| --- | --- |
| 知识库及图谱路由 | [dataset_api.py](../../api/apps/restful_apis/dataset_api.py)、[dataset_api_service.py](../../api/apps/services/dataset_api_service.py) |
| 文档上传及解析 | [document_api.py](../../api/apps/restful_apis/document_api.py) |
| 目录管理 | [knowledge_file_api.py](../../api/apps/restful_apis/knowledge_file_api.py) |
| 分块与检索 | [chunk_api.py](../../api/apps/restful_apis/chunk_api.py) |
| 解析配置 | [validation_utils.py](../../api/utils/validation_utils.py)、[api_utils.py](../../api/utils/api_utils.py) |
| 父子分块/检索展开 | [naive.py](../../rag/app/naive.py)、[search.py](../../rag/nlp/search.py) |
| Q&A 回写 | [qa_api.py](../../api/apps/restful_apis/qa_api.py) |
| 问答 | [chat_api.py](../../api/apps/restful_apis/chat_api.py) |
| 权限 | [api_key_auth.py](../../api/apps/api_key_auth.py)、[workbuddy_read_service.py](../../api/apps/services/workbuddy_read_service.py) |
| MCP 工具 | [server.py](../../mcp/server/server.py) |
| MCP 服务管理 | [mcp_api.py](../../api/apps/restful_apis/mcp_api.py) |

本文件为基于仓库源码的外部对接参考，不替代针对实际部署的端到端联调。查询细节可参阅 [HTTP 知识库读取与回写](http_knowledge_read_api.md)。
