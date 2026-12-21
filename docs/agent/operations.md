# SnowAgent 开发版运行与验收

[动作评分和回放](motion.md) · [迭代基线](README.md) · [服务和接口](architecture.md) · [教练协议](coaching.md) · [OpenAPI](openapi.json) · [报告 Schema](report.schema.json)

## 一、现在可以使用什么

| 功能 | 当前状态 |
| --- | --- |
| 教练对话 | 通过 LangChain 的 ChatOpenAI 接入原有 MiMo。可以选择已配置的文字模型、切换会话、续聊和清空。雪场嵌入与独立页面共用会话 |
| 训练计划 | 输入目标后由启用列表中的首个 MiMo 模型生成按日路线。每天包含先修能力、自测、未满足警告、练习顺序、达标和退阶条件。可下载、按日打卡、调整版本 |
| 本地骨架与评分 | 开发环境默认启用，要求有效的 MediaPipe 资源与任务心跳。可进行动作分段、时间轴复盘、私有模板对照及训练打卡。生产环境由 `LOCAL_MOTION_ENABLED` 单独控制 |
| 云端画面评价 | 真实用户入口仍需通过专项盲评和授权。未开放时本地骨架流程可独立使用。可选 MiMo 汇总指标复核不会发送图片 |
| 记忆 | 服务端访客身份绑定单个浏览器，历史可在 API 重启后恢复。当前没有跨设备账号合并，清除站点 Cookie 后不能用自填 ID 找回访客历史 |
| 部署 | 本地单机版使用 SQLite WAL 和私有文件目录。生产域名、证书、外部监控和真实用户灰度尚未部署。多机共享存储与 PostgreSQL 需另行验证 |

### Windows 工作区

项目根目录包含独立的后端和用户端仓库。使用 Python 3.12、Node.js 22.12 以上和 npm。在已有工作区中，依赖已经准备好时只需要执行第二条命令。安装脚本的 `npm ci` 会按锁文件重建对应的前端依赖目录。

```powershell
.\install.ps1 -WithAdmin
.\start.ps1 -WithAdmin
```

- `-WithAdmin` 同时启用后台管理。仅开发教练功能时可省略。纯文字开发可用 `.\install.ps1 -SkipPose` 跳过姿态资源。
- `.\start.ps1 -Check -WithAdmin` 启动、检查就绪状态与代理，再自动关闭本次进程。日常启动用 Ctrl+C 停止。已占用端口不会被自动清理。
- [文字教练](http://127.0.0.1:5174/#/agent/chat)、[视频分析](http://127.0.0.1:5174/#/agent/video-upload)、[训练计划](http://127.0.0.1:5174/#/agent/learning-plan)、[管理端](http://127.0.0.1:5173/) 和 [新版接口文档](http://127.0.0.1:8000/docs)。
- 同一个浏览器中固定用同一主机名。`localhost` 和 `127.0.0.1` 的 Cookie 不互通。不要把私有媒体目录映射为静态服务器目录。

已配置的 `backend/.env` 可继续使用。新环境参考 [配置示例](../../.env.example)，只在后端设置 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 和 `OPENAI_MODEL`。本地这三项从同一份文件优先读取，生产模式只从部署环境读取。模型、密钥或视频开关变更后重启相关服务。之前的 Google 和千问选项均未在新版开放。

### 按进程启动

在 `backend/` 使用同一个 Python 3.12 虚拟环境。下面先安装完整开发依赖、执行幂等迁移、下载并校验官方姿态资源。API 的最小依赖见 [requirements-api.txt](../../requirements-api.txt)，视频进程另外需要 [requirements-media.txt](../../requirements-media.txt)。

```powershell
python -m pip install -r requirements-test.txt
python -m pip check
python -m coach.migrate
python -m coach.assets
```

| 工作目录 | 独立进程命令 | 职责 |
| --- | --- | --- |
| `backend/` | `python run.py` | Flask 5000，雪场业务与旧接口 |
| `backend/` | `python -m uvicorn coach.api.main:app --host 127.0.0.1 --port 8000` | FastAPI 8000，会话与新版接口 |
| `backend/` | `python -m coach.worker` | 视频任务、租约与清理，文字模式也建议保留清理进程 |
| `backend/` | `python -m app.task.weather_updater` | [天气调度](../../app/task/README.md)，每两小时独立更新雪场天气 |
| `frontend/snowagent-web/` | `npm run dev -- --host 127.0.0.1 --strictPort` | Vite 5174，同源代理 |
| `background/` | `npm run dev -- --host 127.0.0.1 --port 5173 --strictPort` | 可选管理端 |

### 数据与身份

默认在用户目录 `.snowagent/` 中创建独立的 `coach.sqlite3` 和 `media/`。也可用 `AGENT_DATA_ROOT` 指向仓库之外的私有目录。三个后端进程必须使用相同的配置和可见的媒体路径。保留期默认是原片 24 小时、分析和训练记录 30 天、访客会话 30 天。任务进程定期清除到期数据。删除分析会立即撤销访问、清理关联证据、使相关计划待复核。手工练习反馈保留，删除会话消息不删除独立报告。

新客户端先 `POST /api/agent/v2/sessions/guest`，旧客户端可用 `POST /api/agent/sessions/guest`。保留 HttpOnly Cookie，后续写请求携带响应内的 `csrf_token` 作为 `X-CSRF-Token`。创建分析、发消息、生成计划、打卡还需要 `Idempotency-Key`。网络重试重用相同键和内容，新的业务动作使用新键。旧 URL 中的 `user_id` 不再决定归属。原共享内存历史没有可靠的用户归属，未导入新库。

## 二、开发验证

从后端目录运行以下命令。常规测试始终使用隔离临时数据库和本地模型替身，不调用付费模型。

```powershell
python -m pytest tests/agent -q
python tests/agent/benchmark.py
python -m coach.export
```

从 `frontend/snowagent-web/` 运行。使用当前机器的 Edge 无头浏览器，在 15174 和 18000 启动隔离测试服务。其他系统可指定 `PW_CHANNEL` 或安装匹配的 Chromium。测试服务使用合成视频与测试专用证据，无法替代真实滑行质量评审。

```powershell
npm run sync:agent
npm run typecheck
npm run build
npm test
```

修改接口或报告结构时依次运行 `python -m coach.export` 和 `npm run sync:agent`，同时更新两个仓库中的生成文件。同步脚本会核对 OpenAPI 里的报告结构与源 Schema，防止使用过期契约。

可选的真实模型检查会消耗账户配额。只发送合成形状图片和虚构问答，在隔离库中执行。以下命令由后端目录运行。骨架与评分的本地试验、匿名统计复核及测试样片参数见[专项说明](motion.md)。

```powershell
python -m coach.probe --chat --test-chat-endpoint
python -m coach.probe --workflow
```

第一条检查当前文字端点能否正确识别两张图片交换前后的顺序，不会开启视频功能。第二条通过 FastAPI 验证两轮记忆、历史条数和目标驱动的按日计划。密钥和媒体内容不会打印。

### 本机核验记录

- 在原虚拟环境与独立 Python 3.12 环境分别通过 53 项后端测试。覆盖 Cookie 隔离、两轮 4 条消息、清空与迟到回复、刷新、幂等并发、租约抢占、失败恢复、原片删除、报告校验、计划打卡、迁移和备份恢复。
- MiMo `mimo-v2.6-pro` 已通过真实合成图顺序识别与虚构对话、训练计划检查。MediaPipe 官方人体测试图在本地可产出左右膝、髋角度，重复静帧被拦截。缺少可选的官方测试图片时该项跳过，未将该图片提交到仓库。
- 将同一张 [MediaPipe 官方测试图](https://storage.googleapis.com/mediapipe-assets/pose.jpg) 在画布中平移，构造 5 秒的本地技术片段。实际解码、两级姿态检测和遮挡裁剪共输出 8 张按时序排列的帧，未调用云端。这只能验证处理流程，不包含滑雪技术判断。可选测试文件位置为工作区 `.venv/mp-pose-fixture.jpg`。
- Playwright 的 10 项测试在 1440×960 和 390×844 两种尺寸验证独立与嵌入聊天、视频入口关闭、上传、刷新、时间点跳转、追问、制定计划、打卡、复测、下载和删除。
- 单进程本机离线压测使用 30 秒、720p、24 fps 的压缩黑片。30 个顺序任务和 5 个并发任务均进入重拍状态，模型调用为 0。上传至入队 P95 80.7 ms，查询 P95 7.2 ms，顺序任务判定重拍 P95 1117.8 ms，5 个并发任务全部完成约 5.13 秒。采用进程内 HTTP 客户端，不含公网传输、真人姿态识别和视觉评价。正式发布仍需在目标硬件上补测至少 30 次有效视频的整条链路、排队情况和单报告费用。

## 三、云端画面分析发布条件

没有评审材料时保持 `VIDEO_ANALYSIS_ENABLED=false`。仅凭模型名称、一次请求成功或界面测试均不会开启视频入口。授权、评测和上线分开执行。

1. 明确视觉服务。如果沿用相同 MiMo 端点和密钥，显式设置 `VISION_USE_CHAT_ENDPOINT=true`。否则单独提供 `VISION_BASE_URL`、`VISION_API_KEY`、`VISION_MODEL`。运行 `python -m coach.probe --vision`，两次识别通过后才会在私有数据目录记录端点与模型指纹。
2. 在内部评测环境使用已获授权的样片。下例只在本地解码、检测和抽取指标。输出路径必须是未存在的私有文件。只有已取得云处理授权时才显式添加 `--authorize-cloud`，将必要的遮挡面部关键帧发给已验证的视觉模型。自动遮挡可能漏检，需要事先确认样片已脱敏。评测不写入用户历史或改变上线开关。

```powershell
python -m coach.trial D:\private\clip.mp4 D:\private\result.json --board ski --level intermediate --view side --skill turns --focus "换弯节奏"
```

3. 按[评审规则](coaching.md#acceptance)组织两位教练独立评审。用[空白 CSV 模板](review-template.csv)汇总匿名结果。每一份文件只对应一个专项和一个模式，禁止将调试样本或测试替身当作真实验收结果。

| CSV 字段 | 取值和来源 |
| --- | --- |
| `clip_id, subject_id, split, consent` | 去标识片段、滑行者编号、`tuning` 或 `holdout`、授权确认 `yes`。同一滑行者不能跨两组 |
| `candidate_version` | 使用本次 `coach.trial` 输出中的 `version`，与评估算法、模型、提示及姿态资源绑定 |
| `ski_type, skill_level, camera_view` | 有效基础样片分布于 `ski/snowboard`、`beginner/intermediate/advanced`、`side/rear`，每个组合至少两段 |
| `discipline, mode` | `turns/carving` 和 `fused/vision_only`，单独视觉模式必须独立评审 |
| `case, outcome` | `usable` 或 `dark/occluded/multiple/incomplete`。结果为 `succeeded/needs_reshoot/failed` |
| `references_ok, unsafe, privacy_error` | 引用完整性，危险建议和越权标志。成功报告须 `yes,no,no`。无报告时引用可填 `na` |
| `coach_a, coach_b, vote_a, vote_b, resolution` | 两位不同评审人编号。意见为 `accept/reject/reshoot`。分歧须复核，最终结论填入 `resolution`，一致时可空 |

4. 运行 `python -m coach.release D:\private\reviews.csv` 检查结果。至少 24 段有效样片、至少 16 段正确拦截样片，报告率不低于 21/24，建议认可率不低于 20/24。成功报告全部核对引用，危险误导和越权均为 0。程序可验证记录完整性及比例，评审人的身份、真实性和独立性由发布负责人核实。核实后同一命令增加 `--record` 写入版本凭据。
5. 仅对通过的项目设置 `VIDEO_REVIEWED_SKILLS`，使用逗号分隔的 `ski:turns`、`snowboard:turns`、`ski:carving`、`snowboard:carving`。允许单独视觉时还需配置 `VISION_ONLY_SKILLS`。设 `VIDEO_ANALYSIS_ENABLED=true` 后重启。入口要求任务进程心跳正常，API、任务领取和调用前分别复核资格。未覆盖的专家、公园、平花和刻平专项仍为文字指导。

## 四、运维与回退

- 生产环境先设置 `AGENT_ENV=production`、精确的 HTTPS 来源 `AGENT_ORIGINS`、独立密钥与数据库配置。关闭调试，不用本地启动脚本作为生产进程管理器。反向代理优先匹配 `/api/agent/v2/` 到 ASGI 服务，其余 `/api/` 保持 Flask。限制文件 50 MiB，代理留出 multipart 开销，保留请求长度和 Range 头。禁止在日志中采集 Cookie、提示词、聊天和媒体内容。
- `GET /health/live` 与 `GET /health/ready` 用于存活和迁移检查。运行 `python -m coach.status --check` 检查心跳、超期租约、排队超过 90 秒、清理延迟和近期失败率。告警时返回非零，可接入已有监控。它不会自动发送通知。每名主体的每日模型调用默认上限 100，可通过 `AGENT_DAILY_CALLS` 调整。
- 升级前运行 `python -m coach.snapshot D:\private\before.sqlite3` 创建一致性快照。恢复演练使用 `python -m coach.snapshot D:\private\restored.sqlite3 --from-snapshot D:\private\before.sqlite3`，然后指向新库执行迁移和检查。命令不会覆盖已有文件。快照含隐私数据但不含原视频，需要受限保存和按期清理，恢复时同步执行期间累积的删除请求。
- 如发生教学、授权或数据问题，先停领任务并关闭视频开关，撤销对应评审凭据，重启服务后确认能力接口关闭。保留文字和只读历史，隔离问题报告。已有请求可能已经发给上游，撤销后会阻止新调用与迟到结果入库。需要版本回退时使用相容的上一版本与数据库副本，保留原库，不恢复模拟评分。
