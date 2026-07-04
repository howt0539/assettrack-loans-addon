#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AssetTrack 外掛啟動器：載入原版主程式＋貸款/基金外掛，不修改主程式檔案。

朋友更新「資產追蹤.py」後不用改任何東西；若外掛掛載失敗（例如主程式大改），
會自動退回原版模式啟動，儀表板照常可用。
Port 固定 8766（本機 8765 已被其他服務使用，也避免新版把 port 改回去）。
"""
import importlib.util
import os
import runpy
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(BASE, "資產追蹤.py")
PORT = 8766

try:
    sys.path.insert(0, BASE)
    spec = importlib.util.spec_from_file_location("assettrack_main", MAIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["assettrack_main"] = mod
    spec.loader.exec_module(mod)          # 只定義，不會啟動伺服器（主程式用 __main__ 保護）
    mod.PORT = PORT

    import addon_loans_funds
    addon_loans_funds.install(mod)

    from http.server import ThreadingHTTPServer
    print(f"AssetTrack（含貸款/基金外掛）啟動： http://localhost:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), mod.Handler).serve_forever()
except KeyboardInterrupt:
    pass
except Exception as e:
    print(f"外掛載入失敗（{e}），改用原版主程式啟動。", file=sys.stderr)
    runpy.run_path(MAIN, run_name="__main__")
