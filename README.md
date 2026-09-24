# 铁路行程规划系统

## 项目介绍

“轨迹”是一款面向铁路出行的行程规划工具，提供 Web 页面和适用于小米澎湃 OS / Android 的本地安装包。它可以按日期查询 12306 实际车次，也可以使用社区静态时刻表离线规划；支持多组出发站、途经站和到达站，以及直达或最多 3 次换乘、时间区间、车次类型和换乘时长筛选，最终以时间线形式展示候选行程。

项目采用本地优先的设计：路线计算在运行服务的设备上完成，12306 查询仅进行有界、只读的数据获取，不包含登录、购票或抢票功能。核心规划器、命令行、Web UI 与 Android 应用共用同一套数据模型和搜索逻辑。完整方案与设计决策见 [DESIGN.md](DESIGN.md)。

## Acknowledgment / 致谢

感谢以下网站、社区项目和开源软件为本项目提供数据或基础能力：

- [中国铁路 12306](https://www.12306.cn/) 提供公开的铁路车次查询页面；本项目仅以低频、只读方式按需查询。
- [`wensimehrp/chinese-railway-gtfs`](https://github.com/wensimehrp/chinese-railway-gtfs) 社区项目维护的中国铁路 GTFS 静态时刻数据，为离线规划提供数据基础。
- [`pypinyin`](https://github.com/mozillazg/python-pinyin) 为城市与车站的拼音排序和搜索提供支持。
- [Chaquopy](https://chaquo.com/chaquopy/) 让 Android 应用能够复用 Python 路线规划与数据处理代码。

本项目是独立开发的非官方工具，与中国铁路 12306 不存在隶属、授权或合作关系。查询与规划结果仅供出行参考，请以 12306 和车站公告为准。

## 实现概览

这是 `DESIGN.md` 中 M1–M4 的可验证实现：可以读取规范化 JSON 时刻表，也可以通过有界、只读的 12306 网页查询生成快照，再通过命令行、Web UI 或 Android 应用搜索直达及最多 3 次换乘的行程。虚构样例只保存在 `tests/fixtures` 中用于自动化测试，不会出现在 UI 数据目录。

## 环境

- Python 3.11 或更高版本
- UI 使用 `pypinyin` 生成准确的城市拼音排序键；通过项目安装命令会自动安装

## 运行

无需安装即可从仓库根目录运行：

```bash
PYTHONPATH=src python -m ticket_plan \
  --data tests/fixtures/sample_timetable.json \
  --date 2026-09-20 \
  --from 甲城站,甲城东站 \
  --to 乙城站,乙城东站 \
  --max-transfers 1
```

常用筛选：

```bash
# 仅允许 G/D 车次，首段在 08:00–12:00 发车，输出 JSON
PYTHONPATH=src python -m ticket_plan \
  --data tests/fixtures/sample_timetable.json \
  --date 2026-09-20 \
  --from 甲城站,甲城东站 \
  --to 乙城站,乙城东站 \
  --types G,D \
  --depart-after 08:00 \
  --depart-before 12:00 \
  --json
```

时间参数可用 `HH:MM`；跨日到达限制请用完整的 `YYYY-MM-DDTHH:MM`。换乘时间参数的单位是分钟。

也可以安装为本地命令：

```bash
python -m pip install -e .
ticket-plan --help
```

## Web UI

从仓库根目录启动：

```bash
PYTHONPATH=src python -m ticket_plan.webapp
```

服务默认监听 `0.0.0.0:8765`。服务器本机可访问 [http://127.0.0.1:8765](http://127.0.0.1:8765)，外部设备使用 `http://服务器IP:8765/`。停止服务时在终端按 `Ctrl+C`。

云服务器还需要在安全组和系统防火墙中放行 TCP 8765。当前 UI 没有登录认证和 HTTPS，不应不受限制地暴露到公网；建议限制来源 IP，或放在带认证与 HTTPS 的反向代理后面。

页面自动使用服务器维护的最新社区静态数据集，并统一使用一套城市—车站选择器：

1. 页面显示当前快照的采集时间，不提供数据集选择；乘车日期可选择本地今天至今天 +14 天，默认当天。
2. 在右侧候选行程区域顶部的出发/到达选择器中搜索并勾选车站。搜索支持城市和车站的中文、全拼、拼音首字母；搜索城市会列出该城市在当前数据集内的车站。
3. 已勾选车站始终置顶；界面不显示横向城市快捷按钮。
4. 时间与换乘设置始终展开。默认只搜索直达方案，可在左侧直接调整时间、换乘限制和候选枢纽。
5. 页面打开时自动加载一次 12306 车站目录；点击“自动规划”后，程序会复用仍有效的响应缓存，只补取过期或缺失的所选日期车次并立即规划。
6. “用静态数据生成”只读取服务器维护的 `community-gtfs-latest.json`，不会因用户点击而下载或更新数据；所选日期仅用于规划时映射时刻。

12306 按需同步查询所选日期，每端最多选择 8 个车站；候选换乘枢纽可使用官方目录搜索少量候选城市或车站。允许换乘时，静态推荐、用户选择和途经组车站先去重取并集，再按静态候选行程质量统一排序，只查询全体候选中最优的至多 5 个站，避免候选集合过大。本地 JSON、社区 GTFS 和 12306 快照都复用同一套站点选择 UI。

页面最多保留 50 条候选行程。右上角可以选择按“出发时间”“行程耗时”或“换乘次数”排序，并分别选择升序或降序；按换乘次数排序时，同一换乘次数内按出发时间升序排列。切换排序不会重新请求后端。

候选行程流程图使用蓝色表示出发站、红色表示到达站、金色表示途径站、绿色表示 T1、T2……换乘站。途径站恰好也是换乘站时合并为一个金绿双色节点，同时保留 A/B 与 T 标签；到达和发车时刻按顺序显示，候车分钟数放在对应换乘节点下方。

首次实时自动规划可能需要数分钟，因为程序需要逐车次读取经停站并遵守请求间隔。开始查询时，程序会根据最新静态时刻表中可能命中的车次数量估算首次查询分钟数，并按每次请求 2 秒的保守预算计算，以“分、秒”持续显示实际搜索时间；估算只用于提示，12306 的响应速度和限流仍可能造成偏差。相同区间的车次列表缓存 30 分钟，完整经停站缓存 6 小时。乘车日期早于服务器当天的 12306 响应和 `live-*.json` 快照，会在跨日后的首次页面访问或同步时自动清理。若 12306 限流、超时或返回登录页，页面会显示数据源错误，不会用虚构数据替代。

服务器启动后会立即从
[`wensimehrp/chinese-railway-gtfs`](https://github.com/wensimehrp/chinese-railway-gtfs)
的最新 GitHub Release 下载并规范化 GTFS，此后每 12 小时检查更新。规范数据始终原子写入唯一的 `data/community-gtfs-latest.json`，不按日期复制。用户访问和静态规划不会触发 GitHub 请求；选择不同日期时，规划器只在内存中平移整套时刻并保留跨日关系。该来源声明每周更新，不包含余票，时刻也不等于12306的实时查询结果。

上游仓库目前没有可见的数据许可证，且没有公开时刻数据的具体上游。因此程序仅将它作为服务器管理的可选静态来源。原始 ZIP 缓存在 `data/.cache/gtfs`，生成的
`data/community-gtfs-latest.json` 已被 `.gitignore` 排除，不随本项目提交或分发。公开、商业使用或
再分发前，请自行向数据维护者确认授权。

如果已经执行过 `python -m pip install -e .`，也可以使用：

```bash
ticket-plan-web
```

常用参数：

```bash
ticket-plan-web \
  --data-dir data \
  --host 0.0.0.0 \
  --port 8765 \
  --no-browser
```

UI 会优先选择服务器维护的 `community-gtfs-latest.json` 时刻表；同步 12306 后会立即使用新的实时快照，点击静态规划时再切回唯一的静态快照。命令行默认监听所有网络接口；如需恢复仅本机访问，请传入 `--host 127.0.0.1`。程序只允许向数据目录写入规范化的实际车次快照，不提供登录或购票接口。下文独立的 `ticket-plan-sync` 命令仍可用于脚本化同步。

## 测试

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

## 小米澎湃 OS / Android 安装包

已构建的个人侧载包位于 `dist/ticket-plan-hyperos-arm64-v0.9.4-debug.apk`，适用于 Android 7.0（API 24）及以上的 64 位 ARM 手机。应用申请联网权限以及后台规划所需的前台服务、通知权限，所有时刻数据和规划缓存都保存在应用私有目录；首次启动可直接使用 APK 内置的当前静态数据，界面会随系统深色模式自动切换。

手机端默认开启“允许后台静默搜索”：从应用内开始自动规划后，可以切换到其他应用，低打扰的前台服务会维持本次查询；进行中的通知以本次启动时间加预计耗时显示 24 小时制的“预计 HH:mm 完成”，跨越午夜也只显示钟点。规划成功时原通知更新为方案数量，规划失败时更新为简短原因，点击终态通知均可回到应用。Android 13 及以上首次使用时需要允许通知。强制停止应用、清除后台进程或关闭通知权限时，无法保证继续查询或弹出完成提醒。

将 APK 传到手机后点击安装。如果澎湃 OS 阻止安装，请只为当前文件管理器或浏览器临时允许“安装未知应用”。这是 debug 签名的个人安装包，不需要应用商店或小米开发者账号。安装后打开“轨迹”即可；联网时可查询 12306 并检查 GitHub 静态数据更新，断网时仍可使用内置静态时刻表。

APK 的 SHA-256 保存在同目录的 `.sha256` 文件中。Android 工程和离线重建说明见 `android/README.md`。

## 同步 12306 数据（实验性）

12306 网页接口没有公开的版本稳定性承诺，因此实时适配器和规划器相互隔离。同步命令只执行 GET 查询，不登录、不处理验证码，也不包含购票能力。

```bash
PYTHONPATH=src python -m ticket_plan.sync_cli \
  --date 2026-09-21 \
  --from 北京 \
  --to 上海 \
  --output data/beijing-shanghai.json
```

若希望搜索换乘方案，需要显式给出少量候选枢纽：

```bash
PYTHONPATH=src python -m ticket_plan.sync_cli \
  --date 2026-09-21 \
  --from 甲城 \
  --to 乙城 \
  --via 中转城,另一枢纽 \
  --output data/query.json
```

同步结果的 `metadata` 会记录数据时间、是否来自缓存、是否使用过期缓存，以及城市对应的车站集合。默认最小请求间隔为 1 秒，最多展开 24 个站点对；网络失败时可回退到通过结构校验的旧缓存。可以使用 `--no-stale-cache` 禁止回退。

同步完成后将输出文件传给普通规划命令。城市对应的具体车站名可查看输出文件中的 `metadata.origin_stations` 和 `metadata.destination_stations`：

```bash
PYTHONPATH=src python -m ticket_plan \
  --data data/beijing-shanghai.json \
  --date 2026-09-21 \
  --from 北京,北京南,北京西 \
  --to 上海,上海虹桥 \
  --max-transfers 1
```

实时查询可能因官方接口变化、限流或临时网络故障而失败。错误页和登录页会被识别为数据源错误，不会显示成“没有车次”。查询结果仅供参考，准确信息以铁路车站公告为准。

## 导入社区静态 GTFS

从固定 GitHub 来源下载最新发布并转换：

```bash
PYTHONPATH=src python -m ticket_plan.gtfs_cli \
  --latest \
  --date 2026-09-20 \
  --output data/community-gtfs-20260920.json
```

也可以导入用户已有的标准 GTFS ZIP，不触发网络请求：

```bash
PYTHONPATH=src python -m ticket_plan.gtfs_cli \
  --input /path/to/output_gtfs.zip \
  --date 2026-09-20 \
  --output data/community-gtfs-20260920.json
```

安装项目后对应命令为 `ticket-plan-import-gtfs`。导入器会校验 ZIP 路径和大小、应用
`calendar.txt` / `calendar_dates.txt`、处理 `24:00:00` 以上的跨日时刻、过滤 `*(全线)`
合成车次，并在 JSON `metadata` 中记录来源、SHA-256、发布日期/下载时间、缓存状态和许可提示。
下载失败时只有已通过结构校验的本地缓存才会被复用，不会回退到虚构样例。

## 数据格式

规范格式、算法、阶段计划和验收标准见 [DESIGN.md](DESIGN.md)。接入实时数据时应实现新的 Provider，核心规划器无需修改。
