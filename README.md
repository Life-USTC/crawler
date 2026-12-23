# USTC Public Site Crawler

面向中国科学技术大学公开站点的本地归档与检索工具。它不使用账号凭据、不绕过登录或访问限制，并将抓取结果保存在本地 SQLite 和内容寻址文件中。

## 能力

- 从学校主页、新闻网、职能部门和院系站点发现公开页面。
- 可断点续跑，并支持只刷新新闻列表和当前文章的增量更新。
- 解析标题、作者、发布时间、栏目、摘要、正文、图片和附件。
- 保存原始响应、结构化文章 bundle、图片源地址、媒体、附件和完整审计状态。
- 提供只读网页预览和 JSON API，区分新闻与通知。
- 对每个配置来源执行离线抽样，验证来源归属、原始文件、字段、bundle 和媒体。
- [按微信公众号回填和增量归档](docs/wechat.md)，支持历史 SQLite、公开导出、账号 RSS 和校内转载，沿用同一个发布队列。

## 项目结构

```text
config/                  来源配置
src/ustc_crawler/        抓取、解析、存储、路由和网页预览
scripts/                 质量报告、在线覆盖检查和离线抽样验证
tests/                   单元与集成测试
data/                    本地运行数据，不提交 Git
```

模块职责和数据流见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 快速开始

需要 Python 3.13 和 [uv](https://docs.astral.sh/uv/)。

已有本地归档时，更新代码后请在抓取、同步或预览前运行
`uv run ustc-crawler db-upgrade`。自定义数据库可追加 `--db 路径`。
此命令会为旧归档补建附件来源索引、同一来源内的正文查重索引、文章附件关联表和图片登记字段。
升级不会补发历史文章。只读预览不会自动升级数据库。
首次抓取会直接创建最新结构。

安装 wheel 后，可以在任意工作目录运行 `ustc-crawler db-upgrade --db 路径`。
相对路径以当前工作目录为准。迁移脚本随包安装，无需复制仓库中的 `alembic/`。
`USTC_CRAWLER_DATABASE_URL` 只供单独调用 Alembic 时使用，爬虫命令始终使用
`--db` 指定的归档，省略时使用 `data/crawler.sqlite`。

```bash
uv sync --locked
uv run ustc-crawler discover-ustc

# 小规模试跑
uv run ustc-crawler crawl \
  --config config/sources.yaml \
  --units data/discovered_units.json \
  --include-units --include-supplemental \
  --max-pages 200 --max-pages-per-source 20
```

首次完整抓取：

```bash
uv run ustc-crawler crawl \
  --config config/sources.yaml \
  --units data/discovered_units.json \
  --include-units --include-supplemental \
  --max-pages 0 --max-depth 6
```

169 个来源的增量更新：

```bash
uv run ustc-crawler crawl \
  --config config/sources.yaml \
  --units data/discovered_units.json \
  --include-units --include-supplemental \
  --incremental --max-depth 6 \
  --concurrency 12 --delay 0.5
```

`--incremental` 只刷新 seed、新闻列表/feed 和需要修复的文章页，并跳过已归档的空壳、重复页、导航页和课程资源。请求按主机限速；中断后重新执行同一命令即可续跑。

同一来源中，只有 HTTP/HTTPS 协议不同且精确 host/path/query 相同的当前公开列表，在两边均有成功、未屏蔽且正文 SHA-256 相同的存档时才合并为一次刷新。首次合并沿用 HTTP 入口的队列位置；后续合并按 HTTPS 代表的实际完成时间轮转。超过七天的 HTTP 存档会触发双地址复查，别名保留供恢复；失败、访问限制或内容摘要不同都不会被合并。

公开浅层页面含至少 5 个同站文章链接时，会作为栏目参与增量轮换，即使正文很少、索引评分较低或响应与另一栏目地址重复。旧归档按已保存链接恢复这类栏目，不提高其文章索引评分；栏目首页优先于历史分页，同优先级栏目按最久未抓取顺序轮换；登录页、访问失败和深层历史页面仍按原规则处理。

定时增量可在主来源抓取后追加
`crawl --incremental --secondary-sources 4 --max-pages-per-source 12`。
这条命令自动加载院系和补充来源，优先选择最久未检查的来源。可发布来源每 24 小时到期，
探索来源每 7 天到期并留在本地归档，每次合计最多选择四个。seed 或待抓的当前栏目到期后，
来源按上次 seed 尝试或最近一周内实际页面请求中的较晚时间排序，抓取错误也计入检查。
已检查 seed 但还有到期栏目的来源继续参与轮转，未用到请求额度的来源保留顺位。历史分页不会让来源持续到期。
在有请求上限的可发布次级来源里，若公开入口直接链接一个公开栏目，且最近两周该栏目确实链接过同站已采集的新闻或通知，
每轮可用至多六分之一的请求额度（最多两次）提前检查这类栏目。优先轮到最久未检查的栏目，
已排进当前额度的栏目沿用原顺序。入口、附件和其余队列共用原有请求上限。
已归档的公开文章若仍有符合抓取条件的附件排队，即使入口和栏目刚检查过，来源也可参与后续运行。
每轮最多给一个来源安排仅下载附件的机会，用现有请求额度分批续跑，并按最近处理附件的时间轮换。
其余来源名额继续用于发现栏目和文章。只有一个来源名额时，比较下一位轮转来源与附件续抓任务的等待时间。

## 检查与预览

```bash
# 数据统计与导出
uv run ustc-crawler stats
uv run ustc-crawler export
uv run ustc-crawler report

# 每来源离线抽样验证
uv run python scripts/validate_source_samples.py

# 只读本地预览
uv run ustc-crawler serve
```

`report` 是只读归档检查，会为每个已登记来源输出最近成功抓取时间、最近抓取尝试、最新文章及其归档时间，以及保留失败 URL 数和尝试数。失败记录是累计审计记录，不代表仍未解决。同步计数以该来源已写入 outbox 的事件数作为分母，并分列已确认、待处理和失败事件；还会输出最早待处理事件时间、最近失败时间和最近已确认事件的排队时长。此分母只衡量已排入 outbox 的事件，不包含未入队文章，也不把全部归档文章假定为可发布文章。运行命令会将 JSON 报告写入 `data/exports/source-report.json`，可通过 `--output` 指定路径。

预览默认地址为 <http://127.0.0.1:8765/>。文章详情页在正文中保留本地配图，
其余图片列在文末。「本地附件」只列出本文或来源页已成功归档、且文件仍在本地的
公开附件。点击正文中对应的链接也会直接下载本地副本。其他外部链接仍会访问原站。

主要 API：

- `/api/summary`
- `/api/news?type=news|notice`
- `/api/sources`
- `/api/article?url=...`

改进 Markdown 图片规则后可以直接从已保存的文章 `body_html` 修复数据。正文 HTML
仍作为源归档保存，修复会从它生成使用 `/api/publications/images/{sha256}` 地址的 Markdown。
`sha256` 是图片绝对源地址 UTF-8 字节的 SHA-256。归档较大时，可以用 URL 游标和条数分批修复。

```bash
uv run ustc-crawler rebuild-markdown \
  --source unit-math-ustc-edu-cn \
  --limit 1000
# 将输出的 last_url 设为 LAST_ARTICLE_URL 后继续下一页：
uv run ustc-crawler rebuild-markdown \
  --source unit-math-ustc-edu-cn \
  --after-url "$LAST_ARTICLE_URL" \
  --limit 1000
```

`rebuild-markdown --source` 只处理所选来源的已保存文章。`--limit 0` 表示不限制条数，
`--after-url` 从指定文章 URL 之后继续。修复只更新 `body_markdown` 和图片源元数据，
原始 HTML 与其他文章字段保持不变。内容相同的普通 JSON 和 HTML 文件保留原修改时间。
缺失或损坏的归档文件会重新生成，符号链接和硬链接会替换为独立文件。

每个分块批量读取附件。同一来源的同步配置在分块内只读取一次，下一分块会重新加载。
符合发布条件的文章逐篇写入本地 outbox，重复执行会复用已有的版本事件。
只用于发现链接的来源也会修复本地归档，但不会生成发布事件。

需要重新分类或抽取正文时，使用 `reindex` 应用完整解析规则。它按实际重建的文章 URL
直接入队，页面游标只用于重建。已经按新规则抓取的文章，以及已重建但未入队的文章，
可以运行 `sync-backfill` 补充同步。该命令有独立的 `--after-url` 和 `--limit`，
同样按文章 URL 排序。这三个命令的 `enqueued` 只统计本次新建的文章版本事件。
复用待发送或已确认的版本不会增加计数。

```bash
uv run ustc-crawler sync-backfill \
  --source unit-math-ustc-edu-cn \
  --chunk-size 100
```

## 同步到服务端

同步客户端使用独立服务密钥，不依赖任何个人账号或本地密钥环。服务器地址和服务密钥分别通过环境变量提供；密钥只在内存中用于发送 `X-Publication-Ingestion-Secret` 请求头，不会写入 SQLite、归档、命令参数、输出或日志：

```bash
export USTC_CRAWLER_SERVER=https://example.invalid
export USTC_CRAWLER_INGESTION_SECRET='set-this-in-the-machine-secret-store'

# 先把历史文章分块写入本地 outbox，不发起网络请求
uv run ustc-crawler sync-backfill \
  --db data/crawler.sqlite --data-dir data --chunk-size 100

# 重试并上传已持久化的不可变批次
uv run ustc-crawler sync \
  --db data/crawler.sqlite --data-dir data \
  --object-concurrency 8 \
  --batch-concurrency 1
```

批次默认最多 50 篇、单次请求上限 100 篇且正文约 2 MiB，断点重跑使用同一批次和幂等键；上传对象先从本地内容寻址 spool 校验 SHA-256/大小，再按服务端返回的请求头上传。未配置服务密钥时命令会以安全错误码退出。
若 HTML 或 Markdown 暂存文件无法读取，上传线程会先在归档数据库中查找对应文章的正文。
文章已变更或缺失时，只接受同一批次内大小和 SHA-256 均匹配的正文副本。
已读出但校验失败的文件或缺失的附件仍会导致本批次失败。

每篇文章最多包含 200 个对象，HTML 和 Markdown 正文各占一个，附件按内容哈希去重。
超过上限时会报错并停止生成该版本，避免悄悄丢失后面的附件。上传计划仍按每组最多
100 个对象请求，同一篇文章的对象可以分多组处理。

抓取和同步按内容类型分别限制大小。

| 内容 | 单个文件上限 |
| --- | ---: |
| 普通网页的默认下载大小、同步的 HTML 正文、Markdown 正文和原始页面 | 32 MiB |
| 按原始 URL 直传 R2 的正文图片 | 192 MiB |
| 经兼容 Worker 接口上传的正文图片 | 64 MiB |
| 视频附件与直接视频对象 | 32 MiB |
| 文档、压缩包、音频附件和其他直接媒体对象 | 2,147,483,647 字节 |

可在同步前检查本地超过 32 MiB 的公开文档和压缩包原件。

```bash
uv run ustc-crawler report-attachment-storage \
  --db data/crawler.sqlite --data-dir data --limit 25
```

报告校验文章所关联文件的大小和 SHA-256，按哈希统计原件大小，并列出文件缺失或校验失败的示例。
分片数表示所有原件都需上传时的估算。命令只读本地归档，输出 JSON 到标准输出。

启用大文件同步前，先确认服务端支持分片上传和相应的对象大小。启用 192 MiB 图片直传前，先部署支持相同读取上限的服务端。
大对象先写入本地临时文件并在归档、暂存和发送前校验 SHA-256 与大小。超过 32 MiB 的附件和直接媒体对象
沿用同一计划上传 URL，按 16 MiB 顺序 PUT，并校验每片的内容长度、范围、SHA-256 和服务端
返回偏移。非末片返回 HTTP 202，只有末片收到完整对象的 `linked` 回执后才完成发布。大文件下载和上传各最多并发两个对象，
每片 PUT 超时为 300 秒；普通对象继续使用原并发和 60 秒超时。

超过 32 MiB 的视频保留正文中的原站链接，其他附件仍可归档。识别到超限视频后，定时任务不会再次尝试下载。
历史本地归档也适用此规则。已确认归档的视频可以引用现有对象，缺失的视频字节不会补传。

下载超过 32 MiB 的文件时，如果整次传输重试后仍中断，且原站给出了文件长度和强 ETag
或有效的 Last-Modified，爬虫会按主机限速，改用每段最多 8 MiB 的范围请求重新下载。
每段都要收到 HTTP 206，并核对最终地址、版本标识、类型、字节范围和长度。原站拒绝访问、
忽略范围或中途更换文件时，爬虫会停止此次下载并清理临时文件。

迁移归档时请一并保留数据库、原始页面、文章、附件和暂存目录。将 `--db` 和 `--data-dir`
指向新位置后，重建、回填和重试会按内容哈希在所选目录查找文件。已入队事件保留原有路径和
批次摘要。仅变更目录不会产生新版本，原路径下的同名文件不会替代缺失的归档副本。

抓取会记录正文中的文档链接。同一文件可以归属多篇文章。公开附件下载成功时，归档会同时记录
需要更新的文章。本轮抓取结束后，每篇文章合并生成一次带附件的快照，`attachment_updates`
表示实际新增的同步事件数。正文已投递的文章保留原回执，同一轮尚未组批的旧快照由新版本取代。
抓取中断或文件校验失败时，下一轮抓取会重试未完成的更新，无需重新下载正文。校验失败会计入
`errors` 并产生 `attachment_refresh` 诊断。已改为仅发现链接的来源不会补发。

增量抓取重访已收录的旧文章时，正文中新发现的文档仍会排队下载。即使附件旁的日期早于
本站最新文章的日期，首次发现和中断续跑时也会保留下载任务。已入队、已归档或有过访问记录
的文档沿用原有状态。爬虫不会沿着旧文章的导航链接扩展抓取范围，显式指定的 `--since`、
来源和深度限制仍然生效。

公开文章正文中的 ZIP、RAR 附件和 PDF 等文档共用抓取配额，适用相同的附件大小上限。
列表、导航和站点入口中的压缩包链接不会单独触发下载。爬虫检查 ZIP 文件头和目录记录，
对单卷 RAR 4、RAR 5 检查块头校验值、长度和结束标记。超过 8192 条目录记录或文件与服务块、
空包、分卷 RAR、加密文件头及明显损坏的包会被拒绝。通过检查后原样保存文件，
不解压内容，也不验证每个压缩文件解压后的校验值。

抓取时登记的图片地址、替代文本、标题和说明随文章一起保存在数据库中。附件稍后到达时，
新版本沿用这些信息，包括从脚本提取的预览图。重新抓取正文时会替换整份图片列表。
旧归档缺少登记记录时，仍从正文 HTML 和文章 JSON 还原。显式重建 Markdown 会按正文
重新识别图片。

按新闻优先级进行限量增量抓取时，已排队和本轮新发现的正文附件共用约四分之一的
优先名额。总页数和每个来源的限制分别生效。例如每个来源限抓 12 页时，若已优先安排
2 个排队附件，本轮新发现的附件还可以优先安排 1 个。其他链接按原优先级排序。
限抓 1 页时沿用原顺序，限抓 2 至 3 页时最多提前处理 1 个附件。没有合格附件时，
全部名额仍可用于普通页面。

离线 `reindex` 会根据归档网页重新识别当前附件，移除正文不再引用的旧链接。同步时若已下载的
公开文件缺失，回填和 Markdown 重建会跳过该篇的投递并计入 `errors`，其余文章继续处理。
恢复原文件后可重试。重新抓取和离线重解析也会在保存不完整版本前报错。

同一篇文章的多个公开链接可能指向同一份文件。同步时核对每份文件的 SHA-256，
相同内容只提交一个附件对象。首个地址保存在 `sourceUrl`，其余地址与文件摘要的对应关系
保存在当前版本的 `rawMetadata.attachmentAliases`，供平台解析正文下载链接。
只有新增或移除这些对应关系时才需要更新该项，原始正文与图片不变。

部分 WebPlus 文章只在链接的 `sudyfile-attr` 中记录文件名。同步时，若归档文件名是内容摘要，
正文没有可读的链接名，且同一文件只有一个可信标题，就将它用于当前文章的下载名称。
若链接嵌套，内层链接的文字属于内层文件，外层链接仍可使用自己记录的标题。
短数字编号会附在文章标题后。文件扩展名沿用归档结果，空链接不会加入正文。

校内文档链接统一使用 HTTPS。当前地址还没有下载记录时，抓取、回填和本地预览可以复用
规范化后与该链接一致的旧 HTTP 公开文件。已有 HTTPS 记录时始终以它为准，包括下载失败
或需要登录的记录。此规则不适用于校外域名和非默认端口。

Word、Excel 和 PowerPoint 的 Office Open XML 文件按附件归档。若源站返回旧版 Office
或通用文件类型，归档时会核对链接扩展名、压缩包目录中的类型清单和主文档路径。
三者一致时使用对应的 DOCX、XLSX 或 PPTX 类型，文件内容、原始链接和已有批次保持不变。
RSS、Atom 和站点地图仍用于发现页面，XHTML 页面按网页解析。
爬虫在下载前根据原始 URL 选择大小上限。带有已知文档、压缩包或音视频扩展名的链接，
以及可识别的下载接口（如含 `fileId` 参数的 `/download`）适用附件上限。其他链接使用普通网页的默认上限。
校内下载链接跳转到无扩展名的处理程序时，可识别的二进制文档仍以文章中的原始链接关联。
下载超限时会记录 `body_size_limit`，已下载的片段不会作为附件投递。

部分下载地址在拒绝访问或登录过期时仍会返回 HTTP 200 和文档类型。抓取会把可识别的
HTML 错误页或登录表单记为 `document_error_page`。预览和新建同步事件会跳过旧归档中
的这类响应，保留原文件和已创建的批次。

所有批次共用最多 8 个对象上传工作线程，对象内容仅在工作线程开始执行时读取，并按各批次的计划顺序验证结果；可通过 `--object-concurrency` 或 `SyncOptions.object_concurrency` 调整到 1 至 64。批次默认串行投递；可通过 `--batch-concurrency` 或 `SyncOptions.batch_concurrency` 调整到 1 至 16。批次始终由协调线程串行认领并持久化，只有已认领的不可变批次并行投递；已保存的重试批次全部完成后才会认领新批次。`--max-batches` 仍按本次运行认领的批次数精确限制。

### 定时同步与修复

定时同步必须保持单一生产写入者。GitHub Actions 的 `Incremental sync` 只保留手动恢复入口，
避免两个独立 outbox 同时作为生产写入者。同步退出码 `0` 表示本轮完成，`2` 表示仍有待重试批次、未发送事件或本轮事件校验失败；受控时间预算耗尽时
workflow 记录 `124`。后两种情况会先等待写入停止，执行 WAL checkpoint 和数据库
完整性检查，再保存缓存，最后将 workflow 标为失败。命令崩溃、强制终止、取消任务或
数据库检查失败时不覆盖上一份缓存。任务摘要和诊断附件列出退出码、队列计数，以及
未能组成批次的失败事件；历史失败事件的计数本身不会让后续已完成的同步继续失败。
同步 JSON 摘要中的 `health` 反映本轮能否正常交付，`failed_backlog` 单独报告全部保留的
终态失败事件数。锁被其他进程占用时输出 `status=skipped`，timer 退出码为 `0`。
抓取的逐来源错误会显示警告，并继续同步已归档内容。
抓取日志会记录本轮 run ID、来源、去除凭据和查询参数的 URL、HTTP 状态或处理异常类型，
以及逐来源错误计数；每轮最多记录 50 条明细，超出数量会明确汇总。结构化诊断不包含响应正文、
请求头或异常原文。workflow 通过 `--failure-report diag/crawl-failures.json` 将准确的本轮结果
保留在诊断附件中，即使抓取退出码为 `2` 而同步成功也保留，不混入历史失败记录。
抓取直接请求目标公开页面，不预先获取或检查 `robots.txt`。HTTP 错误、网络错误和响应大小限制仍会记录为抓取故障。

如需暂缓归档新的大附件，在定时任务的 `crawl --incremental` 和 `sync` 两个命令中
同时设置 `USTC_CRAWLER_DEFER_NEW_LARGE_ATTACHMENTS=1`。两者也都接受
`--defer-new-large-attachments`。默认仍会归档符合条件的附件。
开启后，超过 32 MiB 且缺少当前文章已确认的同 SHA-256、同大小附件记录时，
爬取保留本地原件和文章链接，发布版本使用原站链接。已有的未发送事件或已认领批次若包含
这种附件，会保留原样并推迟发送，其他工作继续处理。摘要中的
`deferred_large_attachments`、`deferred_large_attachment_events` 和
`deferred_large_attachment_batches` 记录这些推迟项。
附件记录以定时任务使用的 outbox 中通过校验的投递回执为准。通过其他队列归档、此处缺少回执的
大附件也会暂缓，文章继续使用原站链接。
可以在解除限制后继续投递旧队列，并用 `sync-backfill` 从本地归档重新入队遗漏的附件。

旧事件不符合当前必填字段（例如 `imageSources`）时，重新入队失败批次无法重建其
内容。需要从归档文章生成当前格式事件，可手动运行：

```bash
gh workflow run incremental-sync.yml -f rebuild_markdown=true
```

普通任务预算为 60 分钟，修复任务为 300 分钟，为大数据库的检查、压缩和缓存上传
预留时间。每轮最多选择 `reindex`、`retext`、`rebuild_markdown` 中的一种；
`requeue_failed` 可与它们组合。`reindex` 和 `retext` 最多运行 90 分钟，其后历史
入队最多 10 分钟；这两种命令超时不视为安全完成，因此不保存本轮缓存。

`rebuild_markdown` 默认处理全部已保存文章，重建和同步分别最多运行 120 和 70 分钟。
大归档可用
`rebuild_limit` 限制本轮文章数，并用日志中的最后完成游标作为下一轮
`rebuild_after_url`。例如每轮处理 10,000 篇：

```bash
gh workflow run incremental-sync.yml \
  -f rebuild_markdown=true -f rebuild_limit=10000 \
  -f rebuild_after_url="$LAST_ARTICLE_URL"
```

重建的文章进入正常同步队列；部分完成或受控超时已保存的进度会留在新缓存中。
重建超时后应带游标继续剩余文章；普通同步重跑会继续处理已经入队的事件。

只补齐平台缺失文章而不改变已有文章当前版本时，使用独立修复 outbox 和
`--missing-only`。归档文章仍从主数据库读取，修复事件不会污染主同步队列：

```bash
uv run ustc-crawler sync-backfill \
  --db data/crawler.sqlite --data-dir data \
  --outbox-db data/repair.sqlite --chunk-size 100
uv run ustc-crawler sync --missing-only \
  --db data/repair.sqlite --archive-db data/crawler.sqlite --data-dir data
```

该模式要求服务端支持 `revisionPolicy: missingOnly`，应先部署服务端再运行修复。
普通增量同步不要使用这个选项。

## 本地数据

`data/` 完全排除在 Git 之外。主要内容包括：

- `crawler.sqlite`：抓取状态、页面、文章、媒体和附件关系。
- `pages/`：按响应 SHA-256 保存的原始内容。
- `articles/`：按文章 URL 哈希保存的 JSON 和正文 HTML。
- `media/`、`assets/`：去重后的图片和公开附件。
- `exports/`：JSONL、来源报告和验证报告。
- `discovered_units.json`：从官方院系目录生成的来源候选。

仓库只包含代码和静态来源配置。数据库、网页内容、备份、日志及生成报告不会被提交。

## 开发

```bash
uv run ruff check src tests scripts
uv run pytest -q
```

GitHub Actions 使用锁定依赖执行相同检查。

## 访问边界

- 只跟随配置允许域名中的 HTTP(S) 链接。
- 直接获取公开页面，不预先请求 `robots.txt`，不提交登录凭据。
- 登录门槛、403、验证码和不可访问页面只记录状态，不尝试绕过。
- PDF、Office 等公开文件作为附件归档，不冒充 HTML 文章。

### 公告图片归档

生产环境由独立的 `ustc-r2-images` 定时任务直传 R2。文章同步保持
`USTC_CRAWLER_PREWARM_IMAGES=0`，不再同时执行旧的服务端补抓。在已审核的提交上运行
`uv sync --locked --no-dev`，定时任务使用该环境的 `ustc-r2-images` 命令。
将桶级读写凭据保存在仓库外、权限为 0600 的 JSON 文件中。字段为 `account`、`bucket`、
`access_key`、`secret`。桶名为 `life-ustc-publications`。每次运行签发只允许对
`publications/images/url-sha256/` 执行 HeadObject 和 PutObject 的短期会话。任务用独立的
只读会话检查共享目标的元数据，范围为 `publications/images/sha256/` 和
`publications/media/sha256/`。启用 `--share-exact-images` 后，写入会话也可向
`publications/images/sha256/` 创建对象。

```bash
ustc-r2-images --data-dir data --credentials "$HOME/.config/life-ustc/crawler-r2.json" --limit 60 --budget 210
```

仅在生产爬虫数据目录使用。首次运行从已确认的新闻和通知事件建立图片索引，可能耗时较长。
按原始 URL 的 SHA-256 定位对象，先查 R2，再使用校验过的本地文件或从已登记的公开主机下载。
只允许同主机重定向。直传栅格图片上限为 192 MiB（含），按块下载到磁盘，校验格式后再上传。
HTTPS 下载中断时，如果原站提供固定长度、强 ETag 和字节范围支持，归档任务会在同一地址续传。
每次间隔 2 秒，每段最多 16 MiB，最多请求 12 次。响应必须为 206，长度、范围、总大小与 ETag 必须一致。
条件写入保留已有对象。每次提高直传上限时，旧的超限记录会重新进入历史队列一次，仍遵守源站冷却时间。
格式无效的 Content-Length 记为 `invalid_length`，按历史失败退避，且不随上限调整提前重试。
上传中断的文件暂存于 `data/r2-spool`，下次成功确认后删除。
`data/image-archive.sqlite` 记录进度、重试、源站冷却和最近 30 天的统计事件。
单张源站失败退避后重试，R2 错误会使本次任务失败，均不阻塞文章同步。
保留未命中时的公开读取回源，直至历史缺图核对完成。

每四个名额依次处理新来源、临时重试、到期的历史失败和新来源。批次不足四张时，
按这个顺序取前几项。某类没有可用任务时，其余队列继续使用空余名额。
新来源优先处理最近登记的图片，重试优先处理最早到期的记录。历史失败包括
`invalid_image`、`not_published`、`too_large` 和源站 HTTP 错误。

直传任务只处理带域名的来源。新发现的 IP 地址不会入队，旧索引中的 IP 记录仍然保留，
但不会请求源站、访问 R2 或占用名额。源站进入冷却期时继续处理其他来源。
如果剩余时间不足以等到下次请求，任务会提前结束本轮。

直传前会检查 JPEG 主图的帧、扫描段和结束标记，避免把只有缩略图完整的截断文件上传到 R2。
校验失败会记录为 `invalid_image`。已有的直接图片对象按大小和声明的媒体类型确认，
已有引用则校验目标的类型、大小、元数据和 ETag。直传任务不会覆盖已有对象。

#### 直传前压缩图片

按需安装编码依赖，并通过 `--compress-images` 启用压缩和 8 MiB 的新对象上限。

```bash
uv sync --locked --no-dev --extra image-compression
ustc-r2-images --data-dir data --credentials "$HOME/.config/life-ustc/crawler-r2.json" \
  --compress-images --max-origin-mib 10
```

可以逐张审核照片后传入 `--photo-approvals photo-approvals.json`。该文件是 JSON 对象，键为登记的
原始 URL 的 SHA-256，值为已审核原图文件的 SHA-256。两个摘要均匹配的单帧、不透明 RGB
JPEG 或 PNG 可使用质量 85 的 WebP。编码按 EXIF 调整方向，保留 ICC 配置，长边最多 2560 像素。
仅将已确认是照片的原图列入清单。截图、海报和二维码需要保留像素细节。

审核通过的 8 位 RGB PNG 可包含全 8 位的 `sBIT`，或使用 `sRGB` 和与其一致的标准色彩参数。
未知或冲突的色彩信息继续沿用原图。主帧结束后还有数据的 JPEG 保留原始表示，避免遗漏附带图像。

其他符合条件的 PNG 可转换为逐像素验证的无损 WebP，透明度和透明像素的颜色一并核对。
动画、多帧图、特殊颜色或布局的图片沿用原来的表示。编码输入最多 32 MiB，无损模式最多
800 万像素，照片模式最多 4000 万像素。只有能解码且比原图更小的结果才会上传。

变换后的 R2 对象沿用原始 URL 键，并记录策略、原图与存储图各自的 SHA-256、类型、大小和尺寸。
上传使用存储图的媒体类型、长度和校验和，原始归档文件保留原样。编码未产生合格结果时，8 MiB
以内的原图照常直传。超过上限时记为 `compression_limit`，清理本轮暂存文件并按历史失败规则
在 30 天后重试。已有 R2 对象继续沿用之前的版本。

自动归档从旧的 10 MiB 下载上限切换到压缩模式时，可同时加上 `--max-origin-mib 10`。
该参数限制本轮新获取或复制到暂存目录的原图，包含断线后的分段续传。输入超过上限时记为
`too_large`，沿用历史退避。已有的 R2 图片和已完成的暂存文件可按原有规则复用。
使用显式上限时保留现有超限记录的重试时间，即使本地数据库尚无记录下载上限的游标。
需要归档更大图片时，可审核原图并在单独运行中显式提高上限。

#### 复用相同图片

确认线上阅读器已发布 [共享图片读取支持](https://github.com/Life-USTC/server/pull/2759) 后，
可在 `--compress-images` 基础上添加 `--share-images`。请先在测试环境验证两个不同 URL
指向同一张照片时，两个地址均能打开且各自的公开权限仍然有效。默认不创建引用。

本地索引记录已上传的 WebP。只有原图和编码结果的 SHA-256 均一致、且远端对象的
类型、大小、元数据和单段 ETag 均匹配时，另一个 URL 才会保存 64 字节的引用。
引用只指向直接存储的图片。输出的 `shared_images` 和 `shared_bytes_saved` 分别统计本轮
新建引用数量与扣除引用正文后节省的字节数。保留被引用的对象，停用写入选项后也要继续
支持读取历史引用。索引丢失仅影响后续复用。

Server 的图片读取接口发布 `sha256-v2` 支持后，可以独立启用 `--share-exact-images`。
任务启动时会通过公开接口确认支持情况。未转换且大于 64 字节、最多 10 MiB 的栅格原图
按内容 SHA-256 存储，原 URL 对应的对象写入指向该内容的 64 字节引用。开启压缩时仍遵守
原有大小限制，产生有效转换的图片沿用压缩归档规则。已有对象保持原样。

如接受图片引用随媒体的公开状态变化，可以额外启用 `--reuse-public-image-media`。任务仅在
公开媒体接口返回完全相同的内容时复用媒体对象，否则使用按内容存储的图片对象。媒体失去最后
一个公开引用后，指向它的图片引用也无法读取，任务复查时会将其记录为 `existing_invalid` 并保留
现有引用。默认使用独立的图片对象，公开权限由原 URL 决定。

启用精确复用时，`shared_images` 统计本轮新建引用，`shared_bytes_saved` 以直接保存相同图片为
基准，扣除本轮新建的内容对象与引用正文。首次存储一个新内容会增加 64 字节。

#### 合并历史图片副本

`ustc-r2-compact` 按清单核验生产发布桶中已有的图片。命令默认只读，每组必须匹配完整的
SHA-256、字节、栅格格式和 MIME，且单张不超过 10 MiB。对象大小与 ETag 只能用于筛选。
已转码图片、特殊元数据、附件、视频和备份不参与。每份清单是一个 JSON 数组，包含 1 到
128 组，每组包含 1 到 16 个不同的源 URL 哈希。每个内容摘要在一份清单中只出现一次。

```json
[{
  "sha256": "<原始图片字节的 SHA-256>",
  "mime": "image/jpeg",
  "urls": ["<第一个完整源 URL 的 SHA-256>", "<第二个完整源 URL 的 SHA-256>"]
}]
```

使用单独的 R2 S3 配置，限制在发布桶的相应图片和媒体路径。预检需要读取权限，
替换还需写入权限。`shared` 预检和替换还需要列出图片 URL 目录。命令不需要删除权限。
按以下方式选择同一份清单的存储策略。

- `--target image` 在图片内容目录保留一份独立副本，各 URL 保留原有访问权限。
- `--target shared` 将相同的媒体对象和图片 URL 都指向独立图片副本。媒体原本不公开时，
  迁移后仍须返回不可缓存的 404。先停用所有直接复用媒体的写入，等在途任务完成。
  命令会检查是否已有 URL 指向该媒体，避免产生多级引用。迁移期间不要并行运行其他迁移，
  并避开这些媒体对象的服务端入库和重传。
- `--target media` 仅适用于明确接受媒体撤回时图片也无法读取的场景。要求媒体已公开，
  命令不会改写媒体本身。

```sh
umask 077
mkdir -m 700 recovery
uv run ustc-r2-compact --account "$ACCOUNT_ID" --profile "$PROFILE" --target image groups.json
```

确认读端已全量部署，并核对预检的 `candidate_bytes` 后，用相同参数追加
`--data-dir <归档任务数据目录> --apply recovery`。命令独占该目录内已有的 `r2-images.lock`。
ETag 无法识别只改元数据的写入，操作前还须暂停其他机器或其他目录下的写入任务。
首次运行先用一个小组。命令在写入前探测线上读取能力，
按内容摘要在私有目录中持久化原始字节、对象元数据和清单，使用条件写入并回读验证。
`net_payload_bytes_saved` 只统计本次调用产生的净载荷变化，不含元数据及本地恢复文件。

出错时命令停止，在当前组尝试恢复已替换的对象。如果写入超时，原请求可能仍在执行。
保留恢复文件，等待请求结束后再次执行回滚并核验，不能以首次回读判定恢复完成。
先排查失败原因，再使用同一清单和
恢复目录续跑；恢复上一批时将 `--apply` 换成 `--rollback`。回滚不会删除可能仍被引用的
内容对象。分批核验前保留恢复文件，并在撤回服务端读取支持前先恢复全部引用。

#### 兼容旧版的服务端归档命令

回滚前先停用直传定时任务并等待本轮结束。保留归档进度和暂存文件，避免两个任务同时写入。

服务端提供图片归档接口后，在现有定时同步任务的环境中设置
`USTC_CRAWLER_PREWARM_IMAGES=60`，或者调用 `sync --prewarm-images 60`。公告同步
完成后会从最近七日已确认同步的登记中尝试归档最多 60 张图。优先上传本地文件，缺少
文件时按限速请求服务端回源。图片归档失败只记录在 `image_archive` 摘要中。

先分来源试跑本地图，再使用生产清单补历史：

```bash
uv run ustc-crawler archive-images --source news --limit 20 --dry-run
uv run ustc-crawler archive-images --source news --limit 20
uv run ustc-crawler archive-images --inventory --limit 60 --dry-run
uv run ustc-crawler archive-images --inventory --limit 600
```

`--inventory` 分页检查当前公开版本中的图。命令共用同步锁，并在
`data/image-archive.sqlite` 记录结果与已完成页的游标。第一轮只上传可验证的本地文件。
需要补抓原图时，使用 `--inventory --restart --fetch-missing` 开始第二轮，之后去掉
`--restart` 续跑。`--origin-interval` 可设置两次回源尝试之间的最小秒数，默认 1。
网络失败会留下重试记录。带有已知源站的未发布记录也会在等待期满后回查，以补录重新公开的图片。
dry run 不会下载原图或写入 R2。
源站返回 429 时，同一源站会根据 `Retry-After` 跨批次延后回源。
缺少有效等待时间时使用 60 秒。

定时补偿可运行 `archive-images --retry-only --limit 12`，按照重试时间补抓有源站信息、
等待期已过的临时失败。它复用同步锁和源站冷却时间，读取失败队列中的图片哈希。
摘要里的 `too_large` 表示图片超出归档字节限额，`origin_http_403`、
`origin_http_404` 和 `origin_http_410` 表示源站返回的 HTTP 状态，
`invalid_image` 表示上传校验或栅格格式校验失败。

历史补抓可加 `--overlap-origins`，在保持回源起步间隔的同时，默认最多并行处理两个不同主机。
可用 `--origin-concurrency 3` 提高到三个不同主机。
遇到跨主机跳转或旧版服务端时，等待在途请求结束后串行补抓。并行请求断线时，暂缓访问同一主机。
使用 `--origin-interval 2 --origin-global-interval 1.5` 可分别设置同一主机和不同主机的起步间隔。
启用较短的全局间隔时，串行回源前后均留出完整的同主机间隔。

已归档图片较多时，可用 `--inventory-page-size 40 --limit 20` 每页检查 40 项，
单批仍最多处理 20 张待归档图片。达到上限时会从本批最后一项已处理的记录续跑。

补扫历史清单的开头时，可用 `--inventory-through <图片哈希>` 指定最后一项。
补扫按这个上界保存独立游标，和完整清单的扫描共用图片处理记录及同步锁。
