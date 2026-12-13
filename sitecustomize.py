# -*- coding: utf-8 -*-
"""保险丝：容器没给启动命令时，也能自己把服务拉起来。

原理：CPython 启动时若 PYTHONPATH 里能找到 sitecustomize，就会自动导入它。
所以只要容器的「环境」里加一条 PYTHONPATH=/app，即使镜像的默认 CMD（裸 python3）
被执行，这里也能接住，转去跑 app.py。

有正常启动命令时（argv 里带 .py），这里什么也不做，不会重复启动。

故意写得没有任何依赖，出错也不影响 Python 本身启动。
"""
import os
import sys


def _bootstrap():
    # 只在"裸 python3、没有任何参数"时才接管：
    # 裸启动时 sys.argv 就是 ['']，带 -c / -m / 脚本都会让 argv 不同。
    # 这样正常启动命令、以及别的 python 调用都不会被干扰。
    if sys.argv not in ([], [""]):
        return

    here = os.path.dirname(os.path.abspath(__file__))
    app = os.path.join(here, "app.py")
    if not os.path.exists(app):
        return

    sys.argv = [app, "--port", "8000", "--host", "0.0.0.0"]
    import runpy

    runpy.run_path(app, run_name="__main__")


try:
    _bootstrap()
except SystemExit:
    raise
except Exception as exc:  # 任何意外都不该阻断解释器
    sys.stderr.write("[sitecustomize] 跳过：%r\n" % (exc,))
