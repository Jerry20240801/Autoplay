# AutoPlay Agent

**自动试玩，然后把每条缺陷说清楚：是复现了、没复现，还是新冒出来的。**

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](pyproject.toml)
[![Deps](https://img.shields.io/badge/runtime%20dep-streamlit-lightgrey.svg)](uv.lock)
[![Tests](https://img.shields.io/badge/regression-63%20cases-brightgreen.svg)](#验证)

一个**可演示的缺陷证据工作台**：Agent 自动玩一局并逐帧记录 → 独立的 Adapter 按记录重走一遍 →
检测器在两遍里找缺陷 → 按「复现 / 未复现 / 新增」三桶归类 → 导出可复核的报告。

重点不在"能通关"，而在**结论能被别人独立重跑出来**。

- **是什么**：游戏宿主 + 通用 Agent + 确定性回放 + 缺陷检测 + 一份薄 Streamlit UI。
- **不是什么**：不是游戏大厅，不是通关 AI。LLM 规划器是可选路线（默认关闭），
  回放永远只按记录里的动作重走，绝不重新规划。
- **换游戏只换 Adapter**：推箱子与数字猜谜共用同一 Agent、同一回放、同一套检测器，核心库零改动。

---

## 30 秒看懂

```mermaid
flowchart TD
    A["选宿主 + 种子<br/>（+ 步数、规划器）"] --> B["Agent 试玩<br/>逐帧记录"]
    B --> C["record.json<br/>seed / actions / states / infos / initial_state / meta"]
    C --> D1["离线遍<br/>读记录里的缺陷"]
    C --> D2["回放遍<br/>独立 Adapter 重走"]
    D1 --> E{"比对"}
    D2 --> E
    E -->|两边都有| F["reproduced<br/>真的能复现"]
    E -->|只有离线有| G["not_reproduced<br/>记录不可信 / 环境漂移"]
    E -->|只有回放有| H["new<br/>重走时新暴露"]
    F --> I["报告 JSON<br/>+ 退出码"]
    G --> I
    H --> I
```

一次试玩只能覆盖走过的路径。要回答的是四个问题：**每一步做了什么、记录能不能重走、
缺陷是否还在同一帧、证据不一致时该信谁。** 两遍判定就是为了这四件事。

## 快速开始

需要 Python 3.10+ 与 [uv](https://docs.astral.sh/uv/)（本仓库在 3.12.10 验证）。

```bash
uv sync --frozen                  # 按 uv.lock 装依赖（唯一运行时依赖：streamlit）
uv run streamlit run app.py       # 打开 http://localhost:8501
```

健康检查：`GET /_stcore/health` 返回 `ok`。

## 怎么用

### 界面（3 步）

1. **左栏配一局**：选宿主（推箱子 / 数字猜谜）、种子、最大步数、规划器（默认固定种子随机策略）。
2. **点「开始跑」**：Agent 走完一局，右侧直接给出缺陷列表与三桶统计。
   UI 的运行结果**只存内存、不写盘**，刷新即丢——要留档就用导出。
3. **看单条缺陷**：选中任意一条可以**单独回放**，聚焦到那一帧；报告可导出 JSON。

### 命令行

```bash
uv run python -m hosts --list                            # 列出已注册宿主
uv run python -m hosts --host sokoban --seed 42          # 跑一局 + 回放（写 runs/）
uv run python -m hosts --host guess --seed 42            # 换宿主，同一入口
uv run python -m hosts --record runs/sokoban_demo.json   # 只回放已有记录（宿主自动识别）
uv run python -m hosts --host sokoban --strict           # CI 模式：有 new 也返回 1
uv run python -m hosts --self-test                       # 自测
```

| 参数 | 说明 |
|---|---|
| `--host` | 宿主名，见 `--list` |
| `--record` | 只回放指定记录，不再试玩 |
| `--report` | 报告输出路径 |
| `--seed` | 种子，默认 42（规范化为 int 写入记录） |
| `--max-steps` | 最大步数，默认 200，非负 |
| `--strict` | `new` 也算失败，CI 用 |

退出码（两个 CLI 一致）：

| 码 | 含义 |
|---|---|
| 0 | 回放顺利（0 缺陷，或缺陷全部复现） |
| 1 | 状态/info/meta 不一致、有未复现、`extra_actions`、crash（`--strict` 时含 `new`） |
| 2 | 参数 / 装配 / IO 失败 |

> `new` 默认不影响退出码。CI 里请加 `--strict` 或读报告的 `summary.new`。

### 当成 CI 检查用

把一局"已知有问题"的记录提交进仓库，流水线里只回放：

```bash
uv run python -m hosts --record runs/regression/corner_deadlock.json --strict
```

退出码非 0 就挂——回归库是**记录**而不是断言代码，缺陷修好了回放会变成 `not_reproduced`，一眼看得见。

## 三桶为什么重要

同一局游戏，Agent 记录的缺陷和回放重走时发现的缺陷**不一定一样**：

- 两边都有 → `reproduced`：缺陷真实，且能稳定复现。
- 只有离线有 → `not_reproduced`：记录本身不可信，或环境已经变了（这正是最该警惕的一类）。
- 只有回放有 → `new`：重走过程暴露了原先没记下的问题（例如状态泄漏）。

严格复现还额外要求**该帧的回放状态与记录状态一致**——不是"同一类缺陷出现"就算复现。

## 接入你自己的游戏

只需要实现 4 个方法：

```python
class MyAdapter:
    def reset(self, seed: int) -> dict:          # 重置，返回初始状态
        ...
    def get_state(self) -> dict:                 # 当前状态：step_count / done / raw
        ...
    def get_legal_actions(self) -> list:         # 合法动作（顺序必须稳定，见下）
        ...
    def step(self, action):                      # -> (next_state, info)
        ...
```

约定：

- 通用字段只有 `step_count / done / raw`，游戏细节全放 `raw`；Agent 与回放**不 import 任何 game 模块**。
- **`get_legal_actions()` 的顺序必须稳定排序**——策略对这个顺序敏感，乱序会导致同种子跑出不同轨迹。
- 结束只认 `done`；`legal == []` 而 `done=False` 是**死局，不是通关**。

然后在 `hosts.py` 的 `HOSTS` 表里加一行（宿主差异只允许出现在这张表里）：

```python
"HOSTS": HostSpec(
    name="my-game",
    description="我的游戏",
    make_adapter=lambda: MyAdapter(),
    groups=(detectors.GROUP_GENERIC,),   # 通用检测器默认全开
    record=ROOT / "runs" / "mygame_demo.json",
    report=ROOT / "runs" / "mygame_report.json",
    render_state=lambda state: "...",    # 可选：状态转文本，UI 里显示
),
```

详细接入步骤、检测器分组与验收顺序见 [docs/接入指南.md](docs/接入指南.md)。

## 核心契约

- **记录结构**：`{seed, actions, states, infos, initial_state, meta}`，
  且 `len(actions) == len(states) == len(infos)`；`states[i]` 是第 i 步**之后**的状态。
- **确定性**：同 seed + 同动作序列 ⇒ 同轨迹、同缺陷。
- **检测器分组**：通用 3 个默认全开；推箱子 9 个按 `groups` 注册启用，带护栏，不会误判其他宿主的 `raw`。
- **UI 不重写判定**：`app.py` 只做展示与调用，三桶与退出码都由 CLI/库决定。

## 验证

```bash
uv run python scripts/verify.py          # 一键全跑，默认零写盘
```

跑完看汇总表，预期全绿；任一 FAIL 或非零退出都视为验收未通过：

| 检查 | 证明什么 |
|---|---|
| 语法检查（`ast.parse`） | 源码可解析，且不产生 `.pyc` |
| `python -m agent.detectors` | 检测器 14 类 type 的自测、确定性、异常兜底 |
| `python -m agent.replay --self-test` | 回放 / 三桶 / meta 校验 8 条 |
| `python -m hosts --self-test` | 注册表、零改动链路、分组、崩溃、内存服务 17 条 |
| `tests/run_regression.py` | 契约与缺陷回归 **63 条** |
| `tests/run_error_replay.py` | error 级 `corner_deadlock` 可复跑且证据可信 |
| `tests/run_apptest.py` | Streamlit 交互 / 状态 / 零写盘 14 条（无 streamlit 时 SKIP） |
| `runs/` 内容哈希 | 验证命令不产生副作用 |

选项：`--require-apptest`（SKIP 变失败，CI 用）、`--include-demo`（额外跑会重写 `runs/` 的演示入口）、
`--verbose`。除 LLM 在线实验外，这些检查不联网。

## 部署

本地 / Docker / ModelScope 创空间（Streamlit SDK）三种方式，详见 [docs/DEPLOY.md](docs/DEPLOY.md)。

```bash
docker build -t autoplay-agent .
docker run --rm -p 7860:7860 autoplay-agent
curl -fsS http://127.0.0.1:7860/_stcore/health   # 期望 ok
```

镜像按 `uv.lock` 装依赖、非 root 运行、自带健康检查，启动参数已带 `--server.address=0.0.0.0 --server.port=7860`。

## 目录结构

```text
app.py                  Streamlit 薄 UI（只展示）
hosts.py                宿主注册表 + CLI + 内存服务
agent/core.py           Agent 循环、种子随机策略、记录
agent/replay.py         两遍判定、三桶、报告
agent/detectors.py      检测框架：通用 3 + 推箱子 9
game/sokoban.py         推箱子纯逻辑 + Adapter
game/guess.py           数字猜谜 + Adapter（证明换游戏只换 Adapter）
llm_policy.py           可选 LLM 规划器（OpenAI 兼容，默认不启用）
scripts/verify.py       一键验证
tests/                  回归 / 错误回放 / AppTest
docs/                   DEPLOY、接入指南、创作手记
```

## 已知边界

- `guess` 是**健康宿主**：最多 10 步必通关，0 缺陷是预期结果；
  通用检测器是否生效由 `hosts --self-test` 的篡改用例证明，别用 0 findings 推断检测器坏了。
- 首版刻意不做：批量种子扫描、动画播放、文件上传、下载原始记录（UI 只导出报告）。
- 单用户本地演示定位。公开在线服务还需要账号、任务队列、额度与多用户隔离——**没有交付就是没有交付**。
- LLM 已实测跑通但默认不启用，不声称模型优于固定策略。
- `runs/*.json` 是可覆盖的演示产物，不是源码；公开分享前检查其中的路径与宿主数据。

## License

MIT，见 [LICENSE](LICENSE)。
