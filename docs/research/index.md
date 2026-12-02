##### 当前研究

| 文档 | 职责 |
| --- | --- |
| [后训练、仓库实评与正式提交](verified_recovery.md) | 当前执行方案，含旧候选实评、纠错 SFT、24 题选包、ZIP 交付及 Kaggle 回执 |
| [可执行软件修复题与教师轨迹蒸馏](teacher_trajectories.md) | 论文依据、教师选择、成本与数据质量 |
| [执行环境审计](execution_alignment.md) | 本地与官方环境已知差异 |
| [训练及推理工作流](../workflow/gpu_training_guide.md) | 代码入口、目录和产物导航 |

##### 历史研究

| 文档 | 职责 |
| --- | --- |
| [Harness 结论](harness_closeout.md) | 冻结基线、公开方案比较、正式评分及历史实验 |
| [初期私榜微调方案](private_leaderboard_training.md) | 比赛规则、数据来源和初期设计 |
| [初期训练交接](training_handoff.md) | 旧轨迹包、历史训练及部署验收 |
| [编辑时机与补丁验证的 LoRA 微调](lora_edit_and_check.md) | Nir Aberman 团队的方案和结果 |
| [低秩权重编辑的行为回放与跨仓库验证](low_rank_edit_validation.md) | Özgün Genç 团队的方案和结果 |
| [零权重 LoRA 与缩放对照](first_turn_comparison.md) | 原生终止信号、缩放诊断与整题结果 |
| [真实决策点 SFT](decision_sft.md) | 原生终止信号修正后的训练和评测 |
| [公开预算型 Harness](public_method.md) | 配置复现与独立验证 |
| [公开长上下文 LoRA](public_adapter.md) | 已发布权重的量化部署与修复对照 |
| [部分补丁补全的 LoRA 微调](repair_completion.md) | 本项目训练、部署、提交和配对结果 |

##### 固定题集

`development_set.json`、`confirmation_set.json`、`replication_set.json`、`remaining_acceptance_set.json` 为历史分组元数据，保留原文件名。下一轮按仓隔离的预定选题规则见[当前研究计划](verified_recovery.md)，题单在训练前冻结

原始补丁、轨迹、JUnit、校验协议及回执保存在实验归档
