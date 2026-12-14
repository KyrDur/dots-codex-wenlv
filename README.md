# 文旅互动赛事 · Dots × Codex

把文旅、文博和非遗互动赛事从搜赛到查收件交给同一位经办 Dot。Codex 负责制作和实玩，Dot 核对最终作品，再按本人授权报名、交稿和跟进。

## 开始使用

1. 从仓库的 **Releases** 下载 `wenlv-h5-contests.zip`，把这个文件发给自己的 Dot。
2. 将[新用户启动词](新用户启动词.txt)复制到同一条私聊。首次接入时，先确认自己的浏览器、邮箱、Codex 与共享目录能实际连通。
3. 分别决定是否开启持续搜赛、正式提交、回信监控和登录邮件提醒。换电脑时先找回原任务与台账，避免重复执行。

如果下载的是完整合集，解压外层后直接取出 `wenlv-h5-contests.zip` 和 `新用户启动词.txt` 即可。查看[使用与验收](docs/使用与验收.md)了解安装、换机与停止方法。

## 一场比赛怎么走

| 环节 | 完成条件 |
| --- | --- |
| [找赛](wenlv-h5-contests/references/contest.md) | 接收可玩的互动作品，目标赛道有明确现金奖，报名和交稿窗口均有效。已报名的项目只查剩余环节。 |
| [派单与制作](wenlv-h5-contests/references/production.md) | 同一工单交给实际运行的 Codex 任务。保留玩法、来源依据、版本与交付文件。 |
| [实玩和返工](wenlv-h5-contests/references/playcheck.md) | 视觉 25、交互 25、文化 20、技术稳定性 20、交付 10。至少 85 分，项目要求更高时从高。未通关或仍有阻断就返工复测。 |
| [复核与交接](wenlv-h5-contests/references/dispatch.md) | Dot 打开实物，核对版本、实玩证据、评分和 SHA-256，再验收。 |
| [报名与交稿](wenlv-h5-contests/references/submit.md) | 核对本人授权、账号、截止、原稿和历史。分别查报名、提交与收件证据。结果不明时只查证。 |
| [跟进](wenlv-h5-contests/references/replies.md) | 根据授权增量查回信与赛事通知，去重后私聊本人，不自动回信。 |

### 手机收提醒

默认使用本人原私聊。可以单独开启[登录邮件提醒](wenlv-h5-contests/references/login.md)。需要收短信时，Dot 先私聊，再给本人主邮箱发一封提醒。核实发件后，按本轮授权在官网申请一次短信。邮件不含验证码，直接回原 Dot 私聊处理即可。平台要求本人完成的步骤仍由本人操作。

单场卡住时保留原稿，其他获准事项继续。发送 **停止文旅赛事自动化** 可要求经办 Dot 停止相关任务并核实结果。停止后须由本人明确恢复。

## 运行条件

- Python 3.9 或更高版本。可选的离线浏览器实玩需要 Node.js、Playwright 和 Chromium。
- 搜索、浏览器、发信、后台调度与真实 Codex 派单由用户连接的宿主提供。安装文件不会自动取得这些能力或任何授权。
- 每个用户独立绑定。个人信息、签署件、作品、运行台账和邮箱记录留在各自的私有环境。

## 从源码验证

在仓库根目录运行以下命令。验证使用临时目录，不接入生产邮箱、排程或投稿通道。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r wenlv-h5-contests/requirements.txt
python -B -m unittest discover -s tests
python -B tools/release.py --check
```

构建发布包用 `python -B tools/release.py`。输出在 `dist/`，包含独立技能、完整合集、启动词和 SHA-256 清单。
