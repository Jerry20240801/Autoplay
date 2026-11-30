# 项目上下文（每完成一步更新这里）
你是我的开发搭档。规则：
1. 先给设计（文件结构+接口+伪代码），我确认后再写代码。
2. 一次只写一个文件，写完告诉我怎么运行验证。
3. 不要顺便改其他文件。
4. Python 3.10+，依赖越少越好。
5. 我不懂的地方用一句话解释。

架构约束：
- Agent 核心库与通用回放逻辑不得依赖具体游戏；仅 CLI 装配入口（`agent/core.py` 的 `_main()`、`agent/replay.py` 的 `main()`、`hosts.py` 的工厂函数）允许函数内延迟 import game/，且不得进入通用类/函数
- Agent 只通过传入的 Adapter 调用 reset/get_state/get_legal_actions/step
- 状态用通用字段：step_count / done / raw；游戏细节放 raw

## 项目
- 名称：AutoPlay Agent —— 自动试玩与缺陷复现工具
- 宿主：推箱子（主）+ 一个极简第二游戏（证明换游戏只换接口）
- 技术栈：Python 3.10+ / Streamlit / uv 管依赖

## 架构铁律（不可破坏）
- Agent 核心库与通用回放逻辑不得依赖具体游戏；仅 CLI 装配入口（`agent/core.py` 的 `_main()`、`agent/replay.py` 的 `main()`、`hosts.py` 的工厂函数）允许函数内延迟 import game/，且不得进入通用类/函数
- Agent 只通过传入的 Adapter 调用 reset/get_state/get_legal_actions/step
- 状态用通用字段：step_count / done / raw；游戏细节放 raw
- 检测器分通用（默认全开）和游戏特定（注册）
- 复现必须确定性：同种子+同动作，不调 LLM，重放到同一位置触发同一缺陷

## Adapter 接口（已定稿，勿改）
- reset(seed) -> state
- get_state() -> dict
- get_legal_actions() -> list
- step(action) -> (next_state, info)

## 进度
- [x] 第1步 推箱子 + Adapter
- [x] 第2步 Agent 核心循环
- [x] 第3步 检测器 + 复现
- [x] 第4步 第二宿主
- [x] 第5步 Streamlit
- [x] 第6步 README + 一键跑

## 已完成文件
- `game/sokoban.py`（第1步）：推箱子纯逻辑 + `SokobanAdapter`（reset/get_state/get_legal_actions/step）；`render` 仅展示用，不属于 Adapter 接口。
- `agent/core.py`（第2步）：`Agent` 核心循环、`SeededRandomPolicy`（可选 avoid_repeat）、`RunResult.to_record()`、`save_record()`、`replay()`；模块顶层零 game import，仅 `__main__` 装配 `SokobanAdapter` 后注入。
- `runs/demo.json`（第2步）：seed=42、max_steps=200 的演示轨迹；本次 status=max_steps（随机策略未通关，非缺陷），200 步回放逐帧一致。
- `agent/detectors.py`（第3步）：`Defect / CheckContext / Detector`、`register / registered / run_all`；通用 3 个（deadlock、step_count、state_shape）+ 推箱子 9 个（group="sokoban"，默认不启用）；`__main__` 自测覆盖 14 种 type。本轮修订：`detector_error` 去重键带检测器名、`__all__` 补常量、OutOfBounds docstring 与护栏对齐。
- `agent/replay.py`（第3步）：`load / check_record（离线遍）/ replay（回放遍 + 三桶）/ build_report / format_text / write_report / main`；顶层零 game import（仅 `main()` 局部装配）；import 时断言 `core.STATUS_* == detectors.STATUS_*`；`--self-test` 三条用例；报告内嵌 `seed + actions + initial_state`。
- `runs/report.json`（第3步产物）：demo 回放报告（0 缺陷）；indent=2 约 5.2KB，重跑覆盖，不是源码。
- `game/guess.py`（第4步）：第二宿主数字猜谜。`secret = seed % 10`（seed 真正参与生成）；动作 `"0".."9"`，只能猜没猜过的数字；猜中即 done，最多 10 步必结束；`GuessAdapter` 与 `SokobanAdapter` 同 4 接口。raw = `{secret, guesses, last_feedback}`，与 sokoban 的 `player_pos/boxes/walls/goals` 零交集；`render` 仅展示用。
- `hosts.py`（第4步）：宿主注册表 `HOSTS[name] = HostSpec(name, description, make_adapter, groups, record, report)` + 统一运行/回放入口。宿主差异只在这张表里，`main()` 无 `if host == "sokoban"` 分支；`--list / --host / --record / --seed / --max-steps / --self-test`；自测 10 项。顶层不 import game，工厂函数内延迟装配。
- `runs/guess_demo.json`（第4步产物）：seed=42 的 guess 记录（2 步 solved，`meta.host="guess"`）。
- `runs/guess_report.json`（第4步产物）：guess 报告，`groups=["generic"]`，0 缺陷。
- `runs/sokoban_demo.json`、`runs/sokoban_report.json`（第4步产物）：`hosts --host sokoban` 的独立记录/报告，避免与 `agent.core` 争 `runs/demo.json`（见「第4步已知限制」）。
- `hosts.py`（第5步扩展）：新增内存服务 `run_and_replay(host, seed, max_steps, *, policy_factory=None, avoid_repeat=False) -> (record, replay_result, report)`、`replay_finding(host, record, finding) -> FindingReplay`、`render_state_text(spec, state)` 与 `HostSpec.render_state`（sokoban/guess 在工厂旁延迟注册）。三者不 argparse/不 print/不写文件/不决定退出码；`_run_host` 改为调用同一服务（CLI/UI 同编排），落盘/报告/退出码仍归 CLI。自测 17 项。
- `agent/replay.py`（第5步，4 行）：`_identity` 公开为 `finding_identity` 并加入 `__all__`，`hosts.replay_finding` 复用，行为不变（评审要求：禁止在装配层复制身份规则）。
- `app.py`（第5步）：Streamlit 薄 UI；只调 `hosts.HOSTS` + 三个内存服务，无宿主 if、无 game import；「开始跑」是唯一执行点，产物进 session_state；轨迹只读通用字段；缺陷按 type 分组、按 step 排序；严格模式只提示；导出 report JSON（`path=None`）。
- `pyproject.toml` / `uv.lock`（第5步）：`uv init --bare` + `uv add streamlit`；`requires-python >=3.10`，实测 3.12.10 环境；uv.lock 按 Python marker 解析 streamlit 1.65.0（<3.11）/ 1.67.0（>=3.11）。`.venv` 是本地环境产物，不作为源码。
- `tests/run_apptest.py`（第5步回归）：`streamlit.testing.v1.AppTest` 14 条用例——初始页、guess 2 步、sokoban 200 步、max_steps=0、strict 提示、缺陷回放聚焦、stale 禁用、mismatch 事实条、零写盘；运行 `uv run python tests/run_apptest.py`。
- `scripts/verify.py`（第6步）：一键验证，默认零写盘（结束校验 runs/ 内容哈希）；语法 ast.parse（不产生 .pyc）→ detectors → replay --self-test → hosts --self-test → 回归 → error_replay → AppTest（无 streamlit 时 SKIP）；`--require-apptest / --include-demo / --verbose`；退出码 0 全过 / 1 有失败。
- `tests/run_error_replay.py`（第6步）：3 条用例，把第5步内存临时验证固化——自定义角死局关卡注册临时宿主，`run_and_replay` 命中 error 级 `sokoban.corner_deadlock`，`replay_finding` 断言 reproduced / reached=True / state_trusted=True，全程零写盘；不改 run_regression.py 的 63 条。
- `.gitignore`（第6步）：忽略 .venv/缓存/.apptest-temp/runs 临时与 suspect 产物/requirements.txt（Cloud 临时导出物）；不忽略 runs/*.json 演示产物。
- `Dockerfile` + `.dockerignore`（第6步）：python:3.12-slim + uv 0.12.10 二进制；依赖层只 COPY pyproject/uv.lock，`uv sync --frozen --no-dev --no-install-project`；非 root uid 10001；HEALTHCHECK 打 /_stcore/health；CMD `uv run --no-sync streamlit run app.py`。本机无 Docker，仅静态审查。
- `docs/DEPLOY.md`（第6步）：本地/Docker 为主体，Streamlit Cloud 可选；不提交 requirements.txt，Cloud 需要时 `uv export --frozen --no-dev --no-hashes --no-emit-project --format requirements.txt` 临时生成（命令已实测）。
- `docs/CREATION_NOTES.md`（第6步）：创作手记简版——起点、四个关键决定、取舍、踩坑、下一步。
- `.github/workflows/ci.yml.example`（第6步）：可选 CI 示例，**不启用**（.example 后缀，GitHub 不会拾取）；推仓库后重命名为 ci.yml 即用 setup-uv + `uv sync --frozen` + `verify.py --require-apptest`。
- `README.md`（第6步，最后写）：总入口；legacy CLI（agent.core / agent.replay）标为「第2/3步演示入口」保持现状；所有命令实测、数字与验证结论一致。
- 未写：Makefile（拍板不要）、requirements.txt（拍板不纳入源码）。

## 当前步骤
全部完成（第1–6步）

## 第1步验证窗风险提示（第2/3/4步必须防）
1. 死局 legal=[] 但 done=False：Agent 结束只认 done，不认 len(legal)==0。
2. seed 目前不参与生成：比较局面剔除 seed；缺陷记录从第2步起存 (seed, actions[]) 成对。
3. reset(None) 非确定：seed 规范化为 int 再存再放（已改/待改）。
4. 回放末端会崩：回放循环先判 done，或 try/except 包住。
5. step_count 是调用次数非位移：缺陷报告同时记 info.moved/pushed。
6. 坐标表示不统一：比较用 tuple 或 JSON，不直接 == list。
7. 关卡配平：箱子数 == 目标数（'+' 也算目标），自定义关卡要配平。
8. 架构接缝：agent 不得 import 具体游戏；入口装配后注入 Adapter。

## 第2步验证结论（第3步直接复用）
- `status` 三值：`solved`（仅 done=True）/ `deadlock`（legal=[] 且 done=False，记录照存）/ `max_steps`（done=False），后两者都不算通关。
- 记录契约：`{seed, actions, states, infos, initial_state, meta}`，`len(actions)==len(states)==len(infos)`；`states[i]` 是第 i 步之后的状态，`infos[i]` 含 moved/pushed。
- 入口 `seed` 已规范化为 int；None/str/float/bool 一律 TypeError（不静默转 0）。
- `replay(adapter, record)` 返回 `ReplayReport`：先判 done（extra_actions）、step 异常捕获为 crash，不炸调用方；第3步复现直接调用。
- 启动命令：`python -m agent.core` 或 `python agent/core.py`（都从项目根解析 `runs/demo.json`）。
- `save_record()` 失败路径已在 `finally` 清理 `*.json.tmp`：序列化失败不产生坏文件、不覆盖已有好记录。

## 第2步已知限制（第3步设计时处理，本轮不改）
- `replay()` 只校验 `states`，不校验 `infos`；`moved/pushed` 被篡改仍返回 ok，不能把 replay=ok 当成缺陷已复现。
- `infos` 是 lossy 投影：只保留 `action/moved/pushed`，其它 info 字段（碰撞、得分等）丢失。
- 记录体积：`indent=2` 落盘约 380KB/200 步（紧凑 JSON 约 84.5KB）；批量扫种子建议 `indent=None` 或 `record_states=False`。
- 策略对 `get_legal_actions()` 顺序敏感：同 seed、同动作集合、仅顺序不同 -> 轨迹不同；第4步第二宿主必须稳定排序。
- `max_steps` 判断先于死局：`max_steps=0` 时死局会被标成 `max_steps`。
- `_main()` 先落盘再 replay：回放失败也会覆盖记录；第3步应先校验后落盘或写独立文件。
- `save_record()` 临时名固定为 `name + ".tmp"`：多进程并行写同一路径会互踩，需要唯一临时名。
- 无自动化测试、无 git：第3步前建议补 3-5 个 pytest 固化第2步断言。
- 0 步即通关与 0 步死局的 `states` 都是空列表（k>0 时非空），所以不能用轨迹长度区分结局，必须看 `meta.status`。

## 第3步验证结论（第4步直接复用）
- 检测器 `agent/detectors.py`：零 game import；`run_all` 默认只跑 `generic`，推箱子必须显式传 `groups=ALL_GROUPS`；`Defect.key=(type, step)`，`detector_error` 的去重与跨遍身份额外带检测器名；单个检测器抛异常兜底为 warning 级 `detector_error`，不炸回放。
- 两遍判定：离线遍 `check_record()`（`legal=None`，死局靠 `meta.status` 兜底）与回放遍 `replay()`（每帧 `get_legal_actions()`，先判 done 再 step）。三桶 `reproduced / not_reproduced / new`；严格复现 = 身份相同且该帧回放状态与记录一致，同 step 触发但局面漂移归 `not_reproduced` 并写明原因。
- 报告 `runs/report.json` 内嵌 `seed + actions + initial_state`：**重放输入已自包含**（原记录删了也能把游戏重跑到同一动作序列）；但 `replay()` 仍要求 `states/infos` 等长才能做两遍判定，**不能把 report 直接当 record 喂回 CLI**（实测 200/0/0 不等长）。要“脱离原记录做完整两遍判定”，第4步需给 `replay()` 加 `verify=False` / `states` 可选模式。
- 退出码：`0` 顺利（含 0 缺陷/全部复现）；`1` 回放 `mismatch / extra_actions / crash` 或有未复现；`2` 记录/装配/写报告失败。`new` 不影响退出码，CI 需读 `summary.new`。
- info 校验：回放遍比较 `action/moved/pushed` 投影（只比两边都有的键），不一致进 `info_mismatches` 与备注；`core.replay()` 本身未改，`agent/replay.py` 独立实现。
- 自测：`python -m agent.replay --self-test` 三条（happy path / 篡改 states[5] / 0 步死局）全过；`agent/detectors.py` 的 `__main__` 覆盖 10 种 type。
- 产物：`runs/report.json` 是生成物，重跑覆盖；demo 报告 indent=2 约 5.2KB（紧凑约 2.1KB）。

## 第3步已知限制（第4步处理）
- 离线有、回放未触发的缺陷，`position_ok` 记 None，文本显示“位置=未知”；即使回放已到达该帧且 mismatch 已知也有信息损失。
- 记录里删掉 `moved/pushed` 字段时 `_info_diff` 静默跳过，不报 info 不一致。
- `new` 不进退出码（CI 只看 exit code 会漏）。
- `_PROJECT_ROOT` 在 import 时改 `sys.path`；`main()` 硬编码 `SokobanAdapter + ALL_GROUPS`，第4步换第二宿主需改 `main` 或引入 adapter 工厂，避免 sokoban 检测器误判第二宿主 raw。
- 两遍不对称（离线 `legal=None` / 回放有 legal）是三桶判定的基础；第4步若给第二宿主加“离线也带 legal”的记录格式，三桶逻辑要重新对齐。
- `runs/report.json` 为可覆盖产物，README 需标注。

## 第4步验证结论（第5步直接复用）
- 目标达成：**同一 `Agent` + 同一 `replay()`，换 Adapter 零改动**。`agent/core.py`、`agent/detectors.py` 本轮未改；`agent/replay.py` 只改了 1 行 bug（见下）。
- `agent/replay.py` 修复（第4步发现）：`build_report()` 把 `record_path` 原样写进报告，而 `save_record()` 返回 `Path`；`save_record() -> build_report(record_path=p)` 会 `ValueError: Object of type WindowsPath is not JSON serializable`。修法：`"path": None if record_path is None else str(record_path)`。旧 `main()` 不受影响（argparse 给的是 str），但 `hosts.py` 必然踩到。
- 宿主选择规则：`--host` 显式指定 > 记录里的 `meta.host`（且必须在 `HOSTS` 里）> 报错退出 2。**不默认 sokoban**，避免静默用错规则。运行模式会给记录补 `meta.host`（只增字段，`_validate_record` 允许额外 meta）。
- 分组隔离实测：guess 记录在 `groups=(generic,)` 下 0 缺陷；**误传 `ALL_GROUPS` 也 0 条 `sokoban.*`**（`_SOKOBAN_MARKERS` 护栏生效，双保险）。反向证据：篡改真实 guess 记录的 `states[0]` 删 `done`，离线遍必须命中 `state_missing`——证明通用检测器确实在第二宿主上生效，不是“没跑”。
- 宿主绑定提示（`hosts.py` 的 `_host_notes`，只进报告 `notes`，不改回放结论）：① 记录声明 `meta.host` 与本次使用的宿主不一致 → 提示（回放 ok 也提示，顺利用错规则最难发现）；② 声明与使用一致但回放非 ok → 提示「若记录其实来自别的宿主，宿主绑定配错也会这样」，覆盖「记录谎称 host、声明自洽」的场景。
- 产物与回归：`python -m hosts --self-test` 10 项全过；`--host guess` / `--record`（自动认 host）/ `--host sokoban` 全 exit 0；`python -m agent.core`、`python -m agent.detectors`、`python -m agent.replay --self-test` 全绿；`runs/demo.json` 哈希 `ea743fde…` 在 `agent.core` 与 `hosts --host sokoban` 交替运行前后保持一致。
- 架构检查：`agent/` 下 `game` import 仍只有两处且都在函数体内（`core.py` 的 `_main`、`replay.py` 的 `main`）。

## 第4步决策留痕（第5/6步别推翻重来）
- **未给 `replay()` 加 `verify=False` / 可选 `states` 模式**（第3步已知限制曾预告第4步处理）。本轮改用「每宿主自带 groups + 记录 `meta.host`」达成同一目标：报告已内嵌 `seed + actions + initial_state`，不需要 report 当 record 喂回。`agent/replay.py` 的 `replay()` 签名本轮刻意不动，`verify` 模式留到第6步统一入口时再定。
- **`runs/demo.json` 归属 `agent.core`**。曾出现“双主人抖动”：`hosts --host sokoban` 给 `demo.json` 写 `meta.host`，`agent.core` 重写同一文件且不带该字段，两入口交替运行时 `meta.host` 反复出现/消失（已实测复现）。故 `HOSTS["sokoban"]` 改用 `runs/sokoban_demo.json` / `runs/sokoban_report.json`，`demo.json` / `report.json` 留给第2/3步入场。
- **`python -m agent.replay` 的 `main()` 仍只跑 sokoban**（第4步约束：不碰该文件）；`hosts.py` 是新的按宿主入口，第6步再统一。
- 「第1步风险2：seed 不参与生成」**只对 sokoban 成立**；guess 的 `secret = seed % 10`，seed 真正参与。后来者别按 sokoban 的行为推 guess。

## 第4步已知限制（第5/6步处理）
- `HOSTS` 在 import 时冻结；第5步若要插件式注册宿主，需改成动态加载（当前加第三宿主只改这张表即可生效，`argparse choices` 也直接跟随）。
- ~~`_run_host()` 先落盘后回放~~ 已修复（评审修复轮）：`hosts.py` 与 `core._main()` 均为「先校验后落盘」，回放不 ok 时正式记录不动，本局另存 `*_suspect.json`。
- ~~`save_record()` 临时名固定~~ 已修复（评审修复轮）：`tempfile.mkstemp` 唯一临时名 + 同目录 `os.replace`；Windows 并发 replace 同一目标会瞬时 WinError 5，已加有界重试。
- `build_report()` 的 `record_path str` 修复没有独立单测固化，目前只由 `hosts.py --self-test` 的「Path 契约」一项覆盖。

## 代码评审修复轮（2026-11-08，CODE_REVIEW.md）
- 7 项 bug 全部修复：P1-1 回放遍改用 `observed_status`（不信任记录声明）+ meta 校验；P1-2 info 不一致进 `REPLAY_INFO_MISMATCH`，两个 CLI 共用 `exit_code_for()`；P1-3 `STATUS_CRASH` + `RunResult.crash`（前缀保留、未遂动作不进三数组），回放同帧同动作同异常类才算复现；P2-1 回放先判 done 再读 legal；P2-2 推箱子地图外视为墙（legal/step 共用边界判断，开放关卡保留）；P2-3 `meta.done/steps/status` 结构与语义校验；P3-1 `--max-steps` argparse 层非负校验（退出码 2）。
- 5 项已知风险全部处理：唯一临时名 + Windows replace 重试；先校验后落盘（suspect 另存）；`--strict` 严格模式（new>0 退出码 1）；记录侧缺 info 键报契约错误；`max_steps` 优先于 deadlock 的语义由回归测试固化。
- 检测覆盖扩展（评审四.3）：推箱子检测器 5→9 个——新增 `player_in_wall`、`player_box_overlap`、`box_goal_mismatch`（单帧配平，第 0 帧可见）、`corner_deadlock`（静态角落死局，error 级；沿墙/冻结死局不覆盖）；`out_of_bounds` 扩展到墙/目标。type 总数 10→14。
- 回归：`python tests/run_regression.py` 51 条全过（独立于各模块 `__main__` 自测）；detectors / replay --self-test（8 条）/ hosts --self-test / agent.core / agent.replay 全绿。真实 seed=42/7 轨迹实测无角落死局，新检测器零误报。
- 补漏（评审闭环后新发现）：① `meta.max_steps` 此前完全不校验——篡改/缺失/类型错仍退出 0，已补存在性、非负 int、与 steps 的语义一致性（max_steps 恰好停上限、solved 不超、deadlock/crash 未达上限）；② `_conclusion` 在非 OK 且 0 findings 时仍说「未发现缺陷」，已改为先声明校验失败。双宿主 100 种子扫描零误报。
- 退出码统一约定：0=回放顺利；1=状态/info/meta 不一致、未复现、extra_actions、crash（strict 时含 new）；2=参数/装配/IO 失败。

## 第5步验证结论（第6步直接复用）
- 目标达成：双宿主可在同一 Streamlit 页面跑通；`app.py` 无宿主分支、无 game import，回放只按记录 actions 重走，不调规划器/LLM。
- CLI/UI 同编排：`hosts.py` 的 `_run_host` 改为调用 `run_and_replay`；实测 app 侧 record 与 CLI 落盘的 `runs/sokoban_demo.json`、`runs/guess_demo.json` **JSON 全等**，report 的 `record.path` 为 None。
- 服务契约：`run_and_replay` 返回 `(record, ReplayResult, report)`；`replay_finding` 返回 `FindingReplay(focus/result/state/reached/state_trusted/note)`；走帧是“独立重走参考状态”，`state_trusted` 仅在回放 ok 且无 state/info mismatch 时为 True。调用方错误（未知宿主、类型错）抛异常；走帧异常/未到达进 note。
- 渲染解耦：`HostSpec.render_state` + `render_state_text`；渲染失败显式显示 `[渲染失败…]`，无渲染器走 JSON 兜底（`default=repr`）。app 只调 `render_state_text`，零宿主 if。
- Streamlit rerun 防护：只有「开始跑」按钮事件调 `run_and_replay`，只有「回放选中缺陷」调 `replay_finding`；其余 rerun 只读 session_state。配置变化时旧结果打 stale 横幅并禁用回放按钮。
- 历史运行记录（2026-11-09）：以下条数为当日实测结果，不是未来验收门槛；复跑后以实际输出为准。
  - 回归：`python tests/run_regression.py` 63/63；`python -m hosts --self-test` 17/17。
  - UI：`uv run python tests/run_apptest.py` 14/14（含 zero-write 哈希；覆盖 guess/sokoban 主路径、max_steps=0、strict、回放聚焦、stale、mismatch 事实条）。
  - 真实启动：`streamlit run app.py` 的 `/_stcore/health` 返回 200（`.venv` 与 `uv run` 两种启动均实测）。
  - sokoban：seed=42 / max_steps=200 主路径跑通、回放 ok；另用自定义角死局关卡在内存验证 **error 级** `sokoban.corner_deadlock` 可回放（`replay_finding` 命中 `reproduced`、`reached=True`、`state_trusted=True`）。
  - guess：seed=42 两步入戏、0 缺陷、无误报（健康宿主，见已知限制）。
- 依赖：`pyproject.toml`（`streamlit>=1.65.0`）+ `uv.lock`；无 git，`uv.lock` 只作为根目录产物保留，不涉及 commit。

## 第5步已知限制（第6步处理）
- app 首版刻意不做：批量 seed 扫描、文件上传/读取既有记录、动画播放、下载原始记录（只导出报告 JSON）。这些按 CODE_REVIEW §11「首版明确不做」。
- UI 的严格模式只影响提示（`exit_code_for(strict=True)` 的文案），不改变回放事实与 JSON 三桶数据；真正的退出码仍只由 CLI 返回。
- `replay_finding` 的走帧会再执行一次 Adapter；对非确定性宿主，`focus`（第一遍判定）与 `state`（第二遍参考）可能不同轨迹，UI 已用 `state_trusted` 显式区分。crash 缺陷帧 `reached=False`，展示的是崩溃前最后一帧。
- `run_and_replay` 的“两次结果全等”只对默认确定性策略成立；传自定义 `policy_factory`（如 LLM）时运行轨迹不保证确定，但回放永远只按记录 actions。
- 本沙箱无法做真实浏览器点击；已用 `tests/run_apptest.py`（`streamlit.testing.v1.AppTest`，14 条）覆盖交互/状态/零写盘，并启动真实服务做 HTTP 健康检查，视觉主路径需人工在浏览器点一次。
- 依赖缓存：本沙箱默认 uv cache 目录不可写，验证时用 `UV_CACHE_DIR` 指向工作区临时目录并已删除；用户本机按正常 `uv run` 即可。
- guess 是**健康宿主**：正常规则最多 10 步必通关，不出缺陷属预期；「换 Adapter 零改动」由 guess 跑通证明，通用检测器确实生效由 `hosts --self-test` 的「篡改 guess 记录 -> state_missing 命中」证明。不要用 guess 的 0 findings 推断检测器失效。
- ~~`use_container_width` 在 Streamlit 1.67 已弃用~~ **UI 优化轮已改 `width="stretch"`**（1.65+ 支持），启动日志无该告警。
- 验证期间把 `TEMP` 指向工作区后，AppTest 的 tempfile 子目录带 ACL，沙箱内删不掉，留下 `.apptest-temp/` 两个空目录；~~本机手动删除即可~~ **第6步已在本机清理**（连同 `runs/tmpgyckc8mx` 旧空目录，均为无文件空目录，rmdir 删除）。

## 第6步验证结论（2026-11-09 历史运行记录）
以下条数为当日实测结果，不是未来验收门槛；复跑后以实际输出为准。
- 一键验证：`uv run python scripts/verify.py --require-apptest` **8/8 全绿**（syntax / detectors / replay --self-test 8 条 / hosts --self-test 17/17 / 回归 63/63 / error_replay 3/3 / AppTest 14/14 / runs/ 零写盘）。
- error 级回放已固化：`tests/run_error_replay.py` 独立成文件（拍板 4），63 条回归未动；临时宿主用完即 pop，零写盘由内容哈希证明。
- README 每条命令实测一次：`uv sync --frozen`、hosts 的 --list/--host sokoban/--host guess/--record/--strict（全 exit 0）、legacy `python -m agent.core` / `agent.replay` / 两个自测（全 exit 0）；全部演示命令跑完后 `runs/*.json` 哈希与跑前**完全一致**（确定性副作用，无漂移）。
- 真实启动复测：`uv run streamlit run app.py` → `/_stcore/health` **HTTP 200 / body ok**，测完已停进程。
- `uv export --frozen --no-dev --no-hashes --no-emit-project --format requirements.txt` 实测可用（导出到临时目录后删除，源码不含 requirements.txt；`.gitignore` 已忽略）。
- Dockerfile 静态审查通过（依赖层缓存、非 root、HEALTHCHECK、--no-sync 运行时不再解析）；本机无 Docker，**首次部署需先 build 一次**（拍板 1）。
- CI 示例为 `.github/workflows/ci.yml.example`，不启用（拍板 5）；无 Makefile（拍板 5）；legacy CLI 未动（拍板 3）。
- 核心代码（agent/ game/ hosts.py tests/run_regression.py）本轮零改动；app.py 修复 1 处 bug（`on_click="ignore"` 无效参数，已删除）；新增/修改仅限工程文件与文档。

## UI 优化（2026-11-10）
- 运行配置回到**左侧栏**（与任务书/README 一致），主区专注运行概览、证据与导出。
- 主题色改用 Streamlit CSS 变量（`--background-color` / `--text-color` / `--secondary-background-color`），不再用 `light-dark()`；深浅主题都跟随 Streamlit，避免深色模式下文字/背景错配。
- 运行概览新增状态 chips（运行编号、宿主/seed/max_steps、运行状态、回放状态），状态点按 ok/warn/bad 着色；空状态改为 3 步引导卡。
- 选中缺陷增加摘要（桶/type/帧/严重级/位置/detail）；切换缺陷会清空旧 focus，避免面板与当前选择不一致。
- 回放失败错误存入 session_state（评审 R4），不再一次 rerun 后消失；新运行/成功回放/切换缺陷时清理。
- 新运行清理旧 run_id 的 widget key（R3 的缓慢累积）；状态可视化与缺陷展示逻辑未变，仍只调 hosts 三入口 + agent.replay 纯展示 helper，无宿主分支、无 game import。
- 历史运行记录（2026-11-10）：AppTest 14/14、`scripts/verify.py` 8/8、真实启动 `/_stcore/health` 200；`runs/` 零写盘。条数为当日实测结果，复跑后以实际输出为准。

## 第6步文档与展示口径（2026-11-10，与 README 一致）
- README 补齐「为什么做 / 你能得到什么」「当前能力与验证边界」「数据、隐私与部署边界」；README 的验证命令与验收表不再硬编码通过条数，跑完看输出。本文保留注明日期的历史实测条数，不作为未来验收门槛。新增 `docs/接入指南.md`，只描述现有 Adapter 契约、可选规划器边界与验收顺序。
- LLM 实测收尾（2026-11-11）：app.py 的 LLM 运行把 `meta.policy=llm_api`、`meta.fallback_count`（从 LLMPlanner 实例读）写入 record；README / 接入指南 / 本文同步为“已实测跑通、默认不启用”；README 部署段给出 `uv export ... requirements.txt`（以 uv.lock 为准）。
- 12 点覆盖补全（2026-11-11）：B2 能力表拆为“已实现 / 已自动验证 / 需人工验证”三栏；B3 新增「代码入口与职责」，docs/runs/pyproject 等移入「目录结构」子节；B4 缺陷结论指标下加“未发现缺陷 ≠ 宿主不存在缺陷”说明；B6 缺陷明细拆「记录中的事实 / 独立回放结论 / 证据限制」三块；B8 接入指南补“无法确定时显式输出 unknown，不猜动作”；B10 验证表加“证明什么”列并注明本节命令不联网。仅改文档/展示文案，未动 agent/game/hosts/llm_policy 逻辑。
- 双宿主共用 Agent、种子记录与确定性回放：**已交付**，由自测、回归、错误回放自动验证；只证明已覆盖样例和契约用例，不宣称穷尽所有状态或缺陷。
- Streamlit 交互与报告导出：**已交付**；AppTest 与 HTTP 健康检查是自动证据，真实浏览器视觉主路径仍需人工点验。README 不得把前两项写成视觉主路径已验收。
- 本地 / Docker 部署：本地命令已实测；Dockerfile 当前仅静态审查，首次部署前必须实际 build，README 保持同一口径。
- 新宿主：现有 Adapter 契约与接入指南可复用，但每个新宿主都要单独完成运行、回放、检测误报和 UI 渲染验收；注册表出现名字不等于已支持。
- LLM：`llm_policy.py` 已**实测跑通**（OpenAI 兼容 API，后台验证），默认不启用；启用时记录写 `meta.policy=llm_api` 与 `meta.fallback_count`（失败回退步数），回放与检测始终零模型调用；不声称模型优于固定策略。
- 公开在线服务：**未交付**；当前面向本地单用户演示，账号、任务队列、费用/并发额度、多用户隔离和产物清理不在现有能力内。
- UI 空 findings 文案已收窄为“本次记录与回放未发现缺陷；不等于宿主不存在缺陷”；新增静态「结论判定口径」和证据限制说明，不生成预期行为或修复建议。
- 本轮未改 Adapter、检测器、回放或 hosts 注册表；app.py 仅改展示文案。历史运行记录（2026-11-10）：复跑 `.venv/Scripts/python.exe scripts/verify.py`，**8 项全 PASS、跳过 0、runs/ 零写盘**。条数为当日实测结果，复跑后以实际输出为准。
