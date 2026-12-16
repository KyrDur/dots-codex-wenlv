# 运行状态提醒

只服务本人明确委托的持续任务。首次接包、检查连接、只找一次比赛或一次制作，沿用[首次引导](../START_HERE.md)，不宣布自动化已启动。安装技能不创建排程、监控或消息通道。

## 什么时候提醒

经办 Dot 在本人原私聊办理。每轮先查停控，再查宿主保存的排程、执行凭据和实际经办结果。对照上次状态，再判断是否需要本人操作。每项变化在原任务记录一次。平时安静，常规结果放进已授权的简报。

| 核实到的变化 | 原任务处理 |
| --- | --- |
| 持续运行首次开启 | 回读任务标识、启用状态、时区、频率及下一轮，再发一次启动提示。只列实际开启的任务，写清分工、时间和停止口令。首轮尚未执行时只说已启用。 |
| 本机离线、访问权限或 Codex 登录失效 | 只提示依赖该设备的环节。已有在线可用的环境时先核实能否直接继续。离线只需恢复连接，已授权的设备不用再次授权。 |
| 额度不足、任务异常 | 先处理可自行恢复的问题。确需本人操作时，说明影响范围和当前要做的事。仅在平台给出恢复时间时引用。意外停用时提醒核实原因，不擅自重开。 |
| 赛事登录、签署、本人验证 | 给出赛事、具体步骤、官方入口或原任务位置、已核实期限及下次检查点。按[登录交接](login.md)合并成一条。只挂起相关步骤，其他合格事项继续。 |
| 恢复 | 在原账号、原任务和原稿实测通过并已继续执行，才确认一次恢复。用户回复、设备上线、额度预计重置或单独一次巡检成功都不够。仍有其他阻碍时只报告已恢复的范围。 |
| 本人要求停止 | 先按[停用流程](dispatch.md#验收与停用)持久化停控，撤销待办，回读各原任务及在途情况。只在本次原私聊回复一次结果。已确认保留的原稿和历史可说明，仍未停妥的单列，不能提前报全部停止。 |
| 本人明确要求恢复 | 在原台账核对停止范围、未决动作与授权，按原排程重新核实，原步骤已继续后再确认恢复。不得补投、补发或恢复单独关闭的晚报。 |

状态提示默认仅发给本人原私聊。不得以升级、启动或监控为由增加邮件、收件人、验证码、报名、投稿和公开发布权限。重要事项邮件沿用[原邮件规则](mail.md)。已有同一登录、补件或配置提示时，沿用原记录和回复，不重发。

## 私聊提醒如何防重

优先在原宿主等效实现。需要本地记录时使用 `scripts/runtime.py`。该脚本校验输入、生成文案、在独占事务中认领一次提醒，不读取聊天、不修改排程、不向任何人发信。宿主负责实际查证、交付和回读。仅在真实私有环境中运行，勿把任何记录写回技能包。

`NOTICE_HOME` 是本账号、本 Dot、原私聊独占的持久目录绝对路径，和邮件防重目录分开。`ACCOUNT_SHA256` 取已核实账号、Dot 与私聊稳定标识的组合摘要。每轮从宿主复核，不能从旧库反抄。首次核实没有旧记录或在途通知，才执行一次 `runtime_notice init --confirmed-new`。已有原任务升级时先从原启用记录和历史消息建立基线，用 `--already-notified` 避免重复宣布启动。原库不明时先查证。

```sh
runtime_notice() {
  python3 -I -B scripts/runtime.py --home "$NOTICE_HOME" --account-sha256 "$ACCOUNT_SHA256" "$@"
}
runtime_notice status
runtime_notice observe "$EVENT" --continuous --owner-verified --history-checked --control running
```

确认持续委托、原私聊身份、既有通知和实际停控后才可传对应参数。原任务已发或已经并入同一事件时，给 observe 加 `--already-notified`。单场停用后不再产生该场后台提示。确认全局停妥时改用 `--control stopped`。只有本人已明确要求恢复，且控制面与原任务实测均已恢复，才用 `--control running --resume-authorized`。

每次只记录一项真实变化。事件 JSON 共用 `kind`、`at`（带时区的实查时间）及 `source_sha256`（稳定原始凭据摘要）。同一证据重放时沿用原文件。旧记录不可冒充当前状态，状态超过一小时先复查。不得粘贴原始报错、令牌、账号、验证码或报名资料。

| kind | 还需提供 |
| --- | --- |
| started | `schedules` 仅含真正启用的 main 主任务及可选 patrol 巡检、daily 晚报。每项填 `automation_id`、`enabled` 为 true、`next_run_at` 含时区的下次触发，以及北京时间 `times` 数组或 `interval_minutes` 正整数。时分可附秒。只有按间隔执行且宿主未提供下次时刻的巡检可以省略下次时间。 |
| blocked | `scope` 取 main、patrol、daily、production、global 或 case:稳定键。单场另填公开赛事简称 `label`。按核验事实填 `reason`、`action_required` 布尔值。可填已核实的公开短说明 `detail`、无私有参数的官方 HTTPS 直链 `url`、带时区的复查时间 `retry_at`，额度另可填平台确认的 `reset_at`。 |
| recovered | 原来的 `scope`，单场可带公开简称 `label`。原阻碍全部解除且原步骤已重新开始后，提供新的凭据摘要与 `continued` 为 true。 |
| stopped | `stop_verified` 为 true。后台停止优先于提示记录，即使记录库不可用也先停。 |
| resumed | 原任务标识和实查 `schedules`，以及 `continued` 为 true。本人此前单独关闭的晚报或巡检须先核实，恢复时从排程中去掉并传 `--closed-role daily` 或 `--closed-role patrol`。不把新增或更换任务当成原单恢复。 |

`reason` 可用 offline、access、codex_login、quota、login、signature、verification、failure、task_disabled、heartbeat_missing。同一范围只登记当前阻断步骤，多项同时受阻时合并说明，优先报告最急且需要本人处理的事项。自动重试中的普通异常不打扰用户。确认为意外停用需单独说明。缺失运行记录只能提示状态待核，不得写成已停止。

1. 只有本次 `send_once=true` 时，原经办立即复查停控、同场状态、本人身份、消息历史和文案后，在原私聊发送一次 `message`。只把面向用户的文字交给本人。若 `reply_only=true`，只能作为当前停止请求的直接回复，绝不排队。
2. 仅在 `send_once=true` 并实际发送后，从原私聊核对消息与目标。用返回的 `key` 和真实消息标识摘要记录回执。认领本身不证明送达。停止时的直接回复沿用当前对话，不执行 record。
3. `status` 的 `unknown` 仅供核实原消息。断线、结果不明、历史重放或并发唤醒都不得换事件键补发。停止后取消仍未执行的动作，不能借旧认领继续发送。

```sh
runtime_notice record "$KEY" --message-sha256 "$MESSAGE_SHA256"
```

## 晚报与独立检查

在[已授权简报](dispatch.md#每日简报)中只读运行快照。按原计划与真实执行分别报告，晚报任务完成不代表邮件已收到。邮件凭据以已发送、收件和附件回读为准。本次正在生成的晚报不能提前算成功。

- 沿用原 `l4-runs.json`，或由宿主另行导出同格式的 `--run-log`。快照包含 `observed_at`、`stopped`、`schedules`、`collected_runs`。只有原服务的实际执行证据可写 `provider_evidence_not_inferred_from_schedule` 为 true。
- 每个角色保留唯一 `automation_id` 和实查的 `enabled`、`next_run_at`。每次实际执行保留 `automation`、`scheduled_for`、`started_at`、完成后的 `finished_at` 与 `state`。时间带时区。状态取 DONE、RUNNING、FAILED、EXPIRED、BLOCKED 或 STOPPED。只读实查记录，预计时点、人工补办不计自动成功次数。历史成功不能证明今天已跑。
- 默认不开独立监控。本人另行授权且有独立执行环境时，监控端只读真实排程、执行历史和停控，运行 `runtime_notice watch "$RUN_LOG"`。如有明确宽限期，可以在各角色提供 `expected_since`（原轮次开始）和 `expected_by`（宽限结束）。时间来自实际排程与监控约定。缺记录只触发核查。
- `watch` 不修改提醒库，也不获发信权限。发现意外停用、失败或缺少运行凭据时，回查原提供方和人工停控。仅由有权限的经办端按照同一套防重流程提示。若整个宿主离线且没有另获授权的独立通知能力，无法保证即时通知。恢复连接后先核对真实进度。
