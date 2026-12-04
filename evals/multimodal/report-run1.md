# otter 评估报告

- 生成时间:2026-12-05 00:43
- 引擎版本:v0.6.0 · 模型:deepseek-flash
- 任务数:13 · 总耗时:139s(串行)

## 总览

| 指标 | 值 |
|---|---|
| 成功率 | **12/13(92%)** |
| 平均延迟 | 10.7s |
| 平均 token(in/out) | 30922 / 1203 |
| 平均步数 | 6.0 |
| 平均工具调用 | 6.2(trace 事件口径 6.2) |
| 多轮任务 | 1 个(平均 2.0 轮,全部跑完整轮次) |

## 回归对比(基线:2026-09-29 18:40 · 模型 deepseek-v4-flash)

- ⚠️ **回归 0** · ✅ 改善 0 · 🆕 新任务 13(未入基线)

## 分类

| 类别 | 成功率 | 平均延迟 | 平均工具调用 |
|---|---|---|---|
| multimodal | 12/13(92%) | 10.7s | 6.2 |

## 失败模式

- **check_failed**:1 个

## 失败明细

- `mm-kb-multiturn`(multimodal/check_failed,stop=final_answer):文件不存在:.otter/kb · 现场:`/var/folders/vt/3n802b6x1fg9zzcn32sklkh40000gn/T/otter-eval-mm-kb-multiturn-7cgnyzq0`

## 逐任务

| id | 类别 | 结果 | 基线 | 延迟s | 步数 | 工具 | token in/out | stop |
|---|---|---|---|---|---|---|---|---|
| mm-vision-errcode | multimodal | ✅ | 🆕 | 4.8 | 3 | 3 | 11748/388 | final_answer |
| mm-vision-chart | multimodal | ✅ | 🆕 | 28.7 | 8 | 9 | 46690/5379 | final_answer |
| mm-vision-window | multimodal | ✅ | 🆕 | 3.0 | 3 | 3 | 11768/218 | final_answer |
| mm-vision-math | multimodal | ✅ | 🆕 | 5.7 | 4 | 4 | 16143/390 | final_answer |
| mm-vision-color | multimodal | ✅ | 🆕 | 6.1 | 4 | 3 | 15872/387 | final_answer |
| mm-vision-bigimg | multimodal | ✅ | 🆕 | 37.1 | 12 | 13 | 69007/3036 | final_answer |
| mm-kb-csv | multimodal | ✅ | 🆕 | 5.9 | 5 | 5 | 25924/593 | final_answer |
| mm-kb-xlsx | multimodal | ✅ | 🆕 | 6.2 | 7 | 7 | 37747/749 | final_answer |
| mm-kb-docx | multimodal | ✅ | 🆕 | 12.7 | 9 | 9 | 52310/1353 | final_answer |
| mm-kb-pdf | multimodal | ✅ | 🆕 | 7.2 | 6 | 7 | 32856/1049 | final_answer |
| mm-kb-scannedpdf | multimodal | ✅ | 🆕 | 10.1 | 7 | 8 | 37551/907 | final_answer |
| mm-ask-direct | multimodal | ✅ | 🆕 | 1.7 | 2 | 1 | 7307/106 | final_answer |
| mm-kb-multiturn(2轮) | multimodal | ❌ | 🆕 | 9.7 | 8 | 8 | 37059/1082 | final_answer |
