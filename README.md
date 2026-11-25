# Gemma 4 Developer Agent

Gemma 4 代码修复研究，包含固定 Agent Harness、LoRA 微调，以及在独立源码副本上验证补丁的配对评测

| 目录 | 内容 |
| --- | --- |
| `src/` | Harness 运行、结果分析与提交包构建 |
| `submission/` | 已评分基线的声明式配置 |
| `posttraining/` | SWE-Gym 数据处理、LoRA 训练、部署验证与配对评测 |
| `docs/` | 实验方法、运行说明和结果记录 |

已在单张 AMD Instinct MI308X 上验证 31B LoRA 更新，并在 48 GB RTX 4090 上验证量化推理加载。代码修复增益待配对评测

[目录](docs/workflow/layout.md) · [训练与推理](docs/workflow/gpu_training_guide.md) · [研究记录](docs/research/index.md)
