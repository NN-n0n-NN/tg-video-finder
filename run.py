from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser

import httpx
import segno
import uvicorn

from app.api import detect_lan_ip
from app.config import ConfigManager


def _print_qr(url: str) -> None:
    try:
        qr = segno.make(url, error="l")
        qr.terminal(compact=True)
    except Exception:
        pass


def main() -> None:
    setup_mode = "--setup" in sys.argv
    cfg = ConfigManager().config
    lan_ip = detect_lan_ip()
    lan_url = f"http://{lan_ip}:{cfg.port}"
    local_url = f"http://127.0.0.1:{cfg.port}"
    open_url = f"{local_url}/setup" if setup_mode else local_url

    if setup_mode:
        # Don't waste time spinning up local cloudflared tunnel during the cloud setup wizard
        os.environ["TGVF_SKIP_LOCAL_TUNNEL"] = "1"
        print("\n" + "=" * 62)
        print("  TG Video Finder — 可视化保姆级一键上云向导")
        print("=" * 62)
        print(f"  正在自动打开浏览器向导页：{open_url}")
        print("  如果浏览器没有自动弹出，请复制上面的网址粘贴到浏览器打开。")
        print("  全程可视化操作，无需在此黑框里输入任何内容！")
        print("=" * 62 + "\n")
    else:
        print("\n" + "=" * 60)
        print("  TG Video Finder — Telegram 公开视频一键模糊搜索")
        print("=" * 60)
        print(f"  本机访问 : {local_url}")
        print(f"  一键上云 : {local_url}/setup")
        print(f"  局域网   : {lan_url}")
        print(f"  远程口令 : {cfg.remote.access_passcode}")
        if cfg.remote.auto_start_tunnel:
            print("  公网隧道 : 正在自动建立跨网络 HTTPS 加密通道，请稍候 3~8 秒…")
        print("=" * 60 + "\n")

    def _post_start_watcher() -> None:
        # Wait until server is listening before opening browser (bypass system proxy for localhost!)
        with httpx.Client(trust_env=False, timeout=2.0) as local_http:
            for _ in range(30):
                time.sleep(0.4)
                try:
                    if local_http.get(f"{local_url}/health").status_code == 200:
                        break
                except Exception:
                    continue
        try:
            webbrowser.open(open_url)
        except Exception:
            pass

        if setup_mode or not cfg.remote.auto_start_tunnel:
            return

        with httpx.Client(trust_env=False, timeout=3.0) as local_http:
            for _ in range(25):
                time.sleep(1.0)
                try:
                    resp = local_http.get(f"{local_url}/api/stats")
                    if resp.status_code != 200:
                        continue
                    st = resp.json()
                    pub = st.get("public_url")
                    magic = st.get("magic_public_url")
                    t_state = st.get("tunnel_state")
                    if pub:
                        print("\n" + "=" * 60)
                        print("  🌍 跨网络公网 HTTPS 通道已就绪！（手机/iPad 用 5G 直接扫）")
                        print("=" * 60)
                        print(f"  公网地址 : {pub}")
                        print(f"  访问口令 : {st.get('access_passcode')}")
                        print("-" * 60)
                        _print_qr(magic or pub)
                        print("=" * 60 + "\n")
                        return
                    if t_state == "error":
                        return
                except Exception:
                    continue

    threading.Thread(target=_post_start_watcher, daemon=True).start()
    uvicorn.run("app.api:app", host=cfg.host, port=cfg.port, log_level="warning" if setup_mode else "info")


if __name__ == "__main__":
    main()
