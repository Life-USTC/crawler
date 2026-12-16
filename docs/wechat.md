# 微信公众号归档

每个公众号使用独立的 `wechat-数字` 来源，平台分组为「微信公众号」。[目录](../config/wechat.csv) 中的 `MP_WXS_` 编号是稳定标识。`aliases` 用竖线分隔，支持旧名称和学生组织的简称。名称可能变更，添加账号前要核实编号。两个账号的别名相同时请指定编号。

## 在本地检查历史数据

在仓库根目录运行下列命令。默认写入 `data/wechat.sqlite`，可给每条命令加上相同的 `--data-dir` 选择独立目录。只读输入文件，请使用有权处理和发布的公开资料。导入前可复制一份包含最新 WAL 的一致性快照。

```sh
uv run ustc-crawler wechat register --input config/wechat.csv
uv run ustc-crawler wechat import --input /path/to/wechatmp.sqlite --mode backfill --limit 200
uv run ustc-crawler wechat import --input /path/to/wechatmp.sqlite --mode backfill
uv run ustc-crawler wechat import --input /path/to/wechatmp.sqlite --mode incremental
uv run ustc-crawler wechat status --source ustclug
uv run ustc-crawler wechat serve --port 8766
```

- `import` 支持 wechatmp、[We-MP-RSS](https://github.com/rachelos/we-mp-rss) 和 [WeWe RSS](https://github.com/cooderl/wewe-rss) 的 SQLite 结构。只读取账号和文章涉及的字段。可用重复的 `--source` 限定文章范围。
- 历史扫描按各账号的记录键续传。每批最多 200 条，数据和进度一起提交。首次扫描开始时记录增量下界，后续增量按上游的记录更新时间、记录键排序，重读时间边界。归档文件路径变化会建立新进度。重新导入更旧的快照、补漏或上游没有可靠的更新时间时，对指定账号使用 `--mode backfill --restart`。
- [本地目录](http://127.0.0.1:8766/) 只监听 IPv4 回环地址。可查看账号、翻页、订阅 RSS 或选择公开导出文件。微信官方登录和本地导入相互独立。程序不会接收微信登录状态。浏览和导入均不联网发布。在可写的本地预览目录与生产目录间保持隔离。
- 缺少正文时保留标题、可用摘要、作者、封面和原文链接。图集保留原始图片顺序和文字说明。每条记录只保留原文定位所需的字段，长短链接按账号、消息号与篇序合并。已知删除不因以后出现的旧副本恢复。付费、审核中和限制访问的内容不会进入公开列表。
- wechatmp 归档里，纯文字消息（`item_show_type=10`）的 `content` 可补回换行和文内的微信文章链接。普通图文列表的 `digest` 只用作摘要。旧库升级后可对原文件运行一次 `import --mode backfill --restart` 重扫，按下文入队和对账。需要中断续传时去掉 `--restart`。
- 微信原始归档中的公开合集名会按原顺序去重，显示在文章「栏目」中。没有合集的文章仍显示「微信公众号」。本地 RSS 为每个合集输出一个带来源标记的 `category`，重新导入时忽略其他订阅服务的通用分类。
- 旧版 `wechat.sqlite` 可继续只读使用。首次写入会在一个事务中升级为第 2 版，保留已有进度和交付记录。先备份数据库，再对原 wechatmp 文件运行一次 `import --mode backfill --restart` 补齐旧文章的合集。中断后去掉 `--restart` 续传，完成后按下文入队和对账。
- `status` 逐号输出时间范围、可发布数、文字正文、图集、图片位置、封面、摘要、撤回和受限数量。`complete` 仅表示本次输入已扫描到边界。账号可能缺少历史，空账号不会伪造首篇文章。

旧微信列表会给部分纯文字短帖返回一段与正文相同的长标题。导入时从原文首行或首句提取短标题，保留独立标题和完整正文。

### 接入 We-MP-RSS 的新文和后补正文

优先使用经授权的只读 SQLite 快照。先在订阅服务中核实账号编号、最近一篇已知文章和实际正文覆盖，确认上游能持续更新。登录与续期由上游运营者在原服务完成。只需提供含 `feeds` 和 `articles` 的数据快照，建议只导出这两张表中所需的文章和账号字段。将新快照原子替换到同一路径，避免运行中读到不完整文件。

```sh
uv run ustc-crawler wechat register --input config/wechat.csv --data-dir ./preview
uv run ustc-crawler wechat import --source ustclug --input ./imports/articles.sqlite --mode backfill --data-dir ./preview
uv run ustc-crawler wechat import --source ustclug --input ./imports/articles.sqlite --mode incremental --recheck 50 --data-dir ./preview
uv run ustc-crawler wechat status --source ustclug --data-dir ./preview
```

We-MP-RSS [补写正文时](https://github.com/rachelos/we-mp-rss/blob/main/core/article_content.py)可能不更新列表时间戳。增量先处理新记录，再用独立进度按每个账号的文章 ID 轮流复查。每轮固定结束位置，读完后下一次从头开始。这样旧文、延迟正文和明确删除都有机会被重新检查。手动 `import` 默认只读增量，`--recheck` 可选 0 到 1000，且只对 We-MP-RSS 的增量导入生效。需要立即补齐全部现有正文时用 `--mode backfill --restart`。

复查会优先采纳 `content_html`，没有时读取 `content`。精选汇总不作为公众号。等待中、失败和抓取中（3、5、6）暂缓处理，已明确删除（1000）的记录按撤回处理。保留历史微信列表中的发送时间和已有链接，校验可识别的账号、消息号和篇序。验证页、错误页和摘要不会作为正文发布。

We-MP-RSS 的微信读书最新文章模式只提供每个账号的最新一篇，文章表中的时间是采集时间。导入时根据文章键和原文短链接识别这类记录，发布时间留空，优先保留原始正文中的图片地址。已有可信发布时间的条目保留原时间。该模式无法补全往期列表，也可能漏掉两轮之间发布的多篇文章。

微信读书文章编号用 `~` 表示微信短链接中的下划线。仅在账号和文章编号均匹配的微信读书记录中修正这个差异。旧微信长链接仍保留必要的文章标识和签名，不能从编号推算短链接。

核对 `refresh` 的 `inserted`、`updated` 和 `queued`，再用 `status` 对比各账号的最新时间和正文数量。`scanned` 是访问行次，其中 `rechecked` 是复查行次，`deferred` 是暂缓行次。新旧窗口可能重叠，部分复查尚未走完不影响新文增量完成。上游中断时检查其最近成功更新时间和授权状态，恢复后先导出新快照，再复核停更期间的文章。没有报错或没有新文章都不能证明上游仍在更新。

### 文件和公开 RSS

```sh
uv run ustc-crawler wechat load --source ustclug --input /path/to/public.html
uv run ustc-crawler wechat fetch --source ustclug --provider we-mp-rss \
  --base-url https://rss.example.org --mode backfill --page-size 20 --max-pages 5
uv run ustc-crawler wechat fetch --source ustclug --provider we-mp-rss \
  --base-url https://rss.example.org --mode incremental
```

`load` 和本地页面均支持单个账号的 .html、.htm、.xml、.rss、.csv 文件，最大 12 MiB。保存的公开文章 HTML 须有微信原文链接、账号名称、发布时间和可读的正文节点。CSV 使用 UTF-8，必填列为 `id,url,title,published`，可选列为 `updated,author,summary,cover,body`。每行 `id` 都应与所选账号的完整 `MP_WXS_` 编号相同。时间可用带时区的 ISO 8601 或 Unix 秒数，无时区日期按上海时间解析。已核实账号和原文链接但缺少发布时间时，可在 `published` 明确填写 `unknown`，留空仍会报错。此类记录不使用采集时间代替发布时间，后续导入带日期的原文可补齐时间。单个文件整批校验，失败不提交。

[wechat-feeds 的历史快照](https://github.com/hellodword/wechat-feeds/tree/715464a3d50e41ad15072a4e133bca8822e4741c)也可以按文件导入。先核对[目录](https://github.com/hellodword/wechat-feeds/blob/7c4913e5308780ecc39f3468ff7885e8eafb1626/list.csv)中的账号名和编号，再按时间从新到旧逐份加载。下面以[墨子沙龙](https://news.ustc.edu.cn/info/1056/50737.htm)为例。

```sh
uv run ustc-crawler wechat load --source MP_WXS_3264232620 --input /path/to/MzI2NDIzMjYyMA==.xml
```

导入时核对频道名称与图标地址中编码的账号编号，不请求图标。早期 RSS 和 Atom 文件只在文件名中包含账号编号，须保留仓库原始文件名，用命令行 `load` 导入。Atom 还会核对文章标识、日期与原文路径。只保留标题、微信原文链接和订阅记录的时间。该时间可能与实际发布时间有偏差，有带日期的原始记录时优先采用原始记录。文件中的重复标题不作为正文。各版本会有重叠，重复加载可按原文链接去重。该项目已停止更新，快照仅用于补历史，不要把它配入定时订阅。

本地目录和平台详情会标明「日期取自历史订阅」。导出的 RSS 在这些条目上保留 `timeSource` 扩展字段（命名空间 `https://github.com/Life-USTC/crawler/wechat`，值为 `wechat-feeds`）。同一频道可包含多种时间来源。再次导入文件或通过本地订阅读取时，带标记的记录仍按历史快照处理。取得带日期的原始记录后，改用原始时间并移除标记。

| 订阅实例 | 路径 | 翻页 |
| --- | --- | --- |
| `we-mp-rss` | `/feed/MP_WXS_数字.rss` | `limit` 和从零开始的 `offset` |
| `wewe-rss` | `/feeds/MP_WXS_数字.rss` | `limit` 和从一开始的 `page` |

本地目录也提供这两种 RSS 读法。请使用已获许可、返回账号名和微信原文链接的实例。只读 RSS，遵守 robots 规则，使用 HTTPS 或本机 HTTP。不会调用登录、更新或抓取全文的接口。单页失败时下次从该页重试。重复页、身份不符和拒绝访问均报告错误。遇到限流、服务故障或访问限制时停止本轮对该服务的请求。

默认每次每个账号最多读五页，`complete=false` 时继续运行同一命令。历史扫描到空页才结束。增量完成后再运行从首页开始，连续两页均无变化或读到空页时结束。服务端缩小分页、历史排序变化或插删旧记录可能造成缺口。用 `--restart` 重扫对应模式，核对最早记录。RSS 未出现的条目不会被自动判定为删除。

### 校内转载

```sh
uv run ustc-crawler wechat campus --input config/wechat.csv --mode backfill
uv run ustc-crawler wechat campus --input config/wechat.csv --mode incremental
```

`campus` 只查看已抓取的公开页面及对应的 `pages/<sha256>.html`。可用 `--db` 指定相邻的爬虫 SQLite。仅处理目录中该账号的 `campus_hosts`，跳过重定向、非公开页面和访问失败的页面。新增引用需要原文长链接的公众号编号匹配，且能提取可信标题。短链接仅凭所在域名不能确定账号。补正文需要有明确标注的转载链接，或已知账号、标题和原文日期唯一匹配。保留校内出处，缺失微信发布时间时留空。

## 交付与对账

```sh
uv run ustc-crawler wechat enqueue --source ustclug --limit 3
uv run ustc-crawler wechat enqueue
uv run ustc-crawler sync --server https://your-server.example.org
uv run ustc-crawler wechat reconcile
```

`enqueue` 沿用 [现有同步流程](../README.md#定时同步与修复)，实际发布仍由配置好的唯一写入器执行。隔离验证时使用独立数据库、数据目录和本地服务。请勿把演练 outbox 用于生产。入队前检查账号和授权范围。之前已经入队的文章出现撤回或访问限制时发送撤回事件。首次归档即不可用的条目留在本地。

演练时，`wechat` 子命令会从 `--data-dir` 推导默认的投递库，顶层 `sync` 的 `--db` 和 `--data-dir` 则各有默认值。请同时指定两者。下例使用测试实例的写入配置，`preview` 指向已完成隔离导入的数据目录，`preview_server` 指向本地测试服务。

```sh
uv run ustc-crawler wechat enqueue --data-dir "${preview:?}"
uv run ustc-crawler sync --db "${preview:?}/crawler.sqlite" --data-dir "$preview" --server "${preview_server:?}"
uv run ustc-crawler wechat reconcile --data-dir "$preview"
```

队列提交后才更新本地交付标记。后续编辑的版本标识包含它所替换的交付事件。文章加入合集后又移出，即使内容恢复原样，也需要一次新的确认。中断重试仍复用同一事件。重建 outbox 后，使用 `enqueue --replay` 对照同一归档恢复。

同步响应按批次保存在 `sync_batches.response_json`，可从 `sync_outbox.batch_id` 回查。`reconcile` 只检查当前版本，列出期望、撤回、已确认、待发送、失败和缺失的数量。缺失时检查是否已入队，待发送时由原写入器继续同步。失败时先核实批次错误和对象校验值。只有本地对象问题已修复后才使用 `sync-requeue-failed`。未全部确认时对账返回 2。最后按 `/api/publications/sources` 与 `/api/publications?organizationLevel=wechat&source=wechat-数字` 核对公开可见数量和最近一篇的原文链接。

## 接入已有增量流程

生产目录只有在存在 `data/wechat-refresh.json` 时才启用这个输入。路径相对配置文件解析，下面是一个按需删减的例子。

```json
{
  "catalog": "../config/wechat.csv",
  "publish_catalog": true,
  "archives": ["../imports/wechatmp.sqlite"],
  "recheck_per_account": 50,
  "campus": true,
  "feeds": [
    {
      "provider": "we-mp-rss",
      "base_url": "https://rss.example.org",
      "sources": ["ustclug"],
      "page_size": 20,
      "max_pages": 5
    }
  ]
}
```

只配置实际可用的输入，不要把密钥、登录链接或私人会话放进配置。可省略任一类输入，至少保留一个。首次启用前先完成历史扫描、增量复核和独立的同步演练。

将核实后的 We-MP-RSS 快照路径加入 `archives` 后，`refresh` 默认每次额外复查每个账号 50 条历史记录，设 `recheck_per_account` 为 0 可停用。此选项不影响其他数据库和 RSS。只能提供订阅时需保留微信原文链接，并确认 RSS 中实际包含 `content:encoded`。WeWe RSS 的数据库通常只有列表字段，全文取决于输出的订阅内容。两种 RSS 都可能漏掉深页的变化，补历史时须主动重扫。

`publish_catalog` 默认关闭。开启后，常规 `sync` 会在新批次中附带目录里尚未登记或已更名的账号。写入器会先处理已保存的批次，再按剩余空间添加账号。批次需要至少一篇实际待交付的文章，可以来自其他来源。没有待交付文章时，目录变更等待下次同步。修复用的 `--missing-only` 不附加目录。移除 CSV 条目不会删除线上来源。

在 [crawler 的账号目录](../config/wechat.csv) 维护已核实的公众号。改名时保留编号，在 `aliases` 添加旧名。先等旧批次交付完成，再更新目录。可在 [Server 的来源目录](https://life-ustc.tiankaima.dev/news/sources#level-wechat) 核对名称、收录篇数和可用的订阅链接。文章回执只反映文章交付情况，空账号及名称变更请单独核对 `/api/publications/sources`。

- `wechat refresh` 读取这些输入并将目录允许的变更加入本地 outbox。可用 `--config` 手动选择配置。
- 配置存在时，常规 `crawl --incremental` 在同一个数据目录中调用此流程。单来源、补充来源、非增量抓取和指向其他数据库的任务都跳过。现有 `sync` 继续负责投递。
- 每个输入独立记录进度。失败保留已提交的页，其他输入仍能继续。来源错误返回 2，不会阻止既有队列的后续同步。上游停止更新时，增量扫描只能发现现有输入中的变化。
