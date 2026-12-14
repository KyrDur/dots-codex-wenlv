# 文旅互动赛事 · Dots × Codex

把一份 ZIP 发给自己的 Dot，让它安装依赖、验证浏览器、接通 Codex，再按授权处理文旅、文博与非遗互动赛事。

## 发给 Dot

从 **Releases** 下载 `wenlv-h5-contests.zip`，不用解压，直接发给自己的 Dot，再附一句话。

> 请按 START_HERE.md 自动安装依赖，连接我的 Codex 并验证文件回传。只做接入，不报名、不发信、不发短信、不开定时任务。

拿到完整合集时，里面同名的 ZIP 就是转发件。[启动词](新用户启动词.txt) 也随合集提供。转发 ZIP 不要求接收者能访问本仓库。

## 第一次接入

1. Dot 先在本人可用的制作环境验包，按版本保留技能副本，不覆盖旧版。优先使用现有依赖，缺失时在私有目录安装 Python 包、Node.js、Playwright 驱动和所需的 Chromium。
2. 自动启动沙箱浏览器，离线点击一次并核对页面变化与截图。单独检查 Python 不代表浏览器可用。
3. 自动发现已登录 ChatGPT 的本地 Codex CLI，派一次独立核验任务。没有可用 CLI 时，Dot 用宿主提供的原生 Codex 任务继续。
4. 接收端读取 Codex 写回的文件，比较任务记录、本轮请求、技能版本、字节数及 SHA-256。重复或错轮文件会被拒绝。

需要 Python 3.9+、可写的个人目录、下载缺失组件所需的网络，以及本人可用的 Codex 环境和额度。首次使用本机时，可能需要本人在 [ChatGPT 桌面端允许 Dot 访问电脑](https://help.openai.com/en/articles/20001530-getting-started-with-your-dot) 并登录。没有本机权限时，也可用已创建且双方均可访问的私有 Codex 云环境。

[快速接入](wenlv-h5-contests/START_HERE.md) · [使用与验收](docs/使用与验收.md) · [首次设置与授权](wenlv-h5-contests/references/setup.md)

## 一场比赛怎么走

| 环节 | 完成条件 |
| --- | --- |
| [找赛](wenlv-h5-contests/references/contest.md) | 接收可玩的互动作品，目标赛道有明确现金奖，报名和交稿窗口均有效。 |
| [制作](wenlv-h5-contests/references/production.md) | Codex 实际接单，保留设计来源、文件、版本和复测结果。 |
| [实玩](wenlv-h5-contests/references/playcheck.md) | 视觉 25、交互 25、文化 20、技术稳定性 20、交付 10。至少 85 分，项目有更高要求时从高，未通关或有硬性问题就返工。 |
| [交接](wenlv-h5-contests/references/dispatch.md) | Dot 核实终版实物、评分、证据和摘要。 |
| [登录](wenlv-h5-contests/references/login.md) | 默认在原私聊提醒。本人另行授权邮件后，每轮先核对私聊及发件，再按授权请求短信。 |
| [交稿](wenlv-h5-contests/references/submit.md) | 核对身份、授权、窗口、原稿和历史，分别查报名、提交与收件状态。 |
| [跟进](wenlv-h5-contests/references/replies.md) | 按授权增量查信，去重后私聊本人，不自动回信。 |

接入测试不会建立赛事工单，也不启用真实邮箱或调度。请按本人的实际意愿单独确认这些权限。单场受阻时保留原稿，结果不明只查证。发送「停止文旅赛事自动化」要求原经办停用并核验，停止后不自动恢复。

## 从源码复核

在已安装 [Python 依赖](wenlv-h5-contests/requirements.txt) 的隔离环境中运行。

```sh
python3 -B -m unittest discover -s tests
python3 -B tools/release.py --check
```

设置 `WENLV_TEST_PYPI=1` 可额外运行联网安装测试。构建命令为 `python3 -B tools/release.py`。输出目录 `dist/` 包含技能 ZIP、完整合集、启动词和 SHA-256 清单。发布物只收录明确列出的文件。
