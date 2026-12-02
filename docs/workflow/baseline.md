##### 当前开发基线

submission/已恢复为公榜0.17原包中的四份文本，单31B、六原生工具、8192输出／4096思考、5分钟／24动作／40轮、单命令60秒
原始评分 57485865，当前封存包 `output/archive/baseline-kaggle.zip`
SHA256 baea5d6b2c006d4ac758f79b5cfb2c500eefa84e08b37cc1f220e2a72ccf7563

本次仅整理代码与文档，没有重新评分，既有官方与本地结论见[Harness收尾](../research/harness_closeout.md)
旧Skill配置与源码通过Git版本effbee5查阅，不是当前默认方案
历史回执随实验归档保存

##### 官方 SDK 与数据

官方 [Getting Started Notebook](https://www.kaggle.com/code/ryanholbrook/getting-started-gemma-4-developer-agent/notebook) 演示任务加载、模型服务、工具调用、补丁验证及 ZIP 包校验。仓库保留 [Notebook 参考](../competition/getting_started.ipynb)

官方 [wheelhouse](https://www.kaggle.com/datasets/metric/gemma-4-developer-agent-wheelhouse) 提供 SDK 和定制 vLLM。根目录 `requirements.txt` 对应 Linux 环境，固定依赖放在 `cache/wheelhouse/`

`src/prepare_inputs.py` 按需准备任务到 `dataset/competition/`、运行依赖到 `cache/wheelhouse/`、单个模型到 `model/`。`--task-only` 仅准备任务。训练与推理见[训练说明](gpu_training_guide.md)

##### CPU 检查与打包

在装有官方 SDK 的 Linux 环境，从仓库根目录执行

```bash
export LITELLM_LOCAL_MODEL_COST_MAP=True
python -m pyflakes src/*.py posttraining/*.py
python src/build_submission.py --output output/packages/review.zip
```

打包执行官方schema校验，不启动Gemma、不调用Kaggle
必须显式指定新输出路径，不能覆盖历史归档的 ZIP
重新压缩的ZIP不保证容器hash相同，内部四文件应逐字节匹配原0.17包

##### 真实评测与独立复核

单题入口src/run_baseline.py，配对入口src/evaluate_development.py，补丁独立复核入口src/check_patch.py
真实补丁使用 `src/check_patch.py` 或 `posttraining/grade.py` 在独立副本复核，外部普通功能题使用 `posttraining/external_eval.py`。先校准固定源码、依赖及验证测试，并记录失败、跳过和耗时。[执行环境审计](../research/execution_alignment.md) · [当前研究计划](../research/verified_recovery.md)
旧30题是开发熟题，重新运行不产生独立验收

##### 正式提交

src/submit.py必须显式 --file 与 --message
只有用户授权新方案且完整验收通过时才提交一次，先核对账户、额度、待评分、整批12小时预算和包身份
状态不明先查记录，不自动重发；不能使用排行榜反复试探来选择策略

##### 已有正式比较

0.17为保留基线，接口预算融合0.13，公开0.22原样包在我方0.15
完整版本映射与证据见[Harness收尾](../research/harness_closeout.md)，固定实现diff与环境审计位于output/research/harness-closeout
没有逐题官方日志时，不从总分推断某道题失败或认定作者虚报
