"""scripts/verify.py — 一键验证（跨平台，无 pytest 依赖）。

默认零写盘，依次运行：
  1. 语法检查（ast.parse 扫描 app.py / hosts.py / agent / game / tests / scripts）
  2. python -m agent.detectors
  3. python -m agent.replay --self-test
  4. python -m hosts --self-test
  5. python tests/run_regression.py
  6. python tests/run_error_replay.py
  7. python tests/run_apptest.py（当前解释器无 streamlit 时 SKIP）

规范调用：
    uv run python scripts/verify.py

选项：
    --require-apptest  AppTest 缺失时判失败（默认 SKIP）
    --include-demo     额外跑会重写 runs/ 的演示入口（默认不做）
    --verbose          打印每个子步骤完整输出（默认只打印失败尾部）
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
RUNS_DIR = ROOT / "runs"
SCAN_TARGETS = ("app.py", "hosts.py", "agent", "game", "tests", "scripts")


def iter_python_files():
    for name in SCAN_TARGETS:
        target = ROOT / name
        if target.is_file() and target.suffix == ".py":
            yield target
        elif target.is_dir():
            for path in sorted(target.rglob("*.py")):
                if "__pycache__" in path.parts or ".venv" in path.parts:
                    continue
                yield path


def syntax_check() -> list[str]:
    failures: list[str] = []
    for path in iter_python_files():
        try:
            source = path.read_text(encoding="utf-8")
            ast.parse(source, filename=str(path))
        except (SyntaxError, UnicodeDecodeError, OSError) as exc:
            failures.append(f"{path.relative_to(ROOT)}: {type(exc).__name__}: {exc}")
    return failures


def runs_manifest() -> list[tuple[str, int, str]]:
    entries: list[tuple[str, int, str]] = []
    if not RUNS_DIR.is_dir():
        return entries
    for path in sorted(RUNS_DIR.glob("*")):
        if path.is_file():
            data = path.read_bytes()
            entries.append((path.name, len(data), hashlib.sha256(data).hexdigest()))
    return entries


def streamlit_available() -> bool:
    try:
        return importlib.util.find_spec("streamlit") is not None
    except (ImportError, ValueError):
        return False


def run_command(
    label: str,
    argv: list[str],
    env: dict[str, str],
    verbose: bool,
) -> tuple[str, str]:
    print()
    print(f"--- {label} ---")
    print("$ " + " ".join(argv))
    try:
        completed = subprocess.run(
            argv,
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        print(f"[FAIL] {label}  (无法启动: {exc})")
        return "FAIL", f"无法启动: {exc}"

    output = (completed.stdout or "") + (completed.stderr or "")
    lines = output.strip().splitlines()
    if verbose:
        if lines:
            print("\n".join(lines))
    elif completed.returncode != 0 and lines:
        print("\n".join(lines[-40:]))

    if completed.returncode == 0:
        print(f"[PASS] {label}")
        return "PASS", ""
    print(f"[FAIL] {label}  (exit={completed.returncode})")
    return "FAIL", f"exit={completed.returncode}"


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError):
        pass

    parser = argparse.ArgumentParser(
        prog="python scripts/verify.py",
        description="AutoPlay Agent 一键验证（默认零写盘）。",
    )
    parser.add_argument(
        "--require-apptest",
        action="store_true",
        help="当前解释器没有 streamlit 时，AppTest 缺失判失败而不是 SKIP",
    )
    parser.add_argument(
        "--include-demo",
        action="store_true",
        help="额外运行会重写 runs/ 的演示入口（agent.core / hosts guess）",
    )
    parser.add_argument("--verbose", action="store_true", help="打印子步骤完整输出")
    args = parser.parse_args(argv)

    os.chdir(ROOT)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    results: list[tuple[str, str, str]] = []

    print("=" * 72)
    print("AutoPlay Agent 一键验证")
    print(f"解释器: {PY}")
    print(f"项目根: {ROOT}")
    print("=" * 72)

    syntax_failures = syntax_check()
    if syntax_failures:
        print("[FAIL] syntax")
        for failure in syntax_failures[:10]:
            print(f"  - {failure}")
        results.append(("syntax", "FAIL", f"{len(syntax_failures)} 个文件语法错误"))
    else:
        print("[PASS] syntax")
        results.append(("syntax", "PASS", ""))

    steps: list[tuple[str, list[str]]] = [
        ("agent.detectors", [PY, "-m", "agent.detectors"]),
        ("agent.replay --self-test", [PY, "-m", "agent.replay", "--self-test"]),
        ("hosts --self-test", [PY, "-m", "hosts", "--self-test"]),
        ("tests/run_regression.py", [PY, "tests/run_regression.py"]),
        ("tests/run_error_replay.py", [PY, "tests/run_error_replay.py"]),
    ]

    if streamlit_available():
        steps.append(("tests/run_apptest.py", [PY, "tests/run_apptest.py"]))
    elif args.require_apptest:
        results.append(("tests/run_apptest.py", "FAIL", "streamlit 不可用；请用 uv run"))
        print()
        print("[FAIL] tests/run_apptest.py  (streamlit 不可用；请用 uv run 运行本脚本)")
    else:
        results.append(
            ("tests/run_apptest.py", "SKIP", "当前解释器没有 streamlit；uv run 可覆盖")
        )
        print()
        print("[SKIP] tests/run_apptest.py  (当前解释器没有 streamlit；uv run 可覆盖)")

    if args.include_demo:
        steps.extend(
            [
                ("agent.core demo", [PY, "-m", "agent.core"]),
                ("hosts guess demo", [PY, "-m", "hosts", "--host", "guess", "--seed", "42"]),
            ]
        )

    before = runs_manifest()
    for label, command in steps:
        status, detail = run_command(label, command, env, args.verbose)
        results.append((label, status, detail))
    after = runs_manifest()

    if args.include_demo:
        results.append(("runs/ 零写盘", "SKIP", "--include-demo 会重写演示产物"))
        print()
        print("[SKIP] runs/ 零写盘  (--include-demo 会重写演示产物)")
    elif before == after:
        results.append(("runs/ 零写盘", "PASS", ""))
        print()
        print("[PASS] runs/ 零写盘")
    else:
        results.append(("runs/ 零写盘", "FAIL", "runs/ 文件内容发生变化"))
        print()
        print("[FAIL] runs/ 零写盘  (runs/ 文件内容发生变化)")

    passed = sum(1 for _label, status, _detail in results if status == "PASS")
    failed = [item for item in results if item[1] == "FAIL"]
    skipped = sum(1 for _label, status, _detail in results if status == "SKIP")

    print()
    print("=" * 72)
    print("结果汇总")
    print("=" * 72)
    for label, status, detail in results:
        suffix = f"  {detail}" if detail else ""
        print(f"[{status:<4}] {label}{suffix}")
    print()
    print(f"通过 {passed} · 失败 {len(failed)} · 跳过 {skipped}")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
