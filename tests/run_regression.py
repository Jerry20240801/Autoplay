"""CODE_REVIEW.md（2026-11-08）回归测试。

独立于各模块的 __main__ 自测；评审的每一项修复至少对应一条用例：

- P1-1 伪造 meta.status 不得制造"已复现"（离线/回放两遍状态分离 + meta 校验）；
- P1-2 info 篡改/缺字段必须非 OK，且 agent.replay 与 hosts 两个入口退出码一致；
- P1-3 试玩崩溃采集：reset/get_state/get_legal_actions/step 四个边界、
  前缀保留、同种子同帧同动作复现、不同崩溃位置不得误判；
- P2-1 done 之后不得再读 legal（0 步通关 / 动作后通关两种）；
- P2-2 推箱子玩家与箱子都不能离开地图（四方向）；开放关卡能力保留；
- P2-3 meta.done / meta.steps / meta.status 枚举与语义校验；
- P3-1 负数 --max-steps 退出码 2、无裸 traceback；
- 已知风险 1/2/3/5：唯一临时文件、先校验后落盘、strict 严格模式、
  max_steps 优先于 deadlock 的语义固化；
- 评审四.3 检测覆盖扩展：玩家在墙内、玩家与箱子重叠、墙/目标越界、
  箱子目标配平、角落死局（含真实推箱入角的端到端复现）。

运行：python tests/run_regression.py
"""

from __future__ import annotations

import copy
import json
import shutil
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent import detectors  # noqa: E402
from agent import replay as replay_module  # noqa: E402
from agent.core import (  # noqa: E402
    STATUS_CRASH,
    STATUS_DEADLOCK,
    STATUS_MAX_STEPS,
    STATUS_SOLVED,
    Agent,
    save_record,
)
from agent.replay import (  # noqa: E402
    BUCKET_NOT_REPRODUCED,
    BUCKET_REPRODUCED,
    REPLAY_INFO_MISMATCH,
    REPLAY_META_MISMATCH,
    REPLAY_OK,
    TYPE_ADAPTER_CRASH,
    exit_code_for,
    format_text,
    replay,
)
import hosts  # noqa: E402
from game.sokoban import SokobanAdapter, SokobanGame  # noqa: E402


class Runner:
    """极简用例收集器：打印 PASS/FAIL 并统计。"""

    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))
        mark = "PASS" if ok else "FAIL"
        suffix = f"  {detail}" if detail else ""
        print(f"[{mark}] {name}{suffix}")


# 系统 Temp 在沙箱环境可能对子进程不可写：测试临时目录一律放在工作区内。
_WORK_TMP = PROJECT_ROOT / "runs" / "_regression_tmp"


@contextmanager
def work_tmp():
    """工作区内的临时目录，用完即删。

    不用 tempfile.mkdtemp：它创建的目录带 0o700 ACL，在本机沙箱下
    子进程写入会被拒（实测）；普通 mkdir 目录没有这个问题。
    """
    _WORK_TMP.mkdir(parents=True, exist_ok=True)
    path = _WORK_TMP / f"case-{uuid.uuid4().hex[:10]}"
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        try:
            _WORK_TMP.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class DeadEndAdapter:
    """开局即 legal=[] 的假 adapter（真死局：done=False 且无动作可走）。"""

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
        raise AssertionError("死局不应 step")


class BoomStepAdapter:
    """第 boom_at 次 step 抛异常；其余接口正常（P1-3 主替身）。"""

    def __init__(self, boom_at: int = 3, error: Exception | None = None) -> None:
        self._boom_at = boom_at
        self._error = error if error is not None else RuntimeError("host crashed")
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
        if self._steps >= self._boom_at:
            raise self._error
        return self.get_state(), {"action": action, "moved": True, "pushed": False}


class BoomResetAdapter:
    """reset() 即抛异常（P1-3 边界 1）。"""

    def reset(self, seed: int = 0) -> dict:
        raise RuntimeError("reset boom")

    def get_state(self) -> dict:
        raise AssertionError("reset 已崩溃")

    def get_legal_actions(self) -> list[str]:
        return []

    def step(self, action: str) -> tuple[dict, dict]:
        raise AssertionError("reset 已崩溃")


class BoomGetStateAdapter:
    """reset 正常、get_state() 抛异常（P1-3 边界 2）。"""

    def reset(self, seed: int = 0) -> dict:
        return {"step_count": 0, "done": False, "raw": {}}

    def get_state(self) -> dict:
        raise RuntimeError("get_state boom")

    def get_legal_actions(self) -> list[str]:
        return []

    def step(self, action: str) -> tuple[dict, dict]:
        raise AssertionError("get_state 已崩溃")


class BoomLegalAdapter:
    """完成 boom_at 个动作后 get_legal_actions() 抛异常（P1-3 边界 3）。"""

    def __init__(self, boom_at: int = 2) -> None:
        self._boom_at = boom_at
        self._steps = 0

    def reset(self, seed: int = 0) -> dict:
        self._steps = 0
        return self.get_state()

    def get_state(self) -> dict:
        return {"step_count": self._steps, "done": False, "raw": {"n": self._steps}}

    def get_legal_actions(self) -> list[str]:
        if self._steps >= self._boom_at:
            raise RuntimeError("legal boom")
        return ["GO"]

    def step(self, action: str) -> tuple[dict, dict]:
        self._steps += 1
        return self.get_state(), {"action": action, "moved": True, "pushed": False}


class DoneEarlyAdapter:
    """开局即 done；done 后读 legal 即抛异常（P2-1 用例 1）。"""

    def __init__(self) -> None:
        self._stepped = False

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


class DoneAfterOneAdapter:
    """一个动作后 done；done 后读 legal 即抛异常（P2-1 用例 2）。"""

    def __init__(self) -> None:
        self._stepped = False

    def reset(self, seed: int = 0) -> dict:
        self._stepped = False
        return self.get_state()

    def get_state(self) -> dict:
        return {"step_count": 1 if self._stepped else 0, "done": self._stepped, "raw": {}}

    def get_legal_actions(self) -> list[str]:
        if self._stepped:
            raise AssertionError("done 后不得读 get_legal_actions")
        return ["GO"]

    def step(self, action: str) -> tuple[dict, dict]:
        self._stepped = True
        return self.get_state(), {"action": action, "moved": False, "pushed": False}


class HealthyAdapter:
    """永不崩溃的正常 adapter（验证崩溃记录"未复现"路径）。"""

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
        return self.get_state(), {"action": action, "moved": True, "pushed": False}


class FlakyAdapter:
    """进程内奇偶实例行为不同（先校验后落盘用例：回放必然不 ok）。"""

    _counter = 0

    def __init__(self) -> None:
        FlakyAdapter._counter += 1
        self._offset = 100 if FlakyAdapter._counter % 2 == 1 else 0
        self._steps = 0

    def reset(self, seed: int = 0) -> dict:
        self._steps = 0
        return self.get_state()

    def get_state(self) -> dict:
        return {
            "step_count": self._offset + self._steps,
            "done": False,
            "raw": {"n": self._steps, "offset": self._offset},
        }

    def get_legal_actions(self) -> list[str]:
        return ["GO"]

    def step(self, action: str) -> tuple[dict, dict]:
        self._steps += 1
        return self.get_state(), {"action": action, "moved": True, "pushed": False}


def make_sokoban_record() -> dict:
    """一条真实的推箱子记录（max_steps 结局），作为篡改类用例的底料。"""
    return Agent(SokobanAdapter(), max_steps=200).run(42).to_record()



# ---------------------------------------------------------------------------
# P1-1：伪造 meta.status 不能制造"已复现"
# ---------------------------------------------------------------------------
def case_p1_1(runner: Runner, sokoban_record: dict) -> None:
    # a) max_steps 篡改成 deadlock，但末帧 legal 非空：不得出现 reproduced deadlock
    rec = copy.deepcopy(sokoban_record)
    rec["meta"]["status"] = "deadlock"
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == detectors.TYPE_DEADLOCK
    ]
    runner.check(
        "P1-1a 伪造 deadlock（末帧 legal 非空）不得复现且非 OK",
        not reproduced
        and result.status == REPLAY_META_MISMATCH
        and any(m["field"] == "meta.status" for m in result.meta_mismatches)
        and exit_code_for(result) == 1,
        f"status={result.status} reproduced_deadlock={len(reproduced)}"
        f" meta_mismatches={len(result.meta_mismatches)}",
    )

    # b) max_steps 篡改成 solved，但末帧 done=False：必须报告元数据不一致
    rec = copy.deepcopy(sokoban_record)
    rec["meta"]["status"] = "solved"
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    runner.check(
        "P1-1b 伪造 solved（末帧 done=False）必须报 meta 不一致",
        result.status != REPLAY_OK
        and any(
            m["field"] == "meta.status" and m["problem"] == "solved_needs_done"
            for m in result.meta_mismatches
        )
        and exit_code_for(result) == 1,
        f"status={result.status} meta_mismatches={result.meta_mismatches}",
    )

    # c) 真 done=False + legal=[]：仍应通过真实 legal 检出死局（复现成功）
    run = Agent(DeadEndAdapter(), max_steps=200).run(7)
    result = replay(DeadEndAdapter(), run.to_record(), groups=detectors.ALL_GROUPS)
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == detectors.TYPE_DEADLOCK
    ]
    runner.check(
        "P1-1c 真死局仍由真实 legal 检出并复现",
        run.status == STATUS_DEADLOCK
        and result.status == REPLAY_OK
        and len(reproduced) == 1,
        f"run={run.status} replay={result.status} reproduced={len(reproduced)}",
    )


# ---------------------------------------------------------------------------
# P1-2：info 篡改必须非 OK，两个 CLI 入口退出码一致
# ---------------------------------------------------------------------------
def case_p1_2(runner: Runner, sokoban_record: dict) -> None:
    for key in ("action", "moved", "pushed"):
        rec = copy.deepcopy(sokoban_record)
        if key == "action":
            rec["infos"][0][key] = "UP" if rec["infos"][0][key] != "UP" else "DOWN"
        else:
            rec["infos"][0][key] = not rec["infos"][0][key]

        result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)

        with work_tmp() as tmp:
            record_path = Path(tmp) / "tampered.json"
            record_path.write_text(
                json.dumps(rec, ensure_ascii=False), encoding="utf-8"
            )
            rc_replay_cli = replay_module.main(
                [str(record_path), "--report", str(Path(tmp) / "r.json")]
            )
            rc_hosts_cli = hosts.main([
                "--record", str(record_path),
                "--host", "sokoban",
                "--report", str(Path(tmp) / "h.json"),
            ])

        runner.check(
            f"P1-2 篡改 infos[0].{key}：非 OK 且两个入口退出码均为 1",
            result.status == REPLAY_INFO_MISMATCH
            and exit_code_for(result) == 1
            and rc_replay_cli == 1
            and rc_hosts_cli == 1,
            f"status={result.status} replay_cli={rc_replay_cli} hosts_cli={rc_hosts_cli}",
        )

    # 已知风险 4：记录侧缺 info 字段 = 记录契约错误，不得静默跳过
    rec = copy.deepcopy(sokoban_record)
    del rec["infos"][3]["moved"]
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    missing = [m for m in result.info_mismatches if "missing_in_record" in m]
    runner.check(
        "风险4 记录侧缺 moved：报记录契约错误且非 OK",
        bool(missing)
        and result.status == REPLAY_INFO_MISMATCH
        and exit_code_for(result) == 1,
        f"status={result.status} missing_entries={missing}",
    )

    # 结论文案补漏：非 OK 且 0 findings 时不得说"未发现缺陷，无可复现项"
    rec = copy.deepcopy(sokoban_record)
    rec["infos"][0]["moved"] = not rec["infos"][0]["moved"]
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    conclusion = next(
        line for line in format_text(result, rec).splitlines() if line.startswith("结论")
    )
    runner.check(
        "文案 非 OK 且 0 findings：结论必须反映校验失败，不得声称无缺陷",
        not result.findings
        and "info_mismatch" in conclusion
        and "未发现缺陷" not in conclusion,
        conclusion,
    )


# ---------------------------------------------------------------------------
# P2-3：meta.done / meta.steps / meta.status 校验
# ---------------------------------------------------------------------------
def case_p2_3(runner: Runner, sokoban_record: dict) -> None:
    rec = copy.deepcopy(sokoban_record)
    rec["meta"]["done"] = not rec["states"][-1]["done"]
    rec["meta"]["steps"] = len(rec["actions"]) + 1
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    fields = {m["field"] for m in result.meta_mismatches}
    runner.check(
        "P2-3a 同时篡改 meta.done/steps：两项都不一致且退出码 1",
        {"meta.done", "meta.steps"} <= fields
        and result.status == REPLAY_META_MISMATCH
        and exit_code_for(result) == 1,
        f"status={result.status} fields={sorted(fields)}",
    )

    rec = copy.deepcopy(sokoban_record)
    rec["meta"]["steps"] = -1
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    ok = any(
        m["field"] == "meta.steps" and m["problem"] == "negative"
        for m in result.meta_mismatches
    )
    runner.check("P2-3b meta.steps 为负：报 negative 且非 OK", ok and result.status != REPLAY_OK)

    rec = copy.deepcopy(sokoban_record)
    rec["meta"]["status"] = "won"
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    ok = any(
        m["field"] == "meta.status" and m["problem"] == "unknown_enum"
        for m in result.meta_mismatches
    )
    runner.check("P2-3c meta.status 枚举外取值：报 unknown_enum 且非 OK", ok and result.status != REPLAY_OK)

    # meta.max_steps 补漏：存在性 / 类型 / 负值 / 与 steps 的语义一致性
    for label, mutate, problem in (
        ("改小（200 步记录声称上限 50）", lambda m: m.update(max_steps=50), "steps_mismatch"),
        ("改大（200 步就停却声称上限 300）", lambda m: m.update(max_steps=300), "steps_mismatch"),
        ("类型错", lambda m: m.update(max_steps="abc"), "not_int"),
        ("负值", lambda m: m.update(max_steps=-5), "negative"),
        ("缺失", lambda m: m.pop("max_steps"), "missing"),
    ):
        rec = copy.deepcopy(sokoban_record)
        mutate(rec["meta"])
        result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
        ok = any(
            m["field"] == "meta.max_steps" and m["problem"] == problem
            for m in result.meta_mismatches
        )
        runner.check(
            f"P2-3d meta.max_steps {label}：报 {problem} 且退出码 1",
            ok and result.status == REPLAY_META_MISMATCH and exit_code_for(result) == 1,
            f"status={result.status} meta_mismatches={result.meta_mismatches}",
        )

    # solved 记录步数超过声明上限：同样不一致（用 guess 第二宿主，2 步通关）
    from game.guess import GuessAdapter

    solved = Agent(GuessAdapter(), max_steps=200).run(42).to_record()
    solved["meta"]["max_steps"] = 1
    result = replay(GuessAdapter(), solved, groups=(detectors.GROUP_GENERIC,))
    ok = any(
        m["field"] == "meta.max_steps" and m["problem"] == "steps_exceed"
        for m in result.meta_mismatches
    )
    runner.check(
        "P2-3e solved 记录 steps 超过 max_steps：报 steps_exceed 且非 OK",
        ok and result.status != REPLAY_OK and exit_code_for(result) == 1,
        f"status={result.status}",
    )

    # deadlock 记录 steps 达到上限：上限优先于死局，这种声明不可能由 Agent 产出
    dead = Agent(DeadEndAdapter(), max_steps=200).run(7).to_record()
    dead["meta"]["max_steps"] = 0
    result = replay(DeadEndAdapter(), dead, groups=(detectors.GROUP_GENERIC,))
    ok = any(
        m["field"] == "meta.max_steps" and m["problem"] == "steps_exceed"
        for m in result.meta_mismatches
    )
    runner.check(
        "P2-3f deadlock 记录 steps 达到 max_steps：报 steps_exceed 且非 OK",
        ok and result.status != REPLAY_OK and exit_code_for(result) == 1,
        f"status={result.status}",
    )


# ---------------------------------------------------------------------------
# P1-3：试玩崩溃采集与复现
# ---------------------------------------------------------------------------
def case_p1_3(runner: Runner) -> None:
    # a) 第 N 步 step 崩溃：前缀保留、崩溃信息准确、三数组等长
    run = Agent(BoomStepAdapter(3), max_steps=10).run(7)
    record = run.to_record()
    runner.check(
        "P1-3a step 崩溃：前缀 2 步保留 + crash 信息准确 + 三数组等长",
        run.status == STATUS_CRASH
        and run.crash == {
            "frame": 3,
            "attempted_action": "GO",
            "error_type": "RuntimeError",
            "error": "host crashed",
            "operation": "step",
        }
        and len(run.actions) == 2
        and len(run.states) == len(run.infos) == 2
        and run.states[-1]["step_count"] == 2
        and record["meta"]["status"] == STATUS_CRASH
        and record["meta"]["crash"]["frame"] == 3,
        f"status={run.status} crash={run.crash}",
    )

    # b) 同种子、同动作前缀：同帧同动作复现崩溃
    result = replay(BoomStepAdapter(3), record, groups=detectors.ALL_GROUPS)
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
    ]
    runner.check(
        "P1-3b 同帧同动作复现崩溃：reproduced 且退出码 0",
        result.status == REPLAY_OK
        and len(reproduced) == 1
        and reproduced[0].defect.step == 3
        and exit_code_for(result) == 0,
        f"status={result.status} reproduced={len(reproduced)}",
    )

    # c) 不同崩溃位置不得误判为同一复现
    result = replay(BoomStepAdapter(2), record, groups=detectors.ALL_GROUPS)
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
    ]
    runner.check(
        "P1-3c 不同崩溃位置：回放 crash、不得判复现、退出码 1",
        result.status == replay_module.REPLAY_CRASH
        and not reproduced
        and exit_code_for(result) == 1,
        f"status={result.status} reproduced={len(reproduced)}",
    )

    # d) 同帧同动作但异常类不同：也不是同一条崩溃
    result = replay(
        BoomStepAdapter(3, error=ValueError("different")),
        record,
        groups=detectors.ALL_GROUPS,
    )
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
    ]
    runner.check(
        "P1-3d 同帧同动作不同异常类：不判复现、无成功备注、退出码 1",
        not reproduced
        and exit_code_for(result) == 1
        and not any("复现了记录声明" in note for note in result.notes),
        f"status={result.status} reproduced={len(reproduced)} notes={result.notes}",
    )

    # e) 崩溃未复现（adapter 已"修好"）：记录声明保留为未复现，退出码 1
    result = replay(HealthyAdapter(), record, groups=detectors.ALL_GROUPS)
    unreproduced = [f for f in result.findings if f.bucket == BUCKET_NOT_REPRODUCED]
    runner.check(
        "P1-3e 崩溃未复现：not_reproduced + 备注 + 退出码 1",
        result.status == REPLAY_OK
        and len(unreproduced) == 1
        and any("未" in note for note in result.notes)
        and exit_code_for(result) == 1,
        f"status={result.status} not_reproduced={len(unreproduced)}",
    )

    # f) reset / get_state / get_legal_actions 三类边界崩溃
    for label, adapter, want_frame, want_op in (
        ("reset", BoomResetAdapter(), 0, "reset"),
        ("get_state", BoomGetStateAdapter(), 0, "get_state"),
        ("legal", BoomLegalAdapter(2), 2, "get_legal_actions"),
    ):
        run = Agent(adapter, max_steps=10).run(7)
        ok_run = (
            run.status == STATUS_CRASH
            and run.crash is not None
            and run.crash["frame"] == want_frame
            and run.crash["attempted_action"] is None
            and run.crash.get("operation") == want_op
        )
        result = replay(type(adapter)(), run.to_record(), groups=detectors.ALL_GROUPS)
        reproduced = [
            f for f in result.findings
            if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
        ]
        runner.check(
            f"P1-3f {label} 崩溃：frame={want_frame} 采集 + 同帧复现 + 无额外缺陷 + 退出码 0",
            ok_run
            and result.status == REPLAY_OK
            and len(reproduced) == 1
            and len(result.findings) == 1
            and exit_code_for(result) == 0,
            f"run={run.status} crash_frame={run.crash['frame'] if run.crash else '-'}"
            f" replay={result.status} reproduced={len(reproduced)}"
            f" total_findings={len(result.findings)} exit={exit_code_for(result)}",
        )


# ---------------------------------------------------------------------------
# P2-1：done 之后不得再读 legal
# ---------------------------------------------------------------------------
def case_p2_1(runner: Runner) -> None:
    run = Agent(DoneEarlyAdapter(), max_steps=10).run(3)
    result = replay(DoneEarlyAdapter(), run.to_record(), groups=detectors.ALL_GROUPS)
    runner.check(
        "P2-1a 0 步即通关且 done 后 legal 抛异常：回放不误判 crash",
        run.status == STATUS_SOLVED
        and run.actions == []
        and result.status == REPLAY_OK
        and not result.findings,
        f"run={run.status} replay={result.status}",
    )

    run = Agent(DoneAfterOneAdapter(), max_steps=10).run(3)
    result = replay(DoneAfterOneAdapter(), run.to_record(), groups=detectors.ALL_GROUPS)
    runner.check(
        "P2-1b 动作后通关且 done 后 legal 抛异常：回放不误判 crash",
        run.status == STATUS_SOLVED
        and len(run.actions) == 1
        and result.status == REPLAY_OK
        and not result.findings,
        f"run={run.status} replay={result.status}",
    )


# ---------------------------------------------------------------------------
# P2-2：推箱子玩家/箱子不能离开地图
# ---------------------------------------------------------------------------
def case_p2_2(runner: Runner) -> None:
    player_levels = {
        "UP": ["@ $.", "#  #"],
        "DOWN": ["#  #", "@ $."],
        "LEFT": ["@ $.", "#  #"],
        "RIGHT": [". $ @", "#####"],
    }
    for action, level in player_levels.items():
        game = SokobanGame(level)
        state0 = game.get_state()
        legal = game.get_legal_actions()
        state1, info = game.step(action)
        pos = tuple(state1["raw"]["player_pos"])
        height, width = state1["raw"]["height"], state1["raw"]["width"]
        runner.check(
            f"P2-2 玩家 {action} 出界被挡",
            action not in legal
            and info["moved"] is False
            and 0 <= pos[0] < height
            and 0 <= pos[1] < width
            and pos == tuple(state0["raw"]["player_pos"]),
            f"legal={action in legal} moved={info['moved']} pos={pos}",
        )

    box_levels = {
        "UP": [" $.@", "#  #"],
        "DOWN": ["#  #", " $.@"],
        "LEFT": ["$@."],
        "RIGHT": [".@$"],
    }
    for action, level in box_levels.items():
        game = SokobanGame(level)
        state1, info = game.step(action)
        height, width = state1["raw"]["height"], state1["raw"]["width"]
        boxes = [tuple(b) for b in state1["raw"]["boxes"]]
        runner.check(
            f"P2-2 箱子 {action} 被推出地图被挡",
            info["moved"] is False
            and info["pushed"] is False
            and all(0 <= r < height and 0 <= c < width for r, c in boxes),
            f"moved={info['moved']} pushed={info['pushed']} boxes={boxes}",
        )

    # 开放关卡能力保留：无围墙的自定义关卡照常工作（只是不能走出地图）。
    # 注意关卡必须有足够行数：1 行关卡的 UP/DOWN 本来就出界，不能算合法。
    game = SokobanGame(["    ", "@ $.", "    "])
    legal = game.get_legal_actions()
    runner.check(
        "P2-2 开放关卡能力保留：合法动作不含出界方向但关卡可用",
        "UP" in legal and "DOWN" in legal and "LEFT" not in legal and "RIGHT" in legal,
        f"legal={legal}",
    )


# ---------------------------------------------------------------------------
# P3-1：非法 --max-steps 不产生裸 traceback
# ---------------------------------------------------------------------------
def case_p3_1(runner: Runner) -> None:
    for bad in ("-1", "abc"):
        code = None
        try:
            hosts.main(["--host", "guess", "--max-steps", bad])
        except SystemExit as exc:
            code = exc.code
        runner.check(
            f"P3-1 --max-steps {bad!r}：argparse 层拒绝且退出码 2（无裸 traceback）",
            code == 2,
            f"exit={code}",
        )


# ---------------------------------------------------------------------------
# 阶段 D：唯一临时文件 / 先校验后落盘 / strict / max_steps 语义
# ---------------------------------------------------------------------------
def case_phase_d(runner: Runner, sokoban_record: dict) -> None:
    # 风险 1：并发写同一路径不互踩、成功后无 *.tmp 残留
    with work_tmp() as tmp:
        target = Path(tmp) / "concurrent.json"
        errors: list[Exception] = []

        def writer(index: int) -> None:
            try:
                save_record({"writer": index, "pad": "x" * 200}, target)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        residue = list(Path(tmp).glob("*.tmp"))
        try:
            final = json.loads(target.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            final = None
        runner.check(
            "风险1 并发 save_record：无互踩、无 *.tmp 残留、产物可解析",
            not errors and not residue and isinstance(final, dict) and "writer" in final,
            f"errors={len(errors)} residue={len(residue)} final_writer={final and final.get('writer')}",
        )

    # 风险 1（失败路径）：不可序列化对象不产生残留、不破坏原文件
    with work_tmp() as tmp:
        target = Path(tmp) / "keep.json"
        target.write_text("SENTINEL", encoding="utf-8")
        failed = False
        try:
            save_record({"bad": object()}, target)
        except ValueError:
            failed = True
        residue = list(Path(tmp).glob("*.tmp"))
        runner.check(
            "风险1 save_record 失败路径：ValueError、无残留、原文件不破损",
            failed and not residue and target.read_text(encoding="utf-8") == "SENTINEL",
            f"failed={failed} residue={len(residue)}",
        )

    # 风险 2：先校验后落盘——回放不 ok 时正式记录不被覆盖，另存 *_suspect
    with work_tmp() as tmp:
        formal = Path(tmp) / "fake_demo.json"
        formal.write_text("{\"sentinel\": true}\n", encoding="utf-8")
        hosts.HOSTS["fake"] = hosts.HostSpec(
            name="fake",
            description="回归测试宿主",
            make_adapter=FlakyAdapter,
            groups=(detectors.GROUP_GENERIC,),
            record=formal,
            report=Path(tmp) / "fake_report.json",
        )
        try:
            rc = hosts.main(["--host", "fake", "--seed", "1"])
        finally:
            hosts.HOSTS.pop("fake", None)
        suspect = Path(tmp) / "fake_demo_suspect.json"
        sentinel_intact = (
            json.loads(formal.read_text(encoding="utf-8")) == {"sentinel": True}
        )
        runner.check(
            "风险2 先校验后落盘：坏局另存 suspect，正式记录不被覆盖，退出码 1",
            rc == 1 and sentinel_intact and suspect.exists(),
            f"rc={rc} sentinel_intact={sentinel_intact} suspect_exists={suspect.exists()}",
        )

    # 风险 3 + 风险 5：max_steps=0 的初始死局标 max_steps（语义固化）；
    # 该记录回放产生 new 缺陷，非 strict 退出码 0、strict 退出码 1
    dead_run = Agent(DeadEndAdapter(), max_steps=0).run(7)
    dead_result = replay(
        DeadEndAdapter(), dead_run.to_record(), groups=detectors.ALL_GROUPS
    )
    runner.check(
        "风险3/5 max_steps=0 死局标 max_steps；strict 下 new>0 退出码 1",
        dead_run.status == STATUS_MAX_STEPS
        and dead_result.status == REPLAY_OK
        and dead_result.counts()["new"] == 1
        and exit_code_for(dead_result) == 0
        and exit_code_for(dead_result, strict=True) == 1,
        f"run={dead_run.status} new={dead_result.counts()['new']}",
    )


# ---------------------------------------------------------------------------
# 评审四.3：推箱子检测覆盖扩展（墙内玩家/重叠/墙目标越界/配平/角落死局）
# ---------------------------------------------------------------------------
def case_detector_coverage(runner: Runner, sokoban_record: dict) -> None:
    # a) 玩家在墙内：篡改真实记录 -> 离线命中、回放未复现、退出码 1
    rec = copy.deepcopy(sokoban_record)
    rec["states"][5]["raw"]["player_pos"] = [0, 0]  # 默认关卡 (0,0) 是墙
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    hits = [
        f for f in result.findings
        if f.bucket == BUCKET_NOT_REPRODUCED
        and f.defect.type == detectors.TYPE_SOKOBAN_PLAYER_IN_WALL
    ]
    runner.check(
        "覆盖 玩家在墙内：离线命中、回放未复现、退出码 1",
        len(hits) == 1
        and hits[0].defect.step == 6
        and result.status != REPLAY_OK
        and exit_code_for(result) == 1,
        f"status={result.status} hits={len(hits)}",
    )

    # b) 玩家与箱子重叠
    rec = copy.deepcopy(sokoban_record)
    rec["states"][5]["raw"]["player_pos"] = list(rec["states"][5]["raw"]["boxes"][0])
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    hits = [
        f for f in result.findings
        if f.bucket == BUCKET_NOT_REPRODUCED
        and f.defect.type == detectors.TYPE_SOKOBAN_PLAYER_BOX_OVERLAP
    ]
    runner.check(
        "覆盖 玩家与箱子重叠：离线命中、回放未复现、退出码 1",
        len(hits) == 1 and result.status != REPLAY_OK and exit_code_for(result) == 1,
        f"status={result.status} hits={len(hits)}",
    )

    # c) 墙/目标越界（玩家/箱子越界原有覆盖，这里只补墙和目标）
    rec = copy.deepcopy(sokoban_record)
    rec["states"][5]["raw"]["walls"].append([99, 99])
    rec["states"][5]["raw"]["goals"][0] = [-1, 0]
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    hits = [
        d for d in result.offline_defects
        if d.type == detectors.TYPE_SOKOBAN_OUT_OF_BOUNDS and d.step == 6
    ]
    runner.check(
        "覆盖 墙/目标越界：一条 out_of_bounds 同时报 wall 和 goal",
        len(hits) == 1
        and "wall (99, 99)" in hits[0].detail
        and "goal (-1, 0)" in hits[0].detail
        and exit_code_for(result) == 1,
        f"hits={len(hits)} detail={hits[0].detail if hits else '-'}",
    )

    # d) 箱子与目标不配平：初始帧就损坏（没有上一帧可比）也能发现
    rec = copy.deepcopy(sokoban_record)
    rec["initial_state"]["raw"]["goals"].append([1, 1])
    result = replay(SokobanAdapter(), rec, groups=detectors.ALL_GROUPS)
    hits = [
        f for f in result.findings
        if f.bucket == BUCKET_NOT_REPRODUCED
        and f.defect.type == detectors.TYPE_SOKOBAN_BOX_GOAL_MISMATCH
    ]
    runner.check(
        "覆盖 初始帧箱子/目标不配平：第 0 帧命中、退出码 1",
        len(hits) == 1 and hits[0].defect.step == 0 and exit_code_for(result) == 1,
        f"status={result.status} hits={len(hits)}",
    )

    # e) 角落死局端到端：脚本策略把箱子推进直角，两遍都检出 -> reproduced
    level = [
        "######",
        "#.   #",
        "# @$ #",
        "#    #",
        "######",
    ]

    class _ScriptedPolicy:
        name = "scripted"

        def __init__(self) -> None:
            self._actions = ["RIGHT", "DOWN", "RIGHT", "UP"]

        def choose(self, state: dict, legal: list) -> str:
            return self._actions.pop(0)

    run = Agent(
        SokobanAdapter(SokobanGame(level)),
        max_steps=4,
        policy_factory=lambda seed: _ScriptedPolicy(),
    ).run(7)
    result = replay(
        SokobanAdapter(SokobanGame(level)), run.to_record(), groups=detectors.ALL_GROUPS
    )
    reproduced = [
        f for f in result.findings
        if f.bucket == BUCKET_REPRODUCED
        and f.defect.type == detectors.TYPE_SOKOBAN_CORNER_DEADLOCK
    ]
    runner.check(
        "覆盖 角落死局：真实推箱入角，两遍同帧复现（reproduced）",
        run.status == STATUS_MAX_STEPS
        and result.status == REPLAY_OK
        and len(reproduced) == 1
        and reproduced[0].defect.step == 4
        and exit_code_for(result) == 0,
        f"run={run.status} replay={result.status} reproduced={len(reproduced)}",
    )


# ---------------------------------------------------------------------------
# 兜底回归：真实记录不得被新校验误伤
# ---------------------------------------------------------------------------
def case_no_false_positive(runner: Runner, sokoban_record: dict) -> None:
    result = replay(SokobanAdapter(), sokoban_record, groups=detectors.ALL_GROUPS)
    runner.check(
        "兜底 真实 max_steps 记录：回放 ok、无 findings、无 meta/info 不一致",
        result.status == REPLAY_OK
        and not result.findings
        and not result.mismatches
        and not result.info_mismatches
        and not result.meta_mismatches,
        f"status={result.status} findings={len(result.findings)}"
        f" meta_mismatches={len(result.meta_mismatches)}",
    )
    conclusion = next(
        line
        for line in format_text(result, sokoban_record).splitlines()
        if line.startswith("结论")
    )
    runner.check(
        "文案 OK 且 0 findings：结论仍是「未发现缺陷，无可复现项」",
        "未发现缺陷，无可复现项" in conclusion,
        conclusion,
    )

    solved_record = Agent(SokobanAdapter(), max_steps=200).run(7).to_record()
    if solved_record["meta"]["status"] == STATUS_SOLVED:
        result = replay(SokobanAdapter(), solved_record, groups=detectors.ALL_GROUPS)
        runner.check(
            "兜底 真实 solved 记录：回放 ok、meta 自洽",
            result.status == REPLAY_OK and not result.meta_mismatches,
            f"status={result.status}",
        )
    else:
        runner.check(
            "兜底 真实 solved 记录：seed=7 未通关，跳过（非缺陷）",
            True,
            f"actual={solved_record['meta']['status']}",
        )


# ---------------------------------------------------------------------------
# 第二轮复审残留问题回归（R-P1-1 ~ R-P2-1）
# ---------------------------------------------------------------------------
def case_residual(runner: Runner) -> None:
    # R-P1-1: 0 步 deadlock 伪造成 max_steps：必须 meta_mismatch、退出 1
    dead_run = Agent(DeadEndAdapter(), max_steps=200).run(7)
    rec = dead_run.to_record()
    rec["meta"]["status"] = "max_steps"
    result = replay(DeadEndAdapter(), rec, groups=detectors.ALL_GROUPS)
    runner.check(
        "R-P1-1a 0 步 deadlock 伪造 max_steps：meta_mismatch + 退出 1",
        result.status == REPLAY_META_MISMATCH
        and any(
            m["field"] == "meta.status" and m["problem"] == "observed_mismatch"
            for m in result.meta_mismatches
        )
        and exit_code_for(result) == 1,
        f"status={result.status} meta_mismatches={result.meta_mismatches}",
    )

    # R-P1-1: 0 步 max_steps 伪造成 deadlock：必须检测到 meta 不一致
    # （回放 legal=[] 确实检出死局是正确行为，但伪造的 meta.status 必须被揭穿）
    dead_run0 = Agent(DeadEndAdapter(), max_steps=0).run(7)
    rec0 = dead_run0.to_record()
    rec0["meta"]["status"] = "deadlock"
    result0 = replay(DeadEndAdapter(), rec0, groups=detectors.ALL_GROUPS)
    runner.check(
        "R-P1-1b 0 步 max_steps 伪造 deadlock：meta_mismatch + 退出 1",
        result0.status == REPLAY_META_MISMATCH
        and any(
            m["field"] == "meta.status" and m["problem"] == "observed_mismatch"
            for m in result0.meta_mismatches
        )
        and exit_code_for(result0) == 1,
        f"status={result0.status} meta_mismatches={result0.meta_mismatches}",
    )

    # R-P1-3: max_steps bool 类型必须非 OK
    rec_bool = Agent(HealthyAdapter(), max_steps=10).run(7).to_record()
    rec_bool["meta"]["max_steps"] = True
    result_bool = replay(HealthyAdapter(), rec_bool, groups=detectors.ALL_GROUPS)
    runner.check(
        "R-P1-3 max_steps 为 bool：报 not_int 且非 OK",
        any(
            m["field"] == "meta.max_steps" and m["problem"] == "not_int"
            for m in result_bool.meta_mismatches
        )
        and result_bool.status != REPLAY_OK,
        f"status={result_bool.status}",
    )

    # R-P1-2: reset 记录 + get_state 同类异常回放：不得 reproduced
    reset_run = Agent(BoomResetAdapter(), max_steps=10).run(7)
    reset_rec = reset_run.to_record()

    class _GetStateSameError:
        def reset(self, seed=0):
            return {"step_count": 0, "done": False, "raw": {}}
        def get_state(self):
            raise RuntimeError("reset boom")
        def get_legal_actions(self):
            return []
        def step(self, action):
            raise AssertionError("不应 step")

    result_cross = replay(_GetStateSameError(), reset_rec, groups=detectors.ALL_GROUPS)
    reproduced_cross = [
        f for f in result_cross.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
    ]
    runner.check(
        "R-P1-2a reset 记录 + get_state 同类异常：不得 reproduced",
        not reproduced_cross,
        f"status={result_cross.status} reproduced={len(reproduced_cross)}",
    )

    # R-P1-2: reset 记录 + legal 同类异常回放：不得 reproduced
    class _LegalSameError:
        def reset(self, seed=0):
            return self.get_state()
        def get_state(self):
            return {"step_count": 0, "done": False, "raw": {}}
        def get_legal_actions(self):
            raise RuntimeError("reset boom")
        def step(self, action):
            raise AssertionError("不应 step")

    result_cross2 = replay(_LegalSameError(), reset_rec, groups=detectors.ALL_GROUPS)
    reproduced_cross2 = [
        f for f in result_cross2.findings
        if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
    ]
    runner.check(
        "R-P1-2b reset 记录 + legal 同类异常：不得 reproduced",
        not reproduced_cross2,
        f"status={result_cross2.status} reproduced={len(reproduced_cross2)}",
    )

    # R-P1-4: reset/get_state crash 的 position_ok 不得伪造为 True
    for label, adapter_cls in (
        ("reset", BoomResetAdapter),
        ("get_state", BoomGetStateAdapter),
    ):
        run = Agent(adapter_cls(), max_steps=10).run(7)
        result = replay(adapter_cls(), run.to_record(), groups=detectors.ALL_GROUPS)
        crash_findings = [
            f for f in result.findings
            if f.bucket == BUCKET_REPRODUCED and f.defect.type == TYPE_ADAPTER_CRASH
        ]
        runner.check(
            f"R-P1-4 {label} crash：position_ok=None（无状态帧）",
            len(crash_findings) == 1
            and crash_findings[0].position_ok is None
            and len(result.findings) == 1
            and exit_code_for(result) == 0,
            f"position_ok={crash_findings[0].position_ok if crash_findings else '-'}"
            f" findings={len(result.findings)} exit={exit_code_for(result)}",
        )

    # 审计补漏 1：reset/get_state 崩溃记录用"已修好"的 adapter 回放，
    # initial_state={} 占位符不得制造假的帧 0 状态不一致（退出码仍由未复现决定）。
    for label, adapter_cls in (
        ("reset", BoomResetAdapter),
        ("get_state", BoomGetStateAdapter),
    ):
        rec = Agent(adapter_cls(), max_steps=10).run(7).to_record()
        result = replay(HealthyAdapter(), rec, groups=detectors.ALL_GROUPS)
        runner.check(
            f"审计 {label} 崩溃+已修好 adapter：无假帧 0 mismatch、未复现、退出 1",
            result.mismatches == []
            and len(result.findings) == 1
            and result.findings[0].bucket == BUCKET_NOT_REPRODUCED
            and exit_code_for(result) == 1,
            f"status={result.status} mismatches={result.mismatches}"
            f" findings={len(result.findings)}",
        )

    # 审计补漏 2：meta.crash.operation 必须被结构校验（缺失/非法/与帧不自洽）。
    step_rec = Agent(BoomStepAdapter(3), max_steps=10).run(7).to_record()
    for label, mutate, problem in (
        ("缺失", lambda c: c.pop("operation", None), "bad_operation"),
        ("非法枚举", lambda c: c.update(operation="bogus"), "bad_operation"),
        ("step 崩溃谎称 reset", lambda c: c.update(operation="reset"),
         "operation_frame_mismatch"),
    ):
        rec = copy.deepcopy(step_rec)
        mutate(rec["meta"]["crash"])
        result = replay(BoomStepAdapter(3), rec, groups=detectors.ALL_GROUPS)
        runner.check(
            f"审计 operation {label}：报 {problem} 且非 OK、退出 1",
            any(
                m["field"] == "meta.crash" and m["problem"] == problem
                for m in result.meta_mismatches
            )
            and result.status != REPLAY_OK
            and exit_code_for(result) == 1,
            f"status={result.status} meta_mismatches={result.meta_mismatches}",
        )


def main() -> int:
    print("=== CODE_REVIEW.md 回归测试 ===")
    runner = Runner()
    sokoban_record = make_sokoban_record()

    case_p1_1(runner, sokoban_record)
    case_p1_2(runner, sokoban_record)
    case_p2_3(runner, sokoban_record)
    case_p1_3(runner)
    case_p2_1(runner)
    case_p2_2(runner)
    case_p3_1(runner)
    case_phase_d(runner, sokoban_record)
    case_detector_coverage(runner, sokoban_record)
    case_no_false_positive(runner, sokoban_record)
    case_residual(runner)

    failed = [item for item in runner.results if not item[1]]
    print()
    print(f"共 {len(runner.results)} 条用例，失败 {len(failed)} 条")
    if failed:
        for name, _ok, detail in failed:
            print(f"  FAIL: {name}  {detail}")
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
