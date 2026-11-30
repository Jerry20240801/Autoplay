"""数字猜谜（第二宿主）+ Agent 侧 Adapter。

用途
----
第 4 步的「第二宿主」：证明同一 Agent、同一套回放逻辑，只换一个同接口的
Adapter 就能跑，不需要改 ``agent/`` 下任何代码。

规则
----
- 秘密数字 ``secret = seed % DIGITS``（seed 真正参与生成，和推箱子相反）；
- 动作是字符串 ``"0"``..``"9"``，只能猜没猜过的数字；
- 猜中即 ``done=True``；10 个数字全猜完必中，所以最多 10 步正常结束；
- ``step_count`` 是 ``step()`` 调用次数，每调用一次 +1。

状态
----
顶层只有通用字段 ``step_count / done / raw``，游戏细节全部放在 raw：
``secret / guesses / last_feedback``。raw 刻意不使用推箱子的
``player_pos / boxes / walls / goals``，避免被 ``group="sokoban"`` 的
检测器误判（检测器侧还有 ``_SOKOBAN_MARKERS`` 护栏，这是第二道保险）。

- 无界面、无第三方依赖，Python 3.10+；
- Agent 只应接触 GuessAdapter 的 4 个方法：
  reset / get_state / get_legal_actions / step。
"""

from __future__ import annotations

import random
import sys

DIGITS = 10

FEEDBACK_TOO_HIGH = "too_high"
FEEDBACK_TOO_LOW = "too_low"
FEEDBACK_HIT = "hit"


class GuessGame:
    """纯猜数字逻辑，所有游戏细节只通过 state['raw'] 暴露。"""

    def __init__(self, digits: int = DIGITS) -> None:
        if isinstance(digits, bool) or not isinstance(digits, int) or digits < 2:
            raise ValueError(f"digits 必须是 >=2 的 int，收到 {digits!r}")
        self._digits = digits
        self.reset(0)

    def reset(self, seed: int = 0) -> dict:
        """恢复初始局面；secret 由 seed 决定。"""
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise TypeError(f"seed 必须是 int（拒绝 bool/None/str/float），收到 {seed!r}")
        self._seed = seed
        self._secret = seed % self._digits
        self._guesses: list[int] = []
        self._step_count = 0
        self._done = False
        return self.get_state()

    def get_state(self) -> dict:
        """返回全新构造的状态，调用方修改它不会影响游戏内部。"""
        return {
            "step_count": self._step_count,
            "done": self._done,
            "raw": {
                "secret": self._secret,
                "guesses": list(self._guesses),
                "last_feedback": self._last_feedback(),
            },
        }

    def get_legal_actions(self) -> list[str]:
        """返回剩余候选数字（字符串、升序）；done 后为空列表。"""
        if self._done:
            return []
        guessed = set(self._guesses)
        return [str(number) for number in range(self._digits) if number not in guessed]

    def step(self, action: str) -> tuple[dict, dict]:
        """猜一次，返回 (state, info)；非法动作或已结束直接抛 ValueError。"""
        if self._done:
            raise ValueError("game is done; call reset() first")
        legal = self.get_legal_actions()
        if action not in legal:
            raise ValueError(f"illegal guess: {action!r}; legal={legal}")

        guess = int(action)
        self._step_count += 1
        self._guesses.append(guess)
        self._done = guess == self._secret

        info = {
            "action": action,
            "hit": self._done,
            "feedback": self._last_feedback(),
        }
        return self.get_state(), info

    def _last_feedback(self) -> str | None:
        """上一次猜测的反馈；还没猜过返回 None。"""
        if not self._guesses:
            return None
        guess = self._guesses[-1]
        if guess == self._secret:
            return FEEDBACK_HIT
        return FEEDBACK_TOO_HIGH if guess > self._secret else FEEDBACK_TOO_LOW


class GuessAdapter:
    """Agent 唯一应接触的对象；与 SokobanAdapter 同接口，换游戏只换它。"""

    def __init__(self, game: GuessGame | None = None) -> None:
        self._game = game if game is not None else GuessGame()

    def reset(self, seed: int = 0) -> dict:
        return self._game.reset(seed)

    def get_state(self) -> dict:
        return self._game.get_state()

    def get_legal_actions(self) -> list[str]:
        return self._game.get_legal_actions()

    def step(self, action: str) -> tuple[dict, dict]:
        return self._game.step(action)


def render(state: dict) -> str:
    """状态的一行可读文本，仅用于演示/调试，不属于 Adapter 接口。"""
    raw = state["raw"]
    guesses = " ".join(str(number) for number in raw["guesses"]) or "-"
    feedback = raw["last_feedback"] or "-"
    return (
        f"step={state['step_count']} done={state['done']} secret={raw['secret']} "
        f"guesses=[{guesses}] last_feedback={feedback}"
    )


def _main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

    seed = 42
    env = GuessAdapter()
    state = env.reset(seed)
    rng = random.Random(seed)

    print(f"=== Guess demo (seed=42, up to {DIGITS} random guesses) ===")
    print(render(state))
    for index in range(DIGITS):
        if state["done"]:
            print(f"--- solved after {index} step(s), stop early ---")
            break
        action = rng.choice(env.get_legal_actions())
        state, info = env.step(action)
        print(
            f"[{index + 1:02d}] guess={action} feedback={info['feedback']} "
            f"step_count={state['step_count']}"
        )
        print(render(state))
    else:
        print(f"--- {DIGITS} steps done, solved={state['done']} ---")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())