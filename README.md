# 定向赛补判台（Flask + SQLite）

定向赛指卡漏记时，裁判依据控制站保留的备份读数进行补判的 Web 页面。
读数与裁决全部落 SQLite，通过 Docker Compose 启动。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库保存在命名卷 `judging-data`（容器内 `/data/judging.db`），重建容器不丢数据。
升级已有数据卷无需手工迁移：启动时自动补齐新表/新列并回填旧裁决的站序快照，
原有读数、裁决、日志保持不变。

本地开发（无 Docker 时）：

```bash
pip install -r requirements.txt
python run.py        # http://127.0.0.1:5000，SQLite 落在 ./data/judging.db
```

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 录入一条路线的站号顺序，允许重过同站 | `/course` 页保存有序站号到 `course_control(position, station)`，站号可重复 |
| 按卡号分别录入指卡、站点备份读数，均带编号/站号/发令后秒数 | 每卡两类读数入 `reading` 表；编号按“卡+来源”各自递增且唯一 |
| 可跳过多余读数 | 贪心匹配只挑需要的读数，未使用的在裁决页列为“被跳过的多余读数” |
| 各次过站须用不同读数、时间严格递增 | `app/matching.py` 贪心匹配，秒数相等的读数不能连续认定；跨来源拼接显式去重 |
| 指卡凑不齐时，列出“单条即可补齐”的备份及可补站次，裁判选一项确认 | `backup_suggestions()` 对每条备份逐站次做前后缀可行性演算，页面逐行给出确认按钮 |
| 读卡员补录时裁判仍可核对确认 | 录入与裁决分离；确认时**始终重查库内最新读数**，不依赖页面旧状态 |
| 指卡已够用 / 所选备份不能补在指定站次 → 退回 | `adjudicate` 路由分别退回并写 `adjudication_log`（reject） |
| 每卡只能确认一次 | `verdict.card_no` 唯一；再次确认一律退回 |
| 确认后可查所用备份和站次 | 裁决留痕页 `/cards/<卡号>/verdict` + 首页一览 + 操作日志 |
| 换线后旧补判页确认不得按新路线入账 | 每次换线推进 `course_state.version`；补判页携带版本，确认在写事务内比对，不符即退回 |
| 已确认卡按确认时的站序查阅（含升级前的旧卡） | `verdict.course_json / course_version` 固化站序；旧库启动时用 `assignment_json` 回填 |

### 换线与确认的交错（本次修复）

- **路线版本**：`course_control` 内容真正变化时 `course_state.version += 1`
  （原样保存不推进）。补判页把 `v{version}` 放进确认表单的隐藏域。
- **确认时**：在一个 `BEGIN IMMEDIATE` 写事务里（`app/db.py: write_transaction`）
  重新读取当前路线/版本与**库内最新读数**，然后：
  1. 已确认过 → 退回；
  2. 页面版本缺失或不等于当前版本 → 退回并提示“请刷新补判页重新核对”，
     卡保持待确认，日志记 `reject`；
  3. 通过后按最新读数核算，写入 `verdict` 时同时快照 `course_json`
     与 `course_version`。
- **交错结果**：换线先入库 → 旧页确认必然退回；确认先入库 → 换线随后推进版本，
  既有裁决按确认时站序展示，不受影响。写锁让“读版本→写裁决”不可被换线插队。
- **展示**：补判页与留痕页都按 `verdict.course_json` 展示站序；当它与现行路线
  不同时页面明确标注“按确认时的站序”。首页显示当前路线版本。
- **旧库升级**：`init_db` 幂等地补建 `course_state`、给 `verdict` 加
  `course_json / course_version` 两列，并用旧 `assignment_json` 里已认定的站号
  回填快照，因此升级前已确认的卡也按当时的站序查阅。历史读数/裁决/日志不动。

### 裁决算法（`app/matching.py`）

1. **指卡单源匹配**：读数按（秒数, id）排序，沿路线顺序贪心取站号相同且秒数严格递增的读数。
   贪心在此可行：尽早取走当前站号的读数，不会让后续站次少掉可行选择。
2. **单备份补齐建议**：对备份读数 b 与候选站次 p，分别检验
   前缀（站次 1..p-1）能否全部用 `秒数 < b` 的指卡读数凑齐、
   后缀（站次 p+1..n）能否全部用 `秒数 > b` 的指卡读数凑齐。
   两条同时成立才建议；同一条备份能补多个站次时分行列出。
3. **确认**：按最新库内读数重算；纯指卡可行则直接确认，否则只接受建议列表内的
   （备份 id, 站次）组合，杜绝旧页面提交失效选择。**另需页面路线版本与当前版本一致**，
   否则退回要求重新核对（见上一节）。

### 角色

页面右上角在 **读卡员 / 裁判** 间切换（存 session，仅用于界面与按钮门禁，非认证）：

- 读卡员：录入指卡与备份读数、查看核对信息，确认按钮禁用且后端拒绝；
- 裁判：可执行确认/退回，所有动作写裁决日志。

## 测试

```bash
pip install pytest
python -m pytest tests/ -q
```

- `tests/test_matching.py`：算法单元测试（重站、跳读、同秒严格递增、乱序录入、
  备份补首/中/末站次、错误时间窗、同秒备份拒绝等）。
- `tests/test_app.py`：Flask 端到端测试（建路线/建卡/录入/角色门禁/确认/退回/
  补录后旧选择失效/编号唯一/日志留痕/每卡一次），以及换线相关回归：
  旧页确认被退回、读卡员换线期间照常补录、确认后换线仍按快照展示、
  原样保存不推进版本、无版本令牌的旧页退回。
- `tests/test_upgrade_and_concurrency.py`：用修复前的建表语句造“旧数据卷”，
  验证幂等升级与旧裁决的站序快照；并用真实 SQLite 文件 + 多线程覆盖
  换线/确认交错与并发写不报 `database is locked`。

### 手工冒烟（真实 HTTP，不依赖 Docker）

```bash
python3 -m pip install -r requirements.txt   # 另需 gunicorn（已在 requirements）
python3 -I smoke_demo.py --db /tmp/judging.db
```

脚本会先用旧表结构造一个“升级前的数据卷”，再起 gunicorn，按真实页面流程
演示：旧卷升级、换线后旧页确认退回、读卡员补录、新页确认、确认后再次换线
仍按确认时站序展示。演示库会另存到 `smoke-data/judging.db`。

## 目录

```
app/
  __init__.py      应用工厂
  db.py            SQLite 连接与建表
  matching.py      匹配、备份建议、完整裁决演算（纯函数，无 Web 依赖）
  routes.py        路由与裁决事务
  templates/       补判页面
tests/             单元 + 端到端测试
smoke_demo.py      真实 HTTP 冒烟脚本（旧数据卷演示）
Dockerfile, docker-compose.yml, wsgi.py, run.py
```

## 待补 / 已知边界

- 角色切换只是 session 标志，没有登录认证与权限体系；正式使用需加账号登录。
- 本机环境没有 Docker 守护进程，镜像未在本机实际构建；Dockerfile/compose 仅做了
  语法与结构检查（YAML 可解析、命令与端口/卷结构核对），功能验证通过本地
  gunicorn + 完整 pytest + `smoke_demo.py` 真实 HTTP 冒烟完成。
  在有 Docker 的机器上请以 `docker compose up --build` 再确认一次。
- 路线版本以“站号序列相对当前路线是否变化”为准：原样保存不推进；改回以前用过的
  内容仍算一次变化（会让旧页退回复核）。这是有意的保守策略。
- 升级回填 `course_json` 只保留已认定的站号；若旧库 `assignment_json` 损坏，
  展示会退化为空站序（不会误用现行路线），需人工核查该卡。
- 秒数按整数处理；若需要毫秒级精度，需把 `seconds` 改为 REAL 并同步调整校验。
- 单机 SQLite 已用 `BEGIN IMMEDIATE` + `busy_timeout` 串行化写事务；仍不支持多实例
  同时写同一个卷，也没有分页与并发编辑保护，适合小规模补判台场景。
- 读卡员补录编号的分配仍是“读最大值 +1 后插入”，同一张卡同一来源的并发补录
  理论上仍可能撞唯一索引（会 500，不会写坏数据）；当前场景按单读卡员顺序录入设计。
