# 剪辑工作台的按需查询

浏览器使用 `/api/workbench/` 下的只读查询。后台轮巡、投稿与切片库更新仍可使用原 `/api/state` 和 `/api/sessions/{sid}`，两者的返回契约保持不变。

- `GET /api/workbench/state?limit=20&offset=0&q=&live_only=false`：分页素材摘要、全局数量、健康状态与模板。`limit` 为 1–100；搜索匹配素材标题或主播名，百分号和下划线按文字处理。返回 `pagination.total/limit/offset/has_more`。不加载全库锚点、导出详情或投稿凭据。
- `GET /api/workbench/sessions/{sid}?include_playback=true`：当前素材的编辑字段、锚点、精简导出和投稿状态。首载返回无路径的媒体时间映射。轮询可传 `false`，此时省略 `segments` 和 `playback_segments`，浏览器应保留已加载映射；播放前或直播分片增长时重新加载映射。
- `GET /api/workbench/sessions/{sid}/events?start=60&end=120&limit=40&offset=0`：仅加载选定时间窗的语音、弹幕与画面观察，使用区间重叠条件保留跨边界语句。每页最多 200 条，不发送逐帧事件或模型原始响应。可附 `selected_ids=id1,id2`，最多四条；同素材已选择的弹幕通过 `selected_events` 返回，不挤占当前分页。

工作台的 `heatmap_basis=danmaku_count` 表示全素材最多 72 个时间桶的弹幕数量，不表示模型质量分或独立观众人数。自动选段使用的检测热度算法保持原样。

查询使用独立 SQLite 只读连接和一致性事务，在工作线程执行；不会构造第二个 `Store`、恢复或重置任何生产任务。单条详情及事件分页不会从全库加载其他主播的导出或投稿信息。
