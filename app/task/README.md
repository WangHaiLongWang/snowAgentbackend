# 雪场天气定时入库

首页的 `GET /api/resort/{resort_id}/weather` 只读 Flask 雪场数据库，不调用天气网站。独立进程每个雪场两小时采集一次，先验数据再写库。用户刷新页面不会增加外站访问次数。

## 运行方式

Windows 工作区根目录首次安装用 `.\install.ps1`。以下选择一种运行方式即可。

| 操作 | 命令 |
| --- | --- |
| 启动完整开发环境，含天气进程 | `.\start.ps1` 或 `.\start.ps1 -WithAdmin` |
| 只启动天气定时进程 | `.\start.ps1 -WeatherOnly` |
| 查看最近尝试、下次执行和错误代码 | `.\start.ps1 -WeatherOnly -Check` |

使用 Python 直接运行时，进入 `backend/` 并使用项目虚拟环境。首次部署先执行迁移。

```powershell
python -m flask --app run:app db upgrade
python -m app.task.weather_updater
```

| 后端运维操作 | 命令 |
| --- | --- |
| 查看状态，不访问天气网站 | `python -m app.task.weather_updater --status` |
| 只更新到期雪场，然后退出 | `python -m app.task.weather_updater --due` |
| 立即采集一次，成功或失败后退出 | `python -m app.task.weather_updater --once` |
| 只更新北大湖 | `python -m app.task.weather_updater --once --resort beidahu` |

可重复使用 `--resort` 指定多处雪场。旧入口 `python app/task/weather_updater.py --once` 仍可用，`addWearch.py` 已改为同一任务的单次入口。单次任务有来源缺失或执行失败时返回非零。长期任务应保持进程运行，关闭开发服务时由其启动的天气进程也会停止。生产环境建议用现有进程管理器托管独立命令，工作目录为后端目录，与 Flask 使用相同的 `DATABASE_URL`。不在请求处理器、多进程 Web Worker 或调试重载钩子中启动定时器。

## 数据来源与定位

[雪场配置](../weather/catalog.py) 管理雪场 ID、经纬度、预报页面和参考海拔。时间统一按北京时间处理。

| 雪场 | ID | 当前天气的查询点 | 六日预报 |
| --- | --- | --- | --- |
| 北大湖 | `beidahu` | 43.40787 N，126.62308 E，980 m | [Snow-Forecast 山腰](https://www.snow-forecast.com/resorts/Beidahu/6day/mid) |
| 松花湖 | `songhuahu` | 43.69481 N，126.63361 E，600 m | [Snow-Forecast 山腰](https://www.snow-forecast.com/resorts/Lake-Songhua-Resort/6day/mid) |
| 可可托海 | `koktokay` | 47.17687 N，90.06643 E | [Open-Meteo](https://open-meteo.com/) 区域预报 |
| 禾木 | `hemu` | 48.549235 N，87.547051 E | [Open-Meteo](https://open-meteo.com/) 区域预报 |

四个雪场的当前温度、体感、风速风向、能见度、湿度和积雪深度使用 [Open-Meteo Forecast API](https://open-meteo.com/en/docs) 的模型估算。北大湖和可可托海以项目雪道 KML 点位中位数作为近似位置。松花湖和禾木沿用项目坐标，后续可按实际气象点校正。模型网格和人工造雪后的雪道实测值会有差异。没有可靠值的字段显示为“—”。

Snow-Forecast 页面提供山腰预报，按 `data-date`、`colspan` 及上午、下午、夜间列对齐。日最低和最高取各时段极值，新雪为时段新增降雪之和，风向取风速最大时段，湿度为时段均值。当天只发布下午与夜间时只汇总剩余时段，不补造上午预报。积雪深度、新增降雪与历史累计雪量是三种不同指标。原站不提供季节累计时 `snowfallTotal` 留空。

未在 Snow-Forecast 公开目录中核实可可托海和禾木的专页，因此使用坐标预报。已有页面改版、不可用、过期、日期错位或单位不符时，优先切换到有效的 Open-Meteo 日预报，并显示来源切换提示。两种来源都不可用时保留历史预报。服务端只使用公开页面和 API，保留原站署名与链接。商业使用前需分别核对 [Snow-Forecast 条款](https://www.snow-forecast.com/pages/terms) 及 [Open-Meteo 条款](https://open-meteo.com/en/terms) 并取得所需许可。

## 调度与数据一致性

- [调度进程](weather_updater.py) 启动后只采集首次或已到期的雪场。单个雪场下一次执行时间是本次开始时间加两小时。自动休眠唤醒或重启后只补一次，避免追补历史时段。每次手动 `--once` 都会重新计算下次时间。
- [数据库操作](../weather/store.py) 通过有条件更新领取六分钟租约。外部请求在事务外执行，有超时与有限重试。提交前复核租约，超期、重复或延迟进程不得覆盖较新的结果。每个雪场独立提交，其他雪场可继续更新。
- `current_weather` 每个雪场一条。 `weather` 按雪场和日期唯一更新，保留历史日期。 `weather_sync` 记录调度状态、最近来源、发布时间与分时数据。数据库内部时间为 UTC，API 输出 ISO 8601 北京时间。
- `ok` 表示两部分有效，`fallback` 表示主预报已切换到有效备用源，`partial` 表示仅更新一部分，`failed` 表示未写入新天气，`updating` 表示采集中。距上次入库超过两小时十五分钟或无可信来源时提示过期。数据库异常返回 503，未知雪场返回 404。已知雪场无记录时返回空字段和空预报。
- [数据库迁移](../../migrations/versions/8a31bcf09d41_weather_sync.py) 保留历史行、支持小数温度和能见度，增加两个唯一索引。正式升级前先备份。历史库已有冲突时迁移会终止，先核对重复数据再运行，不自动删除记录。
- 正常一次完整调度会发起四次 Open-Meteo 请求、两次 Snow-Forecast 请求。HTTP 页面刷新由数据库响应。若要扩展新雪场，在配置中添加 `Site`，并同步更新前端雪场导航及地图定位。仅在核实山腰预报页面后设置 `snow_slug`。

## 验证

从后端目录运行 `python -m pytest tests/weather -q`。测试使用离线构造的网页和 API 响应，覆盖跨年日期、首日缺时段、0°C、米与厘米换算、来源切换、断网保留旧数据、重启续调、幂等、租约及事务回滚。前端在 `frontend/snowagent-web` 下运行 `npm test -- tests/weather.spec.ts`。真实入库结果通过 [北大湖天气接口](http://127.0.0.1:5000/api/resort/beidahu/weather) 查看。
