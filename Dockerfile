# 作业看板 —— 纯 Python 标准库，没有第三方依赖，镜像很小、构建很快
# 说明：日期在代码里按固定 UTC+8 计算，不需要装 tzdata
#      （python:slim 默认没有时区数据，装了只会拖慢构建）
#
# 极空间上更简单的做法是不 build 这个文件，直接用 python:3.12-slim 镜像
# + 挂载共享文件夹 + 启动命令，见 docs/极空间部署.md。
# 这个 Dockerfile 留给"想固化成镜像"的场景。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app
COPY app.py ./

# 数据默认落在 app.py 同级的 data/，挂出来才不会随容器重建丢失
VOLUME ["/app/data"]
EXPOSE 8000

CMD ["python", "-u", "app.py", "--port", "8000", "--host", "0.0.0.0"]
