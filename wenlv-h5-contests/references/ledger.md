# 本地投稿台账

使用 Python 3.9 以上版本和本地 SQLite。每次命令都加以下前缀。由 Dots 从当前登录会话独立计算账号摘要，禁止从绑定文件反抄。目录须已初始化、仅当前用户可读写。不同用户和账号各用自己的目录，同一账号的全部任务共用一份台账。

```sh
python3 -B scripts/ledger.py --home "$HOME_DIR" --account-sha256 "$ACCOUNT_SHA256"
```

只有退出码为零且 JSON 完整才可采用返回结果。命令报错、没有绑定、账号切换或台账丢失时，停止外发，先查明原因。不要通过换目录、换标识、删除台账或复制数据库重新获得发送机会。

## 停止和只读检查

用户说“停止”时，Dots 立即中止待执行和排队中的外发，执行 `stop` 并用 `status` 核验全局 `stopped`。仅停止某场时用 `stop --key K`。停止会撤销对应租约和未用授权。已发出的请求无法靠本机撤回，保留原动作核对结果。收到明确恢复指令才可在对应范围用 `resume` 或 `resume --key K`。全局恢复保留单场停止，恢复后须重新获取租约和授权。

`status [--key K]` 只读返回全局状态、项目、阶段及记录。时间为 Unix 秒，等待值 -1 表示人工恢复，0 表示下次核对工作台登录，-2 表示等待设备批准。未建账时返回 `initialized=false`。状态和记录仅供当前用户查看，任何历史结果均不能充当外发许可。

## 操作顺序

1. 用 `add --key K --title T` 登记真实赛事。K 由主办方和赛事届次唯一确定，跨入口、渠道、标题变化保持相同。先查重，标识统一大小写并去除空白。
2. 用 `claim --key K [--ttl 秒数]` 获取独占租约 L。默认 900 秒，最长 3600 秒。用 `checkpoint --key K --lease L --note N [--wait-until 时间]` 保存进度。时间用含时区的 ISO 8601。等待本人登录时传 `--wait-until login`，原子保存进度并释放租约。原任务收到登录信号或下轮运行时检查同一工作台，再领用原单并复核登录和历史，不需要调用 `resume`。未登录就继续等待。登录等待不提供任何提交授权。只有确需明确恢复的事项才传 `manual`。也可直接 `release --key K --lease L`。
3. 阶段 S 取报名 `registration` 或交作品 `submission`。若须先报名，先核实报名成功。用 `freeze --key K --stage S --lease L --channel email|web --target T --review R --file P` 冻结材料。交作品另加 `--delivery PACK`，从 dispatch.md 的导出步骤取得本人已验收的记录，绝不把它作为对外附件。目标是一个官方收件地址或 HTTPS 表单网址。`--file` 可重复，须覆盖最终正文、主题、表单字段、作品链接和附件等全部内容。冻结产生私有快照及清单摘要 D。重新冻结使原授权失效。
4. 核对赛事、阶段、渠道、目标和对应材料。当本次明确授权或已有有效授权实际覆盖该清单时，用 `authorize --key K --stage S --digest D --approval M` 登记可追溯的用户消息标识 M。由 Dots 核验消息作者、内容和范围，脚本无法认证消息本身。
5. 网页阶段先核对当前官方工作台。由经办人实查后运行 `session --key K --stage S --lease L --digest D --evidence E`，默认 E 只含 seen_at（检查的 Unix 整秒）、target（已冻结的官方目标）、account_matches、original_verified、history_clear（三个布尔值，分别代表账号相符、原稿确认或确无前稿、已查历史且可以继续）和 source_ref（能回查的本次观察记录标识的 SHA-256）。不得放入凭据、账号原文或个人信息。同一租约、同一清单、五分钟内有效。账号看不到、原稿异常、结果不明确时不记录成功。只读巡检不能写这份证明，未经实查禁止填值。脚本验证字段和时效，不具备浏览器访问能力。
6. 外发前核对登录身份、停止状态和最终内容，执行 `begin --key K --stage S --lease L --digest D`。单步事务会复核快照并将本阶段锁定为 `unknown`。仅本次成功返回的 `attempt` A 和清单允许当前 Dots 立即执行一次对应动作。最后一刻复查全局及单场停止标记、租约、当前账号、目标和文件摘要。任何不一致、停止信号或中断都应放弃外发。禁止排队重放、自动重试、补发或换渠道。
7. 用 `reconcile --key K --stage S --attempt A --result R --source X --evidence P` 归档只读核对结果。X 为可回查的服务端记录标识，P 为对应原始凭证文件。R 可取 `sent`（已核实邮箱发件）、`registered`（已报名）、`submitted`（已提交）、`received`（已确认收稿）、`rejected`（未通过）或 `bounced`（退信）。无法确认时保持 `unknown`，可省略来源和凭证。退信和未通过也不会解锁本阶段。

脚本不登录、不发送、不联网核验。Dots 必须到服务端核对目标、时间、记录标识与状态。凭证快照和 SHA-256 仅用于复核原件是否改变，不能单独证明收稿。数据库与快照包含私密信息，留在当前用户运行目录，禁止打入技能包。

## 验收文件 R

在私有目录另存 UTF-8 JSON，值均来自实际材料和本轮核查。文件本身不外发。以下字段名固定。

- key 使用 add 返回的标准化标识。stage、channel、target 与本阶段实际提交完全相同。
- rules_url 为本届公告地址。deadline 为有时区的 ISO 8601 截止时刻；只有日期时用 YYYY-MM-DD 并另给 timezone 对应 IANA 时区，最后一天再查可交状态。
- files 为本阶段冻结文件名到各自 SHA-256 的映射。required 为本阶段必交的文件名数组。表单数据、作品链接和邮件正文保存在单独文件中供核对，外发时用官方指定位置，不要把邮件正文当附件。
- checks 包含 eligible、format、truthful、rights、personal_data、signing、ai_disclosure。逐项核实资格、格式、内容真实性、权属、个人信息、签署和 AI 披露，符合才写 true。不适用时在 basis 写明本届规则与证据后才判满足。缺项保持待核，禁止默认全选。
- basis 写明真实审核证据、版本和结论。交作品时另需百分制 score 和 threshold、复测记录引用 playthrough、作品文件名 work。以链接交稿时 work 指存有实际交稿链接和终版摘要的冻结文件。
- 宿主必须读取实际依据并判定内容是否真实。脚本校验字段、截止与文件摘要，无法凭一段自述判断原创、签署有效或证明真实投递。


交作品验收文件还要填写 order（原工单号）、version（整数版次）、delivery_sha256（Dot 从原任务独立记录的清单摘要）和 production_files（最终投稿文件名到验收清单中成品相对文件名的映射）。work 必须对应实玩的成品。原作、截图、封面等所有由 Codex 制作并参与交件的文件都要映射。只有报名表、邮件等经办方生成的内容可以不映射。以链接交件时使用同一份已验证的链接文件作为实玩对象。经办人核验实际线上版本。阈值为 85 至 100 的整数且不低于原工单要求。freeze、authorize 和 begin 都复核验收记录、赛事、摘要和已冻结字节。脚本不能验证是否真由本人或指定 Dot 操作，始终从受信的原会话和台账核对授权。

## 多步交件和独立验收

单步交稿、邮件和已有冻结原单保留原格式。新的多步流程仅适用于网页平台的 submission。已有正式网关继续使用原网关，直接复用下列验收和证据规则，不建立并行投递库。

1. 每份新交件保留制作与经办方独立评分。独立实玩原件包含实玩对象的 `game_sha256` 和 `views`，每个视口记录 `complete` 与 `page_errors`。单次实测可直接记录顶层 `complete`。互动应用沿用 `game_sha256` 记录实际交付件的摘要，在规定环境完成核心操作后才可标为完成。验收汇总从 `handoff` 的对应项取得工单、版本、交付摘要、制作分及两项已验收状态。加上实玩原件摘要 `acceptance_report_sha256` 和 `independent_acceptance`，后者含五项真实分数 `scores`、总分 `score`、依据 `reason` 和未解决阻断项 `blockers`。每项上限依次为 25、25、20、20、10。两份评分都需达到原门槛，独立验收有阻断不能提交。
2. 接收端执行下方命令。直接提交原件时去掉第二行里的部署参数，平台没有最终打包清单时去掉 `--packaging`。平台清单可为含 `files` 数组的 JSON，每项有 `path`、`sha256` 和 `bytes`。把返回的 `review_fields` 原样合并到验收文件 R，保留 `production_score` 和 `independent_score`，此时 `score` 为独立验收分。保留依据原件到最后一步。原单单分格式只与制作分比对。

```sh
python3 -B scripts/delivery.py check "$PACK" --key "$KEY" --pin "$PIN" --version "$VERSION" --minimum "$MINIMUM" --acceptance "$ACCEPTANCE" --evidence "$PLAY" \
  --archive "$ZIP" --dist "$DIST" --packaging "$PACKAGING"
```

3. 解包部署时 `--file` 传实际部署文件，每个文件一次，`production_files` 从冻结文件名映射到 ZIP 内相对路径，`work` 填入口文件名。源 ZIP、实玩记录和平台清单不得混进部署文件。文件名冲突时不要擅自改包，交由支持相对路径的原网关核验。若清单、实物、验收记录变化，停止办理并重新验收。
4. 多步验收文件 R 增加 `actions`，按平台实际顺序排列。从部署开始，每种动作最多一次。部署即送审且自动登记的流程可用 `["deploy","publish"]`，另有正式提交按钮时按实际先后单列 `submit`。由平台自动执行的动作不要重复列入。登录还需设备批准时加 `device_required: true`。冻结后核对授权是否覆盖整份计划及每个动作。企图追加动作或改变目标时停止，不重建工单。
5. 每个动作前查看 `status` 的 `actions`、`milestones`、`next_action` 和 `source`。主任务仍须核实停止、授权、原稿和当前账号；`next_action` 只表示顺序。对当前动作的 `session` 和 `begin` 都附加 `--action deploy`、`--action submit` 或 `--action publish`。设备验证已核实时在网页会话证据中另加 `device_verified: true`。同一范围的有效授权可沿用，每次 begin 只锁该动作，不能复用其他步骤的会话证据。
6. 每个 `attempt` 使用原始凭证及同一稳定的服务端记录标识 `--source` 调用 `reconcile`。逐项记录 `deployed`、`under_review`、`approved`、`entry_registered`、`submitted`、`published`、`received` 或 `rejected`。同一原件可证明多项事实。已批准才可办理公开。参赛登记、公开与确认收件分开核实。以各动作的凭证和里程碑核对进度，不用单个汇总字段推断完成。超时保留原尝试，取回同一动作的结果后再决定后续步骤。停止将撤销未完成的授权，不清除网关已执行的动作。
7. 等待设备批准用 `checkpoint --wait-until device`，等待值为 -2。登录与设备交接的 `--reminder-key` 固定在本轮，按[登录交接](login.md)去重。手动暂停和停控只能由明确的恢复委托解除。
