"""tests/run_apptest.py — app.py 的可复跑 Streamlit AppTest 回归。

运行：
    uv run python tests/run_apptest.py

覆盖：
- 初始页面无异常；
- guess seed=42 两步入戏、replay ok、报告可序列化且 record.path=None；
- 切换宿主出现 stale 警告；
- sokoban seed=42 / max_steps=200 跑通；
- max_steps=0 边界不崩、产生 new 缺陷；
- 严格模式提示退出码 1；
- 回放选中缺陷：focus 命中、frame=0、到达、状态可信；
- 配置变化后 replay 按钮禁用；
- 注入篡改记录后 mismatch 事实条可见；
- 全程不写 runs/（文件内容哈希不变）。

不依赖 pytest；退出码 0=全过，1=有失败，2=缺少 Streamlit 环境。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

try:
    from streamlit.testing.v1 import AppTest
except ModuleNotFoundError:
    print("需要 Streamlit 测试环境：uv run python tests/run_apptest.py")
    raise SystemExit(2)

import hosts  # noqa: E402
from agent import detectors  # noqa: E402
from agent.replay import (  # noqa: E402
    BUCKET_NEW,
    build_report,
    replay,
)

RUNS_DIR = PROJECT_ROOT / "runs"
APP_PATH = PROJECT_ROOT / "app.py"
FAKE_HOST = "_apptest_dead"


class _DeadEndAdapter:
    """开局即 legal=[]；配合 max_steps=0 产生 new 死局缺陷。"""

    def reset(self, seed: int = 0) -> dict:
        self._seed = seed
        return self.get_state()

    def get_state(self) -> dict:
        return {"step_count": 0, "done": False, "raw": {"seed": self._seed}}

    def get_legal_actions(self) -> list[str]:
        return []

    def step(self, action: str):
        raise AssertionError("死局不应 step")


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


def runs_manifest() -> list[tuple[str, int, str]]:
    entries = []
    for path in sorted(RUNS_DIR.glob("*")):
        if path.is_file():
            data = path.read_bytes()
            entries.append((path.name, len(data), hashlib.sha256(data).hexdigest()))
    return entries


def by_key(elements, key: str):
    for element in elements:
        if getattr(element, "key", None) == key:
            return element
    available = [getattr(element, "key", None) for element in elements]
    raise AssertionError(f"找不到 key={key!r}，现有：{available}")


def text_of(elements) -> str:
    return "\n".join(str(getattr(element, "value", "")) for element in elements)


def select_value(at, key: str, value) -> None:
    by_key(at.selectbox, key).select(value)


def set_number(at, key: str, value: int) -> None:
    by_key(at.number_input, key).set_value(value)


def click(at, key: str) -> None:
    by_key(at.button, key).click()


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    runner = Runner()
    hosts.HOSTS[FAKE_HOST] = hosts.HostSpec(
        name=FAKE_HOST,
        description="AppTest 死局宿主",
        make_adapter=_DeadEndAdapter,
        groups=(detectors.GROUP_GENERIC,),
        record=RUNS_DIR / "_apptest_never.json",
        report=RUNS_DIR / "_apptest_never_report.json",
    )

    before = runs_manifest()
    try:
        at = AppTest.from_file(str(APP_PATH), default_timeout=120)
        at.run()
        runner.check("初始页面无异常", not list(at.exception), str(list(at.exception)))

        # 1) 第二宿主 guess：solved / 2 步
        select_value(at, "host_select", "guess")
        at.run()
        set_number(at, "seed_input", 42)
        set_number(at, "max_steps_input", 200)
        at.run()
        click(at, "run_button")
        at.run()
        run = at.session_state["run"]
        runner.check(
            "guess seed=42：solved + replay ok + 2 步",
            not list(at.exception)
            and run is not None
            and run["record"]["meta"]["status"] == "solved"
            and run["result"].ok
            and len(run["record"]["actions"]) == 2,
            f"status={run and run['record']['meta'].get('status')}",
        )
        runner.check(
            "报告可 JSON 序列化且 record.path=None",
            run is not None
            and run["report"]["record"]["path"] is None
            and bool(json.dumps(run["report"], ensure_ascii=False)),
        )
        runner.check(
            "导出报告按钮出现",
            len(at.get("download_button")) == 1,
            f"download={len(at.get('download_button'))}",
        )

        # 2) 切换宿主 -> stale 警告；再跑 sokoban
        select_value(at, "host_select", "sokoban")
        at.run()
        runner.check(
            "切换宿主后出现 stale 警告",
            "配置已改" in text_of(at.warning),
            text_of(at.warning)[:120],
        )
        set_number(at, "seed_input", 42)
        set_number(at, "max_steps_input", 200)
        at.run()
        click(at, "run_button")
        at.run()
        run = at.session_state["run"]
        runner.check(
            "sokoban seed=42 / 200 步：无异常且步数一致",
            not list(at.exception)
            and run is not None
            and run["config"]["host"] == "sokoban"
            and len(run["record"]["actions"]) == 200,
            f"steps={run and len(run['record']['actions'])}",
        )

        # 3) max_steps=0 + 假死局宿主：new 缺陷 / strict / 回放聚焦
        select_value(at, "host_select", FAKE_HOST)
        set_number(at, "max_steps_input", 0)
        at.run()
        click(at, "run_button")
        at.run()
        run = at.session_state["run"]
        runner.check(
            "max_steps=0 边界：页面不崩、状态 max_steps、0 动作",
            not list(at.exception)
            and run is not None
            and run["record"]["meta"]["status"] == "max_steps"
            and len(run["record"]["actions"]) == 0,
            f"status={run and run['record']['meta'].get('status')}",
        )
        runner.check(
            "max_steps=0 产生 new 缺陷",
            run is not None
            and any(finding.bucket == BUCKET_NEW for finding in run["findings"]),
            f"findings={run and len(run['findings'])}",
        )

        by_key(at.checkbox, "strict_toggle").set_value(True)
        at.run()
        runner.check(
            "严格模式提示退出码 1",
            "退出码为 1" in text_of(at.warning),
            text_of(at.warning)[:160],
        )

        click(at, f"replay_button_{run['run_id']}")
        at.run()
        focus = at.session_state["focus"]
        replay_result = focus["replay"] if focus else None
        runner.check(
            "回放选中缺陷：focus 命中、frame=0、到达且状态可信",
            not list(at.exception)
            and replay_result is not None
            and replay_result.focus is not None
            and replay_result.frame == 0
            and replay_result.reached is True
            and replay_result.state_trusted is True,
            f"focus={bool(replay_result and replay_result.focus)} "
            f"reached={replay_result and replay_result.reached}",
        )
        runner.check(
            "回放面板文案可见",
            "选中缺陷的回放结论" in text_of(at.subheader),
            text_of(at.subheader)[:160],
        )

        # 4) 配置变化后 replay 禁用
        select_value(at, "host_select", "guess")
        at.run()
        disabled = by_key(at.button, f"replay_button_{run['run_id']}").disabled
        runner.check(
            "配置变化：replay 禁用 + stale 警告",
            bool(disabled) and "配置已改" in text_of(at.warning),
            f"disabled={disabled}",
        )

        # 5) 注入篡改记录：mismatch 事实条必须可见
        base_record, _, _ = hosts.run_and_replay("sokoban", 42, 200)
        tampered = json.loads(json.dumps(base_record))
        tampered["states"][5]["done"] = not bool(tampered["states"][5].get("done"))
        mismatch_result = replay(
            hosts.HOSTS["sokoban"].make_adapter(),
            tampered,
            groups=detectors.ALL_GROUPS,
        )
        at.session_state["run"] = {
            "run_id": 999,
            "config": {
                "host": "sokoban",
                "seed": 42,
                "max_steps": 200,
                "planner": "默认确定性随机",
            },
            "record": tampered,
            "result": mismatch_result,
            "report": build_report(mismatch_result, tampered, record_path=None),
            "findings": list(mismatch_result.findings),
        }
        at.run()
        runner.check(
            "篡改记录：mismatch 事实条可见、页面无异常",
            not list(at.exception) and "不一致" in text_of(at.error),
            text_of(at.error)[:160],
        )

        after = runs_manifest()
        runner.check(
            "AppTest 全程零写盘（runs/ 文件内容哈希不变）",
            before == after,
            f"changed={before != after}",
        )
    finally:
        hosts.HOSTS.pop(FAKE_HOST, None)

    return runner.finish()


if __name__ == "__main__":
    raise SystemExit(main())
