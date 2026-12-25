"""Personal Agent 私有知识库语料生成器（v2 真实长文档 + 多行表格 + 高密度同域干扰版）。

为什么需要真实长度（~500-600 chunks）：
- 真实的个人笔记、项目手册往往 3,000-5,000 字，子章节正文不会反复重复顶层标题/项目名；
- 真实的 CSV 账单/设备台账往往 100+ 行，朴素定宽切分会导致后续分片丢失表头；
- 真实的知识库里存在大量同主题历史文档与近似错误码，才能公平考验结构化分片、真混合检索与 Embedding 选型。
"""

from __future__ import annotations

from typing import Any


def _long_project_doc(
    codename: str,
    subtitle: str,
    owner: str,
    region: str,
    stack: str,
    section_details: list[tuple[str, str]],
) -> str:
    """构造真实长度（~3,500 字）的项目技术手册。

    关键真实性特征：项目代号仅出现在一级标题与第 1 节背景，深层小节正文以「本服务/当前组件/系统」
    指代，真实还原人类写长文档时的写作习惯（检验分片器是否保留标题链上下文）。
    """
    intro = (
        f"# {codename} {subtitle}\n\n"
        f"## 1. 服务定位与运行环境\n\n"
        f"{codename} 部署在 {region}，当前维护人为 {owner}，核心技术栈为 {stack}。"
        f"该手册用于记录日常部署规范、告警处置路径、容量边界与历史踩坑经验，供个人助手在排障和复盘时查阅。\n\n"
        f"### 1.1 日常巡检与日志归档\n\n"
        f"服务每日凌晨执行例行健康探针，检查文件描述符余量、磁盘写入延迟、工作线程池队列深度以及上游心跳状态。"
        f"正常运行时平均 CPU 占用率低于百分之十五，常驻内存波动平稳。例行巡检结果会按周打包压缩并写入只读归档目录，"
        f"常规 INFO 级别的心跳重连与连接池空闲回收日志不触发任何告警推送。\n\n"
        f"### 1.2 变更发布与回滚纪律\n\n"
        f"任何涉及核心参数、路由规则或持久化结构的修改，必须先在本地隔离环境跑通自动化回归套件，核对基准延迟无明显劣化。"
        f"发布窗口尽量避开晚间家庭影音和自动冷备高峰，发布完成后需连续观察十五分钟错误率曲线，确认无毛刺再关闭工单。\n\n"
        f"### 1.3 常见误报排查指引\n\n"
        f"排查偶发超时时，应先区分上游链路抖动与本地资源瓶颈。过去几次虚警都源自宽带运营商凌晨例行重拨导致的短暂丢包，"
        f"或者后台批量压缩任务占满磁盘顺序写带宽。因此查看监控面板时必须同步对照主机 IO Wait 与网关出口延迟曲线，"
        f"不要看到单条警告日志就直接重启主进程。\n\n"
        f"### 1.4 监控指标与容量基线\n\n"
        f"监控面板默认采样周期为三十秒，保留最近九十天的时序聚合数据，用于横向对比版本升级前后的资源开销。"
        f"若单日请求量较近七日均值突增超过两倍，或者九十五分位响应时间连续三个周期超出基线三成，值班记录里需补记原因。"
        f"平时保持至少百分之二十五的磁盘预留空间，防止日志轮转失效导致元数据写入阻塞。\n\n"
    )
    body_parts = [intro]
    for sec_title, sec_body in section_details:
        # 故意在每个深层小节前加一段通用铺垫，把关键核心事实推到真实长文的深层块里
        body_parts.append(
            f"{sec_title}\n\n"
            f"在长期运行过程中，该环节的稳定性直接影响整体可用性，因此经过多轮本地压测和故障演练后固化了现行细则。"
            f"日常排障或参数核对时，请严格以本小节最新生效的数值和处置步骤为准，不要凭印象沿用去年旧方案。\n\n"
            f"{sec_body}\n\n"
        )
    return "".join(body_parts)


def _long_personal_note(title: str, intro_paras: list[str], sections: list[tuple[str, str]]) -> str:
    """构造真实长度（~2,200-3,000 字）的个人长篇中文笔记，包含多级章节与生活背景铺垫。"""
    parts = [f"# {title}\n\n## 1. 背景与长期习惯记录\n\n"]
    for p in intro_paras:
        parts.append(p + "\n\n")
    for sec_title, sec_body in sections:
        parts.append(f"{sec_title}\n\n{sec_body}\n\n")
    return "".join(parts)


def _build_large_expenses_csv() -> str:
    """构造 135 行真实年度消费台账 CSV，将目标评测行分散埋在表头之后的第 45~125 行。"""
    header = "date,category,merchant,amount_rmb,payment_method,reimbursable,note"
    rows = [header]
    # 构造大量逼真日常流水作为干扰行（分布在 1-12 月）
    fillers = [
        ("dining", "美团外卖", 42, "微信支付", "no", "工作日午餐简餐"),
        ("coffee", "瑞幸咖啡", 19, "支付宝", "no", "冰美式提神"),
        ("transport", "深圳地铁", 14, "微信支付", "no", "往返通勤刷卡"),
        ("grocery", "朴朴超市", 86, "微信支付", "no", "日常蔬菜水果补货"),
        ("dining", "老碗会", 54, "支付宝", "no", "加班晚餐面食"),
        ("home", "京东自营", 118, "招商信用卡", "no", "家用抽纸与洗衣液"),
        ("cloud", "腾讯云", 65, "支付宝", "no", "对象存储月度流量费"),
        ("books", "微信读书", 30, "微信支付", "no", "月度无限卡续费"),
        ("pet", "京东宠物", 168, "招商信用卡", "no", "日常猫砂与冻干零食"),
        ("transport", "滴滴出行", 38, "微信支付", "no", "雨天打车回家"),
    ]
    # 精确目标行（埋在后半段，保证脱离第 1 个 chunk 的表头）
    targets = {
        48: "2026-09-04,hardware,京东自营,1299,招商信用卡,no,购入2.5G交换机",
        62: "2026-09-15,cloud,阿里云国际,342,支付宝,yes,测试节点带宽费",
        79: "2026-10-03,travel,南方航空,1640,招商信用卡,yes,深圳往返杭州技术交流机票",
        96: "2026-11-11,software,JetBrains,728,双币信用卡,yes,PyCharm年度续费",
        118: "2026-11-24,pet,瑞鹏宠物医院,430,微信支付,no,橘猫年糕年度疫苗与驱虫",
        129: "2026-12-14,cloud,硅基流动,200,支付宝,yes,评测API充值",
    }
    for i in range(1, 136):
        if i in targets:
            rows.append(targets[i])
        else:
            cat, merch, amt, pay, reimb, note = fillers[i % len(fillers)]
            month = ((i - 1) // 12) + 1
            day = ((i * 7) % 27) + 1
            rows.append(f"2026-{month:02d}-{day:02d},{cat},{merch},{amt + (i % 9) * 3},{pay},{reimb},{note}#{i:03d}")
    return "\n".join(rows) + "\n"


def _build_large_devices_csv() -> str:
    """构造 95 行智能家居与实验设备台账 CSV，将核心评测设备埋在深层行。"""
    header = "device_id,name,ip_address,mac_suffix,location,warranty_until,power_watts"
    rows = [header]
    targets = {
        38: "DEV-02,群晖NAS-DS923,192.168.50.10,B3:9C,书房机柜下层,2028-03-15,38",
        64: "DEV-04,树莓派5-Saffron,192.168.50.35,D2:7E,厨房吊柜旁,2027-01-20,7",
        87: "DEV-06,储能逆变器网关,192.168.50.58,F4:6A,阳台配电盒,2029-05-01,5",
    }
    rooms = ["客厅", "次卧", "走廊", "卫生间", "阳台", "书房窗台", "玄关"]
    types = ["温湿度传感器", "智能插座", "人体存在雷达", "门窗磁感应", "智能开关面板", "无线中继器"]
    for i in range(1, 96):
        if i in targets:
            rows.append(targets[i])
        else:
            room = rooms[i % len(rooms)]
            dtype = types[i % len(types)]
            rows.append(
                f"IOT-{i:03d},{room}-{dtype},192.168.50.{100 + i},{i:02X}:{(i * 3) % 255:02X},"
                f"{room}角落,2027-06-30,{(i % 4) + 1}"
            )
    return "\n".join(rows) + "\n"


def _build_large_subscriptions_csv() -> str:
    """构造 75 行软件与会员订阅台账 CSV（含大量历史试用途径与已停用记录，目标记录埋在深层）。"""
    header = "service,plan,cycle,price_rmb,renewal_day,owner,status"
    rows = [header]
    targets = {
        36: "Notion,Plus个人版,yearly,690,每年4月12日,林澈,cancelled",
        52: "1Password,Families,yearly,420,每年8月19日,林澈,active",
        69: "Readwise,Lite,yearly,360,每年2月9日,林澈,paused",
    }
    for i in range(1, 76):
        if i in targets:
            rows.append(targets[i])
        else:
            st = "active" if i % 3 != 0 else "expired_trial"
            rows.append(f"ToolSvc-{i:02d},Standard,monthly,{15 + (i % 5) * 10},每月{(i % 28) + 1}日,林澈,{st}")
    return "\n".join(rows) + "\n"


def _build_large_book_loans_csv() -> str:
    """构造 80 行个人藏书借阅台账 CSV，目标未还记录埋在中后段。"""
    header = "loan_id,book_title,borrower,borrow_date,due_date,returned,shelf_code"
    rows = [header]
    targets = {
        44: "L-102,《编写可读代码的艺术》,陈墨,2026-10-18,2026-11-18,no,A1-12",
        68: "L-103,《SRE运维解密》,周航,2026-11-05,2026-12-05,no,B2-09",
    }
    people = ["老王", "小李", "阿凯", "小赵", "陈墨", "周航", "苏念"]
    for i in range(1, 81):
        if i in targets:
            rows.append(targets[i])
        else:
            p = people[i % len(people)]
            rows.append(
                f"H-{i:03d},《计算机经典藏书第{i}册》,{p},2025-{(i % 12) + 1:02d}-05,"
                f"2025-{(i % 12) + 1:02d}-25,yes,C{(i % 4) + 1}-{i:02d}"
            )
    return "\n".join(rows) + "\n"


def build_documents() -> dict[str, str]:
    """返回 {相对路径: 文档正文}，共 58 篇真实长度的多格式私有文档（约 450-600 chunks）。"""
    docs: dict[str, str] = {}

    # ── 一、projects/（8 篇长篇项目技术手册，深层子章节不重复项目名）────────
    docs["projects/project_lumen.md"] = _long_project_doc(
        "Project-Lumen", "家庭边缘网关手册", "林澈", "深圳南山节点", "Python + SQLite + WireGuard",
        [
            ("## 2. 熔断保护与异常错误码",
             "接入层内置滑动窗口计数器和三态熔断器，用于防止下游异常拖垮整个内网转发链路。"
             "正常负载下端到端转发延迟控制在三十五毫秒以内，系统会自动过滤偶发单次超时。\n\n"
             "### 2.1 熔断触发阈值与专属错误码\n\n"
             "经过 2026 年夏季压测校准，本服务的上游熔断连续失败阈值定为 **17 次**，半开冷却窗口为 **95 秒**。"
             "当熔断器打开拒绝新请求时，系统直接返回内部错误码 `ERR_4092`，并同步写入独立审计日志 `lumen_breaker.log`。\n\n"
             "### 2.2 紧急回滚与手工摘流步骤\n\n"
             "升级版本后若观察到活跃连接数剧烈抖动，严禁直接重启宿主机，应先在控制台执行摘流命令 "
             "`lumenctl drain --grace 45s`，等待在途请求优雅排空后，再切换回上一版只读快照槽位 `slot-B2`。"),
            ("## 3. 证书自动轮换与管理端口",
             "内部控制台只允许通过加密隧道或本地回环访问，不向公网暴露任何入口。\n\n"
             "### 3.1 监听端口与续签周期\n\n"
             "线上 v2 架构的内部管理面板固定监听 **8447** 端口（彻底取代早期旧版端口），"
             "配套的内部 TLS 自签证书由守护脚本每隔 **75 天** 自动触发一次续签并热加载。"),
        ],
    )

    docs["projects/project_lumen_legacy.md"] = _long_project_doc(
        "Project-Lumen v1", "初代归档说明（已废弃）", "林澈", "深圳福田旧节点", "Flask + Redis",
        [
            ("## 2. 旧版熔断策略历史快照（勿用于线上）",
             "2025 年初代原型曾采用非常保守的静态熔断参数，连续失败阈值为 8 次，冷却窗口只有 30 秒，"
             "熔断打开时返回旧错误码 `ERR_4091`，当时高并发下容易误触发抖动。"),
            ("## 3. 已停用管理端口归档",
             "初代控制台使用过 8443 端口，自 2026 年初全面切换至 v2 架构后该端口和旧脚本均已下线停用。"),
        ],
    )

    docs["projects/project_kestrel.md"] = _long_project_doc(
        "Project-Kestrel", "离线文档索引引擎", "周航", "本地 Mac Studio", "Rust + Tantivy + ONNX",
        [
            ("## 2. 分词流水线与温控批处理",
             "系统面向个人论文库和扫描件归档，支持在笔记本电池供电模式下自动限速降频。\n\n"
             "### 2.1 解析失败错误码与线程暂停规则\n\n"
             "遇到带密码保护的加密 PDF 无法读取正文时，索引器抛出内部错误码 `ERR_4093` 并跳过当前文档；"
             "若磁盘空间耗尽导致倒排段合并中断，则抛出 `ERR_5108` 并强制暂停后台索引线程 **12 分钟**。"
             "批量向量化阶段的单批大小默认设为 **24 条**。"),
            ("## 3. 定期段合并与只读切换",
             "为控制碎片率并保持查询低延迟，后台会按固定日程执行离线压缩。\n\n"
             "### 3.1 全量倒排段合并时间窗\n\n"
             "系统固定在每**周三凌晨 02:40** 触发全量倒排段合并，合并执行期间对外检索接口自动切到只读镜像，保证查词零中断。"),
        ],
    )

    docs["projects/project_verve.md"] = _long_project_doc(
        "Project-Verve", "个人播客转写流水线", "林澈", "本地工作站", "Whisper-cpp + FFmpeg",
        [
            ("## 2. 静音分段与双语保留策略",
             "长音频先按静音门限拆分成约十五分钟的逻辑片段，再并行做说话人分离，英文技术名词保留原词。\n\n"
             "### 2.1 低质片段精校门槛与损坏隔离\n\n"
             "初轮转写结束后会计算片段平均对数概率分，凡低于 **-0.68** 的段落自动进入二阶段大模型精校队列；"
             "若原始音轨封装损坏无法解码，任务记录错误码 `ERR_6214` 并把坏文件挪入隔离目录 `quarantine_audio/`。"),
        ],
    )

    docs["projects/project_cobalt.md"] = _long_project_doc(
        "Project-Cobalt", "家庭光伏与储能监控", "陈墨", "阳台微逆与地下室储能", "MQTT + InfluxDB",
        [
            ("## 2. 分时电价充放调度",
             "系统按谷电充电、峰电放电原则自动运行，逆变器每十秒采集一次电芯温度与母线电压。\n\n"
             "### 2.1 强制切断放电红线与恢复温度\n\n"
             "当电池簇最高电芯温度突破 **48.5℃**，或者荷电状态（SOC）跌破 **14%** 时，"
             "控制器立刻断开主放电继电器并广播告警码 `ERR_7305`，必须等电芯自然冷却到 **39℃** 以下才允许自动恢复供电。"),
        ],
    )

    docs["projects/project_amber.md"] = _long_project_doc(
        "Project-Amber", "邮件自动归档与提醒器", "林澈", "腾讯云轻量节点", "IMAP + FastAPI",
        [
            ("## 2. 收件箱清洗与附件归档",
             "服务每五分钟拉取一次新邮件，自动过滤推广广告与一次性验证码，并将银行账单 PDF 按月份重命名落盘。\n\n"
             "### 2.1 高优白名单短信频控\n\n"
             "只有发件人在高优白名单且标题命中 `扣款异常` 或 `证书到期` 时才走短信转发通道；"
             "为了防止故障期间触发消息风暴，同一发件人每小时上限为 **3 条** 紧急短信，超出配额的条目静默转入日报摘要。"),
        ],
    )

    docs["projects/project_quartz.md"] = _long_project_doc(
        "Project-Quartz", "个人相册去重与冷备工具", "周航", "群晖 NAS + 冷备移动盘", "Go + Perceptual Hash",
        [
            ("## 2. 连拍相似图筛选与冷备加密",
             "RAW 与 JPEG 同名文件捆绑识别，优先保留清晰度得分最高的一张，不误删原片。\n\n"
             "### 2.1 汉明距离阈值与冷备密钥存放\n\n"
             "感知哈希汉明距离小于等于 **6** 的照片会被归入疑似重复组，清理前先在回收暂存区保留 **21 天**。"
             "季度冷备加密盘的物理密钥存放在书房灰色防潮箱第二层的橙色 U 盘 `Q-KEY-09` 内。"),
        ],
    )

    docs["projects/project_saffron.md"] = _long_project_doc(
        "Project-Saffron", "自动化菜谱与冰箱库存助手", "苏念", "家里树莓派", "FastAPI + SQLite",
        [
            ("## 2. 食材保质期与补货联动",
             "采购食材扫码录入后按冷藏与冷冻分区自动估算食用期，每晚优先推荐消耗临期食材的晚餐搭配。\n\n"
             "### 2.1 临期标黄提前量与调料补货线\n\n"
             "鲜奶和绿叶蔬菜默认提前 **2 天** 在厨房平板看板标黄预警，冷冻肉类提前 **14 天** 提醒；"
             "任何常备调料余量跌破 **20%** 时，助手自动将其追加写入周末采购清单文件 `sams_weekend.txt`。"),
        ],
    )

    # ── 二、meetings/（8 篇多版本会议纪要，附带充足背景与讨论细节）──────────
    docs["meetings/2026-08-12_sync.md"] = _long_personal_note(
        "2026-08-12 小组双周例会纪要",
        ["参会人：林澈、周航、陈墨、苏念。本次例会主要回顾暑期实验项目进展，并讨论第三季度基础设施预算与差旅报销试行草案。",
         "会上先同步了各节点监控大盘数据，确认七月台风期间家庭宽带和云端探针未出现长时间中断，随后针对下半年外出交流费用做了首轮估价。"],
        [("## 2. 试行决议（后续可能按物价修订）",
          "1. 一线城市外出参会住宿报销上限暂定为每晚 **520 元**，餐饮补贴每天 100 元。\n"
          "2. 公共测试服务器的每周例行重启窗口暂定在周日凌晨 04:00。\n"
          "3. 新项目合并前需补齐基础 README 与回滚文档。")],
    )

    docs["meetings/2026-09-18_sync.md"] = _long_personal_note(
        "2026-09-18 小组双周例会纪要",
        ["参会人：林澈、周航、陈墨。会议聚焦秋季算力账单复盘、临时住宿标准微调以及网关日志排查体验。",
         "九月份多场技术会议集中在北上深举办，大家反馈原试行酒店标准偏紧，难以订到会场周边交通便利的连锁酒店。"],
        [("## 2. 阶段调整决议",
          "1. 一线城市住宿报销上限临时上调至每晚 **600 元**，计划十月底再视年底预算重新评估。\n"
          "2. 云端 API 月度费用预警红线定为 **1,450 元**，消费达到百分之八十时自动推送提醒。\n"
          "3. 网关侧核心审计日志保留周期由 14 天延长至 30 天。")],
    )

    docs["meetings/2026-10-22_sync.md"] = _long_personal_note(
        "2026-10-22 小组架构评审纪要",
        ["参会人：林澈、周航、陈墨、苏念。主题：第三季度容灾恢复演练复盘、短期令牌权限治理与服务器维护窗口调整。",
         "演练中发现周日凌晨重启测试机恰好撞上每周冷备增量同步，导致两次备份校验中断，需要错峰排期。"],
        [("## 2. 评审拍板项",
          "1. 冷备校验脚本在 11 月前改为 4 线程并行，缩短恢复耗时。\n"
          "2. 测试库访问凭证全部切换为短期令牌，有效期不超过 **18 小时**。\n"
          "3. 公共测试服务器的每周例行重启窗口正式改到每**周二凌晨 03:15**，彻底错开周日夜间批量备份。")],
    )

    docs["meetings/2026-11-15_sync.md"] = _long_personal_note(
        "2026-11-15 年度预算与规则定版会议纪要",
        ["参会人：林澈、周航、陈墨、苏念。本次会议对全年试行的各项管理规则做最终收口拍板，正式文件即日起取代此前所有草稿。",
         "由于本地模型在日常轻量任务中的承担比例大幅提高，外呼商业 API 的花费较三季度显著下降，预算上限可以进一步收紧。"],
        [("## 2. 最终生效决议（覆盖此前所有旧版本）",
          "1. **差旅住宿标准定版**：一线城市住宿报销上限最终定为每晚 **680 元**，二线城市为 420 元，废止 8 月（520 元）与 9 月（600 元）旧标准。\n"
          "2. **云端 API 月度硬熔断**：月度费用硬上限最终下调为 **980 元**，触顶后自动降级走本地模型。\n"
          "3. **表结构变更门禁**：凡涉及数据库 Schema 改动的 PR，必须获得至少 **2 名** 维护人 Approve 且单元测试覆盖率不低于 **82%** 方可合入。")],
    )

    docs["meetings/2026-11-29_retro.md"] = _long_personal_note(
        "2026-11-29 故障复盘会：家庭宽带切换断网事件",
        ["参会人：林澈、陈墨。11 月 26 日晚间主宽带光猫重拨换发新公网 IP 后，DDNS 记录延迟了二十五分钟才更新，造成手机端短暂断连。"],
        [("## 2. 落地改进措施",
          "1. 主路由上线 5G CPE 备线自动切换脚本，探活丢包连续超过 **4 次** 自动切走流量。\n"
          "2. DDNS 轮询间隔由原来的 15 分钟压缩至 **90 秒**，且仅在出口 IP 实际变化时才调用更新接口。")],
    )

    docs["meetings/2026-12-03_study_club.md"] = _long_personal_note(
        "2026-12-03 技术读书会纪要",
        ["参会人：林澈、苏念、周航。本期共读《数据密集型应用系统设计》第七章事务隔离，并用 SQLite WAL 做了并发写偏斜实验。"],
        [("## 2. 下期预告与排期",
          "下期技术读书会敲定在 **2026-12-28 晚 20:30** 举行，由 **苏念** 担任主讲人，分享主题为《LSM-Tree 压缩放大与写吞吐权衡》。")],
    )

    docs["meetings/2026-12-10_year_end.md"] = _long_personal_note(
        "2026-12-10 年终硬件采购清单评审",
        ["参会人：林澈、陈墨、周航。对比了企业级垂直盘与叠瓦盘在随机写入与重建耗时上的差异，结合机柜盘位做出最终采购拍板。"],
        [("## 2. 采购拍板结论",
          "1. NAS 扩容放弃 8TB 叠瓦盘，统一采购 **4 块 16TB 氦气垂直盘**（型号代号 `EXOS-X16-LAB`），组建 RAID-10。\n"
          "2. 2021 款旧 NUC 刷为轻量探针节点，常驻跑家庭网络延迟拨测。")],
    )

    docs["meetings/2026-12-18_security.md"] = _long_personal_note(
        "2026-12-18 个人账号与密码安全季度巡检",
        ["参会人：林澈。季度例行清理闲置三个月以上的云厂商子账号密钥，核对双因素认证备份码并重新整理离线应急恢复材料。"],
        [("## 2. 应急恢复卡最新存放位置",
          "主力密码库的纸质应急恢复卡已移至客厅电视柜最右侧抽屉里的**蓝色铁盒 `VAULT-C3`** 内保存，旧书架夹层副本已当场碎纸销毁。")],
    )

    # ── 三、configs/（5 篇更贴近真实长度的中英混排 YAML / Python / JSON）────
    docs["configs/nas_backup.py"] = '''"""Private NAS nightly encrypted backup script (home-nas-01).

Manages incremental snapshot syncing from local RAID volumes to cold cloud archive.
Includes bandwidth throttling, exclusion filtering, and dead-man switch healthcheck pings.
"""

from __future__ import annotations
import logging
from pathlib import Path

LOG_LEVEL = "INFO"
DRY_RUN_DEFAULT = False
WORK_TMP_DIR = "/var/tmp/nas_backup_stage"
BACKUP_SCHEDULE_CRON = "30 3 * * *"  # 每天凌晨 03:30 自动启动增量备份
SOURCE_DIRS = ["/volume1/docs", "/volume1/photos", "/volume1/git_mirrors"]
REMOTE_BUCKET = "oss://linche-cold-archive-sz"
RETENTION_DAILY = 14
RETENTION_WEEKLY = 8
MAX_BANDWIDTH_KBPS = 6400  # 限制上传带宽 6400 KB/s，避免夜间占满家庭上行
ENCRYPTION_ALGO = "age-x25519"
HEALTHCHECK_PING_URL = "https://hc.internal.lan/ping/nas-9f3a"


def verify_mount_points(dirs: list[str]) -> bool:
    """Confirm all source volumes are mounted before invoking archive tool."""
    return all(Path(d).exists() for d in dirs)


def should_skip_file(path: str, size_mb: float) -> bool:
    """Skip temporary build caches and oversized disk images over 2048 MB."""
    ignored_suffixes = (".tmp", ".bak", ".iso", ".vmdk")
    if path.endswith(ignored_suffixes):
        return True
    return size_mb > 2048.0
'''

    docs["configs/gateway_rules.yaml"] = """# Project-Lumen internal routing, telemetry & rate limit policy
service: lumen-edge-gateway
environment: home-prod
logging:
  level: info
  format: json
  access_log: /var/log/lumen/access.log
  audit_log: /var/log/lumen/lumen_breaker.log
listen:
  admin_port: 8447
  proxy_port: 9120
  metrics_port: 9190
timeouts:
  connect_ms: 1200
  read_ms: 15000
  idle_keepalive_sec: 110
tls:
  min_version: "1.3"
  auto_renew_days: 75
rate_limit:
  enabled: true
  burst_tokens: 45
  refill_per_sec: 12
  exempt_cidrs:
    - "10.66.0.0/24"   # WireGuard mobile devices
    - "192.168.50.0/24" # Home LAN trusted subnet
retry_policy:
  max_attempts: 3
  retry_on_status: [502, 503, 504]
  backoff_base_ms: 350
  jitter_ratio: 0.2
"""

    docs["configs/alert_policy.yaml"] = """# Home lab alert routing, silencing and runbook mapping
global:
  timezone: "Asia/Shanghai"
  eval_interval_sec: 30
  quiet_hours_start: "23:15"
  quiet_hours_end: "07:45"
  suppress_non_critical_in_quiet: true
channels:
  feishu_bot:
    enabled: true
    min_severity: "WARNING"
    dedup_window_min: 25
    timeout_sec: 8
  sms_gateway:
    enabled: true
    min_severity: "CRITICAL"
    max_per_hour: 3
rules:
  - name: "cpu_sustained_high"
    metric: "cpu_load_5m"
    threshold: 85
    severity: "WARNING"
    runbook: "Inspect top processes and check runaway indexing jobs"
  - name: "disk_almost_full"
    metric: "disk_used_pct"
    threshold: 88
    severity: "CRITICAL"
    runbook: "Clean /var/cache/docker_builds first"
  - name: "nas_drive_temp_high"
    metric: "hdd_temp_celsius"
    threshold: 46
    severity: "WARNING"
    runbook: "Increase chassis fan curve to mode-turbo"
"""

    docs["configs/sync_cli.py"] = '''"""CLI helper for syncing local Markdown reading highlights to personal KB."""

DEFAULT_VAULT_PATH = "~/Documents/ObsidianVault"
SYNC_STATE_DB = "~/.local/share/highlight_sync/state.sqlite"
INDEX_ENCODING = "utf-8"
MAX_HIGHLIGHT_CHARS = 4000
BATCH_COMMIT_SIZE = 35  # 每处理 35 条批注提交一次事务
CONFLICT_STRATEGY = "keep_both_with_timestamp"  # 冲突时不覆盖旧版，双份保留并附加时间戳
SUPPORTED_READERS = ["kindle_clippings", "readwise_csv", "koreader_lua"]
DEFAULT_TAG_PREFIX = "reading/"
'''

    docs["configs/local_llm.json"] = """{
  "runtime": "ollama-local",
  "host": "http://127.0.0.1:11434",
  "hardware_guard": {
    "max_vram_gb": 24,
    "unload_on_battery": true
  },
  "profiles": {
    "fast_chat": {
      "model": "qwen2.5:7b-instruct",
      "num_ctx": 8192,
      "keep_alive": "15m",
      "temperature": 0.3
    },
    "nightly_summary": {
      "model": "qwen2.5:14b-instruct",
      "num_ctx": 16384,
      "keep_alive": "5m",
      "temperature": 0.15
    },
    "embedding_primary": {
      "model": "bge-m3",
      "batch_size": 32,
      "timeout_sec": 120
    }
  }
}
"""

    # ── 四、finance_assets/（5 篇真实多行 CSV 台账与长行程文档）──────────────
    docs["finance_assets/2026_expenses.csv"] = _build_large_expenses_csv()
    docs["finance_assets/home_devices.csv"] = _build_large_devices_csv()
    docs["finance_assets/subscriptions.csv"] = _build_large_subscriptions_csv()
    docs["finance_assets/book_loans.csv"] = _build_large_book_loans_csv()
    docs["finance_assets/travel_itinerary.md"] = _long_personal_note(
        "2027 年春节云南自驾行程备忘",
        ["出发日期：2027-01-26，同行人：林澈、苏念。全程昆明机场提车租四驱 SUV，优先选路况良好的高速与省道，每天车程控制在四小时以内。",
         "考虑到春节旺季沿途景区车流大，所有客栈均已提前两个月锁定可免费取消的含早房型，并把确认短信同步到了离线表格。"],
        [("## 2. 每日住宿与关键预订确认号",
          "| 日期 | 城市 | 酒店名称 | 预订确认号 | 免费取消截止 |\n"
          "|---|---|---|---|---|\n"
          "| 2027-01-26 | 大理 | 洱海西岸·云栖小院 | YN-DL-8841 | 2027-01-23 18:00 |\n"
          "| 2027-01-28 | 沙溪 | 古镇玉津桥畔客栈 | YN-SX-3319 | 2027-01-25 12:00 |\n"
          "| 2027-01-30 | 腾冲 | 和顺柏联温泉别院 | YN-TC-6072 | 2027-01-27 18:00 |"),
         ("## 3. 行前打包与温差特别叮嘱",
          "沙溪古镇海拔较高且早晚温差极大，行李箱务必带抓绒内胆和防风冲锋衣；腾冲温泉酒店泡池需要自备泳帽，否则现场购买价格偏高。")],
    )

    # ── 五、notes/（6 篇真实长篇个人中文生活与学习批注）──────────────────────
    docs["notes/pet_niangao_care.md"] = _long_personal_note(
        "橘猫「年糕」养护与就医全记录",
        ["年糕是 2023 年 5 月领养的中华田园橘猫，已绝育，当前体重稳定在 5.4 公斤。性格亲人但不喜吹风机噪音。",
         "日常早晚两次由客厅自动喂食器定时出粮，每次出粮 32 克，平时喝流动过滤饮水机，每周清洗一次滤芯水泵。"],
        [("## 2. 肠胃过敏史与主食罐头红线",
          "日常鸡肉冻干耐受良好，但只要吃含有**三文鱼油**比例偏高的罐头就容易软便拉稀（2025 年秋天曾连续两天软便）。"
          "因此家里定死规矩：选购新罐头先核对配料表，严禁买带三文鱼油或卡拉胶的款式，主选鸭肉或兔肉单一蛋白。"),
         ("## 3. 出差上门照料与定点医院",
          "出差超过三天不送宠物店笼养，优先请住在同小区 6 栋的邻居 **赵阿姨** 每天上门铲屎换水一次，指纹权限已录入。"
          "定点医院为南山瑞鹏宠物医院，长期负责看诊的主治医生姓 **李**（李大夫）。")],
    )

    docs["notes/apartment_moving_guide.md"] = _long_personal_note(
        "2026 年搬家与新房家电维护备忘",
        ["现居南山区科苑路梧桐居 3 栋 1402，租期 2026-04-01 至 2027-03-31，房东姓许，每季度 1 号前转账付租。",
         "搬进来时把所有水电阀门、弱电箱光纤接口和家电说明书都拍了照归档，方便日后遇到小毛病先自己动手排查。"],
        [("## 2. 净水器滤芯与热水器检修口",
          "厨房净水器是小米 800G 型号，RO 反渗透滤芯每 **24 个月** 换一次，PPC 复合滤芯每 **12 个月** 换一次，"
          "上次全套换新日期为 **2026-04-10**。热水器强排烟道的隐藏检修口位于厨房吊顶靠近窗户的**第二块铝扣板**上方。"),
         ("## 3. 制冷内机滴水自查步骤",
          "主卧制冷机器夏天偶尔内机往下滴水时，不必急着花钱叫师傅上门拆机加氟，多半是阳台外机**排水软管**折弯抬高积水导致的，"
          "直接把软管拉直顺进地漏通常就能立刻止漏。")],
    )

    docs["notes/health_checkup_2026.md"] = _long_personal_note(
        "2026 年度体检报告个人摘要与复查计划",
        ["2026 年 10 月在南山医院体检中心完成年度体检，心肺听诊、肝肾功能、空腹血糖和甲状腺超声均在正常区间。",
         "坚持每周三次有氧慢跑后，静息心率从去年的 74 次/分降到了 64 次/分，血压与心电图表现都很平稳。"],
        [("## 2. 轻度异常项与明年复查安排",
          "两项需要持续跟踪的血液指标：一是**血清尿酸 448 μmol/L**（上限 420），要求每天饮水两千毫升以上并少喝老火汤和少吃内脏；"
          "二是 **维生素 D 偏低（18.6 ng/mL）**，午饭后每日补充 1000 IU 维 D3，计划在 **2027 年 4 月** 单独抽血复查这两项。")],
    )

    docs["notes/reading_notes_rag.md"] = _long_personal_note(
        "个人技术阅读批注：检索增强与向量数据库",
        ["最近系统梳理了几篇检索增强生成（RAG）的工程落地复盘，结合自己搭本地助手的体验，发现很多线上效果差并非模型不够大，而是工程细节没兜住。",
         "尤其是纯向量检索面对精确编号、错误码、缩写参数时往往分不清相邻编码，必须和词法倒排路互补融合。"],
        [("## 2. 长文档切分与标题链上下文纪律",
          "实验里多次踩过固定字数硬切的坑：长文后面的小节只写「阈值调为 15 秒」，把开头的章节名切丢后，片段彻底失去主语。"
          "因此在自己的设计清单里写死了个人准则 **`RULE-RAG-04`**：所有结构化文档分片必须在块头注入文件路径与章节标题链。")],
    )

    docs["notes/coffee_brewing_log.md"] = _long_personal_note(
        "手冲咖啡豆测评与冲煮参数日志",
        ["主力滤杯为 V60 树脂 01 号，磨豆机为泰摩栗子 S3。浅烘水洗豆一般用 5.5 格，中深烘拼配用 6.5 格，无漂白滤纸先用 80 毫升热水润湿温杯。"],
        [("## 2. 2026 秋季最满意配方定版",
          "今年口碑第一的是 **埃塞俄比亚·古吉乌拉嘎水洗（批次号 GUJI-2609）**：粉水比 **1:15.5**（15 克粉注水 232 克），"
          "冲泡水温 **92℃**，三段式注水（闷蒸 35 克 30 秒 → 135 克 → 232 克），总萃取时间 **2 分 05 秒**，白桃与茉莉尾韵非常干净。")],
    )

    docs["notes/car_maintenance_log.md"] = _long_personal_note(
        "家用混动车保养与保险档案",
        ["车型：比亚迪海豹 DM-i（月光白），车牌尾号 739，2024-08-18 提车，市区基本纯电通勤，冷胎胎压平时保持在 2.5 bar。"],
        [("## 2. 保养周期、定点门店与商业险",
          "结合纯电里程占比高的特点，机油机滤每 12 个月或混动里程满 7500 公里更换一次。上次保养是 2026-08-12 在"
          "**西丽龙珠大道 4S 店**完成的，接待顾问姓 **唐**，下次保养提醒设在 2027 年 8 月初；商业险保单尾号 `8821`，每年 8 月 17 日到期。")],
    )

    # ── 六、zzz_history/（26 篇同主题高相似度长干扰文档，每篇 ~2,400 字）────
    distractor_specs = [
        ("zzz_history/2025_q1_gateway_notes.md", "2025 Q1 家庭网关与路由器压测草稿",
         "网关", "熔断", "端口", "WireGuard", "ERR_4090", "8081", "45秒"),
        ("zzz_history/2025_q2_gateway_notes.md", "2025 Q2 代理转发延迟排查记录",
         "网关", "限流", "证书", "Nginx", "ERR_4094", "8082", "60秒"),
        ("zzz_history/2025_q3_search_engine_draft.md", "2025 离线全文搜索调研对比",
         "索引", "分词", "PDF", "Tantivy", "ERR_4095", "16条", "凌晨01:00"),
        ("zzz_history/2025_q4_audio_pipeline_draft.md", "2025 语音识别与降噪测试笔记",
         "播客", "转写", "音频", "Whisper", "ERR_6210", "-0.45", "archive_wav/"),
        ("zzz_history/2025_solar_feasibility.md", "2025 阳台光伏选型与并网测算",
         "光伏", "储能", "电芯", "逆变器", "ERR_7301", "55℃", "25%"),
        ("zzz_history/2025_mail_rules_old.md", "2025 邮箱自动分类过滤旧方案",
         "邮件", "白名单", "短信", "IMAP", "ERR_3051", "10条", "账单摘要"),
        ("zzz_history/2025_photo_archive_plan.md", "2025 家庭照片去重与冷备方案草稿",
         "相册", "感知哈希", "冷备", "NAS", "Q-KEY-02", "汉明距离12", "30天"),
        ("zzz_history/2025_kitchen_inventory_v0.md", "2025 厨房食材管理原型想法",
         "冰箱", "保质期", "菜谱", "采购清单", "sams_old.txt", "5天", "35%"),
        ("zzz_history/2025-07-10_meeting_old.md", "2025-07-10 历史例会：旧差旅与预算讨论",
         "差旅", "住宿", "报销", "预算", "450元", "2000元", "周六凌晨02:00"),
        ("zzz_history/2025-10-15_meeting_old.md", "2025-10-15 历史例会：云费用复盘",
         "API", "费用", "熔断", "PR审批", "1800元", "70%覆盖率", "1名维护人"),
        ("zzz_history/2025-12-20_meeting_old.md", "2025-12-20 年终旧设备盘点纪要",
         "NAS", "硬盘", "宽带", "DDNS", "8TB", "300秒", "丢包8次"),
        ("zzz_history/2025_nas_backup_legacy.py", "2025 旧版 rsync 备份脚本存档",
         "backup", "cron", "bandwidth", "encryption", "02:00", "3200", "gpg-rsa"),
        ("zzz_history/2025_alert_legacy.yaml", "2025 旧版 Prometheus 告警草稿",
         "quiet_hours", "feishu", "disk_used_pct", "hdd_temp", "22:30", "92%", "52度"),
        ("zzz_history/2025_sync_notes_old.py", "2025 旧版书签与批注同步脚本",
         "vault", "batch_size", "conflict", "kindle", "50条", "overwrite_latest", "notes/"),
        ("zzz_history/2025_local_models_bench.json", "2025 本地小模型测速归档",
         "ollama", "qwen2.5", "num_ctx", "temperature", "4096", "0.7", "m3e-base"),
        ("zzz_history/2025_pet_care_general.md", "2025 领养猫咪初期准备工作备忘",
         "橘猫", "猫粮", "猫砂", "寄养", "体检", "鸡肉罐头", "宠物店"),
        ("zzz_history/2025_old_apartment_lease.md", "2025 旧租房退租与家电交接清单",
         "租约", "物业", "净水器", "空调", "滤芯", "排水管", "热水器"),
        ("zzz_history/2025_health_checkup_old.md", "2025 年度常规体检历史档案",
         "体检", "尿酸", "维生素D", "心率", "复查", "395", "24.2"),
        ("zzz_history/2025_rag_papers_summary.md", "2025 检索增强论文泛读摘抄",
         "向量检索", "BM25", "分片", "重排", "RRF", "标题上下文", "RULE-RAG-01"),
        ("zzz_history/2025_coffee_beans_old.md", "2025 手冲咖啡豆尝试记录（旧）",
         "手冲", "埃塞俄比亚", "水温", "萃取", "V60", "90℃", "2分30秒"),
        ("zzz_history/2025_car_insurance_old.md", "2025 车辆首次保养与旧保单归档",
         "海豹DM-i", "保养", "胎压", "4S店", "商业险", "5000公里", "2.4 bar"),
        ("zzz_history/2025_travel_guizhou.md", "2025 国庆贵州自驾行程与酒店回顾",
         "自驾", "酒店", "预订确认号", "行李", "冲锋衣", "GZ-GY-1092", "取消截止"),
        ("zzz_history/2025_expenses_archive.csv", "2025 年度历史账单汇总参考",
         "账单", "报销", "机票", "宠物医院", "软件续费", "998", "支付宝"),
        ("zzz_history/2025_devices_archive.csv", "2025 旧网络拓扑与设备 IP 草稿",
         "设备", "内网IP", "树莓派", "群晖NAS", "功耗", "192.168.1.10", "质保"),
        ("zzz_history/2025_subscriptions_old.csv", "2025 历史软件订阅清理记录",
         "订阅", "1Password", "Notion", "Readwise", "年费", "续费", "已取消"),
        ("zzz_history/2025_book_loans_old.csv", "2025 历史借书登记本存档",
         "借书", "归还", "书架", "数据库", "SRE", "2025-06-01", "L-009"),
    ]
    for path, title, k1, k2, k3, k4, v1, v2, v3 in distractor_specs:
        docs[path] = (
            f"# {title}\n\n"
            f"## 1. 历史背景与阶段记录\n\n"
            f"这是一份 2025 年期间整理的历史参考存档，主要记录当时围绕 {k1}、{k2} 与 {k3} 做过的初步调研与阶段配置。"
            f"当时环境采用过 {k4} 相关方案作为过渡尝试，在 2026 年全面重构之后该份历史记录已不再作为现行执行依据，"
            f"仅保留用于对比早期决策脉络与排查陈年遗留问题。平日若涉及日常参数核对，仍应以 2026 年最新定版文档为准。\n\n"
            f"## 2. 早期实验参数快照\n\n"
            f"在 2025 年的测试周期内，关于 {k1} 与 {k2} 曾临时采用过参考值 {v1}，配套的另一项辅助阈值为 {v2}，"
            f"当时针对 {k3} 的常规处理窗口或标记记为 {v3}。那次测试一共持续了三周，期间记录过若干次由于环境切换导致的"
            f"日志波动和指标抖动，后来复盘确认主要是测试机负载不稳定以及旧脚本缺少退避重试引起的。\n\n"
            f"## 3. 异常演练与对比观察\n\n"
            f"为了评估 {k1} 和 {k2} 在边界条件下的恢复表现，去年秋天还做过两次模拟中断演练：第一次故意触发 {v1} 告警，"
            f"观察日志落盘和监控曲线是否出现延迟；第二次调整了 {k3} 关联的超时上限至 {v2}，验证 {k4} 组件会不会发生连接泄漏。"
            f"整体测试结论认为当时脚本耦合度偏高，配置项散落在多个旧文档里难以统一维护，因此年底决定启动 2026 年规范化重写。\n\n"
            f"## 4. 遗留备忘与迁移说明\n\n"
            f"关于 {k4} 的日常维护经验当时也零散记在这里：每次变更前都要留存一份旧快照，检查磁盘剩余空间、核对权限边界、"
            f"确认备份通道畅通后再做小范围灰度。涉及 {k1} 和 {k3} 的具体账目、设备编号或约定日期如果出现新旧冲突，"
            f"务必按最新会议纪要或 2026 年现行档案覆盖本页条目。历史归档里的旧端口号 {v1} 与临时脚本参数 {v3} 均已作废。\n\n"
            f"## 5. 季度复盘摘录\n\n"
            f"回头看 2025 年围绕 {k2} 做的一系列尝试，最大收获是把零散在聊天记录和备忘录里的细节沉淀成了文本文件。"
            f"虽然当时没有统一命名规范，导致不同时期的 {k1} 笔记里反复出现类似表述（例如多次提及 {v1}、{v2}、{v3}），"
            f"但正是这些踩坑促使 2026 年开始整理规范的项目手册、结构化配置与统一表格台账，为后续本地助手检索打下了基础。\n"
        )

    return docs


def build_questions() -> list[dict[str, Any]]:
    """构造 50 道 Personal Agent 私有知识库评测题（5 类 × 10 题，100% 确定性检索与答案真值）。"""
    qs: list[dict[str, Any]] = [
        # ── 类 1: zh_colloquial（10 题，口语化中文长问句）────────────────────
        {
            "qid": "PKB-01", "category": "zh_colloquial",
            "question": "家里那只橘猫吃了哪种成分的猫罐头会拉肚子，以后买罐头要躲开什么？",
            "gold_doc": "notes/pet_niangao_care.md", "gold_anchor": "三文鱼油",
            "answer_must_contain": ["三文鱼油"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-02", "category": "zh_colloquial",
            "question": "要是出差超过三天家里没人照顾猫咪，平时习惯麻烦小区里哪位邻居帮忙上门喂食铲屎？",
            "gold_doc": "notes/pet_niangao_care.md", "gold_anchor": "赵阿姨",
            "answer_must_contain": ["赵阿姨"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-03", "category": "zh_colloquial",
            "question": "如果卧室里的制冷机器往下滴水，我之前记过自己怎么先动手处理而不是马上叫维修师傅？",
            "gold_doc": "notes/apartment_moving_guide.md", "gold_anchor": "排水软管",
            "answer_must_contain": ["排水软管"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-04", "category": "zh_colloquial",
            "question": "今年体检完医生说我哪两项血液化验结果稍微偏离正常，要求明年春天单独再去抽血复查？",
            "gold_doc": "notes/health_checkup_2026.md", "gold_anchor": "448",
            "answer_must_contain": ["尿酸", "维生素 D"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-05", "category": "zh_colloquial",
            "question": "厨房里烧热水那个机器的排烟检修口藏在天花板哪块板子上面？",
            "gold_doc": "notes/apartment_moving_guide.md", "gold_anchor": "第二块铝扣板",
            "answer_must_contain": ["第二块"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-06", "category": "zh_colloquial",
            "question": "如果家里冰箱里的绿叶菜或者鲜牛奶快过期了，树莓派那个小助手会提前几天在看板上发黄灯提醒？",
            "gold_doc": "projects/project_saffron.md", "gold_anchor": "提前 **2 天**",
            "answer_must_contain": ["2"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-07", "category": "zh_colloquial",
            "question": "今年秋天喝到最满意的那款埃塞豆子手冲时，我定下来的冲泡水温和总萃取时长各是多少？",
            "gold_doc": "notes/coffee_brewing_log.md", "gold_anchor": "GUJI-2609",
            "answer_must_contain": ["92", "2 分 05 秒"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-08", "category": "zh_colloquial",
            "question": "我那台白色家用车上次是在哪家门店做的保养，接待我的服务顾问姓什么？",
            "gold_doc": "notes/car_maintenance_log.md", "gold_anchor": "西丽龙珠大道",
            "answer_must_contain": ["西丽龙珠大道", "唐"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-09", "category": "zh_colloquial",
            "question": "家里密码本的纸质应急恢复卡现在最新收在房间什么地方，放在什么颜色的盒子里？",
            "gold_doc": "meetings/2026-12-18_security.md", "gold_anchor": "VAULT-C3",
            "answer_must_contain": ["VAULT-C3", "蓝色"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-10", "category": "zh_colloquial",
            "question": "准备去云南沙溪和腾冲过年自驾时，行李里特别叮嘱要带哪两类东西免得受冻或现场花冤枉钱？",
            "gold_doc": "finance_assets/travel_itinerary.md", "gold_anchor": "泳帽",
            "answer_must_contain": ["泳帽", "冲锋衣"], "answer_must_not_contain": [],
        },

        # ── 类 2: long_doc_section（10 题，长文档深埋子章节、正文不重复项目名）──
        {
            "qid": "PKB-11", "category": "long_doc_section",
            "question": "Project-Lumen 升级后要是出现连接数抖动，文档建议执行的紧急摘流命令和切回的旧槽位名分别是什么？",
            "gold_doc": "projects/project_lumen.md", "gold_anchor": "slot-B2",
            "answer_must_contain": ["lumenctl drain --grace 45s", "slot-B2"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-12", "category": "long_doc_section",
            "question": "Project-Lumen 内部的 TLS 自签证书每隔多少天自动续签一次？",
            "gold_doc": "projects/project_lumen.md", "gold_anchor": "75 天",
            "answer_must_contain": ["75"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-13", "category": "long_doc_section",
            "question": "Project-Kestrel 的每周倒排索引全量合并是在星期几几点几分自动触发的？",
            "gold_doc": "projects/project_kestrel.md", "gold_anchor": "02:40",
            "answer_must_contain": ["周三", "02:40"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-14", "category": "long_doc_section",
            "question": "Project-Verve 播客转写里，平均对数概率分低于多少时会触发二阶段大模型精校？",
            "gold_doc": "projects/project_verve.md", "gold_anchor": "-0.68",
            "answer_must_contain": ["-0.68"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-15", "category": "long_doc_section",
            "question": "Project-Cobalt 家庭储能系统在电芯超过多少摄氏度或荷电状态低于多少时会强行切断放电，又要降到多少度才恢复？",
            "gold_doc": "projects/project_cobalt.md", "gold_anchor": "48.5℃",
            "answer_must_contain": ["48.5", "14%", "39"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-16", "category": "long_doc_section",
            "question": "Project-Quartz 判定两张连拍照片疑似重复的感知哈希汉明距离阈值是多少，冷备密钥 U 盘编号叫什么？",
            "gold_doc": "projects/project_quartz.md", "gold_anchor": "Q-KEY-09",
            "answer_must_contain": ["6", "Q-KEY-09"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-17", "category": "long_doc_section",
            "question": "Project-Amber 邮件提醒器为了防告警风暴，同一个白名单发件人每小时最多发几条紧急短信？",
            "gold_doc": "projects/project_amber.md", "gold_anchor": "3 条",
            "answer_must_contain": ["3"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-18", "category": "long_doc_section",
            "question": "我自己在 RAG 阅读批注里写死的“结构化分片必须注入路径和章节标题链”那条准则编号是什么？",
            "gold_doc": "notes/reading_notes_rag.md", "gold_anchor": "RULE-RAG-04",
            "answer_must_contain": ["RULE-RAG-04"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-19", "category": "long_doc_section",
            "question": "Project-Saffron 在常备调料余量跌破百分之多少时，会自动写进哪份周末采购清单文件？",
            "gold_doc": "projects/project_saffron.md", "gold_anchor": "sams_weekend.txt",
            "answer_must_contain": ["20%", "sams_weekend.txt"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-20", "category": "long_doc_section",
            "question": "厨房小米 800G 净水器的两种滤芯分别多久换一次，上一次整套换新是在哪一天？",
            "gold_doc": "notes/apartment_moving_guide.md", "gold_anchor": "2026-04-10",
            "answer_must_contain": ["24", "12", "2026-04-10"], "answer_must_not_contain": [],
        },

        # ── 类 3: exact_code_version（10 题，精确错误码/代号/多版本时间冲突）────
        {
            "qid": "PKB-21", "category": "exact_code_version",
            "question": "内部错误码 ERR_4092 属于哪个项目，连续失败阈值和半开冷却窗口分别是多少？",
            "gold_doc": "projects/project_lumen.md", "gold_anchor": "ERR_4092",
            "answer_must_contain": ["17", "95"], "answer_must_not_contain": ["ERR_4091"],
        },
        {
            "qid": "PKB-22", "category": "exact_code_version",
            "question": "日志里出现错误码 ERR_4093 和 ERR_5108 分别是什么问题，后者会让后台线程暂停几分钟？",
            "gold_doc": "projects/project_kestrel.md", "gold_anchor": "ERR_5108",
            "answer_must_contain": ["PDF", "12"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-23", "category": "exact_code_version",
            "question": "报错 ERR_6214 会把损坏的源文件挪到哪个隔离目录里？",
            "gold_doc": "projects/project_verve.md", "gold_anchor": "quarantine_audio/",
            "answer_must_contain": ["quarantine_audio"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-24", "category": "exact_code_version",
            "question": "经过 8 月、9 月、11 月三次会议调整后，目前最终生效的一线城市差旅住宿报销上限是每晚多少钱？",
            "gold_doc": "meetings/2026-11-15_sync.md", "gold_anchor": "680 元",
            "answer_must_contain": ["680"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-25", "category": "exact_code_version",
            "question": "最新生效的云端 API 月度费用硬熔断上限调整到了多少元？",
            "gold_doc": "meetings/2026-11-15_sync.md", "gold_anchor": "980 元",
            "answer_must_contain": ["980"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-26", "category": "exact_code_version",
            "question": "公共测试服务器的每周例行重启窗口后来改到了星期几凌晨几点？",
            "gold_doc": "meetings/2026-10-22_sync.md", "gold_anchor": "03:15",
            "answer_must_contain": ["周二", "03:15"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-27", "category": "exact_code_version",
            "question": "Project-Lumen 当前线上 v2 架构的内部管理面板固定监听哪个端口？",
            "gold_doc": "projects/project_lumen.md", "gold_anchor": "8447",
            "answer_must_contain": ["8447"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-28", "category": "exact_code_version",
            "question": "涉及数据库表结构改动的 PR 合并门禁，要求至少几名维护人 Approve 以及单测覆盖率不低于多少？",
            "gold_doc": "meetings/2026-11-15_sync.md", "gold_anchor": "82%",
            "answer_must_contain": ["2", "82%"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-29", "category": "exact_code_version",
            "question": "年底 NAS 扩容最终拍板采购的硬盘规格、数量和型号代号分别是什么？",
            "gold_doc": "meetings/2026-12-10_year_end.md", "gold_anchor": "EXOS-X16-LAB",
            "answer_must_contain": ["4", "16TB", "EXOS-X16-LAB"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-30", "category": "exact_code_version",
            "question": "11 月底宽带断网复盘后，DDNS 轮询间隔缩短到了多少秒，备线 5G 切换触发丢包阈值是几次？",
            "gold_doc": "meetings/2026-11-29_retro.md", "gold_anchor": "90 秒",
            "answer_must_contain": ["90", "4"], "answer_must_not_contain": [],
        },

        # ── 类 4: bilingual_code（10 题，中文提问查英文配置/YAML/Python/JSON）──
        {
            "qid": "PKB-31", "category": "bilingual_code",
            "question": "家庭 NAS 夜间加密备份脚本每天几点开始跑，上传限速设了多少 KB/s，采用什么加密算法？",
            "gold_doc": "configs/nas_backup.py", "gold_anchor": "6400",
            "answer_must_contain": ["03:30", "6400", "age-x25519"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-32", "category": "bilingual_code",
            "question": "NAS 备份脚本里超过多大体积的文件会被自动跳过，另外跳过哪几种后缀名？",
            "gold_doc": "configs/nas_backup.py", "gold_anchor": "2048.0",
            "answer_must_contain": ["2048", ".iso"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-33", "category": "bilingual_code",
            "question": "Lumen 网关配置里，免限流的白名单网段（exempt_cidrs）有哪两个，令牌桶突发上限是多少？",
            "gold_doc": "configs/gateway_rules.yaml", "gold_anchor": "10.66.0.0/24",
            "answer_must_contain": ["10.66.0.0/24", "192.168.50.0/24", "45"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-34", "category": "bilingual_code",
            "question": "网关配置文件中，哪些 HTTP 状态码会触发重试，退避基础毫秒数和最大重试次数是多少？",
            "gold_doc": "configs/gateway_rules.yaml", "gold_anchor": "backoff_base_ms",
            "answer_must_contain": ["502", "503", "504", "350", "3"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-35", "category": "bilingual_code",
            "question": "家庭实验室告警策略的夜间免打扰时段是几点到几点，飞书机器人的告警去重窗口是多少分钟？",
            "gold_doc": "configs/alert_policy.yaml", "gold_anchor": "23:15",
            "answer_must_contain": ["23:15", "07:45", "25"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-36", "category": "bilingual_code",
            "question": "告警策略里磁盘使用率达到百分之多少会发 CRITICAL，对应的排障手册（runbook）让先清理哪个目录？",
            "gold_doc": "configs/alert_policy.yaml", "gold_anchor": "docker_builds",
            "answer_must_contain": ["88", "/var/cache/docker_builds"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-37", "category": "bilingual_code",
            "question": "NAS 硬盘温度告警阈值是多少度，手册建议把机箱风扇曲线调成什么模式？",
            "gold_doc": "configs/alert_policy.yaml", "gold_anchor": "mode-turbo",
            "answer_must_contain": ["46", "mode-turbo"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-38", "category": "bilingual_code",
            "question": "我的阅读批注同步脚本每处理多少条提交一次事务，遇到笔记冲突时采用什么策略名？",
            "gold_doc": "configs/sync_cli.py", "gold_anchor": "keep_both_with_timestamp",
            "answer_must_contain": ["35", "keep_both_with_timestamp"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-39", "category": "bilingual_code",
            "question": "本地 Ollama 配置文件里，夜间摘要（nightly_summary）用的是哪个模型、上下文长度和温度分别是多少？",
            "gold_doc": "configs/local_llm.json", "gold_anchor": "qwen2.5:14b-instruct",
            "answer_must_contain": ["qwen2.5:14b-instruct", "16384", "0.15"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-40", "category": "bilingual_code",
            "question": "下一次技术读书会定在哪天几点，由谁主讲什么题目？",
            "gold_doc": "meetings/2026-12-03_study_club.md", "gold_anchor": "2026-12-28",
            "answer_must_contain": ["2026-12-28", "20:30", "苏念"], "answer_must_not_contain": [],
        },

        # ── 类 5: structured_table（10 题，100+ 行 CSV 深层行与表格查询）──────
        {
            "qid": "PKB-41", "category": "structured_table",
            "question": "2026 年账单记录里，给橘猫年糕打疫苗驱虫花了多少钱，是在哪家医院付的？",
            "gold_doc": "finance_assets/2026_expenses.csv", "gold_anchor": "430",
            "answer_must_contain": ["430", "瑞鹏宠物医院"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-42", "category": "structured_table",
            "question": "今年买 PyCharm 年度续费花了多少人民币，这笔消费可以报销吗？",
            "gold_doc": "finance_assets/2026_expenses.csv", "gold_anchor": "728",
            "answer_must_contain": ["728", "JetBrains"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-43", "category": "structured_table",
            "question": "10 月份去杭州技术交流的往返机票多少钱，哪家航司？",
            "gold_doc": "finance_assets/2026_expenses.csv", "gold_anchor": "1640",
            "answer_must_contain": ["1640", "南方航空"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-44", "category": "structured_table",
            "question": "家庭设备清单里，群晖 NAS-DS923 的内网 IP、摆放位置和质保截止日期分别是多少？",
            "gold_doc": "finance_assets/home_devices.csv", "gold_anchor": "192.168.50.10",
            "answer_must_contain": ["192.168.50.10", "2028-03-15"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-45", "category": "structured_table",
            "question": "厨房里跑 Saffron 助手的树莓派 5（DEV-04）内网 IP 和功耗是多少瓦？",
            "gold_doc": "finance_assets/home_devices.csv", "gold_anchor": "192.168.50.35",
            "answer_must_contain": ["192.168.50.35", "7"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-46", "category": "structured_table",
            "question": "订阅清单里，1Password 家庭版一年多少钱，每年几月几日续费？",
            "gold_doc": "finance_assets/subscriptions.csv", "gold_anchor": "420",
            "answer_must_contain": ["420", "8月19日"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-47", "category": "structured_table",
            "question": "目前订阅列表里哪两个服务已经取消（cancelled）或暂停（paused）了？",
            "gold_doc": "finance_assets/subscriptions.csv", "gold_anchor": "Readwise",
            "answer_must_contain": ["Notion", "Readwise"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-48", "category": "structured_table",
            "question": "我借出去的书里，陈墨和周航目前分别还有哪本书没有归还？",
            "gold_doc": "finance_assets/book_loans.csv", "gold_anchor": "L-102",
            "answer_must_contain": ["编写可读代码的艺术", "SRE运维解密"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-49", "category": "structured_table",
            "question": "2027 年春节云南行程里，沙溪和腾冲两家酒店的预订确认号分别是什么？",
            "gold_doc": "finance_assets/travel_itinerary.md", "gold_anchor": "YN-SX-3319",
            "answer_must_contain": ["YN-SX-3319", "YN-TC-6072"], "answer_must_not_contain": [],
        },
        {
            "qid": "PKB-50", "category": "structured_table",
            "question": "储能逆变器网关（DEV-06）的内网 IP 和 MAC 后缀各是什么？",
            "gold_doc": "finance_assets/home_devices.csv", "gold_anchor": "192.168.50.58",
            "answer_must_contain": ["192.168.50.58", "F4:6A"], "answer_must_not_contain": [],
        },
    ]
    return qs
