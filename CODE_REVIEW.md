# 代码评审报告

> **最新结论（第二轮复审）：原 7 项 bug 的主路径修复有效，42 条回归与模块自测全绿；但新确认 5 个残留 correctness 问题，暂不能直接宣布“全部修复”。先完成文末的小型收尾补丁，再进入 Streamlit。第二轮复审与下一阶段框架见文末。**

- 角色：仅评审员（bug 检查与建议）和总指挥官（框架与实施指导）
- 约束执行：未修改任何业务代码；本文件是唯一评审沟通记录。

## 第一轮评审（修复前历史记录）

- 评审日期：2026-11-08
- 范围：`agent/core.py`、`agent/detectors.py`、`agent/replay.py`、`game/sokoban.py`、`game/guess.py`、`hosts.py`
- 首轮总结：**现有自测全部通过，但新确认 7 项问题：P1 三项、P2 三项、P3 一项。当前版本不宜仅凭退出码 0 判断“记录可信、缺陷复现成功”。**

## 一、指挥官结论

优先修复回放判定可信度，再补试玩崩溃采集，最后处理宿主边界与 CLI 体验。

1. **第一批必须修**：伪造 `meta.status` 可被报成“已复现”；info 篡改仍退出 0；试玩阶段宿主崩溃没有记录。
2. **第二批应修**：done 后读取 legal 导致回放误崩；开放推箱子关卡可以越界；`meta.done/meta.steps` 不校验。
3. **第三批收尾**：负数 `--max-steps` 输出 traceback；处理已记录但尚未解决的并发写入、先写后校验等风险。
4. 每修一项必须增加独立回归用例，不能只依赖当前 `__main__` 自测。

---

## 二、已确认 bug

### P1-1：伪造 `meta.status` 会制造“已复现”的假缺陷，退出码仍为 0

**直接结论：这是回放独立性问题。回放遍使用了记录里的 `meta.status`，导致同一份被篡改的元数据同时影响离线遍和回放遍，假缺陷可以自我复现。**

位置：

- `agent/replay.py:418`：读取记录中的 `meta_status`。
- `agent/replay.py:451`、`agent/replay.py:512`：把该值传给回放检测上下文。
- `agent/detectors.py:529-532`：仅凭 `ctx.status == "deadlock"` 或 `"solved"` 就可触发缺陷。
- `agent/replay.py:624-631`：同类型、同 step、同位置即进入 `reproduced`。
- `agent/replay.py:1054-1060`：`reproduced` 不影响退出码。

最小复现结果：

- 原记录：`runs/demo.json`，真实末帧 `done=False`，真实合法动作为 `['UP', 'DOWN', 'RIGHT']`。
- 仅把 `record['meta']['status']` 改为 `'deadlock'`，动作和状态不变。
- 实际结果：`replay.status='ok'`；末帧仍有三个合法动作；生成 `deadlock @step 200`；桶为 `reproduced`；`position_ok=True`；退出码为 **0**。

影响：

- 报告会把纯粹的状态标签篡改误认为游戏缺陷复现成功。
- `status='solved'` 与 `done=False` 的组合也会以相同机制影响两遍判定。
- 当前“已复现”结论不能证明缺陷来自 Adapter 的真实行为。

修复方向：

1. 明确分离 `recorded_status` 与 `observed_status`。
2. 离线遍可以使用 `recorded_status`；回放遍必须使用由回放状态与 legal 推导出的 `observed_status`。
3. 末帧额外比较记录声明与真实结果；不一致应记入 `meta_mismatches`，使结果非 OK、退出码非 0。
4. 不能只删掉回放遍的 `meta_status` 而不加元数据校验，否则会由“误报”变成“漏报”。

必须新增的回归测试：

- `max_steps` 篡改成 `deadlock`，但末帧 legal 非空：不得出现 `reproduced deadlock`。
- `max_steps` 篡改成 `solved`，但末帧 `done=False`：必须报告元数据不一致。
- 真正 `done=False + legal=[]`：仍应通过真实 legal 检出死局。

---

### P1-2：info 被篡改后仍显示 `status='ok'` 并退出 0

**直接结论：代码已经发现 info 不一致，但它只进入备注，不影响回放状态和两个 CLI 的退出码。CI 会把损坏记录当成功。**

位置：

- `agent/replay.py:488-491`：收集 `info_mismatches`。
- `agent/replay.py:524-525`：只有状态 `mismatches` 会把结果改成 `REPLAY_MISMATCH`。
- `agent/replay.py:1054-1060`：退出码未检查 `info_mismatches`。
- `hosts.py:170-176`：宿主入口同样未检查 `info_mismatches`。

最小复现结果：

- 对 `runs/demo.json` 仅反转 `infos[0].moved`。
- 实际得到：`info_mismatches=[{'step': 1, ...}]`。
- 同时得到：`status='ok'`、`findings=0`、`agent.replay` 退出码 0、`hosts` 退出码 0。

影响：

- `moved/pushed/action` 的证据已被证明不一致，但自动流程仍返回成功。
- 用户只看终端摘要或 CI 退出码时会漏掉问题。

修复方向：

- 任一 `info_mismatches` 存在时，将结果设为非 OK；可复用 `REPLAY_MISMATCH`，或增加明确的 `REPLAY_INFO_MISMATCH`。
- `agent.replay._exit_code()` 与 `hosts._exit_code()` 必须采用同一判断，避免两个入口再次漂移。
- 同时补“缺字段”校验，见“已知风险 4”。

必须新增的回归测试：分别篡改 `action/moved/pushed`，断言报告非 OK 且两个入口退出码均为 1。

---

### P1-3：试玩阶段 Adapter 崩溃会直接中断，无法留下缺陷记录

**直接结论：回放能捕获 crash，但真正自动试玩时 `adapter.step()` 没有异常采集；宿主一崩，`Agent.run()` 就没有 `RunResult`，宿主入口也不会写记录或报告。**

位置：

- `agent/core.py:232`：直接调用 `adapter.step(action)`，没有 crash 结果路径。
- `agent/core.py:40-42`：运行结局只有 `solved/deadlock/max_steps`，没有 `crash`。
- `hosts.py:193`：`Agent(...).run(...)` 在异常处理之外。
- `hosts.py:197-203`：只有 `run()` 正常返回后才保存记录并回放。

最小复现结果：

- 注入一个 `step('GO')` 抛出 `RuntimeError('host crashed')` 的合法 Adapter。
- `Agent(adapter).run(1)` 直接抛出 `RuntimeError`，没有 `RunResult`，也没有可回放的崩溃帧记录。

影响：

- 工具最需要采集的“宿主运行期崩溃”反而无法形成缺陷复现产物。
- 已成功执行的前缀动作也随异常丢失，无法定位首次崩溃动作。

修复框架（先改契约，再写实现）：

1. 增加 `STATUS_CRASH`。
2. `RunResult`/记录增加独立 `crash` 信息：`frame`、`attempted_action`、`error_type`、`error`。
3. 失败动作不要强行追加进 `actions/states/infos`，继续保持三数组等长；将未遂动作放在 `crash.attempted_action`。
4. `Agent.run()` 捕获 Adapter 边界异常并返回 crash 记录；`hosts` 保存该记录，再用同一回放链路判断是否在相同帧、相同动作崩溃。
5. `hosts` 最外层仍应兜底意外异常，避免裸 traceback，但不能用它替代结构化 crash 记录。

必须新增的回归测试：reset crash、get_state crash、get_legal_actions crash、第 N 步 step crash；验证前缀记录保留、崩溃动作准确、同种子可复现。

---

### P2-1：回放在 `done=True` 后仍调用 `get_legal_actions()`，与 Agent 的 done 优先语义不一致

**直接结论：一个开局即 done、且 done 后不提供 legal 的 Adapter，可以被 Agent 正常判为 solved，却被同一个通用回放器误判为 crash。**

位置：

- `agent/core.py:208-218`：Agent 先判断 done，再读取 legal，语义正确。
- `agent/replay.py:440-442`：初始帧未先判 done 就读取 legal。
- `agent/replay.py:493-501`：每步后也未先判断 `next_state.done` 就读取 legal。

最小复现结果：

- 自定义 Adapter：`state={'step_count': 0, 'done': True, 'raw': {}}`；`get_legal_actions()` 在 done 后抛异常；`step()` 不应调用。
- `Agent.run()` 返回 `status='solved'`。
- `replay()` 返回 `status='crash'`，错误来自 `get_legal_actions()`。

影响：

- 通用 Adapter 契约在两个核心模块中不一致，换宿主时会产生隐性适配要求。
- 正常通关记录可能被误判为回放失败。

修复方向：

- 初始帧与每步后都先判断 done；done 后不得再要求 Adapter 提供 legal。
- 此时检测上下文可传 `legal=None`，死局检测器对 `done=True` 本来就不会误报。
- 增加“0 步即通关且 done 后 legal 抛异常”和“动作后通关且 done 后 legal 抛异常”两条测试。

---

### P2-2：推箱子允许开放边界，玩家和箱子可以离开地图

**直接结论：自定义关卡只校验等宽、角色和配平，不校验封闭边界；移动与推箱也只看墙，不看地图范围。**

位置：

- `game/sokoban.py:26-72`：关卡解析没有边界封闭校验。
- `game/sokoban.py:127-134`：合法动作只判断墙和箱子，没有 `0 <= row < height`、`0 <= col < width`。
- `game/sokoban.py:152-162`：实际移动同样没有边界检查。

最小复现结果：

```python
env = SokobanAdapter(SokobanGame(['@ $.']))
env.step('LEFT')
```

返回状态中的 `player_pos == [0, -1]`，且 `info.moved=True`。这已经违反检测器所要求的地图坐标范围。

影响：

- 非法状态会进入记录；负坐标还可能被 `render()` 当作 Python 负索引画到另一端。
- 箱子也可被推出地图，后续检测和渲染结果不可信。

修复方向（二选一，需在项目层明确规则）：

- **推荐**：把地图外一律视为墙，在 legal 与 step 共用边界判断；同时保留自定义开放关卡能力。
- 或者要求关卡必须封闭，在 `_parse_level()` 拒绝开放边界；仅做此方案会让校验更严格，但实现简单。

必须新增四个方向的玩家越界测试，以及箱子向四个方向被推出地图的测试。

---

### P2-3：`meta.done` 与 `meta.steps` 完全不校验，损坏记录仍可全绿

**直接结论：记录容器校验只检查 meta 是 dict，没有核对声明的完成状态、步数与真实轨迹。**

位置：

- `agent/replay.py:240-253`：接受任意 meta 内容。
- `agent/replay.py:276-282`：只读取 `meta.status`。
- `agent/replay.py:524-525`：状态帧一致即可保持 OK，不检查元数据一致性。

最小复现结果：

- 对 `runs/demo.json` 同时设置：`meta.done = not 实际末帧 done`；`meta.steps = len(actions) + 1`。
- 实际结果：`status='ok'`、`mismatches=[]`、`findings=0`、退出码 0。

影响：

- 记录摘要与轨迹互相矛盾，但报告仍声称顺利。
- 下游若读取 `meta.done/meta.steps`，会得出与真实状态不同的结论。

修复方向：

- 校验 `meta.done` 是否为 bool 且等于末帧 `done`。
- 校验 `meta.steps` 是否为非负 int 且等于 `len(actions)`。
- 校验 `meta.status` 的枚举值与末帧语义；与 P1-1 共用 `meta_mismatches`，不要分散成多套结论。
- 元数据问题应形成明确报告，而不是静默通过或仅打印提示。

---

### P3-1：负数 `--max-steps` 产生未处理 traceback，且退出码语义不统一

**直接结论：CLI 接受负整数，随后在 Agent 构造时抛 ValueError；没有转成用户友好的参数错误或约定的退出码 2。**

位置：

- `hosts.py:418-421`：只使用 `type=int`，未限制非负。
- `hosts.py:193`：Agent 创建与运行不在异常处理内。
- `agent/core.py:180-181`：负数按设计抛 ValueError。

实测命令：

```bash
python -m hosts --host guess --max-steps -1
```

结果：输出完整 traceback，进程退出码为 1；这不是文档约定的“装配/参数/IO 失败退出 2”。

修复方向：

- 在 argparse 层使用“非负 int”类型校验，或捕获该 ValueError 并返回 2。
- 同一区域顺便覆盖第二次 `spec.make_adapter()`（`hosts.py:203`）的装配异常；目前只保护了第一次工厂调用。

---

## 三、已文档化但仍未解决的风险

以下不是本轮新发现，不应被遗忘，也不要重复当成新 bug 上报：

1. **固定临时文件名存在并发互踩**：`agent/core.py:269` 使用 `target.name + '.tmp'`；并行写同一路径可能互相替换或删除临时文件。建议唯一临时名 + 同目录 `os.replace`。
2. **先写记录再回放**：`hosts.py:197-203` 与 `agent/core.py:383-400` 都会先覆盖记录；应先校验再替换正式产物，或明确写独立新文件。
3. **`new` 缺陷不影响退出码**：`agent/replay.py:1054-1060`、`hosts.py:170-176`。若用于 CI，建议提供严格模式：`new > 0` 返回 1；至少不能让调用方误以为 0 代表完全无缺陷。
4. **info 缺字段被静默跳过**：`agent/replay.py:659-671` 只比较两边都有的键。记录侧缺少 `action/moved/pushed` 应报记录契约错误；回放侧缺失则需按通用 Adapter 契约明确哪些字段可缺省。
5. **max_steps 优先于 deadlock**：`agent/core.py:213-225` 在检查 legal 前先判上限，`max_steps=0` 的初始死局会标成 `max_steps`。需产品层明确优先级，并补测试固定语义。

---

## 四、架构与检测覆盖建议

### 1. 统一“禁止 game import”的文档口径

`CONTEXT.md:10`、`CONTEXT.md:20` 字面禁止 `agent/` 下任何 game import；但实际存在：

- `agent/core.py:375`
- `agent/replay.py:1094`

后文又明确允许这两个 `__main__` 装配点。建议把铁律改清楚：**Agent 核心库与通用回放逻辑不得依赖具体游戏；仅 CLI 装配入口允许函数内延迟 import，且不得进入通用类/函数。** 当前不需要为这条字面矛盾盲目重构代码。

### 2. 回放结果建议统一成四类事实，避免继续堆备注

建议框架保持以下数据彼此独立：

- `state_mismatches`：真实状态帧与记录不一致。
- `info_mismatches`：动作/移动/推箱证据不一致。
- `meta_mismatches`：状态、步数、宿主声明与轨迹不一致。
- `findings`：检测器缺陷及三桶复现结果。

任何前三类非空都必须使“记录校验顺利”为假；缺陷是否存在与记录是否可信不要混为一个 `ok`。

### 3. 推箱子检测覆盖可后续增强，但不阻塞上述 bug 修复

当前未覆盖：玩家在墙内、玩家与箱子重叠、墙/目标越界、初始箱子与目标配平、真正的推箱子死角死局。它们属于检测能力扩展，不应与本轮已确认的正确性 bug 混在同一批修改里。

---

## 五、验证记录

### 现有自测

以下命令本轮均实际执行并通过：

```bash
python -m agent.detectors
python -m agent.replay --self-test
python -m hosts --self-test
```

结果：

- 检测器：10/10 种 defect type 覆盖通过，异常兜底通过。
- 回放：happy path、状态篡改、0 步死局三项通过。
- 宿主：注册表、双宿主、Path 契约、分组隔离、宿主提示等全部通过。

**结论：现有自测全绿，但没有覆盖本报告的最小复现场景，不能据此否定上述 bug。**

### 本轮额外最小验证

已实际验证：

- 篡改 `infos[0].moved`：发现 diff，但两个退出码均为 0。
- 篡改 `meta.status='deadlock'`：在 legal 非空时仍得到 `reproduced`，退出码 0。
- 同时篡改 `meta.done/meta.steps`：无 mismatch、无 finding、退出码 0。
- 开局 done 且 done 后 legal 抛异常：Agent solved，replay crash。
- 开放推箱子关卡向左移动：玩家坐标变为 `[0, -1]`。
- Adapter 在试玩 step 崩溃：异常直接外抛，无 `RunResult`。
- `--max-steps -1`：裸 traceback，退出码 1。

---

## 六、实施顺序与验收门槛

### 阶段 A：先保证“回放结论可信”

实施项：P1-1、P1-2、P2-3，以及已知风险 4。

验收门槛：

- 状态、info、meta 任一项被篡改都不能退出 0。
- 回放检测上下文不再直接信任记录声明的运行状态。
- 真死局、假通关、正常通关的既有语义不回归。

### 阶段 B：保证“试玩崩溃可采集、可复现”

实施项：P1-3。

验收门槛：

- 第 N 步 crash 能保留前 N-1 个成功动作及状态。
- 报告包含失败动作、帧号和异常。
- 同种子、同动作前缀在相同帧复现 crash；不同崩溃位置不得误判为同一复现。

### 阶段 C：统一 Adapter 与宿主边界

实施项：P2-1、P2-2、P3-1。

验收门槛：

- done 后不再调用 legal 或 step。
- 玩家和箱子任何时刻都不能离开地图。
- 所有非法 CLI 参数都无裸 traceback，退出码符合统一约定。

### 阶段 D：处理工程风险

实施项：唯一临时文件、先校验后覆盖、CI 严格模式、max_steps/deadlock 优先级决策。

完成每阶段后，至少重跑本文件第五节的命令及对应新增回归测试。业务代码修改应交由实施人员完成，本评审不直接改动。

---

# 第二轮复审（其他 AI 修复后）

## 七、复审结论

**直接结论：修复有效，但“7 项 bug 全部修复”的说法目前不成立。原问题的主路径已修好，新增回归也全绿；本轮通过边界输入又确认 5 个残留问题，其中 4 个会影响复现身份、记录可信度或合法 crash 的退出码。**

本轮实际执行：

```bash
python tests/run_regression.py
python -m agent.replay --self-test
python -m hosts --self-test
```

结果分别为：42/42、7/7、10/10 通过。测试全绿是事实，但部分断言只检查“目标现象出现”，没有检查“额外假缺陷不存在、退出码正确、备注没有反话”。

### 原问题验收表

| 原项目 | 复审结论 | 说明 |
|---|---|---|
| P1-1 meta.status 伪造 | **部分通过** | 非零动作主路径已修；零动作记录仍可绕过观测结局比对 |
| P1-2 info 篡改仍成功 | **通过** | `info_mismatch` 与统一退出码已生效 |
| P1-3 试玩 crash 无记录 | **部分通过** | step/legal 主路径可采集复现；早期 crash、调用阶段身份和异常类备注仍有缺口 |
| P2-1 done 后读取 legal | **通过** | 0 步通关与动作后通关均有回归 |
| P2-2 开放关卡越界 | **通过** | legal/step 共用地图边界，四方向有回归 |
| P2-3 meta 基础校验 | **主路径通过，需补 max_steps** | done/steps/status 已查；max_steps 缺失、负数和截断语义未查 |
| P3-1 非法 CLI 步数 | **通过** | argparse 拒绝并退出 2 |
| 5 项工程风险 | **主路径通过** | 唯一临时名、suspect、strict、info 缺键、max_steps 优先级均有回归 |
| 检测器扩展 | **通过当前覆盖范围** | 14 种 type；角落死局仅覆盖静态直角，不应宣传为全部死局 |

---

## 八、修复后新确认的 5 个残留问题

### R-P1-1：零动作记录没有执行“记录结局 vs 回放观测结局”比较

**直接结论：P1-1 只修好了非零动作记录。`total == 0` 时，观测结局只被临时传给检测器，没有写入外层 `observed_status`，后面的 meta 比对被跳过。**

位置：

- `agent/replay.py:710`：外层 `observed_status = None`。
- `agent/replay.py:765-767`：零动作时直接调用 `_derive_observed_status(...)`，返回值只进 `CheckContext`。
- `agent/replay.py:893-908`：只有外层 `observed_status is not None` 才追加 `observed_mismatch`。

最小复现：

1. 用 `done=False、legal=[]、max_steps=200` 的 Adapter 生成真实 **0 步 deadlock** 记录。
2. 仅把 `meta.status` 改成 `max_steps`。
3. 实测结果：`replay.status='ok'`、`meta_mismatches=[]`、`findings=[('new','deadlock')]`、默认退出码 **0**。

影响：零动作记录的结局标签仍可伪造；默认非 strict 模式会全绿通过。

修复方向：

- 零动作分支先把推导结果赋给外层 `observed_status`，再传给检测器，与非零动作共用后面的 meta 比对。
- 新增双向测试：`deadlock -> max_steps` 和 `max_steps -> deadlock`，不能只测第一轮已有的 200 步记录。

---

### R-P1-2：crash 身份缺少调用阶段，reset/get_state/legal 可互相冒充复现

**直接结论：当前 crash 只有 `frame/attempted_action/error_type/error`。在帧 0，reset、get_state、get_legal_actions 的 `attempted_action` 都是 None，所以同异常类就能被当成同一条崩溃，即使实际坏在不同接口。**

位置：

- `agent/core.py:214-239`：crash 记录没有 `operation`。
- `agent/replay.py:714-725`：匹配只检查帧和动作，不检查调用阶段。
- `agent/replay.py:944-959`：`adapter_crash` 身份只带异常类，没有调用阶段。

最小复现：

- 记录侧：`reset()` 抛 `RuntimeError('same')`。
- 回放侧：reset 正常，但 `get_state()` 抛同类 `RuntimeError('same')`。
- 实测：`adapter_crash @step 0` 被放入 **reproduced**。

影响：不同缺陷位置被误判为同一复现，违反“同位置触发同一缺陷”的核心铁律。

修复方向：

- crash 契约增加 `operation`，枚举为 `reset / get_state / get_legal_actions / step`。
- Agent 各异常边界写准确 operation；回放匹配与 `_identity()` 都把 operation 纳入身份。
- 增加“reset 记录 + get_state 回放”“reset 记录 + legal 回放”交叉测试，均不得 reproduced。

---

### R-P1-3：`meta.max_steps` 未校验，缺失、负数、截断记录都能退出 0

**直接结论：当前结构校验没有检查 `meta.max_steps`；观测推导又直接信任这个值。更严重的是，`status=max_steps` 不要求 `steps == max_steps`，所以一段尚未到上限的截断轨迹也能自称正常结束。**

位置：

- `agent/replay.py:329-466`：结构校验覆盖 done/steps/status/crash，没有 max_steps。
- `agent/replay.py:479-481`：直接使用记录里的 max_steps 推导结局。
- `agent/replay.py:893-908`：推不出 observed_status 时不报不一致。

三组实测：

| 篡改 | 实际结果 |
|---|---|
| 删除 `meta.max_steps` | `status='ok'`、无 meta mismatch、退出 0 |
| 设置 `meta.max_steps=-1` | `status='ok'`、无 meta mismatch、退出 0 |
| 200 步记录截成 100 步，保留 `status=max_steps、max_steps=200`，仅同步 `steps=100` | `status='ok'`、无 findings、退出 0 |

修复方向：

1. max_steps 必须存在、为非 bool 的非负 int。
2. 所有记录应满足 `steps <= max_steps`。
3. `status=max_steps` 必须满足 `steps == max_steps`；deadlock/crash 必须满足 `steps < max_steps`；solved 允许 `steps <= max_steps`，因为最后一步到达上限时 Agent 仍按 done 优先判 solved。
4. 观测结局推导演算只使用已通过结构校验的 max_steps；无法推导且与声明矛盾时不得静默 OK。

---

### R-P1-4：reset/get_state crash 会额外制造 `state_missing`，导致合法复现退出 1

**直接结论：Agent 在拿不到初始状态时用 `{}` 占位，离线遍却把这个占位符当真实游戏帧检查，产生一条并不存在的 `state_missing`。crash 本身能复现，但额外假缺陷使退出码变成 1。**

位置：

- `agent/core.py:212`、`agent/core.py:223-239`：`initial_state` 默认 `{}`，早期 crash 也照此落盘。
- `agent/replay.py:585-600`：离线遍无条件把 initial_state 当真实帧跑检测器。
- `agent/replay.py:727-739`：reset/get_state crash 时没有回放状态可对应。
- `agent/replay.py:1022-1030`：`position_ok=None` 也会走 else 写成 True，进一步造成位置证据误导。

最小复现结果：

- `adapter_crash`：`reproduced`。
- 同时多出 `state_missing`：`not_reproduced`。
- `replay.status='ok'`，但 `exit_code_for(...) == 1`。
- 现有 `P1-3f` 测试仍通过，因为它只断言“crash reproduced 数量为 1、status OK”，没有断言“无额外 not_reproduced、退出码 0”。

修复方向：

- 用 R-P1-2 的 operation 明确区分“未观测到 initial_state”和“观测到了一个空 dict”。reset/get_state 早期 crash 的 `{}` 只是占位，不得进入离线状态检测。
- crash finding 的 `position_ok` 不应在 `None` 时改成 True；没有状态帧就保持 None，位置/前缀一致性单独表达。
- reset 与 get_state 两条测试必须同时断言：crash reproduced=1、其它 findings=0、退出码 0。

---

### R-P2-1：同帧同动作但异常类不同，备注却宣称“复现成功”

**直接结论： buckets 的身份比较会区分异常类，但 `crash_reproduced` 标志不会。于是报告同时出现“not_reproduced + new”和“同帧同动作复现成功”两种相反结论。**

位置：

- `agent/replay.py:714-725`：`_match_recorded_crash()` 不检查 `type(exc).__name__` 就返回 True。
- `agent/replay.py:875-880`：主动 crash probe 对任意异常都设置 `crash_reproduced=True`。
- `agent/replay.py:1140-1145`：该标志直接生成“复现成功”备注，并抑制“未复现”提示。

最小复现：

- 记录侧第三步抛 `RuntimeError('original')`；回放侧同帧同动作抛 `ValueError('different')`。
- 实测：`replay.status='ok'`、findings 为 `not_reproduced + new`、退出码 1；备注却写“回放在同帧、同动作复现了记录声明的 Adapter 崩溃”。

修复方向：

- 只有 frame、operation、attempted_action、error_type 全部一致时才能设置 `crash_reproduced=True`。
- 异常类不同应明确标成“同位置发生不同 crash”，不得生成成功备注。
- 现有 `P1-3d` 需增加备注与 status 断言，不能只检查 reproduced 数量和退出码。

---

## 九、收尾修复的实施指令（交给实施人员）

### 修改顺序（遵守一次只写一个文件）

1. **`agent/core.py`**：给 crash 增加 operation；四个 Adapter 异常边界分别写 reset/get_state/get_legal_actions/step。写完运行现有回归，允许新字段暂未参与比对，但不得改变动作前缀语义。
2. **`agent/replay.py`**：修零动作 observed_status、max_steps 结构语义、crash operation 身份、早期 initial_state 占位、异常类成功标志和 position_ok=None 误导。
3. **`tests/run_regression.py`**：只新增下列边界用例，不删除原有 42 条。
4. 全量验证通过后，再开始 Streamlit；**不要把这五项修复混进 UI 文件。**

### 必补回归清单

- 0 步 deadlock 伪造成 max_steps：必须 meta_mismatch、退出 1。
- 0 步 max_steps 伪造成 deadlock：不得出现 reproduced deadlock。
- max_steps 缺失、bool、负数、小于 steps：全部非 OK。
- 100/200 步却声明 max_steps：必须非 OK。
- reset/get_state crash：只有一条 crash reproduced，无 state_missing，退出 0。
- reset 记录分别用 get_state/legal 同类异常回放：不得 reproduced。
- 同帧同动作不同异常类：不得出现“复现成功”备注。
- crash 没有对应状态帧时：position_ok 不得伪造为 True。

### 收尾验收命令

```bash
python tests/run_regression.py
python -m agent.detectors
python -m agent.replay --self-test
python -m hosts --self-test
python -m agent.core
```

另外，根目录仍有 `_probe_sokoban.py`、`_probe_fs.py`，以及 `runs/_probe_dir/f.txt` 等调试残留。评审不擅自删除；实施人员应把有价值场景并入 `tests/run_regression.py`，其余调试产物在确认后清理，避免进入演示包。

---

# 第 5 步框架与开发基调（Streamlit）

## 十、总指挥官基调

1. **核心先可信，UI 只做展示**：界面不得重新实现状态判断、缺陷复现、退出码或宿主选择逻辑。
2. **薄 UI、厚证据**：首屏突出 replay 状态、mismatch、findings 和 notes，不用漂亮卡片掩盖异常。
3. **确定性优先**：同宿主、同 seed、同 max_steps，UI 与 CLI 必须得到同一轨迹；回放不接 LLM、不接全局随机源。
4. **小步交付**：先完成一次运行与报告下载，再做上传、批量 seed、动画；不在第一版堆功能。
5. **依赖保持最少**：第 5 步只新增 Streamlit；核心库继续只用标准库。
6. **不重写已通过的核心**：除第八节收尾补丁外，Agent、检测器、三桶判定保持冻结。

一句话基调：**这是一个“可演示的缺陷证据工作台”，不是游戏大厅，也不是把 CLI 文本简单塞进网页。**

---

## 十一、推荐框架：一个共享执行服务 + 一个薄 UI 文件

### 文件边界

先在 `hosts.py` 抽取内存执行服务并登记渲染器，再新增根目录 `app.py`。不新建 `ui/` 包，不引入 MVC 分层，当前项目规模不需要。

```text
hosts.py（装配层）
├── HOSTS：Adapter 工厂 + detector groups + 路径 + render_state
├── execute(spec, seed, max_steps) -> (record, replay_result)
├── CLI：负责文件、打印、退出码
└── 不写 Streamlit，不 import streamlit

app.py（唯新增 UI 文件）
├── 读取 HOSTS 与 execute()
├── 管理 session_state 中的 record/report/文本摘要
├── 展示局面、缺陷、备注与下载按钮
└── 不写文件、不判缺陷、不 import game/
```

### `hosts.py` 接口建议

```python
def execute(spec, seed, max_steps):
    record = Agent(spec.make_adapter(), max_steps=max_steps).run(seed).to_record()
    record["meta"]["host"] = spec.name
    replay_result = replay(spec.make_adapter(), record, groups=spec.groups)
    return record, replay_result
```

- `_run_host()` 改为调用 `execute()`，继续负责 suspect、报告落盘、文本和退出码。
- Streamlit 调用同一个 `execute()`，避免复制 Agent→record→replay 的编排。
- `HostSpec` 可增加可选 `render_state`；推箱子/猜谜的 render 仍在装配层延迟 import，UI 只消费字符串。
- 无渲染器的宿主用 JSON state 兜底，不为第二宿主写 UI 特判。

### `app.py` 首版功能范围

**侧栏**

- host 下拉框。
- seed 整数输入。
- max_steps 数字输入，最小值 0。
- strict 复选框，仅影响新增缺陷的提示级别，不改回放事实。
- “运行并回放”按钮。

**主区域**

1. 四个核心指标：运行 status、回放 status、已执行步数、复现/未复现/新增数量。
2. `state/info/meta mismatch` 非空时用醒目错误条展示，不能仅放在折叠 JSON 中。
3. 两个标签页：
   - “局面与结论”：最终局面文本、notes、可读报告。
   - “缺陷明细”：bucket/type/step/severity/detail/reason 表格。
4. “原始记录”和“JSON 报告”两个下载按钮。
5. session_state 只保存 record、report、format_text 结果和本次配置；不要保存 Adapter，不要缓存可变游戏对象。

### 首版明确不做

- 不做自动播放动画和逐步定时器。
- 不做批量 seed 扫描。
- 不做文件上传；先支持运行新局和读取既有记录。
- 不做动态插件加载。
- 不在 UI 自动覆盖 `runs/` 正式记录；运行结果保存在内存，由用户显式下载。
- 不调用 `hosts.main()`：它会 argparse、print、写文件，不是 UI 服务接口。

---

## 十二、Streamlit 验收标准

启动方式建议：

```bash
uv run --with streamlit streamlit run app.py
```

实现后必须在浏览器实际验证，不能只以 import 或编译成功代替：

1. **推箱子主路径**：seed=42、max_steps=200，运行状态与 CLI 一致，报告无异常，局面可见。
2. **第二宿主**：guess、seed=42，2 步 solved，证明 UI 无宿主 if 分支。
3. **零步边界**：max_steps=0，页面正确显示 max_steps 与新增死局提示，不崩溃。
4. **严格模式**：new>0 时有明确警告，但 JSON 中原始三桶数据不被改写。
5. **宿主切换**：不得把上一宿主的局面冒充成本次结果；切换时清理或明确标记旧产物。
6. **重复确定性**：同配置运行两次，record 内容一致；report 的 path 等展示字段不参与轨迹比较。
7. **下载**：record/report 均可被标准 JSON 解析，Path 对象不得进入报告。
8. **异常展示**：mismatch、not_reproduced、new、notes 均在页面可见，无裸 traceback。
9. **回归**：浏览器验证后再跑第九节全部命令，确认 UI 接入没有改变核心行为。

第 5 步完成标志：**双宿主可运行、证据可见、报告可下载、CLI 回归全绿、浏览器主路径实测通过。** 达到后再进入第 6 步 README 与一键启动，不提前扩功能。

---

# 架构评审问答：第 4 步“第二宿主 + hosts.py 注册表”

## 1. 有没有破坏“agent 层不依赖具体游戏”的铁律？

**判断：没有破坏，当前边界成立。**

理由：

- `Agent` 只接收 Adapter，并只调用 `reset/get_state/get_legal_actions/step`；运行策略、状态记录和 crash 采集都不需要知道宿主名称。
- 通用 `replay()` 的 Adapter 与检测器 groups 都由外部传入，回放主流程没有按 `sokoban/guess` 分支。
- `hosts.py` 位于装配层，具体游戏只在工厂函数内延迟 import；这正是依赖注入入口应承担的职责，不属于通用 agent 逻辑反向依赖游戏。
- `agent/core.py` 与 `agent/replay.py` 中的 game import 仅存在于 CLI 装配入口，没有进入通用类或通用回放函数，符合当前已经澄清的铁律。
- 推箱子检测器虽然含有游戏语义，但被隔离在独立 group 中，不 import 游戏实现，也不会默认作用于第二宿主；这属于“可插拔规则”，不是 Agent 对具体游戏的硬依赖。

需要区分：**`agent/` 目录中出现可注册的推箱子检测规则，不等于 Agent 核心依赖推箱子。真正的边界是核心运行与回放不能要求某个具体 Adapter、raw 字段或宿主分支。当前这条边界仍在。**

## 2. hosts.py 注册表与后续 Streamlit 对接会不会冲突？

**判断：注册表本身不会冲突，反而适合作为 UI 的统一入口；真正需要隔离的是 CLI 副作用，不是注册表。**

理由：

- Streamlit 可以直接复用 `HOSTS` 提供宿主选项、Adapter 工厂、检测器 groups、记录与报告配置，不需要维护第二份宿主清单，也不需要为每个游戏写页面分支。
- 注册表把“选择宿主”和“执行游戏”分开，适合 Streamlit 下拉框与按钮驱动；新增宿主时，UI 能随注册表枚举，而不是修改页面逻辑。
- `HOSTS` 在 import 时确定，对当前两个固定宿主没有问题；只有要求运行时动态安装插件时才会成为限制，当前阶段不存在这个冲突。
- 不应让 Streamlit 直接调用 `hosts.main()` 或把 `_run_host()` 当普通服务函数：它们包含 argparse、print、文件落盘和退出码，而 Streamlit 是 rerun + session_state + 页面输出的模型。**这是 CLI 入口与 UI 入口的边界问题，不是注册表模式的问题。**
- 同理，注册表中的默认文件路径不等于 UI 必须写文件；UI 可以使用同一工厂和分组在内存中运行并提供下载，二者不冲突。

## 3. 数字猜谜证明“适配性”够不够？有没有更优选择？

**判断：证明第 4 步所声明的“同 Agent、同回放，换 Adapter 零改动”是够的；证明一个面向更多游戏的通用自动试玩平台则不够。当前步骤没有必要推倒更换。**

理由——它已经足够证明的部分：

- 两个宿主的 raw 结构没有交集，能发现 Agent 或通用回放是否暗中依赖 `player_pos/boxes/walls/goals`。
- 动作空间从方向字符串变为数字字符串，合法动作会随猜测历史收缩，能证明策略与回放不依赖推箱子的动作集合。
- seed 真正决定秘密数字，覆盖了确定性与种子生成路径，而不只是换一张静态地图。
- 猜谜有独立终局、稳定 legal 顺序和不同的 info 字段，能验证通用记录投影、检测器分组隔离及同链路回放。

理由——它不能充分证明的部分：

- 状态转移过于简单，没有空间移动、碰撞、推不动、复杂局面漂移等问题。
- 正常规则下最多十次必通关，无法自然覆盖 `done=False + legal=[]` 的死局、角落死局和多步失败路径。
- 每步 info 与游戏状态都很少，不能充分压力测试丰富 info 丢失、帧证据、渲染差异和复杂状态规范化。
- 秘密数字直接暴露在 raw 中，使其更像接口测试夹具，而不是能证明策略通用性的真实游戏。

**是否有更优选择：有，极简网格迷宫/GridWorld 的证明强度更高，因为它能覆盖空间状态、合法动作随位置变化、碰撞、终局和非 done 死局，同时实现仍然很小。但“更强”不等于“当前必须换”。数字猜谜作为第二宿主已经满足本步验收；更复杂的宿主属于后续增强证明，而不是第 4 步设计缺陷。**

---

# 第 5 步 Streamlit 架构评审（四问）

## 1. app.py 应调哪些 hosts 接口？是否需要补 run_and_replay？

**判断：需要一个面向内存的 `run_and_replay` 服务；app.py 不应调用 `hosts.main()` 或 `_run_host()`。**

理由与最小边界：

- app 可读取 `HOSTS/HostSpec`，用于宿主枚举、取得 groups 和渲染器。
- 新增 `run_and_replay(host, seed, max_steps, policy_factory=None)`，统一完成 Adapter 创建、Agent 运行、meta.host 绑定、独立 Adapter 回放，返回完整 `record + replay_result + report`。可选规划器仍通过现有 `policy_factory` 注入，app 不实例化具体规划器。
- 该函数必须**不 argparse、不 print、不写文件、不决定退出码**；这些继续由 CLI 负责。CLI 与 UI 共用此服务，避免两套运行编排。
- “回放选中缺陷”若要求真正重新执行，而不是仅切换记录帧，再补一个 `replay_finding(host, record, finding)` 服务；app 不能自己循环 Adapter.step。
- 导出只序列化内存 report，不调用 CLI 的正式文件覆盖逻辑。

## 2. 状态可视化如何解耦？

**判断：最小方案是在 `HostSpec` 增加注入式 `render_state`，app 只消费统一文本；不要按宿主名分支。**

理由与最小修改：

- 每个宿主在装配层注册自己的渲染器，具体 render 仍可延迟 import；sokoban 返回 ASCII 网格，guess 返回数字/反馈文本。
- app 对任意宿主只调用同一个 `spec.render_state(state)` 并用统一代码块展示；轨迹列表只读通用字段 `step/action/step_count/done`。
- 这样满足当前可视化要求且改动最小。只有后续确实需要彩色格子、图表时，才把渲染结果升级为 `grid/sequence` 等 UI 中立 ViewModel；首版不必提前抽象。
- 渲染器属于展示适配，不得进入 Agent、回放或检测器，也不能修改 state。

## 3. “回放选中缺陷”需要什么数据？finding 是否足够？

**判断：finding 单独不够；完整 record 才是可靠输入。整个 report 可支持确定性重走到指定帧，但不足以独立重做完整两遍校验。**

理由：

- 普通缺陷定位至少需要 host、seed、actions 前缀、groups，以及身份键 type/step；step=0 取 initial_state，step=k 使用 actions 前 k 个。
- 严格复现还需要原始 states/infos 作逐帧和 info 比较；report 没有完整保存这两组数组，finding 的 evidence 只是摘要或局部证据，不能替代原记录。
- `detector_error` 还需检测器名，`adapter_crash` 还需 operation、attempted_action、error_type；crash 发生在 `len(actions)+1` 时，仅靠普通动作前缀不够。
- 最小做法：开始跑后把完整 record 和对应 Finding 对象一并保存在 session_state；按钮将它们交给 `replay_finding`。report.json 用于导出，不作为该按钮的唯一数据源。

## 4. 最大架构风险与最小修改建议

**判断：最大风险是 Streamlit rerun 与有副作用的执行耦合。每次选择缺陷、导出或改控件都可能重新运行 Agent；若启用 LLM，还会重复调用 API 并产生额外费用，同时让当前 finding 与 record 来自不同一局。**

最小修改建议：

- 只在“开始跑”按钮事件中调用 `run_and_replay`；完整产物写入 session_state，渲染、选择缺陷和导出只读这些产物。
- “回放选中缺陷”只使用已记录 actions 做确定性回放，**绝不重新调用规划器/LLM**。
- 配置变化时使旧选择失效或明确标记旧产物，避免把 A 宿主的 finding 用到 B 宿主记录上。
- 配合上述一个内存执行服务和一个注入式渲染器，app 就能保持纯展示，不形成第二套业务引擎。

---

# 对另一 AI 的 hosts.py 设计：评审与拍板

## 总体判断

**方案方向可行，可以进入实施，但不建议原样照抄。** `HostSpec.render_state`、内存执行服务、两次独立 Adapter、report path=None、按钮外不自动执行，这些判断都正确。实施前应修正下面的口径与两处证据风险。

## A. `_run_host` 是否本轮委托 `run_and_replay`？

**建议本轮就委托，但不新增 `HostRunError`。**

理由：既然引入共享服务，就应让 CLI/UI 使用同一编排；保留两份 Agent→record→replay，后续很容易在 meta.host、第二 Adapter、report notes 上漂移。委托时只替换运行编排，suspect、落盘、报告、打印和退出码仍留在 CLI。

不建议为了保留“装配运行 Adapter / 装配回放 Adapter”两种文案新增异常类型，成本大于价值。CLI 可以统一报告运行/装配失败；若现有测试只约束退出码与产物，不应让文案阻碍去重。若坚持本轮完全不动 CLI，则必须明确“服务暂只供 UI”，并加 CLI/服务同配置结果一致性测试，不能宣称已经共用。

## B. 规划器参数怎么落？

**接受 `policy_factory + avoid_repeat`，接受 app 只传布尔值，不实例化策略类。**

理由：这是当前两种 random 模式的最小接口，不需要提前引入规划器注册表。必须明确：传 `policy_factory` 时它优先，`avoid_repeat` 被忽略；或者两者互斥，不能留下含糊状态。

同时修正确定性表述：**只有默认确定性策略和确定性 Adapter 才能保证两次运行全等；LLM/自定义 policy 不保证运行轨迹确定。保证不变的是 replay 不调 policy，只按已记录 actions 回放。** `run_and_replay` 传入 LLM factory 时，Agent 仍会调用它，不能写成该服务“绝不调 LLM”。

## C. 是否接受 `render_state_text`？

**接受，而且比 app 各自兜底更合理。**

理由：渲染异常处理是通用展示边界，不是游戏分支，放在装配层可以保持 app 简单。两个限制必须保留：

- 渲染失败要明确显示“渲染失败/状态不可信”，不能静默退回正常文本，否则会把宿主或渲染器缺陷隐藏掉。
- JSON 兜底必须能处理非标准对象（使用安全 default/repr），否则兜底本身仍可能炸页面。

`render_state` 放最后且有默认值合理，既兼容临时宿主，也允许无渲染器宿主存在。

## D. uv、uv.lock 与 git

**按 uv 方案落地；保留 uv.lock；不要为了本任务初始化 git。**

理由：uv.lock 是依赖复现文件，不依赖 git 才能存在；没有仓库时不存在 commit 义务。`.venv` 是本地环境产物，不作为源码交付。

注意：`uv init -p 3.12` 选择当前解释器，不等于项目必须要求 Python>=3.12。项目既定兼容性是 3.10+，生成的 `pyproject.toml` 应保持 `requires-python >=3.10`，再用 Python 3.12 环境验证；不要无意把项目门槛升到 3.12。

## 实施前还需修正的 4 点

1. **不要在 hosts 复制 `_identity` 规则。** 缺陷身份是回放核心契约，复制 15 行会在特殊缺陷上漂移。最小修改是让 `agent/replay.py` 公开现有身份/匹配辅助函数，行为不变，hosts 调用它；这比“本轮 agent 零改动”的形式目标更重要。
2. **第二次走帧得到的 state 不是第一次 replay 的内部帧。** 对非确定性或正在出错的宿主，`focus` 来自第一遍、state 来自第二遍，二者可能不属于同一轨迹。UI 必须把它标为“独立重走参考状态”；只有完整回放无状态漂移时才可当作一致证据。走帧语义还应与 Agent 一致：reset 后调用 get_state，而不是默认 reset 返回值一定等价。
3. **`replay_finding` 的 crash 语义基本正确，但异常不能全部压成普通提示。** 未到达、身份不匹配、Adapter 异常可以返回 note；未知宿主、错误参数类型等调用方错误应明确抛出，避免把编程错误伪装成宿主结论。
4. **“runs 根目录 mtime 不变”不能证明零写盘。** 修改已有文件内容不一定改变目录 mtime。最小可靠测试是递归比较文件清单及内容/hash，或临时把 save_record/write_report 替换为一调用就失败的替身；仅看目录时间不够。

## 最终拍板

**A 本轮委托且不加异常类型；B 接受并写清优先级与确定性边界；C 接受但渲染失败必须显式可见；D 用 uv、留锁文件、不初始化 git。** 再处理上述 4 点后，这套 hosts 设计足以支撑 app.py，不需要继续扩大设计。

---

# 第 5 步 app.py 验证员审查（2026-11-09）

审查对象：已落地的 [app.py](app.py) 与 [hosts.py](hosts.py)（设计全文未贴出，按实现审）。
字段与签名已逐一对照 agent/replay.py、agent/detectors.py、agent/core.py 核实；Streamlit 版本 1.67.0。

**结论：通过**

## 逐条判断

1. ✅ **不 import game/**。app.py:16-28 只 import json / streamlit / hosts / agent.replay（纯展示 helper 与常量），无 game 依赖。
2. ✅ **无宿主名分支**。全文无 `if host == "sokoban"/"guess"`；宿主差异全部经 hosts.HOSTS 与注入渲染器。
3. ✅ **宿主列表读注册表**。app.py:194 `options=list(hosts.HOSTS)`，format_func 读 spec.description，无硬编码。
4. ✅ **渲染只走注入入口**。app.py:167、351 均调 `hosts.render_state_text(spec, state)`；spec 取自本次运行的 config（app.py:300），不取左栏当前值。轨迹表的 moved/pushed 是 core.py:25 定义的通用 info 投影契约，不算游戏耦合。
5. ✅ **run_and_replay 只在「开始跑」按钮内**（app.py:248-256），产物 record/result/report/findings 全部进 session_state（264-271）；渲染、选择、导出只读 session_state。「回放选中缺陷」按钮调 replay_finding 属强模型第 3 条允许的第二执行点，其产物也进 session_state（427-431）。
6. ✅ **回放只吃已存 record+finding**。app.py:418-422 传 `run["config"]["host"]`、已存 record、已存 Finding；hosts.replay_finding（hosts.py:335-373）只按记录 actions 重放，不调规划器/LLM。
7. ✅ **配置串扰已防**。app.py:276 比对 requested_config 与 run.config；stale 时回放按钮 disabled（409）并明示警告（291-298）；回放用 run 的宿主而非左栏宿主；focus 按 run_id 校验（131），新跑清 focus（272）。
8. ✅ **两个确认项合理**。严格模式复选框纯展示：只调纯函数 exit_code_for 提示退出码（330-335），不改三桶数据、不进 config（改它不应使结果 stale，处理正确）。只导出报告 JSON（438-453），record.path=null，不写 runs/，范围最小。
9. ✅ **不违反强模型 4 条**。hosts 三入口（run_and_replay hosts.py:243、replay_finding hosts.py:335、render_state_text hosts.py:215）均不 argparse/print/写文件/决定退出码（argparse/print/退出码只在 CLI 层 _run_host/main）；HostSpec.render_state 注入（hosts.py:87）；回放吃完整 record；rerun 防护见第 5 条。
10. ✅ **未发现"看起来对但写出来会崩"的坑**。已核实：Finding/Defect 字段（type/step/detail/severity/position_ok/reason）、ReplayResult.notes/counts()/applied_steps、format_text 签名（record_path 为关键字-only，app 未传）、states[i] 与 actions[i] 对齐（core.py:24）、0 步终局兜底（app.py:342、369）、download_button `on_click="ignore"` 在 1.67.0 合法、report 可 JSON 序列化（hosts 自测 11 已证）。

## 风险提示（非阻塞，写代码/改代码时注意）

- **R1（文档口径）**：app.py:5  docstring 写"只调 hosts 的 3 个内存入口"，但实际还从 agent.replay import 了 format_text/exit_code_for/BUCKET 常量。这些都是纯展示 helper，不违规，但 docstring 口径与实际不符，后来者可能误以为 import agent.replay 本身被禁止。
- **R2（弃用警告）**：`use_container_width`（app.py:232、363、383）在 Streamlit 1.67 已弃用，当前仅告警不崩；未来升级大版本可能移除，届时换 `width="stretch"`。
- **R3（widget key 累积）**：`state_view_/finding_select_/replay_button_/report_download_{run_id}` 每跑一局新增一组 session_state key，旧 key 不清理。长时间反复跑会缓慢累积，不崩但属于内存泄漏雏形；如需修，新跑时按前缀清旧 key。
- **R4（一次性错误提示）**：回放失败的 st.error（app.py:425）只在下一次 rerun 前可见，任何控件交互后消失；run 失败的 last_error 则持久。两者口径不一致，如需统一可把回放错误也存 session_state。
- **R5（seed 无下界）**：seed number_input 未设 min_value，负数会传给 Adapter.reset；当前两宿主接受任意 int，且异常已被 try 捕获显示，不会崩；新增宿主若拒绝负 seed 会以"运行失败"呈现，属可接受行为。

## 最小修改建议

把 app.py:5 的 docstring 改为"执行只调 hosts 的 3 个内存入口；另从 agent.replay 借用纯展示 helper（format_text/exit_code_for/常量）"，其余不动。

## 复审（R1 修改后 + 版本回退声明）

**结论：通过**

实施方声明的三项，逐条核验：

1. ✅ **R1 已按最小修改落地**。app.py:5-7 docstring 现写明"另借用 agent.replay 的纯展示 helper（format_text / exit_code_for / BUCKET_* 常量），不重做任何判断或复现逻辑"，与实际 import（app.py:22-29）一致。核验其余部分未动：所有关键调用点相对上一版整体 +1 行（_render_focus 131、render_state_text 168/352、run_clicked 230、run_and_replay 252、replay_finding 419、on_click="ignore" 453），偏移量与"docstring 插入 1 行"完全吻合，无夹带改动。
2. ✅ **版本回退口径自洽**。pyproject.toml:4-6 为 `requires-python = ">=3.10"` + `streamlit>=1.65.0`；uv.lock:91-92 按 marker 分裂解析（<3.11 → 1.65.0，>=3.11 → 1.67.0），与 pyproject 的 requires-dist（uv.lock:96）一致，锁文件未漂。`use_container_width` 保留在 3 处（app.py:233、364、384），未半改。R2 按非阻塞保留，判断正确——抬 Python 门槛换掉一个弃用告警是净亏。
3. ✅ **实跑复核通过**（本机复跑，非采信声明）：`python -m py_compile app.py` 通过；`python -m hosts --self-test` 全项 PASS（含零写盘哈希、渲染兜底、缺陷聚焦）；`tests/run_regression.py` 63 条用例失败 0 条。
4. ❌ **"AppTest 13/13"无法复核**。仓库内不存在任何 AppTest 测试文件（grep AppTest 仅命中 .venv 的 streamlit 自身），该结果是临时脚本跑的、未落盘。不算代码缺陷，但意味着 app.py 目前没有可复跑的回归网。

**遗留目录归因修正**：实施方说 `runs/_regression_tmp` 是"11-08 遗留"不准确。该目录由 tests/run_regression.py:75 的 `_WORK_TMP` 创建，work_tmp() 退出时会 rmtree 用例目录并 rmdir 自身（run_regression.py:91-95）；今天 11:12 的 mtime 说明本次回归仍在正常使用它。rmdir 失败的真实原因是里面残留了 11-08 的 `tmp7h88jaoo`（旧 tempfile.mkdtemp 产物，目录非空所以 rmdir 静默失败），不是"沙箱 ACL 拒绝删除"。影响面为零：hosts 的 runs_manifest 只 glob 文件、过滤 is_file（hosts.py:719-725），子目录不参与零写盘判定。

**最小修改建议**：删掉 `runs/_regression_tmp/tmp7h88jaoo` 这一个空目录（删不掉的只是它，不是父目录），并把 AppTest 冒烟落成 `tests/run_apptest.py`，否则 app.py 是唯一没有回归保护的交付文件。




