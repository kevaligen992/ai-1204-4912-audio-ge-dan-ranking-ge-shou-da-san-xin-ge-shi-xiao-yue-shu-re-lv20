# 技术规格说明书（SPEC）

## 1. 业务目标与核心对象

`music_mix_rerank` 面向音频流媒体歌单精排与重排场景，接收听众候选曲目集合、实时声学画像、屏蔽歌手清单及请求时间戳，结合 SQLite WAL 中的历史歌手曝光窗、版权可播排期与独立新歌保量预算，生成满足以下硬/软约束的终排播放序列：

1. **声学亲和度与异类音轨拒识（M1）**：多头 logit 数值稳定、温度校准、OOD 噪音轨拦截与推理批不变性。
2. **位置偏置与渠道异构对齐（M2）**：对历史曝光位置进行裁剪 IPS 纠偏，将不同客户端渠道的互动原始量纲对齐到 `[0, 1]` 分位数空间。
3. **新歌时效衰减与半开版权窗（M3）**：基于 `[valid_from, valid_until)` 半开区间过滤过期或未上架曲目，按半衰期计算新歌新鲜度加分。
4. **歌手最小间隔与显式规则裁决（M4）**：依据听众历史播放槽位序号，按显式优先级表（`BLOCKED_ARTIST=100 > HARD_ADJACENCY_GUARD=80 > FEATURED_PROTECT=60 > SOFT_SPACING_PENALTY=40 > PASS_CLEAN=10`）输出可审计裁决轨迹。
5. **独立新歌配额守恒分配（M6）**：采用 `Decimal` 最大余额法计算各独立层级整型保量槽位，受持久化剩余预算与在场可播供给约束。
6. **听感连贯与滑动窗多样性求解（M5）**：按序构造终排序列，兼顾相邻 BPM/能量/情绪平滑过渡、滑动窗内曲风打散、歌单内硬歌手间隔与独立新歌槽位兑现，并提供空正样本安全评估指标。
7. **落单持久化与跨表对账（M7）**：将终排序列写入 WAL 账本，回写 M4 曝光窗、扣减 M6 配额预算、落盘原子 JSON 审计快照并执行全链路守恒校验。
8. **渠道反馈校准版本化发布（M8）**：对密封反馈批做证据复核（最小样本量、晚到隔离、非法值隔离），按渠道粒度裁决生效范围并单调推进 `calibration_version`；同批重试/并发发布幂等回放回执，未生效渠道沿用旧校准且其预留扶持席位守恒回收至可分配池，下一张歌单严格引用已发布范围。

## 2. 模块依赖拓扑（无环 DAG）

跨模块引用严格限制在公开门面文件（`__init__.py`、`contracts.py`、`service.py`），禁止穿透任何私有计算引擎文件：

- `M1 acoustic_affinity_scorer`：零内部模块依赖
- `M2 skip_rate_debiaser`：零内部模块依赖
- `M3 release_recency_curve` -> `core.playlist_db`
- `M4 artist_spacing_guard` -> `core.playlist_db`
- `M6 indie_track_uplifter` -> `core.playlist_db`, `M3.contracts`
- `M5 mood_diversity_solver` -> `M1.contracts`, `M2.contracts`, `M3.contracts`, `M4.contracts`, `M6.contracts`
- `M7 playlist_slate_journal` -> `core.playlist_db`, `M5.contracts`, `M4.service`, `M6.contracts`, `M6.service`
- `M8 channel_calibration_registry` -> `core.playlist_db`, `M2.contracts`, `M2.ips_calibrator`

## 3. 跨模块状态与版本传播链路

1. **M3 版权与目录版本**：`release_windows` 表持久化每首歌的 `[valid_from, valid_until)` 与 `catalog_version`，向 M6 传递可播曲目集，向 M7 传递 `catalog_version`。
2. **M4 听众曝光窗**：`artist_exposures` 表按 `(listener_id, slot_seq)` 记录历史播放；当 M7 提交一次歌单后，M4 的 `slot_seq` 递增，同一听众的下一次请求立即感知最新歌手冷却距离。
3. **M6 配额版本与守恒**：`indie_quota_budgets` 与 `indie_quota_ledger` 维护 `initial_budget`、`consumed_budget`、`remaining_budget` 与单调递增的 `budget_version`；每次提交扣减后校验 `initial_budget == consumed_budget + remaining_budget` 且账本汇总一致。
4. **M7 落单与回放**：`slate_journal` 与 `slate_items` 记录 `slate_id`、各上游版本号与排序明细，并可通过 `write_json_atomic` 导出无半写风险的 JSON 审计快照。
5. **M8 校准版本与生效范围**：`calibration_publications` 以 `batch_id` 唯一约束保证同批发布幂等，`calibration_version` 在 `BEGIN IMMEDIATE` 事务内单调递增；`calibration_channel_states` 仅推进生效渠道的锚点（分位 knots + SNIPS 基线），未生效渠道保留旧版本；`calibration_quarantine` 隔离晚到/非法样本且永不回写已发布状态；`calibration_slot_ledger` 守恒记录扶持席位 `provisional == reserved + released`，释放席位汇入可分配池。

## 4. SQLite WAL 表结构

所有连接均启用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`：

- `release_windows(track_id PK, artist_id, release_ts, valid_from, valid_until, catalog_version, updated_at)`
- `artist_exposures(exposure_id PK, listener_id, artist_id, track_id, slot_seq, played_at, slate_id)`
- `indie_quota_budgets(schedule_id, tier_id, weight, initial_budget, consumed_budget, remaining_budget, budget_version, updated_at)`
- `indie_quota_ledger(ledger_id PK, schedule_id, slate_id, tier_id, allocated_slots, consumed_slots, budget_version, recorded_at)`
- `slate_journal(slate_id PK, request_id, listener_id, request_ts, catalog_version, spacing_policy_version, budget_version, calibration_version, total_tracks, indie_tracks, reconciled, audit_payload, created_at)`
- `slate_items(slate_id, position, track_id, artist_id, genre, mood, is_indie, indie_tier, final_score, spacing_rule)`
- `calibration_batches(batch_id PK, feedback_digest, status, sample_count, sealed_ts, received_at)`
- `calibration_publications(calibration_version PK, batch_id UNIQUE, effective_channels, ineffective_channels, slot_summary, receipt_json, published_at)`
- `calibration_channel_states(channel PK, active_version, sample_count, evidence_hash, artifact_json, updated_at)`
- `calibration_quarantine(quarantine_id PK, batch_id, channel, track_id, reason, observed_ts, recorded_at)`
- `calibration_slot_ledger(entry_id PK, calibration_version, channel, provisional_slots, reserved_slots, released_slots, recorded_at)`

## 5. CLI 与 HTTP API 契约

### CLI 子命令（`python3 -m music_mix_rerank.cli`）

- `demo`：运行 `sample_data/` 两轮听众请求，输出完整重排结果、版本递进与对账状态 JSON
- `degraded`：运行退化压测批次，输出全部极端输入与陷阱验证结论 JSON
- `calibration`：发布渠道反馈校准批次，验证幂等回放与晚到样本隔离，并按已发布生效范围执行下一张歌单重排
- `rerank`：针对指定听众、时间戳与歌单长度执行一次完整重排并落单
- `quota`：测试指定总槽位的最大余额法分配并输出配额守恒报告
- `journal`：列举近期落单记录、执行跨表对账并支持按 `--slate-id` 回放

### HTTP API 路由（`python3 -m music_mix_rerank.api`，支持纯函数 `dispatch()`）

| Method | Path | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 健康探针，返回服务版本、WAL 模式与策略版本 |
| `GET` | `/routes` | 返回完整路由清单 |
| `GET` | `/api/v1/demo` | 运行正常演示批次 |
| `GET` | `/api/v1/degraded` | 运行退化诊断批次 |
| `POST` | `/api/v1/rerank` | 执行 M1..M7 完整重排并落单 |
| `POST` | `/api/v1/score/affinity` | 调用 M1 声学亲和度与 OOD 检测 |
| `POST` | `/api/v1/debias/skip` | 调用 M2 位置偏置 IPS 与渠道分位数校准 |
| `GET` | `/api/v1/quota/status` | 查询 M6 独立新歌配额守恒状态 |
| `POST` | `/api/v1/quota/allocate` | 调用 M6 最大余额法槽位分配 |
| `GET` | `/api/v1/journal/reconcile` | 执行 M7 跨表对账与指定 `slate_id` 回放 |
| `POST` | `/api/v1/calibration/publish` | 发布密封渠道反馈批，返回生效范围/未生效渠道回执（同批幂等） |
| `POST` | `/api/v1/calibration/late-samples` | 隔离晚到渠道样本，不改写已发布曲序/额度/台账 |
| `GET` | `/api/v1/calibration/active` | 查询当前生效校准范围与扶持席位可分配池 |
| `GET` | `/api/v1/calibration/demo` | 运行校准发布、幂等回放与 scoped 重排演示 |
