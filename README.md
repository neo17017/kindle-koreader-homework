# Kindle 作业看板

让已越狱的 Kindle（KOReader）变成孩子的每日作业清单：

- **孩子在 Kindle 上直接点勾**，开盖即见当天作业，休眠时停在作业页
- **家长在手机浏览器远程录入**，不用装任何 App
- 手机和 Kindle **双向同步**，两边看到的状态一致
- 支持科目抬头、重点标记、页脚备注、每天固定项、跨天完成次数统计
- 服务端是**单文件 Python（仅标准库）**，跑在任意常开的电脑或 NAS 上，数据自己掌握

---

## 小白快速开始（只想赶紧用起来，看这段就够）

不用懂代码，跟着做 3 步。目标是：找一台**常开的电脑或 NAS** 当"服务器"，把作业写进去，Kindle 就能看到。

### 第 1 步：下载这个项目

在这个页面点右上角绿色 **Code** → **Download ZIP** → 解压，得到一个文件夹（里面有 `app.py` 等文件）。

### 第 2 步：把服务跑起来（二选一）

**① 你有 NAS / 会装 Docker（推荐，最省心）**

- 在 NAS 的 Docker 应用里新建"Compose / 容器编排"项目
- 把下面这段贴进去（端口 `8000` 一般不用改）：

```yaml
services:
  homework:
    image: python:3.12-slim
    container_name: homework
    command: ["python3", "-u", "/app/app.py", "--port", "8000", "--host", "0.0.0.0"]
    ports: ["8000:8000"]
    volumes: ["./homework:/app"]
    environment: ["PYTHONUNBUFFERED=1", "PYTHONPATH=/app"]
    restart: unless-stopped
```

- 把解压出来的 `app.py`、`sitecustomize.py` 放进项目目录里的 `homework` 子文件夹
- 点"启动 / 部署"，等它跑起来（状态显示 running）

**② 你只有一台 Windows / Mac 电脑**

- 先装 Python 3（https://www.python.org/downloads/ ，安装时勾选"Add Python to PATH"）
- 打开终端，进入解压目录，运行：

```sh
python3 app.py --port 8000 --data ./data
```

> 这个窗口别关，关了服务就停。电脑要一直开着，Kindle 才能随时看到作业。

### 第 3 步：手机录作业，Kindle 看作业

- **这台服务器是什么网址？** 就是它在本局域网的 IP。Windows 上命令行输入 `ipconfig` 找"IPv4 地址"（形如 `192.168.1.10`）；NAS 一般在管理页能看到。下称 `服务器IP`。
- **手机录入**：浏览器打开 `http://服务器IP:8000/edit/今天`，比如 `http://192.168.1.10:8000/edit/2026-12-13`，在"待办作业"框里一行写一条，保存。
- **先验证服务 okay**：浏览器打开 `http://服务器IP:8000/hw/`，能看到 `D|...` 开头的文字就成功了。
- **Kindle 上**：
  1. 确认 Kindle 已越狱并装了 KOReader（这一步网上搜"Kindle 越狱 + KOReader 安装"，按机型教程做）
  2. 把解压包里的 `koreader/homework.koplugin/` 整个文件夹拷到 Kindle 的 `koreader/plugins/` 下
  3. 把 `koreader/homework.conf.example` 拷到 Kindle 根目录，改名 `homework.conf`，用文本编辑器打开，把里面的地址改成：
     ```
     server = http://服务器IP:8000
     ```
  4. 重启 KOReader → 顶部菜单 → 工具 → 作业清单，就能看到作业了，点一下即勾选

搞不定某一步？往下看对应章节的详细说明，或翻到"常见问题"。

> 三个最容易踩的坑：① 手机、Kindle、服务器要在**同一个 WiFi 局域网**；② `homework.conf` 里的 IP 要填**服务器的 IP**，不是 Kindle 自己的；③ 服务器窗口/容器要一直开着。

---

## 它能做什么

Kindle 页面底部三个按钮：

| 按钮 | 作用 |
|---|---|
| 刷新 | 重新拉取当天作业 |
| 管理 | 面板里有：看日期（月历）、编辑这份清单、字号设置 |
| 看书 | 关闭作业页，回到书里 |

- 点任意一条 = 勾选/取消勾选
- 「管理 → 编辑这份清单」进入整理模式：点条目可标重点、上移、下移、删除（纯点击，Kindle 打不了中文，新增条目在手机上录）
- 月历页可翻月、看每天完成情况、点日期跳转

手机端：

- `/m/<日期>` 看板，大按钮，可点勾
- `/edit/<日期>` 录入/编辑，三个框：**待办作业 / 注意事项 / 每天固定项**
- 固定项改完保存立刻补进当天，不用等第二天

---

## 一、部署服务端

服务端只有一个 `app.py`，Python 3.8+ 即可，无需任何第三方依赖。

### 方式 A：Docker Compose（推荐）

1. 把本仓库的 `app.py`、`docker-compose.yml`、`sitecustomize.py` 放到同一目录，比如 `homework/`
2. 编辑 `docker-compose.yml`，端口和卷按需要改（默认 8000）
3. 在该目录运行：

```sh
docker compose up -d
```

4. 浏览器打开 `http://<你的机器IP>:8000/hw/`，看到 `D|...` 开头的纯文本即成功

> **极空间 NAS 注意**：新建 Compose 项目时，「存储位置」要选到 `homework` 的**上一级**，`volumes` 写相对路径 `./homework:/app`。直接写绝对路径 `/nvme12/...` 会报 `invalid volume path`——那是文件接口的虚拟路径，不是 Docker 认识的宿主机路径。

### 方式 B：直接跑 Python

```sh
python3 app.py --port 8000 --data ./data
```

然后同样访问 `http://<你的机器IP>:8000/hw/` 验证。

数据是 `data/YYYY-MM-DD.json`，按日期存，删掉容器也不会丢（只要卷挂对）。

---

## 二、安装 Kindle 插件

1. 确认 Kindle 已越狱，并装了 KOReader（建议 2026.07 或更新版本）
2. 把 `koreader/homework.koplugin/` 整个目录拷到 Kindle 的 `koreader/plugins/` 下
3. 把 `koreader/homework.conf.example` 拷到 Kindle 根目录，重命名为 `homework.conf`
4. 编辑 `homework.conf`，把 `server` 改成你的服务端地址：

```
server = http://192.168.1.10:8000
```

5. 重启 KOReader，顶部菜单 → 工具 → 作业清单，就能看到作业页

> 屏幕分辨率、缩放由 KOReader 自动处理，PW2/PW3 都可用。日志写在 Kindle 根目录的 `homework-plugin.log`，出问题插上 USB 就能看。

---

## 三、日常使用

### 录入格式（编辑页「待办作业」框，一行一条）

```
!语文：抄写第 9 课生字，每字 3 遍     ← 行首 ! = 重点（竖条加粗）
数学：练习册 P32-P33
10.30语                              ← 独占一行 = 科目抬头，不计入条数
英语：背 Unit 4 单词
```

### 注意事项框

一行一条，显示在页面底部，例如「明天带跳绳」。

### 每天固定项框

像「课外阅读30分钟」这种每天都要做的，写一次每天自动出现。改完保存立刻补进当天。固定项在 Kindle 上单独成「固定事项」一栏，即使和待办重复也会显示。

### 其他约定

- 空行忽略；从备忘录粘贴带来的 `1. ` 之类编号会自动去掉
- 改完再保存**不会清空孩子已勾的进度**：按文字内容匹配，勾过的照旧是勾上的
- 某天没录入时，会顺延最近一次有内容的日子，勾选后落地成当天自己的记录

---

## 四、给二次开发者的协议

插件走纯文本接口，不做 JSON 解析，出错面小。

- `GET /hw/<日期>` → 插件读取的状态
  - `D|日期|已完成|总数`
  - `I|序号|正文|done|hot|科目|来源日期|本周次数|本月次数`
  - `C|来源日期`（顺延）
  - `N|备注`
  - `U|更新时间`
- `GET /tg/<日期>/<序号>` → 切换一条的勾选
- `GET /cal/<YYYY-MM>` → 月历数据
- `GET /ed/<日期>/<op>/<序号>` → 单条编辑（op: del/hot/up/down）

网页端还有 `/k`、`/m`、`/edit`、`/routine`、`/api`、`/diag`、`/ver`、`/reload`。

---

## 五、常见问题

- ** Kindle 显示「网络不通」**：确认 Kindle 连上 WiFi，且和服务器在同一局域网
- **显示「容器没在跑」**：到 NAS 的 Docker 管理页启动 `homework` 容器
- **手机上打不开**：检查端口映射（本地 8000 → 容器 8000）和防火墙
- **中文变方框**：KOReader 需要 Noto Sans CJK 字体，插件默认用它
- **想换字体**：编辑 `homework.conf` 的 `font_face`

---

## 许可

MIT
