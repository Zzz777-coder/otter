# 模型网关故障注入验证报告

日期:2026-11-28 ｜ 脚本:`evals/retry_injection.py` ｜ 环境:本机 venv(openai 3.42.0)

## 目的

`tests/test_model_retry.py`(7 用例)用脚本化假 adapter 离线验证了重试**逻辑**正确
(分类/退避/流保护/耗尽/stats/工厂包装)。本验证再进一步:起本地 OpenAI 兼容**故障
端点**(标准库线程 HTTP 服务,HTTP/1.1 keep-alive),让 `RetryingAdapter →
OpenAICompatAdapter → AsyncOpenAI SDK` 走完整真实网络路径,验证瞬态故障注入下的
端到端行为,产出可引用数字。与长线任务 kill -9 注入验证同一纪律:逻辑测试之外
要有真机级证据。

## 注入方式

- 故障端点按脚本序列返回:429(JSON error body)/ 500 / 200(SSE 流,含 delta、
  usage 帧、[DONE]);
- 客户端经 `build_adapter` 工厂构造(即生产链路同款包装),真实 `asyncio.sleep`
  退避不注入;
- 每场景独立 adapter,事后读 `retry_stats`。

## 结果

| 场景 | 注入序列 | 结果 | 重试计数 | 耗时(含真实退避) |
|---|---|---|---|---|
| S1 持续抖动恢复 | 429 → 429 → 200 | **自动恢复**,回复与 usage 正常 | 2 | 3.5s(≈1s+2s 档) |
| S2 端点宕机耗尽 | 500 ×4 | **按预期耗尽**:`ModelRetryExhausted(attempts=4)`,携带原始异常 | 3 | 8.1s(≈1+2+4s 档) |
| S3 混合瞬态恢复 | 429 → 500 → 200 | **自动恢复**,回复与 usage 正常 | 2 | 3.1s |

端点累计注入:429×3、500×5、正常响应×2;所有注入均被正确分类处理,无一例
重复流送、无一例 4xx 误重试。

## 结论(面试口径)

- 网络层不是裸奔:429/408/5xx/连接类瞬态错误走指数退避 + 抖动(1s/2s/4s,最多
  3 次),4xx 参数/鉴权错立即上抛不浪费配额;
- 真实 SDK + 真实网络栈端到端验证:注入 8 次瞬态故障,该恢复的 2 个场景全部
  自动恢复,该耗尽的场景按语义抛出结构化异常(attempts 可读),退避节奏与设计
  档位吻合;
- 已开始流送的输出永不重放(流保护),避免用户看到重复文本;
- 重试计数经 `retry_stats` 暴露,诊断时可直接读。

## 复跑

```bash
cd ~/otter && .venv/bin/python evals/retry_injection.py
```
