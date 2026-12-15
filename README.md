# Paper Diary

在项目目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python serve.py
```

打开 <http://127.0.0.1:8765/>。阅读记录保存在当前浏览器；Cursor 导读使用本机 Cursor CLI 的登录状态，无需填写模型密钥。

支持从 arXiv、DOI 和公开 GitHub PDF 文件链接导入。GitHub 技术报告会优先从前五页查找摘要；没有明确摘要时，使用标明来源的正文节选。扫描件不做 OCR。
