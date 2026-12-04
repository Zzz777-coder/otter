# Transcript:文件入库 · PDF 存知识库后问答(Phase B 手动验证)

- 时间:2026-12-05
- 工作区:/tmp/kb-e2e(独立目录,内含此前入库的扫描件条目)
- 命令:`otter -p "把 /tmp/sample.pdf 这份资料存进知识库(入库),存好后告诉我里面的关键指标代码是什么" --yes`
- 文件:sample.pdf(单页文本层 PDF,内容:Q3 supply chain report / revenue up 42 percent / Key metric: OTTER-KB-SMOKE-7749)

## 模型行为(完整 loop,模型自主决策)
1. tool_search 激活 kb_ingest → 调 kb_ingest(path=/tmp/sample.pdf)入库
2. doc_search(path=.otter/kb) 检索关键指标
3. 组织答案

## 模型回复(原文)
> 资料已入库(`.otter/kb`),可以随时用 `doc_search` 查。
>
> 结论:**关键指标代码是 `OTTER-KB-SMOKE-7749`**。文档本身是一页 Q3 供应链报告,还提到营收增长 42%。
>
> 另:知识库里另有 `scanned.pdf` 这条扫描件(视觉转述内容为 `OTTER-VISION-TEST-8848`),检索指标代码时一并命中了,注意区分。

## 运行统计
- 停止原因=final_answer 步数=4 模型调用=4 工具调用=4 tokens=17314in/356out
- 判定:PASS(入库、检索、答案全对;且能区分知识库中不同来源条目——视觉转述的扫描件与文本层 PDF 并存无混淆)

## 配套链路验证(同日)
- 四格式解析路由:pdf/docx/xlsx/csv 全通过(见 tests/test_kb.py)
- 图片型 PDF(整页无文本层扫描件):渲染→视觉转述→入库,转录出图中文字 OTTER-VISION-TEST-8848,后续 doc_search 语义/词法查询均命中
