> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# music_mix_rerank (4912)

音频歌单精排与歌手打散、新歌时效约束重排引擎（Python 3.11 纯标准库、CLI + HTTP API + SQLite WAL）。

将听众歌单候选曲目、历史歌手曝光窗与独立新歌配额排期融合计算，输出满足歌手最小间隔、版权半开可播窗、独立新歌保量与曲风/情绪听感连贯的终排播放序列，并将落单结果与配额扣减持久化对账。

## 运行环境与约束

- **运行时**：Python 3.11+（零第三方依赖，仅使用标准库 `sqlite3` / `http.server` / `decimal` / `math` / `unittest`）
- **形态**：纯后端（CLI + `ThreadingHTTPServer` HTTP API + SQLite WAL 持久化）
- **端口映射**：容器内 `8000`，宿主机默认 `18212`

## 目录结构

- `configs/music_mix_policy.json`：冻结语料统计量、温度校准、IPS 裁剪、半衰期、规则优先级与滑动窗多样性策略
- `src/music_mix_rerank/core/playlist_db.py`：SQLite WAL 事务封装、表结构初始化与原子 JSON 落盘
- `src/music_mix_rerank/acoustic_affinity_scorer/`（M1）：声学特征亲和度精排、LogSumExp 稳定缩放、温度校准与 OOD 拒识、批不变性
- `src/music_mix_rerank/skip_rate_debiaser/`（M2）：位置偏置 IPS 逆倾向纠偏与异构渠道分位数校准
- `src/music_mix_rerank/release_recency_curve/`（M3）：新歌发行半衰期曲线与半开版权可播窗 `[valid_from, valid_until)` 校验（WAL 持久化）
- `src/music_mix_rerank/artist_spacing_guard/`（M4）：歌手最小间隔曝光窗与多规则显式优先级裁决（WAL 持久化）
- `src/music_mix_rerank/mood_diversity_solver/`（M5）：曲风/情绪听感连贯性与滑动窗多样性求解及空正样本安全度量
- `src/music_mix_rerank/indie_track_uplifter/`（M6）：独立新歌保量配额最大余额法守恒分配与 WAL 曝光扣减
- `src/music_mix_rerank/playlist_slate_journal/`（M7）：跨模块终排落单、配额守恒对账、原子 JSON 快照与确定性审计回放
- `src/music_mix_rerank/channel_calibration_registry/`（M8）：渠道反馈批证据复核与校准版本化发布、幂等回执、晚到样本隔离与扶持席位守恒回收
- `sample_data/`：候选曲库、正常听众请求、歌手曝光历史、独立新歌配额排期、渠道反馈批次与退化压测批次
- `tests/`：8 个模块独立测试文件 + 1 个端到端集成测试文件

## 快速运行

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI

```bash
# 正常多轮歌单重排演示（含 WAL 状态跨轮传播与守恒对账）
PYTHONPATH=src python3 -m music_mix_rerank.cli demo

# 退化压测批次（极端 logit ±420、OOD 噪音轨、300x 渠道量纲跳变、版权边界失效、空正样本与批不变性）
PYTHONPATH=src python3 -m music_mix_rerank.cli degraded

# 渠道反馈校准发布（生效范围回执、幂等回放、晚到样本隔离、扶持席位回收与 scoped 重排）
PYTHONPATH=src python3 -m music_mix_rerank.cli calibration

# 指定听众与请求时刻执行单次重排
PYTHONPATH=src python3 -m music_mix_rerank.cli rerank --listener usr_7781 --request-ts 2026-12-04T10:00:00Z --slate-size 8

# 查询独立新歌配额分配与守恒状态
PYTHONPATH=src python3 -m music_mix_rerank.cli quota --total-slots 7

# 查询落单台账并执行跨表对账
PYTHONPATH=src python3 -m music_mix_rerank.cli journal
```

### 3. 启动 HTTP API 或 Docker Compose

```bash
# 本地启动 HTTP API（默认监听 0.0.0.0:8000）
PYTHONPATH=src MUSIC_MIX_PORT=18212 python3 -m music_mix_rerank.api

# 或使用 Docker Compose（宿主机 18212 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:18212/healthz
curl -s http://127.0.0.1:18212/routes
```

## 文档

- 接口契约、表结构与跨模块状态传播说明：[docs/SPEC.md](docs/SPEC.md)
- `docs/ARCHITECTURE.md`：子系统边界、关键工程约束与回归测试索引。
