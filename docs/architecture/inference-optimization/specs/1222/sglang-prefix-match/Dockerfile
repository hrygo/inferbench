# 轻量衍生镜像模板：仅覆盖 2 个纯 Python 调度文件，严禁重装 pip 或修改底层 DTK/DeepEP/DSpark 算子
ARG BASE_IMAGE=<sglang-0.5.18-dtk2604-image>
FROM ${BASE_IMAGE}

COPY patches/server_args.py /usr/local/lib/python3.10/dist-packages/sglang/srt/server_args.py
COPY patches/data_parallel_controller.py /usr/local/lib/python3.10/dist-packages/sglang/srt/managers/data_parallel_controller.py
