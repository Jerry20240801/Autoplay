# 创作手记（简版）

## 起点

我想做的不是"又一个游戏 AI"，而是一个能回答"这个缺陷到底能不能复现"的工作台：
自动试玩产生轨迹，回放做独立校验，报告把"记录可信"与"有没有缺陷"拆开说清楚。
游戏只是宿主，换一个 Adapter 就应该能复用整条链路。

## 四个关键决定

1. **Adapter 注入，Agent 不认识游戏。**
   Agent 只调用 reset / get_state / get_legal_actions / step；状态只用
   step_count / done / raw。推箱子与数字猜谜的 raw 零交集，正好用来证明这条边界。

2. **两遍判定 + 三桶。**
   离线遍读记录，回放遍真的重走；两遍都有才算 reproduced，只有离线有算
   not_reproduced，只有回放有算 new。这样不会把"记录被篡改"误报成"缺陷复现"。

3. **宿主差异收敛到 HOSTS 表。**
   每个宿主注册 Adapter 工厂、检测器分组、记录/报告路径和渲染器；CLI 与
   Streamlit 都从这张表取，没有 if host == ... 分支。

4. **薄 UI、厚证据。**
   app.py 只做展示：开始跑按钮调 run_and_replay，回放按钮调 replay_finding；
   其他 rerun 只读 session_state。界面不重写状态判断、复现逻辑或退出码。

## 取舍

- LLM 策略为可选实现（已实测跑通，默认不启用）；不做批量 seed、动画播放：先把"确定性 + 证据可见"做可信。
- 不追求漂亮卡片掩盖异常：mismatch、未复现、新增都放在首屏事实条里。
- 回放永远只按记录 actions 重走，不调策略/LLM；同 seed、同动作必须同结果。

## 踩过的坑

- seed 必须进记录：否则"同种子复现"只是口号。
- 结束只认 done：legal=[] 但 done=False 是死局，不是通关。
- 不能信任记录里的 meta.status：回放遍用观测到的 status，元数据不一致要报错。
- Path 对象不能进 JSON：build_report 统一转 str/None。
- Windows 并发写临时文件会互踩：唯一临时名 + 同目录 replace。
- Streamlit 每次交互都会 rerun：有副作用的执行只能放在按钮事件里。

## 如果继续

第三宿主（GridWorld）、批量种子扫描、真实浏览器视觉验收、CI 与部署自动化。
但核心原则不变：**先让证据可信，再让界面好看。**

## 一句话

这是一个"可演示的缺陷证据工作台"，不是游戏大厅。
