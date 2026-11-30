"""推箱子纯逻辑 + Agent 侧 Adapter。

- 无界面、无第三方依赖，Python 3.10+。
- Agent 只应接触 SokobanAdapter 的 4 个方法：
  reset / get_state / get_legal_actions / step。
- 状态顶层只有通用字段 step_count / done / raw，
  游戏细节（玩家、箱子、墙、目标点、尺寸）全部放在 raw 里。
"""

import random

ACTIONS = ("UP", "DOWN", "LEFT", "RIGHT")
DELTA = {"UP": (-1, 0), "DOWN": (1, 0), "LEFT": (0, -1), "RIGHT": (0, 1)}

# 关卡字符：# 墙、空格 地板、@ 玩家、$ 箱子、. 目标、* 箱子在目标上、+ 玩家在目标上
DEFAULT_LEVEL = [
    "#########",
    "#       #",
    "#   $ . #",
    "#   @   #",
    "#       #",
    "#########",
]


def _parse_level(level):
    """把关卡字符串解析成 (walls, goals, player, boxes)。"""
    if not level:
        raise ValueError("level is empty")
    width = len(level[0])
    if width == 0:
        raise ValueError("level rows must not be empty")

    walls, goals, boxes = set(), set(), set()
    player = None
    for r, row in enumerate(level):
        if len(row) != width:
            raise ValueError(f"row {r} width {len(row)} != expected {width}")
        for c, ch in enumerate(row):
            pos = (r, c)
            if ch == "#":
                walls.add(pos)
            elif ch == " ":
                pass
            elif ch == ".":
                goals.add(pos)
            elif ch == "$":
                boxes.add(pos)
            elif ch == "@":
                if player is not None:
                    raise ValueError("level must contain exactly one player '@'")
                player = pos
            elif ch == "*":
                boxes.add(pos)
                goals.add(pos)
            elif ch == "+":
                if player is not None:
                    raise ValueError("level must contain exactly one player '@'")
                player = pos
                goals.add(pos)
            else:
                raise ValueError(f"unknown level char {ch!r} at ({r}, {c})")

    if player is None:
        raise ValueError("level has no player '@'")
    if not boxes:
        raise ValueError("level has no box '$'")
    if len(boxes) != len(goals):
        raise ValueError(
            f"box count ({len(boxes)}) != goal count ({len(goals)})"
        )
    return frozenset(walls), frozenset(goals), player, frozenset(boxes)


class SokobanGame:
    """纯推箱子逻辑，所有游戏细节只通过 state['raw'] 暴露。"""

    def __init__(self, level=None):
        self._level = list(level) if level is not None else list(DEFAULT_LEVEL)
        walls, goals, player, boxes = _parse_level(self._level)
        self._walls = walls
        self._goals = goals
        self._start_player = player
        self._start_boxes = boxes
        self._height = len(self._level)
        self._width = len(self._level[0])

        self._player = player
        self._boxes = set(boxes)
        self._step_count = 0
        self._done = self._is_solved()
        self._seed = 0
        self._rng = random.Random(self._seed)

    # ---- Adapter 接口 -------------------------------------------------
    def reset(self, seed=0):
        """恢复初始局面；seed 目前只保存，为以后随机关卡占位。"""
        self._seed = seed
        self._rng = random.Random(seed)
        self._player = self._start_player
        self._boxes = set(self._start_boxes)
        self._step_count = 0
        self._done = self._is_solved()
        return self.get_state()

    def get_state(self):
        """返回全新构造的状态，调用方修改它不会影响游戏内部。"""
        raw = {
            "seed": self._seed,
            "player_pos": list(self._player),
            "boxes": [list(p) for p in sorted(self._boxes)],
            "walls": [list(p) for p in sorted(self._walls)],
            "goals": [list(p) for p in sorted(self._goals)],
            "height": self._height,
            "width": self._width,
        }
        return {"step_count": self._step_count, "done": self._done, "raw": raw}

    def _in_bounds(self, pos):
        """坐标是否落在地图内（P2-2：地图外一律视为墙）。"""
        row, col = pos
        return 0 <= row < self._height and 0 <= col < self._width

    def get_legal_actions(self):
        """返回当前可执行的动作；出界、撞墙或推不动的不在列表里。

        P2-2：地图外一律视为墙——自定义开放关卡可以没有围墙，但玩家和
        箱子任何时刻都不能离开地图（legal 与 step 共用同一边界判断）。
        """
        if self._done:
            return []

        legal = []
        for action in ACTIONS:
            dr, dc = DELTA[action]
            nxt = (self._player[0] + dr, self._player[1] + dc)
            if not self._in_bounds(nxt) or nxt in self._walls:
                continue
            if nxt in self._boxes:
                beyond = (nxt[0] + dr, nxt[1] + dc)
                if (
                    not self._in_bounds(beyond)
                    or beyond in self._walls
                    or beyond in self._boxes
                ):
                    continue
            legal.append(action)
        return legal

    def step(self, action):
        """执行一步，返回 (state, info)。

        step_count 每次调用都 +1（撞墙/推不动也算），便于确定性重放。
        """
        if self._done:
            raise ValueError("game is done; call reset() first")
        if action not in DELTA:
            raise ValueError(f"unknown action: {action!r}; expected one of {ACTIONS}")

        self._step_count += 1
        dr, dc = DELTA[action]
        nxt = (self._player[0] + dr, self._player[1] + dc)
        moved = pushed = False

        # P2-2：地图外视为墙，与 get_legal_actions 共用同一边界判断；
        # 被挡住也照常 +1 计步，保证确定性重放不受影响。
        if self._in_bounds(nxt) and nxt not in self._walls:
            if nxt in self._boxes:
                beyond = (nxt[0] + dr, nxt[1] + dc)
                if (
                    self._in_bounds(beyond)
                    and beyond not in self._walls
                    and beyond not in self._boxes
                ):
                    self._boxes.remove(nxt)
                    self._boxes.add(beyond)
                    self._player = nxt
                    moved = pushed = True
            else:
                self._player = nxt
                moved = True

        self._done = self._is_solved()
        info = {"action": action, "moved": moved, "pushed": pushed}
        return self.get_state(), info

    # ---- 内部 ---------------------------------------------------------
    def _is_solved(self):
        return all(box in self._goals for box in self._boxes)


class SokobanAdapter:
    """Agent 唯一应接触的对象；换游戏时只需换一个同接口的 Adapter。"""

    def __init__(self, game=None):
        self._game = game if game is not None else SokobanGame()

    def reset(self, seed=0):
        return self._game.reset(seed)

    def get_state(self):
        return self._game.get_state()

    def get_legal_actions(self):
        return self._game.get_legal_actions()

    def step(self, action):
        return self._game.step(action)


def render(state):
    """把状态渲染成 ASCII 网格，仅用于演示/调试，不属于 Adapter 接口。"""
    raw = state["raw"]
    height, width = raw["height"], raw["width"]
    grid = [[" "] * width for _ in range(height)]
    walls = {tuple(p) for p in raw["walls"]}
    goals = {tuple(p) for p in raw["goals"]}
    boxes = {tuple(p) for p in raw["boxes"]}

    for r, c in walls:
        grid[r][c] = "#"
    for r, c in goals:
        grid[r][c] = "."
    for r, c in boxes:
        grid[r][c] = "*" if (r, c) in goals else "$"

    pr, pc = raw["player_pos"]
    grid[pr][pc] = "+" if (pr, pc) in goals else "@"
    return "\n".join("".join(row) for row in grid)


def _brief(state):
    raw = state["raw"]
    boxes = [tuple(b) for b in raw["boxes"]]
    return (
        f"step={state['step_count']:02d} done={state['done']!s:<5} "
        f"player={tuple(raw['player_pos'])} boxes={boxes}"
    )


if __name__ == "__main__":
    env = SokobanAdapter()
    state = env.reset(42)
    rng = random.Random(42)

    print("=== Sokoban demo (seed=42, up to 20 random steps) ===")
    print(_brief(state))
    print(render(state))

    for i in range(20):
        if state["done"]:
            print(f"--- solved after {i} step(s), stop early ---")
            break
        action = rng.choice(env.get_legal_actions())
        state, info = env.step(action)
        if info["pushed"]:
            flag = "push"
        elif info["moved"]:
            flag = "move"
        else:
            flag = "blocked"
        print(f"\n[{i + 1:02d}] {action:<5} ({flag}) step_count={state['step_count']}")
        print(render(state))
    else:
        print(f"\n--- 20 steps done, solved={state['done']} ---")