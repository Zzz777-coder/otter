# FREEZE_MANIFEST — Personal Agent 私有知识库 50 题评测集

- **冻结时间**：2026-12-25 18:51:12 +0800
- **私有知识库规模**：**58** 篇多格式私有文档（Markdown / YAML / Python / JSON / CSV），总计 63,077 字
- **抽样切分**：固定种子 `seed=42`，按 5 大类别精确 4:6 分层切分（Dev 20 / Blind Holdout 30，零交集）

## SHA-256 校验指纹

| 工件 | 规模 | SHA-256 |
|---|---|---|
| `docs/`（全部私有语料） | 58 篇文档 | `dfbe91f513dc04bbb86041eb62d1676b2ac991b2b712c716e51db8b8b479ef5e` |
| `splits/dev_20.json` | 20 题 | `1ce3c60a6d6a75cb46069ca9176a1f93f109ba536682fe0579e59b6d8cc6dc98` |
| `splits/holdout_30.json` | 30 题 | `0d0e1013dafe103ad92e583dccd2eda6d619cda46592df8762972c7f1924e496` |

## 类别分层汇总

| 类别 (`category`) | Dev (20) | Holdout (30) | 合计 (50) |
|---|---:|---:|---:|
| `bilingual_code` | 4 | 6 | 10 |
| `exact_code_version` | 4 | 6 | 10 |
| `long_doc_section` | 4 | 6 | 10 |
| `structured_table` | 4 | 6 | 10 |
| `zh_colloquial` | 4 | 6 | 10 |

## 反过拟合与防泄露红线

1. 调优期间（Step 2 ~ Step 4）严禁查看、打印或针对 `splits/holdout_30.json` 调整任何规则或参数。
2. `holdout_30.json` 在整轮专项中仅允许运行 2 次：`Before`（旧版 `otter`）一次 + `After`（终版最优方案）一次。
3. 终考前后自动核验 `docs/` 与 `holdout_30.json` 的 SHA-256 与本清单一致。
