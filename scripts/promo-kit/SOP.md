# InferBench Promo Video Production SOP (`scripts/promo-kit`)

原生适配自企业级视频生产流水线，面向 InferBench 分布式大模型推理评测平台，支持 **4x SSAA Python 渲染**、**HyperFrames (HTML/CSS/GSAP)** 与 **本机 k8s / 模拟控制面真实页面 Playwright 录制** 三路协同。

## 目录结构

- `scripts/promo-kit/render_inferbench_promo.py` — 4x SSAA 原生 1080p@30fps 分镜与官方封面渲染器（Apple Silicon `h264_videotoolbox` 加速）
- `scripts/promo-kit/capture_live_ui.py` — 启动本机 InferBench 模拟控制面（或对接 `deploy/k8s/inferbench-local-k8s.yaml`），使用 Playwright 录制 2× Retina 真实 8 视图控制台画面
- `scripts/promo-kit/render_hf.sh` — HyperFrames (`hyperframes check --at-transitions` + `1920x1080@30fps`) 渲染桥接脚本
- `scripts/promo-kit/sync_audio_srt.py` — 按 `project_hf.json` 毫秒级切分旁白、合成战术级 UI 微音效、导出纯中文 `.srt`
- `scripts/promo-kit/burn_subtitles.py` — 4x SSAA 圆角午夜蓝 `PingFang SC` 字幕胶囊烧录器（安全区 `y=988..1044`）
- `scripts/promo-kit/build_master.sh` — 双母带合成（`zh` + `clean`）、两遍线性 `-16 LUFS` 响度归一化、`attached_pic` 封面双保险及 QA 关键帧提取
- `scripts/promo-kit/hf-template/styles/tokens.css` — 与 `inferbench/interfaces/web_ui/tokens.css` 同源的 1080p 视觉设计 Token

## 一键复现与二次迭代

```bash
cd /path/to/InferBench

# 1.（可选）在本机终端对接模拟控制面录制真实 2x Retina 控制台截图
.venv/bin/python scripts/promo-kit/capture_live_ui.py

# 2. 渲染全部 1080p@30fps 分镜与官方封面
/opt/homebrew/bin/python3 scripts/promo-kit/render_inferbench_promo.py

# 3. 毫秒级同步旁白、UI 微音效与 SRT 字幕
/opt/homebrew/bin/python3 scripts/promo-kit/sync_audio_srt.py output/inferbench-promo-16x9/project_hf.json

# 4. 合成双母带（带字幕 zh + 纯净 clean）并自动提取 QA 关键帧
bash scripts/promo-kit/build_master.sh output/inferbench-promo-16x9/project_hf.json
```
