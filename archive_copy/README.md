# 归档材料复制为新申请（Flask 管理端 + sqlite3 事务 + 边侧通知）

一个不依赖 ORM 的可运行示例，用真实 Flask 管理表单、真实数据库事务和边侧
通知，验证“把一册归档材料复制为新申请”时的继承边界。

## 需求与实现对照

| 需求 | 实现位置 |
| --- | --- |
| 主记录与附属条目使用范围不同，分别核对允许继承的字段 | `service.copy_application` 中对主记录 `scope` 与每个 attachment 的 `scope` 分别校验；表单页 `load_source_for_form` 逐项标注 `inheritable` |
| 页面清空可选字段，保存不得从原申请回填 | 表单 `body` 原样进入 `CopyFormData`，插入新申请时只使用表单值，从不回退到 `source`（测试 `test_cleared_optional_field_stays_empty_never_refilled`） |
| 附属条目/备注显式勾选携带，未勾选即明确删除 | 勾选框未选中时提交空列表；新申请只插入勾选项，其余条目对新申请不存在（`test_unchecked_attachments_are_explicitly_absent`） |
| 提交前来源被其他流程改变（状态/内容/备注撤回） | 打开页面生成 `SourceSnapshot`（status + updated_at + 每条备注状态），提交时在事务内重读并逐项比对，不一致即拒绝（`test_concurrent_*`） |
| 已撤回备注不得进入新申请 | 表单页禁用撤回项；服务层再次以数据库当前状态为准拦截，覆盖并发撤回 |
| 无权限的原对象不可继承 | 按用户 `scopes` 校验主记录与每条附属条目；页面禁用并提示，绕过表单直提也由服务层拒绝并留失败审计 |
| 新申请只能含本次允许的内容 | 所有写入在同一事务，校验全部通过后才插入；任何失败整体回滚，无半成品（`test_failure_rolls_back_partial_inserts`） |
| 原申请成功/失败后均可复查 | 来源行从不修改；每次尝试写 `copy_batches`（含来源快照、勾选项、失败原因），成功/失败都推 `notifications`，详情页与审计页可复查 |
| 原件条目很多只带几项时，查询/加载范围随选择增长 | `fetch_attachments_by_selection` / `fetch_remarks_by_selection` 用 `WHERE application_id=? AND id IN (?,?...)`，空选择不发查询；测试断言 SQL 含 `IN (`、参数数与加载行数等于选择数（`tests/test_query_scope.py`） |

## 目录

```
archive_copy/
  db.py        # sqlite3 连接、显式事务、表结构与基础写入
  service.py   # 复制业务规则、快照并发检测、范围查询、审计、通知
  forms.py     # 实际管理表单（取值/必填/多选/快照校验）
  app.py       # Flask 路由：列表、详情复查、复制表单、审计、通知
  seed.py      # 演示数据（main/att 不同范围 + 已撤回备注）
  templates/   # 含边侧通知栏的页面
tests/         # 28 个测试：服务层规则、查询范围、Flask 端到端
run_demo.py    # 启动演示（/tmp/archive_demo.sqlite）
```

## 运行

```bash
# 仅需 flask + pytest（标准库 sqlite3 负责数据库）
python run_demo.py                     # 启动后访问 http://127.0.0.1:5000
python -m pytest tests/ -q             # 28 passed
```

演示流程：
1. 以 `alice`（main+att 权限）或 `bob`（仅 main）登录；
2. 打开原件“复制为新申请”，清空正文、只勾选个别附属条目后保存；
3. 尝试勾选/直提已撤回备注、无权限条目，观察拒绝提示与边侧失败通知；
4. 在审计批次页查看成功与失败尝试，在详情页确认原件始终可复查。

## 关键设计说明

- **事务边界**：`db.transaction` 用 `BEGIN IMMEDIATE`，成功才 commit，
  异常一律 rollback；失败审计与通知在回滚后的独立事务写入，因此失败
  本身也可追溯，而业务库不会留下半成品。
- **快照而非加锁**：以 `status + updated_at + 备注状态集合` 作为乐观并发
  凭证，隐藏字段随表单提交，服务端只信数据库当前状态。
- **范围查询**：附属条目按勾选 ID 做 `IN` 查询并附带归属条件，既防止
  跨申请伪造 ID，又保证加载量与选择数线性相关。
