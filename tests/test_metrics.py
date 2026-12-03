# -*- coding: utf-8 -*-
"""日ごとの件数。ネットワーク不要。

確かめたいのは4つ。
・個人も物件も残らないこと（残るのは日付・名前・件数だけ）
・数える処理が落ちても、利用者の画面を巻き添えにしないこと
・クローラを人の閲覧に混ぜないこと
・見る画面が、鍵を知らない人に開かないこと
"""
import datetime
import importlib
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture
def env(monkeypatch):
    path = os.path.join(tempfile.mkdtemp(prefix="hi_met_"), "t.db")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + path.replace(os.sep, "/"))
    monkeypatch.setenv("SECRET_KEY", "met")
    monkeypatch.setenv("RESEND_API_KEY", "")
    monkeypatch.setenv("METRICS_KEY", "ひみつ")
    from src import db, accounts, saved, metrics
    import app as webapp
    for m in (db, accounts, saved, metrics, webapp):
        importlib.reload(m)
    webapp.db, webapp.accounts, webapp.saved = db, accounts, saved
    webapp.metrics = metrics
    db.init_schema()
    return type("E", (), dict(app=webapp, db=db, accounts=accounts,
                              metrics=metrics))


# ---- 何が残るか -----------------------------------------------------------

def test_only_a_date_a_name_and_a_count_are_stored(env):
    """個人も物件も残さない。列がそれ以上に増えていないこと。"""
    env.metrics.bump("diag_kodate")
    rows = env.db.run("SELECT * FROM daily_counts", (), "all")
    assert len(rows) == 1
    assert set(rows[0]) == {"day", "name", "n"}
    assert rows[0]["n"] == 1


def test_the_same_event_adds_up_within_a_day(env):
    for _ in range(3):
        env.metrics.bump("diag_kodate")
    assert env.metrics.totals(30)["diag_kodate"] == 3
    assert len(env.db.run("SELECT * FROM daily_counts", (), "all")) == 1, \
        "1日1行にまとまること（人ごとの行を作らない）"


def test_an_unknown_name_is_not_written(env):
    """打ち間違いで表が汚れないように、知らない名前は書かない。"""
    env.metrics.bump("diag_kodateee")
    env.metrics.bump("")
    assert env.db.run("SELECT * FROM daily_counts", (), "all") == []


def test_the_day_is_japan_time(env, monkeypatch):
    """本番はUTC。素直に日付を取ると、朝9時までが前日に付く。"""
    class FixedDT(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            # 日本時間の 2026-09-09 02:00 ＝ UTCでは 09-08 17:00
            utc = datetime.datetime(2026, 9, 8, 17, 0,
                                    tzinfo=datetime.timezone.utc)
            return utc.astimezone(tz) if tz else utc.replace(tzinfo=None)

    monkeypatch.setattr(env.metrics.datetime, "datetime", FixedDT)
    assert env.metrics.today() == datetime.date(2026, 9, 9)


def test_counting_never_breaks_the_page(env, monkeypatch):
    """数えるのは付随的な処理。DBが詰まっても診断を落とさない。"""
    def boom(*a, **k):
        raise RuntimeError("DBが詰まっている")

    monkeypatch.setattr(env.metrics.db, "run", boom)
    env.metrics.bump("diag_kodate")      # 例外が外へ出ないこと
    c = env.app.app.test_client()
    assert c.get("/buy").status_code == 200


# ---- 実際の経路 -----------------------------------------------------------

def _human(c, path):
    return c.get(path, headers={"User-Agent":
                                "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)"})


def test_a_visit_is_counted_but_a_crawler_is_not(env):
    c = env.app.app.test_client()
    _human(c, "/buy")
    _human(c, "/buy")
    c.get("/buy", headers={"User-Agent": "Googlebot/2.1"})
    c.get("/buy", headers={"User-Agent": "python-requests/2.31"})
    c.get("/buy")                        # 名乗らないものも人として数えない
    assert env.metrics.totals(30)["view_buy"] == 2


def test_signing_up_is_counted_once_not_on_every_login(env):
    c = env.app.app.test_client()
    for _ in range(3):
        tok = env.accounts.issue_login_token("m@example.com")
        c.get("/login/" + tok)
    t = env.metrics.totals(30)
    assert t["signup"] == 1, "2回目以降はログインであって登録ではない"


# ---- 見る画面 -------------------------------------------------------------

# ---- どこから来たか -------------------------------------------------------
#
# UA判定では、Chromeを名乗るスキャナを弾けない。公開ドメインは常時
# スキャンされるので、「トップを見た」の大半がそれということが起こる。
# リンク元とブラウザ判定は、それを見分けるために足した。

def test_the_referrer_is_reduced_to_one_of_five_buckets(env):
    """URLもホスト名も残さない。5つの枠のどれかに丸める。"""
    b = env.metrics.ref_bucket
    assert b("https://t.co/abc123", "homeindex.jp") == "ref_x"
    assert b("https://x.com/someone/status/1", "homeindex.jp") == "ref_x"
    assert b("https://www.threads.net/@someone", "homeindex.jp") == "ref_threads"
    assert b("https://www.google.com/", "homeindex.jp") == "ref_search"
    assert b("https://note.com/someone", "homeindex.jp") == "ref_other"
    assert b("", "homeindex.jp") == "ref_none"


def test_moving_inside_the_site_is_not_an_arrival(env):
    """トップ→診断まで数えると、どこから来た人かが分からなくなる。"""
    b = env.metrics.ref_bucket
    assert b("https://homeindex.jp/", "homeindex.jp") is None
    assert b("https://homeindex.jp/guide", "homeindex.jp:443") is None


def test_a_broken_referrer_does_not_raise(env):
    """リンク元は外から来る文字列。壊れていても落とさない。"""
    b = env.metrics.ref_bucket
    for bad in ("://", "not a url", "http://", "javascript:alert(1)"):
        assert b(bad, "homeindex.jp") in ("ref_other", "ref_none")


def test_the_arrival_is_counted_with_the_page(env):
    c = env.app.app.test_client()
    _human(c, "/buy")   # リンク元なしで来訪
    c.get("/", headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)",
                        "Referer": "https://t.co/abc"})
    t = env.metrics.totals(30)
    assert t["ref_none"] == 1
    assert t["ref_x"] == 1


def test_a_crawler_arrival_is_not_counted(env):
    c = env.app.app.test_client()
    c.get("/", headers={"User-Agent": "Googlebot/2.1",
                        "Referer": "https://t.co/abc"})
    assert env.metrics.totals(30)["ref_x"] == 0


# ---- 実際にブラウザで開かれたか -------------------------------------------

def test_the_pixel_counts_a_real_browser(env):
    c = env.app.app.test_client()
    r = c.get("/_h.gif", headers={"User-Agent":
                                  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)"})
    assert r.status_code == 200
    assert r.mimetype == "image/gif"
    assert r.headers["Cache-Control"].startswith("no-store")
    assert env.metrics.totals(30)["browser"] == 1


def test_fetching_the_html_alone_does_not_count_as_a_browser(env):
    """スキャナはHTMLを取るだけ。画像までは取りに来ない。"""
    c = env.app.app.test_client()
    c.get("/", headers={"User-Agent":
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"})
    t = env.metrics.totals(30)
    assert t["view_lp"] == 1, "UAでは弾けないので、閲覧としては数える"
    assert t["browser"] == 0, "実際に開かれた数には入らない"


def test_the_landing_page_asks_for_the_pixel(env):
    c = env.app.app.test_client()
    h = c.get("/").get_data(as_text=True)
    assert "/_h.gif" in h


def test_the_pixel_sets_no_cookie(env):
    """識別子は置かない。数えるのは件数だけ。"""
    c = env.app.app.test_client()
    r = c.get("/_h.gif", headers={"User-Agent":
                                  "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)"})
    assert "Set-Cookie" not in r.headers


def test_the_daily_row_counts_articles_opened_in_a_browser(env):
    """日ごとの行の「記事」は、ブラウザで開かれた数（h_view_guide）。

    サーバーが返した数（view_guide）には、名乗らない巡回が混ざる。
    """
    for _ in range(7):
        env.metrics.bump("view_guide")
    for _ in range(2):
        env.metrics.bump("h_view_guide")
    c = env.app.app.test_client()
    h = c.get("/metrics?key=ひみつ").get_data(as_text=True)
    assert "・記事 2</span>" in h
    assert "・記事 7</span>" not in h

def test_the_page_is_closed_without_the_key(env):
    c = env.app.app.test_client()
    assert c.get("/metrics").status_code == 404
    assert c.get("/metrics?key=ちがう").status_code == 404
    assert c.get("/metrics?key=ひみつ").status_code == 200


def test_the_page_is_absent_when_no_key_is_configured(monkeypatch):
    """鍵を決めていない環境では、画面ごと存在しない。"""
    path = os.path.join(tempfile.mkdtemp(prefix="hi_met2_"), "t.db")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + path.replace(os.sep, "/"))
    monkeypatch.setenv("SECRET_KEY", "met")
    monkeypatch.setenv("METRICS_KEY", "")
    from src import db
    import app as webapp
    importlib.reload(db)
    importlib.reload(webapp)
    db.init_schema()
    assert webapp.app.test_client().get("/metrics?key=").status_code == 404


def test_the_page_survives_a_mistyped_day_count(env):
    """days はURLに手で書き足す値。打ち間違いで画面を落とさない。"""
    c = env.app.app.test_client()
    for q in ("&days=abc", "&days=", "&days=-5", "&days=99999"):
        assert c.get("/metrics?key=ひみつ" + q).status_code == 200, q


def test_the_page_opens_before_anything_has_been_counted(env):
    """入れたその日は1件も無い。空でも開くこと。"""
    c = env.app.app.test_client()
    assert c.get("/metrics?key=ひみつ").status_code == 200

def test_the_page_shows_what_was_counted(env):
    c = env.app.app.test_client()
    _human(c, "/buy")
    env.metrics.bump("diag_kodate")
    h = c.get("/metrics?key=ひみつ").get_data(as_text=True)
    assert "戸建の診断が出た" in h
    assert "入力画面 → 診断" in h
    assert "個人も物件も記録していません" in h


# ---- リンク元（TikTok と Instagram を分ける）------------------------------

def test_tiktok_and_instagram_are_counted_on_their_own():
    """Instagram はこれまで Threads と同じ枠だった。

    どちらに手応えがあるか分からないまま投稿することになるので分ける。
    分けた日より前の ref_threads には Instagram 由来が混ざっている。
    """
    from src.metrics import ref_bucket
    host = "homeindex.jp"
    assert ref_bucket("https://www.tiktok.com/@a/video/1", host) == "ref_tiktok"
    assert ref_bucket("https://vt.tiktok.com/xxx/", host) == "ref_tiktok"
    assert ref_bucket("https://www.instagram.com/p/abc/", host) == "ref_instagram"
    assert ref_bucket("https://l.instagram.com/?u=x", host) == "ref_instagram"


def test_threads_is_checked_before_instagram():
    """instagram.com を先に見ると、Threads から来た人まで吸い込む。"""
    from src.metrics import ref_bucket, REF_BUCKETS
    host = "homeindex.jp"
    assert ref_bucket("https://www.threads.net/@y", host) == "ref_threads"
    assert ref_bucket("https://threads.com/@y", host) == "ref_threads"
    names = [n for n, _ in REF_BUCKETS]
    assert names.index("ref_threads") < names.index("ref_instagram")


# ---- 導線の空白を埋める ---------------------------------------------------

def test_the_funnel_between_the_result_and_the_payment_is_counted(env):
    """診断 → プラン → 申込確認 → 決済 が、どこで切れているか読めること。"""
    for name in ("diag_kodate", "plan_view", "pro_cta",
                 "plan_confirm", "checkout", "pro_start"):
        assert name in env.metrics.EVENTS, name


def test_an_action_does_not_count_as_a_visit_from_somewhere(env):
    """押した回数にリンク元を数えると、「自分のサイトから来た」が増える。

    外から入ってきた回数が読めなくなるので、_seen と分けてある。
    """
    # UAが空だとクローラ扱いになるので、人のふりをさせる
    with env.app.app.test_request_context(
            "/pro/diagnose", method="POST",
            headers={"User-Agent": "Mozilla/5.0 (iPhone)"}):
        env.app._did("pro_cta")
    t = env.metrics.totals(2)
    assert t["pro_cta"] == 1
    assert t["ref_none"] == 0 and t["ref_other"] == 0


def test_a_crawler_does_not_count_as_a_press(env):
    with env.app.app.test_request_context(
            "/", headers={"User-Agent": "Googlebot/2.1"}):
        env.app._did("pro_cta")
    assert env.metrics.totals(2)["pro_cta"] == 0


# ---- 期間と累計（2026-10-09）----------------------------------------------
# 「昨日まで160件だったのが今日140件」と聞かれた。直近30日の枠が進んで、
# 古い日が外れただけだった。減らない累計を並べ、枠の日数も名前どおりにする。

def _put(env, day, name, n):
    env.db.run("INSERT INTO daily_counts (day, name, n) VALUES (?, ?, ?)",
               (day.isoformat(), name, n))


def test_the_last_30_days_are_30_days_including_today(env):
    m = env.metrics
    t = m.today()
    _put(env, t - datetime.timedelta(days=29), "diag_kodate", 1)   # 30日目
    _put(env, t - datetime.timedelta(days=30), "diag_kodate", 100)  # 31日目
    assert m.totals(30)["diag_kodate"] == 1
    assert m.since(30) == t - datetime.timedelta(days=29)
    assert m.since(1) == t


def test_the_all_time_total_does_not_shrink_with_the_window(env):
    m = env.metrics
    t = m.today()
    _put(env, t - datetime.timedelta(days=400), "diag_kodate", 20)
    _put(env, t, "diag_kodate", 3)
    ever, first = m.all_time()
    assert ever["diag_kodate"] == 23
    assert first == (t - datetime.timedelta(days=400)).isoformat()
    assert m.totals(30)["diag_kodate"] == 3


def test_the_page_shows_the_window_and_the_all_time_total(env):
    t = env.metrics.today()
    _put(env, t - datetime.timedelta(days=100), "diag_land", 7)
    _put(env, t, "diag_kodate", 2)
    h = env.app.app.test_client().get("/metrics?key=ひみつ&days=7").get_data(as_text=True)
    assert "診断の累計" in h and ">9<" in h, "累計（7＋2）が出ていない"
    assert "累計は減りません" in h
    # 日ごとは1日1行。記録の無い日も行になる（7日なら7行）
    assert h.count('<details class="mx-day">') == 7
    # 30列を横に並べた表はもう無い
    assert "日付</th>" not in h


# ---- 運営者は数えない（2026-10-10）-----------------------------------------
# 運営者が自分で確かめるたびに数字が増えると、利用者の動きが読めない。

_UA = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)"}


def _login_as(env, c, email):
    c.get("/login/" + env.accounts.issue_login_token(email))


def _diagnose(c):
    os.environ["SHINDAN_MOCK"] = "1"
    return c.post("/diagnose", headers=_UA, data={
        "address": "神奈川県小田原市城山1-2-3", "price": "3880",
        "ptype": "chuko_kodate", "land": "147", "building": "90",
        "byear": "2005", "station": "12"})


def test_the_operator_is_not_counted(env, monkeypatch):
    monkeypatch.setenv("PRO_EMAILS", "owner@example.jp")
    c = env.app.app.test_client()
    _login_as(env, c, "owner@example.jp")
    _human(c, "/buy")
    _human(c, "/")
    c.get("/_h.gif", headers=_UA)
    assert _diagnose(c).status_code == 200
    t = env.metrics.totals(1)
    assert t["view_buy"] == 0 and t["view_lp"] == 0 and t["browser"] == 0
    assert t["diag_kodate"] == 0
    from src import observations
    assert observations.count() == 0, "運営者の診断を物件の記録に混ぜない"


def test_the_operator_browser_stays_uncounted_after_logout(env, monkeypatch):
    monkeypatch.setenv("PRO_EMAILS", "owner@example.jp")
    c = env.app.app.test_client()
    _login_as(env, c, "owner@example.jp")
    c.post("/logout")
    _human(c, "/buy")
    assert env.metrics.totals(1)["view_buy"] == 0
    # PRO_EMAILS から外したら、印が残っていても効かない
    monkeypatch.setenv("PRO_EMAILS", "")
    _human(c, "/buy")
    assert env.metrics.totals(1)["view_buy"] == 1


def test_other_people_are_still_counted(env, monkeypatch):
    monkeypatch.setenv("PRO_EMAILS", "owner@example.jp")
    c = env.app.app.test_client()
    _login_as(env, c, "someone@example.jp")
    _human(c, "/buy")
    assert _diagnose(c).status_code == 200
    t = env.metrics.totals(1)
    assert t["view_buy"] == 1 and t["diag_kodate"] == 1
    from src import observations
    assert observations.count() == 1, "利用者の診断は記録される（上の0件が空振りでない証拠）"
    # 署名の無い印は効かない
    c2 = env.app.app.test_client()
    c2.set_cookie("hi_op", "owner@example.jp")
    _human(c2, "/buy")
    assert env.metrics.totals(1)["view_buy"] == 2


# ---- AIの回答から来た人（2026-10-19）---------------------------------------

def test_an_ai_answer_is_its_own_bucket(env):
    b = env.metrics.ref_bucket
    for ref in ("https://chatgpt.com/", "https://www.perplexity.ai/search/x",
                "https://claude.ai/chat/1", "https://copilot.microsoft.com/"):
        assert b(ref, "homeindex.jp") == "ref_ai", ref


def test_gemini_is_not_counted_as_a_search(env):
    """gemini.google.com は「google.」を含む。AIを先に見ないと検索に混ざる。"""
    b = env.metrics.ref_bucket
    assert b("https://gemini.google.com/app", "homeindex.jp") == "ref_ai"
    assert b("https://www.google.com/", "homeindex.jp") == "ref_search"


def test_an_ai_link_without_a_referrer_is_caught_by_its_tag(env):
    b = env.metrics.ref_bucket
    assert b("", "homeindex.jp", "chatgpt.com") == "ref_ai"
    assert b("", "homeindex.jp", "newsletter") == "ref_none"
    c = env.app.app.test_client()
    c.get("/?utm_source=chatgpt.com", headers=_UA)
    assert env.metrics.totals(1)["ref_ai"] == 1


# ---- ブラウザで開かれた画面（2026-11-01）-----------------------------------
# 普通のブラウザを名乗る巡回が来るので、画面の中の画像で数え直す。

def test_a_counted_page_carries_its_beacon(env):
    c = env.app.app.test_client()
    h = _human(c, "/buy").get_data(as_text=True)
    assert "/_h.gif?p=view_buy&" in h
    assert h.index("/_h.gif?p=view_buy&") < h.rindex("</body>")


def test_a_named_crawler_gets_no_beacon(env):
    c = env.app.app.test_client()
    h = c.get("/buy", headers={"User-Agent": "Googlebot/2.1"}).get_data(as_text=True)
    assert "/_h.gif?p=" not in h


def test_the_beacon_counts_a_human_view(env):
    c = env.app.app.test_client()
    c.get("/_h.gif?p=view_buy&1", headers=_UA)
    c.get("/_h.gif?p=plan_confirm&1", headers=_UA)
    c.get("/_h.gif?p=diag_kodate&1", headers=_UA)    # 画面でないものは数えない
    c.get("/_h.gif?p=nonsense&1", headers=_UA)
    t = env.metrics.totals(1)
    assert t["h_view_buy"] == 1 and t["h_plan_confirm"] == 1
    assert t["diag_kodate"] == 0
    assert t["browser"] == 0, "トップの数には混ぜない"


# ---- 入力で止まった欄（2026-11-01）---------------------------------------

def test_the_free_forms_report_a_blocked_field(env):
    c = env.app.app.test_client()
    for path, kind in (("/buy", "kodate"), ("/mansion", "mansion"),
                       ("/land", "land")):
        h = _human(c, path).get_data(as_text=True)
        assert f'data-miss="{kind}"' in h, path
        assert 'addEventListener("invalid"' in h, path


def test_a_blocked_field_is_counted_by_name_only(env):
    c = env.app.app.test_client()
    c.get("/_h.gif?f=mansion:area&1", headers=_UA)
    c.get("/_h.gif?f=mansion:area&2", headers=_UA)
    c.get("/_h.gif?f=kodate:price&1", headers=_UA)
    c.get("/_h.gif?f=other:price&1", headers=_UA)          # 知らない種類
    c.get("/_h.gif?f=kodate:" + "x" * 40 + "&1", headers=_UA)
    c.get("/_h.gif?f=kodate:価格&1", headers=_UA)
    c.get("/_h.gif?f=kodate:price&1", headers={"User-Agent": "Googlebot"})
    assert env.metrics.form_misses(1) == [("mansion", "area", 2),
                                          ("kodate", "price", 1)]
    assert env.metrics.totals(1)["browser"] == 0


def test_a_paste_with_nothing_readable_is_counted(env):
    c = env.app.app.test_client()
    c.post("/parse", data={"listing": "こんにちは"}, headers=_UA)
    c.post("/parse", data={"listing": "価格 3,480万円 築年 2005年"},
           headers=_UA)
    t = env.metrics.totals(1)
    assert t["paste_used"] == 2
    assert t["paste_none"] == 1


def test_the_metrics_page_shows_both_new_readings(env):
    c = env.app.app.test_client()
    c.get("/_h.gif?f=land:area&1", headers=_UA)
    c.get("/_h.gif?p=plan_view&1", headers=_UA)
    h = c.get("/metrics?key=ひみつ").get_data(as_text=True)
    assert "入力で止まった欄" in h and "land:area" in h
    assert "ブラウザで" in h
    assert "プランの画面を開いた（ブラウザ）" in h
    assert "/_h.gif?p=" not in h, "数字の画面そのものは数えない"

# ---- パンフレットのQR（2026-10-24）-----------------------------------------
# 紙から来た人はリンク元が無く、そのままだと「直接」に混ざる。

def test_a_pamphlet_qr_is_its_own_bucket(env):
    b = env.metrics.ref_bucket
    assert b("", "homeindex.jp", "pamphlet") == "ref_pamphlet"
    assert b("", "homeindex.jp", "Pamphlet ") == "ref_pamphlet"
    c = env.app.app.test_client()
    c.get("/?utm_source=pamphlet", headers=_UA)
    assert env.metrics.totals(1)["ref_pamphlet"] == 1
    assert env.metrics.totals(1)["ref_none"] == 0
    assert env.metrics.landings(1) == []

# ---- AIの回答から着いたページ（2026-10-22）---------------------------------
# 件数だけでは、どの記事がAIに引用されているかが分からない。

def test_the_page_an_ai_answer_led_to_is_counted(env):
    c = env.app.app.test_client()
    c.get("/guide/hensai-futanritsu",
          headers=dict(_UA, Referer="https://chatgpt.com/"))
    c.get("/guide/hensai-futanritsu?utm_source=chatgpt.com", headers=_UA)
    c.get("/buy", headers=dict(_UA, Referer="https://www.perplexity.ai/"))
    lands = dict(env.metrics.landings(1))
    assert lands == {"/guide/hensai-futanritsu": 2, "/buy": 1}


def test_other_visitors_leave_no_page_behind(env):
    c = env.app.app.test_client()
    c.get("/guide/hensai-futanritsu",
          headers=dict(_UA, Referer="https://www.google.com/"))
    c.get("/buy", headers=_UA)
    assert env.metrics.landings(1) == []


def test_landing_rows_do_not_leak_into_the_event_totals(env):
    c = env.app.app.test_client()
    c.get("/guide/hensai-futanritsu",
          headers=dict(_UA, Referer="https://claude.ai/"))
    assert not any(k.startswith("ai_land:") for k in env.metrics.totals(1))
    ever, _ = env.metrics.all_time()
    assert not any(k.startswith("ai_land:") for k in ever)
    assert env.metrics.totals(1)["ref_ai"] == 1


def test_days_before_counting_began_are_not_listed(env):
    """2026-09-04 以前の日は、期間を180日にしても日ごとの表に出さない。"""
    import re
    c = env.app.app.test_client()
    h = c.get("/metrics?key=ひみつ&days=180").get_data(as_text=True)
    days = re.findall(r'<details class="mx-day"><summary>\s*<span[^>]*>(\d+)/(\d+)', h)
    shown = {f"{int(m):02d}-{int(d):02d}" for m, d in days}
    assert "09-04" not in shown and "09-01" not in shown and "08-15" not in shown
    assert env.app.METRICS_SHOW_FROM.isoformat() == "2026-09-05"
