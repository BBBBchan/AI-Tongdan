# 单卡视觉与语音服务

`single_gpu.py` 在已分配的单张GPU中，用两个独立Python环境运行视觉服务与切片语音服务。它不申请平台资源、不读取调度凭据，也不包含资源池、节点、内部IP或机器专用路径。平台申请和存储挂载由部署者在自己的环境完成。

默认配置面向至少130000 MiB显存的单卡：视觉为Qwen3.8-27B-FP8，语音在线与离线均为Qwen3-ASR-1.7B，离线另用Qwen3-ForcedAligner-0.6B。视觉显存预算为50%、并发为2，两个服务共用可见GPU 0。实际延迟、显存和准确率仍需在目标机器验证。

先按[部署说明](../docs/deployment.md)安装两个环境、下载本地权重，并使用 `deploy/configure_local.py` 创建私有API密钥。以下是路径模板，必须替换为自己的环境；不要将填好凭据的配置提交到Git：

```bash
export CLIPPER_DATA_DIR=/mnt/storage/ai-tongdan/clipping-data
export VISION_PYTHON=/opt/vision/bin/python
export AUDIO_PYTHON=/opt/audio/bin/python
export VISION_API_KEY_FILE=/mnt/storage/ai-tongdan/secrets/vision_api_key.txt
export AUDIO_API_KEY_FILE=/mnt/storage/ai-tongdan/secrets/audio_api_key.txt

python -B deploy/single_gpu.py --dry-run
python -B deploy/single_gpu.py
```

权重默认位于仓库根目录的 `data/models/`。可用 `VISION_MODEL_DIR`、`AUDIO_MODEL_DIR`、`AUDIO_OFFLINE_MODEL_DIR`、`AUDIO_ALIGNER_MODEL_DIR`、`SPEAKER_MODEL_FILE` 修改路径。实时和离线ASR应指向相同的1.7B快照。两个Python环境分别需要视觉与语音依赖；共享启动器本身仅使用标准库。

启动器先等待视觉服务的认证健康检查，再启动语音；任何子服务退出都会停止其同伴。收到终止信号时结束两个进程组。日志、临时文件和编译缓存写入 `CLIPPER_DATA_DIR` 所在存储卷，不把模型放入网页容器中加载。密钥文件要求权限600。

默认只监听 `127.0.0.1:8920` 与 `127.0.0.1:8921`。需要跨容器访问时，显式配置 `VISION_HOST`、`AUDIO_HOST` 并自行限制网络访问；客户端使用匹配密钥。随后在本地端点文件中配置视觉 `/v1` 与语音根地址，并以私有路径传给 `CLIPPER_MODEL_ENDPOINT_FILE`、`CLIPPER_AUDIO_ENDPOINT_FILE`。

健康检查通过后，仍需验证真实图片理解、实时 `/analyze`、整段 `/transcribe_clip` 及两服务同时推理，再启用直播自动剪辑。权重、密钥、端点文件、日志和平台任务回执均为运行数据，不属于公开源码。
