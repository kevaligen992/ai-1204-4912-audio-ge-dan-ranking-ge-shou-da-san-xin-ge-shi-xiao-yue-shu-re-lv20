# 架构与核心设计 · music_mix_rerank (4912)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `acoustic_affinity_scorer` | 冻结语料统计量声学亲和度精排、LogSumExp 稳定缩放、温度校准与 OOD 异类音轨拒识、批不变性保障 | `src/music_mix_rerank/acoustic_affinity_scorer/contracts.py` `src/music_mix_rerank/acoustic_affinity_scorer/affinity_engine.py` `src/music_mix_rerank/acoustic_affinity_scorer/service.py` | `tests/test_acoustic_affinity_scorer.py` |
| `skip_rate_debiaser` | 歌单展示位置偏置裁剪 IPS 逆倾向纠偏与异构渠道分位数单调映射校准 | `src/music_mix_rerank/skip_rate_debiaser/contracts.py` `src/music_mix_rerank/skip_rate_debiaser/ips_calibrator.py` `src/music_mix_rerank/skip_rate_debiaser/service.py` | `tests/test_skip_rate_debiaser.py` |
| `release_recency_curve` | 新歌发行半衰期衰减曲线计算、半开版权可播窗 `[valid_from, valid_until)` 归属校验与 WAL 持久排期 | `src/music_mix_rerank/release_recency_curve/contracts.py` `src/music_mix_rerank/release_recency_curve/recency_engine.py` `src/music_mix_rerank/release_recency_curve/service.py` | `tests/test_release_recency_curve.py` |
| `artist_spacing_guard` | 听众历史歌手曝光窗 SQLite WAL 管理与屏蔽/硬间隔/精选保护/软惩罚多规则显式优先级裁决 | `src/music_mix_rerank/artist_spacing_guard/contracts.py` `src/music_mix_rerank/artist_spacing_guard/spacing_arbitrator.py` `src/music_mix_rerank/artist_spacing_guard/service.py` | `tests/test_artist_spacing_guard.py` |
| `mood_diversity_solver` | 融合 M1..M4 与 M6 信号执行情绪/BPM 听感连贯与滑动窗多样性重排，提供空正样本安全评估指标 | `src/music_mix_rerank/mood_diversity_solver/contracts.py` `src/music_mix_rerank/mood_diversity_solver/slate_optimizer.py` `src/music_mix_rerank/mood_diversity_solver/service.py` | `tests/test_mood_diversity_solver.py` |
| `indie_track_uplifter` | 独立新歌分层保量配额 Decimal 最大余额法守恒分配与 SQLite WAL 事务扣减防超卖 | `src/music_mix_rerank/indie_track_uplifter/contracts.py` `src/music_mix_rerank/indie_track_uplifter/quota_allocator.py` `src/music_mix_rerank/indie_track_uplifter/service.py` | `tests/test_indie_track_uplifter.py` |
| `playlist_slate_journal` | 终排歌单 WAL 落单、回写 M4 曝光窗与 M6 配额扣减、原子 JSON 审计快照与跨表守恒对账回放 | `src/music_mix_rerank/playlist_slate_journal/contracts.py` `src/music_mix_rerank/playlist_slate_journal/journal_ledger.py` `src/music_mix_rerank/playlist_slate_journal/service.py` | `tests/test_playlist_slate_journal.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M4 `artist_spacing_guard`：多条业务规则（屏蔽歌手/硬间隔/精选保护/软衰减）并发命中时避免依赖分支顺序；采集全部触发规则并按显式优先级表降序裁决，保证规则求值顺序无关 | `src/music_mix_rerank/artist_spacing_guard/spacing_arbitrator.py:126` | `tests/test_artist_spacing_guard.py::TestArtistSpacingGuard::test_blocked_artist_beats_featured_protect`, `tests/test_artist_spacing_guard.py::TestArtistSpacingGuard::test_arbitration_order_invariance` |
| INV-02 | M3 `release_recency_curve`：版权可播时间窗严格执行左闭右开 `[valid_from, valid_until)`，在 `valid_until` 精确截止时刻拒绝播放并防止相邻版权分段在交界点重复命中 | `src/music_mix_rerank/release_recency_curve/recency_engine.py:18` | `tests/test_release_recency_curve.py::TestReleaseRecencyCurve::test_half_open_valid_from_inclusive_valid_until_exclusive`, `tests/test_release_recency_curve.py::TestReleaseRecencyCurve::test_adjacent_license_segments_exclusive_at_handoff` |
| INV-03 | M6 `indie_track_uplifter`：独立新歌保量配额使用 `Decimal` 最大余额法（Hamilton）分配整型槽位，结合上限重分配与 WAL 事务扣减，保证总额严格守恒与 `initial == consumed + remaining` | `src/music_mix_rerank/indie_track_uplifter/quota_allocator.py:24` | `tests/test_indie_track_uplifter.py::TestIndieTrackUplifter::test_largest_remainder_exact_sum_conservation`, `tests/test_indie_track_uplifter.py::TestIndieTrackUplifter::test_wal_quota_decrement_and_conservation_audit` |
| INV-04 | M1 `acoustic_affinity_scorer`：多头声学打分在极端 logit（如 `±420`、`+900`）下通过最大值平移 LogSumExp 与非有限值门禁防止 `exp` 上溢与 `0/0` NaN | `src/music_mix_rerank/acoustic_affinity_scorer/affinity_engine.py:15` | `tests/test_acoustic_affinity_scorer.py::TestAcousticAffinityScorer::test_logsumexp_extreme_logits_stability` |
| INV-05 | M5 `mood_diversity_solver`：离线/在线排序评估（NDCG@K、Recall@K、MAP@K）在空正样本集合或空候选列表时返回结构化 `EMPTY_POSITIVES`/`EMPTY_SLATE` 与 `value=None`，队列汇总剔除不可评切片避免除零或静默归零 | `src/music_mix_rerank/mood_diversity_solver/slate_optimizer.py:77` | `tests/test_mood_diversity_solver.py::TestMoodDiversitySolver::test_empty_positive_labels_safe_metrics`, `tests/test_mood_diversity_solver.py::TestMoodDiversitySolver::test_cohort_aggregation_excludes_non_evaluable_slices` |
| INV-06 | M1 `acoustic_affinity_scorer`：温度缩放校准多头概率尖锐度，并基于冻结语料均值/方差计算声学特征 RMS 标准化距离，对异常噪声轨执行 OOD 拒识置零 | `src/music_mix_rerank/acoustic_affinity_scorer/affinity_engine.py:106` | `tests/test_acoustic_affinity_scorer.py::TestAcousticAffinityScorer::test_ood_noise_track_rejection`, `tests/test_acoustic_affinity_scorer.py::TestAcousticAffinityScorer::test_temperature_calibration_sharpness` |
| INV-07 | M2 `skip_rate_debiaser`：对前排展示偏置采用有界裁剪 IPS/SNIPS 逆倾向纠偏，并通过渠道内中位秩分位数映射消除 300x 异构渠道量纲跳变 | `src/music_mix_rerank/skip_rate_debiaser/ips_calibrator.py:38` | `tests/test_skip_rate_debiaser.py::TestSkipRateDebiaser::test_heterogeneous_300x_channel_scale_jump_neutralized`, `tests/test_skip_rate_debiaser.py::TestSkipRateDebiaser::test_ips_compensates_deeper_display_position` |
| INV-08 | M1 `acoustic_affinity_scorer`：单条音轨标准化与多头打分严格使用冻结语料统计量并忽略 padding 占位，保证 `batch=1` 与 `padded batch=6` 推理分数位级一致 | `src/music_mix_rerank/acoustic_affinity_scorer/affinity_engine.py:51` | `tests/test_acoustic_affinity_scorer.py::TestAcousticAffinityScorer::test_batch_invariance_single_vs_padded`, `tests/test_acoustic_affinity_scorer.py::TestAcousticAffinityScorer::test_batch_invariance_with_diverse_real_peers` |
