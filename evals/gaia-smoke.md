# otter 评估报告

- 生成时间:2026-11-03 12:19
- 引擎版本:v0.6.0 · 模型:deepseek-v4-flash
- 任务数:10 · 总耗时:1949s(串行)

## 总览

| 指标 | 值 |
|---|---|
| 成功率 | **7/10(70%)** |
| 平均延迟 | 194.9s |
| 平均 token(in/out) | 204943 / 6930 |
| 平均步数 | 16.6 |
| 平均工具调用 | 20.0(trace 事件口径 20.0) |

## 回归对比(基线:2026-09-29 18:40 · 模型 deepseek-v4-flash)

- ⚠️ **回归 0** · ✅ 改善 0 · 🆕 新任务 10(未入基线)

## 分类

| 类别 | 成功率 | 平均延迟 | 平均工具调用 |
|---|---|---|---|
| gaia-L1 | 5/8(62%) | 214.0s | 20.4 |
| gaia-L2 | 2/2(100%) | 118.3s | 18.5 |

## 失败模式

- **stopped_early**:2 个
- **check_failed**:1 个

## 失败明细

- `gaia-l1-8e867cd7`(gaia-L1/check_failed,stop=final_answer):最终回答未含归一化答案 '3' · 现场:`/var/folders/vt/3n802b6x1fg9zzcn32sklkh40000gn/T/otter-eval-gaia-l1-8e867cd7-nn2ipdka`
- `gaia-l1-46719c30`(gaia-L1/stopped_early,stop=max_steps):最终回答未含归一化答案 'mapping human oriented information to software agents for online systems usage' · 现场:`/var/folders/vt/3n802b6x1fg9zzcn32sklkh40000gn/T/otter-eval-gaia-l1-46719c30-1d85yg4k`
- `gaia-l1-4b6bb5f7`(gaia-L1/stopped_early,stop=max_steps):最终回答未含归一化答案 'castle' · 现场:`/var/folders/vt/3n802b6x1fg9zzcn32sklkh40000gn/T/otter-eval-gaia-l1-4b6bb5f7-95zfhfyn`

## 逐任务

| id | 类别 | 结果 | 基线 | 延迟s | 步数 | 工具 | token in/out | stop |
|---|---|---|---|---|---|---|---|---|
| gaia-l2-c61d22de | gaia-L2 | ✅ | 🆕 | 73.1 | 18 | 17 | 168116/4713 | final_answer |
| gaia-l2-17b5a6a3 | gaia-L2 | ✅ | 🆕 | 163.6 | 14 | 20 | 136976/4035 | final_answer |
| gaia-l1-e1fc63a2 | gaia-L1 | ✅ | 🆕 | 89.2 | 5 | 6 | 24576/2807 | final_answer |
| gaia-l1-8e867cd7 | gaia-L1 | ❌ | 🆕 | 281.8 | 11 | 10 | 91626/7774 | final_answer |
| gaia-l1-ec09fa32 | gaia-L1 | ✅ | 🆕 | 97.2 | 3 | 2 | 34731/14518 | final_answer |
| gaia-l1-5d0080cb | gaia-L1 | ✅ | 🆕 | 340.1 | 24 | 41 | 279997/5946 | final_answer |
| gaia-l1-a1e91b78 | gaia-L1 | ✅ | 🆕 | 265.0 | 30 | 34 | 371453/8519 | max_steps |
| gaia-l1-46719c30 | gaia-L1 | ❌ | 🆕 | 287.6 | 30 | 30 | 385967/6977 | max_steps |
| gaia-l1-4b6bb5f7 | gaia-L1 | ❌ | 🆕 | 348.5 | 30 | 40 | 552362/13816 | max_steps |
| gaia-l1-2d83110e | gaia-L1 | ✅ | 🆕 | 2.5 | 1 | 0 | 3625/192 | final_answer |
