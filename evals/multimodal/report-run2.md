# otter 评估报告

- 生成时间:2026-12-05 00:47
- 引擎版本:v0.6.0 · 模型:deepseek-flash
- 任务数:13 · 总耗时:129s(串行)

## 总览

| 指标 | 值 |
|---|---|
| 成功率 | **13/13(100%)** |
| 平均延迟 | 9.9s |
| 平均 token(in/out) | 35586 / 1074 |
| 平均步数 | 6.8 |
| 平均工具调用 | 7.3(trace 事件口径 7.3) |
| 多轮任务 | 1 个(平均 2.0 轮,全部跑完整轮次) |

## 回归对比(基线:2026-09-29 18:40 · 模型 deepseek-v4-flash)

- ⚠️ **回归 0** · ✅ 改善 0 · 🆕 新任务 13(未入基线)

## 分类

| 类别 | 成功率 | 平均延迟 | 平均工具调用 |
|---|---|---|---|
| multimodal | 13/13(100%) | 9.9s | 7.3 |

## 逐任务

| id | 类别 | 结果 | 基线 | 延迟s | 步数 | 工具 | token in/out | stop |
|---|---|---|---|---|---|---|---|---|
| mm-vision-errcode | multimodal | ✅ | 🆕 | 3.9 | 3 | 3 | 11772/208 | final_answer |
| mm-vision-chart | multimodal | ✅ | 🆕 | 22.4 | 10 | 10 | 51611/3101 | final_answer |
| mm-vision-window | multimodal | ✅ | 🆕 | 4.0 | 3 | 3 | 11819/257 | final_answer |
| mm-vision-math | multimodal | ✅ | 🆕 | 6.8 | 4 | 4 | 16201/380 | final_answer |
| mm-vision-color | multimodal | ✅ | 🆕 | 6.2 | 4 | 4 | 16166/390 | final_answer |
| mm-vision-bigimg | multimodal | ✅ | 🆕 | 22.9 | 14 | 15 | 79533/2252 | max_steps |
| mm-kb-csv | multimodal | ✅ | 🆕 | 7.5 | 7 | 7 | 37581/688 | final_answer |
| mm-kb-xlsx | multimodal | ✅ | 🆕 | 9.3 | 8 | 10 | 39551/1282 | final_answer |
| mm-kb-docx | multimodal | ✅ | 🆕 | 11.5 | 10 | 11 | 59823/1590 | final_answer |
| mm-kb-pdf | multimodal | ✅ | 🆕 | 5.9 | 6 | 7 | 29026/637 | final_answer |
| mm-kb-scannedpdf | multimodal | ✅ | 🆕 | 14.2 | 8 | 10 | 43631/1431 | final_answer |
| mm-ask-direct | multimodal | ✅ | 🆕 | 1.6 | 2 | 1 | 7310/101 | final_answer |
| mm-kb-multiturn(2轮) | multimodal | ✅ | 🆕 | 12.7 | 10 | 10 | 58590/1646 | final_answer |
