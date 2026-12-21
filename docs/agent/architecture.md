# SnowAgent 全栈改造方案

**2026-12-21 增补**　同一 `/analyses` 支持 `motion` 本地计算和 `coach` 授权云端画面两种模式。逐帧数据、媒体生命周期和评分依据见[骨架分析](motion.md)。本文中的云端开关与视觉验证要求仍然有效。

[返回迭代路线](README.md) · [教练协议与验收](coaching.md) · [报告结构](report.schema.json)

本文保留目标设计及相应取舍，代码落地情况和实测结果见[运行说明](operations.md)。下文中的端口、限额、保留周期和性能预算是首轮试验值，需要用目标设备和样片校准。

## 1. 服务边界和取舍

**保留 Flask 的雪场业务，在后端仓库增加 FastAPI 入口和视频任务进程。** 用户端继续使用同源 `/api`。新增入口负责类型校验、OpenAPI 和会话交互。解码、姿态推理与多图评价放在独立进程中，避免长任务占用请求线程或事件循环。

```mermaid
flowchart LR
    UI["Vue 用户端 5174"] --> GW["Vite 代理或生产反向代理"]
    GW -->|"/api/resort/* 和旧 Agent"| F["Flask 5000"]
    GW -->|"/api/agent/v2/*"| A["FastAPI 8000"]
    F -->|雪场| R[("现有雪场库")]
    F -->|旧 Agent 适配| S["共享教练业务模块"]
    A --> S
    S -->|上传原片| B[("私有媒体存储")]
    S -->|任务、消息、报告、计划| D[("Agent 数据库")]
    D -->|领取任务| W["独立视频任务进程"]
    B -->|按任务读取| W
    W --> P["按时间抽帧与姿态质量检查"]
    P -->|关键帧和可用指标| V["视觉模型"]
    V --> C["校验结构、证据和教学约束"]
    C -->|事务提交| D
    S -->|经授权的历史与报告| L["LangChain 对话和计划"]
    L -->|文本模型| M["MiMo 兼容接口"]
```

| 决策 | 依据与后续调整条件 |
| --- | --- |
| 同仓模块化拆分 | 保留 [应用工厂](../../app/server/__init__.py)、雪场蓝图、天气任务和管理端。`app/agent/__init__.py` 会导入路由并构造全局对象，共享模块放到独立的 `backend/coach/`，避免 FastAPI、任务进程反向依赖 Flask 上下文 |
| 基于 SQL 的任务领取 | 本地单机先用独立 SQLite 文件、WAL、短事务和一个任务进程。避免为首版引入消息中间件。需要跨主机或增加并行写入时迁移到 PostgreSQL 和私有对象存储。持续排队后再评估专用队列 |
| 任务状态由数据库负责 | 单条视频是可枚举的处理流程。LangChain 管理提示词、模型适配和结构化输出。出现人工复核、跨天中断或复杂分支后再引入 LangGraph，检查点只保存任务引用，避免重复存储历史 |
| 记忆按关系查询 | 按用户、会话、专项和报告 ID 精确检索。检索教学资料时先采用经教练审核的版本化练习库，有实际召回瓶颈后再考虑向量检索 |

### 目录和迁移来源

```text
backend/
  app/agent/routes.py          Flask 旧接口适配，移除全局姿态模型和任务字典
  coach/
    api/main.py                FastAPI 工厂、中间件、v2 路由
    services/                  上传、分析、会话、训练计划及复测用例
    domain/                    任务状态、报告、证据、练习和进阶规则
    media/                     解码、采样、姿态、质量检查、选帧
    models/                    聊天与视觉适配、能力探测、输出校验
    prompts/                   教练基础提示、任务模板和专项练习库
    storage/                   SQLAlchemy 会话工厂、仓储、私有文件存储
    worker.py                  领取任务、续租、处理和清理
  coach_migrations/            Agent 独立 Alembic 迁移
  tests/agent/                 单元、契约、回归及合成样片生成器
```

现有媒体处理位于 [media](../../coach/media/)，模型适配位于 [models](../../coach/models/)，会话与训练位于 [services](../../coach/services/)，数据库位于 [storage](../../coach/storage/)。原有模拟评价、姿态补值和仅传视频路径的逻辑已移除。

开发时在 `backend/` 分别运行现有 `python run.py`、`python -m uvicorn coach.api.main:app --port 8000` 和 `python -m coach.worker`。首次启动前需运行 `python -m coach.migrate`。将 FastAPI、Uvicorn、兼容的 multipart 解析库、SQLAlchemy 2、Alembic 和测试依赖显式锁定，在全新 Python 3.12 环境安装验证。媒体进程单独锁定 OpenCV、NumPy、MediaPipe 和解码工具。独立环境安装和回归结果见[验收记录](operations.md)。

## 2. 接口契约与兼容

新版前缀为 `/api/agent/v2`。在 Vite 和生产代理中先匹配此前缀，再匹配现有 `/api`。教练使用独立的同源 Axios 客户端，前缀为 `/api/agent/v2`。雪场请求仍使用原有 `VITE_API_BASE_URL` 配置。

### 身份与请求约定

- 同源内测允许服务端签发独立访客会话。随机标识写入 HttpOnly、SameSite Cookie，生产开启 Secure，服务端只存摘要、有效期和主体映射。写操作检查来源与 CSRF 令牌。跨设备长期档案使用已验证的账号主体。
- 旧端的 `user_id`、新端的 `conversation_id`、`analysis_id` 都不能作为身份凭据。每个查询带服务端解析的 `owner_id`。无会话返回 401，跨用户对象按 404 处理。旧端也通过相同校验，不能绕过授权。
- 成功直接返回 JSON 对象。所有创建分析、对话回合、计划和反馈的请求携带 `Idempotency-Key`。按主体、操作和键记录请求摘要，相同内容重试返回原资源，内容冲突返回 409。上传摘要包含流式文件哈希和表单字段。
- 错误统一为 `{"error":{"code":"VISION_UNAVAILABLE","message":"视频分析暂不可用","retryable":true},"request_id":"req_17"}`。不透出本机路径、上游原始异常和密钥。轮询查询成功与分析任务成功分别判断。

### 新版资源

| 方法与路径 | 关键输入 | 成功语义 |
| --- | --- | --- |
| `POST /sessions/guest` | 仅限试点，校验同源请求并限流 | 201，签发独立访客 Cookie 和 CSRF 令牌。已有有效会话时返回 200 并复用，不得每次刷新新建主体 |
| `GET /capabilities` | 当前会话 | 200，返回已验证的文字、视觉、专项、可选模型别名和上传上限，供页面控制入口 |
| `GET /conversations`、`GET /analyses`、`GET /plans` | `cursor, limit`，可按板型过滤分析与计划 | 200，仅返回当前主体的资源摘要和下一页游标，用于恢复历史和选择复测对象 |
| `POST /conversations` | 可选 `analysis_id` | 201，创建会话并绑定已授权报告。无报告也可咨询 |
| `POST /analyses` | multipart 的 `video, ski_type, skill_level, focus, camera_view, allow_cloud_frames`。可选 `stance, previous_analysis_id` | 原片安全写入、任务入库后 202，返回 `analysis_id, status, poll_after_ms`。无需再调用启动接口 |
| `GET /analyses/{id}` | 任务 ID | 200，返回 `status, stage, updated_at, poll_after_ms` 和可选的 `error, guidance, report_id, media_available` |
| `GET /analyses/{id}/report` | 任务 ID | 200，返回[报告契约](report.schema.json)定义的对象。未成功返回 409 及当前状态 |
| `GET /analyses/{id}/media` | 可选 Range | 200 或 206，鉴权后播放私有视频，媒体已过期返回 410。报告仍可读时保留时间文本 |
| `DELETE /analyses/{id}` | 任务 ID | 202，立即停止访问，撤销在途任务并排队清除媒体、报告及衍生记忆 |
| `POST /conversations/{id}/messages` | `message`，可选 `analysis_id, finding_id` | 200，返回 `message_id, response, citations, created_at`。引用需同时匹配主体和报告 |
| `GET /conversations/{id}/messages` | `cursor, limit` | 200，返回 `items, next_cursor`，按服务端序号稳定分页 |
| `DELETE /conversations/{id}/messages` | 当前会话 | 204，清除消息和会话摘要，独立报告与计划保留。页面明确说明删除范围 |
| `POST /plans`、`GET /plans/{id}` | 仅必填 `goals`，可选 `analysis_id`、`previous_plan_id` 及板型。兼容旧客户端的水平、周频率、时长参数 | 201 或 200，返回 MiMo 编写的 `days`、自测达标日 `completed_days`、来源、模型和版本。周频率和时长不再控制排课 |
| `POST /plans/{id}/check-ins` | 传当天的 `days[i].drill_id`、`attempts`、`successes`，可选 `notes`、`analysis_id` | 201，按整轮验收记录自评。之前任一日尚无达标记录时拒绝跳日打卡。复测生成新版本，保留旧计划 |

板型统一为 `ski`（双板）或 `snowboard`（单板），水平为 `beginner / intermediate / advanced / expert`。兼容层映射现有中文选项。单板站姿允许 `regular / goofy / unknown`。拍摄位置、动作意图与用户自评单独保存，不能转化成模型已确认的事实。

### 一次从上传到复测的联调顺序

1. 取得主体会话与能力列表后，上传视频和动作目标。服务端返回 `{"analysis_id":"ana_demo_01","status":"queued","poll_after_ms":2000}`。页面立即结束上传进度，切换到任务阶段。
2. 轮询至 `succeeded`，读取[样例报告](coaching.md#example)。用户点选 `obs_1`，以 `analysis_id=ana_demo_01` 创建或选定会话。
3. 提交 `{"analysis_id":"ana_demo_01","finding_id":"obs_1","message":"是不是以后都不能站起来？"}`。服务端根据发现编号关联原始证据，响应中的 `citations` 包含报告 ID、发现编号和按时间排序的帧编号。
4. 创建计划时携带同一 `analysis_id`。完成练习后，提交 `{"drill_id":"ski_transition_01","attempts":4,"successes":3,"notes":"能保持原来弯宽"}`。校验练习归属和 `0 ≤ successes ≤ attempts`。下一次上传通过 `previous_analysis_id` 关联旧报告，先判断可比性再更新计划。

### 旧接口迁移表

下表路径相对于现有 `/api/agent`。先发布兼容适配和解包修复，再切新客户端。不得把一次上传转发到两条处理链。

| Flask 旧接口 | 兼容行为 |
| --- | --- |
| `POST /video/upload`、`POST /analysis/process/{task_id}` | 旧上传保留 `uploaded` 记录，`task_id` 等于新版分析 ID。启动允许缺省配置，校验成功后仅入队一次。旧上传表单也要补授权，缺失时拒绝云处理 |
| `GET /video/status/{task_id}`、`GET /analysis/result/{task_id}` | 排队及处理中映射 `processing`，成功映射 `completed`，重拍、失败、取消映射 `error` 并提供原因。旧 `evaluation` 从有效报告派生，评分为空，前端隐藏空标签 |
| `POST /chat/message`、`GET /chat/history/{user_id}`、`POST /chat/clear/{user_id}` | 从已验证主体解析其默认会话，保留 `response`、`history` 字段，忽略外部 ID 对归属的指定。清空只影响当前会话 |
| `POST /plan/generate` | 调用计划服务，将结构化计划渲染为旧版 `plan` 文本。模型错误返回失败，禁止保存错误提示为计划 |

## 3. 视频任务的生命周期

```mermaid
stateDiagram-v2
    [*] --> uploaded : 旧版分步上传
    [*] --> queued : 新版上传并提交
    uploaded --> queued : 校验并启动
    queued --> running : 原子领取
    running --> succeeded : 报告和任务一起提交
    running --> needs_reshoot : 素材不足
    running --> queued : 暂时故障或租约过期且可重试
    running --> failed : 不可恢复或重试耗尽
    uploaded --> cancelled : 删除或过期
    queued --> cancelled : 删除
    running --> cancelled : 撤销
```

1. **接收。** 入口先校验身份、能力、限流和授权。首轮文件上限建议 50 MiB，前端、反向代理和服务端统一，另留表单开销。只允许受支持的 MP4、MOV，按实际读取字节限流。用服务端随机存储键，临时文件完成后原子落盘。失败清理暂存，定时核对无记录孤儿文件。
2. **领取。** 任务表就是首版队列，按 `next_run_at, created_at` 选取。用带原状态条件的更新领取，只处理影响行数为 1 的记录。分配 `lease_token`，建议 90 秒租约、每 20 秒独立续租。每个处理阶段开始前写入 `stage`，推理期间不持有数据库事务。
3. **处理。** 阶段依次为 `probe → sample → pose → evaluate → validate`。探测真实容器、编码、方向、时长和分辨率，首轮建议 3–60 秒、最长边 1920 像素。限制总解码像素、时间和内存。空帧、损坏、零帧率且无有效时间戳时给出具体原因。抽帧与评分规则见[教练协议](coaching.md)。
4. **完成。** 校验任务仍为 `running`、租约令牌有效且未撤销，在同一事务写报告、可检索摘要和成功状态。对 `analysis_id` 设唯一约束。只有提交后才能进入教练上下文。迟到的旧进程结果直接丢弃。
5. **恢复。** 对网络超时、429、短暂 5xx 按退避和上游 `Retry-After` 重试，建议总尝试最多 3 次。鉴权错误、未授权、坏视频和素材不足不自动重试。租约超时由巡检回收，达到上限转失败。可保证不重复落报告，外部请求可能重复计费，记录每次调用并设置预算。
6. **清理。** 解码器、姿态实例和临时帧在 `finally` 释放。进程崩溃后按租约清理过期目录。取消任务先标记撤销，再删除文件，清理失败进入重试清单。原片默认建议留存 24 小时用于复看，报告与训练记录试点留存 30 天，启用前向用户说明并允许提前删除。

| 情况 | API / 任务结果 | 前端动作 |
| --- | --- | --- |
| 超限、类型不符、参数缺失 | 413、415、422 | 标明限制或缺失字段，不创建分析任务 |
| 未授权上传帧、视觉能力未通过 | 403、503 | 保留纯文字问答入口，不外发原片或帧 |
| 无目标、遮挡过多、镜头无法判定 | `needs_reshoot`，返回 `guidance` | 给出补拍方向与范围，不显示报告和分数 |
| 模型响应格式错误、证据不匹配 | 允许一次受限修复，仍失败为 `failed` | 说明系统暂时无法完成，区分素材问题和系统问题 |
| 用户离开页面或网络中断 | 除显式删除外任务继续 | 记录任务 ID，通过状态接口恢复。前端超时不标记服务端失败 |

## 4. 持久化与上下文

Agent 使用独立 `AGENT_DATABASE_URL`，本地数据目录通过 `AGENT_MEDIA_ROOT` 指向仓库之外的私有目录。避免复用已跟踪的 `instance/app.db`。Agent 迁移由一个独立 Alembic 版本链负责，两个 HTTP 入口都不在启动时自动建表。

| 数据表 | 最少字段与约束 |
| --- | --- |
| `principals, sessions` | 主体 ID、账号或访客类型、会话摘要、有效期、撤销时间。账号与访客合并需显式确认 |
| `conversations, messages` | 所有者、会话、绑定报告、顺序号、角色、内容、回合 ID、引用、时间。唯一键为 `(conversation_id, turn_id, role)` 和 `(conversation_id, seq)` |
| `analyses` | 主体、媒体键及过期时间、授权版本与时间、板型与目标、前次分析、状态、阶段、重试次数、租约、下次执行时间、错误和删除标记。索引 `(status, next_run_at)`、`(owner_id, created_at)` |
| `reports` | 唯一分析 ID、主体、契约版本、模型与提示词版本、姿态模型版本、结构化证据与报告、质量摘要。只保存必要派生信息 |
| `profiles, plans, check_ins` | 按主体和板型保存已确认资料。计划关联来源报告、版本、目标与练习。反馈关联具体版本、练习和复测记录 |
| `request_keys` | 主体、操作、幂等键、内容摘要、处理状态、资源 ID 和过期时间。前三列联合唯一，保留时间覆盖客户端重试窗口 |

**唯一写入点。** 由会话服务统一提交一轮消息。显式加载历史传给 LangChain，移除自动追加的包装器。按会话串行处理，短事务预留回合，模型成功后一次提交用户和助手消息。失败记录请求状态，释放回合，不把错误文案写入长期历史。清空会话时递增版本，旧版本在途回复不得写回。

**上下文选择。** 当前用户问题和已选报告优先，随后装入同板型已确认资料、当前计划、最近反馈、最近若干轮与有出处的摘要。首轮建议最近 6 轮，按模型窗口再裁剪。超长时先减少旧消息，保留引用和限制。无明确绑定且存在多份报告时先请用户选择。禁止自动将全量视频、全量聊天或其他板型结论送入模型。

**删除与迁移。** 删除分析时清除媒体、证据、摘要、关联缓存及可还原已删除结论的派生内容，相关计划标为待重新评估，保留无关的手工打卡。按引用记录追踪删除范围。当前进程字典无法可靠恢复或确认归属，不批量导入共享 `default` 历史。切换前提示用户保存需要的资料。离线备份按到期策略轮换。

## 5. Vue 用户端落点

目录均相对 `frontend/snowagent-web/`。

| 位置 | 改造与交互 |
| --- | --- |
| `vite.config.ts`、`src/api/agent/index.ts` | 区分两个前缀，明确解包后返回类型。用新版 OpenAPI 生成请求类型，报告使用同一份 Schema 校验。上传、轮询和对话分别设置超时及取消信号 |
| `src/router/index.ts`、`src/views/layouts/MainLayout.vue` | 新增 `/agent/chat` 和 `/agent/reports/:analysisId`，保留视频和计划路径。使用命名路由，只有根路径默认进雪场 |
| `src/views/agent/VideoUpload.vue` | 采集板型、目标、站姿、拍摄角度和处理授权。用上传字节进度，后台仅展示真实阶段。一次请求结束后再轮询，按建议间隔退避，卸载时释放定时器、请求和对象 URL |
| `src/stores/agent.ts`、`src/views/agent/AnalysisReport.vue` | 记录任务、会话和报告关联，刷新按 ID 重取。优先显示首要问题，点击证据将播放器跳到 `t_ms / 1000`。保留“就此追问”和“加入训练计划”操作 |
| `Chat.vue`、`ResortDetail.vue` | 嵌入式与独立聊天共用会话。模型列表读取能力接口，显示真实服务名，隐藏未配置选项。显示引用、服务端时间、重试和切换报告操作 |
| `LearningPlan.vue` | 只填目标即可生成。报告或旧计划可提供板型和练习依据。按训练日展示先修能力、自测、禁止尝试条件、步骤、验收和退阶。保留文本下载、打卡和复测 |

## 6. 配置、运行与回退

- 保留 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL` 作为 MiMo 文字配置。新增显式的 `VISION_MODEL`、`VISION_BASE_URL`、`VISION_API_KEY`、`POSE_MODEL_PATH` 和 `VIDEO_ANALYSIS_ENABLED`。视觉密钥只用于核准的服务地址，未配置则关闭视觉。模型别名由服务端白名单控制。
- 教练配置已集中在 [config.py](../../coach/config.py)。本地优先使用同一份文件中的 OpenAI 兼容端点和密钥。生产采用部署环境或密钥管理，关闭 Flask 调试与调试路由，变更配置后滚动重启相关进程。
- 新增存活、就绪和任务进程心跳检查。日志记录 `request_id, analysis_id, stage, elapsed_ms, error_code`、帧数、外部调用耗时和用量。默认关闭含原始帧、完整提示、会话或凭据的日志与外部追踪。按主体限制并发、上传频率和模型费用。
- 性能基线固定机器、网络、模型和样片版本。首轮用 30 秒 720p 单人视频、单任务进程、无排队、至少 30 次有效样本。建议状态查询 P95 小于 300 ms，文件落盘到入队 P95 小于 1 秒，入队到报告 P95 小于 90 秒。另测 5 个任务并发时的排队和失败率。分别记录本地推理、云调用与每份有效报告成本，实测前不作为服务承诺。

### 发布与回退演练

1. **先扩表。** 备份现有业务库，在空 Agent 库和脱敏副本上执行升级与恢复演练。检查雪场数据未变，旧服务仍可启动。新表兼容上一发布版本。
2. **再切流。** 先上线共享模块和旧接口适配，再放行新版聊天。视频功能先向内部样本账号开放，按会话固定版本。避免用同一真实视频重复调用模型做对照。联调时检查 `/api/resort/beidahu/{weather,map,slopes}` 和管理端原有页面。
3. **发生异常。** 跨用户读取、虚构证据、错误教学造成危险或删除失效时立即关闭对应能力。新任务停止入队，按故障类型暂停领取或排空，隔离可疑报告。前端回到兼容聊天和只读历史，保留新库数据。禁止回退到固定评分逻辑或共享 `default` 历史。
4. **最后收缩。** 通过[验收矩阵](coaching.md#acceptance)并确认旧版调用量归零、在途任务已处理、上一版可恢复之后，再删除旧适配和过渡字段。记录两个仓库的版本、数据库版本、提示词版本与可用模型能力。
