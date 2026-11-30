"""agent/replay.py — 记录加载 + 确定性回放 + 缺陷复现报告。

用途
----
第 3 步的「复现」：把一次试玩记录（``seed + actions + states + infos``）重新走
一遍，用同一套检测器再判一次，然后断言「同一缺陷是否在同一 step 再次触发」。

两遍判定
--------
1. **离线遍**（:func:`check_record`）：直接读记录里的 ``states / infos``，
   不碰 adapter。能发现记录本身的问题（状态被篡改、字段缺失、箱子数跳变……）。
2. **回放遍**（:func:`replay`）：``adapter.reset(seed)`` 后按 ``actions`` 逐步
   ``step``，每帧重新取 ``get_legal_actions()`` 后跑同一批检测器。能发现运行期
   才看得见的问题（比如 ``legal=[]`` 的死局）。

两遍的差异是**天然**的：离线拿不到 legal，所以死局只能靠记录里的
``meta.status`` 兜底；回放有 legal，会在 ``legal=[]`` 的帧补报。因此报告分三桶：

``reproduced``
    两遍都报、``(type, step)`` 相同（``detector_error`` 再带检测器名），
    且该帧回放状态与记录一致 —— 复现成功。
``not_reproduced``
    离线有、回放没有。``reason`` 会区分「回放未到达该帧」和「到达但没触发」；
    如果同一 step 触发了但局面已漂移，也算未复现（不硬报）。
``new``
    回放有、离线没有（例如记录把死局标成了 max_steps）。信息性结果，需人工确认。

铁律
----
- 本文件顶层不 import 任何 ``game/`` 模块；具体游戏只在 ``main()`` 里局部装配
  （与 ``agent/core.py`` 的 ``__main__`` 先例一致）。
- 纯确定性：只调 adapter 的 ``reset/get_state/get_legal_actions/step``，只用记录
  里的 ``seed + actions``；不调策略、不调 ``random``、不调 LLM。
- 结束只认 ``done``：回放循环先判 done 再 step，绝不对已结束的局面继续走（风险 4）。
- 状态比较用 ``core.canonical_json``（风险 6），不直接 ``== dict``。
- 报告同时记 ``info.moved / info.pushed``（风险 5）。

CLI
---
``python -m agent.replay``              读 ``runs/demo.json``，写 ``runs/report.json``
``python -m agent.replay --self-test``  跑三条最小自测（happy path / 篡改 / 0 步死局）
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

# 允许 ``python agent/replay.py`` 直接运行（此时 sys.path[0] 是 agent/，不是项目根）。
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from agent import detectors  # noqa: E402
from agent.core import (  # noqa: E402
    STATUS_CRASH,
    STATUS_DEADLOCK,
    STATUS_MAX_STEPS,
    STATUS_SOLVED,
    Agent,
    canonical_json,
    normalize_seed,
    save_record,
)

__all__ = [
    "BUCKET_REPRODUCED",
    "BUCKET_NOT_REPRODUCED",
    "BUCKET_NEW",
    "REPLAY_OK",
    "REPLAY_MISMATCH",
    "REPLAY_INFO_MISMATCH",
    "REPLAY_META_MISMATCH",
    "REPLAY_EXTRA_ACTIONS",
    "REPLAY_CRASH",
    "TYPE_ADAPTER_CRASH",
    "DEFAULT_GROUPS",
    "DEFAULT_RECORD",
    "DEFAULT_REPORT",
    "Finding",
    "ReplayResult",
    "finding_identity",
    "load",
    "check_record",
    "replay",
    "exit_code_for",
    "build_report",
    "format_text",
    "write_report",
    "main",
]


# ---------------------------------------------------------------------------
# 0. 契约断言：core 与 detectors 的字符串契约必须一致
# ---------------------------------------------------------------------------
def _assert_contracts() -> None:
    """``solved / deadlock`` 在 core.py 和 detectors.py 各写了一份（刻意零依赖）。

    这里在 import 时直接断言；一旦一边改了字面量，import 就炸，而不是让
    「假通关」检测静默失效。
    """
    pairs = (
        ("STATUS_SOLVED", STATUS_SOLVED, detectors.STATUS_SOLVED),
        ("STATUS_DEADLOCK", STATUS_DEADLOCK, detectors.STATUS_DEADLOCK),
    )
    for name, core_value, detector_value in pairs:
        if core_value != detector_value:
            raise RuntimeError(
                f"契约不一致：{name} core={core_value!r} detectors={detector_value!r}"
            )


_assert_contracts()


# ---------------------------------------------------------------------------
# 1. 常量
# ---------------------------------------------------------------------------
BUCKET_REPRODUCED = "reproduced"
BUCKET_NOT_REPRODUCED = "not_reproduced"
BUCKET_NEW = "new"
BUCKET_ORDER = (BUCKET_REPRODUCED, BUCKET_NOT_REPRODUCED, BUCKET_NEW)
BUCKET_LABELS = {
    BUCKET_REPRODUCED: "复现",
    BUCKET_NOT_REPRODUCED: "未复现",
    BUCKET_NEW: "新增",
}

# 回放本身的状态（和记录的 meta.status 不是一回事）
REPLAY_OK = "ok"
REPLAY_MISMATCH = "mismatch"              # 状态与记录不一致
REPLAY_INFO_MISMATCH = "info_mismatch"    # info 投影与记录不一致（P1-2）
REPLAY_META_MISMATCH = "meta_mismatch"    # meta 声明与记录/回放不一致（P1-1/P2-3）
REPLAY_EXTRA_ACTIONS = "extra_actions"    # 记录在 done 之后还有动作
REPLAY_CRASH = "crash"                    # reset/step/get_legal_actions 抛异常

# 记录声明的试玩崩溃（P1-3）：两遍比对中的合成缺陷类型。
# 身份 = (type, step, operation, error_type)：同帧、同接口、同动作、同异常类
# 才算同一条崩溃（R-P1-2：operation 区分 reset/get_state/legal/step）。
TYPE_ADAPTER_CRASH = "adapter_crash"

# meta.crash.operation 的合法枚举（与 agent/core.py 的 ADAPTER_METHODS 一致）。
_CRASH_OPERATIONS = ("reset", "get_state", "get_legal_actions", "step")

# meta.status 的合法枚举（与 agent/core.py 的 STATUS_* 一致）。
_KNOWN_RUN_STATUS = (STATUS_SOLVED, STATUS_DEADLOCK, STATUS_MAX_STEPS, STATUS_CRASH)

# 默认只跑通用检测器。本文件不知道记录属于哪个游戏，推箱子必须显式传
# ``detectors.ALL_GROUPS``（main() 里就是这么做的）。
DEFAULT_GROUPS = (detectors.GROUP_GENERIC,)

DEFAULT_RECORD = "runs/demo.json"
DEFAULT_REPORT = "runs/report.json"

_INFO_KEYS = ("action", "moved", "pushed")


# ---------------------------------------------------------------------------
# 2. 数据结构
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Finding:
    """一条「复现结论」。

    Attributes:
        bucket: ``reproduced`` / ``not_reproduced`` / ``new``。
        defect: 代表缺陷。reproduced/new 用回放遍的，not_reproduced 用离线遍的。
        offline: 离线遍的同身份缺陷（没有则 None）。
        replay: 回放遍的同身份缺陷（没有则 None）。
        position_ok: 该 step 的回放状态是否与记录一致；None = 回放没到达该帧。
        reason: 仅 not_reproduced 用，写清为什么没复现。
    """

    bucket: str
    defect: detectors.Defect
    offline: detectors.Defect | None
    replay: detectors.Defect | None
    position_ok: bool | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.bucket not in BUCKET_ORDER:
            raise ValueError(f"Finding.bucket 必须是 {BUCKET_ORDER} 之一，收到 {self.bucket!r}")


@dataclass
class ReplayResult:
    """一次回放 + 两遍比对的完整结果。

    四类事实彼此独立（评审建议 2）：状态帧不一致、info 投影不一致、
    meta 元数据不一致、检测器缺陷与三桶复现结论。前三类任一非空，
    status 都不会是 ok。
    """

    seed: int
    total_steps: int
    applied_steps: int
    status: str
    error: str | None
    mismatches: list[int]
    info_mismatches: list[dict]
    meta_mismatches: list[dict]
    offline_defects: list[detectors.Defect]
    replay_defects: list[detectors.Defect]
    findings: list[Finding]
    meta_status: str | None
    groups: tuple[str, ...]
    notes: list[str]

    @property
    def ok(self) -> bool:
        """回放本身是否顺利（不代表没有缺陷）。"""
        return self.status == REPLAY_OK

    def counts(self) -> dict[str, int]:
        """三个桶各多少条。"""
        counts = {bucket: 0 for bucket in BUCKET_ORDER}
        for finding in self.findings:
            counts[finding.bucket] += 1
        return counts


# ---------------------------------------------------------------------------
# 3. 记录校验 / 加载
# ---------------------------------------------------------------------------
_RECORD_KEYS = ("seed", "actions", "states", "infos", "initial_state")


def _validate_record(record: Any) -> dict:
    """校验记录容器级契约，返回规范化副本（seed 转 int、meta 缺省为 {}）。

    只校验「容器」不校验 state 内容：``states[i]`` 是不是 dict、缺不缺字段，
    必须留给检测器去报（报 state_missing / raw_invalid），不能在这里直接拒掉。
    """
    if not isinstance(record, dict):
        raise TypeError(f"record 必须是 dict，收到 {type(record).__name__}")

    missing = [key for key in _RECORD_KEYS if key not in record]
    if missing:
        raise ValueError(f"记录缺少字段：{missing}")

    seed = normalize_seed(record["seed"])
    actions = record["actions"]
    states = record["states"]
    infos = record["infos"]
    for name, value in (("actions", actions), ("states", states), ("infos", infos)):
        if not isinstance(value, list):
            raise ValueError(f"记录的 {name} 必须是 list，收到 {type(value).__name__}")
    if not (len(actions) == len(states) == len(infos)):
        raise ValueError(
            "记录不合法：actions/states/infos 必须等长，"
            f"实际 {len(actions)}/{len(states)}/{len(infos)}"
        )

    initial_state = record["initial_state"]
    if not isinstance(initial_state, dict):
        raise ValueError(
            f"记录的 initial_state 必须是 dict，收到 {type(initial_state).__name__}"
        )

    meta = record.get("meta", {})
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise ValueError(f"记录的 meta 必须是 dict，收到 {type(meta).__name__}")

    return {
        "seed": seed,
        "actions": actions,
        "states": states,
        "infos": infos,
        "initial_state": initial_state,
        "meta": meta,
    }


def load(path: str | Path) -> dict:
    """读入并校验一个 JSON 记录。

    Returns:
        ``{seed, actions, states, infos, initial_state, meta}``（比第 2 步契约多
        一个 meta，因为死局/假通关检测需要 ``meta.status``）。

    Raises:
        OSError: 文件读不到。
        ValueError: 不是合法 JSON，或容器级契约不满足。
    """
    target = Path(path)
    text = target.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{target} 不是合法 JSON：{exc}") from exc
    return _validate_record(data)


def _meta_status(record: dict) -> str | None:
    """取 ``record["meta"]["status"]``；没有/类型不对就返回 None。"""
    meta = record.get("meta")
    if not isinstance(meta, dict):
        return None
    status = meta.get("status")
    return status if isinstance(status, str) else None


def _valid_crash_info(meta: dict) -> dict | None:
    """P1-3：meta["crash"] 结构合法时原样返回；否则 None。

    结构问题本身由 :func:`_structural_meta_mismatches` 报成 meta_mismatches，
    这里只负责"能不能拿来参与比对"。
    """
    crash = meta.get("crash")
    if not isinstance(crash, dict):
        return None
    frame = crash.get("frame")
    if isinstance(frame, bool) or not isinstance(frame, int) or frame < 0:
        return None
    if not isinstance(crash.get("error_type"), str):
        return None
    if not isinstance(crash.get("error"), str):
        return None
    attempted = crash.get("attempted_action")
    if attempted is not None and not isinstance(attempted, str):
        return None
    operation = crash.get("operation")
    if operation is not None and not isinstance(operation, str):
        return None
    return crash


def _structural_meta_mismatches(rec: dict) -> list[dict]:
    """P1-1/P2-3：校验 meta 声明与记录自身轨迹的一致性（不需要 adapter）。

    覆盖：meta.done / meta.steps / meta.status / meta.max_steps 的存在性、
    类型、枚举与末帧语义；meta.crash 的结构与帧号自洽性。"记录声明 vs 回放
    观测"的比较在 :func:`replay` 里追加（需要回放的 legal）。
    """
    meta = rec["meta"]
    total = len(rec["actions"])
    final_state = rec["states"][-1] if total else rec["initial_state"]
    final_done = final_state.get("done") if isinstance(final_state, dict) else None

    problems: list[dict] = []

    # ---- meta.done -------------------------------------------------------
    if "done" not in meta:
        problems.append({"field": "meta.done", "problem": "missing"})
    elif not isinstance(meta["done"], bool):
        problems.append(
            {"field": "meta.done", "problem": "not_bool", "record": _safe_value(meta["done"])}
        )
    elif isinstance(final_done, bool) and meta["done"] != final_done:
        problems.append(
            {
                "field": "meta.done",
                "problem": "value_mismatch",
                "record": meta["done"],
                "observed": final_done,
            }
        )

    # ---- meta.steps ------------------------------------------------------
    if "steps" not in meta:
        problems.append({"field": "meta.steps", "problem": "missing"})
    else:
        steps = meta["steps"]
        if isinstance(steps, bool) or not isinstance(steps, int):
            problems.append(
                {"field": "meta.steps", "problem": "not_int", "record": _safe_value(steps)}
            )
        elif steps < 0:
            problems.append({"field": "meta.steps", "problem": "negative", "record": steps})
        elif steps != total:
            problems.append(
                {
                    "field": "meta.steps",
                    "problem": "value_mismatch",
                    "record": steps,
                    "observed": total,
                }
            )

    # ---- meta.status -----------------------------------------------------
    status = meta.get("status")
    if status is None:
        problems.append({"field": "meta.status", "problem": "missing"})
    elif not isinstance(status, str) or status not in _KNOWN_RUN_STATUS:
        problems.append(
            {"field": "meta.status", "problem": "unknown_enum", "record": _safe_value(status)}
        )
    elif isinstance(final_done, bool):
        # 枚举值与末帧语义：solved 只能配 done=True；deadlock/max_steps 只能配 done=False
        if status == STATUS_SOLVED and final_done is not True:
            problems.append(
                {
                    "field": "meta.status",
                    "problem": "solved_needs_done",
                    "record": status,
                    "observed": final_done,
                }
            )
        if status in (STATUS_DEADLOCK, STATUS_MAX_STEPS) and final_done is not False:
            problems.append(
                {
                    "field": "meta.status",
                    "problem": "unfinished_but_done",
                    "record": status,
                    "observed": final_done,
                }
            )

    # ---- meta.max_steps --------------------------------------------------
    # Agent 结束语义：max_steps 恰好停在上限；solved 不超上限；
    # deadlock/crash 发生在到达上限之前（上限检查先于死局/动作）。
    if "max_steps" not in meta:
        problems.append({"field": "meta.max_steps", "problem": "missing"})
    else:
        max_steps = meta["max_steps"]
        if isinstance(max_steps, bool) or not isinstance(max_steps, int):
            problems.append(
                {"field": "meta.max_steps", "problem": "not_int", "record": _safe_value(max_steps)}
            )
        elif max_steps < 0:
            problems.append(
                {"field": "meta.max_steps", "problem": "negative", "record": max_steps}
            )
        elif status in _KNOWN_RUN_STATUS:
            if status == STATUS_MAX_STEPS and total != max_steps:
                problems.append(
                    {
                        "field": "meta.max_steps",
                        "problem": "steps_mismatch",
                        "record": max_steps,
                        "observed": total,
                    }
                )
            elif status == STATUS_SOLVED and total > max_steps:
                problems.append(
                    {
                        "field": "meta.max_steps",
                        "problem": "steps_exceed",
                        "record": max_steps,
                        "observed": total,
                    }
                )
            elif status in (STATUS_DEADLOCK, STATUS_CRASH) and total >= max_steps:
                problems.append(
                    {
                        "field": "meta.max_steps",
                        "problem": "steps_exceed",
                        "record": max_steps,
                        "observed": total,
                    }
                )

    # ---- meta.crash（P1-3） ------------------------------------------------
    crash = meta.get("crash")
    if crash is not None and not isinstance(crash, dict):
        problems.append(
            {"field": "meta.crash", "problem": "not_dict", "record": _safe_value(crash)}
        )
    elif isinstance(crash, dict):
        frame = crash.get("frame")
        if isinstance(frame, bool) or not isinstance(frame, int) or frame < 0:
            problems.append(
                {"field": "meta.crash", "problem": "bad_frame", "record": _safe_value(frame)}
            )
        elif status == STATUS_CRASH:
            attempted = crash.get("attempted_action")
            if isinstance(attempted, str):
                # step 崩溃：帧号必须是 len(actions)+1（未遂动作不进 actions）
                if frame != total + 1:
                    problems.append(
                        {
                            "field": "meta.crash",
                            "problem": "frame_mismatch",
                            "record": frame,
                            "observed": total + 1,
                        }
                    )
            elif attempted is None:
                # reset/get_state/legal 崩溃：帧号必须是 0（无动作）或 len(actions)
                if not (frame == 0 and total == 0) and frame != total:
                    problems.append(
                        {
                            "field": "meta.crash",
                            "problem": "frame_mismatch",
                            "record": frame,
                            "observed": total,
                        }
                    )
            else:
                problems.append(
                    {
                        "field": "meta.crash",
                        "problem": "bad_attempted_action",
                        "record": _safe_value(attempted),
                    }
                )
            # operation 必须是合法枚举，且与 frame/attempted/total 自洽（R-P1-2）。
            operation = crash.get("operation")
            if not isinstance(operation, str) or operation not in _CRASH_OPERATIONS:
                problems.append(
                    {
                        "field": "meta.crash",
                        "problem": "bad_operation",
                        "record": _safe_value(operation),
                    }
                )
            elif (
                (operation in ("reset", "get_state")
                 and (attempted is not None or frame != 0 or total != 0))
                or (operation == "get_legal_actions"
                    and (attempted is not None or frame != total))
                or (operation == "step"
                    and (not isinstance(attempted, str) or frame != total + 1))
            ):
                problems.append(
                    {
                        "field": "meta.crash",
                        "problem": "operation_frame_mismatch",
                        "record": operation,
                        "observed": {"frame": frame, "steps": total},
                    }
                )
        if status != STATUS_CRASH:
            problems.append(
                {
                    "field": "meta.status",
                    "problem": "crash_info_without_crash_status",
                    "record": _safe_value(status),
                }
            )

    if status == STATUS_CRASH and _valid_crash_info(meta) is None:
        problems.append({"field": "meta.status", "problem": "crash_needs_info"})

    return problems


def _derive_observed_status(state: Any, legal: Any, total: int, meta: dict) -> str | None:
    """P1-1：由回放末帧的真实 done/legal 推导运行结局，不信任记录声明。

    与 Agent 的结束优先级一致（core.run）：done > max_steps > deadlock。
    推导不出自然结局（例如崩溃记录停在中间帧）返回 None。
    """
    if not isinstance(state, dict):
        return None
    if state.get("done") is True:
        return STATUS_SOLVED
    max_steps = meta.get("max_steps")
    if isinstance(max_steps, int) and not isinstance(max_steps, bool) and total >= max_steps:
        return STATUS_MAX_STEPS
    if legal is not None and len(legal) == 0:
        return STATUS_DEADLOCK
    return None


def _crash_evidence(
    attempted: str | None, error_type: str, error: str, *,
    recorded: bool, operation: str | None = None,
) -> dict:
    """崩溃缺陷的证据快照（保持与帧证据同构，extra 携带崩溃细节）。"""
    extra: dict[str, Any] = {
        "attempted_action": attempted,
        "error_type": error_type,
        "error": error,
    }
    if operation is not None:
        extra["operation"] = operation
    if recorded:
        extra["recorded"] = True
    return {"prev": None, "action": attempted, "next": None, "info": None, "extra": extra}


def _recorded_crash_defect(crash: dict) -> detectors.Defect:
    """离线遍：把记录声明的试玩崩溃变成一条参与两遍比对的合成缺陷（P1-3）。"""
    frame = crash["frame"]
    attempted = crash.get("attempted_action")
    error_type = crash.get("error_type") or "?"
    error = crash.get("error") or "?"
    operation = crash.get("operation")
    if attempted is not None:
        detail = (
            f"记录声明第 {frame} 步执行动作 {attempted!r} 时 Adapter 崩溃："
            f"{error_type}: {error}"
        )
    else:
        op_label = operation or "reset/get_state/legal"
        detail = (
            f"记录声明帧 {frame} 调用 {op_label} 时崩溃："
            f"{error_type}: {error}"
        )
    return detectors.Defect(
        type=TYPE_ADAPTER_CRASH,
        step=frame,
        detail=detail,
        severity=detectors.SEVERITY_CRITICAL,
        evidence=_crash_evidence(
            attempted, error_type, error, recorded=True, operation=operation,
        ),
    )


def _crash_defect(
    frame: int, attempted: str | None, exc: Exception, *,
    operation: str | None = None,
) -> detectors.Defect:
    """回放遍：Adapter 边界异常的合成缺陷（P1-3）。

    身份 = (type, step, operation, error_type)：同帧、同接口、同动作、同异常类
    才算同一条崩溃；崩溃位置不同绝不会被判成同一条复现。
    """
    error_type = type(exc).__name__
    if attempted is not None:
        detail = (
            f"回放第 {frame} 步执行动作 {attempted!r} 时 Adapter 崩溃："
            f"{error_type}: {exc}"
        )
    else:
        op_label = operation or "reset/get_state/legal"
        detail = (
            f"回放在帧 {frame} 调用 {op_label} 时崩溃："
            f"{error_type}: {exc}"
        )
    return detectors.Defect(
        type=TYPE_ADAPTER_CRASH,
        step=frame,
        detail=detail,
        severity=detectors.SEVERITY_CRITICAL,
        evidence=_crash_evidence(
            attempted, error_type, str(exc), recorded=False, operation=operation,
        ),
    )


class _StopReplay(Exception):
    """回放主循环的受控中断：status/error 已设置，外层兜底不得覆盖。"""


def _record_state_at(record: dict, frame: int) -> Any:
    """记录里第 ``frame`` 帧的状态（0=初始帧）。越界返回 None。"""
    if frame == 0:
        return record["initial_state"]
    if 1 <= frame <= len(record["states"]):
        return record["states"][frame - 1]
    return None


# ---------------------------------------------------------------------------
# 4. 第一遍：离线判记录（不需要 adapter）
# ---------------------------------------------------------------------------
def check_record(record: dict, *, groups: Sequence[str] = DEFAULT_GROUPS) -> list[detectors.Defect]:
    """离线遍：直接从记录拼帧跑检测器。

    帧的编号与回放遍完全一致：0=初始帧，k=第 k 个动作之后。
    ``legal=None``（记录里没有合法动作），``status`` 只在记录末帧给，
    这样和回放遍的上下文尽量对齐。
    """
    if isinstance(groups, str):
        raise TypeError("groups 必须是分组名序列（如 (GROUP_GENERIC,)），不能是单个字符串")

    rec = _validate_record(record)
    total = len(rec["actions"])
    meta_status = _meta_status(rec)
    seed = rec["seed"]
    groups = tuple(groups)
    defects: list[detectors.Defect] = []

    crash_info = _valid_crash_info(rec["meta"]) if meta_status == STATUS_CRASH else None
    crash_operation = crash_info.get("operation") if crash_info else None
    placeholder_initial = crash_operation in ("reset", "get_state")

    # 帧 0：初始帧，没有动作。reset/get_state 崩溃时 initial_state={} 只是
    # 占位符，不是真实游戏帧，不得进入离线状态检测（R-P1-4）。
    if not placeholder_initial:
        defects.extend(
            detectors.run_all(
                None,
                None,
                rec["initial_state"],
                None,
                detectors.CheckContext(
                    step=0,
                    legal=None,
                    status=meta_status if total == 0 else None,
                    source=detectors.SOURCE_OFFLINE,
                    seed=seed,
                ),
                groups=groups,
            )
        )

    for index, action in enumerate(rec["actions"]):
        frame = index + 1
        prev_state = rec["initial_state"] if index == 0 else rec["states"][index - 1]
        defects.extend(
            detectors.run_all(
                prev_state,
                action,
                rec["states"][index],
                rec["infos"][index],
                detectors.CheckContext(
                    step=frame,
                    legal=None,
                    status=meta_status if frame == total else None,
                    source=detectors.SOURCE_OFFLINE,
                    seed=seed,
                ),
                groups=groups,
            )
        )

    # P1-3：记录声明的试玩崩溃作为离线缺陷参与两遍比对；回放遍若在同帧、
    # 同动作复现崩溃，则按 (type, step, error_type) 配成 reproduced。
    if meta_status == STATUS_CRASH:
        crash = _valid_crash_info(rec["meta"])
        if crash is not None:
            defects.append(_recorded_crash_defect(crash))

    return defects


# ---------------------------------------------------------------------------
# 5. 第二遍：确定性回放
# ---------------------------------------------------------------------------
_ADAPTER_METHODS = ("reset", "get_state", "get_legal_actions", "step")


def _check_adapter(adapter: Any) -> None:
    for name in _ADAPTER_METHODS:
        if not callable(getattr(adapter, name, None)):
            raise TypeError(f"adapter 缺少接口 {name}()")


def _read_legal(adapter: Any) -> tuple[str, ...]:
    """读当前合法动作，顺便校验 adapter 契约（与 core.py 的规则一致）。"""
    legal = adapter.get_legal_actions()
    if not isinstance(legal, (list, tuple)):
        raise TypeError(f"get_legal_actions() 必须返回 list，收到 {type(legal).__name__}")
    if not all(isinstance(item, str) for item in legal):
        raise TypeError(f"legal actions 必须都是 str，收到 {legal!r}")
    return tuple(legal)


def _is_done(state: Any) -> bool:
    """只有严格 ``done is True`` 才算结束（结束只认 done）。"""
    return isinstance(state, dict) and state.get("done") is True


def _states_equal(left: Any, right: Any) -> bool:
    """用 canonical JSON 比较状态（风险 6：不直接 == list/dict）。"""
    try:
        return canonical_json(left) == canonical_json(right)
    except (TypeError, ValueError):
        return False


def replay(
    adapter: Any,
    record: dict,
    *,
    groups: Sequence[str] = DEFAULT_GROUPS,
) -> ReplayResult:
    """用记录里的 ``seed + actions`` 重放，并跑两遍判定 + 三桶比对。

    不调策略、不调 random、不调 LLM；adapter 必须满足 4 接口契约。

    Args:
        adapter: 具体游戏 Adapter（由调用方注入，本文件不 import 游戏）。
        record: ``load()`` 返回的记录或同结构 dict。
        groups: 检测器分组；默认只有 generic。推箱子请显式传
            ``detectors.ALL_GROUPS``。

    Returns:
        :class:`ReplayResult`（包含两遍缺陷、三桶 findings、mismatch、notes）。
    """
    if isinstance(groups, str):
        raise TypeError("groups 必须是分组名序列（如 (GROUP_GENERIC,)），不能是单个字符串")

    rec = _validate_record(record)
    _check_adapter(adapter)
    groups = tuple(groups)

    seed = rec["seed"]
    total = len(rec["actions"])
    meta = rec["meta"]
    meta_status = _meta_status(rec)
    recorded_crash = _valid_crash_info(meta) if meta_status == STATUS_CRASH else None
    # reset/get_state 早期崩溃的 initial_state={} 只是占位符，不是真实游戏帧，
    # 不得参与初始帧状态比较（R-P1-4：与离线遍跳过占位帧同一原则）。
    placeholder_initial = (
        recorded_crash is not None
        and recorded_crash.get("operation") in ("reset", "get_state")
    )
    offline_defects = check_record(rec, groups=groups)
    meta_mismatches = _structural_meta_mismatches(rec)

    replay_defects: list[detectors.Defect] = []
    states: dict[int, Any] = {}
    mismatches: list[int] = []
    info_mismatches: list[dict] = []
    applied = 0
    reached = -1
    status = REPLAY_OK
    error: str | None = None
    observed_status: str | None = None
    crash_reproduced = False
    crash_probe_failed = False

    def _match_recorded_crash(
        frame: int, attempted: str | None, exc: Exception,
        operation: str | None = None,
    ) -> bool:
        """本次回放崩溃是否与记录声明同帧、同接口、同动作、同异常类。"""
        if recorded_crash is None:
            return False
        if recorded_crash.get("frame") != frame:
            return False
        if recorded_crash.get("attempted_action") != attempted:
            return False
        if recorded_crash.get("operation") != operation:
            return False
        if recorded_crash.get("error_type") != type(exc).__name__:
            return False
        replay_defects.append(_crash_defect(frame, attempted, exc, operation=operation))
        return True

    # ---- reset + 初始帧 -------------------------------------------------
    reset_ok = True
    try:
        adapter.reset(seed)
    except Exception as exc:  # noqa: BLE001 - 报告而不是抛出
        reset_ok = False
        if _match_recorded_crash(0, None, exc, operation="reset"):
            crash_reproduced = True
        else:
            status = REPLAY_CRASH
            error = f"reset 失败：{type(exc).__name__}: {exc}"
    if reset_ok:
        try:
            state = adapter.get_state()
        except Exception as exc:  # noqa: BLE001
            reset_ok = False
            if _match_recorded_crash(0, None, exc, operation="get_state"):
                crash_reproduced = True
            else:
                status = REPLAY_CRASH
                error = f"get_state 失败：{type(exc).__name__}: {exc}"

    if reset_ok:
        states[0] = state
        reached = 0
        try:
            # 帧 0 先判 done（P2-1：done 后不得要求 Adapter 提供 legal）
            legal: tuple[str, ...] | None = None
            if not _is_done(state):
                try:
                    legal = _read_legal(adapter)
                except Exception as exc:  # noqa: BLE001
                    if _match_recorded_crash(0, None, exc, operation="get_legal_actions"):
                        crash_reproduced = True
                    else:
                        status = REPLAY_CRASH
                        error = f"帧 0 get_legal_actions() 抛异常：{type(exc).__name__}: {exc}"
                        raise _StopReplay
            if total == 0:
                observed_status = _derive_observed_status(state, legal, 0, meta)
            replay_defects.extend(
                detectors.run_all(
                    None,
                    None,
                    state,
                    None,
                    detectors.CheckContext(
                        step=0,
                        legal=legal,
                        status=observed_status if total == 0 else None,
                        source=detectors.SOURCE_REPLAY,
                        seed=seed,
                    ),
                    groups=groups,
                )
            )
            if not placeholder_initial and not _states_equal(state, rec["initial_state"]):
                mismatches.append(0)

            # ---- 逐步回放 ------------------------------------------------
            for index, action in enumerate(rec["actions"]):
                frame = index + 1

                # ① 先判 done（风险 4：done 之后绝不 step）
                if _is_done(state):
                    status = REPLAY_EXTRA_ACTIONS
                    error = (
                        f"回放在 step {applied} 已 done=True，"
                        f"记录还有 {total - applied} 个动作未执行"
                    )
                    break

                # ② step；与记录声明同帧同动作的崩溃算复现（P1-3）
                try:
                    next_state, info = adapter.step(action)
                except Exception as exc:  # noqa: BLE001
                    if _match_recorded_crash(frame, action, exc, operation="step"):
                        crash_reproduced = True
                    else:
                        status = REPLAY_CRASH
                        error = f"step {frame} ({action!r}) 抛异常：{type(exc).__name__}: {exc}"
                    break

                applied = reached = frame
                states[frame] = next_state

                # ③ 到同一位置？用 canonical JSON 比
                if not _states_equal(next_state, rec["states"][index]):
                    mismatches.append(frame)

                # ④ info 投影校验；记录侧缺字段 = 记录契约错误（已知风险 4）
                diff, record_missing = _info_diff(rec["infos"][index], info)
                if diff:
                    info_mismatches.append({"step": frame, "diff": diff})
                if record_missing:
                    info_mismatches.append(
                        {"step": frame, "missing_in_record": record_missing}
                    )

                # ⑤ 先判 done（P2-1）：done 后不得再要求 Adapter 提供 legal
                if _is_done(next_state):
                    legal = None
                else:
                    try:
                        legal = _read_legal(adapter)
                    except Exception as exc:  # noqa: BLE001
                        if _match_recorded_crash(frame, None, exc, operation="get_legal_actions"):
                            crash_reproduced = True
                        else:
                            status = REPLAY_CRASH
                            error = (
                                f"step {frame} 后 get_legal_actions() 抛异常："
                                f"{type(exc).__name__}: {exc}"
                            )
                        break

                # ⑥ 末帧以回放观测推导 observed_status（P1-1：不信任记录声明）
                if frame == total:
                    observed_status = _derive_observed_status(
                        next_state, legal, total, meta
                    )

                replay_defects.extend(
                    detectors.run_all(
                        states[frame - 1],  # 回放自己的上一帧，不用记录里的
                        action,
                        next_state,
                        info,
                        detectors.CheckContext(
                            step=frame,
                            legal=legal,
                            status=observed_status if frame == total else None,
                            source=detectors.SOURCE_REPLAY,
                            seed=seed,
                        ),
                        groups=groups,
                    )
                )
                state = next_state
        except _StopReplay:
            pass
        except Exception as exc:  # noqa: BLE001 - 兜底：任何未预料异常都不炸调用方
            if status == REPLAY_OK:
                status = REPLAY_CRASH
                error = f"回放意外异常：{type(exc).__name__}: {exc}"

    # P1-3：记录声明 step 崩溃、回放顺利走完且前缀未漂移 -> 主动重试未遂动作，
    # 验证崩溃能否在同帧、同动作复现；不同崩溃位置由缺陷身份天然区分。
    if (
        recorded_crash is not None
        and not crash_reproduced
        and status == REPLAY_OK
        and reached == total
        and not mismatches
        and isinstance(recorded_crash.get("attempted_action"), str)
        and recorded_crash.get("frame") == total + 1
    ):
        attempted = recorded_crash["attempted_action"]
        try:
            adapter.step(attempted)
        except Exception as exc:  # noqa: BLE001 - 崩溃如期复现
            if (
                type(exc).__name__ == recorded_crash.get("error_type")
                and recorded_crash.get("operation") == "step"
            ):
                crash_reproduced = True
            replay_defects.append(
                _crash_defect(total + 1, attempted, exc, operation="step")
            )
        else:
            crash_probe_failed = True

    # 状态归并：任何一类不一致都不得以 ok 收场（P1-1/P1-2/P2-3）
    if status == REPLAY_OK:
        if mismatches:
            status = REPLAY_MISMATCH
        elif info_mismatches:
            status = REPLAY_INFO_MISMATCH
        elif meta_mismatches:
            status = REPLAY_META_MISMATCH

    # P1-1：记录声明的结局与回放观测不一致 -> 元数据不一致，结果非 OK
    if (
        observed_status is not None
        and meta_status is not None
        and observed_status != meta_status
    ):
        meta_mismatches.append(
            {
                "field": "meta.status",
                "problem": "observed_mismatch",
                "record": meta_status,
                "observed": observed_status,
            }
        )
        if status == REPLAY_OK:
            status = REPLAY_META_MISMATCH

    findings = _compare(offline_defects, replay_defects, rec, states, reached)
    notes = _make_notes(
        status,
        error,
        mismatches,
        info_mismatches,
        meta_mismatches,
        findings,
        crash_reproduced=crash_reproduced,
        crash_probe_failed=crash_probe_failed,
        declared_crash=recorded_crash is not None,
    )

    return ReplayResult(
        seed=seed,
        total_steps=total,
        applied_steps=applied,
        status=status,
        error=error,
        mismatches=mismatches,
        info_mismatches=info_mismatches,
        meta_mismatches=meta_mismatches,
        offline_defects=offline_defects,
        replay_defects=replay_defects,
        findings=findings,
        meta_status=meta_status,
        groups=groups,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# 6. 三桶比对
# ---------------------------------------------------------------------------
def finding_identity(defect: detectors.Defect) -> tuple:
    """复现判定身份：普通缺陷 ``(type, step)``；detector_error 带检测器名，
    adapter_crash 带异常类型（P1-3：不同崩溃位置/异常类不得判成同一条）。

    与 detectors.run_all 的去重键保持一致：同一帧两个检测器同时坏掉时，
    两个 detector_error 身份不同，不会被误判成同一条。

    第 5 步起作为公开契约供 ``hosts.replay_finding`` 复用（CODE_REVIEW 拍板：
    缺陷身份是回放核心契约，禁止在装配层复制规则）。
    """
    if defect.type == detectors.TYPE_DETECTOR_ERROR:
        evidence = defect.evidence if isinstance(defect.evidence, dict) else {}
        extra = evidence.get("extra") if isinstance(evidence.get("extra"), dict) else {}
        return (defect.type, defect.step, extra.get("detector"))
    if defect.type == TYPE_ADAPTER_CRASH:
        evidence = defect.evidence if isinstance(defect.evidence, dict) else {}
        extra = evidence.get("extra") if isinstance(evidence.get("extra"), dict) else {}
        return (defect.type, defect.step, extra.get("operation"), extra.get("error_type"))
    return (defect.type, defect.step)


def _position_ok(step: int, record: dict, states: dict[int, Any]) -> bool | None:
    """该 step 的回放状态是否与记录一致；回放没到达该帧返回 None。"""
    if step not in states:
        return None
    recorded = _record_state_at(record, step)
    if recorded is None:
        return None
    return _states_equal(states[step], recorded)


def _compare(
    offline_defects: list[detectors.Defect],
    replay_defects: list[detectors.Defect],
    record: dict,
    states: dict[int, Any],
    reached: int,
) -> list[Finding]:
    """把两遍缺陷按身份对齐，分三桶。"""
    offline_by_id: dict[tuple, detectors.Defect] = {}
    for defect in offline_defects:
        offline_by_id.setdefault(finding_identity(defect), defect)
    replay_by_id: dict[tuple, detectors.Defect] = {}
    for defect in replay_defects:
        replay_by_id.setdefault(finding_identity(defect), defect)

    findings: list[Finding] = []

    # 离线有：能对上就判复现，对不上判未复现
    for identity, offline in offline_by_id.items():
        matching = replay_by_id.get(identity)
        if matching is None:
            if offline.step > reached:
                reason = "回放未到达该帧（提前结束）"
            else:
                reason = "回放到达该帧但检测器未触发"
            findings.append(
                Finding(
                    bucket=BUCKET_NOT_REPRODUCED,
                    defect=offline,
                    offline=offline,
                    replay=None,
                    position_ok=None,
                    reason=reason,
                )
            )
            continue

        position_ok = _position_ok(matching.step, record, states)
        if position_ok is False:
            # 严格复现：同 step 触发了同类缺陷，但局面已经漂移，不算复现。
            findings.append(
                Finding(
                    bucket=BUCKET_NOT_REPRODUCED,
                    defect=matching,
                    offline=offline,
                    replay=matching,
                    position_ok=False,
                    reason="同一 step 触发了同类缺陷，但回放状态与记录不一致（不是同一局面）",
                )
            )
        else:
            findings.append(
                Finding(
                    bucket=BUCKET_REPRODUCED,
                    defect=matching,
                    offline=offline,
                    replay=matching,
                    position_ok=position_ok,
                )
            )

    # 回放有、离线没有：新增
    for identity, matching in replay_by_id.items():
        if identity in offline_by_id:
            continue
        findings.append(
            Finding(
                bucket=BUCKET_NEW,
                defect=matching,
                offline=None,
                replay=matching,
                position_ok=_position_ok(matching.step, record, states),
            )
        )

    # 报告顺序：先按 step，再按桶，再按类型（恒定，可复现）
    findings.sort(
        key=lambda item: (
            item.defect.step,
            BUCKET_ORDER.index(item.bucket),
            item.defect.type,
        )
    )
    return findings


def _info_diff(record_info: Any, replay_info: Any) -> tuple[dict | None, list[str]]:
    """比较 info 投影 action/moved/pushed，返回 ``(diff, record_missing)``。

    - ``diff``：两边都有的键上值不一致（原语义，P1-2 的证据）；
    - ``record_missing``：记录侧缺少的投影键——Agent 落记录时必写这三个键，
      缺失即记录契约错误（已知风险 4），不能静默跳过；
    - 回放侧缺键不算不一致：通用 Adapter 契约只要求 info 是 dict，
      moved/pushed 可缺省（Agent 投影时缺省 False），action 由调用方提供。
    """
    record_missing: list[str] = []
    if not isinstance(record_info, dict):
        record_missing.append("*")  # 记录侧整个 info 不是 dict
        return None, record_missing
    if not isinstance(replay_info, dict):
        # 回放侧 info 不是 dict：无法逐键比较，按整体不一致处理
        diff = {
            key: {"record": _safe_value(record_info[key]), "replay": _safe_value(replay_info)}
            for key in _INFO_KEYS
            if key in record_info
        }
        return (diff or None), record_missing
    diff: dict = {}
    for key in _INFO_KEYS:
        if key not in record_info:
            record_missing.append(key)
            continue
        if key in replay_info and record_info[key] != replay_info[key]:
            diff[key] = {
                "record": _safe_value(record_info[key]),
                "replay": _safe_value(replay_info[key]),
            }
    return (diff or None), record_missing


def _safe_value(value: Any) -> Any:
    """保证报告里的值一定能 json.dump（包括 adapter 塞进来的怪对象）。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return repr(value)


def _preview(values: Sequence[int], limit: int = 10) -> str:
    """把帧号列表截成一段短文本，避免备注过长。"""
    items = [str(value) for value in list(values)[:limit]]
    if len(values) > limit:
        items.append(f"...(共{len(values)}项)")
    return ", ".join(items)


def _make_notes(
    status: str,
    error: str | None,
    mismatches: list[int],
    info_mismatches: list[dict],
    meta_mismatches: list[dict],
    findings: list[Finding],
    *,
    crash_reproduced: bool = False,
    crash_probe_failed: bool = False,
    declared_crash: bool = False,
) -> list[str]:
    """生成报告顶部的「备注」：把不对称/异常都写清楚，不藏在结论里。"""
    notes: list[str] = []
    if status == REPLAY_EXTRA_ACTIONS:
        notes.append(error or "回放在记录结束前遇到 done=True，多余动作未执行")
    elif status == REPLAY_CRASH:
        notes.append(f"回放崩溃：{error}")
    if mismatches:
        notes.append(f"{len(mismatches)} 帧状态与记录不一致（帧号：{_preview(mismatches)}）")
    if info_mismatches:
        frames = sorted({item["step"] for item in info_mismatches})
        notes.append(
            f"{len(info_mismatches)} 项 info 投影不一致（action/moved/pushed，"
            f"帧号：{_preview(frames)}）"
        )
    if meta_mismatches:
        brief = "；".join(
            f"{item.get('field')}:{item.get('problem')}"
            for item in meta_mismatches[:5]
        )
        more = f"（共 {len(meta_mismatches)} 项）" if len(meta_mismatches) > 5 else ""
        notes.append(f"meta 元数据不一致 {len(meta_mismatches)} 项：{brief}{more}")
    if crash_reproduced:
        notes.append("回放在同帧、同动作复现了记录声明的 Adapter 崩溃（P1-3）。")
    if declared_crash and not crash_reproduced and status == REPLAY_OK:
        notes.append("记录声明了试玩崩溃，但回放未在同帧同动作复现，请人工确认。")
    if crash_probe_failed:
        notes.append("记录声明的崩溃动作在回放中正常执行，未复现崩溃。")
    unreached = sum(
        1
        for finding in findings
        if finding.bucket == BUCKET_NOT_REPRODUCED
        and finding.reason is not None
        and finding.reason.startswith("回放未到达")
    )
    if unreached:
        notes.append(f"{unreached} 条离线缺陷位于回放未到达的帧")
    return notes


# ---------------------------------------------------------------------------
# 7. 报告
# ---------------------------------------------------------------------------
def _brief_state(state: Any) -> Any:
    """状态摘要（文本报告和非 critical 证据用）：通用字段 + raw 的键列表。"""
    if state is None:
        return None
    if not isinstance(state, dict):
        return {"value": _safe_value(state)}
    brief = {
        "step_count": _safe_value(state.get("step_count")),
        "done": _safe_value(state.get("done")),
    }
    raw = state.get("raw")
    if isinstance(raw, dict):
        brief["raw_keys"] = sorted(str(key) for key in raw.keys())
    else:
        brief["raw_type"] = type(raw).__name__
    return brief


def _report_evidence(defect: detectors.Defect) -> dict:
    """报告用证据：critical 保留完整 prev/next，其余换成摘要，info/extra 全留。"""
    evidence = defect.to_dict()["evidence"]
    if defect.severity != detectors.SEVERITY_CRITICAL:
        evidence["prev"] = _brief_state(evidence.get("prev"))
        evidence["next"] = _brief_state(evidence.get("next"))
    return evidence


def _defect_summary(defect: detectors.Defect | None) -> dict | None:
    """离线/回放两侧的缺陷摘要（不重复 evidence）。"""
    if defect is None:
        return None
    return {
        "type": defect.type,
        "step": defect.step,
        "detail": defect.detail,
        "severity": defect.severity,
    }


def _finding_to_dict(finding: Finding) -> dict:
    defect = finding.defect
    evidence = defect.evidence if isinstance(defect.evidence, dict) else {}
    info = evidence.get("info") if isinstance(evidence.get("info"), dict) else {}
    return {
        "bucket": finding.bucket,
        "type": defect.type,
        "step": defect.step,
        "severity": defect.severity,
        "detail": defect.detail,
        "moved": _safe_value(info.get("moved")),
        "pushed": _safe_value(info.get("pushed")),
        "position_ok": finding.position_ok,
        "reason": finding.reason,
        "offline": _defect_summary(finding.offline),
        "replay": _defect_summary(finding.replay),
        "evidence": _report_evidence(defect),
    }


def build_report(result: ReplayResult, record: dict, *, record_path: str | None = None) -> dict:
    """生成结构化报告（可直接 ``json.dump``）。"""
    counts = result.counts()
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    return {
        "record": {
            "path": None if record_path is None else str(record_path),
            "seed": result.seed,
            "steps": result.total_steps,
            # 带上 seed+actions+initial_state，报告脱离原记录文件也能重建这次回放
            # （CONTEXT 铁律：同种子 + 同动作重放）。
            "actions": list(record["actions"]),
            "initial_state": record["initial_state"],
            "meta": meta,
        },
        "groups": list(result.groups),
        "replay": {
            "status": result.status,
            "applied_steps": result.applied_steps,
            "total_steps": result.total_steps,
            "mismatches": list(result.mismatches),
            "info_mismatches": list(result.info_mismatches),
            "meta_mismatches": list(result.meta_mismatches),
            "error": result.error,
        },
        "summary": {
            "offline_defects": len(result.offline_defects),
            "replay_defects": len(result.replay_defects),
            "reproduced": counts[BUCKET_REPRODUCED],
            "not_reproduced": counts[BUCKET_NOT_REPRODUCED],
            "new": counts[BUCKET_NEW],
        },
        "findings": [_finding_to_dict(finding) for finding in result.findings],
        "notes": list(result.notes),
    }


def _finding_text(finding: Finding, index: int) -> list[str]:
    """单条 finding 的多行文本。"""
    defect = finding.defect
    evidence = defect.evidence if isinstance(defect.evidence, dict) else {}
    info = evidence.get("info") if isinstance(evidence.get("info"), dict) else {}
    position = {True: "一致", False: "不一致", None: "未知"}[finding.position_ok]

    lines = [
        f"  {index}. [{defect.severity}] {defect.type} @step {defect.step}"
        f"  (moved={info.get('moved')}, pushed={info.get('pushed')}, 位置={position})",
        f"     detail: {defect.detail}",
    ]
    if finding.bucket == BUCKET_NOT_REPRODUCED and finding.reason:
        lines.append(f"     reason: {finding.reason}")
    if (
        finding.offline is not None
        and finding.replay is not None
        and finding.offline.detail != finding.replay.detail
    ):
        # 离线没有 legal、回放有 legal，措辞可能不同；两行都给人看。
        lines.append(f"     离线 detail: {finding.offline.detail}")
        lines.append(f"     回放 detail: {finding.replay.detail}")

    lines.append(
        "     prev: "
        + json.dumps(_brief_state(evidence.get("prev")), ensure_ascii=False, sort_keys=True)
    )
    lines.append(
        "     next: "
        + json.dumps(_brief_state(evidence.get("next")), ensure_ascii=False, sort_keys=True)
    )
    lines.append(
        "     info: "
        + json.dumps(info, ensure_ascii=False, sort_keys=True, default=repr)
    )
    return lines


def _conclusion(result: ReplayResult, counts: dict[str, int]) -> str:
    parts: list[str] = []
    # 校验失败必须先说：0 findings 不等于记录可信（info/meta 篡改可无缺陷）。
    if result.status != REPLAY_OK:
        parts.append(
            f"回放状态为 {result.status}（{result.error or '见备注'}），"
            "记录未通过一致性校验，不能视为可信记录。"
        )
    if not result.findings:
        parts.append(
            "未发现缺陷，无可复现项。" if result.status == REPLAY_OK else "无缺陷复现结论。"
        )
        return "".join(parts)
    if counts[BUCKET_NOT_REPRODUCED]:
        parts.append(
            f"有 {counts[BUCKET_NOT_REPRODUCED]} 条缺陷未能在回放中复现，"
            "已按「未复现」记录，未上报为复现成功。"
        )
    elif counts[BUCKET_REPRODUCED]:
        parts.append(
            f"{counts[BUCKET_REPRODUCED]} 条离线缺陷全部在回放中同 step、同位置复现。"
        )
    if counts[BUCKET_NEW]:
        parts.append(
            f"另有 {counts[BUCKET_NEW]} 条缺陷仅在回放中出现（新增），需人工确认。"
        )
    return "".join(parts) if parts else "报告已生成，但没有可判定的缺陷。"


def format_text(result: ReplayResult, record: dict, *, record_path: str | None = None) -> str:
    """可读报告（stdout 用）。只印摘要，全量证据在 report.json。"""
    counts = result.counts()
    meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
    meta_done = meta.get("done")
    label = record_path if record_path is not None else "<内存记录>"

    lines = [
        "=== 回放复现报告 ===",
        f"记录: {label}  seed={result.seed}  动作={result.total_steps}"
        f"  meta.status={result.meta_status if result.meta_status is not None else '-'}"
        + (f"  meta.done={meta_done}" if isinstance(meta_done, bool) else ""),
        f"回放: {result.status}  已重放 {result.applied_steps}/{result.total_steps} 步"
        f"  状态不一致 {len(result.mismatches)} 帧"
        f"  info 不一致 {len(result.info_mismatches)} 项"
        f"  meta 不一致 {len(result.meta_mismatches)} 项",
        f"离线判定 {len(result.offline_defects)} 条 | 回放判定 {len(result.replay_defects)} 条",
        f"结果: 复现 {counts[BUCKET_REPRODUCED]} | 未复现 {counts[BUCKET_NOT_REPRODUCED]}"
        f" | 新增 {counts[BUCKET_NEW]}",
    ]
    if result.error:
        lines.append(f"回放错误: {result.error}")

    for bucket in BUCKET_ORDER:
        lines.append("")
        lines.append(f"[{BUCKET_LABELS[bucket]}]（{counts[bucket]} 条）")
        items = [finding for finding in result.findings if finding.bucket == bucket]
        if not items:
            lines.append("  （无）")
            continue
        for index, finding in enumerate(items, 1):
            lines.extend(_finding_text(finding, index))

    lines.append("")
    lines.append("备注:")
    if result.notes:
        lines.extend(f"  - {note}" for note in result.notes)
    else:
        lines.append("  （无）")
    lines.append("结论: " + _conclusion(result, counts))
    return "\n".join(lines)


def write_report(report: dict, path: str | Path) -> Path:
    """原子写报告 JSON（复用 core.save_record 的 tmp + replace）。"""
    return save_record(report, Path(path))


# ---------------------------------------------------------------------------
# 8. 内置自测（最小版：三条用例）
# ---------------------------------------------------------------------------
class _DeadEndAdapter:
    """自测用：一开局 ``done=False`` 且 ``legal=[]`` 的假 adapter。

    不依赖任何具体游戏，专门验证「离线没有 legal、回放有 legal」导致的不对称。
    """

    def __init__(self) -> None:
        self._seed = 0

    def reset(self, seed: int = 0) -> dict:
        self._seed = seed
        return self.get_state()

    def get_state(self) -> dict:
        return {"step_count": 0, "done": False, "raw": {"seed": self._seed}}

    def get_legal_actions(self) -> list[str]:
        return []

    def step(self, action: str) -> tuple[dict, dict]:
        raise AssertionError("0 步死局不该有动作")


def _selftest(adapter_factory: Any) -> int:
    """三条最小用例：

    1. happy path：demo 记录 0 缺陷、0 mismatch；
    2. 篡改 ``states[5]`` 的 step_count：离线报 step_count、回放正常 -> not_reproduced；
    3. 0 步死局：离线 status=max_steps 看不到、回放 legal=[] 看到 -> new。
    """
    demo_path = _PROJECT_ROOT / DEFAULT_RECORD
    try:
        demo = load(demo_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"自测失败：读不到 demo 记录 {demo_path}：{type(exc).__name__}: {exc}")
        return 2
    if len(demo["actions"]) < 6:
        print("自测失败：demo 动作数不足 6，无法篡改 states[5]")
        return 2

    print("=== agent/replay.py 自测 ===")
    failed = 0

    # 用例 1：happy path
    try:
        case1 = replay(adapter_factory(), demo, groups=detectors.ALL_GROUPS)
        ok1 = (
            case1.status == REPLAY_OK
            and not case1.findings
            and not case1.mismatches
            and not case1.info_mismatches
        )
        print(
            f"[1] happy path: status={case1.status} 缺陷={len(case1.findings)}"
            f" mismatch={len(case1.mismatches)} -> {'OK' if ok1 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok1 = False
        print(f"[1] happy path: FAIL（{type(exc).__name__}: {exc}）")
    if not ok1:
        failed += 1

    # 用例 2：篡改 states[5]（帧 6）的 step_count
    try:
        tampered = copy.deepcopy(demo)
        tampered["states"][5]["step_count"] = 999
        case2 = replay(adapter_factory(), tampered, groups=detectors.ALL_GROUPS)
        buckets = [finding.bucket for finding in case2.findings]
        ok2 = (
            buckets.count(BUCKET_NOT_REPRODUCED) >= 1
            and BUCKET_REPRODUCED not in buckets
            and 6 in case2.mismatches
        )
        print(
            f"[2] 篡改 states[5]: 缺陷={len(case2.findings)} 桶={buckets}"
            f" mismatch帧={case2.mismatches} -> {'OK' if ok2 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok2 = False
        print(f"[2] 篡改 states[5]: FAIL（{type(exc).__name__}: {exc}）")
    if not ok2:
        failed += 1

    # 用例 3：0 步死局（假 adapter，不碰具体游戏）。
    # meta 必须自洽：max_steps=0 时 Agent 在读 legal 前就到达上限，
    # 记录声明 max_steps 与回放观测一致（已知风险 5 的语义）。
    try:
        dead_end_record = {
            "seed": 7,
            "actions": [],
            "states": [],
            "infos": [],
            "initial_state": {"step_count": 0, "done": False, "raw": {"seed": 7}},
            "meta": {"status": "max_steps", "done": False, "steps": 0, "max_steps": 0},
        }
        case3 = replay(_DeadEndAdapter(), dead_end_record)
        buckets = [finding.bucket for finding in case3.findings]
        ok3 = (
            case3.status == REPLAY_OK
            and buckets == [BUCKET_NEW]
            and case3.findings[0].defect.type == detectors.TYPE_DEADLOCK
            and case3.findings[0].position_ok is True
        )
        print(
            f"[3] 0 步死局: 缺陷={len(case3.findings)} 桶={buckets}"
            f" type={[finding.defect.type for finding in case3.findings]}"
            f" -> {'OK' if ok3 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok3 = False
        print(f"[3] 0 步死局: FAIL（{type(exc).__name__}: {exc}）")
    if not ok3:
        failed += 1

    # 用例 4：篡改 meta.done/meta.steps（P2-3）——必须 meta 不一致且退出码 1
    try:
        tampered_meta = copy.deepcopy(demo)
        tampered_meta["meta"]["done"] = not tampered_meta["states"][-1]["done"]
        tampered_meta["meta"]["steps"] = len(tampered_meta["actions"]) + 1
        case4 = replay(adapter_factory(), tampered_meta, groups=detectors.ALL_GROUPS)
        ok4 = (
            case4.status == REPLAY_META_MISMATCH
            and len(case4.meta_mismatches) >= 2
            and exit_code_for(case4) == 1
        )
        print(
            f"[4] 篡改 meta.done/steps: status={case4.status} "
            f"meta_mismatches={len(case4.meta_mismatches)} -> {'OK' if ok4 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok4 = False
        print(f"[4] 篡改 meta.done/steps: FAIL（{type(exc).__name__}: {exc}）")
    if not ok4:
        failed += 1

    # 用例 5：篡改 infos[0].moved（P1-2）——必须 info 不一致且退出码 1
    try:
        tampered_info = copy.deepcopy(demo)
        tampered_info["infos"][0]["moved"] = not tampered_info["infos"][0]["moved"]
        case5 = replay(adapter_factory(), tampered_info, groups=detectors.ALL_GROUPS)
        ok5 = (
            case5.status == REPLAY_INFO_MISMATCH
            and len(case5.info_mismatches) == 1
            and exit_code_for(case5) == 1
        )
        print(
            f"[5] 篡改 infos[0].moved: status={case5.status} "
            f"info_mismatches={len(case5.info_mismatches)} -> {'OK' if ok5 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok5 = False
        print(f"[5] 篡改 infos[0].moved: FAIL（{type(exc).__name__}: {exc}）")
    if not ok5:
        failed += 1

    # 用例 6：伪造 meta.status='deadlock'（P1-1）——回放遍不再被记录状态牵着走
    try:
        fake_status = copy.deepcopy(demo)
        fake_status["meta"]["status"] = "deadlock"
        case6 = replay(adapter_factory(), fake_status, groups=detectors.ALL_GROUPS)
        reproduced_deadlock = [
            finding
            for finding in case6.findings
            if finding.bucket == BUCKET_REPRODUCED
            and finding.defect.type == detectors.TYPE_DEADLOCK
        ]
        ok6 = (
            case6.status == REPLAY_META_MISMATCH
            and not reproduced_deadlock
            and exit_code_for(case6) == 1
        )
        print(
            f"[6] 伪造 meta.status=deadlock: status={case6.status} "
            f"复现死局={len(reproduced_deadlock)} -> {'OK' if ok6 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok6 = False
        print(f"[6] 伪造 meta.status=deadlock: FAIL（{type(exc).__name__}: {exc}）")
    if not ok6:
        failed += 1

    # 用例 7：试玩崩溃采集 + 同帧同动作复现（P1-3）
    class _BoomAt3:
        """第 3 次 step 抛异常的假 adapter；其余接口正常。"""

        def __init__(self) -> None:
            self._steps = 0

        def reset(self, seed: int = 0) -> dict:
            self._steps = 0
            return self.get_state()

        def get_state(self) -> dict:
            return {"step_count": self._steps, "done": False, "raw": {"n": self._steps}}

        def get_legal_actions(self) -> list[str]:
            return ["GO"]

        def step(self, action: str) -> tuple[dict, dict]:
            self._steps += 1
            if self._steps >= 3:
                raise RuntimeError("host crashed")
            return self.get_state(), {"action": action, "moved": True, "pushed": False}

    try:
        crash_run = Agent(_BoomAt3(), max_steps=10).run(7)
        crash_record = crash_run.to_record()
        case7 = replay(_BoomAt3(), crash_record, groups=detectors.ALL_GROUPS)
        reproduced_crash = [
            finding
            for finding in case7.findings
            if finding.bucket == BUCKET_REPRODUCED
            and finding.defect.type == TYPE_ADAPTER_CRASH
        ]
        ok7 = (
            crash_run.status == STATUS_CRASH
            and crash_run.crash is not None
            and crash_run.crash["frame"] == 3
            and crash_run.crash["attempted_action"] == "GO"
            and len(crash_run.actions) == 2
            and case7.status == REPLAY_OK
            and len(reproduced_crash) == 1
            and exit_code_for(case7) == 0
        )
        print(
            f"[7] 试玩崩溃采集与复现: run={crash_run.status} crash.frame="
            f"{crash_run.crash['frame'] if crash_run.crash else '-'} "
            f"replay={case7.status} 复现崩溃={len(reproduced_crash)} "
            f"-> {'OK' if ok7 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok7 = False
        print(f"[7] 试玩崩溃采集与复现: FAIL（{type(exc).__name__}: {exc}）")
    if not ok7:
        failed += 1

    # 用例 8：篡改 meta.max_steps（P2-3 补漏）——声明上限与轨迹矛盾必须非 OK
    try:
        tampered_limit = copy.deepcopy(demo)
        tampered_limit["meta"]["max_steps"] = len(tampered_limit["actions"]) + 100
        case8 = replay(adapter_factory(), tampered_limit, groups=detectors.ALL_GROUPS)
        ok8 = (
            case8.status == REPLAY_META_MISMATCH
            and any(m["field"] == "meta.max_steps" for m in case8.meta_mismatches)
            and exit_code_for(case8) == 1
        )
        print(
            f"[8] 篡改 meta.max_steps: status={case8.status} "
            f"meta_mismatches={len(case8.meta_mismatches)} -> {'OK' if ok8 else 'FAIL'}"
        )
    except Exception as exc:  # noqa: BLE001
        ok8 = False
        print(f"[8] 篡改 meta.max_steps: FAIL（{type(exc).__name__}: {exc}）")
    if not ok8:
        failed += 1

    if failed:
        print(f"自测失败：{failed} 条用例不符合预期")
        return 1
    print("自测通过：八条用例全部符合预期。")
    return 0


# ---------------------------------------------------------------------------
# 9. CLI 入口
# ---------------------------------------------------------------------------
def exit_code_for(result: ReplayResult, *, strict: bool = False) -> int:
    """统一退出码判定（agent.replay 与 hosts 共用，避免两个入口漂移，P1-2）。

    - 0：回放顺利——状态/info/meta 一致，缺陷全部复现或不存在；
    - 1：状态/info/meta 不一致、extra_actions、crash，或有未复现缺陷；
      ``strict=True`` 时 ``new > 0`` 也返回 1（CI 严格模式，已知风险 3）；
    - 2：记录/adapter/写报告失败（由调用方返回）。
    """
    if result.status != REPLAY_OK:
        return 1
    if result.counts()[BUCKET_NOT_REPRODUCED]:
        return 1
    if strict and result.counts()[BUCKET_NEW]:
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """``__main__``：读记录 -> 回放 -> 写 report.json -> 打印可读报告。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        prog="python -m agent.replay",
        description="用记录里的 seed+actions 确定性回放，并输出缺陷复现报告。",
    )
    parser.add_argument(
        "record",
        nargs="?",
        default=str(_PROJECT_ROOT / DEFAULT_RECORD),
        help=f"记录路径（默认 {DEFAULT_RECORD}）",
    )
    parser.add_argument(
        "--report",
        default=str(_PROJECT_ROOT / DEFAULT_REPORT),
        help=f"报告输出路径（默认 {DEFAULT_REPORT}）",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="跑最小自测（含 meta/info/崩溃复现用例）",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="CI 严格模式：存在 new 缺陷也返回退出码 1（已知风险 3）",
    )
    args = parser.parse_args(argv)

    # 入口装配：仅此处接触具体游戏（与 agent/core.py 的 __main__ 同一先例）。
    try:
        from game.sokoban import SokobanAdapter
    except Exception as exc:  # noqa: BLE001
        print(f"装配 SokobanAdapter 失败：{type(exc).__name__}: {exc}")
        return 2

    if args.self_test:
        return _selftest(SokobanAdapter)

    try:
        record = load(args.record)
    except (OSError, ValueError, TypeError) as exc:
        print(f"读取记录失败：{type(exc).__name__}: {exc}")
        return 2

    result = replay(SokobanAdapter(), record, groups=detectors.ALL_GROUPS)
    report = build_report(result, record, record_path=args.record)
    try:
        report_path = write_report(report, args.report)
    except (OSError, ValueError, TypeError) as exc:
        print(f"写报告失败：{type(exc).__name__}: {exc}")
        return 2

    print(format_text(result, record, record_path=args.record))
    print(f"\n报告已写入: {report_path}")
    return exit_code_for(result, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())