# TG Video Finder — Telegram 公开视频一键模糊搜索引擎（云端终身版）

专为 **Android 手机 / iPhone / iPad** 打造的 Telegram 公开视频全量模糊搜索引擎：一次云端部署后**彻底不依赖电脑**、**免配代理**、**永久固定网址**，在 Telegram 聊天内直接发词搜，或点左下角 **「🎬 搜视频」** 免密打开极简大图筛选界面！

## 一次性部署流程（完成后三端终身可用）

1. **生成云端凭证（仅执行一次）**：双击 Windows 桌面快捷方式 **「TG搜视频-一键云端配置」**（或运行 `python setup_cloud.py`），自动生成永久登录串 `TG_STRING_SESSION` 与 `data/cloud_secrets.txt`。
2. **部署到免费云平台**（无需信用卡，任选其一）：
   - **Hugging Face Spaces（推荐，免费 16GB 内存）**：见 `deploy/HF_README.md`。
   - **Render / Koyeb（支持私有 GitHub 仓库）**：导入本仓库即可自动识别 `Dockerfile` / `render.yaml`，贴入 Secrets 即可上线。
   - **自有 VPS / NAS**：配置 `.env` 后执行 `docker compose up -d`。
3. **Android / iPhone / iPad 终身使用**：
   - 在三台设备的 Telegram 打开你的私人机器人，直接发模糊词（拼音/错别字/简繁/乱序）或点左下角 **「🎬 搜视频」**（自动静默校验本人身份，免输口令）；
   - 或在手机浏览器打开永久固定网址安装到桌面（Android Chrome 一键安装 / iOS Safari 添加到主屏幕，一次解锁 365 天有效）。

## 本地开发 / 运行测试

```powershell
.\.venv\Scripts\pytest.exe -v
```
