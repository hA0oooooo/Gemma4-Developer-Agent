##### 目录和产物

| 路径 | 内容 |
| --- | --- |
| `src/`、`submission/` | Harness、补丁验证和固定提交配置 |
| `posttraining/` | 数据准备、LoRA 训练、云端作业与配对评测 |
| `docs/` | 比赛资料、Harness 接口、研究记录、操作说明 |
| `cache/` | 可重建的依赖与缓存 |
| `model/` | 按需使用的本地模型，可为空 |
| `dataset/` | 本地数据准备输出和按需缓存，可为空 |
| `output/` | 实验回执、补丁、轨迹和提交包 |
| `.venv/` | Python 环境、本地部署配置和可选挂载点 |

云端作业从对象存储读取模型、数据和依赖。训练结果写入 `model/adapters/<作业名>/<UUID>/`，推理记录写入 `model/serving_checks/<作业名>/<UUID>.json`

[提交包](baseline.md) · [训练及推理](gpu_training_guide.md) · [官方 SDK](official_starter.md)
