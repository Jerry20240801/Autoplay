"""tests/run_error_replay.py — sokoban error 级缺陷的可复跑回放用例。

背景：第5步曾用内存临时脚本验证 "corner_deadlock（error 级）可回放"，
但临时脚本不可复核。本文件把该场景固化：

- 自定义推箱子关卡：箱子在死角、目标在别处 -> sokoban.corner_deadlock；
- hosts.run_and_replay 跑一局并回放；
- hosts.replay_finding 聚焦该 error 级缺陷，断言 reproduced / reached / trusted；
- 全程不写 runs/（文件内容哈希前后一致）。

运行：
    python tests/run_error_replay.py
    uv run python tests/run_error_replay.py
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import hosts  # noqa: E402
from agent import detectors  # noqa: E402
from game.sokoban import SokobanAdapter, SokobanGame  # noqa: E402

RUNS_DIR = PROJECT_ROOT / "runs"
HOST_NAME = "_error_replay_fixture"

# 箱子在 (1,1) 死角，目标在 (2,3)；封闭边界，箱子/目标配平。
LEVEL = [
    "#####",
    "#$  #",
    "# @.#",
    "#####",
]


def make_adapter() -> SokobanAdapter:
    return SokobanAdapter(SokobanGame(LEVEL))


def runs_manifest() -> list[tuple[str, int, str]]:
    entries = []
    for path in sorted(RUNS_DIR.glob("*")):
        if path.is_file():
            data = path.read_bytes()
            entries.append((path.name, len(data), hashlib.sha256(data).hexdigest()))
    return entries


class Runner:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        self.results.append((label, bool(ok), detail))
        suffix = f"  {detail}" if detail else ""
        print(f"[{'PASS' if ok else 'FAIL'}] {label}{suffix}")

    def finish(self) -> int:
        failed = [item for item in self.results if not item[1]]
        print()
        print(f"共 {len(self.results)} 条用例，失败 {len(failed)} 条")
        return 1 if failed else 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    runner = Runner()
    hosts.HOSTS[HOST_NAME] = hosts.HostSpec(
        name=HOST_NAME,
        description="自定义角死局 error 级回放用例",
        make_adapter=make_adapter,
        groups=detectors.ALL_GROUPS,
        record=RUNS_DIR / "_error_replay_never.json",
        report=RUNS_DIR / "_error_replay_never_report.json",
        render_state=None,
    )

    before = runs_manifest()
    try:
        record, result, _report = hosts.run_and_replay(HOST_NAME, 42, 20)
        error_findings = [
            finding
            for finding in result.findings
            if finding.defect.type == detectors.TYPE_SOKOBAN_CORNER_DEADLOCK
            and finding.defect.severity == detectors.SEVERITY_ERROR
        ]
        runner.check(
            "自定义角死局：回放命中 error 级 corner_deadlock",
            result.ok and bool(error_findings),
            f"status={result.status} error_findings={len(error_findings)}",
        )

        target = next(
            (finding for finding in error_findings if finding.defect.step == 0),
            error_findings[0] if error_findings else None,
        )
        focused = hosts.replay_finding(HOST_NAME, record, target) if target else None
        runner.check(
            "replay_finding：error 级缺陷复现、到达该帧、状态可信",
            focused is not None
            and focused.focus is not None
            and focused.focus.bucket == "reproduced"
            and focused.focus.defect.severity == detectors.SEVERITY_ERROR
            and focused.focus.defect.type == detectors.TYPE_SOKOBAN_CORNER_DEADLOCK
            and focused.reached is True
            and focused.state_trusted is True
            and isinstance(focused.state, dict),
            f"bucket={getattr(focused.focus, 'bucket', None) if focused else None} "
            f"reached={focused.reached if focused else None} "
            f"trusted={focused.state_trusted if focused else None}",
        )

        after = runs_manifest()
        runner.check(
            "全程零写盘（runs/ 文件内容哈希不变）",
            before == after,
            f"changed={before != after}",
        )
    finally:
        hosts.HOSTS.pop(HOST_NAME, None)

    return runner.finish()


if __name__ == "__main__":
    raise SystemExit(main())
