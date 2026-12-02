##### 目录和产物

| 路径 | 内容 |
| --- | --- |
| `src/`、`submission/` | Harness、补丁验证和固定提交配置 |
| `posttraining/` | 数据准备、教师轨迹、OPD、LoRA 训练与配对评测 |
| `docs/` | 比赛资料、Harness 接口、研究记录、操作说明 |
| `cache/` | 可重建的依赖与缓存 |
| `model/` | 按需使用的本地模型，可为空 |
| `dataset/` | 本地数据准备输出和按需缓存，可为空 |
| `output/` | 实验回执、补丁、轨迹和提交包 |
| `.venv/` | Python 环境、本地部署配置和可选挂载点 |

训练权重写入 `model/adapters/<作业名>/<UUID>/`，量化部署检查写入 `model/serving_checks/<作业名>/<UUID>.json`，教师概率、执行回执和配对结果归入 `output/posttraining/`。数据清单及训练样本存放在 `dataset/`。以上大文件、缓存和本地连接配置均由 Git 忽略

[基线与官方 SDK](baseline.md) · [训练及推理](gpu_training_guide.md)

##### 本地 API 轨迹与后训练产物

按研究目的建立固定目录。以下为当前 `edit-recovery` 研究的结构；其他实验使用同样规则

```text
dataset/edit-recovery/
  training-candidates.json
  confirmation-panel.json
  train.jsonl
  opd.jsonl
output/posttraining/edit-recovery/
  rollouts/<run>/
    rollout.json
    agent.patch
    grade.json
  qwen27-probability/
  qwenflash-probability/
  teacher-adaptation.json
model/adapters/<job>/<uuid>/
  adapter_config.json
  adapter_model.safetensors
  READY.json
```

API 运行目录由已有的 `--output` 显式指定，使用唯一且可读的运行名称。中断时保留已记录事件的 `events.json`，完整轨迹与补丁落盘后自动清理该中间文件。独立评分完成后在同一运行目录保留 `grade.json`。失败轨迹及其校验结果保留，正式训练数据集中维护于 `dataset/`，无需再复制到每个运行目录

API 请求在能够访问指定端点的本机发起。凭据和端点配置放在 `.venv/`，运行产物只记录可追溯的模型、任务及结果身份。目录和文件仅在对应阶段产生
