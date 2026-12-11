# 整数旧存量 × 数字字符串新名字：兼容期读写对账

## 1. 背景与缺陷根因

旧档案把处理状态存在**整数列**里；兼容发布时，新接口改用**看起来像数字的字符串公开名字**，
并且为了不整表回填，新名字仍然映射到原来的物理整数：

```ruby
enumerize :status, in: { '1': 1, '2': 20, review: 2 }
```

注意公开名字 `"2"` 的字符串形式恰好等于旧状态 `:review` 的物理键（整数 `2`）。

修复前 `Enumerize::Attribute` 把「公开名字」和「物理值」塞进**同一个扁平哈希**：

```ruby
@value_hash = Hash[@values.map { |v| [v.value.to_s, v] }] # 物理值先放
@value_hash.merge! Hash[@values.map { |v| [v.to_s, v] }]   # 公开名字后放，撞键时覆盖
```

于是键 `"2"` 只剩一个条目：物理 `2`（review）被公开名字 `"2"`（物理 20）遮蔽。
后果正是题面描述的——**写入与随后查询落在不同状态**：

- 旧存量里物理 `2` 的 review 行，读回时被解释成公开名字 `"2"`（含义是物理 20）；
- 表单提交数字名字 `"2"` 与按旧整数 `2` 的查询命中同一键，两类行被混到同一公开状态。

## 2. 修复：两个命名空间 + 读/写两条解析路径

`lib/enumerize/attribute.rb` 现在维护两个独立哈希：

| 哈希 | 键 | 用途 |
| --- | --- | --- |
| `@value_hash` | 公开名字 `to_s` | 表单/参数等外部输入 |
| `@physical_value_hash` | 物理值 `to_s` | 数据库列读回 |

并提供语义明确的入口：

| 方法 | 解析顺序 | 典型调用点 |
| --- | --- | --- |
| `find_value_by_physical_value` | 仅物理命名空间 | 列反序列化、reader、`Set.from_persisted` |
| `find_value_by_name` | 仅公开名字命名空间 | 需要严格按名字解释时 |
| `find_value_for_assignment` | 整数 token 严格走物理；字符串/符号名字优先、物理兜底 | setter、`serialize`、`cast`、`update_all`、scope |
| `find_value` | 物理优先，名字兜底 | 仅保留的通用入口（`method_missing` 已先用名字哈希守卫） |

校验（`base.rb`/`sequel.rb`）、默认值（`find_default_value`）、`Set` 的相等/包含判断都改走
`find_value_for_assignment`，因为它们接收的是公开名字输入，不能让物理键遮蔽。

### 为什么赋值必须按运行时类型区分

整数列物理上存的是 `Integer`。因此同一个数字的两种 token 语义不同：

- `String`/`Symbol`（`"2"`、`:"2"`）来自表单参数、JSON、新公开 API —— 是**公开名字**；
- `Integer`（`2`）来自旧调用方、裸 SQL 值 —— 是**旧物理码**。

若赋值时无条件"名字优先"，整数 `2` 会被数字名字 `"2"`（物理 20）劫持，旧整数写入就会落到
错误状态。`find_value_for_assignment` 因此先判断 `value.is_a?(Integer)`：整数严格在物理命名空间
解析，字符串/符号才在名字命名空间解析。字符串列的普通枚举（名字与物理值相同）不受影响。

各 ORM 接入点据此归位：

- ActiveRecord `Type#deserialize` / `cast` 的 subtype 转换结果走**物理**命名空间；
  `serialize`、赋值走 `find_value_for_assignment`；`RelationMethods#update_all` 同步。
- ActiveModel `Type#deserialize` 走物理命名空间，`cast`/`serialize` 走赋值命名空间。
- 三个 ORM 的 scope（AR / Sequel / Mongoid）改用 `find_values_for_assignment`，
  公开查询参数按名字解释、旧整数仍被接受。
- 多值枚举新增 `Enumerize::Set.from_persisted`，从列加载严格走物理命名空间；
  普通 `Set.new`（表单写入）仍走赋值命名空间。

## 3. 逐项对账（无需回填整表）

声明 `{ '1': 1, '2': 20, review: 2 }`，物理列保持原有整数：

| 场景 | 输入 | 物理持久化 | 公开读回 | 是否一致 |
| --- | --- | --- | --- | --- |
| 旧存量 review 行 | 列里已是 `2` | `2`（不动） | `review` | ✅ 不再被 `"2"` 遮蔽 |
| 旧存量普通行 | 列里已是 `1` | `1`（不动） | `'1'` | ✅ |
| 表单数字名字 | `status='2'` | `20` | `'2'` | ✅ |
| 数字字面整数 | `status=20` | `20` | `'2'` | ✅ 与名字写入同物理值 |
| 旧整数写 review | `status=2` / `:review` | `2` | `review` | ✅ |
| 无效状态 | `status='99'` | 不写入 | `nil` + 校验失败 | ✅ |
| 表单保留已下线旧值 | 列里 `99`（未声明） | 保留原值 | `nil`，不抛异常 | ✅ |

关键不变量：**同一物理整数，无论经名字还是经整数写入，读回都是同一公开状态**；
整个兼容期不需要任何 `UPDATE` 回填。

## 4. 索引与批量读取

- scope 最终仍生成 `WHERE "work_orders"."status" = <物理整数>`，
  与旧整数查询是**同一列、同一索引级别**；集成测试用 `EXPLAIN QUERY PLAN`
  断言命中 `index_work_orders_on_status`。
- `update_all` 只把公开名字映射成物理整数一次再下发单条 SQL，
  不逐行实例化、不逐条重新加载声明。
- 批量 `to_a` 时所有记录共享同一个 `enumerized_attributes[:status]` 对象，
  枚举声明只构建一次，行解析不触发额外查询（无 N+1）。

## 5. 多人更新

- 乐观锁：两个进程各持一份记录，先提交者成功；后提交者因 `lock_version`
  不匹配抛 `ActiveRecord::StaleObjectError`，不会用陈旧状态覆盖新状态。
- 条件更新：`where(status: <旧物理值>).update_all(...)` 以受影响行数判定胜负，
  第二个写者得到 `0` 行，物理列保持先到者的状态。

## 6. 测试

- `test/legacy_numeric_name_test.rb`：`Attribute` 层命名空间分离、赋值语义、
  未声明旧值、纯 Ruby 对象读写往返。
- `test/legacy_numeric_name_activerecord_test.rb`：真实 SQLite + ActiveRecord，
  覆盖旧数据、数字字面、新名字、无效状态、scope 索引、`update_all`、
  乐观锁/条件更新并发、批量加载共享声明。

> 说明：当前沙箱无 Ruby 运行时且离线，无法在此执行 minitest。
> 解析语义已用等价移植脚本逐场景对账（物理/名字哈希、读写往返、冲突遮蔽、
> 未声明值），所有现有常见场景（字符串列、`{active:1}` 整数枚举、布尔枚举）
> 的期望均保持不变。
