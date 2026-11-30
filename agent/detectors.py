"""agent/detectors.py — 通用 + 推箱子缺陷检测器（纯库）。

用途
----
给「自动试玩 + 缺陷复现」提供可复用的检测规则：试玩或回放的每一帧都可以
丢进 :func:`run_all`，拿到一组 :class:`Defect`。本文件只负责「看」，不负责
「走」——不 reset、不 step、不读文件。

架构铁律（本项目不可破坏）
--------------------------
- 不 import ``game/`` 下任何模块，也不 import ``agent.core``；只依赖标准库，
  可以单独 import、单独自测。
- 通用检测器只读 state 的通用字段 ``step_count / done / raw``、``info``，
  以及整轮上下文 ``ctx``（合法动作 / status / 来源），**不假设推箱子语义**。
- 推箱子检测器单独注册在 ``group="sokoban"``，默认不启用；换游戏时只传
  自己的分组，通用检测器不会误伤（第 4 步第二宿主就靠这条）。
- 纯函数式观察：不打印、不随机、不看时间、不读环境变量。同样的
  ``(prev, action, next, info, ctx)`` 永远得到同样的缺陷列表。

关键约定：帧（frame）与 step
----------------------------
- ``step = 0``：``reset()`` 之后的初始帧，没有动作（prev / action / info 都是 None）。
- ``step = k``：第 k 个动作执行之后的帧（k >= 1）。
- ``Defect.step`` 一律用这个**帧序号**，**绝不用** ``state["step_count"]``：
  step_count 本身正是被检测对象（它坏了），拿它定位会让「同一缺陷」错位
  （CONTEXT 第 1 步风险 5）。

一帧可能有多条缺陷
------------------
``Detector.check()`` 返回 ``None`` / ``Defect`` / ``list[Defect]``：单规则检测器
返回单个，一帧能命中多条规则的检测器（步数、非法推箱）返回列表。``run_all``
负责归一化，并按 ``(type, step)`` 去重（一帧一类型只留一条）。
"""

from __future__ import annotations

import copy
import math
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Sequence

__all__ = [
    # 分组
    "GROUP_GENERIC",
    "GROUP_SOKOBAN",
    "ALL_GROUPS",
    # 严重级
    "SEVERITY_ORDER",
    "SEVERITY_WARNING",
    "SEVERITY_ERROR",
    "SEVERITY_CRITICAL",
    # 整轮 status / 上下文来源
    "STATUS_SOLVED",
    "STATUS_DEADLOCK",
    "SOURCE_LIVE",
    "SOURCE_OFFLINE",
    "SOURCE_REPLAY",
    # 缺陷类型
    "TYPE_DEADLOCK",
    "TYPE_STEP_COUNT",
    "TYPE_STEP_AFTER_DONE",
    "TYPE_STATE_MISSING",
    "TYPE_DETECTOR_ERROR",
    "TYPE_SOKOBAN_RAW_INVALID",
    "TYPE_SOKOBAN_OUT_OF_BOUNDS",
    "TYPE_SOKOBAN_BOX_OVERLAP",
    "TYPE_SOKOBAN_BOX_COUNT",
    "TYPE_SOKOBAN_BOX_IN_WALL",
    "TYPE_SOKOBAN_PLAYER_IN_WALL",
    "TYPE_SOKOBAN_PLAYER_BOX_OVERLAP",
    "TYPE_SOKOBAN_BOX_GOAL_MISMATCH",
    "TYPE_SOKOBAN_CORNER_DEADLOCK",
    # 数据结构
    "Defect",
    "CheckContext",
    "Detector",
    # 注册 / 执行
    "register",
    "registered",
    "run_all",
    # 通用检测器
    "DeadlockDetector",
    "StepCountDetector",
    "StateShapeDetector",
    # 推箱子检测器
    "SokobanRawShapeDetector",
    "SokobanOutOfBoundsDetector",
    "SokobanBoxOverlapDetector",
    "SokobanBoxCountDetector",
    "SokobanBoxInWallDetector",
    "SokobanPlayerInWallDetector",
    "SokobanPlayerBoxOverlapDetector",
    "SokobanBoxGoalBalanceDetector",
    "SokobanCornerDeadlockDetector",
]

# ---------------------------------------------------------------------------
# 1. 契约常量
# ---------------------------------------------------------------------------

# 分组：通用检测器默认全开；游戏特定检测器必须显式传 group 才启用。
GROUP_GENERIC = "generic"
GROUP_SOKOBAN = "sokoban"
ALL_GROUPS = (GROUP_GENERIC, GROUP_SOKOBAN)

# 整轮 status 字符串。与 agent/core.py 的 STATUS_* 保持一致——这里刻意用
# 纯字符串契约而不是 import，保证 detectors.py 零依赖、可单独运行。
STATUS_SOLVED = "solved"
STATUS_DEADLOCK = "deadlock"

# 上下文来源标记：live=边跑边判，offline=直接判记录里的 states，
# replay=用 adapter 重放时判。
SOURCE_LIVE = "live"
SOURCE_OFFLINE = "offline"
SOURCE_REPLAY = "replay"
SOURCES = (SOURCE_LIVE, SOURCE_OFFLINE, SOURCE_REPLAY)

# 缺陷类型。报告、去重、复现判定都用这些字符串，禁止在业务代码里裸写字面量。
TYPE_DEADLOCK = "deadlock"                      # 死局 / 假通关
TYPE_STEP_COUNT = "step_count"                  # step_count 未按 +1 递增
TYPE_STEP_AFTER_DONE = "step_after_done"        # done 之后还在 step
TYPE_STATE_MISSING = "state_missing"            # 通用字段缺失 / 类型错
TYPE_DETECTOR_ERROR = "detector_error"          # 检测器自身抛异常（兜底）
TYPE_SOKOBAN_RAW_INVALID = "sokoban.raw_invalid"        # raw 结构非法
TYPE_SOKOBAN_OUT_OF_BOUNDS = "sokoban.out_of_bounds"    # player/box 越界
TYPE_SOKOBAN_BOX_OVERLAP = "sokoban.box_overlap"        # 箱子重叠
TYPE_SOKOBAN_BOX_COUNT = "sokoban.box_count"            # 箱子数变化
TYPE_SOKOBAN_BOX_IN_WALL = "sokoban.box_in_wall"        # 箱子进墙
TYPE_SOKOBAN_PLAYER_IN_WALL = "sokoban.player_in_wall"  # 玩家在墙内
TYPE_SOKOBAN_PLAYER_BOX_OVERLAP = "sokoban.player_box_overlap"  # 玩家与箱子重叠
TYPE_SOKOBAN_BOX_GOAL_MISMATCH = "sokoban.box_goal_mismatch"    # 箱子与目标不配平
TYPE_SOKOBAN_CORNER_DEADLOCK = "sokoban.corner_deadlock"  # 箱子角落死局

# 严重级。语义：
#   warning  —— 工具自身的问题，不影响对局面的判断；
#   error    —— 明确的规则违反，但状态结构完整；
#   critical —— 记录/状态已不可信，后面所有结论（含「是否复现」）都别当真。
SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"
SEVERITY_CRITICAL = "critical"
SEVERITY_ORDER = (SEVERITY_WARNING, SEVERITY_ERROR, SEVERITY_CRITICAL)


# ---------------------------------------------------------------------------
# 2. 小工具
# ---------------------------------------------------------------------------
def _is_int(value: Any) -> bool:
    """严格 int：``bool`` 是 int 的子类，必须排除（True 不能当 step_count=1）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_pair(value: Any) -> tuple[int, int] | None:
    """把 ``[row, col]`` / ``(row, col)`` 规范成 tuple；不是两个 int 就返回 None。

    坐标比较一律用 tuple（CONTEXT 风险 6：不直接 == list）。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    row, col = value
    if not (_is_int(row) and _is_int(col)):
        return None
    return (row, col)


def _is_pair_list(value: Any) -> bool:
    """``boxes/walls/goals`` 必须是坐标列表（空列表也算合法）。"""
    if not isinstance(value, (list, tuple)):
        return False
    return all(_is_pair(item) is not None for item in value)


def _jsonable(value: Any) -> Any:
    """把任意值转成 JSON 安全结构；转不了就用 repr 字符串兜底。

    报告要能无条件 ``json.dump``，不能因为 adapter 塞了一个奇怪对象就炸。
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        # NaN / Infinity 不是标准 JSON，转成字符串，避免写出非法 JSON。
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        # set 无序，输出前按 repr 排序，保证同一输入得到同一报告。
        return [_jsonable(item) for item in sorted(value, key=repr)]
    return repr(value)


def _frame_evidence(
    prev_state: Any,
    action: Any,
    next_state: Any,
    info: Any,
    extra: dict | None = None,
) -> dict:
    """统一的证据快照：前后状态 + 动作 + info + 检测器附加信息。

    构造 :class:`Defect` 时会整体深拷贝，所以这里直接传引用即可。
    """
    return {
        "prev": prev_state,
        "action": action,
        "next": next_state,
        "info": info,
        "extra": dict(extra) if extra else {},
    }


# ---------------------------------------------------------------------------
# 3. Defect / CheckContext / Detector
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Defect:
    """一条缺陷记录。

    Attributes:
        type: 缺陷类型，取本模块 ``TYPE_*`` 常量（报告和复现判定都靠它）。
        step: 帧序号（0=初始帧，k=第 k 个动作后），**不是** step_count。
        detail: 人可读的一句话；字段顺序固定，同样的输入得到同样的文字。
        severity: ``warning`` / ``error`` / ``critical``，见 ``SEVERITY_ORDER``。
        evidence: 默认 ``{"prev", "action", "next", "info", "extra"}``；
            构造时深拷贝，后续 state 变化不会污染已生成的缺陷。
    """

    type: str
    step: int
    detail: str
    severity: str = SEVERITY_ERROR
    evidence: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type:
            raise ValueError(f"Defect.type 必须是非空 str，收到 {self.type!r}")
        if not _is_int(self.step) or self.step < 0:
            raise ValueError(f"Defect.step 必须是非负 int（帧序号），收到 {self.step!r}")
        if self.severity not in SEVERITY_ORDER:
            raise ValueError(
                f"Defect.severity 必须是 {SEVERITY_ORDER} 之一，收到 {self.severity!r}"
            )
        if not isinstance(self.evidence, dict):
            raise TypeError(f"Defect.evidence 必须是 dict，收到 {type(self.evidence).__name__}")

        # 深拷贝证据：回放时 state 对象后面还可能变，报告不能跟着变。
        # deepcopy 失败（极端自定义对象）就退化成 JSON 安全快照，绝不因此抛错。
        try:
            snapshot = copy.deepcopy(self.evidence)
        except Exception:  # noqa: BLE001 - 证据快照失败不应影响缺陷本身
            snapshot = _jsonable(self.evidence)
        object.__setattr__(self, "evidence", snapshot)

    @property
    def key(self) -> tuple[str, int]:
        """复现判定键 ``(type, step)``。

        只比类型和帧号：detail 的措辞可能因「离线没有 legal」「回放有 legal」
        而不同，拿它一起比会把复现成功误判成未复现。
        """
        return (self.type, self.step)

    def to_dict(self) -> dict:
        """报告用字典；evidence 再做一次 JSON 安全转换，调用方随便改。"""
        return {
            "type": self.type,
            "step": self.step,
            "detail": self.detail,
            "severity": self.severity,
            "evidence": _jsonable(self.evidence),
        }

    def __str__(self) -> str:
        return f"[{self.severity}] {self.type} @step {self.step}: {self.detail}"


@dataclass(frozen=True)
class CheckContext:
    """一帧的上下文（不是游戏语义，是整轮运行的信息）。

    Attributes:
        step: 帧序号，必须和 :class:`Defect` 的 step 一致。
        legal: next_state 下的合法动作；``None`` 表示拿不到（离线判记录时
            记录里没有 legal，不能瞎猜）。
        status: 整轮 status（solved / deadlock / max_steps）；只有末帧才给，
            中间帧为 None。
        source: 来源，取 ``SOURCE_*``。
        seed: 本轮种子，仅用于报告展示，检测器不依赖它。
    """

    step: int
    legal: tuple[str, ...] | None = None
    status: str | None = None
    source: str = SOURCE_LIVE
    seed: int | None = None

    def __post_init__(self) -> None:
        if not _is_int(self.step) or self.step < 0:
            raise ValueError(f"CheckContext.step 必须是非负 int，收到 {self.step!r}")
        if self.legal is not None:
            if isinstance(self.legal, str) or not isinstance(self.legal, (list, tuple)):
                raise TypeError(
                    f"CheckContext.legal 必须是动作序列或 None，收到 {type(self.legal).__name__}"
                )
            legal = tuple(self.legal)
            if not all(isinstance(item, str) for item in legal):
                raise TypeError(f"CheckContext.legal 里的动作必须都是 str，收到 {self.legal!r}")
            object.__setattr__(self, "legal", legal)
        if self.status is not None and not isinstance(self.status, str):
            raise TypeError(f"CheckContext.status 必须是 str 或 None，收到 {self.status!r}")
        if self.source not in SOURCES:
            raise ValueError(f"CheckContext.source 必须是 {SOURCES} 之一，收到 {self.source!r}")
        if self.seed is not None and not _is_int(self.seed):
            raise TypeError(f"CheckContext.seed 必须是 int 或 None，收到 {self.seed!r}")


class Detector:
    """检测器基类。

    子类只需要实现 :meth:`check`；造缺陷统一用 :meth:`emit`，这样 step、证据
    格式、深拷贝都不会各写各的。检测器可以读 state，但**不得修改** state。
    """

    name = "detector"

    def check(
        self,
        prev_state: Any,
        action: Any,
        next_state: Any,
        info: Any,
        ctx: CheckContext,
    ) -> Defect | list[Defect] | None:
        """检查一帧，返回缺陷（没有就 None）。

        Args:
            prev_state: 上一帧 state；step=0 时为 None。
            action: 从 prev 到 next 执行的动作；step=0 时为 None。
            next_state: 当前帧 state。
            info: ``step()`` 返回的 info；step=0 时为 None。
            ctx: 当前帧上下文。

        Returns:
            None / 单个 Defect / Defect 列表。
        """
        raise NotImplementedError(f"{type(self).__name__}.check() 未实现")

    def emit(
        self,
        ctx: CheckContext,
        prev_state: Any,
        action: Any,
        next_state: Any,
        info: Any,
        *,
        defect_type: str,
        detail: str,
        severity: str = SEVERITY_ERROR,
        extra: dict | None = None,
    ) -> Defect:
        """按统一格式造一条缺陷（step 固定取当前帧，子类不用自己填）。"""
        return Defect(
            type=defect_type,
            step=ctx.step,
            detail=detail,
            severity=severity,
            evidence=_frame_evidence(prev_state, action, next_state, info, extra),
        )


# ---------------------------------------------------------------------------
# 4. 注册表 / run_all
# ---------------------------------------------------------------------------
# group -> 检测器列表（注册顺序即执行顺序，保证报告顺序稳定）
_REGISTRY: dict[str, list[Detector]] = {}


def register(detector: Detector, *, group: str = GROUP_GENERIC) -> Detector:
    """注册一个检测器实例，返回它本身（方便链式写）。

    Args:
        detector: :class:`Detector` 子类实例（不是类）。
        group: 分组名，默认 ``generic``（默认启用）；游戏特定检测器传自己的组名。

    Raises:
        TypeError: detector 不是 Detector 实例。
        ValueError: group 非法，或同组已经有同名检测器（防重复注册）。
    """
    if not isinstance(detector, Detector):
        raise TypeError(f"register() 需要 Detector 实例，收到 {type(detector).__name__}")
    if not isinstance(group, str) or not group:
        raise ValueError(f"register() 的 group 必须是非空 str，收到 {group!r}")
    if detector.name in {item.name for item in _REGISTRY.get(group, ())}:
        raise ValueError(f"group={group!r} 里已经有同名检测器 {detector.name!r}，拒绝重复注册")
    _REGISTRY.setdefault(group, []).append(detector)
    return detector


def registered(group: str = GROUP_GENERIC) -> tuple[Detector, ...]:
    """取某个分组已注册的检测器（按注册顺序）。

    Raises:
        ValueError: 分组从未注册过任何检测器（大概率是组名拼错，直接报错比
            静默跳过安全）。
    """
    if group not in _REGISTRY:
        raise ValueError(f"未知分组 {group!r}，已注册的分组：{sorted(_REGISTRY)}")
    return tuple(_REGISTRY[group])


def _normalize_result(result: Any, ctx: CheckContext) -> tuple[Defect, ...]:
    """把 check() 的返回值归一成 tuple，并校验 step 与当前帧一致。"""
    if result is None:
        return ()
    if isinstance(result, Defect):
        items: list[Any] = [result]
    elif isinstance(result, (list, tuple)):
        items = list(result)
    else:
        raise TypeError(
            f"check() 必须返回 None / Defect / list[Defect]，收到 {type(result).__name__}"
        )

    defects: list[Defect] = []
    for item in items:
        if not isinstance(item, Defect):
            raise TypeError(f"check() 返回的列表里混入了 {type(item).__name__}，必须是 Defect")
        if item.step != ctx.step:
            # 防止检测器自己写错 step 导致「同一缺陷」对不上；用 emit() 不会发生。
            raise ValueError(
                f"缺陷 step={item.step} 与当前帧 step={ctx.step} 不一致；请用 emit() 造缺陷"
            )
        defects.append(item)
    return tuple(defects)


def run_all(
    prev_state: Any,
    action: Any,
    next_state: Any,
    info: Any,
    ctx: CheckContext,
    *,
    groups: Sequence[str] = (GROUP_GENERIC,),
) -> list[Defect]:
    """对一帧跑一遍检测器，返回缺陷列表（已按 ``(type, step)`` 去重）。

    Args:
        prev_state / action / next_state / info: 同 :meth:`Detector.check`。
        ctx: 当前帧上下文。
        groups: 要跑的分组，默认只有 ``("generic",)``。推箱子必须显式传
            ``ALL_GROUPS``（或 ``(GROUP_GENERIC, GROUP_SOKOBAN)``）才启用。

    Notes:
        - 单个检测器抛异常不会炸调用方：兜底成一条 ``detector_error``（warning）。
        - 同一帧同一 type 只保留第一条（注册顺序靠前者优先）。
        - ``detector_error`` 例外：去重键额外带检测器名，同帧多个检测器同时
          坏掉时每一条都会保留，调试时能看到全部原因。
        - 返回顺序 = groups 顺序 + 注册顺序，恒定可复现。
    """
    if not isinstance(ctx, CheckContext):
        raise TypeError(f"run_all() 需要 CheckContext，收到 {type(ctx).__name__}")
    if isinstance(groups, str):
        raise TypeError("groups 必须是分组名序列（如 (GROUP_GENERIC,)），不能是单个字符串")

    defects: list[Defect] = []
    # 去重键：普通缺陷用 (type, step)；detector_error 用 (type, step, 检测器名)。
    # 后者是必须的：同帧两个检测器同时抛异常时，只按 (type, step) 去重会把
    # 第二条同键吞掉，导致每帧只能看到一个出错原因。
    seen: set[tuple[Any, ...]] = set()

    for group in groups:
        for detector in registered(group):
            try:
                items = _normalize_result(
                    detector.check(prev_state, action, next_state, info, ctx), ctx
                )
            except Exception as exc:  # noqa: BLE001 - 检测器 bug 也要进报告，不能炸回放
                items = (
                    Defect(
                        type=TYPE_DETECTOR_ERROR,
                        step=ctx.step,
                        detail=f"{detector.name} 抛异常: {type(exc).__name__}: {exc}",
                        severity=SEVERITY_WARNING,
                        evidence=_frame_evidence(
                            prev_state,
                            action,
                            next_state,
                            info,
                            {
                                "detector": detector.name,
                                "error_type": type(exc).__name__,
                                "error": str(exc),
                            },
                        ),
                    ),
                )

            for defect in items:
                dedupe_key: tuple[Any, ...] = defect.key
                if defect.type == TYPE_DETECTOR_ERROR:
                    dedupe_key = (defect.type, defect.step, detector.name)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                defects.append(defect)

    return defects


# ---------------------------------------------------------------------------
# 5. 通用检测器（任何游戏可用，默认全开）
# ---------------------------------------------------------------------------
class DeadlockDetector(Detector):
    """死局 / 假通关（CONTEXT 风险 1：结束只认 done）。

    触发条件——``next.done`` 严格为 False，且满足任一：
      * ``ctx.legal == ()``：这一帧已经走不动了；
      * ``ctx.status == "deadlock"``：离线判记录时没有 legal，用记录里的
        status 兜底；
      * ``ctx.status == "solved"``：记录声称通关，但终态 done=False——假通关。

    不触发：
      * done=True：通关时 legal=[] 是正常现象，不是死局；
      * done 缺失 / 类型错：无法判断，交给 :class:`StateShapeDetector`。

    严重级：假通关 ``critical``，普通死局 ``error``（推箱子本来就会走死，
    死局本身是合法结局，危险的是把它当通关）。
    """

    name = "deadlock"

    def check(self, prev_state, action, next_state, info, ctx):
        if not isinstance(next_state, dict):
            return None
        if next_state.get("done") is not False:
            return None

        by_legal = ctx.legal is not None and len(ctx.legal) == 0
        by_status = ctx.status == STATUS_DEADLOCK
        by_fake_win = ctx.status == STATUS_SOLVED
        if not (by_legal or by_status or by_fake_win):
            return None

        # detail 按固定顺序拼，保证同一输入得到同一句话（复现判定虽只用
        # (type, step)，但报告里出现随机措辞会很难看）。
        if by_fake_win:
            detail = "记录声称 status=solved，但终态 done=False（假通关）"
            if by_legal:
                detail += "；且 legal=[]（死局）"
        elif by_legal and by_status:
            detail = "done=False 且 legal=[]（status=deadlock，死局不是通关）"
        elif by_legal:
            detail = "done=False 且 legal=[]（死局不是通关）"
        else:
            detail = "done=False 且 status=deadlock（死局不是通关）"

        triggers = [
            name
            for name, hit in (
                ("legal=[]", by_legal),
                ("status=deadlock", by_status),
                ("status=solved 但 done=False", by_fake_win),
            )
            if hit
        ]
        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_DEADLOCK,
            detail=detail,
            severity=SEVERITY_CRITICAL if by_fake_win else SEVERITY_ERROR,
            extra={
                "legal": list(ctx.legal) if ctx.legal is not None else None,
                "status": ctx.status,
                "triggers": triggers,
            },
        )


class StepCountDetector(Detector):
    """步数异常：``step_count`` 必须每步 +1；done 之后不能再有动作。

    CONTEXT 风险 5：step_count 是 ``step()`` 调用次数，不是位移；本检测器
    只看字段本身，位移看 ``info.moved/pushed``（由报告层记录）。

    三条规则：
      * ``step_count``：prev/next 都有合法 int 时，要求 next == prev + 1；
        不增 / 跳变 / 回退都算。
      * ``step_after_done``：prev.done 为 True 却还执行了动作（含 done 被回退）。
      * 初始帧（step 0）：step_count 必须是 0，否则 reset 没清干净。
    """

    name = "step_count"

    def check(self, prev_state, action, next_state, info, ctx):
        if not isinstance(next_state, dict):
            return None

        next_count = next_state.get("step_count")

        # step 0：没有 prev，只查「重置后计数必须归零」。
        if ctx.step == 0:
            if _is_int(next_count) and next_count != 0:
                return self.emit(
                    ctx,
                    prev_state,
                    action,
                    next_state,
                    info,
                    defect_type=TYPE_STEP_COUNT,
                    detail=f"初始帧 step_count 应为 0，实际 {next_count}",
                    severity=SEVERITY_ERROR,
                    extra={"step_count": next_count},
                )
            return None

        if not isinstance(prev_state, dict):
            return None

        defects: list[Defect] = []

        prev_count = prev_state.get("step_count")
        if _is_int(prev_count) and _is_int(next_count) and next_count != prev_count + 1:
            defects.append(
                self.emit(
                    ctx,
                    prev_state,
                    action,
                    next_state,
                    info,
                    defect_type=TYPE_STEP_COUNT,
                    detail=f"step_count 未按 +1 递增：{prev_count} -> {next_count}",
                    severity=SEVERITY_ERROR,
                    extra={"prev_step_count": prev_count, "next_step_count": next_count},
                )
            )

        if prev_state.get("done") is True:
            defects.append(
                self.emit(
                    ctx,
                    prev_state,
                    action,
                    next_state,
                    info,
                    defect_type=TYPE_STEP_AFTER_DONE,
                    detail=(
                        f"done=True 后仍执行动作 {action!r}"
                        f"（next.done={next_state.get('done')!r}）"
                    ),
                    severity=SEVERITY_ERROR,
                    extra={"action": action, "next_done": next_state.get("done")},
                )
            )

        return defects or None


class StateShapeDetector(Detector):
    """状态缺失 / 类型错：通用契约 ``step_count / done / raw`` 必须齐全且类型对。

    只查 ``next_state``：初始帧会作为 step 0 的 next 被查到，所以不重不漏。
    一帧只报一条（多个字段拼在 detail 里），避免一条坏记录刷 3 条噪点。

    类型要求（严格）：
      * step_count: int 且 >= 0（bool 不算 int）；
      * done: bool；
      * raw: dict。
    """

    name = "state_shape"

    def check(self, prev_state, action, next_state, info, ctx):
        if not isinstance(next_state, dict):
            return self.emit(
                ctx,
                prev_state,
                action,
                next_state,
                info,
                defect_type=TYPE_STATE_MISSING,
                detail=f"state 不是 dict（实际 {type(next_state).__name__}）",
                severity=SEVERITY_CRITICAL,
                extra={"actual_type": type(next_state).__name__},
            )

        problems: list[str] = []

        if "step_count" not in next_state:
            problems.append("缺少 step_count")
        else:
            value = next_state["step_count"]
            if not _is_int(value):
                problems.append(f"step_count 类型错（{type(value).__name__}）")
            elif value < 0:
                problems.append(f"step_count 为负（{value}）")

        if "done" not in next_state:
            problems.append("缺少 done")
        elif not isinstance(next_state["done"], bool):
            problems.append(f"done 类型错（{type(next_state['done']).__name__}）")

        if "raw" not in next_state:
            problems.append("缺少 raw")
        elif not isinstance(next_state["raw"], dict):
            problems.append(f"raw 类型错（{type(next_state['raw']).__name__}）")

        if not problems:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_STATE_MISSING,
            detail="；".join(problems),
            severity=SEVERITY_CRITICAL,
            extra={"problems": problems},
        )


# ---------------------------------------------------------------------------
# 6. 推箱子检测器（group="sokoban"，单独注册，默认不启用）
# ---------------------------------------------------------------------------
# 推箱子 raw 的特征字段。只有出现至少一个，才认为「这是推箱子，可以按推箱子
# 规则检查」；一个都没有就静默跳过，避免把第 4 步第二宿主的 raw 误判成推箱子。
_SOKOBAN_MARKERS = ("player_pos", "boxes", "walls", "goals")


def _sokoban_raw(state: Any) -> tuple[dict | None, list[str]]:
    """提取并校验推箱子 raw，返回 ``(raw, problems)`` 三态结果。

    - ``(None, [])``     : 不是推箱子（raw 不是 dict，或特征字段一个都没有）
                           -> 静默跳过，不报缺陷；
    - ``(None, [问题...])``: 是推箱子但 raw 结构非法
                           -> 由 :class:`SokobanRawShapeDetector` 报 raw_invalid，
                              其它推箱子检测器直接跳过，避免二次误报；
    - ``(raw, [])``      : 合法，可以继续做越界 / 推箱检查。

    已知盲区（有意为之，记录备查）：
      * 允许 ``boxes=[]``：真实推箱子关卡不允许空箱子（``_parse_level`` 会拒），
        但这里只看单帧结构，空列表结构上合法；
      * 不校验 ``len(boxes) == len(goals)``：配平不属于单帧结构，由独立的
        :class:`SokobanBoxGoalBalanceDetector` 检查。
    """
    raw = state.get("raw") if isinstance(state, dict) else None
    if not isinstance(raw, dict):
        return None, []
    if not any(marker in raw for marker in _SOKOBAN_MARKERS):
        return None, []

    problems: list[str] = []

    if "player_pos" not in raw:
        problems.append("缺少 player_pos")
    elif _is_pair(raw["player_pos"]) is None:
        problems.append("player_pos 不是 [row, col] 整数对")

    for key in ("boxes", "walls", "goals"):
        if key not in raw:
            problems.append(f"缺少 {key}")
        elif not _is_pair_list(raw[key]):
            problems.append(f"{key} 不是坐标列表")

    for key in ("height", "width"):
        if key not in raw:
            problems.append(f"缺少 {key}")
        else:
            value = raw[key]
            if not _is_int(value):
                problems.append(f"{key} 不是 int（{type(value).__name__}）")
            elif value <= 0:
                problems.append(f"{key} 不是正整数（{value}）")

    if problems:
        return None, problems
    return raw, []


class SokobanRawShapeDetector(Detector):
    """推箱子 raw 结构护栏：必备字段缺失 / 类型错时报警。

    没有这层护栏，``raw`` 字段一旦坏掉，越界 / 重叠 / 数量 / 进墙检测器都会
    因为「读不出来」而静默跳过，缺陷就漏了。本检测器只报结构问题，不判断玩法。
    """

    name = "sokoban.raw_shape"

    def check(self, prev_state, action, next_state, info, ctx):
        _raw, problems = _sokoban_raw(next_state)
        if not problems:
            return None
        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_RAW_INVALID,
            detail="raw 结构不合法：" + "；".join(problems),
            severity=SEVERITY_CRITICAL,
            extra={
                "problems": problems,
                "raw_keys": sorted(str(key) for key in next_state.get("raw", {})),
            },
        )


class SokobanOutOfBoundsDetector(Detector):
    """越界：player / box / wall / goal 坐标必须落在 ``[0,height) x [0,width)`` 内。

    坐标格式非法（不是整数对）到不了这里：``_sokoban_raw`` 的护栏会先把它
    报成 ``sokoban.raw_invalid``，本检测器只判数值越界。
    """

    name = "sokoban.out_of_bounds"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        height, width = raw["height"], raw["width"]
        player = _is_pair(raw["player_pos"])  # 结构护栏已保证不是 None
        player_bad = not (0 <= player[0] < height and 0 <= player[1] < width)

        def _out_of_bounds(positions: Any) -> list[tuple[int, int]]:
            bad = []
            for pos in positions:
                row, col = _is_pair(pos)  # 同上
                if not (0 <= row < height and 0 <= col < width):
                    bad.append((row, col))
            # 排序后输出：报告不依赖输入列表顺序，保证可复现。
            bad.sort()
            return bad

        bad_boxes = _out_of_bounds(raw["boxes"])
        bad_walls = _out_of_bounds(raw["walls"])
        bad_goals = _out_of_bounds(raw["goals"])

        if not (player_bad or bad_boxes or bad_walls or bad_goals):
            return None

        parts: list[str] = []
        if player_bad:
            parts.append(f"player ({player[0]}, {player[1]}) 越界")
        parts.extend(f"box ({row}, {col}) 越界" for row, col in bad_boxes)
        parts.extend(f"wall ({row}, {col}) 越界" for row, col in bad_walls)
        parts.extend(f"goal ({row}, {col}) 越界" for row, col in bad_goals)

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_OUT_OF_BOUNDS,
            detail=f"height={height}, width={width}；" + "；".join(parts),
            severity=SEVERITY_CRITICAL,
            extra={
                "height": height,
                "width": width,
                "player_out_of_bounds": player_bad,
                "out_of_bounds_boxes": [[row, col] for row, col in bad_boxes],
                "out_of_bounds_walls": [[row, col] for row, col in bad_walls],
                "out_of_bounds_goals": [[row, col] for row, col in bad_goals],
            },
        )


class SokobanBoxOverlapDetector(Detector):
    """箱子重叠：同一坐标出现两个及以上箱子。

    正常实现里 boxes 是 set，不该重叠；一旦重叠说明状态被改坏或 push 逻辑
    写错了。空 boxes（无箱子）不算缺陷，交给关卡配平去管。
    """

    name = "sokoban.box_overlap"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        boxes = [_is_pair(box) for box in raw["boxes"]]
        counts = Counter(boxes)
        duplicates = sorted(pos for pos, count in counts.items() if count > 1)
        if not duplicates:
            return None

        detail = "箱子重叠：" + "；".join(
            f"({row}, {col}) 出现 {counts[(row, col)]} 次" for row, col in duplicates
        )
        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_BOX_OVERLAP,
            detail=detail,
            severity=SEVERITY_CRITICAL,
            extra={
                "duplicate_positions": [[row, col] for row, col in duplicates],
                "box_count": len(boxes),
            },
        )


class SokobanBoxCountDetector(Detector):
    """箱子数变化：相邻两帧的 boxes 数量必须相等。

    箱子不能被凭空生成或吞掉。step 0 没有上一帧，跳过；上一帧 raw 不合法
    （或不是推箱子）也跳过——否则会把「上一帧读不出来」误报成数量变化。
    """

    name = "sokoban.box_count"

    def check(self, prev_state, action, next_state, info, ctx):
        next_raw, _problems = _sokoban_raw(next_state)
        if next_raw is None:
            return None

        prev_raw, _prev_problems = _sokoban_raw(prev_state)
        if prev_raw is None:
            return None

        prev_count = len(prev_raw["boxes"])
        next_count = len(next_raw["boxes"])
        if prev_count == next_count:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_BOX_COUNT,
            detail=f"箱子数变化：{prev_count} -> {next_count}",
            severity=SEVERITY_CRITICAL,
            extra={"prev_box_count": prev_count, "next_box_count": next_count},
        )


class SokobanBoxInWallDetector(Detector):
    """箱子进墙：箱子坐标与墙坐标重合。

    墙在 ``raw["walls"]``，箱子在 ``raw["boxes"]``；本检测器只做集合交集，
    不推断推箱方向。输出坐标一律排序，保证可复现。
    """

    name = "sokoban.box_in_wall"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        walls = {_is_pair(wall) for wall in raw["walls"]}
        boxes = {_is_pair(box) for box in raw["boxes"]}
        hits = sorted(boxes & walls)
        if not hits:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_BOX_IN_WALL,
            detail="箱子进墙：" + "、".join(f"({row}, {col})" for row, col in hits),
            severity=SEVERITY_CRITICAL,
            extra={
                "boxes_in_wall": [[row, col] for row, col in hits],
                "wall_count": len(walls),
                "box_count": len(raw["boxes"]),
            },
        )


class SokobanPlayerInWallDetector(Detector):
    """玩家在墙内：player_pos 与墙坐标重合。

    正常 move 逻辑绝不会把玩家移进墙；一旦重合说明状态被改坏或移动逻辑
    写错了。与 ``box_in_wall`` 一样只做集合成员判断，不推断移动方向。
    """

    name = "sokoban.player_in_wall"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        player = _is_pair(raw["player_pos"])
        walls = {_is_pair(wall) for wall in raw["walls"]}
        if player not in walls:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_PLAYER_IN_WALL,
            detail=f"玩家在墙内：({player[0]}, {player[1]})",
            severity=SEVERITY_CRITICAL,
            extra={"player_pos": [player[0], player[1]], "wall_count": len(walls)},
        )


class SokobanPlayerBoxOverlapDetector(Detector):
    """玩家与箱子重叠：同一坐标既有玩家又有箱子。

    推箱时玩家停在箱子原位、箱子离开，两者不该同格；重合说明状态被改坏
    或 push 逻辑写错了。
    """

    name = "sokoban.player_box_overlap"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        player = _is_pair(raw["player_pos"])
        boxes = {_is_pair(box) for box in raw["boxes"]}
        if player not in boxes:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_PLAYER_BOX_OVERLAP,
            detail=f"玩家与箱子重叠：({player[0]}, {player[1]})",
            severity=SEVERITY_CRITICAL,
            extra={"player_pos": [player[0], player[1]], "box_count": len(raw["boxes"])},
        )


class SokobanBoxGoalBalanceDetector(Detector):
    """箱子与目标配平：任一帧 ``len(boxes) == len(goals)``。

    与 ``box_count`` 的区别：box_count 看相邻两帧的数量变化，初始帧就损坏
    （没有上一帧可比）时看不见；本检测器看单帧自洽，第 0 帧也能发现。
    关卡解析已拒绝不配平关卡，记录里出现不配平 = 状态被改坏。
    """

    name = "sokoban.box_goal_balance"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        box_count = len(raw["boxes"])
        goal_count = len(raw["goals"])
        if box_count == goal_count:
            return None

        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_BOX_GOAL_MISMATCH,
            detail=f"箱子数（{box_count}）与目标数（{goal_count}）不配平",
            severity=SEVERITY_CRITICAL,
            extra={"box_count": box_count, "goal_count": goal_count},
        )


class SokobanCornerDeadlockDetector(Detector):
    """角落死局：不在目标上的箱子被墙/地图边界夹进直角，永远无法推出。

    判定：箱子的垂直方向（上或下）被挡，且水平方向（左或右）被挡。
    「挡」= 墙或地图外（与 game 侧 P2-2 规则一致：地图外视为墙）。
    此时两个可推方向所需的站位都被挡死，箱子不可能再移动。

    只覆盖最简单的静态角落死局；沿墙死锁、多箱冻结等更高级死局不在此列。
    严重级 error：这是真实玩法死局（局面本身可信），不是记录损坏——
    与通用 deadlock 检测器的「普通死局 error」语义对齐。
    """

    name = "sokoban.corner_deadlock"

    def check(self, prev_state, action, next_state, info, ctx):
        raw, _problems = _sokoban_raw(next_state)
        if raw is None:
            return None

        height, width = raw["height"], raw["width"]
        walls = {_is_pair(wall) for wall in raw["walls"]}
        goals = {_is_pair(goal) for goal in raw["goals"]}

        def blocked(pos: tuple[int, int]) -> bool:
            row, col = pos
            return pos in walls or not (0 <= row < height and 0 <= col < width)

        stuck: list[tuple[int, int]] = []
        for box in raw["boxes"]:
            row, col = _is_pair(box)
            if (row, col) in goals:
                continue
            vertical = blocked((row - 1, col)) or blocked((row + 1, col))
            horizontal = blocked((row, col - 1)) or blocked((row, col + 1))
            if vertical and horizontal:
                stuck.append((row, col))

        if not stuck:
            return None

        # 箱子重叠时同一坐标可能命中多次；去重排序，重复本身由 box_overlap 报。
        stuck = sorted(set(stuck))
        return self.emit(
            ctx,
            prev_state,
            action,
            next_state,
            info,
            defect_type=TYPE_SOKOBAN_CORNER_DEADLOCK,
            detail="箱子角落死局（不在目标上且无法再推动）："
            + "、".join(f"({row}, {col})" for row, col in stuck),
            severity=SEVERITY_ERROR,
            extra={"cornered_boxes": [[row, col] for row, col in stuck]},
        )


# ---------------------------------------------------------------------------
# 7. 默认注册（模块导入时执行一次）
# ---------------------------------------------------------------------------
def _register_defaults() -> None:
    """注册默认检测器：通用 3 个（默认全开）+ 推箱子 9 个（单独分组）。"""
    for detector in (DeadlockDetector(), StepCountDetector(), StateShapeDetector()):
        register(detector)
    for detector in (
        SokobanRawShapeDetector(),
        SokobanOutOfBoundsDetector(),
        SokobanBoxOverlapDetector(),
        SokobanBoxCountDetector(),
        SokobanBoxInWallDetector(),
        SokobanPlayerInWallDetector(),
        SokobanPlayerBoxOverlapDetector(),
        SokobanBoxGoalBalanceDetector(),
        SokobanCornerDeadlockDetector(),
    ):
        register(detector, group=GROUP_SOKOBAN)


_register_defaults()


# ---------------------------------------------------------------------------
# 8. __main__ 自测：合成坏帧 + 正常帧，覆盖全部 14 种 type
# ---------------------------------------------------------------------------
_SELFTEST_GROUP = "_selftest"


def _mk_state(
    step_count: int,
    done: bool,
    *,
    player: tuple[int, int] = (3, 4),
    boxes: tuple[tuple[int, int], ...] = ((2, 4),),
    walls: tuple[tuple[int, int], ...] = ((0, 0),),
    goals: tuple[tuple[int, int], ...] = ((2, 6),),
    height: int = 6,
    width: int = 9,
) -> dict:
    """自测用：造一个字段合法的推箱子 state。

    坐标故意用 tuple 而真实 adapter 给 list，顺便验证「list / tuple 都能吃」。
    """
    return {
        "step_count": step_count,
        "done": done,
        "raw": {
            "player_pos": player,
            "boxes": list(boxes),
            "walls": list(walls),
            "goals": list(goals),
            "height": height,
            "width": width,
        },
    }


class _BoomDetector(Detector):
    """自测用：故意抛异常，验证 run_all 的兜底不会中断回放。

    构造时传不同 name，用来验证「同帧多个检测器同时坏掉」时不会互相吞掉。
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def check(self, prev_state, action, next_state, info, ctx):
        raise RuntimeError("自测用：故意抛异常")


def _selftest() -> int:
    """跑一遍合成用例，打印每种缺陷；全部符合预期返回 0，否则返回 1。

    覆盖：14 种 type、step 定位、严重级、确定性（同输入跑两遍结果一致）、
    检测器异常兜底。
    """
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

    good0 = _mk_state(0, False)

    # 用例 = (说明, prev, action, next, info, ctx, 预期 type 列表)
    cases = [
        (
            "正常初始帧",
            None,
            None,
            good0,
            None,
            CheckContext(step=0, legal=("UP", "DOWN", "LEFT", "RIGHT"), seed=42),
            [],
        ),
        (
            "死局（legal=[] 且 status=deadlock）",
            good0,
            "RIGHT",
            _mk_state(1, False, player=(3, 5)),
            {"action": "RIGHT", "moved": True, "pushed": False},
            CheckContext(step=1, legal=(), status=STATUS_DEADLOCK, seed=42),
            [TYPE_DEADLOCK],
        ),
        (
            "假通关（done=False 但 status=solved）",
            _mk_state(1, False, player=(3, 5)),
            "RIGHT",
            _mk_state(2, False, player=(3, 6)),
            {"action": "RIGHT", "moved": True, "pushed": False},
            CheckContext(step=2, legal=(), status=STATUS_SOLVED, seed=42),
            [TYPE_DEADLOCK],
        ),
        (
            "done 后还 step + step_count 跳变",
            _mk_state(2, True),
            "LEFT",
            _mk_state(5, True),
            {"action": "LEFT", "moved": False, "pushed": False},
            CheckContext(step=3, legal=("UP",), seed=42),
            [TYPE_STEP_COUNT, TYPE_STEP_AFTER_DONE],
        ),
        (
            "状态缺 done + raw 缺 width/goals",
            _mk_state(3, False),
            "DOWN",
            {
                "step_count": 4,
                "raw": {
                    "player_pos": (1, 1),
                    "boxes": [[2, 2]],
                    "walls": [],
                    "height": 6,
                },
            },
            {"action": "DOWN", "moved": True, "pushed": False},
            CheckContext(step=4, legal=None, seed=42),
            [TYPE_STATE_MISSING, TYPE_SOKOBAN_RAW_INVALID],
        ),
        (
            "推箱子局面损坏（越界/重叠/数量/进墙/配平/角落死局）",
            _mk_state(4, False),
            "UP",
            _mk_state(5, False, player=(9, 9), boxes=((0, 0), (0, 0), (0, 0))),
            {"action": "UP", "moved": False, "pushed": False},
            CheckContext(step=5, legal=("UP",), seed=42),
            [
                TYPE_SOKOBAN_OUT_OF_BOUNDS,
                TYPE_SOKOBAN_BOX_OVERLAP,
                TYPE_SOKOBAN_BOX_COUNT,
                TYPE_SOKOBAN_BOX_IN_WALL,
                TYPE_SOKOBAN_BOX_GOAL_MISMATCH,
                TYPE_SOKOBAN_CORNER_DEADLOCK,
            ],
        ),
        (
            "玩家在墙内",
            _mk_state(5, False),
            "UP",
            _mk_state(6, False, player=(0, 0)),
            {"action": "UP", "moved": True, "pushed": False},
            CheckContext(step=6, legal=("UP",), seed=42),
            [TYPE_SOKOBAN_PLAYER_IN_WALL],
        ),
        (
            "玩家与箱子重叠",
            _mk_state(6, False),
            "UP",
            _mk_state(7, False, player=(2, 4)),
            {"action": "UP", "moved": True, "pushed": False},
            CheckContext(step=7, legal=("UP",), seed=42),
            [TYPE_SOKOBAN_PLAYER_BOX_OVERLAP],
        ),
        (
            "箱子与目标不配平（初始帧损坏也能发现）",
            None,
            None,
            _mk_state(0, False, boxes=((2, 4), (2, 5))),
            None,
            CheckContext(step=0, legal=("UP",), seed=42),
            [TYPE_SOKOBAN_BOX_GOAL_MISMATCH],
        ),
        (
            "墙/目标越界",
            _mk_state(8, False),
            "UP",
            _mk_state(9, False, walls=((0, 0), (99, 99)), goals=((-1, 0),)),
            {"action": "UP", "moved": True, "pushed": False},
            CheckContext(step=9, legal=("UP",), seed=42),
            [TYPE_SOKOBAN_OUT_OF_BOUNDS],
        ),
        (
            "角落死局（箱子不在目标上，被墙夹进直角）",
            _mk_state(9, False),
            "UP",
            _mk_state(10, False, boxes=((1, 1),), walls=((0, 1), (1, 0))),
            {"action": "UP", "moved": True, "pushed": True},
            CheckContext(step=10, legal=("UP",), seed=42),
            [TYPE_SOKOBAN_CORNER_DEADLOCK],
        ),
        (
            "角落但箱子在目标上：不算死局",
            _mk_state(10, False, boxes=((1, 1),), walls=((0, 1), (1, 0))),
            "UP",
            _mk_state(11, False, boxes=((1, 1),), walls=((0, 1), (1, 0)), goals=((1, 1),)),
            {"action": "UP", "moved": False, "pushed": False},
            CheckContext(step=11, legal=("UP",), seed=42),
            [],
        ),
        (
            "只贴一面墙：不算角落死局",
            _mk_state(11, False, boxes=((1, 1),), walls=((0, 1), (1, 0)), goals=((1, 1),)),
            "UP",
            _mk_state(12, False, boxes=((1, 1),), walls=((0, 1),)),
            {"action": "UP", "moved": True, "pushed": True},
            CheckContext(step=12, legal=("UP",), seed=42),
            [],
        ),
    ]

    print("=== agent/detectors.py 自测 ===")
    failed = 0
    all_defects: list[Defect] = []

    for name, prev, action, next_state, info, ctx, expected in cases:
        first = run_all(prev, action, next_state, info, ctx, groups=ALL_GROUPS)
        second = run_all(prev, action, next_state, info, ctx, groups=ALL_GROUPS)
        got = [defect.type for defect in first]
        all_defects.extend(first)

        print(f"[{ctx.step}] {name} -> {len(first)} 条")
        if not first:
            print("      （无缺陷）")
        for defect in first:
            print(f"      {defect}")

        if sorted(got) != sorted(expected):
            failed += 1
            print(f"      !! 预期 {expected}，实际 {got}")

        # 确定性：同一输入跑两遍，连证据都必须一模一样。
        if [defect.to_dict() for defect in first] != [defect.to_dict() for defect in second]:
            failed += 1
            print("      !! 同一输入跑两遍结果不同：确定性被破坏")

    # 异常兜底：两个检测器同一帧同时抛异常 -> 两条 warning 级 detector_error，
    # 不中断、也互不吞并（去重键带检测器名）。
    register(_BoomDetector("_selftest_boom_a"), group=_SELFTEST_GROUP)
    register(_BoomDetector("_selftest_boom_b"), group=_SELFTEST_GROUP)
    try:
        boom = run_all(
            None,
            None,
            good0,
            None,
            CheckContext(step=0, legal=("UP",)),
            groups=(_SELFTEST_GROUP,),
        )
    finally:
        _REGISTRY.pop(_SELFTEST_GROUP, None)
    all_defects.extend(boom)

    boom_names = [
        defect.evidence["extra"]["detector"]
        for defect in boom
        if defect.type == TYPE_DETECTOR_ERROR and defect.severity == SEVERITY_WARNING
    ]
    boom_ok = len(boom) == 2 and boom_names == ["_selftest_boom_a", "_selftest_boom_b"]
    print(f"[兜底] 两个检测器同时抛异常 -> {len(boom)} 条")
    for defect in boom:
        print(f"      {defect}")
    if not boom_ok:
        failed += 1
        print("      !! 预期两条互不吞并的 warning 级 detector_error")

    all_types = {
        TYPE_DEADLOCK,
        TYPE_STEP_COUNT,
        TYPE_STEP_AFTER_DONE,
        TYPE_STATE_MISSING,
        TYPE_DETECTOR_ERROR,
        TYPE_SOKOBAN_RAW_INVALID,
        TYPE_SOKOBAN_OUT_OF_BOUNDS,
        TYPE_SOKOBAN_BOX_OVERLAP,
        TYPE_SOKOBAN_BOX_COUNT,
        TYPE_SOKOBAN_BOX_IN_WALL,
        TYPE_SOKOBAN_PLAYER_IN_WALL,
        TYPE_SOKOBAN_PLAYER_BOX_OVERLAP,
        TYPE_SOKOBAN_BOX_GOAL_MISMATCH,
        TYPE_SOKOBAN_CORNER_DEADLOCK,
    }
    covered = {defect.type for defect in all_defects}
    missing = sorted(all_types - covered)
    if missing:
        failed += 1
        print(f"!! 自测未覆盖：{missing}")
    print(f"覆盖 {len(covered)}/{len(all_types)} 种 type；共 {len(all_defects)} 条缺陷")

    if failed:
        print(f"自测失败：{failed} 处不符合预期")
        return 1
    print("自测通过：类型、step、严重级、确定性、异常兜底全部符合预期。")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())