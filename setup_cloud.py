from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess

import httpx
import segno
from telethon import TelegramClient, errors
from telethon.sessions import StringSession

from app.config import BASE_DIR, ConfigManager, DATA_DIR, generate_passcode


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{prompt}{suffix}: ").strip()
    return val if val else default


def build_deploy_bundle(bundle_dir: Path | None = None) -> Path:
    """Assemble a clean, self-contained directory ready to upload to Hugging Face Spaces / Docker cloud."""
    target = bundle_dir or (DATA_DIR / "deploy_bundle")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)

    for fname in ("Dockerfile", ".dockerignore", "requirements.txt", "run.py"):
        src = BASE_DIR / fname
        if src.exists():
            shutil.copy2(src, target / fname)

    hf_readme = BASE_DIR / "deploy" / "HF_README.md"
    if hf_readme.exists():
        shutil.copy2(hf_readme, target / "README.md")

    shutil.copytree(
        BASE_DIR / "app",
        target / "app",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    return target


async def _run_wizard() -> None:
    print("\n" + "=" * 64)
    print("  TG Video Finder — 一次操作终身免维护 · 云端一键部署向导")
    print("  （完成后彻底关掉电脑，Android / iPhone / iPad 终身直接用！）")
    print("=" * 64 + "\n")

    cfg_mgr = ConfigManager(apply_env=False)
    cfg = cfg_mgr.config

    # 1. Temporary proxy just for this one-time PC login
    print("【第 1/5 步】本机临时代理（仅本次电脑端执行使用，上云后完全免代理）")
    use_proxy = _ask("当前电脑访问 Telegram / HuggingFace 是否需要本地代理？(y/n)", "y" if cfg.proxy.enabled else "n").lower()
    proxy_dict = None
    proxy_url = None
    if use_proxy in ("y", "yes"):
        scheme = _ask("代理协议 (http / socks5)", cfg.proxy.scheme or "http").lower()
        host = _ask("代理地址", cfg.proxy.host or "127.0.0.1")
        port = int(_ask("代理端口", str(cfg.proxy.port or 7890)))
        proxy_dict = {"proxy_type": scheme, "addr": host, "port": port, "rdns": True}
        proxy_url = f"{scheme}://{host}:{port}"
        if scheme == "http":
            os.environ["HTTPS_PROXY"] = proxy_url
            os.environ["HTTP_PROXY"] = proxy_url

    # 2. Telegram MTProto StringSession
    print("\n【第 2/5 步】登录一次 Telegram 生成永久 StringSession（云端重启永不掉登录）")
    print("  提示：在 https://my.telegram.org 免费获取 api_id 和 api_hash")
    api_id_str = _ask("请输入 TG_API_ID", str(cfg.telegram.api_id or ""))
    api_hash = _ask("请输入 TG_API_HASH", cfg.telegram.api_hash or "")

    string_session = ""
    owner_user_id = str(cfg.bot.owner_user_id or "")

    if api_id_str and api_hash:
        api_id = int(api_id_str)
        client = TelegramClient(StringSession(), api_id, api_hash, proxy=proxy_dict, timeout=20)
        await client.connect()
        try:
            phone = _ask("请输入您的 Telegram 手机号（带国际区号，如 +8613800138000）")
            await client.send_code_request(phone)
            code = _ask("请输入 Telegram 客户端收到的 5 位验证码")
            try:
                await client.sign_in(phone=phone, code=code)
            except errors.SessionPasswordNeededError:
                pwd = _ask("该账号开启了两步验证 (2FA)，请输入云密码")
                await client.sign_in(password=pwd)

            me = await client.get_me()
            string_session = client.session.save()
            owner_user_id = str(me.id)
            print(f"  ✅ 登录成功！账号：{getattr(me, 'first_name', '')} (ID: {me.id})")
            print("  ✅ 已生成永久 TG_STRING_SESSION！")
        finally:
            await client.disconnect()
    else:
        print("  ⚠️ 跳过个人账号登录（仍可使用公开网页镜像 + 搜索引擎模糊检索）。")

    # 3. Private Telegram Bot
    print("\n【第 3/5 步】配置私人专属 Telegram 机器人（三端 TG 内直接搜 + 收藏夹直看）")
    print("  提示：在 Telegram 找 @BotFather 发送 /newbot 免费获取 Token")
    bot_token = _ask("请输入 BOT_TOKEN（留空则跳过）", cfg.bot.bot_token or "")
    bot_username = ""
    if bot_token:
        try:
            async with httpx.AsyncClient(proxy=proxy_url, timeout=15.0) as hc:
                r = await hc.get(f"https://api.telegram.org/bot{bot_token}/getMe")
                data = r.json()
                if data.get("ok"):
                    bot_username = data["result"].get("username", "")
                    print(f"  ✅ 机器人验证成功：@{bot_username}")
                else:
                    print(f"  ⚠️ 机器人 Token 校验未通过：{data.get('description')}")
        except Exception as exc:
            print(f"  ⚠️ 暂无法联网验证 Bot Token（{exc}），已照常写入清单。")

    if not owner_user_id:
        owner_user_id = _ask("请输入您的 Telegram User ID（可私聊 @userinfobot 获取）")

    # 4. Passcode & default seed channels
    print("\n【第 4/5 步】设置浏览器访问口令与默认公开种子频道")
    passcode = _ask("浏览器访问口令（手机解锁一次 365 天有效）", cfg.remote.access_passcode or generate_passcode())
    seed_channels = _ask("默认种子公开频道（逗号分隔，可留空，如 channel1,channel2）", ",".join(cfg.cloud.seed_channels))

    secrets_map: dict[str, str] = {
        "CLOUD_MODE": "true",
        "ACCESS_PASSCODE": passcode,
    }
    if api_id_str and api_hash and string_session:
        secrets_map["TG_API_ID"] = api_id_str
        secrets_map["TG_API_HASH"] = api_hash
        secrets_map["TG_STRING_SESSION"] = string_session
    if bot_token:
        secrets_map["BOT_TOKEN"] = bot_token
    if owner_user_id:
        secrets_map["OWNER_USER_ID"] = owner_user_id
    if seed_channels:
        secrets_map["SEED_CHANNELS"] = seed_channels

    bundle_dir = build_deploy_bundle()
    out_file = DATA_DIR / "cloud_secrets.txt"
    out_lines = [
        "# ============================================================",
        "# TG Video Finder 云端加密 Secrets 清单（请勿分享给他人！）",
        "# ============================================================",
        *[f"{k}={v}" for k, v in secrets_map.items()],
        "",
        f"# 完整免改名上传目录已自动打包至：{bundle_dir}",
    ]
    out_file.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    # 5. Optional ONE-CLICK automatic deployment to Hugging Face Spaces!
    print("\n【第 5/5 步】是否立即全自动一键部署到免费云端（Hugging Face Spaces）？")
    print("  提示：前往 https://huggingface.co/settings/tokens 新建一个 Write 权限 Token，")
    print("  输入后本向导将自动创建免费 16GB Docker 空间、上传代码、写入全部加密 Secrets 并开启数据库云备份！")
    auto_hf = _ask("现在自动一键部署到 Hugging Face Spaces 吗？(y/n)", "y").lower()

    if auto_hf in ("y", "yes"):
        hf_token = _ask("请粘贴您的 Hugging Face Write Token (hf_...)")
        if hf_token:
            try:
                from huggingface_hub import HfApi

                api = HfApi(token=hf_token)
                who = api.whoami()
                hf_user = who["name"]
                space_name = _ask("为您的云端空间起个英文名", "tg-video-finder")
                repo_id = f"{hf_user}/{space_name}"
                backup_repo = f"{hf_user}/{space_name}-data"

                print(f"  ⏳ [1/4] 正在创建免费私有数据备份库 {backup_repo} …")
                api.create_repo(repo_id=backup_repo, repo_type="dataset", private=True, exist_ok=True)
                secrets_map["HF_BACKUP_TOKEN"] = hf_token
                secrets_map["HF_BACKUP_REPO"] = backup_repo

                print(f"  ⏳ [2/4] 正在创建免费 Docker Space {repo_id} …")
                api.create_repo(repo_id=repo_id, repo_type="space", space_sdk="docker", exist_ok=True)

                print(f"  ⏳ [3/4] 正在写入全部加密 Secrets（共 {len(secrets_map)} 项）…")
                for k, v in secrets_map.items():
                    api.add_space_secret(repo_id=repo_id, key=k, value=v)

                print("  ⏳ [4/4] 正在自动上传全部程序文件…")
                api.upload_folder(folder_path=str(bundle_dir), repo_id=repo_id, repo_type="space")

                perm_url = f"https://{hf_user.lower()}-{space_name.lower()}.hf.space"
                print("\n" + "=" * 64)
                print("  🎉 一键部署成功！以后彻底不用再开电脑，三端终身可用！")
                print("=" * 64)
                print(f"  🌍 永久固定网址 : {perm_url}")
                print(f"  🔑 浏览器口令   : {passcode}  (解锁一次 365 天免重输)")
                if bot_username:
                    print(f"  🤖 专属机器人   : @{bot_username}  (在 TG 内直接搜或点左下角「🎬 搜视频」免密直进)")
                print("  ⏳ 云端首次构建约需 2 分钟，构建完成后扫码或打开机器人即可永久使用：")
                try:
                    segno.make(perm_url, error="l").terminal(compact=True)
                except Exception:
                    pass
                print("=" * 64 + "\n")
                return
            except Exception as exc:
                print(f"\n  ❌ 自动上传遇到错误：{exc}")
                print("  已为您保留离线打包目录与 Secrets 清单，您仍可手动拖拽上传！\n")

    print("\n" + "=" * 64)
    print(f"  ✅ 云端 Secrets 清单：{out_file}")
    print(f"  ✅ 免改名上传文件夹：{bundle_dir}")
    print("  将上述文件夹上传到 Hugging Face Spaces / Render / Koyeb 并填入 Secrets 即可永久运行！")
    print("=" * 64 + "\n")

    if os.name == "nt":
        try:
            subprocess.Popen(["notepad.exe", str(out_file)])
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(_run_wizard())
