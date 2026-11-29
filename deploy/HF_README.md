---
title: TG Video Finder
emoji: 🎬
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# TG Video Finder（云端永久版）

专为 **Android / iPhone / iPad** 打造的 Telegram 公开视频一键模糊搜索引擎。

## 3 步部署到 Hugging Face Spaces（永久免费 16GB 内存，无需信用卡）

1. 打开 [huggingface.co/new-space](https://huggingface.co/new-space) 新建 Space，SDK 选择 **Docker (Blank)**。
2. 上传本项目的 `Dockerfile`、`requirements.txt`、`run.py`、`app/` 文件夹，以及本文件（改名为 `README.md`）。
3. 在 Space 页面点击 **Settings → Variables and secrets → New secret**，把电脑向导生成的 `data/cloud_secrets.txt` 里的键值逐条粘贴保存（**Secrets 100% 加密，外人不可见**）。
4. 等待约 2 分钟构建完成后：
   - 打开你的 Telegram 私人机器人：发一句模糊词直接搜，或点左下角 **「🎬 搜视频」** 免密打开极简大图界面；
   - 或在 Android / iPhone / iPad 浏览器打开 `https://<你的用户名>-<Space名>.hf.space` 添加到桌面，终身可用！
