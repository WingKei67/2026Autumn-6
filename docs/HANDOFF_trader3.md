# 交接说明：trader_3（Yiran）· Dec 12 整合用

Yiran 12 号在飞机上联系不上，这份文档说明整合时需要知道的一切。分支：`yiran-phase5`
（<https://github.com/WingKei67/2026Autumn-6/tree/yiran-phase5>）。

## 1. 这个分支里是什么

- **trader_3 的决赛 bot**：`team/trader_finale.py`，也就是 Dec 6 实际跑的那一版。启动命令：
  `make trader BOT=6_rings_trader_3`（Makefile 默认就是 `team.trader_finale`）。
- **它依赖的每周 bot**：`team/trader_w4.py` 到 `trader_w10.py`，一层叠一层。不要改名，也不要删。
- **决赛模型**：`team/finale_tells.py`、`team/finale_news.py`、`team/finale_headlines.json`。
- **trader_3 自己的公共模块**：`team/risk.py`（风控层）、`team/decision_log.py`（决策日志）、
  `team/ledger.py`（账本）。
- **测试**：`tests/test_trader_w4.py` 到 `test_trader_w10.py`、`test_trader_finale.py`、
  `test_risk_w9.py` 等。这些测试是 trader_3 的"保险丝"，合并后必须全部通过。
- **证据和报告**：`docs/ops/`（s7、s8、s9 的回放证据，官方排行榜）、`POSTMORTEM.md` 草稿。
  每个 desk 都留了 TODO 位置。
- **课程模板**：`engine/`、`season/`、`scripts/replay_session.py`、`scripts/season_sim.py`
  在这个分支上是**最新版**（含 week 8 之后的引擎更新）。其他分支是 Oct 24 的旧版。

## 2. 预演合并时的冲突（Dec 8 试过）

把各分支合到 `yiran-phase5` 上，冲突出在这些文件。建议按下表处理：

| 文件 | 建议 |
|---|---|
| `season/*.json`、`scripts/replay_session.py`、`scripts/season_sim.py` | **保留 yiran-phase5 的版本**（课程模板最新版） |
| `README.md` | 手动合并：保留两边各自写的内容 |
| `team/risk.py`、`team/ledger.py` | **保留 yiran-phase5 的版本**，trader_3 的 bot import 它们。你的 bot 如果需要自己的版本，另存为 `team/risk_<名字>.py`，并改你自己的 import，不要覆盖 |
| `team/trader.py` | trader_3 的 bot **不用**它，可以用你们任何人的版本 |
| `scripts/session_evidence.py` | 保留 yiran-phase5 的版本（s7/s8/s9）；Zhuoyan 的版本另存为别的文件名 |
| `Makefile` | 保留 yiran-phase5 的版本，用 `TRADER_MODULE=` 跑各自的 bot：`make trader BOT=6_rings_trader_1 TRADER_MODULE=team.<你的模块>` |

原则：**各自的 bot 用各自的文件名**，共用文件只留一份。

## 3. 合并后必须检查（在一个全新 clone 里）

```
git clone https://github.com/WingKei67/2026Autumn-6.git check && cd check
python -m venv .venv && source .venv/bin/activate
make install && make test && make sim
PYTHONPATH=engine:. python -c "import team.trader_finale"   # trader_3 的 bot 能 import
git log --all --oneline -- .env                             # 必须没有输出
```

`make test` 有失败的话，先看是不是 `team/risk.py` 或 `team/ledger.py` 被覆盖了。

## 4. 不要做的事

- 不要 commit `.env`、token，也不要 commit `sessions/` 里的日志（体积是 GB 级，已经在 `.gitignore` 里）。
- 不要改 `team/trader_w*.py` 和 `team/trader_finale.py` 的逻辑。

## 5. 定稿和提交

1. 合并进 main，并通过第 3 节的检查。
2. 打 tag：`git tag -a season -m "Phase 5 final submission" && git push origin season`。
3. 把 `https://github.com/WingKei67/2026Autumn-6/tree/season` 和 demo 链接填进 `POSTMORTEM.md` 开头，再提交到 Canvas。
   一队只交一份，写上所有队员的名字。

## 6. Yiran 在 12 号之前会交付的

- [ ] Demo 里 trader_3 那一段的录屏（文件或链接）
- [x] REPLAY 截图（`docs/ops/s9_replay_*.svg`，由 `scripts/replay_session.py` 回放生成）
- [x] 新闻那一项的数字核对（`docs/ops/s9_news_follow.txt`）
- [ ] 确认 who-did-what 里自己那一条

TODO (Yiran): 需要队友额外知道的事写在这里。
