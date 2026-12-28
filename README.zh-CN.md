# Shabi

[English](README.md) · **简体中文**

Shabi 是一款自托管媒体库软件，支持 BitTorrent 下载、订阅更新和通过 Jellyfin 兼容客户端播放媒体。Shabi 由 [celeb](packages/celeb) 托管的多个 Python Actor 组成，由 Theatre 读取配置并管理它们的生命周期。媒体库界面是一个由服务端渲染的 Theatre Act，使用宿主自带的 htmx，无需单独构建前端。

## 内容来源与版权

**Shabi 项目不托管或分发盗版媒体。** 软件本身不附带电影、剧集、音乐等媒体作品，也不预设媒体订阅。内置搜索功能会查询第三方索引。你也可以自行添加订阅源、磁力链接或种子文件地址。作品出现在搜索结果或订阅源中，并不代表你已获得使用授权。

下载、播放或分享作品前，请确认你有权进行相应操作。**BitTorrent 在下载时就可能向其他节点上传文件片段**，下载完成后默认还会继续做种。获准下载并不一定意味着获准再分发。Shabi 会自动将匹配的条目加入下载队列，请在订阅前核实授权范围并检查筛选条件。

## 启动 Shabi

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 后，在工作区根目录运行以下命令。libtorrent 的原生 wheel 包需要 CPython 3.12 或 3.13，uv 会选择兼容的解释器。

```powershell
uv run python -m celeb
```

- 打开 [Releases](http://127.0.0.1:8765/?act=library)，按发布组或版本搜索。管理页可以查看各个 Actor 的状态和日志，也可以停止应用。
- 打开 [Jellyfin](http://127.0.0.1:8765/?act=jellyfin)，查看连接信息、管理本地密码或让某台播放设备退出登录。

### 配置与升级

默认读取当前目录的 [celeb.toml](celeb.toml)。也可以用 `uv run python -m celeb -c celeb.toml` 指定配置文件。配置能按名称导入 Python 模块，请只加载可信文件。在 Python 中从 `celeb.theatre` 导入 `Theatre`，调用 `Theatre.load(path)`。

- 升级旧配置时，将 `[theatre]` 下的 `name`、`tray` 和 `hosting` 移到文件开头。把每个 `[[actors]]` 改为有名称的表，例如 `[actors.rss]`，嵌套表也要带上名称，例如 `[actors.rss.scraper]`。表名是该 Actor 的默认 ID。
- 宿主、顶层和嵌套 Actor 的 `id` 必须唯一。共享实例时只定义一次，后续用字符串引用。例如，定义存储 `id = "catalogue"` 后，其他服务用 `storage = "catalogue"` 引用它。重复定义会报错并列出两处配置路径。
- 本机设置写在主配置同目录的 `celeb.override.toml`，Git 会忽略该文件。Theatre 按键递归合并表，在 `[actors.jellyfin]` 下修改字段不会影响其他服务。数组仍然整体替换。
- 默认关闭 Sentry。如需启用，可在本地覆盖文件中设置 `sentry.dsn = { env = "SHABI_SENTRY_DSN" }`，将值保存在环境变量或同目录的 `.env` 文件中，环境变量优先。启用前请检查可能发送到第三方的错误信息。不要分享本地配置、密钥或运行日志。

## 分组播放列表

在 [Releases](http://127.0.0.1:8765/?act=library) 中点击 **Play group (M3U)** 下载播放列表，或右键复制链接地址，交给 mpv 播放。例如，运行 `mpv "http://127.0.0.1:8765/act/library/groups/<group-uuid>.m3u"`，将占位符换成实际的发布组 UUID。

每次请求都会重新生成整个发布组的播放列表，不受界面筛选条件影响。每集选取可用的最高修订版，花絮等附加内容排在最后。播放列表和其中的媒体链接都依赖本地 Theatre 服务。通过该列表播放不会更新 Jellyfin 播放记录。

## Jellyfin 与 Infuse

默认配置会启动兼容 Jellyfin 的直放（Direct Play）服务，家庭成员共用一个用户配置。无需额外部署 Jellyfin 服务器、注册云账号或绑定服务器。

### 本机与局域网访问

默认只有本机可以访问管理页和 Jellyfin。请先在本机的 [Jellyfin](http://127.0.0.1:8765/?act=jellyfin) 页设置独立密码。初始密码为空，若直接开放局域网，允许的子网内任何设备都能登录。管理页还可以移除密码或撤销设备会话。

如需从其他设备播放，请将 [celeb.override.toml.example](celeb.override.toml.example) 复制为 `celeb.override.toml`。如果文件已存在，请保留原有设置，在 `[actors.jellyfin]` 下添加 `lan_interface`。取消该项的注释，填入服务器的实际私有 IPv4 地址和网络前缀，再重启 Shabi。删除该行并重启即可恢复为仅本机访问。请勿将本地配置和 `.shabi` 目录打包分享。

Theatre 管理页始终只监听本机。Jellyfin 在回环地址和指定的局域网地址上监听 TCP 8096，通过 UDP 7359 响应设备发现请求。网络前缀限定可信子网。若指定地址不可用，服务只在本机监听。设置 `discovery_port = 0` 可关闭自动发现。只在可信网络上使用此 HTTP 服务，勿将端口转发到公网。防火墙入站规则应限于该程序、地址和子网。

在另一台设备上访问 `http://<server-ip>:8096/System/Info/Public` 验证连接，将占位符换成服务器的局域网地址。手动连接只需 TCP 8096。

### 连接 Infuse

1. 添加 Jellyfin 共享，填入服务器局域网地址。在运行 Shabi 的电脑上使用 `127.0.0.1`。端口填 `8096`，关闭 HTTPS。
2. 使用用户名 `Shabi` 和上面设置的密码登录。
3. 选择 TV Shows、Movies 或 Music。Direct Mode 会按需加载服务器元数据。此服务不提供网页播放器、转码、云端发现或 Quick Connect 功能。客户端需要支持原始媒体的编码格式。

Storage 提供已下载完成的媒体、按字节范围读取的功能以及所有持久化状态。每个发布组对应一部剧集。正片使用推断出的季号，附加内容归入 Specials。同一集的不同版本共用一个 ID 和播放记录，首选修订版排在最前。没有集号的视频会显示为电影。直放支持选择媒体源、使用内嵌轨道和加载匹配的外挂字幕。

请确保 PATH 中能找到支持 `fd` 协议的 `ffprobe` 和 `ffmpeg`，用于分析媒体并为各条目生成缩略图。服务会避开片头采样关键帧，并比较画面特征。若旧版 Plex 服务留下了缓存图片和播放进度，系统会尽量复用，并保留原有数据。新进度存入 `jellyfin.progress`，以 100 纳秒为单位。播放超过 90% 后停止，该条目会被标记为已看。设备令牌摘要和可选的加盐密码哈希存入 `jellyfin.account`。

Infuse 收到的专用 HTTP 链接仅包含一个以十六进制字符串命名的文件，保留原始扩展名。链接中没有发布标题或查询参数。在配置的网络内，持有链接的人最多可在 12 小时内访问对应的单个版本。只要地址和存储不变，重启 Shabi 后链接仍然有效。退出登录、修改密码或替换对应版本会使链接失效。Infuse 可能会缓存播放信息直至应用退出，因此从旧版链接格式升级后请彻底退出并重新打开 Infuse。其他客户端继续使用需要身份验证的标准 Jellyfin 接口。

## 搜索发布内容

在 [Search](http://127.0.0.1:8765/?act=search) 中，可以对照 Bangumi 条目查看 DMHY、bangumi.moe 和 Nyaa 的动画搜索结果。查询会发送给选中的来源和配置的 Bangumi 刮削器。如果标题不同，可以单独调整 Bangumi 关键词。要关联元数据，请先选择条目或粘贴条目网址，再点击 **Download** 或 **Subscribe to this search**。也可以保留 **No subject** 选项。单次下载不会创建订阅。

- Nyaa 和 bangumi.moe 的结果来自上游 RSS。DMHY 使用分页列表，首页获取失败时尝试 RSS。DMHY 支持按发布团队、上传者或分类筛选。点击标题标签可设置本地标题筛选条件。点击 **Source RSS** 打开的上游订阅源不包含本地筛选条件。
- 订阅会保存搜索词、所选来源和筛选条件。首次检查会将当前订阅源中所有匹配项加入下载队列，包括预览范围以外的条目。请在订阅前确认筛选条件。
- 可使用日期和字幕控件，也可在搜索词后追加 `date:2026Q1..2026Q2 lang:has:简` 等条件。日期按 UTC+8 计算，包含起止日期。支持年份、季度和 ISO 格式的日期，起止日期可留空一端，例如 `date:2026-04-01..`。使用日期筛选时会排除无日期的条目。字幕筛选依据标题标签，`lang:简` 要求精确匹配，`lang:has:简` 也包含带简体中文字幕的双语版本。
- 也可以在 [BitTorrent](http://127.0.0.1:8765/?act=bt) 中点击 **New task**，添加磁力链接或种子文件的 HTTP(S) 地址。标题和 Bangumi 条目均为可选项。Storage 会保留未完成的任务，重启后可继续下载。这些任务与订阅任务共用 IP 过滤规则和做种限制。

## 订阅与下载

1. 打开 [Subscriptions](http://127.0.0.1:8765/?act=rss)，输入可信的 RSS 或 Atom 地址。还可填写名称、用于筛选标题的字符串（不区分大小写）以及 [Bangumi](https://github.com/bangumi/api/blob/master/open-api/v0.yaml) 条目链接，例如 `https://bgm.tv/subject/123`。首次检查会将**所有匹配项**加入队列，请确保你有权下载和分享这些内容。
2. 保存后立即检查，之后每 15 分钟检查一次。点击 **Check now** 可提前重试。每个订阅都有固定的键，订阅内的版本通过 GUID、Atom ID 或来源网址识别。编辑订阅只影响新发布的内容。删除订阅会保留已有文件和已排队的传输任务。
3. 在 [BitTorrent](http://127.0.0.1:8765/?act=bt) 查看进度、节点、速度、分享率和做种时间。默认情况下，上传量与下载量之比达到 10，或累计做种满 7 天，任一条件满足即停止做种。可在此修改全局限制。将任一限制设为零会在下载完成后停止做种，下载期间仍可能上传。调高限制可能让此前因达到限制而停止的任务恢复做种。**Pause** 和 **Resume** 仅作用于单个任务。手动暂停后，即使重启或修改做种限制，任务也会保持暂停。下划线表示已达到相应限制。节点数 `4(1)` 表示连接了 4 个节点，其中 1 个正在收发文件数据。
4. 在 [Releases](http://127.0.0.1:8765/?act=library) 查看各组的版本和可用状态。[Storage](http://127.0.0.1:8765/?act=storage) 显示磁盘容量、剩余空间以及各发布组的媒体占用量，可按大小、名称或发布数量排序。展开发布组可查看各个版本和未完成的下载。共享媒体只计一次。下载完成的版本可通过 Jellyfin API 访问，在支持直放的客户端中选择 TV Shows、Movies 或 Music 即可浏览。

在 **Releases** 中右键点击发布条目或组标题可打开操作菜单。菜单打开时再次右键点击可打开浏览器菜单。你可以删除单个版本、某一集的所有版本或整个发布组。确认清单会包含被筛选条件隐藏的条目。删除操作会永久移除选中的记录，停止对应任务，并删除未被其他条目共用的媒体文件，包括未完成的下载。订阅仍然有效。Storage 在 `removed/` 中记录已删除条目的 ID，避免下次轮询时重新添加相同条目。

订阅超过十天没有新匹配项时会显示警告。系统优先按最近一条匹配项的发布时间计算。对于新发现且没有日期的条目，使用首次发现的时间。空订阅源从添加时开始计时，升级前已有的空订阅源则从升级后首次打开时开始计时。重复检查没有变化的订阅源不会重置计时。

订阅保存在 `.shabi/subscriptions.json` 中，与启动配置分开。若订阅设置了 Bangumi 条目网址，每条新建的 Release 都会在 `scrape_hints["bgm"]` 中保存规范化后的网址。默认刮削器只为带有该提示的发布条目访问 Bangumi。查询失败后可以重试，不影响播放。传输统计和限制保存在 `.shabi/transfers.json` 中。来源网址可能含有访问凭据，请妥善保管这些文件和媒体目录索引。

## 数据与生命周期

在默认配置中，媒体库、RSS、BitTorrent 和 Jellyfin 共用同一个 Storage Actor。它的 `root` 指向整个 `.shabi` 目录，请将该目录作为整体备份。随附的 `[actors.library.storage.state_aliases]` 保留了订阅、传输、规则、节点历史和检查点的原有存储位置。升级现有媒体库时请保留这些映射。未映射的键保存在 `state/` 下。

对于含有 `media_path` 的旧记录，系统会查找对应的受管媒体 ID，并在下次保存时将路径转换为媒体引用。文件系统后端在首次使用各原生工作目录时，会在 `owners/` 下记录该目录所属的插件类。其他插件通过 Storage 读取已完成的媒体，无需访问工作目录。

分组方式参考了 [MusicBrainz 的发行组模型](https://musicbrainz.org/doc/Release_Group)。每条 Release 代表一个版本，并且只属于一个 ReleaseGroup（发布组）。每个发布条目的 JSON 文件都包含所属组的快照和稳定 ID。

对于 TV 条目，刮削器会根据 Bangumi 的前传、续集关系和播出日期，沿着关系明确的链接追溯更早播出的 TV 作品。每个条目仍独立成组。推断出的季号可能与特定电视数据库不一致，尤其是分割放送或衍生作品。要手动指定季号，可在 `[actors.rss.scraper]` 下设置 `season_overrides = { "418229" = 2 }` 并重启。示例配置中默认注释了这一行。

在订阅中填写 Bangumi **条目**网址后，系统使用规范化的网址识别不同订阅源中的同一发布组。条目 ID 和元数据保存在组上。刮削器先从订阅条目标题读取集号，若未找到，则尝试从唯一的本地视频文件名读取，再按章节类型和编号匹配 [Bangumi 章节列表](https://github.com/bangumi/api/blob/master/open-api/v0.yaml)。如果本地集号和系列集号冲突，则保留为未匹配状态。

每条 Release 都保留原始标题，在 `external_ids["bgm"]` 中记录章节 ID，并单独保存本集的元数据。启动时会为已有的、仅关联了作品条目的记录补充信息，无需重新下载媒体。即使没有提供条目网址，默认刮削器也能在本地按系列名对带集号的版本进行分组。

例如，`[04]` 和 `[04v2]` 会作为同一集的两个版本一起显示，较新的修订版排在前面。两者各自保留种子、UUID 和媒体目录，系统不会自动删除任何一个版本。

BT 页面将未暂停且正在向 Tracker 或 DHT 通告的种子计为活跃任务。达到限制后，该种子会暂停并退出自动队列管理。其他种子仍可使用 libtorrent 的共享端口。BTN 指示器单独显示规则加载状态。

- `shabi-core` 定义数据模型和 Actor 接口。插件直接补充传入的 Release 并返回该对象，只管理自己的 `metadata[cls]` 命名空间。Storage 会保留未知命名空间。
- `shabi-download-bittorrent-rss` 负责发现新条目和轮询订阅源。它通过配置的 Actor 接口工作，无需导入其他插件。新条目会在下载前保存。即使条目已从订阅源中消失，系统仍会重新加载未完成的任务。随附的配置 每 5 秒检查一次进度，失败的操作会在下次轮询订阅源时重试。
- `shabi-download-bittorrent` 在进程内运行 libtorrent，支持磁力链接和通过 HTTP(S) 获取种子文件。在 `async with downloader.context()` 中调用 `await downloader.download(release)` 可启动或检查传输。只有种子内容完整且通过校验后才会设置 `release.media`。原生引擎使用 `storage.local_fs_cache(release.id, plugin=self.cls)` 返回的工作目录。已完成的任务可在当前限制内恢复做种。
- `shabi-storage-filesystem` 以原子操作替换 `.shabi/releases/<uuid>.json`，已下载的媒体保留在 `.shabi/media` 下。每个订阅只应由一个写入方维护。可选的 Library Act 可以从任意 StorageActor 读取数据。
- `shabi-scrape-bgm` 记录作品条目详情。若有 Bangumi 简介和年份，`shabi-provide-jellyfin` 会使用这些信息。即使没有刮削器，Jellyfin 兼容服务也能运行。

## 快速恢复下载

Storage 将 libtorrent 原生检查点与其他插件状态一并保存。默认配置 会在下载完成、暂停或正常关闭时写入 `.shabi/resume/<release-id>.fastresume`，并每隔 300 秒为状态有变化的种子写入检查点。可通过下载器的 `checkpoint_seconds` 调整间隔。这些文件可能包含 Tracker 网址和节点地址，请勿公开。

首次运行时仍会校验已有下载。之后启动时，如果检查点、来源、保存路径、文件大小和修改时间都匹配，系统会复用已保存的分片记录。文件发生变化时，系统使用缓存的种子元信息校验分片。检查点缺失或损坏时，会回退到原始种子网址或磁力链接。

若文件内容改变但大小和时间戳均未变化，快速恢复无法检测到该变更。点击任务标题或节点数，选择 **Force recheck** 可完整校验种子内容。此前因达到限制而停止做种的任务在校验后仍会保持停止状态。

## 节点过滤

开始传输前，下载器将 [PBH-BTN 的合并规则](https://github.com/PBH-BTN/BTN-Collected-Rules)（CC BY 4.0）直接加载到 [libtorrent IP 过滤器](https://libtorrent.org/reference-Filter.html)。本地行为检测与手动封禁共用该过滤器。刷新规则订阅会保留仍然有效的本地封禁。本地封禁到期后，与其重叠的 BTN 规则仍然生效。无需外部下载器或 PeerBanHelper 服务。

本地检测参考了 [PeerBanHelper 的 ProgressCheatBlocker](https://github.com/PBH-BTN/PeerBanHelper/blob/dev/src/main/java/com/ghostchu/peerbanhelper/module/impl/rule/ProgressCheatBlocker.java)。可在 `celeb.toml` 的 `[actors.rss.downloader.peer_policy]` 中调整默认值。

- 每秒按种子和节点地址统计已发送的有效数据量。IPv4 按单个地址统计，IPv6 按 /64 前缀统计，重连后继续累计。两次采样之间的短连接可能被遗漏。进度由节点自行报告，共用地址或前缀的多个客户端可能被合并统计。
- 对于大小至少为 50,000,000 字节的种子，系统会计算向该节点上传的数据量占种子总大小的比例（最高按 100% 计）。如果节点报告的进度落后于这一比例超过 10 个百分点，或比历史峰值回退超过 7 个百分点，系统会给节点 30 秒时间追上进度。断开连接会重置宽限期。
- 如果节点下载的数据量超过种子大小与最小检测大小中较大值的 1.5 倍，系统会立即封禁。自动封禁对所有种子生效，按上述地址或前缀执行，持续 24 小时。
- 点击节点数可查看该任务当前连接的节点，或对某个具体地址手动封禁相同的时长。展开 **Ban history & IP filter activity** 可查看近期的本地封禁记录和本次会话的 IP 过滤事件。

随附的配置 将本地计数器和封禁历史保存在传输检查点旁的 `.shabi/transfers.peers.json` 中。停用的计数器和过期记录会在 14 天后清理。下载器不会向 BTN 提交节点数据。libtorrent 的客户端指纹和用户代理沿用已安装版本的默认值。

规则默认每 6 小时刷新一次。若更新为空或格式有误，当前过滤器和缓存保持不变。默认配置 按需启动 BT 会话。若无法获取规则，下载器会使用上次的有效缓存。没有有效规则时，传输任务会等待，管理界面和 Jellyfin 服务仍可访问。可通过 `rules_url` 配置可信镜像。默认在 IPv4 和 IPv6 的 6881 端口监听节点连接。可按需调整下载器的 `listen_interfaces` 和 `enable_dht`。

## 验证

```powershell
uv run python -m unittest discover -s tests -v
uv run ruff check packages/shabi-* tests
uv run python -m black --check packages/shabi-* tests
```

测试使用本地临时存储、通过回环地址进行的 libtorrent 传输、本地 Theatre 服务器和模拟的外部 HTTP 服务。

Infuse Direct 回归测试覆盖登录、发现媒体库、偏好设置、浏览、直放、更新播放进度和退出登录，全程可离线运行。若还要对照 [Jellyfin 10.10.7 OpenAPI](https://api.jellyfin.org/openapi/stable/jellyfin-openapi-10.10.7.json) 校验响应结构，请先将规范文件保存到本地，再指定测试使用的路径。

```powershell
$env:SHABI_JELLYFIN_OPENAPI = "jellyfin-openapi-10.10.7.json"
uv run python -m unittest tests.test_jellyfin.JellyfinTests.test_infuse_direct_flow
```

已登录的客户端在虚拟文件夹、媒体文件夹和用户视图中看到的媒体库 ID 一致。虚拟文件夹不会暴露挂载路径。插件发现和主题曲等可选媒体的查询会返回空结果。直放服务不支持媒体库管理、转码或 InfuseSync 插件。Storage 将客户端显示偏好和家庭播放设置保存在 `jellyfin.preferences` 中。

## 许可证

本项目采用 [GNU Affero 通用公共许可证第 3 版](LICENSE)（`AGPL-3.0-only`）。随附的第三方库沿用[各自的许可证](packages/celeb/THIRD_PARTY.md)。软件许可证不授予任何媒体作品的使用权。
