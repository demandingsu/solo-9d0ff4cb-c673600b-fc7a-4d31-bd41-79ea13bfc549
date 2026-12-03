# 校运会跳高叫号台（Flask + SQLite）

跳高项目现场叫号与记分网页：录入选手名单和递增的横杆高度后，系统按规则自动叫号，
裁判在网页上记录**过杆 / 失败 / 免跳**，支持改判旧记录并自动核对叫号一致性。
**每笔试跳都可挂一段浏览器能播放的 MP4 录像**：裁判在试跳流水点「回看」即可核对判罚；
上传、换片、清空重开与重启持久化均有事务/令牌保证（见第二节「试跳录像」）。

## 一、运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 镜像内用 gunicorn 起 **2 个 worker**，SQLite 数据库文件挂在 `./data/meet.db`；
  录像默认存 `./data/videos/`（同一 `./data` 绑定卷），重启/重建容器后仍在。
- 可用环境变量 `MEDIA_DIR`（录像目录）、`MAX_VIDEO_MB`（单文件上限，默认 500）调整。
- 停止：`docker compose down`；清空重开可在网页点“清空重开”（会轮换场次令牌并清掉本场录像索引/文件），或删除 `./data`。

### 本地直接运行（本仓库实测方式，环境无 Docker 时）

```bash
python3 -m venv --without-pip .venv          # 系统无 ensurepip 时
python3 get-pip.py --prefix .venv            # 引导 pip（如有 pip 可跳过）
.venv/bin/pip install -r requirements.txt
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 --timeout 300 'app:create_app()'
# 或开发模式：.venv/bin/flask --app app run
```

录像目录默认取 `$DATABASE` 同目录下的 `videos/`，也可用 `MEDIA_DIR` 指定。

## 二、业务规则与实现

### 叫号规则（`app/engine.py`，纯函数可独立测试）

1. 高度按录入顺序严格递增；每个高度从名单开头扫描，叫仍需试跳的人。
2. 一笔试跳三种结果：
   - **过杆 clear**：结束该选手在本高度的试跳，**连续失败清零**；
   - **免跳 pass**：结束该选手在本高度的试跳，**连续失败保留**；
   - **失败 fail**：不结束本高度试跳（该选手仍待跳），连续失败 +1。
3. 连续失败累计到 3 立即淘汰，之后不再被叫号（跨高度累计，免跳不清零）。
4. 当前高度已无人待跳，才升到下一高度；全员淘汰则比赛结束。
5. 叫号顺序不单独存表，而是由全部历史试跳记录**重放（replay）**得出，
   因此任何时刻的当前叫号都能从数据严格推算。

### 页面（`app/__init__.py` + `app/templates/`）

| 路由 | 作用 |
|---|---|
| `GET /` | 叫号台：大字显示当前姓名与横杆高度、三个记分按钮、赛况表、试跳流水（每行带录像回看/上传入口）、改判下拉、清空重开 |
| `GET/POST /setup` | 录入名单（每行一人）与高度（空格/逗号分隔，校验严格递增）；已有试跳记录后锁定 |
| `POST /score` | 记分，带本页叫号的 `seq/athlete_id/height_id` 隐藏域 |
| `POST /correct` | 改判旧记录，重放核对后续叫号；**只改结果，不动录像指针** |
| `POST /reset` | 清空全部数据、删除本场录像索引与文件，并**轮换场次令牌 `meet_uuid`** |
| `GET /api/state` | 当前赛况 JSON，主页每 2.5 秒轮询，发现别的页面已推进叫号就禁用按钮并提示刷新；含当前 `meet_uuid` |
| `POST /attempt/<seq>/video` | 为第 `seq` 笔上传/换片 MP4（multipart；带 `meet_uuid` 隐藏域；带 `ajax=1` 返回 JSON 与进度条） |
| `GET /video/<seq>` | 播放当前场次第 `seq` 笔的生效录像，`video/mp4` + Range（206）分段，支持拖动 |

### 试跳录像（本次新增的核心需求）

- **流水点按回看**：试跳流水新增「录像」列；有片的笔显示「▶ 回看录像」，
  点开页内模态播放器（原生 `<video controls>`，支持 Range 拖动），也可新标签页打开。
  每一笔（含已有片的笔）都有文件选择 + 「上传 MP4 / 换片」入口；无 JS 时普通表单
  POST + flash 同样可用，JS 增强时走 XHR 并显示上传百分比与行内错误。
- **传输不阻塞记分/改判**：上传字节先流式写入 `MEDIA_DIR/.staging/<uuid>.part`
  并做 MP4 顶层盒校验（必须以 `ftyp` 开头、含 `moov`、盒长度不越界，拒收文本伪装
  与截断文件），**接收与校验期间不持有任何 SQLite 写事务/全局锁**；gunicorn 双
  worker 下慢上传只占一个 worker，其它页面的记分、改判、轮询、回看照常（有实测，
  见第三节演示脚本）。
- **换片原子生效、失败保留原片**：新片校验通过后，在 `BEGIN IMMEDIATE` 事务内
  核对场次令牌与笔号，再把暂存文件 `os.replace` 到
  `MEDIA_DIR/<meet_uuid>/<seq>-<随机>.mp4`（同文件系统原子改名，文件名带随机段，
  不覆盖旧片），随后 upsert `attempt_video` 指针并提交；**指针切换前的任何失败
  都不影响原片**，提交后才尽力删除旧文件。上传中断（连接断开）时暂存分片被清理，
  数据库指针不变。
- **改判不影响回看**：录像按 `(meet_uuid, seq)` 挂载，`/correct` 只 UPDATE
  `attempt.result`；改判被拒回滚或改判成功，同一笔号的录像都仍在。
- **清空重开隔离迟到上传**：每次 `/reset` 在同一事务内清空业务表、清掉
  `attempt_video` 并生成新的 `meet_uuid`；旧页面表单里的旧令牌在上传提交时与
  当前令牌比对，不一致即返回 **409 `stale_meet`**
  （提示「属于已清空重开的上一场……文件已退回」），暂存文件删除、不写任何数据——
  即使新场已经有相同的第 1 笔。
- **重启持久**：录像文件在 Compose 的 `./data` 绑定卷（`/data/videos`），
  数据库在 `/data/meet.db`；指针入库、文件名含随机段，重启 gunicorn/容器后
  `/video/<seq>` 仍返回最后一次提交成功的片子（有重启前后 SHA-256 比对实测）。
- 大小上限默认 500 MB（`MAX_VIDEO_MB`），超限返回 413 友好提示；服务启动时清理
  `.staging` 中上次进程残留的分片。校验为纯标准库容器结构校验，不依赖 ffmpeg；
  实际可播放性取决于编码（建议 H.264 + AAC 的 MP4），演示用 ffmpeg 生成真实片子。

### 并发与改判一致性（核心需求）

- **每次叫号只收一笔**：所有写事务以 `BEGIN IMMEDIATE` 开始（`app/db.py`），
  SQLite 写锁在全库范围串行化；第二个请求等锁释放后，按**提交生效时的赛况**重放，
  发现自己携带的 `seq` 已过期或叫号人/高度不符即回滚并闪红提示，不写入。
- **改判冲突检测**：把旧记录替换为新结果作为前缀重放，再逐条核对其后的每一笔现存记录；
  第一条人或高度对不上的笔号即冲突点，页面提示
  「第 N 笔冲突：改判后应叫「X / 高度」，而原记录是「Y / 高度」；赛况照旧」，事务回滚。
  全部后续笔都对得上才接受改判。

## 三、自测结果

本沙箱环境**没有 Docker 命令/守护进程/套接字，也无 root**（`which docker` 为空、
无 dockerd/podman、无 newuidmap），故沿用仓库既有做法：用同版本 Python 3.11 +
gunicorn 2 个 sync worker、相同的 `app:create_app()` 启动命令实测
（仅把 `--timeout` 从 60 放宽到 300 以容纳慢速大上传；Dockerfile/compose 已同步）。
录像功能为纯标准库实现，不新增 pip 依赖，Docker 镜像构建内容与原方案一致。

### 1. 引擎单元测试 `tests/test_engine.py` —— 12/12 通过

覆盖：首叫、失败后仍待跳、过杆/免跳结束本高度、**无人待跳才升杆**、
免跳保留计数/过杆清零、**跨高度三连败淘汰**、全员淘汰比赛结束、
非法人/高度历史被引擎拒绝、改判首条冲突定位、无冲突改判放行。

### 2. Flask 集成测试 `tests/test_integration.py` —— 8/8 通过（改动后回归）

WSGI 级完整链路：录入校验、跨高度淘汰全程、过期页面记分被拒、
改判冲突且数据库照旧、无冲突改判生效、开赛后录入锁定、4 线程同叫号并发只入 1 笔。

### 3. 录像集成测试 `tests/test_video.py` —— 7/7 通过（新增）

WSGI test client 覆盖：

- 真 multipart 上传盒结构完整的 MP4 → 200，`GET /video/1` 整段字节一致；
  `Range: bytes=10-39` → 206 + 正确 `Content-Range`，`bytes=100-` 到结尾正确；
  流水页渲染回看按钮、播放地址与当前场次令牌。
- 文本伪装 `.mp4`、截断 MP4、非 ftyp 开头文件均被拒（AJAX 400 / 普通表单 302 闪错），
  **原片逐字节不变、指针不变、暂存区无残留**。
- 换片后指针切到新文件、旧文件提交后被删；**新建 app 指向同一 DATABASE/MEDIA_DIR
  模拟重启**，仍播放最后一次成功的片子且场次令牌不变。
- **清空重开后旧令牌迟到上传到新场相同笔号 → 409 `stale_meet`**，新场 `/video/1`
  为 404、`attempt_video` 无新行、旧场录像目录已删、暂存清空；新令牌上传正常。
- 第 1 笔记分后改判 fail→clear 被接受，同一 `seq=1` 的录像链接与播放不受影响。
- 不存在的笔号 → 404；空令牌 → 409；无文件 → 400；超 `MAX_CONTENT_LENGTH` → 413 JSON。

### 4. 真实 gunicorn 双 worker 端到端演示 `tests/demo_video_http.py` —— 50/50 检查通过（新增）

脚本自动用 ffmpeg 生成真实 H.264 MP4（红/蓝/绿/持久片）与伪 MP4、截断片，
启动与 Dockerfile 相同的 gunicorn 2 worker（`DATABASE/MEDIA_DIR` 指向演示目录，
布局等价 compose 的 `./data:/data`），用 curl/HTTP 走完全部需求场景并逐条断言。
最近一次完整运行（`python tests/demo_video_http.py 8011 /tmp/video-demo`）
结尾输出 `=== 演示结果：50 项检查，0 项失败 ===`，关键实测片段：

- 4 笔试跳的流水行各渲染 1 个上传入口；上传红片到第 1 笔后
  `Range 0-99` 返回 `206 bytes 0-99/2975` 且分段字节正确，整段 SHA-256 与源文件一致。
- 换片失败①文本伪装 → `400`（错误含 MP4）；失败②1500 字节截断片 → `400`；
  两次失败后 `/video/1` 的 SHA-256 仍等于红片；普通表单失败返回 302，
  带会话 cookie 抓主页可见 `flash error` 提示。
- 蓝片换片成功后播放 SHA-256 等于蓝片，`videos/<meet_uuid>/` 下第 1 笔只剩
  `1-<随机>.mp4` 一个文件（旧红片已清理）。
- 846,746 字节的绿片以 `--limit-rate 256k` 慢速上传（耗时 3.3s）期间，
  同一服务器上完成：第 5、6 笔记分（302）、第 6 笔改判 fail→pass（302，
  查库确认为 `pass`）、第 1 笔蓝片 Range 回看 206、4 次 `/api/state` 轮询；
  上传结束第 2 笔播放 SHA-256 等于绿片。
- 脚本内回归运行 `tests/test_http_concurrency.py`：8 线程同叫号仅入 1 笔、
  过期记分被拒、完整赛程、改判冲突回滚且数据库逐行照旧——全部通过。
- 清空重开并录入「丙/丁 / 120」、新场第 1 笔入账后，用**旧页面令牌**重放上传到
  `/attempt/1/video` → `409 code=stale_meet`，提示含「上一场」「退回」；
  新场 `/video/1` → 404，新流水页只含新令牌、无回看按钮，`.staging` 为空，
  旧场录像目录已删除。
- 新场第 1 笔上传持久片（2285 字节）成功后**杀掉并重启 gunicorn**（同
  DATABASE/MEDIA_DIR）：`meet_uuid` 不变，`/video/1` 重启前后 SHA-256 一致，
  Range 206 正常，流水页回看入口仍在。

复现命令（venv 内已装 flask/gunicorn；演示脚本会自动用 imageio-ffmpeg 或 PATH 中的 ffmpeg 造片）：

```bash
.venv/bin/python -I tests/test_engine.py
.venv/bin/python -I tests/test_integration.py
.venv/bin/python -I tests/test_video.py
.venv/bin/python tests/demo_video_http.py 8011 /tmp/video-demo
# 按 Compose 的 ./data 绑定卷布局在 8000 端口再跑一遍（等价 docker compose up 的落盘位置）：
.venv/bin/python tests/demo_video_http.py 8000 /workspace/data
# 另开终端对已启动服务跑既有 HTTP 并发测试：
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 --timeout 300 'app:create_app()' &
BASE_URL=http://127.0.0.1:8000 DATABASE=/tmp/meet.db .venv/bin/python -I tests/test_http_concurrency.py
```

两次演示均为 `50 项检查，0 项失败`；`/workspace/data` 下保留了一份演示用
`meet.db` 与 `videos/<场次>/1-*.mp4`（已被 `.gitignore` 的 `data/` 忽略），
`docker compose up --build` 后可直接在 http://localhost:8000 看到流水页录像入口。

> 浏览器实测补充：沙箱默认无浏览器，已用 Playwright 下载 Chromium 159 并
> 解包 Debian 运行库到 `/tmp`（`LD_LIBRARY_PATH`）后，对 8012 端口的双 worker
> 服务做了真实点击验证（12/12 通过）：流水页「回看」打开模态播放器，真实 H.264
> 片元数据 `320x240 / duration=1~2s / readyState=4` 且 `currentTime` 实际推进；
> 页内选择 `bad.mp4` 提交后出现红色行内错误（盒长度越界）、不刷新页面，再次打开
> 仍是原片（版本参数与时长不变）；页内上传 `red.mp4` 成功后 XHR 返回、页面自动
> 刷新，回看地址版本参数由 `v=18:24:44` 变为 `v=18:25:51`，模态播放的新片为
> `0:00/0:02` 红片；全程浏览器控制台无 JS 错误。弹窗/上传脚本另通过 `node --check`。

## 四、数据模型与录像存储

```text
athlete(id, name, ord)                 -- ord 即名单轮转顺序
height(id, value, ord)                 -- ord 即升杆顺序，value 严格递增
attempt(seq PK 自增, athlete_id FK, height_id FK,
        result CHECK in clear/fail/pass)
meet_meta(id CHECK=1, meet_uuid, started_at)   -- 每场一个随机令牌，reset 轮换
attempt_video(PK(meet_uuid, seq), file_name, orig_name,
              size, sha256, uploaded_at)        -- 一笔当前生效录像指针

$MEDIA_DIR/
  .staging/<uuid>.part              -- 上传中的暂存分片（收完校验后原子改名）
  <meet_uuid>/<seq>-<随机12位>.mp4  -- 正式片；换片生成新文件，提交后删旧文件
```

- 数据库与录像都在 Compose 的 `./data` 绑定卷内（容器内 `/data`）；
  旧库启动时 `CREATE TABLE IF NOT EXISTS` 自动补新表并生成 `meet_uuid`，无需迁移脚本。
- 播放路由只按「当前令牌 + seq」查指针，并校验解析后的文件路径仍在 `MEDIA_DIR` 内。
- 录像与 `attempt` 是**弱关联（按 `(meet_uuid, seq)`）**：改判不碰录像；
  reset 同时轮换令牌、清索引、删旧场目录，从机制上保证跨场笔号复用不会串片。

## 五、余项与说明

1. 本环境未安装 Docker（无二进制/守护进程/套接字/rootless 工具），
   compose 配置与 Dockerfile 未经本机 `docker compose up` 实际启动；
   已在等价的 Python 3.11 + gunicorn 双 worker + SQLite WAL 部署下完成
   全部并发与录像端到端实测（`tests/demo_video_http.py` 50/50）。
   镜像未新增任何依赖（录像校验用标准库），`docker compose up --build` 应与原方案同构；
   部署侧改动只涉及两个文件：`Dockerfile`（新增 `MEDIA_DIR=/data/videos` 环境变量、
   gunicorn `--timeout` 60→300）与 `docker-compose.yml`（新增 `MEDIA_DIR`、
   `MAX_VIDEO_MB` 环境变量；`./data:/data` 卷不变，录像随卷持久化）。
2. 轮询为 2.5 秒定时拉取（无 WebSocket）；多页同时操作时靠提交端事务校验兜底，
   不会记错账，仅页面提示可能有最多一个轮询周期的延迟。
3. 免跳的语义按题设实现为“保留连续失败计数”；若裁判规则要求免跳清零，
   只需改 `app/engine.py::_apply` 中 `PASS` 分支一处。
4. 生产部署请通过环境变量 `SECRET_KEY` 替换默认值；当前无鉴权，假定运行在裁判内网。
5. 高度单位不做约束（厘米/米由录入者统一），只校验正数与严格递增。
6. 末个高度也无人待跳时比赛即结束；若此时仍有未淘汰选手，他们按已完成高度
   保留在赛况表中（系统不排名次，仅记录试跳过程）。
7. MP4 校验为容器结构级（ftyp/moov/盒边界），不做转码与编解码探测；
   现场请直接上传浏览器可播的 H.264/AAC MP4（页面已提示）。单文件默认上限 500 MB。
8. 录像上传走单请求 multipart；在 gunicorn 同步 worker 下，一个超大慢速上传会
   占用一个 worker，2 worker 部署时仍有 1 个 worker 服务其它页面（已实测）；
   若现场上传并发很多，可把 `--workers` 调大或后续改为分片/直传。
