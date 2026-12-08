# B站轮巡、自动切片与投稿

本模块是 AI同担的切片工作台，与直播陪伴功能同仓库分发。它包含关注列表轮巡、直播与弹幕采集、模型选段、手动时间轴、整段语音复听、1080P字幕与封面、网页切片库、B站投稿及按主播归档。采集和模型处理使用独立任务与数据目录，不宣称与陪伴页面共享同一份录像。

## 从仓库根目录启动

需要 Python 3.10+、FFmpeg 和 ffprobe。推荐 Linux、macOS 或 WSL；轮巡及清理工具使用 Unix 文件锁，原生 Windows 未完整验证。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python modules/clipping/scripts/setup_assets.py
cp .env.example .env  # 仅首次创建；已有配置不要覆盖
bash start.sh
```

- 直播陪伴：`http://127.0.0.1:7862/`
- 切片工作台：`http://127.0.0.1:6880/`
- 切片库：`http://127.0.0.1:6880/static/clips/index.html`

顶层启动器同时管理陪伴、切片、切片库刷新和临时录播清理进程。清理必须另行启用策略；默认不启动轮巡、不自动发弹幕或投稿。按 Ctrl+C 会停止本次启动的进程；不要对正在投稿的实例强制结束进程。仅启动原陪伴版可用 `bash start.sh --companion-only`。

也可单独启动工作台：

```bash
cd modules/clipping
../../.venv/bin/python -m clipper
```

默认仅监听本机。远程使用时分别转发 7862 和 6880；`HOST`/`PORT`配置陪伴服务，`CLIPPER_HOST`/`CLIPPER_PORT`配置切片服务。页面导航默认沿用浏览器当前主机名，反向代理可用 `CLIPPER_PUBLIC_URL`设置切片服务的公开域名与端口。工作台使用根路径部署，暂不支持 `/xx/` 子路径挂载。每个工作台进程只运行一个 worker，不要让两个进程共享切片数据库。

## 配置模型与账号

根 `.env`可被两个模块读取，模块自己的 `modules/clipping/.env`可覆盖切片设置。默认切片数据保存于 `modules/clipping/data/`，不与陪伴会话混用。可用 `CLIPPER_DATA_DIR`改成独立目录。

公共 `MODEL_*`/`AUDIO_*`端点可复用；想让切片独立用模型，填写 `CLIPPER_MODEL_BASE_URL`、`CLIPPER_MODEL_NAME`、`CLIPPER_MODEL_API_KEY`及相应 `CLIPPER_AUDIO_*`，或设置 `CLIPPER_MODEL_ENDPOINT_FILE`、`CLIPPER_AUDIO_ENDPOINT_FILE`。端点文件沿用项目的 `base_url`、`model`、`api_key_file`格式；端点文件及密钥不随源码分发。

视觉服务须支持多图与 JSON 输出。实时音频服务使用 `/analyze`；成片复听还需要 `/transcribe_clip`，返回完整文本、逐词时间戳、模型和强制对齐信息。两条链路都请求 `language=auto`，服务须明确返回 `language_policy=auto`；固定中文的旧服务不能静默充当自动语言服务。普通聊天接口或仅有短音频接口不能替代成片复听。服务配置缺失时，可导入录像并手工编辑；自动稿件不能绕过完整字幕审查。

`BILIBILI_COOKIE_FILE`或`BILIBILI_COOKIE_JSON`用于读取直播与关注列表。投稿 Cookie 独立配置为 `BILIBILI_UPLOAD_COOKIE_FILE`，默认读取 `modules/clipping/data/private/bilibili-upload.cookie`。本机文件建议权限600；它不会自动沿用网页弹幕发送账号。

### 部署强语音服务（可选）

已有兼容服务时可跳过。自部署使用独立的 CUDA Python 环境，先按仓库[模型部署文档](../../docs/deployment.md)安装匹配的 PyTorch/torchaudio，以及 `deploy/audio/requirements.txt`。这套服务不由网页进程加载模型。

```bash
# 以下下载工具需要 deploy/requirements-download.txt 中的依赖。
python deploy/download_models.py --component clipping-audio --dry-run
python deploy/download_models.py --component clipping-audio

# 在已安装音频推理依赖的环境中，从仓库根目录启动。
AUDIO_MODEL_DIR="$PWD/data/models/Qwen3-ASR-1.7B" \
AUDIO_OFFLINE_MODEL_DIR="$PWD/data/models/Qwen3-ASR-1.7B" \
AUDIO_ALIGNER_MODEL_DIR="$PWD/data/models/Qwen3-ForcedAligner-0.6B" \
SPEAKER_MODEL_FILE="$PWD/data/models/campplus/campplus_cn_common.bin" \
AUDIO_API_KEY_FILE="$PWD/data/secrets/clipping-audio.key" \
AUDIO_SERVICE_PORT=8921 \
python modules/clipping/deploy/audio_service.py
```

密钥文件需要自己创建，客户端配置相同密钥。单卡共用视觉和语音服务的可移植启动器见[单卡部署说明](../../deploy/README-single-gpu.md)。模型下载固定到 `deploy/models.json` 中的版本，权重不入 Git。实时与离线均为Qwen3-ASR-1.7B，分别加载实例、VAD和锁，离线额外使用ForcedAligner；不把对齐器称为更大的识别模型。两路采用相同的自动语言及VAD策略，离线按最长12秒语音段保留语境并逐段检测语言。ASR的30种语言与对齐器的11种语言覆盖不同，未支持的对齐语言明确报错，不回退成中文。实际显存、延迟与准确率需按硬件和真实音频验证。

成片烧录字幕前，在线草稿仅用于定位明显差异和疑似遗漏。系统最多请求4次、累计64秒局部音频；同一区域用两个不同边界窗口复听，文本和时间一致后才保留或修正字幕。旧稿不进入识别提示词。复听记录保存原音频哈希、窗口、替换前后和未解决区间，结果仍需完整字幕及编辑审查。纯转写差异不会直接判定整片失败；空识别也不能证明没有人声，不能借此清除覆盖检查。语言识别和VAD不等于主播、游戏或BGM来源判断。

## 边看边切

在切片页面输入房间号或直播链接开始采集，也可导入录像、字幕或事件。积累约两分钟素材后，每新增约45秒检查一轮，回看最近15分钟；自动导出要求达到会话评分阈值（轮巡默认88分）、片段至少60秒、话题有可理解的起止。直播中保留后续语境，不必等主播下播。分数是选段信号，不是爆款概率。

手动可在时间轴打点、修改起止、标题和封面。自动及手动导出均使用1080P，字幕整段复听后烧录。弹幕强调按视频原帧核验位置，适合时才在原位置小幅放大；可选OCR依赖见 `requirements-ocr.txt`。默认无需每条都放大弹幕。

切片库支持状态、主播、关键词组合筛选、网页播放和下载。它区分已公开、平台审核、未通过、时长不足、批次暂停及未审稿；“未投稿”是汇总分类，不表示全部正在排队。刷新列表不会打断播放器。工作台断开时显示上次快照和更新中断提示。

## 关注列表轮巡

先启动工作台并配置自己的登录态，以下从仓库根目录执行：

```bash
.venv/bin/python modules/clipping/scripts/run_following_patrol.py inspect-following
.venv/bin/python modules/clipping/scripts/run_following_patrol.py run \
  --base-url http://127.0.0.1:6880 \
  --dwell-min 2700 --dwell-max 3720 --minimum-score 88
.venv/bin/python modules/clipping/scripts/run_following_patrol.py health
.venv/bin/python modules/clipping/scripts/run_following_patrol.py stop
```

每个房间随机停留45–62分钟，下播提前切换；换房前处理尾部语音与分析。`--until-offline-room 房间号`可指定这一场看到下播再恢复轮巡；`--next-room 房间号`可指定下一站。它不发送弹幕。不要对同一数据目录重复运行轮巡控制器。

可在轮巡运行目录写入 `priority.json` 临时优先观看特定标题：`{"version":1,"enabled":true,"title_keywords":["影之刃零"],"expires_at":1793289600}`。到期时间使用Unix秒；每次换房都会重新读取，在有可用匹配房间时优先轮巡，忽略标题内空格及常见分隔符。重试冷却与房间占用限制继续生效；没有匹配、策略损坏或已过期时使用普通轮巡。指定下一站和看到下播任务优先于标题偏好。

额外模型配置放在切片数据目录的 `model-profiles/<名称>.json`，名称只用小写字母、数字、下划线和连字符。字段包含 `version:1`、`profile`、`model_endpoint`、`audio_endpoint`，可用 `owner_uid`/`room_id`限定目标。通过直播API指定该 `model_profile`及唯一 `capture_owner`，可使用独立采集通道；缺少配置时失败，不回落到主模型。源码不绑定某个主播或私有GPU平台。

## 开启自动投稿

默认关闭。先配置投稿Cookie，在工作台确认账号和分区，然后显式开启：

```bash
.venv/bin/python modules/clipping/scripts/configure_auto_publish.py status
# 把下面UID替换为你自己的账号UID；脚本会核对Cookie对应账号。
.venv/bin/python modules/clipping/scripts/configure_auto_publish.py enable --account-uid 123456
.venv/bin/python modules/clipping/scripts/configure_auto_publish.py disable
```

启用后仅纳入启用时间之后的新片；历史库存不会因开关变化被批量补投。生成片段后完整复听、独立内容审稿，通过即投稿，没有固定5–10分钟等待。必须满足1080P、至少60秒、账号一致、来源可验证、视频/封面哈希一致、不重叠不重复。原直播素材按转载处理，原标题格式包含`【主播短称】`；标题、简介及标签依据当前片段和主播身份。

校验器支持跨连续字幕原话及中文数词。审稿策略版本3先确定本片看点与必要事实，再分别评估主播反应、被观看视频内容和外围信息；外围专名不自动成为核心错误；判断必要事实时，先检查省去该细节是否仍能理解看点，不得先挑出疑点再将其塞进标题制造核心。标题的主体、数字、否定和结果仍须真实。少量字幕错字的上限仍为3处，完整复听、漏音和时间重叠检查保持生效。新审稿必须输出带真实字幕或画面引用的 `content_focus` 与明确字幕评估。 如果标题或看点依赖异常措辞、谐音或疑似口误，`language_claim` 必须提供另外的明确接话或同时间原画面独立文字；不能只凭单句ASR、重复识别或泛泛回应制造笑点。字幕可以作为不影响理解的小错保留，但该可疑词不能因此直接成为标题卖点；缺少佐证时改用明确事实，或保留待复核。

审稿保留全片四张上下文截图；锚点提供有效看点时刻时，最多再取前后四张，合计不超过八张。每帧附成片时间及前后两秒的字幕索引，避免拿别的时段画面误证当前字幕；边做一件事边聊另一件事不等于识别错误。它们仍是静态抽帧，审核模型没有直接听原音或看连续视频，不能声称已确认笑声或连续动作。模型若误判为实质性字幕错误、拒绝内容，或返回不合法的审稿格式，可做一次完整独立复核；复核与引语修复共享最多两次模型请求，不直接修改 `ready`，所有事实、标题、字幕和标签校验仍须通过。 审稿问题引用若能在最终字幕中唯一逐字匹配，可只修正字幕索引（最多六行短字幕），不改原话、严重度或结论，并保留修复前后的审计记录。

旧版本引用、数字或内容审核失败的候选，满足完整字幕条件后可按当前版本完整重审一次；每轮每个模型配置最多一条旧稿，新片优先，保留历史报告。重启或复核失败不会无限重试。`review_incomplete` 表示尚未完成有效审核，`content_held` 表示内容需要修改，`publication_held` 表示重叠、重复等投稿门槛，三者都不等于B站退回。修复格式不等于内容合格，不能将技术错误直接放行。

“已提交”不等于已公开。平台状态由后台查询；提交超时或结果不明确会停止自动重投，避免重复稿件。B站活动只有核实当前资格及实际稿件条件后才选择，不会将转载伪装为原创。合集按主播身份归档，超过两条时尝试创建；账号未获合集能力时显示实际失败原因，不能把普通列表当作B站合集。

### 配置限额和分散投稿

以下命令只更新本地策略，不提交视频；账号UID必须与已有调度一致，首次建立调度仍保留8小时后的单条探测。默认只投新素材，每天最多35次最终提交，使用35–47分钟的随机间隔分散发布。日界线为北京时间，重启不清空已用额度；失败后按8小时冷却，未知结果只核对。

```bash
python modules/clipping/scripts/configure_publication_schedule.py \
  --account-uid 123456 --mode new-only --daily-limit 35 --pacing spread --autostart
```

需要补投时必须显式使用 `--mode inventory --allow-inventory`。该模式冻结当前审核通过、评分至少88的候选，按评分降序、同分按生成时间倒序；发送前重新验证字幕审核、1080P、至少60秒、账号、文件哈希及时间重叠。额度和间隔同样适用，不保证所有候选最终都能投稿。再次配置 `--mode new-only` 会关闭此库存队列并更新新素材起点。`--pacing immediate`取消间隔但保留日限与冷却，`--pacing four-hour`使用每小时最多4条的节奏。可选日限为30或35。

已存在的一次性冻结补投计划、未确认提交和在途稿件需要先核对完成，再修改策略。自动队列仅处理直播切片；导入文件仍可手工剪辑、审核和投稿。

高级接口与历史策略兼容如下：

需要限频恢复时，可显式启用库存调度：`clipper.publication_schedule.PublicationSchedule(data_dir).initialize(request, account_uid=...)` 接收 `requested_at`、`first_probe_at=requested_at+28800`、`cooldown_seconds=28800`、`minimum_score=88`、`rolling_window_seconds=3600`、`max_submissions_per_window=5` 和 `order="newest_first"`。保留直播审核策略的 `enabled=true`，将其 `submission_mode` 设为 `scheduled_inventory`，新片便会继续审核并保存待发，不直接投稿。选片阈值由轮巡当前配置控制，之前已通过审核的库存仍保留。

当前账号使用每小时四条的修订：初始化后调用 `schedule.configure_pacing(reason="把投稿数量变为每小时4条，均匀随机在每个小时内")`。每次成功后将下一次间隔在14–16分钟内均匀随机抽取一次并持久化，另有任意连续3600秒最多四次的限制，避免跨整点突击补投。修订保留原始请求指纹、当前8小时冷却和历史记录；重复配置及重启不会重置期限。失败后仍暂停8小时，之后单条试投。

调用 `schedule.configure_daily_limit(reason="把数量限制在每天30条")` 可叠加北京时间自然日每天最多30次投稿；当天已发生的提交立即计入，进程重启不会清零。已到最终提交边界的尝试均计数，明确失败也占一次；仅上传失败、未发起最终提交的不计。发放许可和最终提交前都会核验，额度用完延至次日零点，与小时限速和失败冷却取最晚的时间；原冷却截止时间不被改写。`daily_quota` 展示当天已用、剩余额度和重置时间。只投新片的范围在日限耗尽后也会推进到次日零点，避免跨日自动补投旧库存。

只投恢复后的新片时，调用 `schedule.configure_new_only(reason="再次启动后，别投库存，只投新的")`。现有库存保留，直播候选必须整段素材起点不早于本轮恢复时间；修改导出时间、重做字幕或重新渲染都不会把旧素材变成新片。每次失败进入新的8小时冷却时，worker会将范围起点前移到新的恢复时间；普通查询、重启或重复结果不会重置它。没有合格新片时显示 `waiting_fresh_clips`，等待新片后再试投，绝不使用旧库存补足探测或每小时额度。

明确指定先发某位主播库存时，可在停止worker且确认无在途投稿后，为其私有状态安装一次性 `priority_backlog` 冻结计划，并添加匹配的 `priority_backlog_audit`。计划绑定账号、主播UID、明确的job列表、已审文案和媒体哈希，不会动态纳入新库存，也不会放开其他主播旧稿；提交仍经过相同许可、每小时和每日限额。已提交的条目标记完成，明确重叠版本跳过，审核或绑定异常则暂停计划；失败保留原条按8小时规则重试，未知结果先核对。全体条目完成后，以持久化完成时刻推进新片范围，自动恢复只发新片；跨重启的 `completing` 阶段幂等续做，不会反复推迟范围。缺失或损坏计划、审计时停止推进，不能静默跳过库存顺序。

```bash
.venv/bin/python modules/clipping/scripts/run_scheduled_publications.py \
  --data-dir modules/clipping/data --base-url http://127.0.0.1:6880 \
  --account-uid 123456 --poll-seconds 15
```

该调度先冷却8小时，到期只试一条；明确失败再冷却8小时，成功则按当前节奏平滑投稿，探测稿也占额度。按原素材时间倒序选片，避免旧片重处理后排到新片前面。每次提交都绑定审核后的文案、文件哈希和账号，并消费一次性许可；未知提交结果只核对，不盲重发。全局门控也覆盖手动投稿入口，普通预览不会变成可投库存。状态保存在数据目录的 `publication-schedule.json` 与 `scheduled-publications/status.json`；`GET /api/publishing/schedule` 提供不含许可的安全摘要。调用 `set_worker_autostart(True)` 后，工作台重启会自动恢复调度进程，原截止时间不变。

## 低播放稿件自动设为仅自己可见

这是独立的可见性任务，默认关闭。它读取目标账号全部公开投稿（包含手动投稿），按平台实际公开时间和新鲜统计判断：**公开超过72小时、播放量小于200、视频评论及含楼中楼的评论总数均为0**。恰好72小时或播放200次不处理；缺数据、关闭评论或账号/视频身份无法核实时跳过。操作使用B站专用可见性接口，不删除稿件、不重传视频，也不占投稿额度。

在切片数据目录写入 `publication-retirement/policy.json`，把账号UID替换为Cookie对应账号：

```json
{"version":1,"enabled":true,"account_uid":"123456","age_seconds":259200,"views_below":200,"comments_equal":0,"poll_seconds":3600,"autostart_worker":true}
```

以下从仓库根目录执行，`--dry-run`只读核验一次，正式命令每小时扫描一轮：

```bash
.venv/bin/python modules/clipping/scripts/run_publication_retirement.py --data-dir modules/clipping/data --dry-run
.venv/bin/python modules/clipping/scripts/run_publication_retirement.py --data-dir modules/clipping/data
```

每轮最多处理10条，写操作间隔至少10秒，列表分页间隔1秒；每次操作先持久化意图，再请求设为仅自己可见，并回查创作中心确证私有状态。未知写结果只读核对，不盲重发；确认尚未发起写入的前置检查失败，等待下一小时重新核验，最多尝试三次并保留历史。私有账本、阈值证据、动作记录及进度保存在 `publication-retirement/`；本地已有投稿通过现有刷新API同步“仅自己可见”角标，本地成片继续保留。平台明确限制会停止当前批次并记录原因；明确写入拒绝记录不自动重复写入。普通worker重启尊重已记录的下次扫描时间，不会因重启立即重扫。`autostart_worker:true`允许工作台重启时恢复独立worker，单实例锁避免重复操作。`GET /api/publishing/retirement`查看策略和当前进度。

## 只保留切片

轮巡默认有磁盘预算。需要自动释放完整录播缓冲时，在切片数据目录创建 `recording-retention/policy.json`：

```json
{"version":1,"mode":"clips_only","enabled":true}
```

顶层启动器已运行清理worker。也可手工查看计划：

```bash
.venv/bin/python modules/clipping/scripts/run_recording_retention.py plan
```

只清理已停止且不再被分析/导出占用的直播源文件，保留成片、投稿与审稿记录；失败待恢复的素材默认保留。每个新导出另存精确选段范围的 `clean.mp4` 和 `clean-master.json`，用于以后修字幕：母版保留源分辨率，不新增后期字幕或特写，属于高质量重编码，仅本机保存，不加入下载包。它只保留切片长度，完整录播仍按策略清理。历史素材已清理时，不能追溯生成无旧字幕的母版，也不能任意重新选段。不要把`data/`、Cookie、录播或私人端点提交到Git。

## 容器临时存储

容器部署时，`CLIPPER_DATA_DIR` 必须放在挂载的持久存储卷。切片服务启动时会把临时文件、SQLite临时目录、浏览器缓存、包下载缓存及模型编译缓存设到该目录的 `runtime/` 下；启动前验证目录可写，失败时停止启动。不会修改 `HOME`。工作区启动器的切片辅助worker也使用相同环境。

单独启动字幕处理或安装依赖等工具时，用统一包装器传递这些路径：

```bash
cd modules/clipping
../../.venv/bin/python -B scripts/with_runtime_storage.py -- ../../.venv/bin/python scripts/run_following_patrol.py health
```

作为库嵌入时，应用可在导入模型或浏览器库前显式调用 `clipper.runtime_paths.configure_runtime_environment(data_dir)`；读取配置本身不会改变宿主应用的环境变量。

## 开发与验证

图库已包含可运行静态构建，普通使用无需Node。修改图库后，在 `local-library/`安装锁定依赖并构建；具体命令见该目录 `package.json`。

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
(cd modules/clipping && ../../.venv/bin/python -m pytest -q)
```

测试覆盖媒体时间轴、真实FFmpeg导出、字幕证据、源时间重叠、发布恢复、误伤重审、轮巡和清理。GPU模型服务测试使用隔离替身验证协议与并发边界；不能据此认定生产模型的字幕必然准确。
