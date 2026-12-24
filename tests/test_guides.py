# -*- coding: utf-8 -*-
"""解説記事の器。ネットワーク不要。

記事の目的は、診断で使っている数字の根拠を開いて見せること。だから
**記事と採点は同じ数字でなければならない**。片方だけ直したら、この
テストが落ちるようにしてある。落ちたときは、どちらが正しいかを決めて
両方直すこと。記事のほうだけ書き換えて通すのは筋が違う。

検索結果に出す前提の作り（meta description・canonical・Article の
構造化データ・パンくず）も、消えたら気づけるように固定する。YMYLでは
書き手が誰かが効くので、著者を /about に紐づけている。
"""
import datetime
import importlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import guides
from src import structure as st

import app as webapp


def _client():
    return webapp.app.test_client()


def _jsonld(html):
    return [json.loads(m) for m in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


def _node(html, typ):
    for doc in _jsonld(html):
        for n in doc.get("@graph", [doc]):
            if n.get("@type") == typ:
                return n
    return None


# ---- 記事と採点の数字が一致していること -----------------------------------

def test_the_table_matches_the_lifespans_used_for_scoring():
    """記事の耐用年数表が src/structure.py と食い違わないこと。"""
    body = guides.by_slug("keiryo-teppone-taiyo-nensu").body
    for key, years in st.LIFE.items():
        assert f"{years}年" in body, f"{key}（{years}年）が記事に無い"
    # 表に載せている厚みの区分。19年と27年は structure.py の注記の根拠
    for years in (19, 20, 27):
        assert f"{years}年" in body, f"{years}年が記事に無い"


def test_the_conversion_examples_match_the_scoring_function():
    """記事の「築30年なら何年相当」が effective_age と一致すること。

    結果画面は f"（木造換算で築{eff:.0f}年相当）" と出す。記事も同じ
    丸め方で書いてある。
    """
    body = guides.by_slug("keiryo-teppone-taiyo-nensu").body
    for key in ("rc", "heavy_steel", "light_steel"):
        eff = st.effective_age(30, key)
        assert f"{eff:.0f}年相当" in body, f"{key} の換算例が合っていない"


def test_the_formula_matches_the_base_structure():
    body = guides.by_slug("keiryo-teppone-taiyo-nensu").body
    assert f"× {st.BASE_LIFE} ÷" in body, "換算式の基準年数が合っていない"
    assert st.LIFE["wood"] == st.BASE_LIFE, "基準は木造"


def test_the_source_is_named_in_the_body():
    """出典は本文に書く。どの表のどの区分かまで。"""
    body = guides.by_slug("keiryo-teppone-taiyo-nensu").body
    assert "国税庁" in body and "耐用年数表" in body
    assert "nta.go.jp" in body
    assert "店舗用・住宅用" in body


def test_the_article_says_it_is_not_a_lifespan():
    """法定耐用年数を寿命と読ませない。ここを外すと記事が有害になる。

    言い回しではなく、否定していること自体を見る。
    """
    body = guides.by_slug("keiryo-teppone-taiyo-nensu").body
    assert "寿命" in body
    assert "定めたものではありません" in body


# ---- 記事そのものの決まりごと ---------------------------------------------

def test_slugs_are_unique_and_url_safe():
    slugs = [g.slug for g in guides.GUIDES]
    assert len(slugs) == len(set(slugs))
    for s in slugs:
        assert re.fullmatch(r"[a-z0-9-]+", s), s


def test_dates_are_real_and_not_in_the_future():
    today = datetime.date.today()
    for g in guides.GUIDES:
        pub = datetime.date.fromisoformat(g.published)
        upd = datetime.date.fromisoformat(g.updated)
        assert pub <= today and upd <= today, g.slug
        assert upd >= pub, g.slug


def test_descriptions_fit_a_search_result():
    """長すぎる説明文は検索結果で切られる。短すぎるとクリックされない。"""
    for g in guides.GUIDES:
        assert 60 <= len(g.description) <= 160, f"{g.slug}: {len(g.description)}字"


# ---- 目次 -----------------------------------------------------------------

def test_the_contents_list_every_heading():
    """目次は本文の見出しから作る。記事側では何も書かない。"""
    g = guides.all_guides()[0]
    h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
    heads = re.findall(r'<h2 id="(h\d+)">(.*?)</h2>', h, re.S)
    assert len(heads) >= 3
    toc = re.search(r'<nav class="toc">(.*?)</nav>', h, re.S).group(1)
    for hid, text in heads:
        assert f'href="#{hid}"' in toc, hid
        assert re.sub(r"<[^>]+>", "", text).strip() in toc


def test_the_body_carries_no_ids_of_its_own():
    """見出しの id を記事に書かせない。書き忘れると目次だけ外れる。"""
    for g in guides.GUIDES:
        assert "id=" not in g.body, g.slug


def test_short_pieces_get_no_contents_list():
    """見出しが2つ以下なら目次は場所を取るだけ。"""
    toc, body = webapp._with_toc("<h2>あ</h2><p>x</p><h2>い</h2>")
    assert toc == ""
    assert 'id="h1"' in body, "目次を出さなくても id は振る"


# ---- ページとして出ること -------------------------------------------------

def test_every_guide_is_reachable():
    c = _client()
    assert c.get("/guide").status_code == 200
    for g in guides.GUIDES:
        assert c.get(f"/guide/{g.slug}").status_code == 200
    assert c.get("/guide/does-not-exist").status_code == 404


def test_the_index_lists_every_guide():
    h = _client().get("/guide").get_data(as_text=True)
    for g in guides.GUIDES:
        assert f'href="/guide/{g.slug}"' in h


def test_the_sitemap_carries_the_guides():
    h = _client().get("/sitemap.xml").get_data(as_text=True)
    assert "/guide<" in h
    for g in guides.GUIDES:
        assert f"/guide/{g.slug}<" in h


def test_the_sitemap_dates_each_article():
    """lastmod が無いと、37個のURLが並んでいるだけになる。

    どれが新しいのか伝わらないので、記事を足してサイトマップを出し直す
    意味がほとんど無かった。記事は updated という本物の日付を持っている。
    """
    h = _client().get("/sitemap.xml").get_data(as_text=True)
    for g in guides.GUIDES:
        want = (f"<loc>http://localhost/guide/{g.slug}</loc>"
                f"<lastmod>{g.updated}</lastmod>")
        assert want in h, g.slug


def test_the_index_is_dated_by_its_newest_article():
    """記事が1本増えれば、一覧の中身も実際に変わる。だから嘘ではない。"""
    h = _client().get("/sitemap.xml").get_data(as_text=True)
    newest = max(g.updated for g in guides.GUIDES)
    assert ("<loc>http://localhost/guide</loc>"
            f"<lastmod>{newest}</lastmod>") in h


def test_the_fixed_pages_carry_no_date():
    """**最終デプロイ日は、そのページが変わった日ではない。**

    毎回いまの日付を出すサイトマップは軽視される。本物の更新日を持って
    いないURLには、何も書かないほうがよい。
    """
    h = _client().get("/sitemap.xml").get_data(as_text=True)
    for path in ("/", "/buy", "/mansion", "/land", "/terms", "/privacy"):
        assert f"<loc>http://localhost{path}</loc></url>" in h, path
    assert h.count("<lastmod>") == len(guides.GUIDES) + 1


def test_the_dates_are_the_format_the_protocol_wants():
    """W3C Datetime。YYYY-MM-DD なら仕様に合う。"""
    h = _client().get("/sitemap.xml").get_data(as_text=True)
    found = re.findall(r"<lastmod>(.*?)</lastmod>", h)
    assert found
    for d in found:
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", d), d
        datetime.date.fromisoformat(d)


def test_the_landing_page_links_to_every_guide():
    """トップから各記事へ内部リンクを張る。フッターの一行だけでは、
    書いた記事に辿り着けない。記事が増えたら自動で並ぶこと。"""
    h = _client().get("/").get_data(as_text=True)
    for g in guides.GUIDES:
        assert f'href="/guide/{g.slug}"' in h, g.slug
    assert "GUIDE_LINKS_PLACEHOLDER" not in h


def test_every_page_can_reach_the_guides():
    """フッターに導線を置く。記事だけ孤立させない。"""
    c = _client()
    for url in ("/buy", "/mansion", "/terms"):
        assert 'href="/guide"' in c.get(url).get_data(as_text=True), url


def test_the_head_is_built_for_a_search_result():
    g = guides.all_guides()[0]
    h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
    assert f'<meta name="description" content="{g.description}">' in h
    assert f'<link rel="canonical" href="http://localhost/guide/{g.slug}">' in h
    assert 'property="og:type" content="article"' in h
    assert f"<title>{g.title}｜HOME INDEX</title>" in h


def test_the_article_is_marked_up_as_an_article():
    g = guides.all_guides()[0]
    h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
    art = _node(h, "Article")
    assert art is not None
    assert art["headline"] == g.title
    assert art["datePublished"] == g.published
    assert art["dateModified"] == g.updated
    crumbs = _node(h, "BreadcrumbList")
    assert [i["name"] for i in crumbs["itemListElement"]] == \
        ["ホーム", "解説", g.title]


def test_every_article_sends_the_reader_somewhere_it_can_be_checked():
    """マンションの話を戸建の診断へ送っても、読んだ人は確かめられない。"""
    c = _client()
    for g in guides.GUIDES:
        h = c.get(f"/guide/{g.slug}").get_data(as_text=True)
        assert f'<a href="{g.cta_href}">{g.cta_text}</a>' in h, g.slug
        assert c.get(g.cta_href).status_code == 200, g.cta_href


# ---- 書き手 ---------------------------------------------------------------

def _reload(name):
    keep = os.environ.get("OPERATOR_NAME")
    os.environ["OPERATOR_NAME"] = name or ""
    importlib.reload(webapp)
    return keep


def _restore(keep):
    if keep is None:
        os.environ.pop("OPERATOR_NAME", None)
    else:
        os.environ["OPERATOR_NAME"] = keep
    importlib.reload(webapp)


def test_the_author_is_tied_to_the_operator_page():
    """YMYLでは書き手が効く。Person を /about に紐づける。"""
    keep = _reload("見本 太郎")
    try:
        g = guides.all_guides()[0]
        h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
        art = _node(h, "Article")
        assert art["author"]["name"] == "見本 太郎"
        assert art["author"]["url"].endswith("/about")
        assert 'href="/about"' in h, "本文からも運営者ページへ行けること"
    finally:
        _restore(keep)


def test_no_author_is_claimed_while_the_name_is_a_placeholder():
    """誰でもない著者を名乗るくらいなら、著者を書かない。"""
    keep = _reload(None)
    try:
        g = guides.all_guides()[0]
        h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
        assert "author" not in _node(h, "Article")
    finally:
        _restore(keep)


# ---- 記事ごとの数字を、採点そのものに突き合わせる -------------------------
#
# 数字はテストに書き写さない。採点を実際に走らせて出た値が、記事に
# 書いてあるかを見る。採点を変えたらここが落ちる。

from types import SimpleNamespace  # noqa: E402

from src.config import CONFIG  # noqa: E402
from src.enrichment import FLOOD_RANK_LABEL  # noqa: E402
from src.scoring import score_risk  # noqa: E402
from src.mansion_scoring import (NEW_QUAKE_STANDARD_YEAR,  # noqa: E402
                                 is_new_quake_standard)


def _pt(x):
    """点数の書き方をそろえる。7.50ではなく7.5、3.00ではなく3。"""
    return f"{x:.2f}".rstrip("0").rstrip(".")


def _hazard(**kw):
    base = dict(checked=True, flood_rank=None, flood_label="", sediment=None,
                tsunami=False, storm_surge=False, liquefaction=None,
                danger_zone=None, steep_slope=False, landslide_zone=False,
                embankment=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _risk_raw(**kw):
    return score_risk(None, None, _hazard(**kw)).raw


def test_the_flood_article_matches_the_risk_scoring():
    body = guides.by_slug("kouzui-shinsui-fukasa").body
    w = CONFIG["category_weights"]["リスク"]
    assert f"リスクは{w}点満点" in body

    # 上限を掛ける扱い（その点以下に抑える）
    for kw in ({"flood_rank": 4}, {"flood_rank": 3},
               {"sediment": "特別警戒区域"}, {"sediment": "警戒区域"},
               {"checked": False}):
        cap = _pt(w * _risk_raw(**kw))
        assert f"{cap}点" in body, f"{kw} → {cap}点 が記事に無い"

    # 引く扱い（満点からの差）
    for kw in ({"flood_rank": 1}, {"flood_rank": 2},
               {"tsunami": True}, {"storm_surge": True}):
        cut = _pt(w * (1.0 - _risk_raw(**kw)))
        assert f"{cut}点" in body, f"{kw} → {cut}点 が記事に無い"


def test_the_sediment_article_matches_the_risk_scoring():
    """イエロー・レッドと、名前の似た2区域の上限が記事と一致すること。"""
    body = guides.by_slug("dosha-saigai-keikai-kuiki").body
    w = CONFIG["category_weights"]["リスク"]
    assert f"リスクは{w}点満点" in body
    for kw in ({"sediment": "特別警戒区域"}, {"sediment": "警戒区域"},
               {"steep_slope": True}, {"landslide_zone": True},
               {"checked": False}):
        cap = _pt(w * _risk_raw(**kw))
        assert f"{cap}点" in body, f"{kw} → {cap}点 が記事に無い"


def test_the_sediment_article_uses_the_labels_the_result_screen_shows():
    """記事の区域名が、採点が理由欄に書く文言とそろっていること。"""
    body = guides.by_slug("dosha-saigai-keikai-kuiki").body
    for kw in ({"sediment": "特別警戒区域"}, {"sediment": "警戒区域"},
               {"steep_slope": True}, {"landslide_zone": True}):
        reason = score_risk(None, None, _hazard(**kw)).reason
        for label in reason.split("・"):
            assert label in body, f"結果画面の「{label}」が記事に無い"


def test_the_sediment_article_says_which_law_designates_each_zone():
    """似た名前の区域を、根拠の法律ごと書き分けていること。"""
    body = guides.by_slug("dosha-saigai-keikai-kuiki").body
    assert "第7条" in body and "第9条" in body, "警戒区域と特別警戒区域の条文"
    assert "急傾斜地の崩壊による災害の防止に関する法律" in body
    assert "地すべり等防止法" in body
    # 建築の制限があるのはレッドだけ。ここを外すと記事が有害になる。
    assert "制限していません" in body


def test_the_sediment_article_admits_the_hazard_check_is_all_or_nothing():
    """4つのうち1つでも取れれば「確認済み」にしている。黙らない。"""
    body = guides.by_slug("dosha-saigai-keikai-kuiki").body
    assert "一つでも取得できれば" in body

def test_the_flood_article_lists_every_depth_band():
    body = guides.by_slug("kouzui-shinsui-fukasa").body
    for rank, label in FLOOD_RANK_LABEL.items():
        assert label in body, f"ランク{rank}（{label}）が記事に無い"


# ---- 旧耐震のマンション ---------------------------------------------------
#
# 記事に書いた点数を、採点そのものを走らせて突き合わせる。数字はテストに
# 書き写さない。片方だけ直したらここが落ちる。

def _asset_points(year):
    from src.models import MansionSubject
    from src.mansion_scoring import score_mansion_asset
    s = MansionSubject(address="x", build_year=year, station_walk_min=5,
                       exclusive_area_m2=70, floor=5, total_floors=10,
                       direction="南")
    return score_mansion_asset(s, current_year=2026)


def test_the_old_standard_article_matches_the_asset_scoring():
    body = guides.by_slug("kyu-taishin-mansion").body
    w = CONFIG["mansion_category_weights"]["資産性"]
    assert f"{w}点満点" in body
    for year in (1975, 1981, 1983, 2015):
        pts = _asset_points(year)
        assert f"{pts.points}点 / {w}" in body, f"{year}年築 → {pts.points}点"


def test_the_article_states_the_gap_it_leads_with():
    """「5.6点変わる」が採点と合っていること。見出しの数字が嘘だと最悪。"""
    body = guides.by_slug("kyu-taishin-mansion").body
    # 0.1点単位で丸める。浮動小数のまま比べると 5.600000000000001 になる。
    gap = round(_asset_points(1983).points - _asset_points(1981).points, 1)
    assert f"{gap}点変わる" in body, f"実際の差は {gap}点"


def test_the_article_matches_the_management_scoring():
    """耐震診断の回答で動く管理の点。上限は素点ではなく点で書く。"""
    body = guides.by_slug("kyu-taishin-mansion").body
    w = CONFIG["mansion_category_weights"]["管理"]
    assert f"{w}点満点" in body
    cap = f"{w * 0.35:.2f}".rstrip("0").rstrip(".")
    assert f"{cap}点以下" in body, f"要補強のときの上限 {cap}点"


def test_the_article_names_the_articles_of_the_law():
    """決議の要件は条文で書く。うろ覚えで書くと数字がずれる。"""
    body = guides.by_slug("kyu-taishin-mansion").body
    assert "第17条" in body and "4分の3" in body, "共用部分の変更"
    assert "第62条" in body and "5分の4" in body, "建替え決議"
    assert "耐震改修の促進に関する法律" in body and "第25条" in body


def test_the_article_does_not_repeat_the_older_one():
    """1981年6月の話は既存の記事にある。そちらへ送っていること。"""
    body = guides.by_slug("kyu-taishin-mansion").body
    assert 'href="/guide/shin-taishin-kenchiku-kakunin"' in body


# ---- 住宅ローン控除 -------------------------------------------------------
#
# 記事の金額は finance_config.json そのもの。設定を直したら、この記事も
# 直さないと落ちる。税制は毎年変わるので、片方だけ古くなるのが怖い。

def test_the_deduction_article_matches_the_config():
    from src.finance import FCONFIG
    body = guides.by_slug("jutaku-loan-koujo-1982").body
    c = FCONFIG["loan_deduction"]

    assert f"{c['rate'] * 100:.1f}%" in body, "控除率"
    assert f"{c['income_limit'] // 10000:,}万円" in body, "所得の上限"
    assert f"{c['floor_area_min']}㎡以上" in body, "床面積の下限"
    assert f"{c['small_floor_area_min']}㎡以上{c['floor_area_min']}㎡未満" in body, "40㎡台の線"
    assert f"{c['small_income_limit'] // 10000:,}万円以下" in body, "40㎡台の所得の上限"
    assert "1211-3" in body and "1211-2" in body, "出典"

    def man(v):
        return f"{v // 10000:,}万円"

    for name, band in c["existing"].items():
        if name.startswith("_"):
            continue
        assert man(band["limit"]) in body, f"{name} の限度額"
        assert f"{band['years']}年" in body, f"{name} の控除期間"
        if band.get("limit_kosodate"):
            assert man(band["limit_kosodate"]) in body, f"{name} の上乗せ"
    # 買取再販は本文で1つだけ触れている。いちばん高い区分。
    top = c["resale"]["長期優良・低炭素"]
    assert man(top["limit"]) in body and man(top["limit_kosodate"]) in body


def test_the_deduction_article_lists_all_three_certificates():
    """耐震基準適合証明書だけが道だと思われている。3つ全部書く。"""
    body = guides.by_slug("jutaku-loan-koujo-1982").body
    for doc in ("耐震基準適合証明書", "建設住宅性能評価書",
                "既存住宅売買瑕疵担保付保険証明書"):
        assert doc in body, doc
    assert "1982年1月1日" in body


def test_the_deduction_article_says_the_ceiling_is_not_the_refund():
    """出しているのは制度上の上限。戻ってくる額ではない。"""
    body = guides.by_slug("jutaku-loan-koujo-1982").body
    assert "制度上の上限" in body
    assert "所得税" in body and "住民税" in body


def test_the_deduction_article_separates_the_two_dates():
    """1981年6月（耐震基準）と1982年1月1日（税制）は別物。"""
    body = guides.by_slug("jutaku-loan-koujo-1982").body
    assert "1981年6月1日" in body
    assert 'href="/guide/shin-taishin-kenchiku-kakunin"' in body


def test_the_repair_fund_article_matches_the_guideline():
    body = guides.by_slug("shuzen-tsumitatekin-meyasu").body
    g = CONFIG["mansion_repair_fund_guideline"]
    for band in list(g["under_20f_bands"]) + [g["over_20f"]]:
        for k in ("low", "high", "avg"):
            assert str(band[k]) in body, f"{k}={band[k]} が記事に無い"
    # 建築延床面積を聞いていないので、20階未満は4区分を包絡して判定する
    lo = min(b["low"] for b in g["under_20f_bands"])
    hi = max(b["high"] for b in g["under_20f_bands"])
    assert f"{lo}〜{hi}円/㎡" in body

    w = CONFIG["mansion_category_weights"]["管理"]
    assert f"管理は\n{w}点満点" in body or f"管理は{w}点満点" in body
    for raw in (0.85, 0.5, 0.75):     # 範囲内 / 下限割れ / 上回る
        assert f"{_pt(w * raw)}点" in body, f"{raw} → {_pt(w * raw)}点 が記事に無い"


def test_the_repair_fund_example_divides_correctly():
    body = guides.by_slug("shuzen-tsumitatekin-meyasu").body
    assert f"{round(13000 / 70)}円" in body


def test_the_seismic_article_matches_the_cutoff():
    body = guides.by_slug("shin-taishin-kenchiku-kakunin").body
    assert str(NEW_QUAKE_STANDARD_YEAR) in body
    # 記事は「1981年築は旧耐震の側に倒す」と書いている
    assert is_new_quake_standard(NEW_QUAKE_STANDARD_YEAR - 1) is False
    assert is_new_quake_standard(NEW_QUAKE_STANDARD_YEAR) is True
    assert "1981年6月1日" in body, "基準日は建築確認の日"


def test_the_control_area_article_matches_the_risk_scoring():
    """記事の「3点」「12点下がる」が score_risk の実際と合っていること。"""
    body = guides.by_slug("shigaika-chosei-kuiki").body
    w = CONFIG["category_weights"]["リスク"]
    assert f"リスクは{w}点満点" in body

    clean = _hazard()
    cap = w * score_risk(None, "市街化調整区域", clean).raw
    assert f"{_pt(cap)}点以下に抑える" in body, f"{_pt(cap)}点 が記事に無い"
    full = w * score_risk(None, None, clean).raw
    assert f"満点{_pt(full)}点に対して" in body
    assert f"{_pt(cap)}点、{_pt(full - cap)}点下がる" in body

    # ハザード未確認と重なったときの数字も、実際に走らせて確かめる
    unchecked = w * score_risk(None, None, None).raw
    both = w * score_risk(None, "市街化調整区域", None).raw
    assert f"{_pt(unchecked)}点に抑えている" in body
    assert f"{_pt(both)}点になります" in body


def test_the_control_area_article_does_not_penalise_the_other_cases():
    """記事は市街化区域・未取得を「加点も減点もしない」と書いている。"""
    body = guides.by_slug("shigaika-chosei-kuiki").body
    assert "加点も減点もしない" in body
    clean = _hazard()
    base = score_risk(None, None, clean).raw
    for u in (None, "市街化区域"):
        assert score_risk(None, u, clean).raw == base, u


def test_the_control_area_article_names_the_articles_of_the_law():
    """出典は本文に。どの法律の第何条までは書く。"""
    body = guides.by_slug("shigaika-chosei-kuiki").body
    for cite in ("都市計画法", "第7条第3項", "第29条第1項", "第34条",
                 "第43条第1項", "宅地建物取引業法", "第35条第1項第2号"):
        assert cite in body, f"{cite} が記事に無い"
    assert "laws.e-gov.go.jp" in body


def test_the_control_area_article_uses_the_layer_the_diagnosis_reads():
    """記事が名乗るデータ元と、未取得のときの言い回しを実装に合わせる。"""
    from src.enrichment import URBANIZATION_TOKENS, _extract_urbanization
    body = guides.by_slug("shigaika-chosei-kuiki").body
    assert "不動産情報ライブラリ" in body and "区域区分" in body
    for tok in URBANIZATION_TOKENS:
        assert tok in body, tok
    # 「区域区分：未取得」は enrich() が積む注記そのもの
    assert "区域区分：未取得" in body
    assert _extract_urbanization(
        {"area_classification_ja": "市街化調整区域"}) == "市街化調整区域"


def test_no_page_uses_appraisal_words():
    """鑑定評価と紛れる言い方を、画面にも出さない（2026-11-21）。

    記事だけでなく、結果・規約・PRO・トップでも「推定価格」「適正価格」は
    使わず、「成約事例の価格帯」と書く。規約の「査定・鑑定を行うものでは
    なく」は、しないことの宣言なので残す。
    """
    import app as webapp
    c = webapp.app.test_client()
    for url in ("/", "/pro", "/terms", "/privacy", "/about", "/buy", "/mansion",
                "/land", "/guide"):
        h = c.get(url).get_data(as_text=True)
        for word in ("推定価格", "適正価格"):
            assert word not in h, f"{url} に「{word}」が出ている"
    for word in ("推定価格", "適正価格"):
        assert word not in webapp.RESULT, word
        assert word not in webapp.LAND_RESULT, word


def test_no_guide_talks_about_the_price_estimate():
    """鑑定評価の法的な整理が済むまで、価格の根拠は記事にしない。"""
    for g in guides.GUIDES:
        text = g.lead + g.body
        for word in ("推定価格", "適正価格", "査定"):
            assert word not in text, f"{g.slug} に「{word}」が出ている"


def _fin_points(rb, income):
    from src.loan import LoanResult
    from src.scoring import score_finance
    lr = LoanResult(0, 0, 0, 0, rb, income)
    return CONFIG["category_weights"]["資金"] * score_finance(lr).raw


def test_the_burden_article_matches_the_finance_scoring():
    body = guides.by_slug("hensai-futanritsu").body
    w = CONFIG["category_weights"]["資金"]
    assert f"資金は{w}点満点" in body
    for rb in (20, 25, 30, 31, 40):
        assert f"{_pt(_fin_points(rb, 6_000_000))}点" in body, f"負担率{rb}%"
    # 年収も頭金も入れなければ、良いとも悪いとも判断しない
    from src.scoring import score_finance
    assert f"{_pt(w * score_finance(None).raw)}点に" in body


def test_the_burden_article_matches_the_income_cutoff():
    """年収400万円で切り替わる30%・35%は、借りられる上限（フラット35の要件）。

    点数の段は年収にかかわらず同じ（2026-10-20に分けた）。
    """
    from src.scoring import borrowing_limit_pct
    body = guides.by_slug("hensai-futanritsu").body
    assert "400万円" in body and "30%" in body and "35%" in body
    assert "借りられる上限" in body
    # 上限：400万円ちょうどは35%、1円足りなければ30%
    assert borrowing_limit_pct(4_000_000) == 35
    assert borrowing_limit_pct(3_999_999) == 30
    # 点数：同じ負担率なら年収で変わらない
    for rb in (20, 25, 28, 33):
        assert _fin_points(rb, 3_999_999) == _fin_points(rb, 4_000_000), rb


def test_the_burden_article_matches_the_loan_defaults():
    body = guides.by_slug("hensai-futanritsu").body
    assert f"{CONFIG['loan_rate'] * 100:g}%" in body
    assert f"{CONFIG['loan_years']}年" in body


def test_the_ground_article_matches_the_risk_scoring():
    body = guides.by_slug("jiban-ekijoka-morido").body
    w = CONFIG["category_weights"]["リスク"]
    for kw in ({"steep_slope": True}, {"landslide_zone": True},
               {"danger_zone": "指定あり"}):
        cap = _pt(w * _risk_raw(**kw))
        assert f"{cap}点" in body, f"{kw} → {cap}点 が記事に無い"
    for kw in ({"liquefaction": "液状化しやすい"},
               {"liquefaction": "やや液状化しやすい"},
               {"embankment": "谷埋め型"}):
        cut = _pt(w * (1.0 - _risk_raw(**kw)))
        assert f"{cut}点" in body, f"{kw} → {cut}点 が記事に無い"


def test_ground_that_is_unlikely_to_liquefy_is_not_penalised():
    """記事は「しにくいなら引かない」と書いている。"""
    assert _risk_raw(liquefaction="液状化しにくい") == 1.0
    assert "しにくい" in guides.by_slug("jiban-ekijoka-morido").body


def test_the_population_article_matches_the_adjustment():
    from src.scoring import _future_population_adj
    body = guides.by_slug("shorai-suikei-jinko-mesh").body
    house = CONFIG["category_weights"]["資産性"]
    flat = CONFIG["mansion_category_weights"]["資産性"]
    for pct in (10, 2, -15, -30):          # 0になる帯（-10〜0%）は書きようがない
        adj, _bit = _future_population_adj(pct)
        assert adj, pct
        for w in (house, flat):
            assert f"{_pt(abs(adj) * w)}点" in body, f"{pct}% × {w}点"
    assert _future_population_adj(-5)[0] == 0.0
    assert "動かさない" in body


# ---- 共有 -----------------------------------------------------------------

def test_every_guide_can_be_shared():
    c = _client()
    for g in guides.GUIDES:
        h = c.get(f"/guide/{g.slug}").get_data(as_text=True)
        assert 'class="share"' in h, g.slug
        assert "x.com/intent/post" in h and "lineit/share" in h
        assert f'data-url="http://localhost/guide/{g.slug}"' in h


def test_the_share_links_are_escaped_for_a_url():
    """タイトルに記号が入っても壊れないこと。生のまま貼らない。"""
    import urllib.parse
    g = guides.by_slug("hensai-futanritsu")
    h = _client().get(f"/guide/{g.slug}").get_data(as_text=True)
    assert urllib.parse.quote(g.title, safe="") in h
    assert f"text={g.title}" not in h


def test_a_diagnosis_is_never_given_a_share_link():
    """結果を共有できる形にすると、住所や年収を含むURLが出回る。

    結果画面には「画像として保存・共有」がある。中身を自分で見てから
    渡せるので、そちらは別の話。
    """
    c = _client()
    for url in ("/buy", "/mansion", "/pro/diagnose", "/pro/finance"):
        assert 'class="share"' not in c.get(url).get_data(as_text=True), url


# ---- OG画像 ---------------------------------------------------------------
#
# 画像は tools/make_images.py で焼いてコミットする。本番のコンテナに日本語
# フォントが無いので、実行時には作れない。見出しを書き換えたのに焼き直して
# いない、という食い違いを manifest.json で捕まえる。

import pytest  # noqa: E402


def _og_dir():
    return os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "static", "og")


def test_every_guide_has_its_own_share_image():
    c = _client()
    for g in guides.GUIDES:
        h = c.get(f"/guide/{g.slug}").get_data(as_text=True)
        assert (f'property="og:image" content="http://localhost'
                f'/static/og/{g.slug}.png?v=1"') in h, g.slug
        assert os.path.exists(os.path.join(_og_dir(), f"{g.slug}.png")), g.slug


def test_the_share_images_match_the_titles_they_were_baked_from():
    """見出しを直したら画像も焼き直す。ずれたらここで落ちる。

        python tools/make_images.py
    """
    with open(os.path.join(_og_dir(), "manifest.json"), encoding="utf-8") as fp:
        baked = json.load(fp)
    assert {g.slug for g in guides.GUIDES} == set(baked), \
        "記事と画像の顔ぶれが違う。tools/make_images.py を実行すること"
    for g in guides.GUIDES:
        assert baked[g.slug]["title"] == g.title, \
            f"{g.slug} の画像が古い見出しのまま。tools/make_images.py を実行すること"


def test_the_share_images_are_the_size_the_platforms_expect():
    pytest.importorskip("PIL")
    from PIL import Image
    for g in guides.GUIDES:
        with Image.open(os.path.join(_og_dir(), f"{g.slug}.png")) as im:
            assert im.size == (1200, 630), g.slug
    h = _client().get(f"/guide/{guides.GUIDES[0].slug}").get_data(as_text=True)
    assert 'property="og:image:width" content="1200"' in h
    assert 'property="og:image:height" content="630"' in h


def test_a_guide_without_a_baked_image_falls_back():
    """焼いていない記事でもページは普通に出る。共通の画像に落ちるだけ。"""
    from src.guides import Guide
    g = Guide(slug="not-baked", title="題", description="x" * 60,
              published="2026-01-01", updated="2026-01-01", lead="", body="")
    with webapp.app.test_request_context("/guide/not-baked"):
        assert webapp._guide_og("https://x", g) == "https://x/static/ogp.png?v=1"


def test_the_land_relevant_guides_send_readers_to_the_land_diagnosis():
    """記事から /land へのリンクが1本も無かった（/buy は4本）。

    用途地域・市街化調整区域・液状化・土砂災害・浸水深・将来人口は、
    戸建でも土地でも効く話。読んで土地を探している人が、どこにも
    行けない状態になっていた。
    """
    from src import guides
    land = [g for g in guides.GUIDES if getattr(g, "cta2_href", "") == "/land"]
    slugs = {g.slug for g in land}
    assert slugs >= {"youto-chiiki-13-shurui", "shigaika-chosei-kuiki",
                     "jiban-ekijoka-morido", "dosha-saigai-keikai-kuiki",
                     "kouzui-shinsui-fukasa", "shorai-suikei-jinko-mesh"}
    for g in land:
        assert g.cta2_text, g.slug


def test_a_mansion_guide_does_not_send_people_to_the_land_diagnosis():
    """マンションの話を土地の診断へ送っても、読んだ人は確かめられない。"""
    from src import guides
    for slug in ("shuzen-tsumitatekin-meyasu", "mansion-kanri-15ten",
                 "kyu-taishin-mansion"):
        g = [x for x in guides.GUIDES if x.slug == slug][0]
        assert getattr(g, "cta2_href", "") != "/land", slug


def test_the_second_cta_is_optional():
    from src import guides
    plain = [g for g in guides.GUIDES if not getattr(g, "cta2_href", "")]
    assert plain, "2つめを持たない記事もあること"


# ---- 分類 ------------------------------------------------------------------

def test_every_article_belongs_to_exactly_one_topic():
    """足したのに分類し忘れると、一覧から静かに落ちる。"""
    assert guides.unclassified() == [], "分類していない記事がある"
    placed = [s for _t, _n, slugs in guides.TOPICS for s in slugs]
    assert len(placed) == len(set(placed)), "2つの分類に入っている記事がある"
    assert sorted(placed) == sorted(g.slug for g in guides.all_guides())


def test_no_topic_points_at_an_article_that_does_not_exist():
    """記事を消して分類だけ残すと、見出しだけの空の枠になる。"""
    known = {g.slug for g in guides.all_guides()}
    for _t, _n, slugs in guides.TOPICS:
        for s in slugs:
            assert s in known, s


def test_each_topic_has_more_than_one_article():
    """1本しかない分類は、分類になっていない。"""
    for title, _n, items in guides.by_topic():
        assert len(items) >= 2, title


def test_the_index_shows_the_topics_and_keeps_every_article():
    import re
    h = _client().get("/guide").get_data(as_text=True)
    heads = re.findall(r"<h2[^>]*>([^<]+)</h2>", h)
    # 先頭は新しい記事の5本。そのあとに分類（押すと開く、2026-12-24）。
    assert heads == ["新しい記事"] + [t for t, _n, _s in guides.TOPICS]
    assert h.count('<details class="topic"') == len(guides.TOPICS)
    links = set(re.findall(r'href="/guide/([a-z0-9-]+)"', h))
    assert links >= {g.slug for g in guides.all_guides()}, "一覧から落ちた記事がある"


def test_the_articles_inside_a_topic_are_newest_first():
    for title, _n, items in guides.by_topic():
        days = [g.published for g in items]
        assert days == sorted(days, reverse=True), title

# ---- 2026-10-08 に足した8本 ------------------------------------------------

def test_the_new_flood_article_matches_the_risk_scoring():
    """浸水想定区域の記事も、浸水深の段ごとの扱いを採点と同じにする。"""
    body = guides.by_slug("shinsui-souteikuiki-kau").body
    w = CONFIG["category_weights"]["リスク"]
    assert f"リスクは{w}点満点" in body
    for rank in (3, 4):
        assert f"{_pt(w * _risk_raw(flood_rank=rank))}点以下に抑える" in body
    for rank in (1, 2):
        assert f"{_pt(w * (1.0 - _risk_raw(flood_rank=rank)))}点引く" in body


def test_the_age_article_matches_the_building_scoring():
    """築年の記事の段（何%を掛けるか）が score_building と一致すること。"""
    from src.models import SubjectProperty
    from src.scoring import score_building
    body = guides.by_slug("chikunensu-nannen-made").body
    w = CONFIG["category_weights"]["物件"]
    assert f"100点のうち{w}点が物件の点" in body
    # 木造で、各段の内側と端を通す。端は「以下」側に入る
    for age, pct in ((5, 100), (6, 85), (15, 85), (16, 70), (25, 70),
                     (26, 50), (35, 50), (36, 35), (45, 35), (46, 20)):
        subj = SubjectProperty("chuko_kodate", 30_000_000, "x",
                               build_year=2026 - age, structure="木造")
        raw = score_building(subj, 2026).raw
        assert round(raw * 100) == pct, f"築{age}年 → {raw}"
        assert f"<td>{pct}%</td>" in body, f"{pct}% が記事に無い"


def test_the_cost_article_matches_the_finance_sample():
    """諸費用の記事の金額は、資金計画の見本がいま出している金額と同じであること。

    見本の前提（finance_config.json や見本の入力）を変えると、ここが落ちる。
    そのときは記事の表と本文を直す。
    """
    sample = _client().get("/sample/finance").get_data(as_text=True)
    body = guides.by_slug("chuko-shohiyou-uchiwake").body
    for amount in ("238.56万円", "111.54万円", "64.21万円", "27.5万円",
                   "25.5万円", "2.91万円", "9.22万円", "44.05万円"):
        assert amount in sample, f"見本に {amount} が無い（見本が変わった）"
        assert amount in body, f"記事に {amount} が無い"
    # 割合は記事が自分で書いている数字。計算が合っているかを見る
    assert f"{238.56 / 3180 * 100:.1f}%" == "7.5%"
    assert f"{(238.56 - 64.21) / 3180 * 100:.1f}%" == "5.5%"
    assert "174.35万円" in body


def test_the_contract_articles_name_the_law_they_rely_on():
    """条文が答えになる記事は、条文番号を本文に書く（記憶で書かない約束の裏返し）。"""
    need = {
        "tetsukekin-kaijo": ("第557条", "第39条", "第41条", "第3条の5", "第38条"),
        "keiyaku-futekigou-sekinin": ("562条", "第566条", "572条", "40条",
                                      "消費者契約法8条", "品確法95条"),
        "home-inspection-hitsuyou": ("第15条の7", "第15条の8", "34条の2第1項4号",
                                     "35条1項6号の2", "37条1項2号の2",
                                     "第16条の2の2"),
        "jiyu-sekkei-mansion-kikaku": ("第4条第6項第2号", "第7条", "第33条",
                                       "第36条"),
        "yokoku-koukoku-kakaku-mitei": ("第4条第6項第3号", "第9条第4項",
                                        "施行規則第5条第3項"),
        "shinsui-souteikuiki-kau": ("水防法 第14条", "第16条の4の3第3号の2"),
    }
    for slug, words in need.items():
        body = guides.by_slug(slug).body
        for w in words:
            assert w in body, f"{slug} に「{w}」が無い"


# ---- 2026-10-18 に足した6本 ------------------------------------------------

def test_the_mansion_avoid_article_lists_every_pro_risk():
    """重大なリスクの表は、PROが実際に出すものと同じ顔ぶれであること。"""
    from src.mansion_pro_scoring import mansion_pro_risks
    from src.models import MansionProDetail, MansionSubject
    d = MansionProDetail(long_term_plan="none", major_repair="never",
                         arrears="many", management_form="self",
                         reserve_increase="steep", land_right="leasehold",
                         quake_diagnosis="need")
    subj = MansionSubject(price=30_000_000, address="x", build_year=1995)
    body = guides.by_slug("chuko-mansion-katte-wa-ikenai").body
    risks = mansion_pro_risks(d, subj)
    assert len(risks) == 7
    for r in risks:
        key = r.type.replace("築15年超で", "築15年を超えて").replace(
            "管理費等の", "管理費・修繕積立金の").replace("借地権", "借地権")
        assert key in body or r.type in body, f"{r.type} が表に無い"


def test_the_management_tables_match_the_mansion_pro_scoring():
    from src import mansion_pro_scoring as m
    def word(v):
        return f"{abs(v):.2f}".rstrip("0") + (" 加える" if v > 0 else " 引く")
    jishu = guides.by_slug("jishu-kanri-mansion").body
    for key in ("full", "partial", "self"):
        assert word(m.MANAGEMENT_FORM[key][0]) in jishu, key
    age = guides.by_slug("chuko-mansion-chikunensu").body
    for table in (m.MAJOR_REPAIR, m.LONG_TERM_PLAN):
        for adj, label in table.values():
            assert label in age and word(adj) in age, label


def test_the_mansion_age_article_matches_the_quake_line():
    from src.mansion_scoring import NEW_QUAKE_STANDARD_YEAR
    body = guides.by_slug("chuko-mansion-chikunensu").body
    assert NEW_QUAKE_STANDARD_YEAR == 1982
    assert "1981年築までを旧耐震として扱います" in body
    assert "0.6倍" in body


def test_the_settlement_article_matches_the_proration():
    from src.finance import proration
    body = guides.by_slug("koteishisanzei-seisan").body
    jan = proration("2027-03-01", "0101", 110_000).total
    apr = proration("2027-03-01", "0401", 110_000).total
    assert f"{jan:,}円" in body and f"{apr:,}円" in body
    assert "9.22万円" in _client().get("/sample/finance").get_data(as_text=True)


def test_the_acquisition_tax_article_matches_the_calculation():
    from src.finance import acquisition_tax
    body = guides.by_slug("fudosan-shutokuzei-chuko").body
    items = acquisition_tax(building_assessed=6_000_000, land_assessed=None,
                            floor_area_m2=90, build_year=1983, build_month=6,
                            build_day=1)
    assert items[0].amount == 54_000
    assert "5.4万円" in body
    for word in ("第73条の14第3項", "第73条の24", "附則第11条の2",
                 "附則第11条の5", "第37条の18", "第4項", "第5項"):
        assert word in body, word


def test_the_new_build_article_names_its_statutes():
    body = guides.by_slug("tateuri-kau-mae").body
    for word in ("第95条", "第2条第2項", "第6条", "第11条", "第15条",
                 "第35条第1項第13号", "第7条第5項"):
        assert word in body, word



# ---- 手取り・教育費・生活費・無料診断（2026-10-22）---------------------------
# 数字は src/household.py と finance_config.json から計算した。税率や学費を
# 直したら、記事も焼き直さないとここで落ちる。

def _m1(v):
    return f"{v / 10000:,.1f}万円"


def test_the_take_home_article_matches_the_calculation():
    from src import household as hh
    text = guides.by_slug("tomobataraki-katabataraki-tedori")
    body = text.lead + text.body
    one = hh.household_take_home(10_000_000, 0)
    two = hh.household_take_home(6_000_000, 4_000_000)
    for net in (one.net, two.net):
        assert f"<td>{net / 10000:,.1f}</td></tr>" in body
    assert _m1(two.net - one.net) in body
    assert f"{(two.net - one.net) / 10000:.0f}万円" in text.title
    for a, b in ((8_000_000, 0), (4_000_000, 4_000_000),
                 (6_000_000, 0), (3_000_000, 3_000_000)):
        net = hh.household_take_home(a, b).net
        assert f"<td>{net / 10000:,.1f}</td></tr>" in body, (a, b)


def test_the_net_burden_article_matches_the_bands():
    from src import household as hh
    body = guides.by_slug("hensai-futanritsu-tedori").body
    w = CONFIG["category_weights"]["資金"]
    for upper, raw, _label in hh.NET_BANDS:
        assert f"{upper}%" in body
        assert f"{w * raw:.0f}点" in body
    assert f"{w * hh.NET_LOW:.0f}点" in body
    for inc in (4_000_000, 10_000_000):
        net = hh.household_take_home(inc, 0).net
        assert f"{net / inc * 100:.1f}%" in body, inc


def test_the_education_article_matches_the_plan():
    from src import household as hh
    g = guides.by_slug("kyouikuhi-ichiban-omoi-toshi")
    body = g.lead + g.body
    pn = hh.education_plan([4, 7], "public", "national")
    pp = hh.education_plan([4, 7], "public", "private")
    assert f"{pn.peak.offset}年後" in body
    for v in (pn.peak.net, pp.peak.net, pn.total, pp.total,
              pn.average, pp.average):
        assert _m1(v) in body
    sc = hh._cfg()["education"]["school"]
    for stage in ("elementary", "junior_high", "high"):
        assert f"{sc[stage]['public']:,}円" in body, stage


def test_the_living_cost_article_matches_the_survey_table():
    from src import household as hh
    g = guides.by_slug("loan-kyouikuhi-ato-seikatsuhi")
    body = g.lead + g.body
    for n in (2, 3, 4, 5, 6):
        assert f"<td>{hh.living_cost_monthly(n):,}</td></tr>" in body, n
    assert "第3-1表" in body and "世帯主が60歳未満" in body


def test_the_free_diagnosis_article_matches_the_weights():
    from src.land_scoring import WEIGHTS as land
    body = guides.by_slug("jutaku-kounyu-shindan-muryou").body
    for weights in (CONFIG["category_weights"],
                    CONFIG["mansion_category_weights"], land):
        assert sum(weights.values()) == 100
        for k, v in weights.items():
            assert f"<td>{k}</td><td>{v}点</td>" in body, k
    assert "不動産情報ライブラリ" in body


def test_the_shape_article_matches_the_land_scoring():
    """旗竿地・不整形地・高低差の点数は src/land_scoring.py と同じ（2026-10-23）。"""
    from src import land_scoring as ls
    g = guides.by_slug("hatazaochi-fuseikei-kouteisa")
    body = g.lead + g.body
    f = ls.FLAG_FULL_FRONTAGE_M
    assert f"竿の幅が{f:.0f}m以上" in body and f"{f:.0f}m未満" in g.title + body
    for key in ("flag", "irregular"):
        assert f"<td>{ls.SHAPE_DEDUCT[key]:.0f}点</td>" in body, key
    for key in ("step", "slope", "cliff"):
        assert f"<td>{ls.LEVEL_DEDUCT[key]:.0f}点</td>" in body, key
    half = ls.ROAD_PARTS["接道長さ"] / 2
    assert f"合わせて{ls.SHAPE_DEDUCT['flag'] + half:.0f}点" in body
    assert "施行令3条" in body and "付表6" in body


# ---- 2026-12-24 住宅取得等資金の贈与（令和9年度税制改正大綱） ----------------

def test_the_gift_article_says_the_outline_is_not_law_yet():
    g = guides.by_slug("jutaku-shutoku-shikin-zouyo-hikazei")
    text = g.lead + g.body
    assert "大綱は法律ではありません" in g.lead
    # いまの条文と、大綱の出どころを両方書く
    assert "租税特別措置法第70条の2" in text
    assert "令和8年12月18日 自由民主党・日本維新の会" in text
    # 大綱の数字（本文 p.54）
    for n in ("1,500万円", "1,200万円", "700万円"):
        assert n in text
    # 資金計画は贈与税を計算していない。計算しているように書かない
    assert "贈与税と、この特例の要件は計算していません" in text


def test_the_guide_index_folds_each_topic():
    h = _client().get("/guide").get_data(as_text=True)
    assert "新しい記事" in h
    # 閉じていてもリンクはHTMLにある（巡回が辿れる）
    assert "<details class=\"topic\" open" not in h
    assert h.count("<summary>") == len(guides.TOPICS)
