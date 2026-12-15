"""Static UI checks and isolated SQLite round trips. Run from the project root."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import quote

from playwright.sync_api import sync_playwright
from library import Library, LibraryHandler, ThreadingHTTPServer


ROOT = "http://127.0.0.1:8765"
GUIDE = {
    "influence": {"level": "不清楚", "paperSays": "摘要未提及上线。", "knownUse": "不清楚"},
    "novelty": {"level": "高", "note": "把更新参数化为低秩矩阵。"},
    "explainability": {"level": "中", "note": "公式可复述。"},
    "delta": "冻结原权重，只训练低秩更新。",
    "innovations": ["低秩适配"],
}


def fixture():
    papers = []
    for pid, title, authors, figure, caption, status in [
        ("2106.09685", "LoRA: Low-Rank Adaptation of Large Language Models", "Edward J. Hu, Yelong Shen", "figure1.svg", "Figure 1: Our reparametrization.", "reading"),
        ("1706.03762", "Attention Is All You Need", "Ashish Vaswani, Noam Shazeer", "Figures/ModalNet-21.png", "Figure 1: The Transformer – model architecture.", "queued"),
        ("2005.11401", "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks", "Patrick Lewis, Ethan Perez", "RAG-Architecture.svg", "Figure 1: Overview of our approach.", "queued"),
        ("local", "A reading note", "", "", "", "read"),
    ]:
        raw = f"https://ar5iv.labs.arxiv.org/html/{pid}/assets/{figure}"
        papers.append(dict(id=pid, title=title, authors=authors, year="20"+pid[:2] if figure else "",
                           url=f"https://arxiv.org/abs/{pid}" if figure else "https://example.org/paper",
                           pdfUrl=f"https://arxiv.org/pdf/{pid}" if figure else "", arxivId=pid if figure else "",
                           figureUrl="/api/fig?url="+quote(raw,safe="") if figure else "", figureCaption=caption,
                           readOn="2026-12-09" if status=="read" else "", status=status,
                           abstract="We freeze pretrained weights and adapt them with trainable low-rank matrices.",
                           summary="冻结原权重，只训练低秩矩阵。" if status=="reading" else ""))
    return {"papers": papers, "notes": {"2026-12-09": "测试记录"}, "settings": {"apiKey": "obsolete-test-value"}}


class ReadingDesk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(channel="chrome")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.ctx = self.browser.new_context(viewport={"width": 1260, "height": 780}, locale="zh-CN")
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        # These fixtures exercise the localStorage/static build. Never send a
        # synthetic reading list to a user's live database on port 8765.
        self.page.route(ROOT + "/", lambda r: r.fulfill(path=Path(__file__).resolve().parents[1] / "paper-diary.html"))
        self.page.route("**/api/library", lambda r: r.abort())
        self.page.goto(ROOT)
        self.page.evaluate("(db)=>localStorage.setItem('paper-diary-v1',JSON.stringify(db))",fixture())
        self.page.reload()

    def tearDown(self):
        self.assertEqual(self.errors,[])

    def test_sqlite_across_restart_and_fresh_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.sqlite3"
            Library(path).save({"papers": [{"id":"a","url":"https://example.org/test",
                               "title":"Saved paper","status":"queued"}], "notes":{}}, 0)
            for step in range(2):
                with ThreadingHTTPServer(("127.0.0.1",0), LibraryHandler) as server:
                    server.library = Library(path)
                    server.local_tools = False
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    page = self.browser.new_page()
                    page.on("pageerror", lambda e: self.errors.append(str(e)))
                    try:
                        page.goto(f"http://127.0.0.1:{server.server_port}/")
                        page.get_by_text("Saved paper", exact=True).click()
                        if step == 0:
                            page.locator("#summary").press_sequentially("persistent notes")
                            page.wait_for_function("!pendingWrite && !dirty")
                        else:
                            self.assertEqual(page.locator("#summary").input_value(), "persistent notes")
                            self.assertIsNone(page.evaluate("localStorage.getItem('paper-diary-v1')"))
                    finally:
                        page.close()
                        server.shutdown()
                        thread.join()

    def test_shelf_calendar_and_source(self):
        pg=self.page
        self.assertEqual(pg.locator(".card").count(),3)
        self.assertFalse(pg.evaluate("localStorage.getItem('paper-diary-v1').includes('obsolete-test-value')"))
        first=pg.locator(".card").first
        self.assertEqual(first.locator("a.cover").get_attribute("href"),"https://arxiv.org/pdf/2106.09685")
        self.assertEqual(first.locator("a.cover").get_attribute("target"),"_blank")
        pg.route("https://arxiv.org/pdf/**",lambda r:r.fulfill(body="Source"))
        with pg.expect_popup() as pop:
            first.locator("a.cover").click()
        pop.value.close()
        self.assertFalse(pg.locator("#detail").is_visible())
        first.locator(".state").click()
        self.assertIn("待读",first.locator(".state").get_attribute("aria-label"))
        first.locator(".title-btn").click()
        self.assertTrue(pg.locator("#detail").is_visible())
        self.assertEqual(pg.get_by_role("button",name="刷新缩略图").count(),0)
        pg.keyboard.press("Escape")
        pg.get_by_role("button",name="阅读日历",exact=True).click()
        pg.get_by_label("阅读日期",exact=True).fill("2026-12-09")
        self.assertEqual(pg.get_by_label("当日收获",exact=True).input_value(),"测试记录")
        self.assertEqual(pg.locator(".card a.cover").get_attribute("href"),"https://example.org/paper")
        pg.get_by_role("button",name="论文库",exact=True).click()
        pg.get_by_role("button",name="展开筛选条件").click()
        pg.get_by_role("button",name="已读",exact=True).click()
        self.assertEqual(pg.locator(".card").count(),1)

    def test_acm_thumbnail_opens_epdf_for_saved_and_referenced_papers(self):
        pg=self.page
        doi="10.1145/3326937.3341261"
        landing="https://dl.acm.org/doi/"+doi
        pdf="https://dl.acm.org/doi/epdf/"+doi
        db=fixture()
        db["papers"][0].update(url=landing, pdfUrl="", arxivId="", doi="", title="Behavior sequence transformer")
        db["papers"][1]["links"]=[{"title":"BST", "url":"https://doi.org/"+doi}]
        pg.evaluate("(db)=>localStorage.setItem('paper-diary-v1',JSON.stringify(db))",db)
        pg.reload()
        self.ctx.route(pdf,lambda r:r.fulfill(content_type="text/html",body="ACM reader fixture"))
        first=pg.locator(".card").first
        self.assertEqual(first.locator("a.cover").get_attribute("href"),pdf)
        with pg.expect_popup() as pop:
            first.locator("a.cover").click()
        pop.value.wait_for_url(pdf)
        self.assertEqual(pop.value.url,pdf)
        pop.value.close()
        first.locator(".title-btn").click()
        self.assertEqual(pg.locator("#detail a.cover").get_attribute("href"),pdf)
        pg.keyboard.press("Escape")
        pg.locator(".card .title-btn").nth(1).click()
        pg.get_by_role("button",name="参考文献",exact=True).click()
        pg.route("**/api/resolve?**",lambda r:r.fulfill(json={"title":"BST","doi":doi,"pdfUrl":pdf}))
        with pg.expect_popup() as pop:
            pg.get_by_role("button",name="BST ↗").click()
        pop.value.wait_for_url(pdf)
        self.assertEqual(pop.value.url,pdf)
        pop.value.close()
        for value in (landing+"?ref=test#section",pdf,"https://doi.org/"+doi):
            self.assertEqual(pg.evaluate("url=>readingUrl({pdfUrl:url})",value),pdf)
        other="https://arxiv.org/pdf/1905.06874"
        self.assertEqual(pg.evaluate("p=>readingUrl(p)",{"doi":doi,"pdfUrl":other}),other)

    def test_saved_citation_is_repaired_and_pending_guide_uses_abstract(self):
        pg=self.page;pending=[];sent=[]
        doi="10.1145/3326937.3341261";pdf="https://dl.acm.org/doi/epdf/"+doi
        pg.route("**/api/resolve?**",lambda r:pending.append(r))
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json={"state":"ready"}))
        def generate(route):
            sent.append(route.request.post_data_json["abstract"]);route.fulfill(json={"guide":GUIDE})
        pg.route("**/api/guide",generate)
        db=fixture()
        db["papers"][0].update(url="https://doi.org/"+doi,pdfUrl=pdf,doi=doi,arxivId="",title="我的 BST 笔记",
                               abstract="",figureUrl="",figureCaption="",figures=[],source="来自《HSTU》")
        pg.evaluate("(db)=>localStorage.setItem('paper-diary-v1',JSON.stringify(db))",db)
        with pg.expect_request("**/api/resolve?**"): pg.reload()
        pg.locator(".card .ai").first.click()
        pg.get_by_text("正在查找这篇论文的公开摘要和模型图…").wait_for()
        self.assertEqual(len(pending),1)
        self.assertFalse(sent)
        figure=db["papers"][1]["figureUrl"]
        pending[0].fulfill(json={"ok":True,"title":"Publisher title","abstract":"Retrieved abstract.","doi":doi,
                                 "arxivId":"1905.06874","figures":[{"url":figure,"caption":"Model architecture"}]})
        pg.locator(".guide").wait_for()
        self.assertEqual(sent,["Retrieved abstract."])
        self.assertEqual(pg.locator("#detail .cover img").get_attribute("src"),figure)
        self.assertEqual(pg.locator("#detail .cover").get_attribute("href"),pdf)
        pg.reload()
        p=pg.evaluate("JSON.parse(localStorage.getItem('paper-diary-v1')).papers[0]")
        self.assertEqual((p["title"],p["summary"],p["arxivId"]),("我的 BST 笔记",db["papers"][0]["summary"],"1905.06874"))
        self.assertEqual(len(pending),1)

    def test_legacy_github_pdf_repairs_once_then_opens_guide(self):
        pg=self.page; sent=[]; resolves=[]
        url="https://github.com/acme/docs/blob/main/papers/Report.pdf"
        raw="https://raw.githubusercontent.com/acme/docs/main/papers/Report.pdf"
        def metadata(route):
            resolves.append(True)
            route.fulfill(json={"title":"Technical report","pdfUrl":raw,"abstract":"Original report text.",
                                "pdfTextKind":"excerpt","venue":"GitHub · 技术报告"})
        pg.route("**/api/resolve?**",metadata)
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json={"state":"ready"}))
        def generate(route):
            sent.append(route.request.post_data_json["abstract"]);route.fulfill(json={"guide":GUIDE})
        pg.route("**/api/guide",generate)
        db={"papers":[{"id":"test","url":url,"title":url,"status":"queued","summary":"保留笔记",
                       "metaRetryAfter":9999999999999}]}
        pg.evaluate("(db)=>localStorage.setItem('paper-diary-v1',JSON.stringify(db))",db);pg.reload()
        pg.locator(".card .ai").click();pg.locator(".guide").wait_for()
        self.assertIn("PDF 正文节选",sent[0])
        self.assertIn("Original report text.",sent[0])
        self.assertEqual(pg.locator("#detail .cover").get_attribute("href"),raw)
        pg.reload()
        pg.locator("#add-open").click();pg.locator("#add-url").fill(raw);pg.locator("#add-url").press("Enter")
        self.assertEqual(pg.locator("#detail #paper-name").inner_text(),"Technical report")
        self.assertEqual(pg.locator(".card").count(),1)
        self.assertEqual(pg.locator("#summary").input_value(),"保留笔记")
        self.assertEqual(len(resolves),1)

    def test_queue_and_follow_reference_without_duplicates(self):
        pg=self.page
        url="https://example.org/new-paper"
        citation="https://example.org/cited-paper"
        def metadata(route):
            cited="cited-paper" in route.request.url
            route.fulfill(json={"url":citation if cited else url,"title":"Referenced work" if cited else "Imported work",
                                "abstract":"Published abstract.", "links":[] if cited else [{"title":"Referenced work","url":citation}]})
        pg.route("**/api/resolve?**",metadata)
        self.ctx.route(citation,lambda r:r.fulfill(body="Source"))
        pg.locator("#add-open").click()
        pg.locator("#add-url").fill(url)
        pg.locator("#add-url").press("Enter")
        pg.get_by_role("button",name="Imported work",exact=True).click()
        pg.get_by_role("button",name="参考文献",exact=True).click()
        with pg.expect_popup() as popup:
            pg.get_by_role("button",name="Referenced work ↗").click()
        popup.value.close()
        pg.get_by_role("button",name="Referenced work",exact=True).wait_for()
        self.assertEqual(pg.locator(".card").count(),5)
        pg.locator("#add-open").click()
        pg.locator("#add-url").fill(citation)
        pg.locator("#add-url").press("Enter")
        self.assertEqual(pg.locator("#detail #paper-name").inner_text(),"Referenced work")
        self.assertEqual(pg.locator(".card").count(),5)

    def test_cursor_success_and_desktop_fallback(self):
        pg=self.page
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json={"state":"ready"}))
        def result(route):
            self.assertEqual(set(route.request.post_data_json),{"title","authors","year","abstract","venue"})
            route.fulfill(json={"guide":GUIDE})
        pg.route("**/api/guide", result)
        pg.locator(".card .ai").first.click()
        pg.locator(".guide").wait_for()
        self.assertIn("低秩适配",pg.locator(".guide").inner_text())
        pg.unroute("**/api/guide")
        pg.route("**/api/guide",lambda r:r.fulfill(status=503,json={"error":"命令行未登录","fallback":True}))
        pg.get_by_role("button",name="重新解读",exact=True).click()
        pg.get_by_text("使用 Cursor 桌面端",exact=True).click()
        link=pg.get_by_role("link",name="在 Cursor 中继续")
        link.wait_for()
        self.assertTrue(link.get_attribute("href").startswith("cursor://anysphere.cursor-deeplink/prompt?text="))
        self.assertLessEqual(len(link.get_attribute("href")),10000)
        pg.get_by_label("Cursor 导读 JSON").fill("{}")
        pg.get_by_role("button",name="保存导读").click()
        self.assertIn("未更改",pg.locator("#detail .miss").inner_text())
        pg.get_by_label("Cursor 导读 JSON").fill(json.dumps(GUIDE,ensure_ascii=False))
        pg.get_by_role("button",name="保存导读").click()
        self.assertFalse(link.is_visible())
        self.assertIn("低秩适配",pg.evaluate("JSON.parse(localStorage.getItem('paper-diary-v1')).papers[0].guide.innovations"))

    def test_stream_finishes_in_open_drawer_after_storage_sync(self):
        pg=self.page;pending=[]
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json={"state":"ready"}))
        pg.route("**/api/guide",lambda r:pending.append(r))
        pg.locator(".card .title-btn").first.click()
        with pg.expect_request("**/api/guide"):
            pg.get_by_role("button",name="Cursor 导读",exact=True).click()
        pg.locator("#guide-progress").wait_for()
        # A second tab updating local storage replaces all paper objects in this tab.
        pg.evaluate("window.dispatchEvent(new StorageEvent('storage',{key:'paper-diary-v1'}))")
        self.assertEqual(pending[0].request.headers["accept"],"application/x-ndjson")
        def finish(record):
            events=[{"phase":"reading"},record]
            pending.pop().fulfill(content_type="application/x-ndjson",body="".join(json.dumps(e)+"\n" for e in events))
        finish({"guide":GUIDE})
        pg.locator(".guide").wait_for()
        self.assertFalse(pg.locator("#guide-progress").is_visible())
        pg.get_by_role("button",name="重新解读",exact=True).click()
        pg.locator("#guide-progress").wait_for()
        pg.evaluate("window.dispatchEvent(new StorageEvent('storage',{key:'paper-diary-v1'}))")
        self.assertEqual(pending[0].request.headers["x-refresh-guide"],"1")
        finish({"status":504,"error":"本次解读超时，请重试。"})
        pg.get_by_text("本次解读超时，请重试。",exact=True).wait_for()
        self.assertFalse(pg.locator("#guide-progress").is_visible())
        self.assertIn("低秩适配",pg.locator(".guide").inner_text())

    def test_connect_and_resume_paper_after_reload(self):
        pg=self.page
        state={"value":"disconnected"}; calls=[]; starts=[]
        url="https://cursor.com/loginDeepControl?test=playwright"
        def snapshot():
            return {"state":state["value"],**({"url":url} if state["value"]=="authorizing" else {})}
        def start(route):
            starts.append(route.request.post_data_json)
            state["value"]="authorizing"
            route.fulfill(json=snapshot())
        def generate(route):
            calls.append(route.request.post_data_json["title"])
            route.fulfill(json={"guide":GUIDE})
        self.ctx.route(url,lambda r:r.fulfill(content_type="text/html",body="<title>Mock consent</title>"))
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json=snapshot()))
        pg.route("**/api/cursor/connect",start)
        pg.route("**/api/guide",generate)
        pg.locator(".card .ai").first.click()
        connect=pg.get_by_role("button",name="连接 Cursor 并解读")
        connect.wait_for()
        self.assertEqual(starts,[])
        self.assertFalse(pg.get_by_label("Cursor 导读 JSON").is_visible())
        with pg.expect_popup() as popup: connect.click()
        popup.value.wait_for_url(url)
        pg.reload()
        pg.get_by_text("请在 Cursor 官方页面完成授权。",exact=False).wait_for()
        self.assertFalse(calls)
        self.assertEqual(starts,[{}])
        state["value"]="ready"
        pg.locator(".guide").wait_for()
        popup.value.close()
        self.assertEqual(calls,["LoRA: Low-Rank Adaptation of Large Language Models"])
        self.assertIsNone(pg.evaluate("sessionStorage.getItem('paper-diary-cursor-wait')"))
        pg.reload()
        self.assertIn("低秩适配",pg.evaluate("JSON.parse(localStorage.getItem('paper-diary-v1')).papers[0].guide.innovations"))

    def test_blocked_popup_and_cancel(self):
        pg=self.page; sent=[]
        pg.evaluate("window.open=()=>null")
        pg.route("**/api/cursor/status",lambda r:r.fulfill(json={"state":"disconnected"}))
        pg.route("**/api/cursor/connect",lambda r:r.fulfill(json={"state":"authorizing","url":"https://cursor.com/loginDeepControl?test=blocked"}))
        pg.route("**/api/guide",lambda r:(sent.append(True),r.fulfill(json={"guide":GUIDE})))
        pg.locator(".card .ai").first.click()
        pg.get_by_role("button",name="连接 Cursor 并解读").click()
        self.assertIn("cursor.com/loginDeepControl",pg.get_by_role("link",name="打开授权页").get_attribute("href"))
        pg.get_by_role("button",name="取消等待").click()
        pg.get_by_role("button",name="连接 Cursor 并解读").wait_for()
        self.assertIsNone(pg.evaluate("sessionStorage.getItem('paper-diary-cursor-wait')"))
        self.assertEqual(sent,[])

    def test_responsive_layout(self):
        for width in [390,768,1260]:
            self.page.set_viewport_size({"width":width,"height":780})
            self.assertTrue(self.page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        target=os.getenv("PAPER_DIARY_PREVIEW")
        if target:
            self.page.wait_for_function("Array.from(document.querySelectorAll('.card .cover img')).length===3 && Array.from(document.querySelectorAll('.card .cover img')).every(i=>i.naturalWidth>0)")
            self.page.screenshot(path=str(Path(target)))

if __name__=="__main__":
    unittest.main()
