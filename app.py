"""app.py — AutoPlay 缺陷证据工作台（Streamlit 薄 UI）。

职责边界（第 5 步约束）
----------------------
- 只调 hosts 的 3 个内存入口：run_and_replay / replay_finding / render_state_text；
  另借用 agent.replay 的纯展示 helper（format_text / exit_code_for / BUCKET_* 常量），
  不重做任何判断或复现逻辑；不 import game/，不按宿主名写 if 分支。
- 只有按钮事件才执行 Agent；渲染、选择、导出只读 session_state 里的产物。
- 不做状态判断、缺陷复现、退出码逻辑；这些全部来自 agent.replay。
- 产物只存在内存，不写 runs/ 下的正式记录。

启动：uv run streamlit run app.py
"""

from __future__ import annotations

import html
import json
from functools import partial

import streamlit as st

import hosts
from llm_policy import LLMPlanner
from agent.replay import (
    BUCKET_NEW,
    BUCKET_NOT_REPRODUCED,
    BUCKET_REPRODUCED,
    REPLAY_OK,
    exit_code_for,
    format_text,
)

DEFAULT_SEED = 42
DEFAULT_MAX_STEPS = 200

PLANNERS: dict[str, bool] = {
    "默认确定性随机": False,
    "确定性随机 · 避免连续同动作": True,
}

BUCKET_LABELS = {
    BUCKET_REPRODUCED: "已复现",
    BUCKET_NOT_REPRODUCED: "未复现",
    BUCKET_NEW: "新增",
}

POSITION_LABELS = {True: "一致", False: "漂移", None: "未知"}
RUN_WIDGET_PREFIXES = (
    "state_view_",
    "finding_select_",
    "replay_button_",
    "report_download_",
)


STATUS_TONES = {
    "solved": "ok",
    "ok": "ok",
    "max_steps": "warn",
    "extra_actions": "warn",
    "deadlock": "bad",
    "crash": "bad",
    "mismatch": "bad",
    "info_mismatch": "bad",
    "meta_mismatch": "bad",
}


def _status_tone(status: object) -> str:
    return STATUS_TONES.get(str(status), "neutral")


def _clear_run_widgets() -> None:
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(RUN_WIDGET_PREFIXES):
            st.session_state.pop(key, None)


def _write_llm_meta(record: dict, planner: object) -> None:
    """把 LLM 规划器的身份与回退次数写入 record.meta（只写这两个字段）。"""
    meta = record.get("meta")
    if not isinstance(meta, dict):
        meta = {}
        record["meta"] = meta
    meta["policy"] = str(getattr(planner, "name", "llm_api"))
    meta["fallback_count"] = int(getattr(planner, "fallback_count", 0))


def _chips_html(run: dict) -> str:
    config = run["config"]
    result = run["result"]
    raw_meta = run["record"].get("meta")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    chips = [
        ("运行 #%03d" % run["run_id"], "", "neutral"),
        (
            config["host"],
            "seed %s · max_steps %s" % (config["seed"], config["max_steps"]),
            "neutral",
        ),
        ("运行 " + str(meta.get("status")), "", _status_tone(meta.get("status"))),
        ("回放 " + str(result.status), "", _status_tone(result.status)),
    ]
    parts = []
    for label, detail, tone in chips:
        sub = "<span>%s</span>" % html.escape(detail) if detail else ""
        parts.append(
            '<span class="ap-chip %s"><span class="ap-dot %s"></span>'
            "<b>%s</b>%s</span>"
            % (tone, tone, html.escape(str(label)), sub)
        )
    return '<div class="ap-status-row">' + "".join(parts) + "</div>"


def _bucket_label(bucket: str) -> str:
    return BUCKET_LABELS.get(bucket, bucket)


def _position_label(value: object) -> str:
    return POSITION_LABELS.get(value, "未知")


def _state_of(record: dict, index: int) -> dict:
    states = record.get("states")
    if isinstance(states, list) and 0 <= index < len(states) and isinstance(states[index], dict):
        return states[index]
    return {}


def _info_of(record: dict, index: int) -> dict:
    infos = record.get("infos")
    if isinstance(infos, list) and 0 <= index < len(infos) and isinstance(infos[index], dict):
        return infos[index]
    return {}


def _trajectory_rows(record: dict) -> list[dict]:
    actions = record.get("actions") or []
    rows = []
    for index, action in enumerate(actions):
        state = _state_of(record, index)
        info = _info_of(record, index)
        rows.append(
            {
                "帧": index + 1,
                "动作": action,
                "step_count": state.get("step_count"),
                "done": state.get("done"),
                "moved": info.get("moved"),
                "pushed": info.get("pushed"),
            }
        )
    return rows


def _finding_rows(findings: list) -> list[dict]:
    rows = []
    for finding in findings:
        defect = finding.defect
        rows.append(
            {
                "桶": _bucket_label(finding.bucket),
                "类型": defect.type,
                "帧": defect.step,
                "严重级": defect.severity,
                "位置": _position_label(finding.position_ok),
                "说明": defect.detail,
                "未复现原因": finding.reason or "",
            }
        )
    return rows


def _mismatch_bars(result) -> None:
    if result.status != REPLAY_OK:
        st.error(f"回放未通过：{result.status} — {result.error or '无错误详情'}")
    if result.mismatches:
        preview = result.mismatches[:10]
        st.error(f"{len(result.mismatches)} 帧状态与记录不一致（帧号示例：{preview}）")
    if result.info_mismatches:
        st.error(f"{len(result.info_mismatches)} 项 info 投影不一致（action/moved/pushed）")
    if result.meta_mismatches:
        st.error(f"{len(result.meta_mismatches)} 项 meta 元数据不一致")


def _crash_bar(meta: dict) -> None:
    crash = meta.get("crash")
    if meta.get("status") != "crash" or not isinstance(crash, dict):
        return
    st.error(
        "试玩崩溃："
        f"帧 {crash.get('frame')} · 动作 {crash.get('attempted_action')!r} · "
        f"operation={crash.get('operation')} · "
        f"{crash.get('error_type')}: {crash.get('error')}"
    )


def _render_focus(spec, focus: dict | None, run: dict) -> None:
    if not focus or focus.get("run_id") != run["run_id"]:
        return
    replay = focus["replay"]
    st.divider()
    st.subheader("选中缺陷的回放结论")

    if replay.focus is None:
        st.warning(
            "本次回放未出现同身份缺陷：记录可能已被修改，或本次回放未复现该缺陷；"
            "不能确认该缺陷。"
        )
    else:
        bucket = replay.focus.bucket
        message = (
            f"{_bucket_label(bucket)}："
            f"{replay.focus.defect.type} @ step {replay.focus.defect.step}"
        )
        if bucket == BUCKET_REPRODUCED:
            st.success(message)
        elif bucket == BUCKET_NOT_REPRODUCED:
            reason = f"（{replay.focus.reason}）" if replay.focus.reason else ""
            st.warning(message + reason)
        else:
            st.info(message)

    columns = st.columns(4)
    columns[0].metric("回放状态", replay.result.status)
    columns[1].metric("缺陷帧", replay.frame)
    columns[2].metric("到达该帧", "是" if replay.reached else "否")
    columns[3].metric("状态可信", "是" if replay.state_trusted else "否")

    if not replay.state_trusted:
        st.warning(
            "独立重走的参考状态未通过一致性校验（回放非 ok，或存在 state/info mismatch），"
            "不能当作复现证据。"
        )
    if replay.note:
        st.info(replay.note)
    if replay.state is not None:
        st.caption("下方是独立重走的参考状态；只有“状态可信 = 是”时，才可作为同一轨迹的证据。")
        with st.container(key="focus_state"):
            st.code(hosts.render_state_text(spec, replay.state), language=None)
    else:
        st.caption("没有可展示的帧状态（未到达该帧或 Adapter 异常）。")


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="AutoPlay 缺陷证据工作台",
    page_icon=":material/play_circle:",
    layout="wide",
)

st.html("""
<style>
.stApp {
    --ap-accent: #2563eb;
    --ap-canvas: var(--secondary-background-color, #f5f7fb);
    --ap-text: var(--text-color, #1e293b);
    --ap-muted: rgba(120, 132, 150, 0.92);
    --ap-border: rgba(128, 140, 160, 0.26);
    --ap-surface: var(--background-color, #ffffff);
    --ap-terminal: #0f1e33;
    background: var(--ap-canvas);
    color: var(--ap-text);
    font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
}
[data-testid="stMainBlockContainer"] {
    max-width: 1280px;
    padding: 2rem 2.5rem 3rem;
}
h2 { font-size: 1.35rem; letter-spacing: -.02em; }
h3 { font-size: 1.15rem; }
[data-testid="stCaptionContainer"] { color: var(--ap-muted); }
[data-testid="stMetric"] {
    background: var(--ap-surface);
    border: 1px solid var(--ap-border);
    border-radius: 16px;
    padding: 20px 22px;
    min-height: 126px;
}
[data-testid="stMetricLabel"] { color: var(--ap-muted); }
[data-testid="stMetricValue"] {
    font-size: 1.8rem;
    font-weight: 650;
    font-variant-numeric: tabular-nums;
}
[data-testid="stButton"] button,
[data-testid="stDownloadButton"] button {
    min-height: 44px;
    border-radius: 10px;
    font-weight: 600;
    transition: background-color 180ms ease, border-color 180ms ease;
}
[data-testid="stButton"] button[kind="primary"] {
    background: var(--ap-accent);
    border-color: var(--ap-accent);
    color: #fff;
}
[data-testid="stButton"] button[kind="primary"]:hover {
    background: #1d4ed8;
    border-color: #1d4ed8;
}
[data-testid="stButton"] button:disabled {
    opacity: .5;
    cursor: not-allowed;
}
[data-testid="stButton"] button:focus-visible,
[data-testid="stDownloadButton"] button:focus-visible,
[data-baseweb="tab"]:focus-visible {
    outline: 3px solid var(--ap-accent);
    outline-offset: 3px;
}
[data-baseweb="tab-list"] { gap: 24px; border-bottom: 1px solid var(--ap-border); }
[data-baseweb="tab"] {
    min-height: 48px;
    padding: 0 4px 12px;
    font-weight: 600;
}
[data-baseweb="tab"][aria-selected="true"] { color: var(--ap-accent); }
[data-baseweb="tab-highlight"] { background-color: var(--ap-accent); }
[data-testid="stExpander"] { border-radius: 12px; }
[data-testid="stAlert"] { border-radius: 12px; }
[data-testid="stVerticalBlockBorderWrapper"] { border-radius: 16px; }
.st-key-state_panel [data-testid="stCode"],
.st-key-focus_state [data-testid="stCode"] {
    background: var(--ap-terminal);
    border-radius: 12px;
    border: 1px solid #294367;
}
.st-key-state_panel [data-testid="stCode"] pre,
.st-key-focus_state [data-testid="stCode"] pre {
    background: transparent;
    color: #e2ebfa;
    font: 16px/1.65 Consolas, "SFMono-Regular", monospace;
    padding: 24px;
}
.ap-status-row { display: flex; flex-wrap: wrap; gap: 8px; margin: -2px 0 18px; }
.ap-chip {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 6px 11px; border-radius: 999px;
    border: 1px solid var(--ap-border); background: var(--ap-surface);
    color: var(--ap-text); font-size: 13px; line-height: 1.25;
}
.ap-chip b { font-weight: 650; }
.ap-chip span:not(.ap-dot) { color: var(--ap-muted); }
.ap-dot { width: 8px; height: 8px; border-radius: 50%; background: #64748b; flex: 0 0 auto; }
.ap-dot.ok { background: #16a34a; }
.ap-dot.warn { background: #d97706; }
.ap-dot.bad { background: #dc2626; }
.ap-brand { display: flex; align-items: center; gap: 12px; margin-bottom: 24px; }
.ap-logo {
    display: grid; place-items: center; flex-shrink: 0;
    width: 40px; height: 40px; border-radius: 12px;
    background: var(--ap-accent); color: #fff;
}
.ap-brand h1 { font-size: clamp(20px, 2.3vw, 28px); padding: 0 0 4px; letter-spacing: -.03em; }
.ap-brand small { color: var(--ap-muted); font-size: 14px; }
[data-testid="stSidebar"] {
    background: var(--ap-surface);
    border-right: 1px solid var(--ap-border);
}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: .5rem; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {
    color: var(--ap-muted);
    line-height: 1.55;
}
[data-testid="stSidebar"] [data-testid="stCheckbox"] label { min-height: 40px; }
[data-testid="stSidebar"] [data-testid="stButton"] button { margin-top: 2px; }
@media (max-width: 760px) {
    [data-testid="stMainBlockContainer"] { padding: 1.5rem 1rem 2rem; }
    [data-testid="stHorizontalBlock"] { flex-wrap: wrap; }
    [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        min-width: 100%; flex: 1 1 100%;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stMetric"]) > [data-testid="stColumn"] {
        min-width: calc(50% - 1rem); flex: 1 1 calc(50% - 1rem);
    }
    [data-testid="stMetric"] { padding: 16px; min-height: 112px; }
    [data-testid="stMetricValue"] { font-size: 1.5rem; }
    [data-baseweb="tab-list"] { gap: 16px; }
}
@media (prefers-reduced-motion: reduce) {
    [data-testid="stButton"] button,
    [data-testid="stDownloadButton"] button { transition: none; }
}
/* ============================================================
   Design refresh v2
   Source: dsh-ui-ux-pro-max
   - Style: Minimalism & Swiss Style（企业/仪表盘/专业工具）
   - Palette: Analytics Dashboard（Primary #1E40AF / Amber #D97706）
   - Type: Minimal Swiss（Inter / Inter，系统字体回退，不引入网络字体）
   - UX: quick-reference §1-§5（对比度、44px 触控、focus-visible、reduced-motion）
   ============================================================ */
.stApp {
    --ap-accent: #1E40AF;
    --ap-accent-strong: #1E3A8A;
    --ap-accent-text: #1E40AF;
    --ap-accent-soft: rgba(30, 64, 175, .10);
    --ap-muted: rgba(71, 85, 105, .90);
    --ap-muted: color-mix(in srgb, var(--ap-text) 58%, transparent);
    --ap-border: rgba(100, 116, 139, .24);
    --ap-border: color-mix(in srgb, var(--ap-text) 14%, transparent);
    --ap-border-strong: rgba(100, 116, 139, .38);
    --ap-border-strong: color-mix(in srgb, var(--ap-text) 24%, transparent);
    --ap-success: #15803D;
    --ap-warn: #B45309;
    --ap-danger: #B91C1C;
    --ap-terminal: #0B1220;
    --ap-radius-sm: 8px;
    --ap-radius-md: 12px;
    --ap-radius-lg: 16px;
    --ap-shadow-sm: 0 1px 2px rgba(15, 23, 42, .05), 0 1px 3px rgba(15, 23, 42, .06);
    --ap-shadow-md: 0 18px 44px -26px rgba(15, 23, 42, .35);
    --ap-space-1: .25rem;
    --ap-space-2: .5rem;
    --ap-space-3: .75rem;
    --ap-space-4: 1rem;
    --ap-space-5: 1.5rem;
    --ap-space-6: 2rem;
    font-family: "Inter", "Segoe UI Variable", "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    -webkit-font-smoothing: antialiased;
    text-rendering: optimizeLegibility;
}
.stApp h1 {
    font-size: clamp(1.55rem, 2.2vw, 2.05rem);
    font-weight: 750;
    letter-spacing: -.045em;
    line-height: 1.15;
}
.stApp h2 {
    font-size: 1.30rem;
    font-weight: 700;
    letter-spacing: -.03em;
    margin: .25rem 0 .85rem;
}
.stApp h3 {
    font-size: 1.02rem;
    font-weight: 650;
    letter-spacing: -.01em;
}
.stApp p, .stApp li { line-height: 1.65; }
[data-testid="stCaptionContainer"] { line-height: 1.6; }

/* 品牌区：像一张轻量证据卡，而不是孤立的标题 */
.ap-brand {
    display: flex;
    align-items: center;
    gap: 16px;
    padding: 20px 22px;
    margin-bottom: 18px;
    background: var(--ap-surface);
    border: 1px solid var(--ap-border);
    border-left: 4px solid var(--ap-accent);
    border-radius: var(--ap-radius-lg);
    box-shadow: var(--ap-shadow-sm);
}
.ap-brand-copy { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.ap-eyebrow {
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: .16em;
    text-transform: uppercase;
    color: var(--ap-accent-text);
}
.ap-brand h1 { margin: 0; padding: 0; }
.ap-brand small { color: var(--ap-muted); font-size: 13px; }
.ap-logo {
    display: grid;
    place-items: center;
    flex-shrink: 0;
    width: 44px;
    height: 44px;
    border-radius: var(--ap-radius-md);
    background: var(--ap-accent);
    color: #fff;
    box-shadow: var(--ap-shadow-sm);
}
.ap-badge {
    margin-left: auto;
    flex-shrink: 0;
    padding: 5px 10px;
    border: 1px solid var(--ap-border);
    border-radius: 999px;
    color: var(--ap-muted);
    font-size: 11.5px;
    font-weight: 600;
    letter-spacing: .04em;
    background: var(--ap-accent-soft);
}
@media (max-width: 760px) {
    .ap-brand { padding: 16px; gap: 12px; }
    .ap-badge { display: none; }
}

/* 指标卡：顶部一条细强调线 + 清晰层级 */
[data-testid="stMetric"] {
    position: relative;
    overflow: hidden;
    background: var(--ap-surface);
    border: 1px solid var(--ap-border);
    border-radius: var(--ap-radius-lg);
    padding: 18px 20px;
    min-height: 126px;
    box-shadow: var(--ap-shadow-sm);
}
[data-testid="stMetric"]::before {
    content: "";
    position: absolute;
    inset: 0 0 auto 0;
    height: 3px;
    background: var(--ap-accent);
    opacity: .55;
}
[data-testid="stMetricLabel"] {
    color: var(--ap-muted);
    font-size: 12px;
    font-weight: 600;
    letter-spacing: .04em;
}
[data-testid="stMetricValue"] {
    font-size: 1.9rem;
    font-weight: 750;
    letter-spacing: -.03em;
    font-variant-numeric: tabular-nums;
}

/* 状态 chips：用 tone 做低饱和底色，不只靠小圆点 */
.ap-status-row { display: flex; flex-wrap: wrap; gap: 8px; margin: 2px 0 18px; }
.ap-chip {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 6px 11px;
    border: 1px solid var(--ap-border);
    border-radius: 999px;
    background: var(--ap-surface);
    color: var(--ap-text);
    font-size: 13px;
    line-height: 1.25;
    box-shadow: var(--ap-shadow-sm);
}
.ap-chip b { font-weight: 650; }
.ap-chip span:not(.ap-dot) { color: var(--ap-muted); }
.ap-chip.ok { background: color-mix(in srgb, #16A34A 9%, var(--ap-surface)); border-color: color-mix(in srgb, #16A34A 30%, var(--ap-border)); }
.ap-chip.warn { background: color-mix(in srgb, #D97706 10%, var(--ap-surface)); border-color: color-mix(in srgb, #D97706 32%, var(--ap-border)); }
.ap-chip.bad { background: color-mix(in srgb, #DC2626 9%, var(--ap-surface)); border-color: color-mix(in srgb, #DC2626 30%, var(--ap-border)); }
.ap-dot { width: 8px; height: 8px; border-radius: 50%; background: #64748B; flex: 0 0 auto; }
.ap-dot.ok { background: var(--ap-success); }
.ap-dot.warn { background: var(--ap-warn); }
.ap-dot.bad { background: var(--ap-danger); }

/* 按钮：轻抬升 + 明确 focus，按压不改变布局边界 */
[data-testid="stButton"] button,
[data-testid="stDownloadButton"] button {
    min-height: 44px;
    border-radius: 10px;
    font-weight: 650;
    letter-spacing: .01em;
    transition: transform 140ms ease, background-color 140ms ease,
                border-color 140ms ease, box-shadow 140ms ease;
}
[data-testid="stButton"] button[kind="primary"],
[data-testid="stDownloadButton"] button[kind="primary"] {
    background: var(--ap-accent);
    border: 1px solid var(--ap-accent);
    color: #fff;
    box-shadow: var(--ap-shadow-sm);
}
[data-testid="stButton"] button[kind="primary"]:hover,
[data-testid="stDownloadButton"] button[kind="primary"]:hover {
    background: var(--ap-accent-strong);
    border-color: var(--ap-accent-strong);
    transform: translateY(-1px);
    box-shadow: var(--ap-shadow-md);
}
[data-testid="stButton"] button:active,
[data-testid="stDownloadButton"] button:active { transform: translateY(0); }
[data-testid="stButton"] button:disabled {
    opacity: .5;
    cursor: not-allowed;
    transform: none;
    box-shadow: none;
}
[data-testid="stButton"] button:focus-visible,
[data-testid="stDownloadButton"] button:focus-visible,
[data-baseweb="tab"]:focus-visible,
[data-testid="stTextInput"] input:focus-visible,
[data-testid="stNumberInput"] input:focus-visible {
    outline: 2px solid var(--ap-accent);
    outline-offset: 2px;
}

/* 表单：44px 触控高度 + 统一 focus 环 */
[data-testid="stTextInput"] input,
[data-testid="stNumberInput"] input,
[data-testid="stTextArea"] textarea {
    min-height: 44px;
    border-radius: 9px;
}
[data-baseweb="select"] > div { min-height: 44px; border-radius: 9px; }
[data-testid="stWidgetLabel"] { font-size: 12.5px; font-weight: 600; }
[data-testid="stTextInput"] input:focus,
[data-testid="stNumberInput"] input:focus,
[data-testid="stTextArea"] textarea:focus {
    box-shadow: 0 0 0 3px var(--ap-accent-soft);
    border-color: var(--ap-accent);
}

/* Tab：瑞士式细下划线，选中态靠字重和颜色 */
[data-baseweb="tab-list"] {
    gap: 6px;
    border-bottom: 1px solid var(--ap-border);
}
[data-baseweb="tab"] {
    min-height: 46px;
    padding: 0 14px 12px;
    font-weight: 600;
    color: var(--ap-muted);
}
[data-baseweb="tab"]:hover { color: var(--ap-text); }
[data-baseweb="tab"][aria-selected="true"] { color: var(--ap-text); }
[data-baseweb="tab-highlight"] { height: 2px; background: var(--ap-accent); }

/* 卡片 / 折叠 / 提示 */
[data-testid="stExpander"] {
    background: var(--ap-surface);
    border: 1px solid var(--ap-border);
    border-radius: var(--ap-radius-md);
    overflow: hidden;
}
[data-testid="stExpander"] summary { padding: .85rem 1rem; }
[data-testid="stAlert"] { border: 1px solid var(--ap-border); border-radius: 10px; }
[data-testid="stVerticalBlockBorderWrapper"] {
    background: var(--ap-surface);
    border-radius: var(--ap-radius-lg);
}
[data-testid="stDataFrame"] {
    border: 1px solid var(--ap-border);
    border-radius: var(--ap-radius-md);
    overflow: hidden;
}

/* 终端式状态视图：保留深色代码块作为“证据”视觉锚点 */
.st-key-state_panel [data-testid="stCode"],
.st-key-focus_state [data-testid="stCode"] {
    background: var(--ap-terminal);
    border: 1px solid rgba(148, 163, 184, .18);
    border-radius: var(--ap-radius-md);
}
.st-key-state_panel [data-testid="stCode"] pre,
.st-key-focus_state [data-testid="stCode"] pre {
    background: transparent;
    color: #E2E8F0;
    font: 13.5px/1.7 "JetBrains Mono", "Cascadia Code", Consolas, monospace;
    padding: 20px;
}

/* 侧栏：配置区与主区拉开层级 */
[data-testid="stSidebar"] {
    background: var(--ap-surface);
    border-right: 1px solid var(--ap-border);
}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: .55rem; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] {
    color: var(--ap-muted);
    line-height: 1.55;
}
[data-testid="stSidebar"] h2 {
    font-size: 1.05rem;
    margin-bottom: .35rem;
}
[data-testid="stSidebar"] [data-testid="stCheckbox"] label { min-height: 40px; }
[data-testid="stSidebar"] [data-testid="stButton"] button { margin-top: 2px; }

/* 响应式：375px 不横向溢出，指标卡两列 */
@media (max-width: 900px) {
    [data-testid="stMainBlockContainer"] { padding: 1.5rem 1.25rem 3rem; }
}
@media (max-width: 760px) {
    [data-testid="stMainBlockContainer"] { padding: 1.25rem 1rem 2.5rem; }
    [data-testid="stHorizontalBlock"] { flex-wrap: wrap; }
    [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {
        min-width: 100%; flex: 1 1 100%;
    }
    [data-testid="stHorizontalBlock"]:has([data-testid="stMetric"]) > [data-testid="stColumn"] {
        min-width: calc(50% - 1rem); flex: 1 1 calc(50% - 1rem);
    }
    [data-testid="stMetric"] { padding: 14px; min-height: 108px; }
    [data-testid="stMetricValue"] { font-size: 1.5rem; }
    [data-baseweb="tab-list"] { gap: 2px; }
    [data-baseweb="tab"] { padding: 0 9px 10px; }
}
@media (prefers-reduced-motion: reduce) {
    [data-testid="stButton"] button,
    [data-testid="stDownloadButton"] button { transition: none; }
}
</style>
""")

# ---------------------------------------------------------------------------
# 深色模式：按 Streamlit 当前主题注入，而不是仅凭操作系统偏好
# ---------------------------------------------------------------------------
def _active_theme_type() -> str | None:
    """读取 Streamlit 当前主题（light/dark）；裸测试环境返回 None。"""
    try:
        theme = st.context.theme
    except Exception:  # noqa: BLE001 - 主题信息不可用时按未知处理
        return None
    value = theme.get("type") if isinstance(theme, dict) else getattr(theme, "type", None)
    return value if value in ("light", "dark") else None


_DARK_THEME_CSS = """
.stApp {
    --ap-canvas: var(--background-color, #0E1117);
    --ap-surface: var(--secondary-background-color, #262730);
    --ap-accent: #2563EB;
    --ap-accent-strong: #1D4ED8;
    --ap-accent-text: #93C5FD;
    --ap-accent-soft: rgba(96, 165, 250, .16);
    --ap-success: #4ADE80;
    --ap-warn: #FBBF24;
    --ap-danger: #F87171;
    --ap-terminal: #060B14;
    --ap-shadow-sm: 0 1px 2px rgba(0, 0, 0, .45);
    --ap-shadow-md: 0 26px 60px -30px rgba(0, 0, 0, .90);
}
[data-testid="stSidebar"] { background: var(--background-color, #0E1117); }
.ap-chip.ok {
    background: color-mix(in srgb, #22C55E 15%, var(--ap-surface));
    border-color: color-mix(in srgb, #22C55E 38%, var(--ap-border));
}
.ap-chip.warn {
    background: color-mix(in srgb, #F59E0B 15%, var(--ap-surface));
    border-color: color-mix(in srgb, #F59E0B 38%, var(--ap-border));
}
.ap-chip.bad {
    background: color-mix(in srgb, #EF4444 15%, var(--ap-surface));
    border-color: color-mix(in srgb, #EF4444 38%, var(--ap-border));
}
"""

_THEME_TYPE = _active_theme_type()
if _THEME_TYPE == "dark":
    st.html("<style>" + _DARK_THEME_CSS + "</style>")
elif _THEME_TYPE is None:
    # 首次加载/裸测试拿不到主题时，退回系统偏好（有明确 light 时不猜）
    st.html("<style>@media (prefers-color-scheme: dark) {" + _DARK_THEME_CSS + "}</style>")

if "run" not in st.session_state:
    st.session_state["run"] = None
if "focus" not in st.session_state:
    st.session_state["focus"] = None
if "focus_error" not in st.session_state:
    st.session_state["focus_error"] = None
if "last_error" not in st.session_state:
    st.session_state["last_error"] = None
if "run_counter" not in st.session_state:
    st.session_state["run_counter"] = 0

st.html("""
<div class="ap-brand">
    <span class="ap-logo" aria-hidden="true">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
            <path d="M8 5L19 12L8 19V5Z" stroke="currentColor" stroke-width="2"
                  stroke-linejoin="round"/>
        </svg>
    </span>
    <div class="ap-brand-copy">
        <span class="ap-eyebrow">DEFECT EVIDENCE WORKBENCH</span>
        <h1>AutoPlay 缺陷证据工作台</h1>
        <small>配置试玩 · 确定性回放 · 检查证据</small>
    </div>
    <span class="ap-badge">证据优先</span>
</div>
""")
st.caption("左侧配置试玩参数；下方按「运行概览 → 证据明细」阅读，所有判断来自确定性回放。")

with st.sidebar:
    st.subheader("运行配置")
    st.caption("确定性试玩 · 独立回放 · 只留证据")
    host = st.selectbox(
        "宿主",
        options=list(hosts.HOSTS),
        key="host_select",
    )
    st.caption(hosts.HOSTS[host].description)
    seed = st.number_input(
        "种子 (seed)",
        value=DEFAULT_SEED,
        step=1,
        format="%d",
        key="seed_input",
        help="种子固定随机规划器的动作选择；回放使用已记录的动作。",
    )
    max_steps = st.number_input(
        "最大步数 (max_steps)",
        min_value=0,
        value=DEFAULT_MAX_STEPS,
        step=1,
        format="%d",
        key="max_steps_input",
        help="最多执行的动作数。设为 0 可检查初始局面，不执行动作。",
    )
    planner = st.selectbox(
        "规划器",
        options=[*PLANNERS, "LLM（可选）"],
        key="planner_select",
    )
    llm_ready = False
    if planner == "LLM（可选）":
        st.subheader("LLM 配置")
        base_url = st.text_input("base_url", key="llm_base_url", help="模型服务的 API 根地址。")
        model = st.text_input("model", key="llm_model", help="模型服务提供的模型名称。")
        api_key = st.text_input("api_key", type="password", key="llm_api_key")
        llm_ready = all(value.strip() for value in (base_url, model, api_key))
        if not llm_ready:
            st.warning("请填写 API 配置或使用默认策略")
        else:
            st.caption("只有点击“开始跑”才会请求模型；本次最多执行 10 步，失败自动回退确定性策略。")
    strict = st.checkbox(
        "严格模式（仅界面提示）",
        value=False,
        key="strict_toggle",
    )
    st.caption("存在新增缺陷时提示 CLI 退出码 1；不改变报告与回放事实。")
    st.divider()
    run_clicked = st.button(
        "开始跑",
        type="primary",
        width="stretch",
        key="run_button",
        disabled=planner == "LLM（可选）" and not llm_ready,
    )
    st.caption("按当前参数执行一局并立即回放校验。仅点击按钮执行，产物只保存在内存。")
    st.divider()
    st.caption("所有结论来自 hosts / agent.replay；界面只负责展示证据。")

effective_max_steps = min(int(max_steps), 10) if planner == "LLM（可选）" else int(max_steps)
requested_config = {
    "host": host,
    "seed": int(seed),
    "max_steps": effective_max_steps,
    "planner": planner,
}

# 全页唯一执行点：只有「开始跑」按钮事件会调用 Agent/回放。
if run_clicked:
    try:
        policy_factory = None
        planner_holder: list[LLMPlanner] = []
        if planner == "LLM（可选）":
            run_spec = hosts.HOSTS[host]

            def _make_llm(seed: int) -> LLMPlanner:
                instance = LLMPlanner(
                    seed,
                    base_url=base_url,
                    model=model,
                    api_key=api_key,
                    render_state=partial(hosts.render_state_text, run_spec),
                )
                planner_holder.append(instance)
                return instance

            policy_factory = _make_llm
        with st.spinner("正在运行并回放…"):
            record, result, report = hosts.run_and_replay(
                host,
                int(seed),
                effective_max_steps,
                policy_factory=policy_factory,
                avoid_repeat=PLANNERS.get(planner, False),
            )
            if planner_holder:
                _write_llm_meta(record, planner_holder[-1])
                report["record"]["meta"] = record["meta"]
    except Exception as exc:  # noqa: BLE001 - 页面显示错误，不裸 traceback
        st.session_state["run"] = None
        st.session_state["focus"] = None
        st.session_state["focus_error"] = None
        st.session_state["last_error"] = f"运行失败：{type(exc).__name__}: {exc}"
    else:
        _clear_run_widgets()
        counter = int(st.session_state["run_counter"]) + 1
        st.session_state["run_counter"] = counter
        st.session_state["run"] = {
            "run_id": counter,
            "config": requested_config,
            "record": record,
            "result": result,
            "report": report,
            "findings": list(result.findings),
        }
        st.session_state["focus"] = None
        st.session_state["focus_error"] = None
        st.session_state["last_error"] = None

run = st.session_state.get("run")
stale = run is not None and run["config"] != requested_config

with st.sidebar:
    if run is not None:
        st.divider()
        st.caption(
            f"当前显示：{run['config']['host']} · seed={run['config']['seed']} · "
            f"max_steps={run['config']['max_steps']}"
        )
        if stale:
            st.caption("配置已改，结果已过期；请重新运行。")

if st.session_state.get("last_error"):
    st.error(st.session_state["last_error"])

if run is None:
    st.info("还没有运行结果。在左侧设置宿主、种子与步数，然后点击「开始跑」。")
    guide_columns = st.columns(3, gap="large")
    guides = [
        ("1 · 选宿主", "sokoban 覆盖空间与推箱；guess 证明换 Adapter 零改动。"),
        ("2 · 跑一局", "Agent 按种子执行动作，记录 seed / actions / states / infos。"),
        ("3 · 看证据", "独立回放做两遍对照，按已复现 / 未复现 / 新增分桶。"),
    ]
    for column, (title, body) in zip(guide_columns, guides):
        with column, st.container(border=True):
            st.markdown("**" + title + "**")
            st.caption(body)
    with st.expander("如何理解回放结果", expanded=False):
        st.markdown(
            "**已复现**：两遍发现同一缺陷且状态一致。  \n"
            "**未复现**：记录中存在，但回放未到达该帧、未触发，或所在帧漂移。  \n"
            "**新增**：仅在回放检测中发现。回放 ok 不代表没有缺陷。"
        )
    st.stop()

if stale:
    old = run["config"]
    st.warning(
        "运行配置已改，当前显示的是上次运行结果"
        f"（host={old['host']} · seed={old['seed']} · max_steps={old['max_steps']} · "
        f"planner={old['planner']}）。请重新点击「开始跑」；"
        "「回放选中缺陷」已禁用，避免把旧记录用错宿主。"
    )

spec = hosts.HOSTS.get(run["config"]["host"])
if spec is None:
    st.error("本次结果使用的宿主已不在 HOSTS 注册表中，无法展示。")
    st.stop()

record = run["record"]
result = run["result"]
report = run["report"]
findings = run["findings"]
meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
counts = result.counts()

st.subheader("运行概览")
st.html(_chips_html(run))
metric_columns = st.columns(4)
metric_columns[0].metric(
    "运行状态", str(meta.get("status")),
    help="solved：通关；max_steps：达到步数上限；deadlock：无合法动作；crash：宿主异常。",
)
metric_columns[1].metric(
    "回放状态", result.status,
    help="ok 表示回放校验顺利，不代表没有缺陷。缺陷是否复现请看三类结论。",
)
metric_columns[2].metric("执行步数", len(record.get("actions") or []))
metric_columns[3].metric("缺陷结论", len(findings))
st.caption("缺陷结论仅看本次记录与回放：未发现缺陷 ≠ 宿主不存在缺陷。")

_mismatch_bars(result)
_crash_bar(meta)
for note in result.notes:
    st.info(note)

if strict and counts[BUCKET_NEW] > 0:
    st.warning(
        f"严格模式：存在 {counts[BUCKET_NEW]} 条新增缺陷，"
        f"按 CLI 约定退出码为 {exit_code_for(result, strict=True)}；"
        "JSON 原始三桶数据未被改写。"
    )

tab_state, tab_trajectory, tab_findings = st.tabs(["局面与结论", "轨迹", "缺陷明细"])

with tab_state:
    scene_column, summary_column = st.columns([1.65, 1], gap="large")
    with scene_column, st.container(border=True, key="state_panel"):
        st.subheader("局面预览")
        states = record.get("states") or []
        initial_state = record.get("initial_state")
        final_state = states[-1] if states else initial_state
        choice = st.radio(
            "查看局面",
            options=["初始局面", "最后一帧"],
            index=1 if states else 0,
            horizontal=True,
            key=f"state_view_{run['run_id']}",
        )
        state = initial_state if choice == "初始局面" else final_state
        st.code(hosts.render_state_text(spec, state), language=None)
        if isinstance(state, dict):
            st.caption(
                f"step_count={state.get('step_count')!r} · done={state.get('done')!r}"
                " · 宿主渲染器提供局面展示"
            )
    with summary_column, st.container(border=True):
        st.subheader("缺陷结论")
        st.caption("离线检测与独立回放的对照结果，不与运行状态混为一谈。")
        st.markdown(f"**已复现 · {counts[BUCKET_REPRODUCED]} 条**")
        st.caption("两遍发现同一缺陷，且所在帧的状态一致。")
        st.divider()
        st.markdown(f"**未复现 · {counts[BUCKET_NOT_REPRODUCED]} 条**")
        st.caption("记录中存在，但回放未到达该帧、未触发，或所在帧发生漂移。")
        st.divider()
        st.markdown(f"**新增 · {counts[BUCKET_NEW]} 条**")
        st.caption("仅在独立回放检测中发现，请到缺陷明细查看。")
    with st.expander("结论判定口径", expanded=False):
        st.markdown(
            "- **运行状态**只说明本次试玩如何结束，不是宿主质量评分。\n"
            "- **回放状态**只说明校验是否顺利；state/info/meta mismatch 表示证据不一致。\n"
            "- **三桶结论**比较离线记录与独立回放，不表示已穷尽所有状态或缺陷。\n"
            "- **聚焦状态**来自另一次独立走帧，必须结合“状态可信”判断能否作为同一轨迹证据。"
        )
    with st.expander("CLI 文本报告（只读）", expanded=False):
        st.code(format_text(result, record), language=None)

with tab_trajectory:
    st.subheader("动作轨迹")
    st.caption("按执行顺序查看每一步的通用状态与 info 投影；点击表头可排序。")
    rows = _trajectory_rows(record)
    if rows:
        st.dataframe(rows, width="stretch", hide_index=True)
        st.caption(
            f"共 {len(rows)} 个已执行动作；轨迹只读记录，不重新执行。"
            "step_count/done 是通用字段，moved/pushed 来自 info 投影。"
        )
    else:
        st.info("本次运行没有执行任何动作。0 步不等于通关，请结合运行状态查看。")

with tab_findings:
    st.subheader("缺陷证据")
    st.caption(
        f"已复现 {counts[BUCKET_REPRODUCED]} · 未复现 {counts[BUCKET_NOT_REPRODUCED]} · "
        f"新增 {counts[BUCKET_NEW]}。展开类型查看明细，再选择缺陷进行回放。"
    )

    st.subheader("记录中的事实")
    st.caption("明细是离线记录与独立回放对照后的已有事实；不编造预期行为或修复建议。")
    if not findings:
        st.info("本次记录与回放未发现缺陷；这不等于宿主不存在缺陷。回放是否通过请以顶部校验状态为准。")
    else:
        grouped: dict[str, list] = {}
        for finding in findings:
            grouped.setdefault(finding.defect.type, []).append(finding)
        for defect_type in sorted(grouped):
            group = sorted(grouped[defect_type], key=lambda item: (item.defect.step, item.bucket))
            with st.expander(f"{defect_type}（{len(group)} 条）", expanded=False):
                st.dataframe(
                    _finding_rows(group),
                    width="stretch",
                    hide_index=True,
                )

    st.subheader("独立回放结论")
    if not findings:
        st.caption("本次没有可选择的缺陷，因此没有独立回放结论。")
    else:
        st.caption("选中缺陷后按记录动作独立重走；结论来自另一次回放，不是重新规划。")
        ordered = sorted(
            findings,
            key=lambda item: (item.defect.step, item.defect.type, item.bucket),
        )
        options = list(range(len(ordered)))

        def _format_option(index: int) -> str:
            item = ordered[index]
            return (
                f"[{_bucket_label(item.bucket)}] {item.defect.type} "
                f"@ step {item.defect.step} — {item.defect.detail}"
            )

        selected = st.selectbox(
            "选择要回放的缺陷",
            options=options,
            format_func=_format_option,
            key=f"finding_select_{run['run_id']}",
        )
        current = ordered[selected]
        st.markdown(
            "**" + _bucket_label(current.bucket) + " · " + current.defect.type + "**"
        )
        st.caption(
            f"帧 {current.defect.step} · 严重级 {current.defect.severity} · "
            f"位置 {_position_label(current.position_ok)} · {current.defect.detail}"
        )
        existing_focus = st.session_state.get("focus")
        if (
            existing_focus
            and existing_focus.get("run_id") == run["run_id"]
            and existing_focus.get("index") != selected
        ):
            st.session_state["focus"] = None
            st.session_state["focus_error"] = None
        replay_clicked = st.button(
            "回放选中缺陷",
            key=f"replay_button_{run['run_id']}",
            disabled=stale,
            width="stretch",
        )
        st.caption(
            "只按已记录动作确定性重放，不重新调用规划器/LLM；"
            "用于确认该缺陷是否仍出现在同一帧。"
        )

        if replay_clicked:
            try:
                focused = hosts.replay_finding(
                    run["config"]["host"],
                    record,
                    ordered[selected],
                )
            except Exception as exc:  # noqa: BLE001 - 页面显示错误，不裸 traceback
                st.session_state["focus"] = None
                st.session_state["focus_error"] = {
                    "run_id": run["run_id"],
                    "message": f"回放失败：{type(exc).__name__}: {exc}",
                }
            else:
                st.session_state["focus"] = {
                    "run_id": run["run_id"],
                    "index": selected,
                    "replay": focused,
                }
                st.session_state["focus_error"] = None

        focus_error = st.session_state.get("focus_error")
        if focus_error and focus_error.get("run_id") == run["run_id"]:
            st.error(focus_error["message"])

        _render_focus(spec, st.session_state.get("focus"), run)

    st.subheader("证据限制")
    st.caption(
        "回放 ok 不代表没有缺陷；未发现缺陷不等于宿主不存在缺陷；"
        "聚焦状态来自另一次独立走帧，只有“状态可信 = 是”时才可作为同一轨迹证据。"
    )

st.divider()
with st.container(border=True):
    export_copy, export_action = st.columns([2, 1], gap="large")
    with export_copy:
        st.subheader("带走这份证据")
        st.caption("下载 JSON 报告，保留本次回放与缺陷结论。报告不是完整轨迹记录。")
    with export_action:
        try:
            report_text = json.dumps(report, ensure_ascii=False, indent=2)
        except (TypeError, ValueError) as exc:
            st.error(f"报告无法序列化为 JSON：{type(exc).__name__}: {exc}")
        else:
            config = run["config"]
            st.download_button(
                "导出报告（JSON）",
                data=report_text,
                file_name=(
                    f"report_{config['host']}_seed{config['seed']}_"
                    f"steps{config['max_steps']}.json"
                ),
                mime="application/json",
                key=f"report_download_{run['run_id']}",
                width="stretch",
            )
    suffix = "（上次运行结果，上方配置已变）" if stale else ""
    st.caption(f"仅下载到本机，不覆盖 runs/ 记录；record.path 为 null。{suffix}")
