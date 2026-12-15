# Paper Diary

在项目目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python serve.py
```

打开 <http://127.0.0.1:8765/>。`serve.py` 把论文、手记、导读和日历保存到 `.data/library.sqlite3`。连接同一服务的浏览器共享这一份库，不区分用户；本机 Cursor 导读仍只在本机服务提供。直接打开 HTML 或部署 `dist/` 是静态模式，只使用当前浏览器的存储。

首次使用本机服务会合并同一地址下旧浏览器中缺少的论文和日期笔记，已有数据库记录优先。不同浏览器同时修改时，过期页面不会覆盖新版本；遇到冲突请先导出 JSON，再刷新核对。导入 JSON 只补缺，不能自动合并同一篇论文的笔记。

首次启动前也可以从备份初始化，已有数据时会拒绝覆盖：

```sh
python3 library.py --restore "/path/to/paper-diary.json"
```

`python3 library.py` 单独启动不含 Cursor、PDF 和图片代理的私有版，默认也绑定 127.0.0.1:8765；不要和 `serve.py` 同时占用该端口。数据库和私人备份不要提交到 Git，也不要放进网站目录。浏览器集成测试使用临时库：`python3 -m unittest discover -s tests`（需 Playwright 和 Chrome）。

### 本机与云端双写

服务器按同级 `ping-works` 仓库的私有 Compose 配置启动后，在本目录用 `python3 ../ping-works/infrastructure/tunnel.py --sync-diary` 保持隧道运行。确认 SSH 别名 `abracadabra` 是自己的服务器，首次连接会将本机库同步到空的云端库。云端页面 <http://127.0.0.1:18765/> 使用独立 SQLite 卷；本机页面和 Cursor 导读仍由 `serve.py` 提供。

编辑先存入当前库，后台约每 3 秒检查一次，页面空闲时自动刷新。断开隧道后本机仍能保存，重连后补同步。若同一字段出现两种修改，同步会暂停；先分别导出两边的 JSON，核对后把冲突字段手动改为相同值。删除和清空也会同步，双写不能代替独立备份。静态 HTML 和公开展示页不参与同步。

支持从 arXiv、DOI 和公开 GitHub PDF 文件链接导入。GitHub 技术报告会优先从前五页查找摘要；没有明确摘要时，使用标明来源的正文节选。扫描件不做 OCR。
