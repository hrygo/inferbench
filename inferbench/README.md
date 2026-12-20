# InferBench（Python 发行包）

`inferbench` 是独立的分布式推理压测、实验编排、离线分析与台账契约导出 Python 发行包。完整的项目说明、架构、部署与开发指南见仓库根目录的 [README.md](../README.md) 与 [docs/](../docs/)。

## 安装

```bash
python -m pip install "inferbench[control]"   # Control Plane
python -m pip install "inferbench[agent]"     # Node Agent
python -m pip install "inferbench[analysis]"  # 离线分析
python -m pip install "inferbench[dev]"       # 开发全量
```

`control`、`agent`、`analysis` 与 `dev` extras 只声明各自需要的第三方依赖；没有任何额外应用包依赖。

安装后 CLI 入口为 `inferbench`：

```bash
inferbench --help
inferbench doctor
```

源码开发：

```bash
python -m pip install -e "./inferbench[dev]"
pytest -q
```

## 组成

- `domain/`：纯领域模型、策略、协议状态机、计算器。
- `ports/`：storage / transport / collector / loadgen / runner / analysis / export 边界。
- `application/`：舰队、规划、无人值守编排、分析、导出、台账契约、原子实验目录与预设。
- `adapters/`：SQLite、采集器、httpx 与外部压测适配器、handback 导出、离线分析、离线包构建、台账桥。
- `interfaces/`：CLI、Control API、Node Agent API、Web UI、Agent 工具契约。

包级接口 / 不变量 / 副作用契约见 [`EGM.md`](./EGM.md)；仓库部署边界见 [`deploy/EGM.md`](../deploy/EGM.md)。
