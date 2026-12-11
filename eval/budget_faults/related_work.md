# Related work: recovery for worker budget faults

All entries were checked on 2026-12-06 against arXiv abstract pages, PMLR, USENIX or ACM
pages. "Checked" means the title, authors, date and venue were confirmed and the
abstract was read. The full papers were **not** read, so numbers come from abstracts only.
Unverified leads from the brief are listed at the end.

## Comparison table

| Work | Venue / status | Problem | Mechanism | Reported finding (abstract) | Relation to our contribution |
|---|---|---|---|---|---|
| Zaharia et al., *Resilient Distributed Datasets* | NSDI 2012, peer-reviewed | Fault tolerance for in-memory cluster compute | Lineage graph; recompute only lost partitions | Lost work recovered by recomputation, without replication | Same principle: recompute only the failed unit and keep valid siblings. Our failed unit is one worker *step*, not a whole task. |
| Moritz et al., *Ray* | OSDI 2018, peer-reviewed | Dynamic task graphs for AI workloads | Lineage-based task re-execution; tasks decoupled from workers | Task-level fault tolerance at scale | Tasks can move to any worker. We use the same task/worker separation (recovery slot). |
| Elnozahy, Alvisi, Wang, Johnson, *A Survey of Rollback-Recovery Protocols in Message-Passing Systems* | ACM Computing Surveys 34(3), 2002, peer-reviewed | Consistent rollback | Checkpointing, logging, orphan/consistency analysis | Taxonomy; domino effect avoidance | Our workers send no messages to each other before the batch barrier, so a per-worker checkpoint is always consistent. No coordinated checkpoint is needed. |
| Kim et al., *An LLM Compiler for Parallel Function Calling* (arXiv 2312.04511) | ICML 2024, peer-reviewed | Parallel tool execution | Planner, task-fetching unit and executor over a DAG; replanning | Up to 3.7× latency, 6.7× cost, ~9% accuracy vs ReAct | Planned dependency graph. Our Lead's batches are already a two-level DAG, so we did not add a separate planner graph. |
| Zhang et al., *Which Agent Causes Task Failures and When?* (arXiv 2505.00212) | ICML 2025 (spotlight), peer-reviewed | Failure attribution in MAS | Who&When benchmark; all-at-once, step-by-step and binary-search LLM attribution | Best method 8.77% step accuracy on hand-crafted systems | Shows that LLM-based localization is unreliable. We avoid it: budget faults surface as a typed status, so localization is exact and costs nothing. |
| Cemri, Pan et al., *Why Do Multi-Agent LLM Systems Fail?* (arXiv 2503.13657) | NeurIPS 2025 (Datasets & Benchmarks poster), peer-reviewed | Failure taxonomy | MAST: 14 modes in 3 categories, κ = 0.88 | Many failures come from system design, not only the LLM | Budget exhaustion is a system-design failure (resource policy). That argues for a runtime fix rather than a prompt fix. |
| Yu, Ding, Sato, *DynTaskMAS* (arXiv 2503.07675) | ICAPS 2025, peer-reviewed | Async parallel MAS execution | Dynamic task graph generator, async engine, context manager | 21–33% less execution time (authors' claim) | Dynamic task graphs and scheduling. Our workers are interchangeable, so a scheduler adds no benefit (see design). |
| Liu et al., *Budget-Aware Tool Use Enables Effective Agent Scaling* (arXiv 2511.17006) | COLM 2026 (per arXiv comment), peer-reviewed | Tool-call budgets for search agents | Budget Tracker plug-in; BATS test-time scaling | Larger budgets alone do not help; budget awareness does | Our fault cuts a worker's budget. Recovery restores the *standard* envelope, not a larger one. |
| Zhuang et al., *AgentRewind* (arXiv 2608.14380) | Preprint, Aug 2026 | Long-horizon agent recovery | Aligned checkpoints of context and environment; rewind and resume with prior-attempt information | Higher success and checklist progress (no numbers in abstract) | Closest single-agent analogue of checkpoint resume. We apply it per worker inside a parallel batch, with no environment to restore (read-only tools). |
| Wu et al., *Safe to Resume?* (arXiv 2608.29381) | Preprint, Aug 2026 (cs.CR) | Safety of checkpoint/rollback | Execution model; five failure modes; attacks on LangGraph and others | Resume can break execution-continuity assumptions | Caution for our fork: we resume only read-only, idempotent document reads, and fork into a new thread rather than rewinding the source. |
| Zhao et al., *AgentTether* (arXiv 2607.06273) | Preprint, Jul 2026 (cs.SE) | Post-run diagnosis and repair | Critical Transition Graph; analyst LLM; repair memory | Repairs 59.04% (Qwen3.7-max) and 65.12% (GPT-5.4) of failed τ-bench Banking tasks | Graph-guided localization for semantic failures. Lists multi-agent repair as future work, which is our setting. |
| Suresh Babu, Agrawal, *Self-Healing Agentic Orchestrators* (arXiv 2606.01416) | Preprint, May 2026 | Fault-tolerant tool orchestration | Observable failure signal → failure class → targeted recovery under explicit budget | 98.8% vs 94.5% (retry-only) and 93.8% (full replan) | Same control structure as our trigger: observable signal → cheapest action. Theirs is single-orchestrator over synthetic faults. |
| Hu Wei, *From Agent Loops to Structured Graphs* (arXiv 2604.11378) | Preprint, Apr 2026; position paper with no implementation | Execution model for agents | Static DAG, immutable plan versions, recovery-escalation protocol | No empirical results (stated in abstract) | Motivates bounded escalation (our `max_attempts`, then fall back to Lead re-delegation). |

## What the literature suggests for our system

1. **Recompute the smallest failed unit** (RDD, Ray). Here the smallest unit is one worker
   step, and LangGraph already persists a checkpoint per step. The repository indexes
   them (`recovery_points`), so step-level resume needs no new storage.
2. **Separate tasks from workers** (Ray, DynTaskMAS). Workers share one endpoint and one
   prompt, so a "different worker" is a new logical slot with its own fault decision.
   A scheduler that chooses among slots has nothing to optimize, so it was not built.
3. **Localize cheaply when the failure is typed** (Who&When shows LLM attribution is
   unreliable). Budget exhaustion is a typed terminal status, so detection is exact and free.
4. **Bound recovery** (self-healing orchestrators, SGH): a fixed attempt cap, then the existing
   Lead re-delegation path.

## Novelty assessment

We claim no new algorithm. Step-level checkpoint resume (AgentRewind) and task re-execution
on another worker (Ray) both exist. The contribution is an empirical one, made within this
system: online, non-oracle, in-batch resume of a budget-exhausted worker into a new slot,
measured against the Lead's own re-delegation, full restart and the teammates' oracle
batch replay, with matched resource accounting. We found no verified work that measures
this inside a lead/worker research MAS. That conclusion rests on a short search, not an
exhaustive survey.

## Unverified leads from the brief

- **EDGAR**: no paper with that name was found. The search returned unrelated graph-recovery
  work (e.g. an "Experience Memory Graph" preprint, arXiv 2607.13884, not checked). Not cited.
- **Graph-guided agent recovery / dynamic workflow repair**: covered by AgentTether and SGH above.

## BibTeX

```bibtex
@inproceedings{zaharia2012rdd,
  title={Resilient Distributed Datasets: A Fault-Tolerant Abstraction for In-Memory Cluster Computing},
  author={Zaharia, Matei and Chowdhury, Mosharaf and Das, Tathagata and Dave, Ankur and Ma, Justin and McCauley, Murphy and Franklin, Michael J. and Shenker, Scott and Stoica, Ion},
  booktitle={9th USENIX Symposium on Networked Systems Design and Implementation (NSDI)},
  year={2012}
}
@inproceedings{moritz2018ray,
  title={Ray: A Distributed Framework for Emerging {AI} Applications},
  author={Moritz, Philipp and Nishihara, Robert and Wang, Stephanie and Tumanov, Alexey and Liaw, Richard and Liang, Eric and Elibol, Melih and Yang, Zongheng and Paul, William and Jordan, Michael I. and Stoica, Ion},
  booktitle={13th USENIX Symposium on Operating Systems Design and Implementation (OSDI)},
  year={2018}
}
@article{elnozahy2002survey,
  title={A Survey of Rollback-Recovery Protocols in Message-Passing Systems},
  author={Elnozahy, E. N. and Alvisi, Lorenzo and Wang, Yi-Min and Johnson, David B.},
  journal={ACM Computing Surveys},
  volume={34}, number={3}, pages={375--408},
  year={2002}, doi={10.1145/568522.568525}
}
@inproceedings{kim2024llmcompiler,
  title={An {LLM} Compiler for Parallel Function Calling},
  author={Kim, Sehoon and Moon, Suhong and Tabrizi, Ryan and Lee, Nicholas and Mahoney, Michael W. and Keutzer, Kurt and Gholami, Amir},
  booktitle={Proceedings of the 41st International Conference on Machine Learning (ICML)},
  year={2024}
}
@inproceedings{zhang2025which,
  title={Which Agent Causes Task Failures and When? On Automated Failure Attribution of {LLM} Multi-Agent Systems},
  author={Zhang, Shaokun and Yin, Ming and others},
  booktitle={Proceedings of the 42nd International Conference on Machine Learning (ICML)},
  series={PMLR}, volume={267},
  year={2025}
}
@inproceedings{cemri2025mast,
  title={Why Do Multi-Agent {LLM} Systems Fail?},
  author={Cemri, Mert and Pan, Melissa Z. and others},
  booktitle={Advances in Neural Information Processing Systems (NeurIPS), Datasets and Benchmarks Track},
  year={2025}
}
@inproceedings{yu2025dyntaskmas,
  title={{DynTaskMAS}: A Dynamic Task Graph-driven Framework for Asynchronous and Parallel {LLM}-based Multi-Agent Systems},
  author={Yu, Junwei and Ding, Yepeng and Sato, Hiroyuki},
  booktitle={Proceedings of the International Conference on Automated Planning and Scheduling (ICAPS)},
  year={2025}
}
@inproceedings{liu2026budget,
  title={Budget-Aware Tool Use Enables Effective Agent Scaling},
  author={Liu, Tengxiao and Wang, Zifeng and Miao, Jin and Hsu, I-Hung and Yan, Jun and Chen, Jiefeng and Han, Rujun and Xu, Fangyuan and Chen, Yanfei and Jiang, Ke and Daruki, Samira and Liang, Yi and Wang, William Yang and Pfister, Tomas and Lee, Chen-Yu},
  booktitle={Conference on Language Modeling (COLM)},
  year={2026}, note={arXiv:2511.17006}
}
@misc{zhuang2026agentrewind,
  title={{AgentRewind}: Recoverable Execution for Long-Horizon {LLM} Agents},
  author={Zhuang, Yu and Chen, Kefei and Duan, Yitong and Zheng, Shuxin and Li, Jian and Zhang, Xu-Yao},
  year={2026}, eprint={2608.14380}, archivePrefix={arXiv}
}
@misc{wu2026safe,
  title={Safe to Resume? Breaking Execution Continuity of Agent Execution via Rollback},
  author={Wu, Guanlong and Li, Dahui and Jiang, Ke and Niu, Jianyu and Wang, Cong and Zhang, Yinqian},
  year={2026}, eprint={2608.29381}, archivePrefix={arXiv}
}
@misc{zhao2026agenttether,
  title={{AgentTether}: Graph-Guided Diagnosis and Runtime Intervention for Reliable {LLM} Agent Operation},
  author={Zhao, Chenyu and Zhang, Shenglin and Gu, Wenwei and Sun, Yongqian and Pei, Dan and Bansal, Chetan and Rajmohan, Saravan and Ma, Minghua},
  year={2026}, eprint={2607.06273}, archivePrefix={arXiv}
}
@misc{sureshbabu2026selfhealing,
  title={Self-Healing Agentic Orchestrators for Reliable Tool-Augmented Large Language Model Systems},
  author={Suresh Babu, Rahul and Agrawal, Adarsh},
  year={2026}, eprint={2606.01416}, archivePrefix={arXiv}
}
@misc{wei2026sgh,
  title={From Agent Loops to Structured Graphs: A Scheduler-Theoretic Framework for {LLM} Agent Execution},
  author={Wei, Hu},
  year={2026}, eprint={2604.11378}, archivePrefix={arXiv}
}
```

The Zhang et al. and Cemri et al. entries abbreviate their long author lists with
"others". Expand them from the PMLR and NeurIPS pages before submission.
