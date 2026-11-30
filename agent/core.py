"""Agent 核心循环：通用试玩 + 轨迹记录 + 回放校验。

架构铁律
--------
- 本文件不 import 任何 ``game/`` 下的模块，只依赖 Python 标准库。
- Agent 只通过外部注入的 Adapter 的 4 个接口工作：
  ``reset / get_state / get_legal_actions / step``。
- 具体游戏（如 ``SokobanAdapter``）只在 ``__main__`` 入口装配后注入。

循环语义
--------
1. ``reset(seed) -> get_state() -> 先判 done``；
2. 只有 ``done`` 为真才给 ``status="solved"``，这才是正常结束；
3. 非 done 但 ``get_legal_actions()`` 为空是死局，返回 ``status="deadlock"``，
   不抛异常、不写 done、不当作通关；
4. 达到步数上限返回 ``status="max_steps"``（同样不是通关）。

记录格式（默认写到 ``runs/demo.json``）
---------------------------------------
``{"seed": int, "actions": [...], "states": [...], "infos": [...],
   "initial_state": {...}, "meta": {...}}``

- ``seed`` 已规范化为 int，与 ``actions`` 成对保存（可脱离策略独立回放）；
- ``states[i]`` 是执行 ``actions[i]`` 之后的状态，``infos[i]`` 与之一一对应；
- ``infos[i]`` 至少含 ``action / moved / pushed``，供缺陷复现报告使用；
- 回放所需最小信息 = ``seed + actions``。
"""

from __future__ import annotations

import copy
import json
import os
import random
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

STATUS_SOLVED = "solved"
STATUS_DEADLOCK = "deadlock"
STATUS_MAX_STEPS = "max_steps"
STATUS_CRASH = "crash"  # P1-3：Adapter 边界异常，试玩中断但记录照存

ADAPTER_METHODS = ("reset", "get_state", "get_legal_actions", "step")

POLICY_RANDOM = "seeded-random"
POLICY_RANDOM_AVOID = "seeded-random+avoid-repeat"


class GameAdapter(Protocol):
    """Agent 唯一允许依赖的接口；具体游戏在入口处装配后注入。"""

    def reset(self, seed: int) -> dict: ...

    def get_state(self) -> dict: ...

    def get_legal_actions(self) -> list[str]: ...

    def step(self, action: str) -> tuple[dict, dict]: ...


class ActionPolicy(Protocol):
    """动作选择策略：只拿公开状态和合法动作，不接触游戏内部。"""

    def choose(self, state: dict, legal: list[str]) -> str: ...


# ---------------------------------------------------------------------------
# 基础校验 / 工具
# ---------------------------------------------------------------------------
def normalize_seed(seed: object) -> int:
    """把 seed 规范化为 int；None/str/float/bool 一律拒绝。

    拒绝而不是静默转 0/1，避免不同入参落到同一记录上造成“伪确定性”。
    """
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError(
            "seed 必须是 int（拒绝 None/str/float/bool），"
            f"收到 {type(seed).__name__}: {seed!r}"
        )
    return int(seed)


def _check_adapter(adapter: object) -> None:
    for name in ADAPTER_METHODS:
        if not callable(getattr(adapter, name, None)):
            raise TypeError(f"adapter 缺少接口 {name}()")


def _require_state(state: object, where: str) -> dict:
    if not isinstance(state, dict) or "done" not in state:
        raise TypeError(f"{where} 返回的 state 必须是含 done 字段的 dict，收到 {state!r}")
    return state


def canonical_json(obj: object) -> str:
    """JSON 规范化字符串，用于状态比较（tuple/list 差异不会误判）。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 策略
# ---------------------------------------------------------------------------
class SeededRandomPolicy:
    """确定性随机策略（默认）。

    - 使用独立 RNG，不碰全局 ``random``，也不依赖游戏内部随机源；
    - 同样 seed + 同样状态 + 同样合法动作序列 -> 同样的动作；
    - ``avoid_repeat=True`` 时，若存在其它合法动作则不连续选同一动作，
      该规则只看动作历史，不依赖任何游戏语义；默认关闭。
    """

    name = POLICY_RANDOM

    def __init__(self, seed: int, *, avoid_repeat: bool = False) -> None:
        self._seed = normalize_seed(seed)
        self._avoid_repeat = bool(avoid_repeat)
        self._last: str | None = None
        self._rng = random.Random(self._seed * 1_000_003 ^ 0x9E3779B9)
        if self._avoid_repeat:
            self.name = POLICY_RANDOM_AVOID

    def choose(self, state: dict, legal: list[str]) -> str:
        candidates = list(legal)
        if not candidates:
            raise ValueError("choose() 需要非空 legal actions")
        if self._avoid_repeat and len(candidates) > 1 and self._last in candidates:
            candidates = [a for a in candidates if a != self._last]
        action = candidates[self._rng.randrange(len(candidates))]
        self._last = action
        return action


# ---------------------------------------------------------------------------
# 运行结果
# ---------------------------------------------------------------------------
@dataclass
class RunResult:
    """一次完整试玩的产物；``to_record()`` 即落盘 JSON 结构。"""

    seed: int
    initial_state: dict
    actions: list[str]
    states: list[dict]
    infos: list[dict]
    status: str
    done: bool
    max_steps: int
    policy: str
    # P1-3：status == "crash" 时的崩溃信息；frame=崩溃关联帧号，
    # attempted_action=未遂动作（step 崩溃才有，不进 actions）。
    crash: dict | None = None

    def to_record(self) -> dict:
        meta = {
            "status": self.status,
            "done": self.done,
            "steps": len(self.actions),
            "max_steps": self.max_steps,
            "policy": self.policy,
        }
        if self.crash is not None:
            meta["crash"] = dict(self.crash)
        return {
            "seed": self.seed,
            "actions": list(self.actions),
            "states": list(self.states),
            "infos": list(self.infos),
            "initial_state": self.initial_state,
            "meta": meta,
        }


class Agent:
    """通用试玩循环：结束只认 done，死局/上限单独标注、不冒充通关。"""

    def __init__(
        self,
        adapter: GameAdapter,
        *,
        max_steps: int = 200,
        policy_factory: Callable[[int], ActionPolicy] | None = None,
        avoid_repeat: bool = False,
    ) -> None:
        _check_adapter(adapter)
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 0:
            raise ValueError(f"max_steps 必须是非负 int，收到 {max_steps!r}")
        self._adapter = adapter
        self._max_steps = max_steps
        self._policy_factory = policy_factory
        self._avoid_repeat = bool(avoid_repeat)

    def _make_policy(self, seed: int) -> ActionPolicy:
        if self._policy_factory is None:
            return SeededRandomPolicy(seed, avoid_repeat=self._avoid_repeat)
        policy = self._policy_factory(seed)
        if not callable(getattr(policy, "choose", None)):
            raise TypeError("policy_factory 必须返回带 choose(state, legal) 的对象")
        return policy

    def run(self, seed: int) -> RunResult:
        seed = normalize_seed(seed)
        adapter = self._adapter
        policy = self._make_policy(seed)

        actions: list[str] = []
        states: list[dict] = []
        infos: list[dict] = []
        initial_state: dict = {}

        def crash_result(
            frame: int, attempted_action: str | None, exc: Exception,
            operation: str = "step",
        ) -> RunResult:
            """P1-3：Adapter 边界异常 -> 结构化 crash 记录（前缀动作全部保留）。

            frame：崩溃关联帧号——reset/get_state 崩溃为 0，legal 崩溃为
            len(actions)（读取 legal 的帧），step 崩溃为 len(actions)+1（未遂
            动作的序号）。未遂动作不进 actions/states/infos，三数组保持等长。
            operation：崩溃发生的 Adapter 接口（reset/get_state/get_legal_actions/step）。
            """
            return RunResult(
                seed=seed,
                initial_state=initial_state,
                actions=actions,
                states=states,
                infos=infos,
                status=STATUS_CRASH,
                done=False,
                max_steps=self._max_steps,
                policy=getattr(policy, "name", type(policy).__name__),
                crash={
                    "frame": frame,
                    "attempted_action": attempted_action,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "operation": operation,
                },
            )

        try:
            adapter.reset(seed)
        except Exception as exc:  # noqa: BLE001 - Adapter 边界异常采集成 crash
            return crash_result(0, None, exc, operation="reset")
        try:
            state = _require_state(adapter.get_state(), "get_state()")
        except Exception as exc:  # noqa: BLE001
            return crash_result(0, None, exc, operation="get_state")
        initial_state = copy.deepcopy(state)

        while True:
            # ① done 最高优先：任何时刻 done 为真立即正常结束
            if bool(state["done"]):
                status = STATUS_SOLVED
                break
            # ② 步数上限：非通关，单独标注（先于死局检查，语义由回归测试固化）
            if len(actions) >= self._max_steps:
                status = STATUS_MAX_STEPS
                break
            # ③ 非 done 且无合法动作 = 死局，只标注，不写 done、不抛异常
            try:
                raw_legal = adapter.get_legal_actions()
                if not isinstance(raw_legal, (list, tuple)):
                    raise TypeError(
                        f"get_legal_actions() 必须返回 list，收到 {raw_legal!r}"
                    )
                legal = list(raw_legal)
                if not all(isinstance(a, str) for a in legal):
                    raise TypeError(f"legal actions 必须都是 str，收到 {legal!r}")
            except Exception as exc:  # noqa: BLE001
                return crash_result(len(actions), None, exc, operation="get_legal_actions")
            if not legal:
                status = STATUS_DEADLOCK
                break

            action = policy.choose(state, legal)
            if action not in legal:
                # 策略错误不属 Adapter 边界，保持外抛（hosts 会兜底成退出码 2）
                raise ValueError(f"策略返回了非法动作 {action!r}，合法动作: {legal!r}")

            try:
                next_state, info = adapter.step(action)
                state = _require_state(next_state, "step()")
                if not isinstance(info, dict):
                    raise TypeError(f"step() 的 info 必须是 dict，收到 {info!r}")
            except Exception as exc:  # noqa: BLE001
                # 未遂动作不进 actions/states/infos；崩溃动作记入 crash
                return crash_result(len(actions) + 1, action, exc)

            actions.append(action)
            states.append(copy.deepcopy(state))
            infos.append(
                {
                    "action": action,
                    "moved": bool(info.get("moved", False)),
                    "pushed": bool(info.get("pushed", False)),
                }
            )

        return RunResult(
            seed=seed,
            initial_state=initial_state,
            actions=actions,
            states=states,
            infos=infos,
            status=status,
            done=bool(state["done"]),
            max_steps=self._max_steps,
            policy=getattr(policy, "name", type(policy).__name__),
        )


# ---------------------------------------------------------------------------
# 落盘
# ---------------------------------------------------------------------------
def save_record(record: dict, path: str | Path) -> Path:
    """把记录原子写入 JSON 文件（先写临时文件再替换，避免半截文件）。

    临时文件名唯一（tempfile.mkstemp，已知风险 1）：固定 ``name + '.tmp'``
    会让并行写同一路径的进程互相替换/删除对方的临时文件。
    """
    if not isinstance(record, dict):
        raise TypeError(f"record 必须是 dict，收到 {type(record).__name__}")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_name: str | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=target.parent, prefix=target.name + ".", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(record, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        # Windows 上多个写者并发 replace 同一目标时，MoveFileEx 会瞬时拒绝
        # 访问（WinError 5，目标正被另一个 replace 占用）；有界重试即可，
        # 每次 replace 本身仍是原子的。耗尽重试则按原样抛给调用方。
        for attempt in range(20):
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(min(0.005 * (attempt + 1), 0.05))
        tmp_name = None  # 已被 replace 移走
    except TypeError as exc:
        raise ValueError(f"record 含不可 JSON 序列化的对象: {exc}") from exc
    finally:
        # 成功时 tmp 已被 os.replace 移走；失败时清理残留的唯一临时文件
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return target


# ---------------------------------------------------------------------------
# 回放（第3步复现的基础）
# ---------------------------------------------------------------------------
@dataclass
class ReplayReport:
    """回放结果；``mismatches`` 用 -1 表示 initial_state 不一致，>=0 为动作下标。"""

    ok: bool
    status: str  # ok | mismatch | extra_actions | crash
    applied: int
    mismatches: list[int]
    error: str | None = None


def replay(adapter: GameAdapter, record: dict, *, verify: bool = True) -> ReplayReport:
    """用记录里的 ``seed + actions`` 重放，并按 ``states`` 逐帧校验。

    - 每步前先判 done，记录里多余的动作只标 ``extra_actions``，不会硬调 step；
    - step 异常被捕获为 ``status="crash"``，不会把调用方炸掉（风险4）。
    """
    _check_adapter(adapter)
    if not isinstance(record, dict):
        raise TypeError(f"record 必须是 dict，收到 {type(record).__name__}")
    if "seed" not in record or "actions" not in record:
        raise ValueError("记录缺少 seed 或 actions")
    seed = normalize_seed(record["seed"])
    actions = record["actions"]
    if not isinstance(actions, list):
        raise ValueError("记录的 actions 必须是 list")

    states = record.get("states")
    if verify:
        if not isinstance(states, list) or len(states) != len(actions):
            raise ValueError("记录不合法：verify=True 时 states 必须是与 actions 等长的 list")

    mismatches: list[int] = []
    applied = 0
    status = "ok"
    error: str | None = None

    try:
        adapter.reset(seed)
        state = _require_state(adapter.get_state(), "replay get_state()")

        initial_state = record.get("initial_state")
        if verify and initial_state is not None:
            if canonical_json(state) != canonical_json(initial_state):
                mismatches.append(-1)

        for index, action in enumerate(actions):
            # 先判 done：回放末端不硬走，避免 step(done) 崩溃
            if bool(state["done"]):
                status = "extra_actions"
                break
            try:
                next_state, _info = adapter.step(action)
            except Exception as exc:  # noqa: BLE001 - 回放要报告而不是抛出
                status = "crash"
                error = f"{type(exc).__name__}: {exc}"
                break
            state = _require_state(next_state, "replay step()")
            applied += 1
            if verify and canonical_json(state) != canonical_json(states[index]):
                mismatches.append(index)
    except Exception as exc:  # noqa: BLE001 - reset/get_state 异常同样转为报告
        status = "crash"
        error = f"{type(exc).__name__}: {exc}"

    if status == "ok" and mismatches:
        status = "mismatch"
    return ReplayReport(
        ok=status == "ok",
        status=status,
        applied=applied,
        mismatches=mismatches,
        error=error,
    )


# ---------------------------------------------------------------------------
# 入口：装配具体游戏后注入 Agent（core.py 本身不 import game）
# ---------------------------------------------------------------------------
def _main() -> int:
    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    # 入口装配：仅在 __main__ 中接触具体游戏
    from game.sokoban import SokobanAdapter, render  # noqa: E402

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

    seed, max_steps = 42, 200
    result = Agent(SokobanAdapter(), max_steps=max_steps).run(seed)
    record = result.to_record()

    # 先校验后落盘（已知风险 2）：回放 ok 才覆盖 runs/demo.json；
    # 否则本局记录另存 demo_suspect.json，避免坏轨迹覆盖上一局好记录。
    reuse = replay(SokobanAdapter(), record)
    if reuse.ok:
        record_target = root / "runs" / "demo.json"
    else:
        record_target = root / "runs" / "demo_suspect.json"
    path = save_record(record, record_target)

    final_state = result.states[-1] if result.states else result.initial_state
    print("=== Agent demo ===")
    print(f"seed={record['seed']} max_steps={max_steps} policy={result.policy}")
    print(f"status={result.status} done={result.done} steps={len(result.actions)}")
    print(f"record={path}")
    if result.status == STATUS_CRASH and result.crash:
        print(
            f"试玩崩溃：第 {result.crash['frame']} 步动作 "
            f"{result.crash['attempted_action']!r} -> "
            f"{result.crash['error_type']}: {result.crash['error']}"
        )
    if result.status == STATUS_DEADLOCK:
        print("注意：死局（legal=[] 且 done=False），记录已保存，交由后续检测器处理。")
    elif result.status == STATUS_MAX_STEPS:
        print(f"注意：达到步数上限 {max_steps}，未通关（done=False）。")
    print("--- final board ---")
    print(render(final_state))

    print("--- replay ---")
    print(f"status={reuse.status} applied={reuse.applied} ok={reuse.ok}")
    if not reuse.ok:
        print(f"mismatches={reuse.mismatches} error={reuse.error}")
    return 0 if reuse.ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())