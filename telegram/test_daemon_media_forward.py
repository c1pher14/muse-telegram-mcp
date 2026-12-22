"""Photo forwarding: Telegram-origin only, per-chat dedup, poll, sandbox."""
import importlib.util, os, tempfile, unittest
os.environ.setdefault("OWNER_ID","1"); os.environ.setdefault("TELEGRAM_BOT_TOKEN","dummy")
os.environ.setdefault("BOT_USERNAME","testbot"); os.environ.setdefault("MUSE_SHIM_URL","http://127.0.0.1:9")
_spec=importlib.util.spec_from_file_location("daemon",os.path.join(os.path.dirname(__file__),"telegram-daemon.py"))
daemon=importlib.util.module_from_spec(_spec); _spec.loader.exec_module(daemon)

class TestMediaForward(unittest.TestCase):
    def setUp(self):
        self.photos=[]; self.docs=[]; self.urls=set(); self.polls=0
        self.orig={k:getattr(daemon,k) for k in ("_media_urls","muse_get","send_photo","send_document","save_state")}
        daemon.save_state=lambda s: None
        daemon.send_photo=lambda cid,p,notify=True: self.photos.append((cid,p))
        daemon.send_document=lambda cid,p,filename=None,notify=True: self.docs.append((cid,p))
        daemon._media_urls=lambda target=None: set(self.urls)
        def muse_get(path,timeout=60):
            fd,path2=tempfile.mkstemp(suffix=".png"); os.write(fd,b"\x89PNG"); os.close(fd)
            urls=self.urls or {"https://muse.ai/api/attachments/late.png"}
            return {"downloads":{"saved":[{"url":u,"file":path2,"mime":"image/png","bytes":4} for u in urls]}}
        daemon.muse_get=muse_get
    def tearDown(self):
        for k,v in self.orig.items(): setattr(daemon,k,v)
    def test_image_attachment_sends_photo(self):
        self.urls={"https://muse.ai/api/attachments/abc.png?sig=1"}
        state={"sent_media_by_chat":{"42|threadA":[]}}
        daemon.maybe_send_new_media(42,state,chat_target="threadA",reply_text="here ![x](sandbox://abc.png)")
        self.assertEqual(len(self.photos),1)
        # signed rotation dedup per chat
        self.urls={"https://muse.ai/api/attachments/abc.png?sig=2"}
        daemon.maybe_send_new_media(42,state,chat_target="threadA")
        self.assertEqual(len(self.photos),1)
        # other chat gets it
        state["sent_media_by_chat"]["43|threadA"]=[]
        daemon.maybe_send_new_media(43,state,chat_target="threadA")
        self.assertEqual(len(self.photos),2)
    def test_app_origin_never_forwards(self):
        self.urls={"https://muse.ai/api/attachments/abc.png"}
        daemon.maybe_send_new_media(42,{"sent_media_by_chat":{}},chat_target="t",origin="app")
        self.assertEqual(self.photos,[])
    def test_poll_catches_late_mount(self):
        calls=[0]
        def urls(target=None):
            calls[0]+=1
            return set() if calls[0]<3 else {"https://muse.ai/api/attachments/late.png"}
        daemon._media_urls=urls
        orig_sleep=daemon.time.sleep; daemon.time.sleep=lambda s: None
        try:
            daemon.maybe_send_new_media(42,{"sent_media_by_chat":{"42|t":[]}},chat_target="t")
        finally:
            daemon.time.sleep=orig_sleep
        self.assertEqual(len(self.photos),1)
if __name__=="__main__": unittest.main()
