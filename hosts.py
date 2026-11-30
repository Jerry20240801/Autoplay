"""hosts.py — 宿主注册表 + 统一运行/回放入口。

用途
----
第 4 步的「换 Adapter 零改动」证明：

- ``Agent`` 与 ``replay()`` 本体不认识具体游戏；
- 宿主差异只收敛到本文件的 ``HOSTS`` 表：Adapter 工厂 + 检测器分组 +
  默认记录/报告路径；
- ``main()`` 里没有 ``if host == "sokoban"`` 这类分支。

为什么放在项目根目录
--------------------
架构铁律禁止 ``agent/`` 下 import ``game/`` 的具体游戏；本文件是装配层，
可以接触 game/，但只通过延迟导入的工厂函数接触它们，避免 import 期耦合。

CLI
---
``python -m hosts --list``
``python -m hosts --host guess --seed 42``
``python -m hosts --host guess --record runs/guess_demo.json``
``python -m hosts --host sokoban --seed 42``
``python -m hosts --self-test``

内存服务（第 5 步，CLI 与 app.py 共用）
--------------------------------------
``run_and_replay`` 跑一局并回放校验，``replay_finding`` 只按记录动作重放并
聚焦某条缺陷，``render_state_text`` 是注入式渲染器的安全入口。三者都不
argparse / 不 print / 不写文件 / 不决定退出码；宿主差异仍只在 ``HOSTS`` 表。

注意
----
``agent/replay.py`` 的 ``main()`` 仍然只跑推箱子（第 4 步约束：不碰该文件）；
本文件是新的、按宿主选择 groups 的入口，第 6 步再统一。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from agent import detectors
from agent.core import STATUS_CRASH, Agent, save_record
from agent.replay import (
    REPLAY_OK,
    Finding,
    ReplayResult,
    build_report,
    check_record,
    exit_code_for,
    finding_identity,
    format_text,
    load,
    replay,
    write_report,
)

__all__ = [
    "HostSpec",
    "HOSTS",
    "FindingReplay",
    "render_state_text",
    "run_and_replay",
    "replay_finding",
    "main",
]

_ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class HostSpec:
    """一个宿主的装配信息；宿主差异只允许出现在这里。"""

    name: str
    description: str
    make_adapter: Callable[[], object]
    groups: tuple[str, ...]
    record: Path
    report: Path
    # 注入式渲染器：宿主在装配层注册，app 不按宿主名分支。
    # 默认 None 兼容临时宿主与尚未提供可视化文本的宿主。
    render_state: Callable[[dict], str] | None = None


def _make_sokoban() -> object:
    from game.sokoban import SokobanAdapter

    return SokobanAdapter()


def _make_guess() -> object:
    from game.guess import GuessAdapter

    return GuessAdapter()


def _render_sokoban(state: dict) -> str:
    """推箱子状态 -> ASCII 网格；延迟 import，保持 hosts 顶层零 game 依赖。"""
    from game.sokoban import render

    return render(state)


def _render_guess(state: dict) -> str:
    """数字猜谜状态 -> 单行文本；延迟 import，保持 hosts 顶层零 game 依赖。"""
    from game.guess import render

    return render(state)


HOSTS: dict[str, HostSpec] = {
    "sokoban": HostSpec(
        name="sokoban",
        description="推箱子（主宿主）",
        make_adapter=_make_sokoban,
        groups=detectors.ALL_GROUPS,
        # 刻意不共用 runs/demo.json：agent.core 的 _main() 也会写那个文件，且
        # 不写 meta.host，两个入口交替运行会让 meta.host 反复出现/消失
        # （写者双主人）。这里用独立路径，demo.json 归 agent.core。
        record=_ROOT / "runs" / "sokoban_demo.json",
        report=_ROOT / "runs" / "sokoban_report.json",
        render_state=_render_sokoban,
    ),
    "guess": HostSpec(
        name="guess",
        description="数字猜谜（第二宿主）",
        make_adapter=_make_guess,
        groups=(detectors.GROUP_GENERIC,),
        record=_ROOT / "runs" / "guess_demo.json",
        report=_ROOT / "runs" / "guess_report.json",
        render_state=_render_guess,
    ),
}


def _print_hosts() -> None:
    print("可用宿主：")
    for name, spec in HOSTS.items():
        print(f"  {name:<8} {spec.description}")
        print(f"    groups: {', '.join(spec.groups)}")
        print(f"    record: {spec.record}")
        print(f"    report: {spec.report}")


def _resolve_host(explicit: str | None, record: dict | None) -> str | None:
    """显式 --host 优先；否则读记录里的 meta.host。"""
    if explicit is not None:
        return explicit
    if isinstance(record, dict):
        meta = record.get("meta")
        if isinstance(meta, dict):
            host = meta.get("host")
            if isinstance(host, str) and host in HOSTS:
                return host
    return None


_HOST_MISMATCH_NOTE = (
    "本记录声明 meta.host={declared}，但本次按宿主 {used} 回放（回放状态 {status}）："
    "meta.host 不参与回放校验，记录声明与本次使用的宿主不一致，请人工确认。"
)

_HOST_SUSPECT_NOTE = (
    "回放状态为 {status}（非 ok），而记录声明 meta.host={declared}："
    "meta.host 不参与回放校验，若该记录其实来自别的宿主，则宿主绑定配错"
    "也会表现为这类异常，请人工核对记录内容与宿主是否匹配。"
)


def _host_notes(replay_result, record: dict, host: str) -> list[str]:
    """给报告补「宿主绑定」提示；不改变回放结论，只提醒人工核对。

    两种触发（都要求记录里**有** str 类型的 meta.host）：

    1. 声明与本次使用的宿主不一致 —— 顺利用错规则最难发现，所以 ok 也提示；
    2. 声明与本次使用一致、但回放非 ok —— 记录内容可能与声明的宿主不匹配
       （例如记录被改成 meta.host="sokoban" 而内容其实是别的游戏轨迹）。
    """
    meta = record.get("meta")
    if not isinstance(meta, dict):
        return []
    declared = meta.get("host")
    if not isinstance(declared, str):
        return []

    if declared != host:
        return [
            _HOST_MISMATCH_NOTE.format(
                declared=declared, used=host, status=replay_result.status
            )
        ]
    if replay_result.status != REPLAY_OK:
        return [
            _HOST_SUSPECT_NOTE.format(declared=declared, status=replay_result.status)
        ]
    return []


def _spec_of(host: str | HostSpec) -> HostSpec:
    """把宿主名/宿主规格统一成 HostSpec；未知宿主是调用方错误，直接抛。"""
    if isinstance(host, HostSpec):
        return host
    try:
        return HOSTS[host]
    except (KeyError, TypeError):
        available = "、".join(HOSTS)
        raise ValueError(f"未知宿主 {host!r}；可用宿主：{available}") from None


def render_state_text(spec: HostSpec, state: dict | None) -> str:
    """把任意宿主状态安全地渲染成文本（app 的唯一渲染入口）。

    - 有 render_state：失败时显式返回 [渲染失败…] + JSON 摘要，
      绝不静默退回看起来正常的文本（CODE_REVIEW 拍板：渲染缺陷必须可见）；
    - 无 render_state：返回未注册渲染器 + JSON 摘要；
    - 状态本身不是 dict（crash 占位 / 篡改记录）：返回固定提示。
    """
    if not isinstance(state, dict):
        return "（无可渲染状态）"
    if spec.render_state is not None:
        try:
            text = spec.render_state(state)
        except Exception as exc:  # noqa: BLE001 - 渲染失败不能炸页面
            head = f"[渲染失败：{spec.name} {type(exc).__name__}: {exc}]"
        else:
            if isinstance(text, str) and text.strip():
                return text
            head = f"[渲染失败：{spec.name} 渲染器未返回非空字符串]"
    else:
        head = f"[{spec.name} 未注册渲染器，以下为通用状态摘要]"
    try:
        body = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True, default=repr)
    except (TypeError, ValueError):
        body = repr(state)
    return f"{head}\n{body}"


def run_and_replay(
    host: str | HostSpec,
    seed: int,
    max_steps: int,
    *,
    policy_factory: Callable[[int], object] | None = None,
    avoid_repeat: bool = False,
) -> tuple[dict, ReplayResult, dict]:
    """内存执行服务：跑一局 + 用独立 Adapter 回放 + 生成报告。CLI 与 UI 共用。

    不 argparse / 不 print / 不写文件 / 不决定退出码 / 不 import streamlit。

    确定性边界：默认 SeededRandomPolicy + 确定性 Adapter 时，同
    host/seed/max_steps 两次运行结果全等；传入自定义 policy_factory
    （如 LLM）时运行轨迹不保证确定。无论如何，本函数里的回放只按记录
    actions 重走，绝不再调用 policy。policy_factory 优先；提供它时
    avoid_repeat 被忽略（与 Agent 一致）。
    """
    spec = _spec_of(host)
    adapter = spec.make_adapter()
    run = Agent(
        adapter,
        max_steps=max_steps,
        policy_factory=policy_factory,
        avoid_repeat=avoid_repeat,
    ).run(seed)
    record = run.to_record()
    record["meta"]["host"] = spec.name  # 只增字段；replay 允许额外 meta
    result = replay(spec.make_adapter(), record, groups=spec.groups)
    report = build_report(result, record, record_path=None)
    report["notes"].extend(_host_notes(result, record, spec.name))
    return record, result, report


@dataclass(frozen=True)
class FindingReplay:
    """一次「回放选中缺陷」的结论。

    focus/result 来自重跑 replay() 的权威判定；state 是同一确定性 Adapter 的
    独立重走参考状态，只有 state_trusted 为 True 时才可与回放结论视为同一
    轨迹的证据。
    """

    host: str
    frame: int
    focus: Finding | None
    result: ReplayResult
    state: dict | None
    reached: bool
    state_trusted: bool
    note: str | None = None


def _observe_frame(
    spec: HostSpec, record: dict, result: ReplayResult, frame: int
) -> tuple[dict | None, bool, str | None]:
    """独立重走到 frame 取一个参考状态。

    注意（CODE_REVIEW）：这不是 replay() 内部那一帧的同一对象，只是同一
    确定性 Adapter 的另一次执行；调用方必须结合 state_trusted 使用。
    走帧语义与 Agent 一致：reset() 后显式 get_state()，不假设 reset 的返回
    值与 get_state 等价。
    """
    seed = record.get("seed")
    actions = record.get("actions")
    if isinstance(seed, bool) or not isinstance(seed, int) or not isinstance(actions, list):
        return None, False, "走帧跳过：记录缺少合法的 seed/actions"
    limit = min(frame, result.applied_steps, len(actions))
    try:
        adapter = spec.make_adapter()
        adapter.reset(seed)
        state = adapter.get_state()
        observed = 0
        while observed < limit:
            state, _info = adapter.step(actions[observed])
            observed += 1
            if isinstance(state, dict) and state.get("done"):
                break
        if not isinstance(state, dict):
            return None, False, "走帧得到的状态不是 dict，已丢弃"
        if observed == frame:
            return state, True, None
        return (
            state,
            False,
            f"独立走帧停在第 {observed} 帧（done 或回放提前结束），未到达缺陷帧 {frame}；"
            f"下方状态仅为参考，不作为复现证据",
        )
    except Exception as exc:  # noqa: BLE001 - 走帧失败只是展示信息
        return None, False, f"独立走帧失败：{type(exc).__name__}: {exc}"


def replay_finding(host: str | HostSpec, record: dict, finding: Finding) -> FindingReplay:
    """只按记录 actions 重放并聚焦某条缺陷；绝不调用规划器/LLM。

    调用方错误（未知宿主、record/finding 类型不对）直接抛；宿主运行期问题
    （走帧异常、未到达）放进 note，不伪装成缺陷结论。
    """
    if not isinstance(record, dict):
        raise TypeError(f"record 必须是 dict，收到 {type(record).__name__}")
    if not isinstance(finding, Finding):
        raise TypeError(f"finding 必须是 replay.Finding，收到 {type(finding).__name__}")
    spec = _spec_of(host)
    frame = finding.defect.step
    result = replay(spec.make_adapter(), record, groups=spec.groups)
    target = finding_identity(finding.defect)
    focus = next(
        (item for item in result.findings if finding_identity(item.defect) == target),
        None,
    )
    notes: list[str] = []
    if focus is None:
        notes.append("本次回放未出现同身份缺陷（记录可能已被修改），不能确认该缺陷")
    state, reached, walk_note = _observe_frame(spec, record, result, frame)
    if walk_note:
        notes.append(walk_note)
    state_trusted = (
        result.status == REPLAY_OK
        and not result.mismatches
        and not result.info_mismatches
    )
    return FindingReplay(
        host=spec.name,
        frame=frame,
        focus=focus,
        result=result,
        state=state,
        reached=reached,
        state_trusted=state_trusted,
        note="；".join(notes) if notes else None,
    )


def _run_host(args: argparse.Namespace) -> int:
    """跑一局 Agent -> 同一 replay() 回放校验 -> 再落盘 -> 写报告。

    顺序是「先校验后落盘」（评审已知风险 2）：回放 ok 才覆盖正式记录；
    回放不 ok 时正式记录保持不动，本局记录另存 ``*_suspect.json``，
    避免一局坏轨迹覆盖上一局好记录。
    """
    host = _resolve_host(args.host, None)
    if host is None:
        print("运行模式必须用 --host 指定宿主；可用：" + "、".join(HOSTS))
        return 2

    spec = HOSTS[host]
    # CLI 与 UI 共用同一编排（CODE_REVIEW 拍板 A）；落盘/报告/退出码仍归 CLI。
    try:
        record, replay_result, _ = run_and_replay(spec, args.seed, args.max_steps)
    except (TypeError, ValueError) as exc:
        print(f"运行失败（参数或 Adapter 契约）：{type(exc).__name__}: {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 - 装配/运行失败要变成退出码 2
        print(f"运行或装配失败：{type(exc).__name__}: {exc}")
        return 2

    # 先校验后落盘：回放 ok 才替换正式记录；否则写独立 suspect 文件
    if replay_result.ok:
        record_target = spec.record
    else:
        record_target = spec.record.with_name(
            spec.record.stem + "_suspect" + spec.record.suffix
        )
    try:
        record_path = save_record(record, record_target)
    except (OSError, ValueError, TypeError) as exc:
        print(f"写记录失败：{type(exc).__name__}: {exc}")
        return 2

    report_path = Path(args.report) if args.report else spec.report
    # record_path 是 Path；build_report 负责转成 JSON 安全的 str（第4步修复）。
    report = build_report(replay_result, record, record_path=record_path)
    report["notes"].extend(_host_notes(replay_result, record, host))
    if record_target != spec.record:
        report["notes"].append(
            f"回放未确认本局记录，正式记录 {spec.record.name} 未被覆盖；"
            f"本局记录另存为 {record_path.name}。"
        )
    try:
        written = write_report(report, report_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"写报告失败：{type(exc).__name__}: {exc}")
        return 2

    meta = record["meta"]
    print("=== 运行 ===")
    print(
        f"host={host} seed={args.seed} status={meta['status']} "
        f"steps={len(record['actions'])} record={record_path}"
    )
    crash = meta.get("crash")
    if meta.get("status") == STATUS_CRASH and isinstance(crash, dict):
        print(
            f"试玩崩溃：第 {crash['frame']} 步动作 "
            f"{crash['attempted_action']!r} -> "
            f"{crash['error_type']}: {crash['error']}"
        )
    print(format_text(replay_result, record, record_path=record_path))
    print(f"\n报告已写入: {written}")
    return exit_code_for(replay_result, strict=args.strict)


def _replay_record(args: argparse.Namespace) -> int:
    """只回放已有记录；宿主从 --host 或记录 meta.host 解析。"""
    record_path = Path(args.record)
    try:
        record = load(record_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"读取记录失败：{type(exc).__name__}: {exc}")
        return 2

    host = _resolve_host(args.host, record)
    if host is None:
        print(
            "记录里没有可用的 meta.host；回放模式请用 --host 指定宿主。"
            "可用：" + "、".join(HOSTS)
        )
        return 2

    spec = HOSTS[host]
    try:
        adapter = spec.make_adapter()
    except Exception as exc:  # noqa: BLE001 - 装配失败要变成退出码 2
        print(f"装配 {host} Adapter 失败：{type(exc).__name__}: {exc}")
        return 2

    replay_result = replay(adapter, record, groups=spec.groups)
    report_path = Path(args.report) if args.report else spec.report
    report = build_report(replay_result, record, record_path=record_path)
    report["notes"].extend(_host_notes(replay_result, record, host))
    try:
        written = write_report(report, report_path)
    except (OSError, ValueError, TypeError) as exc:
        print(f"写报告失败：{type(exc).__name__}: {exc}")
        return 2

    print(format_text(replay_result, record, record_path=record_path))
    print(f"\n报告已写入: {written}")
    return exit_code_for(replay_result, strict=args.strict)


def _selftest() -> int:
    """验证注册表、零改动链路、Path 契约、分组隔离。只读内存，不写文件。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    import copy
    import json

    failed = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal failed
        suffix = f"  {detail}" if detail else ""
        print(f"[{'PASS' if ok else 'FAIL'}] {label}{suffix}")
        if not ok:
            failed += 1

    # 1) 注册表本身
    check(
        "注册表：宿主与分组",
        set(HOSTS) == {"sokoban", "guess"}
        and HOSTS["sokoban"].groups == detectors.ALL_GROUPS
        and HOSTS["guess"].groups == (detectors.GROUP_GENERIC,),
        f"sokoban={HOSTS['sokoban'].groups} guess={HOSTS['guess'].groups}",
    )

    # 2) 第二宿主端到端：同一个 Agent + 同一个 replay()
    run = Agent(HOSTS["guess"].make_adapter(), max_steps=200).run(42)
    record = run.to_record()
    record["meta"]["host"] = "guess"
    healthy = replay(HOSTS["guess"].make_adapter(), record, groups=HOSTS["guess"].groups)
    check(
        "guess：Agent 运行 + replay 零改动",
        run.status == "solved"
        and len(run.actions) <= 10
        and healthy.status == "ok"
        and healthy.applied_steps == healthy.total_steps
        and not healthy.findings,
        f"status={run.status} steps={len(run.actions)} replay={healthy.status}",
    )

    # 3) Path 契约回归：build_report(record_path=Path) 必须可 JSON 序列化
    path_ok = False
    path_detail = ""
    try:
        report = build_report(healthy, record, record_path=Path("runs/guess_demo.json"))
        json.dumps(report, ensure_ascii=False)
        path_ok = isinstance(report["record"]["path"], str)
    except (TypeError, ValueError) as exc:
        path_detail = f"{type(exc).__name__}: {exc}"
    check("build_report：record_path 为 Path 时仍可序列化", path_ok, path_detail)

    # 4) sokoban 分组不误报第二宿主
    all_groups = replay(HOSTS["guess"].make_adapter(), record, groups=detectors.ALL_GROUPS)
    cross = [
        defect.type
        for defect in all_groups.offline_defects + all_groups.replay_defects
        if defect.type.startswith("sokoban.")
    ]
    check(
        "guess + ALL_GROUPS：sokoban 检测器 0 命中",
        all_groups.status == "ok" and not cross and not all_groups.findings,
        f"cross={cross}",
    )

    # 5) 通用检测器对第二宿主生效：篡改真实记录，离线遍必须报 state_missing
    tampered = copy.deepcopy(record)
    tampered["states"][0].pop("done")
    offline = check_record(tampered, groups=(detectors.GROUP_GENERIC,))
    types = sorted({defect.type for defect in offline})
    check(
        "guess 坏帧：通用 state_missing 命中",
        detectors.TYPE_STATE_MISSING in types,
        f"types={types}",
    )

    # 6) 宿主绑定提示：两种触发都要给提示，匹配且顺利时不能加噪音
    wrong = copy.deepcopy(record)
    wrong["meta"]["host"] = "sokoban"

    # 6a) 声明 sokoban、实际按 guess 回放 -> 声明与使用不一致
    cross_result = replay(HOSTS["guess"].make_adapter(), wrong, groups=HOSTS["guess"].groups)
    cross_notes = _host_notes(cross_result, wrong, "guess")
    check(
        "meta.host 声明与实际不一致：给出提示",
        len(cross_notes) == 1 and "sokoban" in cross_notes[0] and "guess" in cross_notes[0],
        f"status={cross_result.status}",
    )

    # 6b) 声明 sokoban、也按 sokoban 回放，但内容是 guess -> 回放非 ok
    #     这正是「记录谎称宿主」的危险场景：声明自洽，只能靠回放行为发现。
    lying = copy.deepcopy(record)
    lying["meta"]["host"] = "sokoban"
    lying_result = replay(HOSTS["sokoban"].make_adapter(), lying, groups=HOSTS["sokoban"].groups)
    lying_notes = _host_notes(lying_result, lying, "sokoban")
    check(
        "记录谎称宿主（声明自洽但内容不符）：给出提示",
        lying_result.status != REPLAY_OK
        and len(lying_notes) == 1
        and "sokoban" in lying_notes[0],
        f"status={lying_result.status}",
    )

    # 6c) 匹配且回放顺利 -> 不加提示
    check(
        "meta.host 匹配且回放 ok：不加提示",
        _host_notes(healthy, record, "guess") == [],
    )

    # 7) 推箱子回归：同一个 replay() + ALL_GROUPS 仍然 0 缺陷
    check(
        "sokoban 记录路径与 agent.core 隔离",
        HOSTS["sokoban"].record != _ROOT / "runs" / "demo.json",
        f"record={HOSTS['sokoban'].record.name}",
    )

    sokoban_run = Agent(HOSTS["sokoban"].make_adapter(), max_steps=200).run(42)
    sokoban_replay = replay(
        HOSTS["sokoban"].make_adapter(),
        sokoban_run.to_record(),
        groups=detectors.ALL_GROUPS,
    )
    check(
        "sokoban 回归：回放 ok 且 0 缺陷",
        sokoban_replay.status == "ok" and not sokoban_replay.findings,
        f"status={sokoban_replay.status} findings={len(sokoban_replay.findings)}",
    )

    # 8) P1-3：试玩崩溃采集 + 同帧同动作复现（只读内存）
    class _BoomAt3:
        """第 3 次 step 抛异常；其余接口正常。"""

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

    crash_run = Agent(_BoomAt3(), max_steps=10).run(7)
    crash_replay = replay(_BoomAt3(), crash_run.to_record(), groups=(detectors.GROUP_GENERIC,))
    reproduced = [
        finding
        for finding in crash_replay.findings
        if finding.bucket == "reproduced" and finding.defect.type == "adapter_crash"
    ]
    check(
        "P1-3：崩溃采集（前缀保留）+ 同帧同动作复现",
        crash_run.status == STATUS_CRASH
        and crash_run.crash is not None
        and crash_run.crash["frame"] == 3
        and crash_run.crash["attempted_action"] == "GO"
        and len(crash_run.actions) == 2
        and len(crash_run.states) == 2
        and crash_replay.status == REPLAY_OK
        and len(reproduced) == 1
        and exit_code_for(crash_replay) == 0,
        f"run={crash_run.status} replay={crash_replay.status} reproduced={len(reproduced)}",
    )

    # 9) P2-1：0 步即通关且 done 后 legal 抛异常——Agent solved、回放 ok
    class _DoneEarly:
        """开局即 done；done 后若有人读 legal 就抛异常（暴露违规调用）。"""

        def reset(self, seed: int = 0) -> dict:
            self._stepped = False
            return self.get_state()

        def get_state(self) -> dict:
            return {"step_count": 1 if self._stepped else 0, "done": True, "raw": {}}

        def get_legal_actions(self) -> list[str]:
            raise AssertionError("done 后不得读 get_legal_actions")

        def step(self, action: str) -> tuple[dict, dict]:
            self._stepped = True
            return self.get_state(), {"action": action, "moved": False, "pushed": False}

    done_run = Agent(_DoneEarly(), max_steps=10).run(3)
    done_replay = replay(_DoneEarly(), done_run.to_record(), groups=(detectors.GROUP_GENERIC,))
    check(
        "P2-1：0 步通关且 done 后 legal 抛异常——回放不再误判 crash",
        done_run.status == "solved"
        and done_run.actions == []
        and done_replay.status == REPLAY_OK
        and not done_replay.findings,
        f"run={done_run.status} replay={done_replay.status}",
    )

    # 10) 已知风险 3：strict 模式下 new 缺陷也要退出码 1
    class _DeadEnd:
        """开局即 legal=[] 的假 adapter。"""

        def reset(self, seed: int = 0) -> dict:
            self._seed = seed
            return self.get_state()

        def get_state(self) -> dict:
            return {"step_count": 0, "done": False, "raw": {"seed": self._seed}}

        def get_legal_actions(self) -> list[str]:
            return []

        def step(self, action: str) -> tuple[dict, dict]:
            raise AssertionError("死局不应 step")

    dead_run = Agent(_DeadEnd(), max_steps=0).run(7)  # max_steps 优先于 deadlock（已知风险 5）
    dead_replay = replay(_DeadEnd(), dead_run.to_record(), groups=(detectors.GROUP_GENERIC,))
    check(
        "已知风险 3/5：max_steps=0 死局标 max_steps；strict 下 new>0 退出码 1",
        dead_run.status == "max_steps"
        and dead_replay.status == REPLAY_OK
        and dead_replay.counts()["new"] == 1
        and exit_code_for(dead_replay) == 0
        and exit_code_for(dead_replay, strict=True) == 1,
        f"run={dead_run.status} new={dead_replay.counts()['new']}",
    )

    # 11) 第5步服务：内存运行/回放/报告；零写盘用文件内容哈希证明
    import hashlib

    def runs_manifest() -> list[tuple[str, int, str]]:
        entries = []
        for path in sorted((_ROOT / "runs").glob("*")):
            if path.is_file():
                data = path.read_bytes()
                entries.append((path.name, len(data), hashlib.sha256(data).hexdigest()))
        return entries

    before_runs = runs_manifest()
    guess_record, guess_result, guess_report = run_and_replay("guess", 42, 200)
    report_json_ok = False
    try:
        json.dumps(guess_report, ensure_ascii=False)
        report_json_ok = True
    except (TypeError, ValueError):
        pass
    check(
        "run_and_replay：guess 内存运行 + 回放 + 可序列化报告",
        guess_record["meta"].get("host") == "guess"
        and guess_record["meta"].get("status") == "solved"
        and len(guess_record["actions"]) == 2
        and guess_result.ok
        and not guess_result.findings
        and guess_report["record"]["path"] is None
        and report_json_ok,
        f"status={guess_record['meta'].get('status')} steps={len(guess_record['actions'])}",
    )

    # 12) 默认策略确定性 + 不写 runs/（内容哈希，而非目录 mtime）
    again_record, again_result, _ = run_and_replay("guess", 42, 200)
    same_record = json.dumps(
        guess_record, ensure_ascii=False, sort_keys=True
    ) == json.dumps(again_record, ensure_ascii=False, sort_keys=True)
    runs_unchanged = runs_manifest() == before_runs
    check(
        "run_and_replay：同配置两次记录全等，且 runs/ 内容哈希不变（零写盘）",
        same_record and runs_unchanged and again_result.ok,
        f"same={same_record} runs_changed={not runs_unchanged}",
    )

    # 13) 渲染解耦：两宿主注入式渲染、失败显式、无渲染器兜底
    sokoban_text = render_state_text(HOSTS["sokoban"], sokoban_run.initial_state)
    guess_text = render_state_text(HOSTS["guess"], guess_record["initial_state"])
    broken_text = render_state_text(HOSTS["sokoban"], {})
    no_renderer_spec = HostSpec(
        name="_selftest_norenderer",
        description="自测：无渲染器宿主",
        make_adapter=_make_guess,
        groups=(detectors.GROUP_GENERIC,),
        record=_ROOT / "runs" / "_never.json",
        report=_ROOT / "runs" / "_never_report.json",
    )
    fallback_text = render_state_text(
        no_renderer_spec, {"step_count": 0, "done": False, "raw": {"x": 1}}
    )
    check(
        "render_state：注入式渲染 + 失败显式 + 无渲染器 JSON 兜底",
        bool(sokoban_text.strip())
        and "secret=" in guess_text
        and "渲染失败" in broken_text
        and "未注册渲染器" in fallback_text,
        f"sokoban_len={len(sokoban_text)} guess_len={len(guess_text)}",
    )

    # 14) replay_finding：崩溃缺陷聚焦 + 独立走帧 + 调用方错误抛异常
    HOSTS["_selftest_crash"] = HostSpec(
        name="_selftest_crash",
        description="自测：崩溃宿主",
        make_adapter=_BoomAt3,
        groups=(detectors.GROUP_GENERIC,),
        record=_ROOT / "runs" / "_never_crash.json",
        report=_ROOT / "runs" / "_never_crash_report.json",
    )
    try:
        crash_record, crash_result, _ = run_and_replay("_selftest_crash", 7, 10)
        crash_finding = next(
            (
                item
                for item in crash_result.findings
                if item.defect.type == "adapter_crash" and item.bucket == "reproduced"
            ),
            None,
        )
        focused = (
            replay_finding("_selftest_crash", crash_record, crash_finding)
            if crash_finding is not None
            else None
        )
        unknown_host_raised = False
        probe = crash_finding or (crash_result.findings[0] if crash_result.findings else None)
        if probe is not None:
            try:
                replay_finding("_no_such_host", crash_record, probe)
            except ValueError:
                unknown_host_raised = True
        wrong_type_raised = False
        try:
            replay_finding("_selftest_crash", crash_record, {"not": "a finding"})
        except TypeError:
            wrong_type_raised = True
        check(
            "replay_finding：崩溃缺陷聚焦 + 独立走帧 + 调用方错误抛异常",
            crash_record["meta"].get("status") == STATUS_CRASH
            and crash_finding is not None
            and focused is not None
            and focused.focus is not None
            and focused.focus.bucket == "reproduced"
            and focused.frame == 3
            and isinstance(focused.state, dict)
            and focused.reached is False
            and focused.state_trusted is True
            and focused.note is not None
            and unknown_host_raised
            and wrong_type_raised,
            f"frame={getattr(focused, 'frame', None)} reached={getattr(focused, 'reached', None)}",
        )
    finally:
        HOSTS.pop("_selftest_crash", None)

    print()
    if failed:
        print(f"自测失败：{failed} 项")
        return 1
    print("自测通过：注册表、零改动链路、Path 契约、分组隔离、崩溃复现、done 优先、strict 语义、内存服务、渲染兜底、缺陷聚焦全部符合预期。")
    return 0


def _non_negative_int(text: str) -> int:
    """argparse 类型：非负 int（P3-1：负数 --max-steps 在参数层就报错，退出码 2）。"""
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"需要整数，收到 {text!r}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"必须是非负整数，收到 {value}")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        prog="python -m hosts",
        description="按宿主选择 Adapter 与检测器分组，统一运行/回放。",
    )
    parser.add_argument(
        "--host",
        choices=tuple(HOSTS),
        help="宿主名；运行模式必填，回放模式可省略（读记录 meta.host）",
    )
    parser.add_argument("--record", help="回放模式：已有记录路径（不重新跑 Agent）")
    parser.add_argument("--report", help="报告输出路径；默认用宿主配置")
    parser.add_argument("--seed", type=int, default=42, help="运行模式 seed（默认 42）")
    parser.add_argument(
        "--max-steps",
        type=_non_negative_int,
        default=200,
        help="运行模式步数上限（非负整数，默认 200）",
    )
    parser.add_argument("--list", action="store_true", help="列出已注册宿主")
    parser.add_argument("--self-test", action="store_true", help="跑宿主/分组/Path 契约自测")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="CI 严格模式：存在 new 缺陷也返回退出码 1（已知风险 3）",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return _selftest()
    if args.list:
        _print_hosts()
        return 0
    if args.record:
        return _replay_record(args)
    return _run_host(args)


if __name__ == "__main__":
    raise SystemExit(main())