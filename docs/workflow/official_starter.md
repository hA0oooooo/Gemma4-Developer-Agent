##### 官方 SDK 与数据

官方 [Getting Started Notebook](https://www.kaggle.com/code/ryanholbrook/getting-started-gemma-4-developer-agent/notebook) 演示任务加载、模型服务、工具调用、补丁验证及 ZIP 包校验。仓库保留 [Notebook 参考](../competition/getting_started.ipynb)

官方 [wheelhouse](https://www.kaggle.com/datasets/metric/gemma-4-developer-agent-wheelhouse) 提供 SDK 和定制 vLLM。根目录 `requirements.txt` 对应 Linux 环境，固定依赖放在 `cache/wheelhouse/`

`src/prepare_inputs.py` 按需准备任务到 `dataset/competition/`、运行依赖到 `cache/wheelhouse/`、单个模型到 `model/`。`--task-only` 仅准备任务。训练与推理见[训练说明](gpu_training_guide.md)

`src/run_baseline.py` 运行真实任务并保存轨迹、补丁及测试结果。`src/check_patch.py` 独立复核补丁。`src/build_submission.py` 按官方 schema 校验和打包，详见[基线工作流](baseline.md)
