# 校运会跳高叫号台（Flask + SQLite）

跳高项目现场叫号与记分网页：录入选手名单和递增的横杆高度后，系统按规则自动叫号，
裁判在网页上记录**过杆 / 失败 / 免跳**，支持改判旧记录并自动核对叫号一致性。

## 一、运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 镜像内用 gunicorn 起 **2 个 worker**，SQLite 数据库文件挂在 `./data/meet.db`。
- 停止：`docker compose down`；清空重开可在网页点“清空重开”，或删除 `./data/meet.db`。

### 本地直接运行（本仓库实测方式，环境无 Docker 时）

```bash
python3 -m venv --without-pip .venv          # 系统无 ensurepip 时
python3 get-pip.py --prefix .venv            # 引导 pip（如有 pip 可跳过）
.venv/bin/pip install -r requirements.txt
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 'app:create_app()'
# 或开发模式：.venv/bin/flask --app app run
```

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
| `GET /` | 叫号台：大字显示当前姓名与横杆高度、三个记分按钮、赛况表、试跳流水、改判下拉、清空重开 |
| `GET/POST /setup` | 录入名单（每行一人）与高度（空格/逗号分隔，校验严格递增）；已有试跳记录后锁定 |
| `POST /score` | 记分，带本页叫号的 `seq/athlete_id/height_id` 隐藏域 |
| `POST /correct` | 改判旧记录，重放核对后续叫号 |
| `POST /reset` | 清空全部数据（序号一并重置） |
| `GET /api/state` | 当前赛况 JSON，主页每 2.5 秒轮询，发现别的页面已推进叫号就禁用按钮并提示刷新 |

### 并发与改判一致性（核心需求）

- **每次叫号只收一笔**：所有写事务以 `BEGIN IMMEDIATE` 开始（`app/db.py`），
  SQLite 写锁在全库范围串行化；第二个请求等锁释放后，按**提交生效时的赛况**重放，
  发现自己携带的 `seq` 已过期或叫号人/高度不符即回滚并闪红提示，不写入。
- **改判冲突检测**：把旧记录替换为新结果作为前缀重放，再逐条核对其后的每一笔现存记录；
  第一条人或高度对不上的笔号即冲突点，页面提示
  「第 N 笔冲突：改判后应叫「X / 高度」，而原记录是「Y / 高度」；赛况照旧」，事务回滚。
  全部后续笔都对得上才接受改判。

## 三、自测结果

环境无 Docker 命令，故用同版本 Python 3.11 + gunicorn 双 worker 在本地实测
（Dockerfile/compose 仅运行环境不同，应用代码一致）。

### 1. 引擎单元测试 `tests/test_engine.py` —— 12/12 通过

覆盖：首叫、失败后仍待跳、过杆/免跳结束本高度、**无人待跳才升杆**、
免跳保留计数/过杆清零、**跨高度三连败淘汰**、全员淘汰比赛结束、
非法人/高度历史被引擎拒绝、改判首条冲突定位、无冲突改判放行。

### 2. Flask 集成测试 `tests/test_integration.py` —— 8/8 通过

WSGI 级完整链路：录入校验、跨高度淘汰全程、过期页面记分被拒、
改判冲突且数据库照旧、无冲突改判生效、开赛后录入锁定、4 线程同叫号并发只入 1 笔。

### 3. 真实 HTTP 并发测试 `tests/test_http_concurrency.py`（gunicorn 2 worker）—— 通过

- **8 个线程同时对同一叫号记分**：数据库仅新增 1 行，`seq` 只推进 1 次；
- 持过期 `seq` 的记分被拒，笔数不变；
- 完整赛程后选手甲累计 3 次失败淘汰（`strike={甲:3}`，`alive` 中移除）；
- 改判第 2 笔免跳为失败，页面实测提示：
  `改判被拒：第 3 笔冲突：改判后应叫「甲 / 120.0」，而原记录是「乙 / 120.0」；赛况照旧`，
  回滚后逐行比对数据库与改判前完全一致。

复现命令：

```bash
.venv/bin/python -I tests/test_engine.py
.venv/bin/python -I tests/test_integration.py
DATABASE=/tmp/meet.db .venv/bin/gunicorn -b 127.0.0.1:8000 -w 2 'app:create_app()' &
.venv/bin/python -I tests/test_http_concurrency.py
```

## 四、数据模型

```text
athlete(id, name, ord)                 -- ord 即名单轮转顺序
height(id, value, ord)                 -- ord 即升杆顺序，value 严格递增
attempt(seq PK 自增, athlete_id FK, height_id FK,
        result CHECK in clear/fail/pass)
```

## 五、余项与说明

1. 本环境未安装 Docker，compose 配置未经本机实际启动验证；已在等价的
   gunicorn 双 worker + SQLite WAL 部署下完成并发实测。
2. 轮询为 2.5 秒定时拉取（无 WebSocket）；多页同时操作时靠提交端事务校验兜底，
   不会记错账，仅页面提示可能有最多一个轮询周期的延迟。
3. 免跳的语义按题设实现为“保留连续失败计数”；若裁判规则要求免跳清零，
   只需改 `app/engine.py::_apply` 中 `PASS` 分支一处。
4. 生产部署请通过环境变量 `SECRET_KEY` 替换默认值；当前无鉴权，假定运行在裁判内网。
5. 高度单位不做约束（厘米/米由录入者统一），只校验正数与严格递增。
6. 末个高度也无人待跳时比赛即结束；若此时仍有未淘汰选手，他们按已完成高度
   保留在赛况表中（系统不排名次，仅记录试跳过程）。
