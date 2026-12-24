# -*- coding: utf-8 -*-
"""簡易Web診断アプリ。

ブラウザのフォームに入力→エンジン(run_pipeline)で診断→結果を表示。
実データ(reinfolib/GSI)を使うため、ユーザーのPC上で起動して
http://127.0.0.1:5000 を開いて使う。金額は万円で入力。
"""
import os
import sys
import base64
import datetime
import time
import json
import html
import re
import secrets
import threading
import urllib.parse
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from flask import (Flask, request, render_template_string,  # noqa: E402
                   session, redirect, g)
from src import db, accounts, saved, mailer, billing  # noqa: E402
from src import metrics  # noqa: E402
from src import icons  # noqa: E402
from markupsafe import Markup  # noqa: E402
from src import observations  # noqa: E402

_w = mailer.warn_if_shared_sender()
if _w:
    print(_w)
from src.models import (SubjectProperty, MansionSubject,  # noqa: E402
                        LandSubject)
from src.pipeline import (run_pipeline, run_mansion_pipeline,  # noqa: E402
                          run_land_pipeline)
from src.extract import parse_listing_text, extract_from_url  # noqa: E402
from src.citycode import CityCodeResolver  # noqa: E402
from src.geocoding import MISMATCH  # noqa: E402
from src import structure as structure_mod  # noqa: E402
from src import guides  # noqa: E402
from src import disclosure  # noqa: E402

_RESOLVER = None


def _resolver():
    global _RESOLVER
    if _RESOLVER is None:
        cache = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "citycode_cache.json")
        _RESOLVER = CityCodeResolver(os.environ.get("REINFOLIB_KEY"), cache)
    return _RESOLVER

def _load_dotenv():
    """プロジェクト直下の .env をローカル起動時だけ読む。

    本番（Render）は環境変数がダッシュボードから入るので .env は無く、
    その場合はなにもしない。既に環境変数がある場合はそちらを優先する。
    キーが無いまま起動すると、取引の取得もハザードも静かにスキップされ、
    「類似成約が不足」「防災未取得」に見えてしまうため、ここで読んでおく。
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    import io as _io
    for line in _io.open(path, encoding="utf-8-sig"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _resolve_city(address):
    """住所 → (市区町村コード, 市区町村名, 町名)。

    都道府県が書かれていないと市区町村コードが決まらず、取引データを
    1件も取れない。手入力では省かれやすいので、そのときだけ
    地理院のジオコーダに住所を正規化させ、都道府県だけを補う。

    正規化した住所をそのまま使わないのは、町名が「城山四丁目」のように
    丁目付きになり、成約データ側の町名「城山」と一致しなくなるため。
    補うのは都道府県だけにして、市区町村名と町名は元の住所から取る。
    """
    address = (address or "").strip()
    if not address:
        return None, None, None
    code, name, dist = _resolver().resolve_from_address(address)
    if code:
        return code, name, dist
    try:
        from src.geocoding import make_geocoder
        from src.citycode import detect_prefecture
        g = make_geocoder(os.environ.get("GOOGLE_KEY")).geocode(address)
        pref = detect_prefecture(g.address_normalized or "")
    except Exception:
        return None, None, None
    if not pref:
        return None, None, None
    return _resolver().resolve_from_address(address, pref_hint=pref)


_load_dotenv()

app = Flask(__name__)

# セッションはサーバに持たず、署名つきCookieだけで完結させる。
# Renderの無料プランは永続ディスクを持てないので、サーバ側にセッションを
# 置く方式は最初から採れない。
#
# SECRET_KEY は本番では必ず環境変数で固定すること。起動のたびに変わると、
# 再デプロイやスリープ復帰のたびに全員がログアウトされる。
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax",
                  # RENDER は Render が全サービスに自動で入れる（値は "true"）。
                  # 本番(https)だけ Secure を立てる。ローカルはhttpなので外す。
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")))

if db.enabled():
    # テーブル作成は起動時に1回。CREATE TABLE IF NOT EXISTS なので何度でも安全。
    # ここで落ちても診断そのものは動かしたいので、握って警告に留める。
    if not os.environ.get("SECRET_KEY"):
        # 起動のたびに鍵が変わると、再デプロイのたびに全員ログアウトになる。
        # 気づきにくい割に影響が大きいので、起動時に必ず知らせる。
        print("[warn] SECRET_KEY が未設定です。起動するたびに全員ログアウトされます。")
    try:
        db.init_schema()
    except Exception as e:          # pragma: no cover - 接続先依存
        print(f"[warn] DBに接続できませんでした（アカウント機能は無効）: {e}")


# 構造の選択肢は複数のフォームで使う。render_template_string の呼び出しは
# 9か所あるので、その都度渡さずテンプレート全体から見えるようにしておく。
app.jinja_env.globals["structures"] = structure_mod.CHOICES
# 線画アイコン（src/icons.py）。採点の区分名や行き先から引く。
app.jinja_env.globals["icon"] = icons.icon
app.jinja_env.globals["cat_icon"] = icons.for_category


# 正とするホスト名（例：home-index.jp）。未設定なら転送しない。
CANONICAL_HOST = (os.environ.get("CANONICAL_HOST") or "").strip().lower()


@app.before_request
def _force_canonical_host():
    """独自ドメイン以外で開かれたら、そちらへ転送する。

    転送するのは GET と HEAD だけにしておく。POST を301で転送すると
    メソッドが GET に変わる実装があり、フォームの送信内容が消える。
    誤ったホストへのPOSTはそのまま処理させたほうが害がない。

    /healthz は転送しない。UptimeRobot は onrender.com を叩いて
    サービスを起こしているので、ここを転送すると監視の意味が薄れる。
    """
    if not CANONICAL_HOST or request.method not in ("GET", "HEAD"):
        return None
    host = (request.host or "").split(":")[0].lower()
    if not host or host == CANONICAL_HOST:
        return None
    # /healthz は転送しない。UptimeRobot は onrender.com を叩いて
    # サービスを起こしているので、転送すると監視の意味が薄れる。
    #
    # /.well-known/ も転送しない。証明書の更新（ACMEのHTTP-01）は、
    # 検証したいホスト名でこのパスを読みに来る。別のホストへ飛ばすと
    # www 側の更新が通らず、90日後に証明書が切れる。
    if request.path == "/healthz" or request.path.startswith("/.well-known/"):
        return None
    url = f"https://{CANONICAL_HOST}{request.path}"
    if request.query_string:
        url += "?" + request.query_string.decode("utf-8", "ignore")
    return redirect(url, 301)


def accounts_on() -> bool:
    """アカウント機能を出してよいか。DATABASE_URL が無ければ丸ごと隠す。"""
    return db.enabled()


def current_user():
    """ログイン中の利用者。未ログイン・退会済みなら None。"""
    if not accounts_on():
        return None
    uid = session.get("uid")
    if not uid:
        return None
    try:
        u = accounts.get_user(uid)
    except Exception:               # pragma: no cover - 接続先依存
        return None
    if not u:
        session.pop("uid", None)
    return u

# ブランド：HOME INDEX（シンボル＝家×棒グラフ / モノクロ #111111・#E5E5E5）
# 欧文は Jost（Futura系ジオメトリックサンセリフ）。未読込環境では端末フォントへ退避。
FONT_LINK = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
             '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
             '<link href="https://fonts.googleapis.com/css2?family=Jost:wght@300;700'
             # 点数と配点だけ等幅にする。欧文のみなので数十KBで済む
             # （日本語の書体を足すと、同じ画面で600KBを超える）。
             '&family=IBM+Plex+Mono:wght@500'
             '&display=swap" rel="stylesheet">')

# LPだけは本文と見出しに Zen Kaku Gothic New、大見出しに明朝
# （Zen Old Mincho）、数値に IBM Plex Mono を使う。
# 欧文ワードマークのJostは共通。
# 太さは、実際に使っているものだけ並べる。日本語の書体は1つの太さで
# 100個以上の塊に分かれていて、宣言するだけで @font-face の定義が増え、
# CSSが膨らむ。ブラウザで document.fonts を数えたところ、
# Zen Kaku の500・Zen Old Mincho の700・Noto Sans JP の500 は
# 一度も使われていなかった。
# あわせて、本文と見出しで和文ゴシックを2つ持っていたのを Zen Kaku に
# 寄せ、Noto Sans JP をやめた。本文の文字は結局どれかの書体が背負うので、
# フォント本体の量はほぼ変わらない。減るのは @font-face の定義と、
# 書体の混ざりぐあい。
LP_FONT_LINK = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
                '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
                '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?'
                'family=Jost:wght@300;700'
                '&family=Zen+Kaku+Gothic+New:wght@400;700;900'
                '&family=Zen+Old+Mincho:wght@600'
                '&family=IBM+Plex+Mono:wght@400;500'
                '&display=swap">')

# タブとホーム画面のアイコン（全ページ共通）。画像は tools/make_images.py で焼く。
ICON_LINKS = ('<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">'
              '<link rel="apple-touch-icon" href="/static/icon-180.png">')


def symbol(uid, cls="hi-sym"):
    """HOME INDEX シンボル（単色・currentColor）。uid は clipPath の重複回避用。"""
    return (f'<svg class="{cls}" viewBox="0 0 120 120" aria-hidden="true">'
            f'<defs><clipPath id="c{uid}">'
            '<path d="M60 5 108 48 108 112 12 112 12 48Z"/></clipPath></defs>'
            f'<g clip-path="url(#c{uid})">'
            '<g stroke="currentColor" stroke-width="2.2" fill="none">'
            '<path d="M28 0V112M44 0V112M60 0V112M76 0V112M92 0V112"/>'
            '<path d="M0 16H120M0 32H120M0 48H120M0 64H120M0 80H120M0 96H120"/></g>'
            '<g fill="currentColor"><rect x="12" y="104" width="96" height="8"/>'
            '<rect x="18" y="92" width="9" height="12"/>'
            '<rect x="33" y="84" width="9" height="20"/>'
            '<rect x="48" y="74" width="9" height="30"/>'
            '<rect x="63" y="67" width="9" height="37"/>'
            '<rect x="78" y="88" width="9" height="16"/>'
            '<rect x="93" y="80" width="9" height="24"/></g></g>'
            '<path d="M60 5 108 48 108 112 12 112 12 48Z" fill="none"'
            ' stroke="currentColor" stroke-width="7" stroke-linejoin="miter"/></svg>')


def symbol_small(cls="hi-sym"):
    """小サイズ用の簡略シンボル。格子を省き、28px以下でも潰れない。"""
    return (f'<svg class="{cls}" viewBox="0 0 120 120" aria-hidden="true">'
            '<path d="M60 5 108 48 108 112 12 112 12 48Z" fill="none"'
            ' stroke="currentColor" stroke-width="9" stroke-linejoin="miter"/>'
            '<g fill="currentColor"><rect x="12" y="100" width="96" height="12"/>'
            '<rect x="30" y="84" width="12" height="16"/>'
            '<rect x="48" y="72" width="12" height="28"/>'
            '<rect x="66" y="62" width="12" height="38"/>'
            '<rect x="84" y="78" width="12" height="22"/></g></svg>')


WORDMARK = '<span class="hi-wm"><b>HOME</b> <i>INDEX</i></span>'

# ---- 診断ページの冒頭（2026-11-08）---------------------------------------
# 説明の文が2段落ずらっと並び、別の診断へのリンクも文中に埋もれていた。
# 種類の切り替えはタブに、迷いどころは3つの要点に、必須項目は小札に分ける。
# 書いてあることは前の文と同じで、足したことは無い。
_INTRO = {
    "buy": dict(
        tag="戸建の購入診断", title="戸建を100点で採点",
        sub="住まい選びで迷う点を公的データから集め、ルール計算で100点に換算します。",
        feats=[("yen", "価格", "この価格は妥当か"),
               ("shield", "災害", "災害リスクはないか"),
               ("wallet", "返済", "無理なく返せるか")],
        need=[("pin", "必須は所在地と売出価格だけ"), ("yen", "金額は万円"),
              ("check", "足すほど点が確かに")]),
    "mansion": dict(
        tag="マンションの購入診断", title="マンションを100点で採点",
        sub="近隣のマンションの成約事例から、専有面積あたりの単価を出して100点に換算します。",
        feats=[("yen", "価格", "この価格は妥当か"),
               ("trend", "資産性", "資産価値は保てるか"),
               ("wallet", "返済", "無理なく返せるか")],
        need=[("pin", "所在地・売出価格・専有面積の3つで診断できます"),
              ("yen", "金額は万円（管理費・修繕積立金は円）"),
              ("check", "足すほど点が確かに")]),
    "land": dict(
        tag="土地の診断（注文住宅）", title="この土地に、どんな家が建つか",
        sub="注文住宅を建てる土地を100点で採点します。",
        feats=[("ruler", "建てられる家", "建ぺい率・容積率・前面道路から延床の上限"),
               ("yen", "価格", "近隣の土地の成約事例から㎡単価の分布"),
               ("wallet", "総額", "建物の予算を足すと月々の返済まで")],
        need=[("pin", "所在地・価格・敷地面積の3つで診断できます"), ("yen", "金額は万円"),
              ("check", "足すほど点が確かに")]),
}
# PROの4画面。文面は各画面の前の説明文から取った。
_INTRO.update({
    "pro_buy": dict(
        tag="PRO　戸建の詳細診断", title="戸建を、詳しく採点",
        sub="無料診断で「未確認」として点数に入れていなかったことを、あなたの回答で埋めます。",
        feats=[("help", "未確認を埋める", "建物の状態やリフォームを回答"),
               ("shield", "評価とリスク", "回答は物件評価とリスクにだけ反映"),
               ("doc", "契約の前に", "仲介業者に聞くこと・重説の見る欄")],
        need=[("check", "分からない項目は「未確認」のままで可"),
              ("yen", "価格の推定は無料診断と同じ計算")]),
    "pro_mansion": dict(
        tag="PRO　マンションの詳細診断", title="マンションを、詳しく採点",
        sub="分かる範囲で答えるほど、診断の確かさが上がります。",
        feats=[("people", "管理", "修繕・積立金・滞納などを回答"),
               ("trend", "資産性とリスク", "回答は管理・資産性・リスクにだけ反映"),
               ("doc", "契約の前に", "仲介業者に聞くこと・重説の見る欄")],
        need=[("check", "分からない項目は「未確認」のままで可"),
              ("yen", "価格の推定は無料診断と同じ計算")]),
    "pro_land": dict(
        tag="PRO　土地診断（注文住宅）", title="注文住宅の、お金の流れまで",
        sub="無料診断に、注文住宅の資金の流れを足します。",
        feats=[("wallet", "つなぎ融資", "土地の決済から完成までの利息"),
               ("clock", "いつ・いくら", "手元から出ていく時系列"),
               ("yen", "総額", "土地と建物の積み上げ")],
        need=[("clock", "決済日と完成予定日から計算"),
              ("check", "手付金など、融資の前に払う現金も並べる")]),
    "pro_finance": dict(
        tag="PRO　詳細な資金計画", title="買うときのお金を試算",
        sub="公的な税率と料率にもとづいて試算します。物件の価格を評価するものではありません。",
        feats=[("yen", "諸費用", "購入にかかる費用の内訳"),
               ("trend", "金利が上がったら", "そのときの返済額"),
               ("wallet", "繰上返済・控除", "繰上返済の効果と住宅ローン控除の見込み")],
        need=[("yen", "金額はすべて万円"), ("doc", "結果はPDFで持ち出せる")]),
})
_PRO_KINDS = [("pro_buy", "/pro/diagnose", "house", "戸建"),
              ("pro_mansion", "/pro/mansion", "building", "マンション"),
              ("pro_land", "/pro/land", "land", "土地"),
              ("pro_finance", "/pro/finance", "wallet", "資金計画")]
_KINDS = [("buy", "/buy", "house", "戸建"), ("mansion", "/mansion", "building", "マンション"),
          ("land", "/land", "land", "土地")]

INTRO_CSS = (
    '.kinds{display:flex;gap:4px;padding:4px;background:#fff;border-radius:14px;'
    'border:1px solid rgba(15,23,42,.06);margin:2px 0 20px;'
    'box-shadow:0 8px 24px -18px rgba(15,23,42,.2)}'
    '.kinds a{flex:1;display:flex;align-items:center;justify-content:center;gap:6px;'
    'padding:7px 4px;border-radius:10px;font-size:13.5px;font-weight:700;color:#5f6773;'
    'text-decoration:none;white-space:nowrap}'
    '.kinds a .icb{width:1.75em;height:1.75em;color:#14395C}'
    '.kinds a.on{background:#14395C;color:#fff}'
    '.kinds a.on .icb{color:#fff;background:rgba(255,255,255,.16)}'
    '.kinds.k4 a{flex-direction:column;gap:3px;padding:7px 2px;font-size:11.5px}'
    '.kinds.k4 a .icb{width:1.9em;height:1.9em;font-size:12px}'
    '.dhero .tag{display:inline-flex;align-items:center;padding:4px 11px;border-radius:999px;'
    'font-size:11.5px;font-weight:700;letter-spacing:.06em;color:#14395C;'
    'border:1px solid rgba(20,57,92,.22);background:rgba(20,57,92,.05)}'
    '.dhero h1{font-size:23px;line-height:1.35;margin:12px 0 6px;letter-spacing:.01em;'
    'text-wrap:balance}'
    '.dhero .dsub{color:#5f6773;font-size:14.5px;line-height:1.75;margin:0 0 16px}'
    '.dfeat{display:grid;grid-template-columns:repeat(3,1fr);gap:8px}'
    '.dfeat div{background:#fff;border:1px solid rgba(15,23,42,.06);border-radius:14px;'
    'padding:12px 10px;display:flex;flex-direction:column;gap:6px;'
    'box-shadow:0 8px 24px -18px rgba(15,23,42,.2)}'
    '.dfeat .icb{color:#14395C;width:2.1em;height:2.1em}'
    '.dfeat b{font-size:14px;line-height:1.3}'
    '.dfeat span{font-size:11.5px;color:#6b7480;line-height:1.55}'
    '.dneed{display:flex;flex-wrap:wrap;gap:6px;list-style:none;padding:0;margin:14px 0 4px}'
    '.dneed li{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:#374151;'
    'background:#fff;border:1px solid #e3e7ec;border-radius:999px;padding:4px 11px 4px 5px}'
    '.dneed .icb{width:1.6em;height:1.6em;color:#14395C}'
    '.dneed a{color:inherit}'
    # 結果画面のPROの案内：この物件の未確認の項目と、料金の札（2026-11-16）
    '.unk{list-style:none;padding:0;margin:8px 0 12px;display:grid;gap:6px}'
    '.unk li{display:flex;justify-content:space-between;align-items:center;gap:8px;'
    'background:#fafbfc;border:1px solid #eef1f4;border-radius:10px;padding:9px 12px;'
    'font-size:14px;line-height:1.5}'
    '.unk li span{flex:0 0 auto;font-size:11.5px;font-weight:700;color:#9a3412;'
    'background:#fff1e6;border-radius:999px;padding:2px 9px}'
    '.pbox{margin:14px 0 4px;padding:12px 14px;border-radius:14px;'
    'background:rgba(20,57,92,.05);border:1px solid rgba(20,57,92,.15)}'
    '.pbox .pl{display:flex;flex-wrap:wrap;gap:6px;align-items:center}'
    '.pbox .pl b{font-size:16px;margin-right:4px}'
    '.pbox .pl span{font-size:12px;font-weight:700;color:#14395C;background:#fff;'
    'border:1px solid rgba(20,57,92,.18);border-radius:999px;padding:3px 9px}'
    '.pbox p{margin:8px 0 0;font-size:13px;line-height:1.7}'
    '.ctab{display:block;width:100%;margin:12px 0 0;padding:14px 12px;border:0;'
    'border-radius:999px;background:#14395C;color:#fff;font-size:15px;font-weight:700;'
    'font-family:inherit;cursor:pointer;box-shadow:0 10px 24px -14px rgba(20,57,92,.6)}'
    # 機能のカード（/pro・/plan）。アイコンの枠＋見出し＋本文＋丸い札のリンク
    '.fcards{display:grid;gap:10px;margin:14px 0}'
    '@media (min-width:640px){.fcards.c2{grid-template-columns:1fr 1fr}}'
    '.fcard{background:#fff;border:1px solid rgba(15,23,42,.07);border-radius:16px;'
    'padding:16px;box-shadow:0 8px 24px -18px rgba(15,23,42,.2)}'
    '.fcard .fh{display:flex;align-items:center;gap:10px;margin:0 0 6px;'
    'font-weight:700;font-size:15.5px;line-height:1.4;color:#14395C}'
    '.fcard .fh .icb{font-size:15px}'
    '.fcard p{margin:0;font-size:14px;line-height:1.8;color:#374151}'
    '.fcard p+p{margin-top:6px}'
    '.facts{display:flex;flex-wrap:wrap;gap:6px;margin-top:10px}'
    '.facts a{display:inline-flex;align-items:center;gap:4px;font-size:13px;'
    'font-weight:700;color:#14395C;background:rgba(20,57,92,.06);'
    'border:1px solid rgba(20,57,92,.18);border-radius:999px;padding:6px 12px;'
    'text-decoration:none}'
    # 料金の箱（/plan）
    '.pricebox{background:#fff;border:1px solid rgba(20,57,92,.18);border-radius:18px;'
    'padding:18px;margin-top:14px;box-shadow:0 10px 28px -20px rgba(20,57,92,.35)}'
    '.pricebox .pl{display:inline-flex;font-size:11.5px;font-weight:700;color:#14395C;'
    'letter-spacing:.08em;border:1px solid rgba(20,57,92,.22);background:rgba(20,57,92,.05);'
    'border-radius:999px;padding:3px 10px}'
    '.pricebox .pv{font-size:24px;font-weight:800;margin:8px 0 4px;letter-spacing:.01em}'
    '.pricebox .pt{margin:10px 0 0;font-size:13.5px;line-height:1.85;color:#4b5563}'
    '.pricebox .btn{margin-top:14px}')


def diag_intro(kind: str, extra=None):
    """診断ページの冒頭。種類のタブ・見出し・3つの要点・必須項目の小札。"""
    c = _INTRO[kind]
    on = ' class="on" aria-current="page"'
    kinds = _PRO_KINDS if kind.startswith("pro_") else _KINDS
    tabs = "".join(
        f'<a href="{href}"{on if k == kind else ""}>{icons.icon(ic)}{label}</a>'
        for k, href, ic, label in kinds)
    feats = "".join(f'<div>{icons.icon(ic)}<b>{t}</b><span>{d}</span></div>'
                    for ic, t, d in c["feats"])
    need = "".join(f'<li>{icons.icon(ic)}{t}</li>' for ic, t in c["need"])
    if extra:
        need += f'<li>{icons.icon("arrow")}{extra}</li>'
    return Markup(
        f'<nav class="kinds{" k4" if len(kinds) == 4 else ""}" aria-label="診断の種類">'
        f'{tabs}</nav>'
        f'<header class="dhero"><span class="tag">{c["tag"]}</span>'
        f'<h1>{c["title"]}</h1><p class="dsub">{c["sub"]}</p>'
        f'<div class="dfeat">{feats}</div><ul class="dneed">{need}</ul></header>')


app.jinja_env.globals["diag_intro"] = diag_intro
# 提携の不動産会社への相談窓口（2026-11-20）。結果の点数の説明より下に出す。
# 提携先が設定されていない、または対応地域の外なら空になる。
from src import referral as referral_mod
app.jinja_env.globals["referral_block"] = lambda a, k="buy": Markup(
    referral_mod.result_block(a, k))
# HOME INDEX 住まいのサービス（広告）への小さな導線。広告のリンクが無ければ空。
from src import group as group_mod
app.jinja_env.globals["group_bridge"] = lambda place: Markup(group_mod.bridge(place))


# ---- スマホの下のタブバー（2026-11-08）----------------------------------
# どこにいても、次に行ける場所が画面の下に見えているようにする。PCでは
# 出さない（上のバーとメニューで足りる）。結果画面のように下に専用の
# ボタン（.dock）がある画面では、そちらを優先して隠す。
# どのタブにいるかは、URLの先頭で決める。テンプレートは起動時に焼くので、
# 印は画面側のスクリプトで付ける。
TABS = [("/", "home", "ホーム", "^/$"),
        ("/buy", "search", "診断",
         "^/(buy|mansion|land|diagnose|mansion_diagnose|land_diagnose|sample|copy-guide)"),
        ("/guide", "book", "解説", "^/guide"),
        ("/mypage", "bookmark", "保存", "^/(mypage|saved|compare|login)"),
        ("/pro", "sparkle", "PRO", "^/(pro|plan)")]

TABBAR_CSS = (
    '.tabbar{display:none}'
    '@media (max-width:760px){'
    '.tabbar{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:40;'
    'background:rgba(255,255,255,.96);-webkit-backdrop-filter:saturate(1.6) blur(12px);'
    'backdrop-filter:saturate(1.6) blur(12px);border-top:1px solid #e6e9ee;'
    'padding:6px 4px calc(6px + env(safe-area-inset-bottom))}'
    '.tabbar a{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;'
    'font-size:10.5px;font-weight:700;color:#6b7480;text-decoration:none;'
    'letter-spacing:.02em;font-family:inherit}'
    '.tabbar .icb{font-size:13px;width:2.3em;height:2.1em;border-radius:.7em;'
    'color:#6b7480;background:transparent}'
    '.tabbar a.on{color:#14395C}'
    '.tabbar a.on .icb{color:#14395C;background:rgba(20,57,92,.1)}'
    'body{padding-bottom:calc(72px + env(safe-area-inset-bottom))}'
    'body:has(.dock) .tabbar{display:none}'
    '}'
    '@media print{.tabbar{display:none}}')


BRAND_CSS = (
    # --- ワードマーク ---
    '.hi-wm{font-family:Jost,"Century Gothic",Futura,"Avenir Next",'
    '"Helvetica Neue",Arial,sans-serif;letter-spacing:.16em;white-space:nowrap;'
    'line-height:1;font-size:16px;color:#111}'
    '.hi-wm b{font-weight:700}.hi-wm i{font-style:normal;font-weight:300}'
    # --- 固定ヘッダーバー ---
    '.hi-bar{position:sticky;top:0;z-index:50;background:#fff;'
    'border-bottom:1px solid #e5e5e5}'
    '.hi-bar-in{max-width:760px;margin:0 auto;padding:10px 16px;display:flex;'
    'align-items:center;justify-content:space-between;gap:12px}'
    '.hi-lock{display:flex;align-items:center;gap:9px;text-decoration:none;color:#111}'
    '.hi-sym{width:28px;height:28px;flex:0 0 auto}'
    '.chip{font-size:10.5px;font-weight:700;letter-spacing:.06em;color:#111;'
    'background:#e5e5e5;border-radius:999px;padding:3px 9px;white-space:nowrap;'
    'max-width:42vw;overflow:hidden;text-overflow:ellipsis}'
    # --- 三本線メニュー ---
    '.hi-right{display:flex;align-items:center;gap:10px}'
    # 各ページの汎用 button 指定（min-height:50px 等）を打ち消してから組み立てる
    '.hi-burger{width:26px;min-width:26px;height:28px;min-height:28px;'
    'padding:7px 4px;margin:0;background:none;border:0;border-radius:0;'
    'flex:0 0 auto;cursor:pointer;display:flex;flex-direction:column;'
    'justify-content:space-between}'
    '.hi-burger span{display:block;height:2px;background:#111;border-radius:2px;'
    'transition:transform .18s ease,opacity .18s ease}'
    '.hi-burger.is-open span:nth-child(1){transform:translateY(6px) rotate(45deg)}'
    '.hi-burger.is-open span:nth-child(2){opacity:0}'
    '.hi-burger.is-open span:nth-child(3){transform:translateY(-6px) rotate(-45deg)}'
    '.hi-menu{max-width:760px;margin:0 auto;padding:4px 16px 10px;'
    'display:flex;flex-direction:column;border-top:1px solid #e5e5e5}'
    # hidden属性を効かせる。指定しないと上の display:flex に負けて開いたままになる
    '.hi-menu[hidden]{display:none}'
    '.hi-menu a{display:flex;align-items:center;gap:11px;padding:11px 2px;'
    'font-size:14px;color:#111;text-decoration:none;border-bottom:1px solid #f0f0f0}'
    '.hi-menu a .icb{color:#14395C}'
    + icons.CSS + INTRO_CSS + TABBAR_CSS +
    '.hi-menu a:last-child{border-bottom:0}'
    '.hi-menu a:hover{color:#5f6773}'
    # --- 結果画像用の小ロックアップ ---
    '.hi-lock-sm{margin-bottom:10px}'
    '.hi-lock-sm .hi-sym{width:22px;height:22px}'
    '.hi-lock-sm .hi-wm{font-size:13px}')


# PRO（/pro/diagnose・/pro/mansion・/pro/finance）はここに入れない。
# ログインも課金もまだ噛ませていないので、メニューに常設すると課金前提の
# 機能を誰にでも開いたままにすることになる。無料診断を終えた人にだけ、
# 結果画面の導線から案内する。課金の仕組みが入ったら戻す。
# 診断の3つは必ずこの順で、必ず続けて並べる。番号で差し込む書き方をして
# いたため、土地を足したときに /plan と /mypage が戸建・マンションと土地の
# 間に割り込んで、並びが崩れた。グループで持てば、診断を増やしても崩れない。
DIAGNOSIS_ITEMS = [("/buy", "購入診断（戸建）"),
                   ("/mansion", "購入診断（マンション）"),
                   ("/land", "土地診断（注文住宅）")]

MENU_ITEMS = ([("/", "トップ")] + DIAGNOSIS_ITEMS
              + [("/terms", "利用規約"),
                 ("/privacy", "プライバシーポリシー")])

if db.enabled():
    # 料金表（/plan）は、無料とPROの違いを並べた唯一のページ。ここに入れるまで、
    # マイページとPROロック画面からしか辿り着けなかった。つまり「まだ払って
    # いない人」には見えないところに、払う理由が置かれていた。
    # ラベルを「料金」にしないのは、違いを知りたい人は料金を探さないため。
    # 未ログインでマイページを開けばログイン画面に回るので、1項目で足りる。
    _at = 1 + len(DIAGNOSIS_ITEMS)      # 診断3つのすぐ下
    MENU_ITEMS[_at:_at] = [("/plan", "無料とPROのちがい"),
                           ("/mypage", "マイページ")]


# ---- 会員にだけ見せるリンク -------------------------------------------
# メニューもフッターも、起動時にテンプレートへ文字列として焼き込んでいる。
# そのままでは人によって変えられないので、印だけ焼いておき、HTMLを返す
# 直前に差し替える（_show_pro_links）。
#
# 印は非会員のページにもHTMLコメントとして残るが、見えないし害もない。
# 16か所のテンプレートを毎リクエスト組み立て直すより、こちらが安い。
_PRO_MENU_MARK = "<!--HI_PRO_MENU-->"
_PRO_MENU_HTML = "".join(
    f'<a href="{h}">{icons.for_path(h)}{t}</a>' for h, t in (
        ("/pro/diagnose", "PRO　購入診断（戸建）"),
        ("/pro/mansion", "PRO　購入診断（マンション）"),
        ("/pro/land", "PRO　土地診断（注文住宅）"),
        ("/pro/finance", "PRO　詳細な資金計画")))


def _menu_links() -> str:
    """メニューのリンク。無料の診断のすぐ下に、会員用の印を挟む。

    末尾に置くと利用規約より下になって埋もれる。診断の並びの直後が、
    探しに来た人の目が行く場所。
    """
    last_diagnosis = DIAGNOSIS_ITEMS[-1][0] if DIAGNOSIS_ITEMS else None
    out = []
    for href, label in MENU_ITEMS:
        out.append(f'<a href="{href}">{icons.for_path(href)}{label}</a>')
        if href == last_diagnosis:
            out.append(_PRO_MENU_MARK)
    if _PRO_MENU_MARK not in out:   # 診断を消しても印は必ず残す
        out.append(_PRO_MENU_MARK)
    return "".join(out)


def lp_menu_links():
    """LPのメニュー。MENU_ITEMS から作る。

    以前ここに直接リンクを書いていたため、メニューにページを足しても
    LPだけ反映されないことがあった（PROの2ページが載っていなかった）。
    同じ取りこぼしを繰り返さないよう、他のページと同じ一覧から組み立てる。
    """
    # ここで名前を差し替えたページは、LPのメニューだけ他のページと違う名前に
    # なる。戸建とマンションは最初の一手なので目立たせているが、増やすたびに
    # 「どのページの話か分からない」メニューになるので、これ以上は足さない。
    # 土地は本文のボタンで誘導し、メニューでは他ページと同じ名前にしている。
    labels = {"/buy": "無料で診断する（戸建）",
              "/mansion": "無料で診断する（マンション）"}
    out = []
    for href, label in MENU_ITEMS:
        if href == "/":
            continue          # LP自身への導線は要らない
        cls = ' class="is-cta"' if href in labels else ""
        out.append(f'    <a{cls} href="{href}">{icons.for_path(href)}'
                   f'{labels.get(href, label)}</a>')
    return "\n".join(out)

def tab_bar() -> str:
    links = "".join(
        f'<a href="{href}" data-m="{m}">{icons.icon(ic)}<span>{label}</span></a>'
        for href, ic, label, m in TABS)
    return ('<nav class="tabbar" aria-label="主な画面">' + links + '</nav>'
            '<script>(function(){var p=location.pathname;'
            'Array.prototype.forEach.call(document.querySelectorAll(".tabbar a"),function(a){'
            'if(new RegExp(a.getAttribute("data-m")).test(p)){a.classList.add("on");'
            'a.setAttribute("aria-current","page");}});})();</script>')


def brand_bar(chip="購入診断"):
    """ページ最上部の固定ヘッダーバー（全ページ共通）。

    右端の三本線からページを切り替えられる。開閉のスクリプトはバー自身に
    同梱しているので、テンプレート側で用意する必要はない。
    """
    links = _menu_links()
    return ('<div class="hi-bar"><div class="hi-bar-in">'
            f'<a class="hi-lock" href="/">{symbol_small()}{WORDMARK}</a>'
            '<div class="hi-right">'
            f'<span class="chip">{chip}</span>'
            '<button type="button" class="hi-burger" id="hiBurger"'
            ' aria-label="メニューを開く" aria-expanded="false" aria-controls="hiMenu">'
            '<span></span><span></span><span></span></button>'
            '</div></div>'
            f'<nav class="hi-menu" id="hiMenu" hidden>{links}</nav>'
            '</div>'
            '<script>(function(){'
            'var b=document.getElementById("hiBurger"),m=document.getElementById("hiMenu");'
            'if(!b||!m)return;'
            'function set(open){m.hidden=!open;b.setAttribute("aria-expanded",open?"true":"false");'
            'b.setAttribute("aria-label",open?"メニューを閉じる":"メニューを開く");'
            'b.classList.toggle("is-open",open);}'
            # 三本線：押すたびに開閉を切り替える
            'b.addEventListener("click",function(e){e.preventDefault();e.stopPropagation();'
            'set(m.hidden);});'
            # メニュー内のリンク：押したら閉じる（同じページを選んだときも閉じる）
            'Array.prototype.forEach.call(m.querySelectorAll("a"),function(a){'
            'a.addEventListener("click",function(){set(false);});});'
            # メニューの外側をクリックしても閉じる
            'document.addEventListener("click",function(e){'
            'if(!m.hidden&&!m.contains(e.target)&&!b.contains(e.target))set(false);});'
            'document.addEventListener("keydown",function(e){'
            'if(e.key==="Escape"&&!m.hidden)set(false);});'
            '})();</script>' + tab_bar())


def brand_lockup(uid="lock"):
    """カード内に置く小さいロックアップ（保存画像・規約ページ用）。"""
    return f'<div class="hi-lock hi-lock-sm">{symbol_small()}{WORDMARK}</div>'


# 運営者情報（Renderの環境変数で設定可能。未設定は仮表示）
# 氏名だけを入れること。屋号や肩書き（「HOME INDEX 運営責任者 …」など）を
# 混ぜると、特商法の「運営責任者」欄で二重になり、構造化データの
# Person.name も肩書き込みになって、誰が書いたかの信号として働かなくなる。
# 屋号との併記は、表示する側（特商法の販売事業者欄）で組み立てている。
OPERATOR = os.environ.get("OPERATOR_NAME", "〔運営者名〕")


def operator_named() -> bool:
    """運営者の氏名が実名で入っているか。

    仮の値（〔運営者名〕）のまま運営者ページを出すと、
    誰が作ったかを示すどころか逆効果になる。揃うまで出さない。
    """
    return bool(OPERATOR) and not OPERATOR.startswith("〔")


def _about_link() -> str:
    if not operator_named():
        return ""
    return ('<a href="/about" style="color:#111">運営者について</a>'
            '　・　')
CONTACT = os.environ.get("CONTACT_EMAIL", "〔連絡先メール〕")
# 特定商取引法に基づく表記に要る項目。氏名・住所・電話番号は省略できない
# （請求があれば開示する、という省略規定の対象外）。
OPERATOR_ADDRESS = os.environ.get("OPERATOR_ADDRESS", "")
OPERATOR_TEL = os.environ.get("OPERATOR_TEL", "")

# ---- 課金 -----------------------------------------------------------------
# BILLING_ENABLED が立つまでプランの申込の画面は出さない。
# 立てるのは、特定商取引法に基づく表記が実名・実住所で出せるようになり、
# 規約の課金条項も整えてから。
#
# 2026-11-03、月額（2,980円）をやめて90日パスにした。家探しは数か月で
# 終わる一度きりのことで、月額は「解約を忘れたら払い続ける」心配が先に立つ。
# 最終確認の画面まで来た17件のうち決済へ進んだのは2件で、止まっていたのは
# 料金と自動更新を見る段だった。
PRICE_YEN = 5980                     # 税込。総額表示義務があるため税別で持たない
PASS_DAYS = 90
PRICE_LABEL = f"90日パス {PRICE_YEN:,}円（税込）"
# 申込の前に見る場所すべてに置く一文。止まっていたのはここだった。
NO_RENEW = "1回払いです。自動更新はありません。"


def price_now():
    """いま申し込む人に請求する金額とラベル。"""
    return PRICE_YEN, PRICE_LABEL


PRICE_PLACEHOLDER = "〔ここに料金〕"


def with_price(body: str) -> str:
    """規約・特商法の本文に、いま請求する金額を差し込む。

    特定商取引法の「販売価格」は実際に請求する額でなければならない。
    金額を本文に焼き付けると、変えたときに片方だけ直し忘れる。
    """
    return body.replace(PRICE_PLACEHOLDER, price_now()[1])


JST = datetime.timezone(datetime.timedelta(hours=9))


def _until_ja(iso) -> str:
    """期限を日本時間で書く。UTCの日付のまま出すと、朝9時前に買った人の
    期限が1日早く見える。"""
    try:
        t = datetime.datetime.fromisoformat(str(iso)).astimezone(JST)
    except (TypeError, ValueError):
        return ""
    return f"{t.year}年{t.month}月{t.day}日 {t.hour}:{t.minute:02d}"


def _pass_until(user) -> str:
    """いま買ったら、いつまで使えるか（日本時間）。残りがあればその後ろから。"""
    base = datetime.datetime.now(datetime.timezone.utc)
    if accounts.is_pro(user) and (user or {}).get("plan_expires_at"):
        try:
            base = max(base, datetime.datetime.fromisoformat(
                str(user["plan_expires_at"])))
        except ValueError:
            pass
    return _until_ja((base + datetime.timedelta(days=PASS_DAYS)).isoformat())


EXTEND_WITHIN_DAYS = 14


def _can_buy(user) -> bool:
    """パスを買える状態か。

    PROでない人は買える。PROの人は、期限が14日以内に迫っているときだけ
    延長として買える。それより前に売ると、まだ要らない期間を先に払わせる。
    運営者のアカウントと、期限のないPRO（手動付与・月額のころの契約）には
    売らない。
    """
    if not accounts.is_pro(user):
        return True
    if accounts.is_comped(user) or (user or {}).get("stripe_subscription_id"):
        return False
    exp = (user or {}).get("plan_expires_at")
    if not exp:
        return False
    try:
        left = (datetime.datetime.fromisoformat(str(exp))
                - datetime.datetime.now(datetime.timezone.utc))
    except ValueError:
        return False
    return left <= datetime.timedelta(days=EXTEND_WITHIN_DAYS)


def billing_on() -> bool:
    """課金の画面を出してよいか。

    特商法の表記に必要な項目が揃っていない状態で申込画面を出すのは、
    表示義務違反になる。フラグだけでなく、実際に値があるかも見る。
    """
    if (os.environ.get("BILLING_ENABLED") or "").strip() not in ("1", "true"):
        return False
    # 決済の鍵が無いまま申込画面を出すと、押した先で失敗する。
    if not billing.enabled():
        return False
    return bool(OPERATOR_ADDRESS and OPERATOR_TEL
                and not OPERATOR.startswith("〔")
                and not CONTACT.startswith("〔"))

# 有料提供を始めたら、特定商取引法に基づく表記への導線が要る。
LEGAL_LINKS = (_about_link()
               + '<a href="/terms" style="color:#111">利用規約</a>　・　'
               '<a href="/privacy" style="color:#111">プライバシーポリシー</a>'
               + ('　・　<a href="/tokushoho" style="color:#111">'
                  '特定商取引法に基づく表記</a>' if billing_on() else ''))

# 試験公開のあいだは無料で開けていた。課金を始めた以上、同じ案内を
# 出し続けると「無料と書いて請求する」表示になる。
TRIAL_BANNER = ('' if billing_on() else
                '<div class="banner"><b>試験公開中です。</b>現在は無料でお使い'
                'いただけますが、将来は有料になる予定です。'
                '会員登録はまだ不要です。</div>')
TRIAL_NOTE = ('' if billing_on() else
              '<p style="background:#fafafa;border:1px solid #e5e5e5;'
              'border-radius:10px;padding:12px 14px;font-size:14px;'
              'line-height:1.8;margin:12px 0"><b>試験公開中です。</b>'
              '現在は無料でお使いいただけますが、将来は有料に'
              'なる予定です。会員登録はまだ不要です。</p>')

# フッターのPRO。課金を始めたとき、非会員が押すとロック画面に落ちるのを嫌って
# /pro/diagnose などへの直リンクを外した。そこまでは正しかったが、会員向けの
# 導線を用意しないまま外したので、払っている人が自分の道具に辿り着けなくなった
# （サイト全体で /pro/finance へのリンクが0件になっていた）。
#
# 非会員には案内（/pro）と料金表（/plan）を、会員には3つの直リンクを出す。
# 出し分けは _show_pro_links がリクエストごとに行う。
_PRO_LINKS_MEMBER = ('<a href="/pro" style="color:#111">PRO</a>：'
                     '<a href="/pro/diagnose" style="color:#111">購入診断（戸建）</a>　・　'
                     '<a href="/pro/mansion" style="color:#111">購入診断（マンション）</a>　・　'
                     '<a href="/pro/land" style="color:#111">土地診断（注文住宅）</a>　・　'
                     '<a href="/pro/finance" style="color:#111">詳細な資金計画</a>')
if billing_on():
    PRO_LINKS = ('<a href="/pro" style="color:#111">PROでできること</a>'
                 + ('　・　<a href="/plan" style="color:#111">無料とPROのちがい</a>'
                    if accounts_on() else '')
                 + '　・　<a href="/sample/finance" style="color:#111">'
                   '資金計画の見本</a>')
else:
    # 試験公開中は誰でも使えるので、各フォームへそのまま入れてよい。
    PRO_LINKS = ('<a href="/pro" style="color:#111">PRO（試験公開中）</a>：'
                 '<a href="/pro/diagnose" style="color:#111">購入診断（戸建）</a>　・　'
                 '<a href="/pro/mansion" style="color:#111">購入診断（マンション）</a>　・　'
                 '<a href="/pro/finance" style="color:#111">詳細な資金計画</a>　・　'
                 '<a href="/sample/finance" style="color:#111">資金計画の見本</a>')

CARD_CSS = """
 :root{--bg:#f5f7fa;--card:#fff;--ink:#1f2937;--sub:#6b7480;--acc:#111111;
  --line:#e8ebef;--link:#1d3f6e}
 *{box-sizing:border-box}
 body{margin:0;background:var(--bg);color:var(--ink);
  font-family:-apple-system,"Segoe UI","Hiragino Kaku Gothic ProN",Meiryo,sans-serif}
 .wrap{max-width:720px;margin:0 auto;padding:28px 16px}
 /* 濃い影は面を重く見せる（2026-11-08）。ごく薄い枠で輪郭を出し、影は淡く広く。
    枠は6%の濃さなので、影と重なっても線が二重には見えない。 */
 .card{background:var(--card);border:1px solid rgba(15,23,42,.06);
  border-radius:18px;padding:24px;
  box-shadow:0 1px 2px rgba(15,23,42,.03),0 12px 32px -18px rgba(15,23,42,.16);
  margin-top:16px}
 /* 色を付けていないリンクが、ブラウザ既定の青（#0000EE）で出ていた */
 a{color:var(--link);text-underline-offset:.22em;text-decoration-thickness:1px}
 h1{font-size:21px;margin:10px 0 2px;letter-spacing:.01em}
 /* 見出しの左に色のついた細い棒。◎△⚠ のような記号を重ねない。 */
 h2{font-size:15px;font-weight:700;letter-spacing:.04em;margin:0 0 14px;
  display:flex;align-items:center;gap:9px}
 h2::before{content:"";width:3px;height:16px;border-radius:2px;
  background:currentColor;opacity:.85;flex:0 0 auto}
 /* アイコンのある見出しは、棒の代わりにアイコンの枠で始める（2026-11-08） */
 h2:has(.icb)::before{display:none}
 h2 .icb{font-size:14px}
 .muted{color:var(--sub);font-size:14px}
 /* URLのような切れ目の無い文字列が入っても、横スクロールを出さない */
 .foot{color:var(--sub);font-size:13px;margin-top:8px;overflow-wrap:anywhere}
 table{width:100%;border-collapse:collapse;font-size:14px;margin-top:6px}
 th,td{text-align:left;padding:9px 6px;border-bottom:1px solid #f0f2f5}
 th{color:var(--sub);font-weight:600;font-size:12px;letter-spacing:.07em}
 .tablewrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
 /* リスクの帯とハザードの札。結果画面と、保存した診断の詳細で使う。 */
 .rsk{display:block;background:#fffaf4;border:1px solid #f4ddc2;
  border-radius:14px;padding:13px 15px;margin:8px 0;font-size:15px;
  line-height:1.85}
 .rsk b{color:#9a3412}
 .hz{display:inline-block;border-radius:999px;padding:7px 13px;
  margin:5px 5px 0 0;font-size:14px;font-weight:600;
  border:1px solid var(--line)}
 .hz-ok{border-color:#bbf7d0;color:#166534}
 .hz-warn{border-color:#fecaca;color:#991b1b}
 .hz-muted{color:#6b7480}
 /* 赤は気をつける側に置く。強みが赤、弱みが水色で逆だった。 */
 ul.strong li{color:#0ea5e9}ul.weak li{color:#dc2626}
 @media (max-width:560px){
  .wrap{padding:18px 12px} h1{font-size:19px}
  .card{padding:20px 18px;border-radius:16px;margin-top:14px}
  table{font-size:13px} th,td{padding:7px 5px}
 }
"""


FOOTER = ('<div style="text-align:center;margin-top:16px;font-size:12px;color:#5f6773;line-height:1.9">'
          '<a href="/guide" style="color:#111">解説</a><br>'
          + PRO_LINKS + '<br>'
          + LEGAL_LINKS + '<br>'
          '出典：国土交通省 不動産情報ライブラリ／国土地理院<br>'
          '商業施設：© OpenStreetMap contributors（ODbL）<br>'
          '© HOME INDEX</div>')


@app.after_request
def _no_gaps_in_japanese(resp):
    """画面のHTMLで、日本語の文の途中の改行を詰める。

    テンプレートは読みやすさのために文の途中で改行している。ブラウザは改行を
    空白1つとして描くので、「この物件では 24問」「期間の 最後まで」のように
    文の中に隙間が出ていた。記事だけ直していたが、結果画面やプランの画面も
    同じだった（2026-10-18）。詰めるのは改行の前後が日本語のときだけで、
    英数字どうしの改行（語の区切り）は残す。
    """
    try:
        if (resp.direct_passthrough or resp.mimetype != "text/html"
                or resp.status_code != 200):
            return resp
        body = resp.get_data(as_text=True)
        out = _join_ja_lines(body)
        if out != body:
            resp.set_data(out)
    except Exception as e:        # pragma: no cover
        print(f"[ja-lines] 詰められませんでした: {e}")
    return resp


@app.after_request
def _show_pro_links(resp):
    """PRO会員のページにだけ、PROの道具へのリンクを出す。

    ■なぜ後から差し替えるのか
    メニューとフッターは、起動時に16か所のテンプレートへ文字列として
    焼き込んでいる。人によって中身を変えるには、毎リクエスト組み立て
    直すか、後から差し替えるかのどちらか。後者のほうが差分が小さく、
    テンプレートの組み立て順に依存しない。

    ■DBを起こさない
    未ログインならセッションを見た時点で終わり、DBには触らない。Neonは
    起動していた時間で課金され、5分アイドルで止まる。巡回のたびに
    起こすわけにいかない（src/db.py の冒頭に同じ理由が書いてある）。
    ログイン済みなら、その画面はどのみちDBに触っている。

    ■/sample のキャッシュを汚さない
    見本の結果は6時間ぶんをプロセス内に持っているが、あれはビューの中で
    作られる。ここはその後に走るので、会員向けのメニューがキャッシュに
    焼き付くことはない。
    """
    try:
        if (resp.direct_passthrough or resp.mimetype != "text/html"
                or not session.get("uid")
                or not accounts.is_pro(current_user())):
            return resp
        body = resp.get_data(as_text=True)
        out = body.replace(_PRO_MENU_MARK, _PRO_MENU_HTML)
        out = out.replace(PRO_LINKS, _PRO_LINKS_MEMBER)
        if out != body:
            resp.set_data(out)
    except Exception as e:        # pragma: no cover - 接続先依存
        # ここで落ちても、出るのは会員向けのリンクが無いページだけ。
        # 画面ごと500にするほうが害が大きい。
        print(f"[pro-links] 差し替えに失敗: {e}")
    return resp

# ---- 負荷・不正対策（プロセス内・簡易） ----
_RATE: dict = {}
_RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_DAY", "40"))
# 同時に走らせる診断の数。gunicorn の --threads より小さくないと意味がない。
# 既定は長らく4だったが、起動は --threads 4 なので同時リクエストが最大4件。
# つまり「4件まで許す」セマフォは一度も発動していなかった。安全装置のつもりの
# ものが素通しになっていた、ということ。
#
# 診断1件は外部APIを20本以上並列で叩き、マンションは10年分＝20MB近いJSONを
# 解く。無料プランは512MBなので、ここはピークを抑える弁として効かせる。
# なお、これを下げても /healthz のためにスレッドが空くわけではない。待つ側も
# スレッドを握ったままなので、そこは --threads を増やさないと変わらない。
_SEM = threading.Semaphore(int(os.environ.get("MAX_CONCURRENT", "2")))


# 自ら名乗っているものと、ブラウザではないクライアント。完全ではないが、
# これだけでも外さないと「見られた数」が実態とかけ離れる。
_BOT_HINTS = ("bot", "crawler", "spider", "slurp", "curl", "wget",
              "python-requests", "httpx", "scrapy", "headless", "lighthouse",
              "monitor", "preview", "facebookexternalhit", "embedly",
              "uptimerobot", "werkzeug", "okhttp", "go-http", "java/",
              "axios", "node-fetch", "libwww", "postman")


def _looks_like_a_bot() -> bool:
    """クローラと監視の巡回を、人の閲覧と混ぜない。

    完全には見分けられないが、名乗っているものだけでも外しておかないと
    「見られた数」が実態とかけ離れる。数えるのは画面の閲覧だけで、
    診断の実行や登録はフォーム経由なので、この判定を通さない。
    """
    ua = (request.headers.get("User-Agent") or "").lower()
    return (not ua) or any(h in ua for h in _BOT_HINTS)


# ---- 運営者の閲覧は数えない ------------------------------------------------
# 運営者が自分で画面を確かめるたびに数字が増えると、利用者の動きが読めない。
# PRO_EMAILS に書いたアカウントでログインしている間は数えない。
#
# ログアウトしても同じブラウザなら外れるよう、ログインした時点で署名つきの
# 印を置く（中身はメールアドレスの署名だけ）。利用者には置かない。
# PRO_EMAILS から外したら、印が残っていても効かなくなる。
_OP_COOKIE = "hi_op"
_OP_COOKIE_DAYS = 400


def _op_signer():
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(app.secret_key, salt="hi-operator")


def _is_operator_browser() -> bool:
    """運営者のアカウントか、運営者が使っているブラウザか。1リクエスト1回だけ調べる。"""
    from flask import g
    if "op" in g:
        return g.op
    op = False
    raw = request.cookies.get(_OP_COOKIE)
    if raw:
        try:
            email = accounts.normalize_email(_op_signer().loads(raw))
            op = email in accounts.comp_emails()
        except Exception:
            op = False
    if not op and session.get("uid"):
        op = accounts.is_comped(current_user())
    g.op = op
    return op


def _bump(name: str) -> None:
    """操作の件数。運営者の操作は数えない。"""
    if not _is_operator_browser():
        metrics.bump(name)


def _skip_counting() -> bool:
    """閲覧を数えないとき。巡回か、運営者。"""
    return _looks_like_a_bot() or _is_operator_browser()


def _did(name: str) -> None:
    """押された・進んだことを数える。

    _seen と分けているのは、リンク元を数えないため。操作は画面の中から
    起きるので、そこでリンク元を数えると「自分のサイトから来た」が
    増えるだけで、外から入ってきた回数が読めなくなる。
    """
    if _skip_counting():
        return
    metrics.bump(name)
    _mark_beacon(name)


def _form_miss(kind: str, field: str) -> None:
    """サーバーの側で入力を差し戻した欄を数える（ブラウザの必須を抜けたもの）。"""
    if not _skip_counting():
        metrics.bump_form_miss(kind, field)


# 観測の種別。保存した診断の種別（chuko_kodate など）とは別の粗い分け方。
_OBS_KIND_JA = {"kodate": "戸建", "mansion": "マンション", "tochi": "土地"}


def _hazard_gap(res):
    """ハザードを引けなかった理由。引けていれば None。

    enrichment が無いのは見本（MOCK）のときだけで、数えない。
    """
    e = getattr(res, "enrichment", None)
    if e is None or e.hazard.checked:
        return None
    gc = getattr(res, "geocode", None)
    if gc is None:
        return "hz_no_place"
    if gc.level == MISMATCH:
        return "hz_other_town"
    return "hz_fetch"


_TOWN_CUT = re.compile(r"[0-9０-９]|[一二三四五六七八九十]+丁目|[一二三四五六七八九十]+番")


def _town_only(addr) -> str:
    """住所を町名までで切る。番地・丁目から先はログに残さない。"""
    s = (addr or "").strip()
    m = _TOWN_CUT.search(s)
    return (s[:m.start()] if m else s).rstrip("　 -ー－")[:40]


def _observe(kind, subject, res) -> None:
    """診断された物件を1行残す。**利用者を結びつける鍵は渡さない。**

    クローラは数えない。数字のほうと同じ扱いにしておかないと、巡回の
    ぶんが地域の傾向に混ざる。運営者が試した診断も混ぜない。
    """
    if _skip_counting():
        return
    gap = _hazard_gap(res)
    if gap:
        metrics.bump(gap)
    if gap == "hz_other_town":
        # 2026-11-16。郡・大字を直したあとも「別の町」が残る。どの町で
        # 起きるかを調べるため、入力と国土地理院の答えを町名までで残す
        # （番地は残さない）。Render のログで "[hz-other-town]" を探す。
        gc = getattr(res, "geocode", None)
        print(f"[hz-other-town] in={_town_only(getattr(subject, 'address', ''))} "
              f"gsi={_town_only(getattr(gc, 'address_normalized', ''))}")
    observations.record(
        kind, subject, res.diagnosis,
        enrichment=getattr(res, "enrichment", None),
        # 市区町村コードは subject 側にある（住所から引いたもの）。
        # 集計の鍵はこちらで、文字列の市区町村名は人が読むための補助。
        city_code=getattr(subject, "municipality_code", None))


def _seen(name: str) -> None:
    """画面が見られたことを数える（人だけ）。

    あわせて、どこから来たかを数える。内部の移動（トップ→診断）は
    数えない。数えたいのは「外から入ってきた回数」なので。
    """
    if _skip_counting():
        return
    metrics.bump(name)
    _mark_beacon(name)
    bucket = metrics.ref_bucket(request.headers.get("Referer") or "",
                               request.host or "",
                               request.args.get("utm_source") or "")
    if bucket:
        metrics.bump(bucket)
    # AIの回答から来た人は、どのページに着いたかも数える。どの記事が
    # 引用されているかが分かれば、次に何を書くかを決められる。
    # このサイトの画面からしか呼ばれないので、パスは決まった形になる。
    if bucket == "ref_ai":
        metrics.bump_landing(request.path)


# 1×1の透明GIF。トップに置いて、JavaScriptで読ませる。
# HTMLを取るだけの巡回はここに来ないので、実際にブラウザで開かれた
# 回数が分かる。Cookieは置かないし、何も記録しない。件数が1増えるだけ。
_PIXEL = base64.b64decode(
    "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")


@app.route("/_h.gif")
def _heartbeat_pixel():
    """p= があれば、その画面がブラウザで開かれた。f= があれば、入力で
    止まった欄（「mansion:area」の形）。どちらも無ければトップ。"""
    from flask import Response
    if not _skip_counting():
        page = request.args.get("p")
        miss = request.args.get("f")
        if miss:
            kind, _, field = miss.partition(":")
            metrics.bump_form_miss(kind, field)
        elif page:
            metrics.bump_human(page)
        else:
            metrics.bump("browser")
    return Response(_PIXEL, mimetype="image/gif", headers={
        "Cache-Control": "no-store, max-age=0"})


# ---- ブラウザで開かれたかを、画面の中から数える（2026-11-01）---------------
# _seen / _did で数えた画面のうち、metrics.HUMAN にあるものには、閉じる
# </body> の前に1行のスクリプトを足す。HTMLを取るだけの巡回はスクリプトを
# 動かさないので、画像が読まれた数が「人が開いた数」に近くなる。
_BEACON_JS = ('<script>(function(){try{new Image().src="/_h.gif?p=%s&"'
              '+Date.now();}catch(e){}})();</script>')

# 入力フォーム（data-miss のあるもの）で、必須の欄が空のまま送ろうとして
# ブラウザに止められたら、その欄の名前だけを送る。値は送らない。
_FORM_MISS_JS = (
    '<script>(function(){try{'
    'var fs=document.querySelectorAll("form[data-miss]");'
    'Array.prototype.forEach.call(fs,function(f){var seen={};'
    'f.addEventListener("invalid",function(e){'
    'var n=e.target&&e.target.name;if(!n||seen[n])return;seen[n]=1;'
    'new Image().src="/_h.gif?f="+encodeURIComponent('
    'f.getAttribute("data-miss")+":"+n)+"&"+Date.now();},true);});'
    '}catch(e){}})();</script>')


def _mark_beacon(name: str) -> None:
    if name in metrics.HUMAN:
        g.hi_beacon = name


@app.after_request
def _add_beacons(resp):
    try:
        if (resp.direct_passthrough or resp.mimetype != "text/html"
                or resp.status_code != 200):
            return resp
        name = g.get("hi_beacon")
        body = resp.get_data(as_text=True)
        add = ""
        if name:
            add += _BEACON_JS % name
        if 'data-miss="' in body:
            add += _FORM_MISS_JS
        if not add:
            return resp
        i = body.rfind("</body>")
        resp.set_data(body[:i] + add + body[i:] if i >= 0 else body + add)
    except Exception as e:        # pragma: no cover
        print(f"[beacon] 足せませんでした: {e}")
    return resp


def _client_ip():
    xff = request.headers.get("X-Forwarded-For", "")
    return xff.split(",")[0].strip() if xff else (request.remote_addr or "?")


def _rate_ok(ip):
    now = time.time()
    win = now - 86400
    lst = [t for t in _RATE.get(ip, []) if t > win]
    if len(lst) >= _RATE_LIMIT:
        _RATE[ip] = lst
        return False
    lst.append(now)
    _RATE[ip] = lst
    return True


def _legal_page(title, body, desc=None, path=None):
    """規約・PROの案内など、枠だけ共通の固定ページ。

    desc と path は検索に出すページで渡す。canonical のパスを決め打ちに
    するのは、request.path から作ると別のURLから描いたときに嘘になるため。
    """
    url = (request.url_root.rstrip("/") + path) if path else None
    return (f'<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            + (f'<meta name="description" content="{html.escape(desc)}">'
               if desc else '')
            + (f'<link rel="canonical" href="{url}">' if url else '')
            + f'{FONT_LINK}{ICON_LINKS}'
            f'<title>{title}｜HOME INDEX</title><style>'
            # 枠・色・余白は共通のもの。規約も読みものなので、見出しと
            # 本文だけ自前にする（カードの棒つきの見出しは当てない）。
            + CARD_CSS
            + 'h1{font-size:21px;margin:0 0 6px;letter-spacing:0}'
            'h2{display:block;font-size:16px;font-weight:700;margin:26px 0 6px;'
            'color:#111;letter-spacing:0}h2::before{content:none}'
            '.fcard p,.fcard li{font-size:14px;line-height:1.8}'
            'p,li{font-size:15px;line-height:1.9}a{color:#111}'
            '.sub{color:var(--sub);font-size:13px}'
            '.logo-img{height:64px;width:auto;max-width:100%;display:block}'
            + BRAND_CSS +
            '</style></head><body>'
            + brand_bar() +
            '<div class="wrap">'
            '<a href="/" style="color:#111;font-size:14px">← トップへ</a>'
            f'<div class="card">{brand_lockup("lgl")}<h1>{title}</h1>{body}</div>'
            f'{FOOTER}</div></body></html>')


def man(yen):
    if yen is None:
        return "—"
    return f"{yen/10000:,.0f}万円"


def to_yen(man_str):
    s = (man_str or "").strip().replace(",", "").replace("万", "")
    if not s:
        return None
    try:
        return int(round(float(s) * 10000))
    except ValueError:
        return None


# ---- 家計の手取りと教育費（PRO） ------------------------------------
# 世帯年収だけでは、片働きと共働きの手取りの差も、子どもの学費も見えない。
# PROのフォームでは年収を本人と配偶者に分けて受け、手取りで資金の点を出す。
# 計算は src/household.py、税率・学費は finance_config.json の "household"。
# **入力はどれも保存しない**（src/saved.py の NEVER_SAVE）。

HH_FIELDS = """
   <div class="row">
    <div><label>本人の年収（万円）</label>
     <input name="income_self" value="{{v.income_self}}" placeholder="例）600"></div>
    <div><label>配偶者の年収（万円）</label>
     <input name="income_spouse" value="{{v.income_spouse}}" placeholder="例）400">
     <div class="hint">配偶者がいて収入が無いときは 0。いなければ空欄</div></div>
   </div>
   <div class="row">
    <div><label>本人の年齢</label>
     <select name="over40_self">
      <option value="0" {{'selected' if v.over40_self!='1' else ''}}>40歳未満・65歳以上</option>
      <option value="1" {{'selected' if v.over40_self=='1' else ''}}>40〜64歳</option>
     </select></div>
    <div><label>配偶者の年齢</label>
     <select name="over40_spouse">
      <option value="0" {{'selected' if v.over40_spouse!='1' else ''}}>40歳未満・65歳以上</option>
      <option value="1" {{'selected' if v.over40_spouse=='1' else ''}}>40〜64歳</option>
     </select></div>
   </div>
   <div class="hint" style="margin:-2px 0 10px">税込の年収（源泉徴収票の「支払金額」）です。
    会社員・公務員として、それぞれの手取りを計算し、資金の点は<b>手取りに対する返済</b>で
    つけます。年齢は介護保険料（40〜64歳）のために使います。</div>
   <div class="row">
    <div><label>お子さまの年齢</label>
     <input name="children_ages" value="{{v.children_ages}}" placeholder="例）4, 7">
     <div class="hint">いまの年齢を、区切って並べてください</div></div>
    <div><label>小・中・高校</label>
     <select name="school">
      <option value="public" {{'selected' if v.school!='private_jhs' else ''}}>すべて公立</option>
      <option value="private_jhs" {{'selected' if v.school=='private_jhs' else ''}}>中学から私立</option>
     </select></div>
    <div><label>大学</label>
     <select name="univ">
      <option value="private" {{'selected' if v.univ not in ('national','none') else ''}}>私立</option>
      <option value="national" {{'selected' if v.univ=='national' else ''}}>国公立</option>
      <option value="none" {{'selected' if v.univ=='none' else ''}}>大学は考えない</option>
     </select></div>
   </div>
"""

HH_DEFAULTS = {"income_self": "", "income_spouse": "", "over40_self": "0",
               "over40_spouse": "0", "children_ages": "", "school": "public",
               "univ": "private"}


def _hh_values(v):
    """無料診断から引き継いだ世帯年収は、本人の欄に入れておく。"""
    if (not v.get("income_self") and not v.get("income_spouse")
            and v.get("income")):
        v["income_self"] = v["income"]
    return v


def _hh_income(f):
    """世帯年収（円）。本人と配偶者に分けて入っていれば、その合計。"""
    a, b = to_yen(f.get("income_self")), to_yen(f.get("income_spouse"))
    if a is None and b is None:
        return to_yen(f.get("income"))
    return (a or 0) + (b or 0)


def _hh_check(f, loan, children=None, household_size=None, employment=None):
    """手取りで見た返済と教育費。年収が分かれていなければ None。

    自営業は社会保険も税の計算も違うので、手取りを出さない。
    """
    from src import household as hh
    if employment == "jieigyo" or loan is None:
        return None
    a, b = to_yen(f.get("income_self")), to_yen(f.get("income_spouse"))
    if a is None and b is None:
        return None
    # 戸建PROには「年齢」の欄もある。入っていれば、そちらを優先する
    age = to_int(f.get("age"))
    over40 = (40 <= age <= 64) if age else (f.get("over40_self") == "1")
    house = hh.household_take_home(a or 0, b,
                                   self_over40=over40,
                                   spouse_over40=(f.get("over40_spouse") == "1"))
    annual = (loan.monthly_payment + (getattr(loan, "monthly_extra", 0) or 0)) * 12
    ages = hh.parse_ages(f.get("children_ages"))
    return hh.check(house, annual, children_ages=ages, children=children,
                    household_size=household_size,
                    school=f.get("school") or "public",
                    univ=f.get("univ") or "private",
                    gross_ratio=(round(annual / house.income * 100, 1)
                                 if house.income else None))


def _hh_ctx(hc):
    """結果画面に出す値。金額は万円の小数1桁にそろえる。"""
    if hc is None:
        return None
    from src import household as hh

    def m(v):
        return f"{v / 10000:,.1f}万円"

    labels = ["本人", "配偶者"] if len(hc.household.earners) == 2 else ["本人"]
    # 収入の無い配偶者は行に出さない（0円が並ぶだけになる）。配偶者控除を
    # 使っていることは、下の一言で伝える。
    def m0(v):                 # 表の中は幅が狭いので、万円単位の整数にする
        return f"{v / 10000:,.0f}万"

    rows = [dict(who=lbl, income=m0(e.income), social=m0(e.social),
                 tax=m0(e.income_tax + e.resident_tax), net=m0(e.net))
            for lbl, e in zip(labels, hc.household.earners) if e.income > 0]
    spouse_ded = max((e.spouse_deduction for e in hc.household.earners),
                     default=0)

    def ages_of(xs):
        return "・".join(f"{a}歳" for a in xs if a <= 21)
    edu = None
    plan = hc.education
    if plan and plan.years:
        pk = plan.peak
        edu = dict(route=(hh.SCHOOL_ROUTES[plan.school] + "・大学は"
                          + hh.UNIV_ROUTES[plan.univ]),
                   total=m(plan.total), avg=m(plan.average),
                   avg_month=m(plan.average / 12), span=len(plan.years),
                   peak_in=pk.offset, peak=m(pk.net),
                   peak_ages=ages_of(pk.ages),
                   years=[dict(t=y.offset, ages=ages_of(y.ages),
                               gross=m(y.gross), allow=m(y.allowance),
                               net=m(y.net)) for y in plan.years])
    short = None
    if hc.short_years:
        a, b = hc.short_years[0], hc.short_years[-1]
        short = f"{a}年後" if a == b else f"{a}〜{b}年後"
    return dict(rows=rows, net=m(hc.household.net),
                net_month=m(hc.household.net / 12),
                outflow=m(hc.annual_outflow), ratio=hc.net_ratio,
                band=hc.band, gross=hc.gross_ratio, edu=edu,
                ages_missing=hc.ages_missing,
                size=hc.household_size,
                living=(m(hc.living) if hc.living else None),
                left_avg=m(hc.left_avg),
                left_peak=(m(hc.left_peak) if hc.left_peak is not None else None),
                short=short, lowered=hc.lowered,
                spouse_ded=(m(spouse_ded) if spouse_ded else None),
                two=len(hc.household.earners) == 2)


HH_RESULT = """
{% if hh %}
<div class="hh">
 <h3>手取りで見た返済{% if hh.edu %}と教育費{% endif %}（PRO）</h3>
 <div class="tablewrap"><table class="hhtab">
  <tr><th></th><th>年収</th><th>社会保険</th><th>税</th><th>手取り</th></tr>
  {% for r in hh.rows %}<tr><th>{{r.who}}</th><td>{{r.income}}</td><td>{{r.social}}</td><td>{{r.tax}}</td><td><b>{{r.net}}</b></td></tr>{% endfor %}
 </table></div>
 <p>世帯の手取り <b>年{{hh.net}}</b>（月{{hh.net_month}}）。返済{% if hh.outflow %}（年{{hh.outflow}}）{% endif %}は
  <b>手取りの{{hh.ratio}}%</b>で、段は「{{hh.band}}」です。{% if hh.gross %}税込の年収で割ると{{hh.gross}}%です。{% endif %}</p>
 <p class="hhnote">表の金額は年額で、税は所得税と住民税の合計です。段は、手取りの25%以下・30%以下・35%以下で分けています。{% if hh.spouse_ded %}
  所得税の配偶者控除・配偶者特別控除（{{hh.spouse_ded}}）を入れています。{% endif %}</p>
 {% if hh.edu %}
 <p>教育費（{{hh.edu.route}}）は、いちばん下のお子さまが大学を出るまでの{{hh.edu.span}}年で
  <b>{{hh.edu.total}}</b>（児童手当を差し引いた額）。均すと<b>年{{hh.edu.avg}}</b>（月{{hh.edu.avg_month}}）です。
  いちばん重いのは{{hh.edu.peak_in}}年後（{{hh.edu.peak_ages}}）で、その年は{{hh.edu.peak}}かかります。</p>
 {% elif hh.ages_missing %}
 <p>お子さまの年齢が入っていないため、教育費は見込んでいません。</p>
 {% endif %}
 <p>返済{% if hh.edu %}と教育費（均した額）{% endif %}を払ったあと、月に残るのは<b>約{{hh.left_avg}}</b>です。
 {% if hh.living %}世帯主が60歳未満の勤労者世帯のうち{{hh.size}}人{% if hh.size >= 6 %}以上{% endif %}の世帯が、住居費と教育費のほかに使っている額は、平均で月約{{hh.living}}です。{% endif %}</p>
 {% if hh.lowered %}<p class="hhwarn">残る額が平均的な生活費を下回るので、資金の点を1段下げています。</p>
 {% elif hh.short %}<p class="hhwarn">教育費がいちばん重い時期（{{hh.short}}）は、残る額が平均的な生活費を下回ります。その時期に向けて、いまから積み立てておく額の目安が、上の「均した額」です。</p>{% endif %}
 {% if hh.edu %}
 <details class="hhyears"><summary>年ごとの教育費</summary>
  <div class="tablewrap"><table class="hhtab">
   <tr><th>何年後</th><th>年齢</th><th>学費</th><th>児童手当</th><th>差し引き</th></tr>
   {% for y in hh.edu.years %}<tr><td>{{y.t}}</td><td>{{y.ages}}</td><td>{{y.gross}}</td><td>{{y.allow}}</td><td>{{y.net}}</td></tr>{% endfor %}
  </table></div>
 </details>
 {% endif %}
 <p class="hhnote"><b>前提</b>：会社員・公務員の給与として、令和8年分の所得税と令和9年度分の住民税で計算しています。
  社会保険料は協会けんぽの全国平均の料率で、{% if hh.two %}年収130万円未満の方は扶養に入っているとして0にしています。{% endif %}
  控除は基礎控除・配偶者控除・配偶者特別控除・社会保険料控除だけで、<b>住宅ローン控除は入れていません</b>（入れると手取りは増えます）。
  {% if hh.edu %}教育費は文部科学省「子供の学習費調査」（令和5年度）の平均で、塾・習い事を含みます。
  0〜2歳の保育料、大学の下宿代は入れていません。私立高校は、令和8年度からの就学支援金の拡充を反映していないため、多めに出ています。{% endif %}
  {% if hh.living %}平均的な生活費は、総務省「家計調査」（2025年）の世帯人員別の表で、世帯主が60歳未満の勤労者世帯の消費支出から、住居と教育を除いたものです。{% endif %}</p>
</div>
{% endif %}
"""

HH_CSS = """
 .hh{margin:14px 0 4px;padding:12px 14px;border:1px solid #e5e7eb;border-radius:12px;background:#fafbfc;font-size:14px;line-height:1.85}
 .hh h3{font-size:15px;margin:0 0 8px}
 .hh p{margin:6px 0}
 .hhtab{width:100%;border-collapse:collapse;font-size:13px}
 .hhtab th,.hhtab td{padding:5px 4px;border-bottom:1px solid #eef0f3;text-align:right;white-space:nowrap}
 @media (max-width:560px){ .hhtab{font-size:12px} }
 .hhtab th:first-child,.hhtab td:first-child{text-align:left}
 .hhnote{color:#6b7280;font-size:12.5px}
 .hhwarn{color:#9a3412}
 .hhyears summary{cursor:pointer;color:#374151;margin:6px 0}
"""
# どの結果画面にもそのまま差し込めるよう、表示のときだけ style を付ける
HH_RESULT = HH_RESULT.replace("{% if hh %}", "{% if hh %}<style>" + HH_CSS
                              + "</style>", 1)


# ---- 前に診断した物件と並べる（2026-11-01）---------------------------------
# 2件目を診断した人に、1件目と並べて見せる。要点だけを結果画面に載せ、
# 利用者のブラウザ（localStorage）に残す。サーバーには何も残さない。
# 並べるのは同じ種類どうし（戸建・マンション・土地で観点が違うので）。

def _recent_entry(group, address, price, total, grade, categories) -> str:
    """ブラウザに残す要点（JSON）。所在地は番地の手前まで。年収などは入れない。"""
    addr = re.split(r"[0-9０-９]", address or "", maxsplit=1)[0].strip()
    # 並べる表の見出しが狭いので、都道府県は外す（市区町村と町名で足りる）
    addr = re.sub(r"^(北海道|東京都|京都府|大阪府|.{2,3}県)", "", addr)
    entry = {"k": group, "l": addr[-12:] or "物件",
             "p": man(price) if price else "",
             "t": total, "g": grade or "",
             "c": [[c.name, c.points, c.weight] for c in categories]}
    # <script> の中に置くので、閉じタグに見える並びを崩しておく
    return json.dumps(entry, ensure_ascii=False).replace("</", "<\\/")


RECENT_CARD = """
 {% if recent %}
 <style>
 .rc[hidden]{display:none}
 .rc .rc-note{font-size:13px;color:var(--sub,#64748b);line-height:1.7;margin:4px 0 10px}
 .rc .rc-wrap{overflow-x:auto}
 .rc table{width:100%;border-collapse:collapse;font-size:14px}
 .rc th,.rc td{padding:8px 6px;border-bottom:1px solid var(--line,#e5e7eb);
  text-align:right;white-space:nowrap}
 .rc tbody th{text-align:left;font-weight:400;color:var(--sub,#64748b)}
 .rc thead th{vertical-align:bottom}
 .rc .rc-tag{display:block;font-size:11px;color:var(--sub,#64748b);font-weight:400}
 .rc .rc-l{display:block;font-size:13px;white-space:normal}
 .rc .rc-p{display:block;font-size:12px;color:var(--sub,#64748b);font-weight:400}
 .rc td.rc-total{font-weight:800}
 .rc .rc-cta{font-size:14px;margin:12px 0 0;line-height:1.8}
 .rc .rc-clear{background:none;border:0;padding:0;color:var(--sub,#64748b);
  text-decoration:underline;font:inherit;font-size:12px;cursor:pointer}
 </style>
 <div class="card rc no-print" id="hi-recent" hidden>
  <h2 style="margin-top:0">前に診断した物件と並べる</h2>
  <p class="rc-note">この端末で前に診断した、同じ種類の物件です。記録はこの
   ブラウザの中にだけあり、HOME INDEX には送っていません。</p>
  <div class="rc-wrap"></div>
  {% if save and not save.logged_in %}
  <p class="rc-cta">保存すると、メモを付けて、別の端末でも比べ続けられます。
   <a href="#save">この結果を保存する（メールアドレスだけ）</a></p>
  {% elif save %}
  <p class="rc-cta">保存した物件は、並べて比べられます。
   <a href="/compare">保存した物件を比べる</a></p>
  {% endif %}
  <p class="rc-note" style="margin:10px 0 0"><button type="button"
   class="rc-clear">この端末の記録を消す</button></p>
 </div>
 <script type="application/json" id="hi-recent-data">{{ recent|safe }}</script>
 <script>
 (function(){try{
  var box=document.getElementById("hi-recent");
  var cur=JSON.parse(document.getElementById("hi-recent-data").textContent);
  var KEY="hi_recent",list=[];
  try{list=JSON.parse(localStorage.getItem(KEY)||"[]");}catch(e){list=[];}
  if(!Array.isArray(list)){list=[];}
  function same(a){return a&&a.k===cur.k&&a.l===cur.l&&a.p===cur.p;}
  var prev=list.filter(function(a){return a&&a.k===cur.k&&!same(a);}).slice(0,2);
  cur.d=new Date().toISOString().slice(0,10);
  list=[cur].concat(list.filter(function(a){return a&&!same(a);})).slice(0,6);
  try{localStorage.setItem(KEY,JSON.stringify(list));}catch(e){}
  box.querySelector(".rc-clear").addEventListener("click",function(){
   try{localStorage.removeItem(KEY);}catch(e){} box.hidden=true;});
  if(!prev.length){return;}
  function el(t,txt,cls){var x=document.createElement(t);
   if(txt!==null&&txt!==undefined){x.textContent=txt;} if(cls){x.className=cls;} return x;}
  var cols=[cur].concat(prev),tb=el("table"),thd=el("thead"),hd=el("tr"),bd=el("tbody");
  hd.appendChild(el("th",""));
  cols.forEach(function(c,i){var th=el("th");
   th.appendChild(el("span",i?"前の物件":"この物件","rc-tag"));
   th.appendChild(el("span",c.l,"rc-l"));
   th.appendChild(el("span",(c.p||"")+(i&&c.d?"　"+c.d:""),"rc-p"));
   hd.appendChild(th);});
  thd.appendChild(hd); tb.appendChild(thd);
  function row(name,vals,strong){var tr=el("tr"); tr.appendChild(el("th",name));
   vals.forEach(function(v){tr.appendChild(el("td",v,strong?"rc-total":""));});
   bd.appendChild(tr);}
  row("総合",cols.map(function(c){return c.t+"点"+(c.g?"（"+c.g+"）":"");}),true);
  (cur.c||[]).forEach(function(k){row(k[0],cols.map(function(c){
   var m=(c.c||[]).filter(function(x){return x[0]===k[0];})[0];
   return m?(m[1]+" / "+m[2]):"—";}));});
  tb.appendChild(bd); box.querySelector(".rc-wrap").appendChild(tb);
  box.hidden=false;
  new Image().src="/_h.gif?p=recent_shown&"+Date.now();
 }catch(e){}})();
 </script>
 {% endif %}
"""


def to_int(s):
    s = (s or "").strip().replace(",", "")
    try:
        return int(s)
    except ValueError:
        return None


def to_float(s):
    s = (s or "").strip().replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>中古戸建の購入診断｜価格・災害・ローンを公的データで100点採点｜HOME INDEX</title>
<meta name="description" content="中古戸建の購入診断ツール。価格・災害リスク・住宅ローン返済を、国土交通省の成約データなど公的データから100点で採点します。所在地と価格だけで診断できます。無料・会員登録不要。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/buy">
<style>
CARD_CSS_PLACEHOLDER
 .lead{color:var(--sub);margin:0 0 16px;font-size:15px;line-height:1.85}
 .aim{color:var(--ink);margin:0 0 10px;font-size:15px;line-height:1.85}
 label{display:block;font-size:14px;color:var(--sub);margin:14px 0 4px}
 input,textarea,select{width:100%;padding:13px 12px;border:1px solid var(--line);border-radius:10px;font-size:16px;font-family:inherit;background:#fff}
 textarea{min-height:120px;resize:vertical}
 .row{display:flex;gap:12px}.row>div{flex:1;min-width:0}
 .hint{font-size:13px;color:var(--sub);margin-top:4px;line-height:1.75}
 button{margin-top:14px;width:100%;padding:15px;background:var(--acc);color:#fff;border:0;
  border-radius:12px;font-size:16px;font-weight:600;cursor:pointer;min-height:50px}
 button:hover{background:#333}
 button.sub{background:#eef2f7;color:var(--ink);font-size:15px;font-weight:600}
 button.sub:hover{background:#e2e8f0}
 .badge{display:inline-block;background:none;color:#374151;
  border:1px solid var(--line);
  border-radius:999px;padding:4px 12px;font-size:12px;margin-bottom:10px}
 .banner{background:#fafbfc;border:1px solid var(--line);color:#374151;
  border-radius:14px;
  padding:13px 15px;font-size:15px;line-height:1.85;margin-bottom:16px}
 .banner b{color:#111}
 details.more{border:1px solid var(--line);border-radius:10px;padding:0 14px;
   margin-top:14px;background:#fafbfc}
 details.more>summary{cursor:pointer;padding:13px 0;font-size:15px;
   font-weight:600;color:var(--ink);list-style:none}
 details.more>summary::-webkit-details-marker{display:none}
 details.more>summary::before{content:"＋ ";color:var(--sub)}
 details.more[open]>summary::before{content:"− "}
 details.more[open]{padding-bottom:14px}
 .req{color:#b91c1c;font-weight:700}
 BRAND_CSS_PLACEHOLDER
 @media (max-width:560px){
  .row{flex-direction:column;gap:0}
 }
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("buy") }}

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}

 <form class="card" method="post" action="/diagnose" data-miss="kodate">
  <label>物件の所在地 <span class="req">必須</span></label>
  <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町1-2-3" required>
  <div class="hint"><b>番地まで入れると、判定が正確になります。</b>ハザードや用途地域は
   座標がその区域に入るかで見ているためです。丁目までだと、その付近の代表的な地点で
   判定します。</div>
  <div class="row">
   <div><label>売出価格（万円） <span class="req">必須</span></label>
    <input name="price" value="{{v.price}}" placeholder="例）3500" required></div>
   <div><label>種別</label>
    <select name="ptype">
     <option value="chuko_kodate" {{'selected' if v.ptype=='chuko_kodate' else ''}}>中古戸建</option>
     <option value="shinchiku_kodate" {{'selected' if v.ptype=='shinchiku_kodate' else ''}}>新築戸建</option>
    </select></div>
  </div>
  <div class="row">
   <div><label>世帯年収（万円・任意）</label><input name="income" value="{{v.income}}" placeholder="例）800"></div>
   <div><label>借入年数（年）</label><input name="loan_years" value="{{v.loan_years}}">
     <div class="hint">未入力は35年</div></div>
  </div>

  <details class="more">
   <summary>分かる項目を足す（築年・面積・駅徒歩・構造・頭金）</summary>
   <div class="row">
    <div><label>築年（西暦）</label><input name="byear" value="{{v.byear}}" placeholder="例）2010"></div>
    <div><label>駅/バス停まで徒歩（分）</label><input name="station" value="{{v.station}}" placeholder="例）12"></div>
   </div>
   <div class="row">
    <div><label>土地面積（㎡）</label><input name="land" value="{{v.land}}" placeholder="例）120"></div>
    <div><label>建物面積（㎡）</label><input name="building" value="{{v.building}}" placeholder="例）95"></div>
   </div>
   <div class="row">
    <div><label>構造</label>
     <select name="structure">
      {% for val, lbl in structures %}
       <option value="{{val}}" {{'selected' if v.structure==val else ''}}>{{lbl}}</option>
      {% endfor %}
     </select>
     <div class="hint">同じ築年数でも、構造によって建物の残り時間が違います。国税庁の
      耐用年数（木造22年・RC47年など）を目安に、木造を基準として換算します。
      不明なら選ばなくて構いません（木造として計算します）。</div></div>
    <div><label>リフォーム</label>
     <select name="reno">
      <option value="0" {{'selected' if not v.reno else ''}}>リフォームなし／不明</option>
      <option value="1" {{'selected' if v.reno else ''}}>リフォーム済み</option>
     </select>
     <div class="hint">築古でも「リフォーム済み」なら価格・建物評価を調整します</div></div>
   </div>
   <div class="row">
    <div><label>頭金（万円・任意）</label><input name="down" value="{{v.down}}" placeholder="例）500"></div>
    <div><label>駅までバス（分・バス便のみ）</label><input name="bus" value="{{v.bus}}">
      <div class="hint">バス便のときだけ入力</div></div>
   </div>
   <details class="more" style="margin-top:10px">
    <summary>住所から自動で判定できないとき</summary>
    <div class="hint">通常は入力不要です。住所を入れると自動で埋まります。
     空のまま診断しても構いません（その場合、成約事例の絞り込みが粗くなります）。</div>
    <div class="row">
     <div><label>市区町村コード</label><input name="city" value="{{v.city}}" placeholder="住所から自動判定"></div>
     <div><label>町名</label><input name="district" value="{{v.district}}" placeholder="住所から自動判定"></div>
    </div>
   </details>
  </details>

  <button type="submit">この物件を診断する</button>
  <p class="hint" style="margin:10px 0 0">診断された物件は、サービスの改善のために<b>町名まで</b>を記録します（丁目・番地、世帯年収・頭金は記録しません）。<a href="/privacy">くわしく</a></p>
  <div class="hint" style="text-align:center;margin-top:8px">押したあと、公的データを集めるのに10〜30秒ほどかかります（混み合うときは1分ほど）</div>
 </form>

 <form class="card" method="post" action="/parse">
  <label>SUUMO等の文章から、まとめて入力する</label>
  <textarea name="listing" placeholder="例）中古一戸建て 〇〇県〇〇市〇〇町1-2-3 価格3,500万円 土地面積120.00㎡ 建物面積95.00㎡ 4LDK 築2010年 〇〇駅 徒歩12分">{{listing or ''}}</textarea>
  <button class="sub" type="submit">貼り付けから自動入力する</button>
  <div class="hint">URLではなく<b>物件ページの文章</b>を選択してコピーしてください。
   読み取った内容は上の欄に入るので、確認して直せます。<br>
   <a href="/copy-guide">スマホアプリで文字がコピーできない場合</a></div>
 </form>

 <div class="card fixrow">
  <a class="btn sub" href="/sample" style="width:auto">見本の物件で結果を見る</a>
  <span class="muted">物件がまだ決まっていない方へ。採点の中身と出典を、そのまま見られます</span>
 </div>
 <p class="hint" style="text-align:center">
  ※ 本診断は確認できた公的データ範囲のルール計算です。最終判断は現地・専門家確認を前提としてください。</p>
<script>
(function(){
  var form = document.querySelector('form[action="/diagnose"]');
  if(!form) return;
  var addr = form.querySelector('input[name="address"]');
  var city = form.querySelector('input[name="city"]');
  var dist = form.querySelector('input[name="district"]');
  if(!addr || !city) return;
  var last = "";
  function resolve(){
    var a = (addr.value || "").trim();
    if(!a || a === last) return;
    last = a;
    var fd = new FormData();
    fd.append("address", a);
    var ph = city.placeholder;
    city.placeholder = "自動判定中…";
    fetch("/resolve_city", {method:"POST", body: fd})
      .then(function(r){ return r.json(); })
      .then(function(j){
        city.placeholder = ph || "";
        if(j && j.city){ city.value = j.city; }
        if(j && j.district && dist && !dist.value){ dist.value = j.district; }
      })
      .catch(function(){ city.placeholder = ph || ""; });
  }
  addr.addEventListener("change", resolve);
  addr.addEventListener("blur", resolve);
})();
</script>
</div></body></html>
"""


# 見本の物件。丁目までの住所にしてあるのは、採点が座標由来の公的データで
# 成り立つ一方、番地まで書くと実在する誰かの家を指してしまうため。
# 価格・面積・築年は、この住所の実物ではなく、説明のための数字。
SAMPLE_HOUSE = {
    "address": "千葉県船橋市前原西2丁目",
    "price": "3180", "byear": "1998", "land": "110", "building": "95",
    "station": "12", "ptype": "chuko_kodate", "structure": "wood",
    "loan_years": "35", "income": "600", "down": "500",
    "sample": "1",
}


def _example_v():
    """入力欄の初期値。すべて空にする。

    以前ここに小田原の実例を入れていたため、フォームを開いた時点で住所も
    価格も年収も埋まっていた。気づかずにそのまま診断すると、自分の物件では
    ないものの結果が出る。例は placeholder で見せる。
    """
    return dict(address="", price="", byear="", land="", building="",
                city="", district="", station="", bus="",
                ptype="chuko_kodate", income="", down="",
                reno=False, structure="", loan_years="35")


def _v_from_parsed(p):
    def s(x):
        return "" if x is None else str(x)
    return dict(address=s(p.get("address")), price=s(p.get("price_man")),
                byear=s(p.get("byear")), land=s(p.get("land")),
                building=s(p.get("building")), city=s(p.get("city")),
                district=s(p.get("district")), station=s(p.get("station")),
                bus=s(p.get("bus")),
                ptype=p.get("ptype") or "chuko_kodate", income="", down="",
                reno=bool(p.get("renovated")),
                structure=s(p.get("structure")), loan_years="35")


def _parse_banner(p):
    labels = [("price_man", "価格"), ("address", "所在地"), ("land", "土地面積"),
              ("building", "建物面積"), ("byear", "築年"), ("layout", "間取り"),
              ("station", "駅徒歩"), ("city", "市区町村")]
    got = [nm for k, nm in labels if p.get(k) is not None]
    miss = [nm for k, nm in labels if p.get(k) is None]
    b = f"<b>自動入力しました。</b>抽出：{ '・'.join(got) if got else 'なし' }。"
    if miss:
        b += f"　未抽出（手入力してください）：{ '・'.join(miss) }。"
    return b

RESULT = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
{% if sample %}<title>見本の診断結果（中古戸建）｜HOME INDEX</title>
<meta name="description" content="実在の住所で公的データを引いた見本の診断結果です。100点の内訳、成約事例の価格帯、災害リスク、返済額の出し方と出典を、入力せずにそのまま見られます。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/sample">
{% else %}<title>HOME INDEX｜{{s.address}}</title>{% endif %}
<style>
CARD_CSS_PLACEHOLDER
 a.back{color:var(--acc);text-decoration:none;font-size:14px}
 .sub{color:var(--sub);font-size:15px;margin:0 0 6px}
 .hero{background:#fff}
 .hero-score{display:flex;align-items:center;gap:28px;margin-top:20px;flex-wrap:wrap}
 .ring{position:relative;width:132px;height:132px;flex:0 0 auto}
 .ring .num{position:absolute;inset:0;display:flex;flex-direction:column;
   align-items:center;justify-content:center}
 .ring .num b{font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace;
   font-size:36px;font-weight:500;line-height:1}
 .ring .num small{font-size:11px;color:var(--sub);margin-top:2px;letter-spacing:.08em}
 .gradebox{display:flex;flex-direction:column;gap:2px}
 .gletter{font-family:Jost,"Century Gothic",Futura,sans-serif;font-size:54px;
   font-weight:700;line-height:.95;letter-spacing:.02em}
 .gcomment{font-size:15px;font-weight:700;letter-spacing:.02em}
 .verdict{display:inline-block;border-radius:999px;padding:3px 13px;
  font-weight:700;font-size:13px;letter-spacing:.04em;border:1.5px solid currentColor}
 .v-under{color:#166534}.v-fair{color:#075985}
 .v-over{color:#9a3412}.v-none{color:#6b7480}
 .cat{margin:18px 0}
 .cat .top{display:flex;justify-content:space-between;font-size:15px;font-weight:500}
 .cat .top .muted{font-family:"IBM Plex Mono",ui-monospace,monospace;font-size:13px}
 .bar{height:6px;background:#eaeef3;border-radius:999px;overflow:hidden;margin:8px 0 6px}
 .bar>span{display:block;height:100%}
 ul{margin:6px 0 0;padding-left:18px}
 li{margin:3px 0;font-size:15px;line-height:1.9}
 table.pc{table-layout:fixed}
 table.pc th{font-weight:600;color:var(--ink);white-space:normal}
 table.pc thead th{color:var(--sub);font-weight:600;font-size:13px;
   text-align:center;width:23%}
 table.pc thead th:first-child{width:54%}
 table.pc td{text-align:center;font-size:14px;white-space:normal}
 table.pc td.free{color:var(--sub)}
 table.pc .pcs{display:block;font-size:12px;font-weight:400;color:var(--sub);
   line-height:1.6;margin-top:2px}
 ul.seen{list-style:none;padding:0;margin:6px 0 0}
 ul.seen li{display:flex;gap:10px;font-size:14px;line-height:1.75;margin:0;
  padding:8px 0;border-top:1px solid var(--line)}
 ul.seen li b{flex:0 0 38px;color:var(--ink)}
 .savebar{background:#fff;border:0;border-radius:18px;
  padding:18px 22px;margin-top:12px;display:flex;gap:12px;align-items:center;
  flex-wrap:wrap;box-shadow:0 1px 2px rgba(16,24,40,.04),0 10px 26px -14px rgba(16,24,40,.22)}
 .savebar button,.savebar a.b{display:inline-block;padding:12px 22px;
  background:#111;color:#fff;border:0;border-radius:999px;font-weight:700;
  font-size:14px;cursor:pointer;text-decoration:none;font-family:inherit}
 .savebar .why{font-size:14px;color:var(--sub);line-height:1.7;flex:1;
  min-width:200px}
 @media (max-width:560px){
  .savebar{padding:16px;border-radius:16px}
  .score{font-size:44px} .gletter{font-size:46px}
  .hero-score{gap:16px;margin-top:14px} .cat{margin:14px 0}
  .ring{width:112px;height:112px} .ring svg{width:112px;height:112px}
  th,td{white-space:nowrap}
 }
 .only-print{display:none}
 .fixrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:10px 0 0}
 .fixrow .muted{font-size:12px}
 button.fix{width:auto;margin:0;padding:9px 16px;font-size:13px;font-weight:700;
   background:#fff;color:#111;border:1px solid var(--line);border-radius:999px;cursor:pointer}
 button.fix:hover{border-color:#111}
 .asklist{margin:0;padding:0;list-style:none}
 .asklist li{margin-bottom:9px}
 .asklist label{display:flex;gap:10px;align-items:flex-start;cursor:pointer;
   line-height:1.8}
 .asklist input{flex:none;width:16px;height:16px;margin-top:5px}
 /* 聞くことの一覧だけを刷る。結果を全部刷ると、持ち歩きたい1枚が
    何ページもの中に埋もれる。visibility で消すのは、#ask の祖先
    （.wrap や body）を display:none にすると #ask ごと消えるため。 */
 @media print{
   body{background:#fff}
   body *{visibility:hidden}
   #ask, #ask *{visibility:visible}
   #ask{position:absolute;left:0;top:0;width:100%;border:none;
     box-shadow:none;padding:0;margin:0}
   .no-print, .no-print *{visibility:hidden}
   .only-print{display:block;color:#444;font-size:12px;margin:0 0 12px}
   .asklist input{-webkit-appearance:none;appearance:none;
     border:1px solid #888;border-radius:3px}
 }
 /* ---- 案A：まず結論、あとは畳む ---------------------------------- */
 /* 一行の結論。`.verdict` という名前は、売出価格の判定の札がすでに
    使っている。同じ名前を足すと、あとに書いたほうが勝って札が壊れる。
    なお**CSSのコメントは <head> に入って本文と区別がつかない**ので、
    画面に出したくない語をここに書かないこと（実際にテストが落ちた）。 */
 .saying{margin:16px 0 0;font-size:16px;line-height:1.85}
 .saying p{margin:2px 0}
 .saying b{font-weight:700}
 .saying .good b,.saying .good .icb{color:#0284c7}
 .saying .bad b,.saying .bad .icb{color:#dc2626}
 .saying .todo b,.saying .todo .icb{color:#9a3412}
 .saying .icb{margin-right:8px;vertical-align:-.45em}
 .suffwrap{margin-top:14px}
 .suffwrap .lab{display:flex;justify-content:space-between;font-size:12px;
  color:var(--sub);margin-bottom:6px}
 .suffbar{height:8px;border-radius:99px;background:#eef1f4;overflow:hidden}
 .suffbar span{display:block;height:100%;background:#14395C;border-radius:99px}
 .heroacts{display:flex;gap:8px;margin-top:16px;flex-wrap:wrap}
 .heroacts a{flex:1;min-width:140px;text-align:center;text-decoration:none;
  border-radius:999px;padding:13px 10px;font-size:14px;font-weight:700;
  border:1px solid var(--line);color:var(--ink);background:#fff}
 .heroacts a.pri{background:#14395C;color:#fff;border-color:#14395C}
 /* 畳む行。**畳んであることを記号と言葉の両方で出す。**記号だけだと
    気づかれないまま、下の説明が読まれずに終わる。 */
 .rows{margin-top:12px}
 .rows .rowsttl{margin:22px 4px 2px}
 .row{background:var(--card);border-radius:16px;margin-top:8px;
  box-shadow:0 1px 2px rgba(16,24,40,.04),0 10px 26px -16px rgba(16,24,40,.2);
  overflow:hidden}
 /* 開く行と開かない行で、中身の並びは同じにする（Jinjaのマクロで共通化）。 */
 .rowgrid{padding:14px 16px;display:grid;
  grid-template-columns:auto 1fr auto auto;gap:10px;align-items:center}
 details.row>summary{list-style:none;cursor:pointer;
  -webkit-tap-highlight-color:transparent}
 details.row>summary::-webkit-details-marker{display:none}
 details.row>summary:active{background:#f7f9fb}
 .rname{font-weight:700;font-size:15px;min-width:3.6em;display:flex;
  align-items:center;gap:6px;white-space:nowrap}
 .rname .icb{color:#14395C}
 .rbar{height:7px;border-radius:99px;background:#eef1f4;overflow:hidden}
 .rbar span{display:block;height:100%;border-radius:99px}
 .rpts{font-size:13px;color:var(--sub);white-space:nowrap}
 .rwhy{grid-column:1/-1;font-size:13px;color:var(--sub);line-height:1.7;
  margin-top:2px}
 .rbody{padding:2px 16px 18px;border-top:1px solid #f2f4f7;margin-top:6px}
 .rbody h2{margin:14px 0 10px}
 .more{display:flex;align-items:center;gap:5px;font-size:12px;color:var(--sub);
  font-weight:600;white-space:nowrap}
 .chev{width:8px;height:8px;border-right:2px solid #aab2bb;
  border-bottom:2px solid #aab2bb;transform:rotate(45deg) translate(-1px,-1px);
  transition:transform .18s}
 details.row[open] .chev{transform:rotate(-135deg) translate(-1px,-1px)}
 details.row[open] .more .lbl::after{content:"を閉じる"}
 /* 下の固定バー。画像の保存と共有は、いままで6,000px下にあった。 */
 body{padding-bottom:78px}
 .dock{position:fixed;left:0;right:0;bottom:0;z-index:30;
  background:rgba(255,255,255,.94);backdrop-filter:saturate(1.6) blur(12px);
  border-top:1px solid var(--line);
  padding:10px 12px calc(10px + env(safe-area-inset-bottom));display:flex;gap:8px}
 .dock a,.dock button{flex:1;text-align:center;text-decoration:none;
  border-radius:999px;padding:12px 6px;font-size:13.5px;font-weight:700;
  border:1px solid var(--line);color:var(--ink);background:#fff;
  font-family:inherit;cursor:pointer}
 .dock a.pri,.dock button.pri{flex:1.5;background:#14395C;color:#fff;
  border-color:#14395C}
 @media print{ .dock{display:none} }
 BRAND_CSS_PLACEHOLDER
</style></head><body>
BRAND_BAR
<div class="wrap" id="report">
 <a class="back" href="/">← 別の物件を診断</a>

 {% if sample %}
 <div class="card no-print" style="border-color:#111;background:#fffbea">
  <h2 style="margin-top:0">{{ icon("help") }}これは見本の物件です</h2>
  <p class="muted" style="margin:6px 0 10px">
   実在の住所（丁目まで）で公的データを引いていますが、<b>価格・面積・築年は
   説明のための数字</b>で、実際に売られている物件ではありません。
   採点の中身と出典の見え方を、そのままご覧いただくためのものです。</p>
  <p style="margin:0"><a class="btn" href="/buy">自分の物件で診断する</a></p>
 </div>
 {% endif %}

 <div class="card hero">
  BRAND_LOCKUP
  <p class="sub">{{s.address}}</p>
  <h1>{{s.ptype}}　売出 {{price_man}}</h1>
  <p class="muted">{{s.specs}}</p>
  {% if edit %}
  <form method="post" action="{{edit.action}}" class="fixrow no-print">
   {% for k, val in edit.fields.items() %}
   <input type="hidden" name="{{k}}" value="{{val}}">
   {% endfor %}
   <button type="submit" class="fix">入力を修正する</button>
   <span class="muted">数字や住所を直して、もう一度診断できます。入力はそのまま残ります。</span>
  </form>
  {% endif %}
  <div class="hero-score">
   <div class="ring">
    <svg viewBox="0 0 132 132" width="132" height="132">
     <circle cx="66" cy="66" r="58" fill="none" stroke="#e8eef2" stroke-width="12"/>
     <circle class="ring-arc" cx="66" cy="66" r="58" fill="none" stroke="{{grade_color}}" stroke-width="12"
       stroke-linecap="round" stroke-dasharray="{{ring_circ}}" stroke-dashoffset="{{ring_off}}"
       transform="rotate(-90 66 66)"/>
    </svg>
    <div class="num"><b style="color:{{grade_color}}">{{d.total}}</b><small>点 / 100</small></div>
   </div>
   <div class="gradebox">
    <div class="gletter" style="color:{{grade_color}}">{{d.grade}}</div>
    <div class="gcomment" style="color:{{grade_color}}">{{grade_comment}}</div>
   </div>
  </div>
  {% if say.good or say.bad or say.todo %}
  <div class="saying">
   {% if say.good %}<p class="good">{{ icon("check") }}<b>よかったのは</b>　{{say.good|join("・")}}</p>{% endif %}
   {% if say.bad %}<p class="bad">{{ icon("alert") }}<b>気をつけるのは</b>　{{say.bad|join("・")}}</p>{% endif %}
   {% if say.todo %}<p class="todo">{{ icon("help") }}<b>まだ確かめていないこと</b>　{{say.todo}}件</p>{% endif %}
  </div>
  {% endif %}
  <div class="suffwrap">
   <div class="lab"><span>情報充足度</span><span>{{d.suff}}%</span></div>
   <div class="suffbar"><span style="width:{{d.suff}}%"></span></div>
  </div>
  <div class="muted" style="font-size:13px;margin-top:8px"><b>点数ではありません。</b>
   採点に使えた情報の割合です。未確認の項目は点数に入れていません</div>
  {% if say.todo %}
  <div class="heroacts no-print">
   <a class="pri" href="#todo">確かめること {{say.todo}}件</a></div>
  {% endif %}
 </div>

 <div class="card" id="todo">
  {% if d.risks %}
 <h2 style="color:#9a3412">{{ icon("alert") }}重大リスク</h2>
  {% for r in d.risks %}<span class="rsk"><b>［{{r.sev}}］{{r.type}}</b>{% if r.status %}（{{r.status}}）{% endif %}：{{r.ev}}</span>{% endfor %}{% endif %}
  {% if d.strengths %}<h2 style="color:#0ea5e9">{{ icon("check") }}強み</h2><ul class="strong">{% for x in d.strengths %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
  {% if d.weaknesses %}<h2 style="margin-top:20px;color:#dc2626">{{ icon("alert") }}弱み</h2><ul class="weak">{% for x in d.weaknesses %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
  {% if d.confirm %}<h2 style="margin-top:20px">{{ icon("help") }}要確認（情報が足りない項目）</h2><ul>{% for x in d.confirm %}<li>{{x}}</li>{% endfor %}</ul>{% endif %}
  <p class="foot">{{d.comment}}</p>
 </div>
 RECENT_CARD_PLACEHOLDER
 {% if save %}
 <div class="savebar">
  {% if save.logged_in %}
   <form method="post" action="/save" style="margin:0">
    <input type="hidden" name="snap" value="{{save.token}}">
    <button type="submit">この結果を保存する</button>
   </form>
   <span class="why">保存すると、他の物件と項目ごとに並べて比べられます。
    <a href="/mypage">保存した物件を見る</a></span>
  {% else %}
   <style>
   .savemail{flex:1 1 320px;margin:0}
   .savemail .sm-h{display:block;font-weight:700;font-size:15px;margin:0 0 8px}
   .savemail .sm-row{display:flex;gap:8px;flex-wrap:wrap}
   .savemail input[type=email]{flex:1 1 200px;min-width:0;padding:11px 12px;
    border:1px solid #d0d5dd;border-radius:10px;font-size:16px;font-family:inherit}
   </style>
   <form method="post" action="/save/mail" class="savemail" id="save">
    <input type="hidden" name="snap" value="{{save.token}}">
    <span class="sm-h">この結果を保存する（メールアドレスだけ）</span>
    <span class="sm-row"><input type="email" name="email" required
      autocomplete="email" placeholder="you@example.com" aria-label="メールアドレス">
     <button type="submit">保存用のリンクを送る</button></span>
   </form>
   <span class="why">届いたリンクを押すと、保存が終わり、会員登録も済みます。
    保存した物件は、項目ごとに並べて比べられます。PROの契約前チェックも
    1物件ぶん無料で作れます（使う物件は、本命が決まってから選べます）。</span>
  {% endif %}
 </div>
 {% endif %}





{% macro rowhead(cat) %}
   <span class="rname">{{ cat_icon(cat.name) }}{{cat.name}}</span>
   <span class="rbar"><span style="width:{{cat.pct}}%;background:{{cat.color}}"></span></span>
   <span class="rpts">{{cat.points}} / {{cat.weight}}</span>
   {% if cat.fold %}<span class="more"><span class="lbl">詳しく</span><i class="chev"></i></span>
   {% else %}<span></span>{% endif %}
   <span class="rwhy">{{cat.reason}}</span>
{% endmacro %}
 {% if pro %}
 <div class="card">
  <div class="banner">
   <b>PRO診断：情報充足度 {{pro.free_suff}}% → {{pro.suff}}%</b>
   （総合 {{pro.free_total}}点 → {{pro.total}}点／{{"%+d"|format(pro.diff)}}点）<br>
   <span class="muted">点数が動いたのは、無料診断では評価に入れていなかった項目に回答があったためです。成約事例の価格帯は無料診断と同じ計算です。</span>
  </div>
 </div>
 {% endif %}
 <div class="rows">
  <h2 class="rowsttl">{{ icon("trend") }}スコア内訳</h2>
  {% for cat in cats %}
  {% if cat.fold %}
  <details class="row">
   <summary class="rowgrid">{{ rowhead(cat) }}</summary>
   <div class="rbody">
    {% if cat.name == "価格" %}
  <h2>{{ icon("yen") }}価格評価</h2>
  {% if p.has %}
   <p style="margin:4px 0"><span class="verdict {{p.vclass}}">{{p.verdict}}</span>
     <span class="muted">（中央値比 {{p.dev}}%）</span></p>
   <p style="font-size:22px;font-weight:700;margin:8px 0">
     <span style="font-size:13px;font-weight:400">成約事例の価格帯</span> {{p.low}} 〜 {{p.high}}<span class="muted" style="font-size:14px">（中央値 {{p.mid}}）</span></p>
   <p class="muted">推定の確かさ <b>{{p.conf}}</b> ・ 参考にした成約 {{p.count}}件 ・ 価格のばらつき {{p.disp}}%<br>
     1㎡あたりの中央値　建物 {{p.ub}}　土地 {{p.ul}}</p>
   {% if p.same %}
   <div class="banner" style="margin:10px 0">
    <b>同じ建物の可能性がある成約 {{p.same|length}}件</b>
    <span class="muted">（{{p.same_label}}）</span>
    <table style="margin-top:6px"><tr><th>成約時期</th><th>専有</th>
     <th style="text-align:right">成約価格</th><th style="text-align:right">㎡単価</th></tr>
    {% for c in p.same %}<tr><td>{{c.period}}</td><td>{{c.area}}㎡</td>
     <td style="text-align:right">{{c.price}}</td>
     <td style="text-align:right">{{c.unit}}</td></tr>{% endfor %}</table>
    <div class="muted" style="font-size:13px;margin-top:6px">
     取引価格情報に建物名は含まれないため、同一マンションとは断定できません。
     町名と築年が一致する成約を集めたものです。</div>
   </div>
   {% endif %}
   {% if p.comps %}
   <div class="tablewrap">
   <table><tr><th>町名</th><th>築年</th><th>土地/建物</th><th>成約</th><th>類似</th><th>→この物件に換算</th></tr>
    {% for c in p.comps %}<tr><td>{{c.d}}</td><td>{{c.y}}</td><td>{{c.l}}/{{c.b}}㎡</td>
     <td>{{c.price}}</td><td>{{c.sim}}</td><td>{{c.est}}</td></tr>{% endfor %}</table>
   </div>
   {% endif %}
  {% else %}
   <p class="muted" data-price="none">{{p.why|safe}}</p>
  {% endif %}
    {% endif %}
    {% if cat.name == "立地" and enr %}
  <h2>{{ icon("pin") }}立地・防災・人口</h2>
  <p class="muted" style="margin:2px 0 4px">用途地域：{{enr.use_district}}　／　人口：{{enr.population}}（動向 {{enr.trend}}）</p>
  {% if enr.districts %}<p class="muted" style="margin:2px 0 0">学区：{{enr.districts}}</p>{% endif %}
  {% if enr.facilities %}<p class="muted" style="margin:2px 0 8px">周辺施設：{{enr.facilities}}</p>{% endif %}
  {% for label,val,kind in enr.hazard_items %}<span class="hz hz-{{kind}}">{{label}}：{{val}}</span>{% endfor %}
    {% endif %}
    {% if cat.name == "資金" %}
  <h2>{{ icon("wallet") }}住宅ローン（無料版：月々返済額まで）</h2>
  <p style="margin:4px 0">借入額 {{loan.principal}}（頭金 {{loan.down}}） 金利{{loan.rate}}% {{loan.years}}年</p>
  <p style="font-size:20px;font-weight:700;margin:6px 0">月々 約 {{loan.monthly}}
    {% if loan.extra %}<span class="muted" style="font-size:14px">＋ 管理費・修繕積立金 {{loan.extra}}</span>{% endif %}</p>
  {% if loan.extra %}<p style="font-size:18px;font-weight:700;margin:2px 0 6px">
    実質の月額負担 約 {{loan.total_monthly}}
    {% if loan.burden %}<span class="muted" style="font-size:14px">／ 負担率 {{loan.burden}}%（管理費等込み）</span>{% endif %}</p>
  {% elif loan.burden %}<p class="muted" style="font-size:14px;margin:2px 0 6px">返済負担率 {{loan.burden}}%</p>{% endif %}
HH_RESULT_PLACEHOLDER
    {% endif %}
   </div>
  </details>
  {% else %}
  <div class="row rowgrid">{{ rowhead(cat) }}</div>
  {% endif %}
  {% endfor %}
 </div>

  {% if handover %}
  <div class="card" data-html2canvas-ignore id="pro" style="border-color:#111">
   <h2 style="margin-top:0">{{ icon("sparkle") }}無料でここまで／PROでここまで</h2>
   <div class="tablewrap">
    <table class="pc">
     <thead><tr><th></th><th>無料</th><th>PRO</th></tr></thead>
     <tbody>
      {# 2026-10-23。PROで実際に出るものを並べる。行は短く、例は小さく添える。 #}
      <tr><th>採点・成約事例の価格帯<span class="pcs">計算は無料もPROも同じ</span></th>
       <td class="free">○</td><td>○</td></tr>
      <tr><th>内見・書類の答えを点数に反映<span class="pcs">{% if pc_kind == 'mansion' %}修繕の履歴・管理・滞納・専有部の状態など{% else %}雨漏り・シロアリ・設備・境界・越境など{% endif %}</span></th>
       <td class="free">—</td><td>○</td></tr>
      <tr><th>情報充足度</th>
       <td class="free">{{d.suff}}%</td><td>上がる</td></tr>
      <tr><th>回答からの重大リスク判定<span class="pcs">再建築・境界・越境など</span></th>
       <td class="free">—</td><td>○</td></tr>
      <tr><th>手取り・教育費で見た返済<span class="pcs">無料は税込年収で計算</span></th>
       <td class="free">—</td><td>○</td></tr>
      <tr><th>仲介業者に聞くこと・重説で読む欄</th>
       <td class="free">—</td><td>○</td></tr>
      <tr><th>契約前チェック（PDF）<span class="pcs">上の2つと資金計画を1冊に</span></th>
       <td class="free">—</td><td>○</td></tr>
      {% if pc_kind == 'new' %}<tr><th>新築の確認<span class="pcs">検査済証の日付・10年の責任・アフターサービス</span></th>
       <td class="free">—</td><td>○</td></tr>{% endif %}
      <tr><th>結果の保存</th>
       <td class="free">{{pc_save}}件</td><td>無制限</td></tr>
     </tbody>
    </table>
   </div>
   <p class="muted" style="margin:10px 0 0">
    「無料」の列は、この診断の実際の数字です。価格の計算と採点の仕方は無料も
    PROも同じで、PROで甘くなることはありません。<br>
    資金計画は、諸費用の内訳・金利が上がった場合・繰上返済・住宅ローン控除・
    引渡日の精算金まで出します。
   </p>
   {% if plan_price %}
   <p class="muted" style="margin:10px 0 0"><b>PRO　{{plan_price}}</b>
    ／ お申し込みにログインは要りません。会員登録（メールアドレスだけ）を
    すると、1物件だけ無料で試せます。1回払いで、自動更新はありません。</p>
   {% endif %}
   PLAN_LINKS_PLACEHOLDER
  </div>

  <div class="card" data-html2canvas-ignore style="border-color:#111">
   <h2 style="margin-top:0">{{ icon("check") }}契約の前に、つぶしておくこと</h2>
   <ul class="unk">{% for u in handover_unknowns.split("・") %}<li>{{u}}<span>未確認</span></li>{% endfor %}</ul>
   <p style="margin:0 0 10px">この物件は、上の項目が未確認のままです。PROでは、
    <b>この物件について</b>ここまで出します。</p>
   <ul class="seen" style="margin:0">
    <li><b>聞く</b><span><b>仲介業者に聞くことの一覧。</b>{% if preview and preview.q_count %}この物件では
     <b>{{preview.q_count}}問</b>です。1問目は「{{preview.q_first}}」。{% endif %}そのまま見せて
     答えてもらえる形で出します。内見や商談に持っていけます。</span></li>
    <li><b>読む</b><span><b>重要事項説明書の、どこを見るか。</b>{% if preview and preview.d_count %}この物件では
     <b>{{preview.d_count}}か所</b>です。たとえば「{{preview.d_where}}」の欄は、
     {{preview.d_why}}{% else %}契約の直前に
     30ページ近いものを渡され、その場で読み上げられます。{% endif %}この物件で効く欄を、
     <b>根拠の条文つき</b>で先に絞っておけます。</span></li>
    <li><b>直す</b><span>答えが分かった項目は<b>点数に反映</b>されます
     （いまの情報充足度は {{d.suff}}%）。答えられなかった項目は消えず、
     「聞くこと」に回ります。</span></li>
   </ul>
   <p class="foot">入力済みの内容はそのまま引き継がれます。
    点数の付け方は無料もPROも同じで、PROで採点が甘くなることはありません。</p>
   {% if plan_price %}
   <div class="pbox"><div class="pl"><b>{{plan_price}}</b><span>90日間</span>
    <span>物件はいくつでも</span><span>自動更新なし</span></div>
    <p class="muted">1回払いで、自動更新はありません。お申し込みにログインは要りません。
     会員登録（メールアドレスだけ）をすると、1物件だけ無料で試せます。</p></div>
   {% endif %}
   <form method="post" action="{{handover_action}}">
    {% for k, val in handover.items() %}
    <input type="hidden" name="{{k}}" value="{{val}}">
    {% endfor %}
    <button type="submit" class="ctab">この物件の契約前チェックを作る（PRO）</button>
   </form>
  </div>
  {% endif %}

  {% if finance_carry %}
  <div class="card" data-html2canvas-ignore id="finance" style="border-color:#111">
   {% if pro %}
   <h2 style="margin-top:0">{{ icon("doc") }}契約前チェック（PDF）</h2>
   <p class="muted" style="margin:6px 0 10px">
    重要事項説明と契約の前に、手元に置いておく1冊です。この物件の点数と
    注意すること、<b>仲介業者に聞くこと（回答を書き込む欄つき）</b>、重要事項
    説明書で読む欄、諸費用まで含めた資金計画を、1つのPDFにまとめます。</p>
   <form method="post" action="/pro/finance.pdf">
    {% for k, val in finance_carry.items() %}
    <input type="hidden" name="{{k}}" value="{{val}}">
    {% endfor %}
    <button type="submit">契約前チェックを作る（PDF）</button>
   </form>
   <p class="muted" style="margin:10px 0 0">頭金や金利、土地と建物の内訳を変えて
    から作るときは、下の資金計画から作ってください。</p>
   {% else %}
   <h2 style="margin-top:0">{{ icon("doc") }}契約前チェック（PRO）</h2>
   <p class="muted" style="margin:6px 0 10px">
    重要事項説明と契約の前に、手元に置いておく1冊（PDF）を、この物件について
    作ります。仲介業者に聞くこと（回答を書き込む欄つき）、重要事項説明書で
    読む欄、諸費用・金利が上がった場合・住宅ローン控除まで入れた資金計画を
    まとめたものです。<b>この物件の価格・面積・築年・借入条件は引き継がれます。</b>
   </p>
   <!-- 見本の中身を、押す前に見せる（2026-11-28）。画像は tools/make_pro_sample.py で
        /sample/finance.pdf から作る。 -->
   <style>
    .pdfprev{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:4px 0 0;text-decoration:none}
    .pdfprev img{width:100%;height:auto;border:1px solid #e1e5eb;border-radius:6px;
      box-shadow:0 2px 8px rgba(12,27,42,.08);background:#fff}
    .trialmail{display:block;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;
      padding:12px 14px;margin:0 0 12px;font-size:14px;line-height:1.85}
    .trialmail .tmrow{display:flex;flex-direction:column;gap:8px;margin:8px 0 6px}
    .trialmail input[type=email]{width:100%;box-sizing:border-box;font-size:16px;
      padding:11px 12px;border:1px solid #cfd6de;border-radius:8px}
    .trialmail button{width:100%;padding:12px 14px;font-size:15px}
   </style>
   <a class="pdfprev" href="/sample/finance.pdf" target="_blank" rel="noopener">
    <img src="/static/pro_sample_p1.png" alt="契約前チェックの見本：仲介業者に聞くことの一覧" loading="lazy">
    <img src="/static/pro_sample_p3.png" alt="契約前チェックの見本：資金の全体像と諸費用の内訳" loading="lazy">
   </a>
   <p class="muted" style="margin:6px 0 12px;font-size:13px">見本のPDF（実在しない物件）の1ページ目と3ページ目です。
    <a href="/sample/finance.pdf">見本（PDF）を開く</a>　・
    <a href="/sample/finance">資金計画の見本を見る</a></p>
   {% if trial_state == 'guest' %}
   <form method="post" action="/trial/mail" class="trialmail">
    {% for k, val in finance_carry.items() %}
    <input type="hidden" name="{{k}}" value="{{val}}">
    {% endfor %}
    <b>メールアドレスだけで、この物件の契約前チェックを無料で作れます</b>（1物件だけ）。
    <span class="muted">届いたリンクを開くと、資金計画の画面が開き、PDFまで作れます。
     会員登録もリンクを開いたときに済みます。</span>
    <div class="tmrow"><input type="email" name="email" required autocomplete="email"
      placeholder="メールアドレス"><button type="submit">リンクを受け取る</button></div>
    <span class="muted" style="font-size:12px">本命がまだなら、使わずにおけます。下の「この結果を保存する」で
     マイページに残しておけば、契約が近づいたときに戻ってきて作れます。</span>
   </form>
   {% elif trial_state == 'unused' %}
   <div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;padding:12px 14px;margin:0 0 12px;font-size:14px;line-height:1.85">
    <b>この物件で、契約前チェックを無料で作れます</b>（1物件だけのお試し）。
    下のボタンを押すと、この物件がお試しの物件になります。
    お試しは使うまで減らないので、本命が決まってから使うこともできます。
   </div>
   {% endif %}
   {% endif %}
   {% if plan_price %}
   <p style="margin:12px 0 0"><b>{{plan_price}}</b>
    <span class="muted">／ 上の詳細診断と同じPROに含まれます。</span></p>
   {% endif %}
   <form method="post" action="/pro/finance_start">
    {% for k, val in finance_carry.items() %}
    <input type="hidden" name="{{k}}" value="{{val}}">
    {% endfor %}
    <button type="submit"{% if pro %} class="ghost"{% endif %}>{% if pro %}資金計画の条件を変えてから作る{% else %}契約前チェックを作る（PRO）{% endif %}</button>
   </form>
  </div>
  {% endif %}




  {% if disc %}
  <div class="card" id="juyo">
   <h2 style="margin-top:0">{{ icon("doc") }}重要事項説明書の、どこを見るか（{{disc|length}}件）</h2>
   <p class="only-print">{{s.address}}　{{s.ptype}}　{{price_man}}</p>
   <p class="muted no-print" style="margin:6px 0 10px">
    重要事項説明書は契約の直前に渡され、その場で読み上げられます。
    <b>先に読む場所を絞っておくためのものです。</b>
    上の診断で分かったことから、この物件で特に効く欄を並べました。
    良し悪しは書いていません。どこに何が書かれるかまでです。
   </p>
   <ol class="asklist">
    {% for p in disc %}
    <li><label><input type="checkbox"><span><b>{{p.where}}</b>
     <span class="muted">（{{p.law}}）</span><br>{{p.why}}</span></label></li>
    {% endfor %}
   </ol>
   <p class="no-print" style="margin:14px 0 0">
    <button type="button" class="sub" onclick="window.print()">この一覧だけ印刷する</button>
   </p>
   <p class="muted no-print" style="font-size:13px;margin:8px 0 0">
    条文は e-Gov 法令検索で確かめたものです。担当者にそのまま
    「第何号の欄を見せてください」と言えます。
   </p>
  </div>
  {% endif %}

  {% if questions %}
  <div class="card" id="ask">
   <h2 style="margin-top:0">{{ icon("people") }}仲介業者に聞くこと（{{questions|length}}件）</h2>
   <p class="only-print">{{s.address}}　{{s.ptype}}　{{price_man}}</p>
   <p class="muted no-print" style="margin:6px 0 10px">
    {{questions_note}}
    下の質問をそのまま仲介業者にお伝えください。
    答えが分かったらもう一度診断すると、情報充足度が上がります。
   </p>
   <ol class="asklist">
    {% for q in questions %}
    <li><label><input type="checkbox"><span>{{q}}</span></label></li>
    {% endfor %}
   </ol>
   <p class="no-print" style="margin:14px 0 0">
    <button type="button" class="sub" onclick="window.print()">この一覧だけ印刷する</button>
   </p>
   <p class="muted no-print" style="font-size:13px;margin:8px 0 0">
    内見や商談に持っていけます。チェックは印刷の前に付けるためのもので、
    どこにも保存されません。
   </p>
  </div>
  {% endif %}

 <div class="card">
  <h2>この診断が見ているもの</h2>
  <ul class="seen">
   <li><b>価格</b><span>近隣の実際の取引価格から価格帯を出し、割安・適正・割高を判定</span></li>
   <li><b>防災</b><span>洪水・土砂災害・津波・高潮の指定区域と用途地域を確認</span></li>
   <li><b>資金</b><span>年収と頭金から月々の返済額と返済負担率を試算</span></li>
  </ul>
  <p class="foot">点数はすべてルール計算で、AIが価格や点数を決めることはありません。
   取得できなかった項目は点数に反映せず、上の「要確認」に表示しています。</p>
 </div>

 {% if not sample %}{{ referral_block(s.address, "mansion" if pc_kind == "mansion" else "buy") }}{{ group_bridge("result") }}{% endif %}
 {% if warnings %}<p class="foot">{% for w in warnings %}・{{w}}<br>{% endfor %}</p>{% endif %}
 <div class="foot" style="background:#f9fafb;border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin-top:8px">
  <b>免責</b>：本サービスはAIと公的データにもとづく<b>参考情報</b>であり、不動産の価値・適法性・
  再建築可否・取引の可否を保証するものではありません。成約事例の価格帯は類似事例からの目安で、
  実際の価格・契約条件・重要事項は、宅地建物取引士など有資格の専門家の確認を前提としてください。
  掲載データは取得時点のもので、最新性・正確性を保証しません。
 </div>
 <p class="foot" style="text-align:center">HOME INDEX｜購入診断 — 全国対応。周辺施設・建物内部状態など一部は今後拡充</p>
 <p class="foot" style="text-align:center;font-weight:700;color:#111;font-size:13px">
  homeindex.jp　住まいを100点で採点します</p>
</div>
<div class="dock no-print" data-html2canvas-ignore>
 {% if dock.share %}
 <button onclick="saveReport()" type="button">{{ icon("image") }} 画像</button>
 <button onclick="shareReport()" type="button">{{ icon("share") }} 共有</button>
 {% endif %}
 {% if dock.cta %}<a class="pri" href="{{dock.cta}}">{{dock.cta_text}}</a>{% endif %}
</div>
<div class="wrap" style="padding-top:0">
<script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
<script>
async function makeReportImage(){
  const el=document.getElementById('report');
  // 畳んだ <details> の中身は描かれない。撮る前に全部開き、
  // 閉じていたものだけ元に戻す（開いていたものは開いたままにする）。
  const shut=[...el.querySelectorAll('details:not([open])')];
  shut.forEach(d=>d.open=true);
  try{
    const canvas=await html2canvas(el,{scale:2,backgroundColor:'#ffffff',useCORS:true});
    return await new Promise(res=>canvas.toBlob(res,'image/png'));
  } finally { shut.forEach(d=>d.open=false); }
}
async function saveReport(){
  const blob=await makeReportImage();
  const url=URL.createObjectURL(blob);
  const a=document.createElement('a');
  a.href=url;a.download='HOME INDEX_診断結果.png';a.click();
  URL.revokeObjectURL(url);
}
async function shareReport(){
  try{
    const blob=await makeReportImage();
    const file=new File([blob],'HOME INDEX_診断結果.png',{type:'image/png'});
    if(navigator.canShare&&navigator.canShare({files:[file]})){
      await navigator.share({files:[file],title:'HOME INDEX 診断結果',
        text:'住まいを100点で採点しました。',
        url:'https://homeindex.jp/?from=share'});
    }else{
      await saveReport();
      alert('この端末は共有に未対応のため、画像を保存しました。');
    }
  }catch(e){}
}

/* 点数を0から数え上げ、輪を空から描く。
   サーバーが出したままの数字が最初から入っているので、この処理が
   動かなくても表示は正しい。動かすときだけ0に戻して始める。 */
(function(){
  if (window.matchMedia &&
      matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  var num = document.querySelector(".ring .num b");
  var arc = document.querySelector(".ring-arc");
  if (!num || !arc) return;
  var total = parseInt(num.textContent, 10);
  var circ = parseFloat(arc.getAttribute("stroke-dasharray"));
  var off = parseFloat(arc.getAttribute("stroke-dashoffset"));
  if (isNaN(total) || isNaN(circ) || isNaN(off)) return;
  num.textContent = "0";
  arc.setAttribute("stroke-dashoffset", circ);
  var t0 = null, dur = 900;
  function step(t){
    if (t0 === null) t0 = t;
    var p = Math.min(1, (t - t0) / dur);
    var e = 1 - Math.pow(1 - p, 3);      /* 終わりに向けて減速する */
    num.textContent = Math.round(total * e);
    arc.setAttribute("stroke-dashoffset", circ - (circ - off) * e);
    if (p < 1) { requestAnimationFrame(step); }
    else { num.textContent = total; arc.setAttribute("stroke-dashoffset", off); }
  }
  requestAnimationFrame(step);
})();
</script>
</div></body></html>
"""

# 比較表の下に置くリンク。料金表（/plan）はアカウント機能が無いと「準備中」に
# なるので、そのときは出さない。資金計画の見本は会員でなくても見られる。
_PLAN_LINKS = ('<p style="margin:12px 0 0">'
               + ('<a href="/plan">無料とPROのちがいを詳しく見る</a>　・　'
                  if accounts_on() else '')
               + '<a href="/sample/finance">資金計画の見本を見る</a></p>')

# ブランドのCSS/ヘッダー・フッターをテンプレートへ差し込む
FORM = (FORM.replace("CARD_CSS_PLACEHOLDER", CARD_CSS)
        .replace("BRAND_CSS_PLACEHOLDER", BRAND_CSS)
        .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
        .replace("BRAND_BAR", brand_bar())
        .replace("</div></body></html>", FOOTER + "</div></body></html>"))
RESULT = (RESULT.replace("CARD_CSS_PLACEHOLDER", CARD_CSS)
          .replace("HH_RESULT_PLACEHOLDER", HH_RESULT)
          .replace("RECENT_CARD_PLACEHOLDER", RECENT_CARD)
          .replace("BRAND_CSS_PLACEHOLDER", BRAND_CSS)
          .replace("PLAN_LINKS_PLACEHOLDER", _PLAN_LINKS)
          .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
          .replace("BRAND_BAR", brand_bar())
          .replace("BRAND_LOCKUP", brand_lockup())
          .replace("</div></body></html>", FOOTER + "</div></body></html>"))


# ---- トップページ（LP）----------------------------------------------
# 診断そのものは /buy。ここは「何のサービスか」を説明して診断へ送る入口。
# 背景の地形図はcanvasで毎回描いている（画像ファイルを持たない）。
LP = """<!doctype html><html lang="ja"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>住宅購入の診断ツール｜物件を公的データで100点採点｜HOME INDEX</title>
<meta name="description" content="中古戸建・マンション・土地の購入前に、価格・災害リスク・住宅ローン返済を国土交通省の成約データなど公的データから100点で採点する無料の診断ツール。建物の検査（インスペクション）ではありません。会員登録不要。物件は売りません。">
<!-- Google Search Console の所有権確認。トップページに置く必要がある。外すと確認が外れるので消さないこと。 -->
<meta name="google-site-verification" content="tER7-_YVLyWZvwij74TSUG5JBXrwLA9Z8xQ2GdtbRLc">
<link rel="canonical" href="CANONICAL_URL">
<meta property="og:type" content="website">
<meta property="og:site_name" content="HOME INDEX">
<meta property="og:title" content="この家、かっていい？｜戸建・マンション・土地を無料で100点診断 HOME INDEX">
<meta property="og:description" content="気になる戸建・マンション・土地の価格・災害リスク・住宅ローン返済を、国土交通省の成約データなど公的データから100点で採点します。会員登録不要・無料。物件は売りません。">
<meta property="og:url" content="CANONICAL_URL">
<meta property="og:image" content="CANONICAL_URLstatic/ogp.png?v=1">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="この家、かっていい？ 買う前に、データで答え合わせ。HOME INDEX">
<script type="application/ld+json">
{"@context":"https://schema.org","@graph":[
{"@type":"Organization","@id":"CANONICAL_URL#org","name":"HOME INDEX","url":"CANONICAL_URL",
 "alternateName":["HOMEINDEX","ホームインデックス","ホーム インデックス"],
 "logo":"CANONICAL_URLstatic/icon-180.png",
 "sameAs":["https://www.instagram.com/home_index_/","https://www.tiktok.com/@home_index",
           "https://www.threads.com/@home_index_"]},
{"@type":"WebSite","@id":"CANONICAL_URL#site","name":"HOME INDEX","url":"CANONICAL_URL",
 "alternateName":["HOMEINDEX","ホームインデックス","ホーム インデックス"],
 "inLanguage":"ja","publisher":{"@id":"CANONICAL_URL#org"}},
{"@type":"WebApplication","name":"HOME INDEX 購入診断","url":"CANONICAL_URLbuy",
 "applicationCategory":"FinanceApplication","operatingSystem":"Web","inLanguage":"ja",
 "isAccessibleForFree":true,
 "offers":{"@type":"Offer","price":"0","priceCurrency":"JPY"},
 "description":"中古戸建の価格・立地・災害リスク・住宅ローン返済を公的データから100点で採点する無料の診断ツール。",
 "publisher":{"@id":"CANONICAL_URL#org"}},
{"@type":"FAQPage","mainEntity":[
{"@type":"Question","name":"本当に無料ですか。あとから請求されませんか。","acceptedAnswer":{"@type":"Answer","text":"購入診断（戸建・マンション・土地）は無料で、会員登録も要りません。診断のあとに請求が来ることはありません。有料なのは、申し込んだ方だけが使うPRO（90日パス・1回払い・自動更新なし）で、申し込まない限り料金は発生しません。物件の仲介やローンの紹介も行わないため、診断後に営業の連絡が来ることもありません。"}},
{"@type":"Question","name":"PROは何が違いますか。試せますか。","acceptedAnswer":{"@type":"Answer","text":"PROでは、内見や書類で分かったことを入れて診断し直し、重要事項説明の日に持っていく「契約前チェック」（PDF）を物件ごとに作れます。仲介業者に聞くこと、重要事項説明書で読む欄、諸費用まで含めた資金計画を1冊にまとめたものです。会員登録（メールアドレスだけ）をすると、1物件だけ無料で試せます。料金はプランの画面に書いています。"}},
{"@type":"Question","name":"入力した年収や住所は保存されますか。","acceptedAnswer":{"@type":"Answer","text":"診断の計算に使うだけで、営業目的では利用しません。詳細はプライバシーポリシーに記載しています。気になる場合は、年収や頭金を概算で入力しても価格・リスクの診断は機能します。"}},
{"@type":"Question","name":"物件のURLを貼れば診断できますか。","acceptedAnswer":{"@type":"Answer","text":"URLではなく、物件ページに書かれている説明文（価格・所在地・面積・築年・駅徒歩など）をコピーして貼り付けてください。ご自身がコピーした情報を解析する形をとっています。販売図面のPDFも、開いて文字をコピーすれば同じように読み取れます。"}},
{"@type":"Question","name":"新築でも診断できますか。","acceptedAnswer":{"@type":"Answer","text":"できます。新築は近隣の新築成約事例を優先し、土地相当分と建物相当分を分けて価格を推定します。中古とは類似度の重み付けを変えています。"}},
{"@type":"Question","name":"マンションには対応していますか。","acceptedAnswer":{"@type":"Answer","text":"対応しています。所在階・向き・専有面積あたりの単価など戸建とは評価軸が違うため、別の診断として用意しています。管理費と修繕積立金も、国土交通省のガイドラインの目安と照らして評価に含めています。"}},
{"@type":"Question","name":"点数が低い物件は、買ってはいけないということですか。","acceptedAnswer":{"@type":"Answer","text":"違います。点数は「その価格と条件が、公的データから見てどのあたりに位置するか」を示すものです。低い点数は、値引き交渉の材料や、事前に確認すべき項目のリストとして使ってください。最終的な判断は、現地の確認と専門家への相談のうえで行ってください。"}}
]}]}
</script>
<meta name="twitter:card" content="summary_large_image">
LP_FONT_LINK_PLACEHOLDER
ICON_LINKS_PLACEHOLDER

<style>
:root{
  --ground:#F1F3F6; --surface:#FFFFFF; --surface-2:#F6F8FA;
  --ink:#14181D; --sub:#68707B; --line:#E1E5EB; --line-strong:#C6CED7;
  --accent:#14395C; --accent-ink:#F0EEE9; --accent-soft:#E6EDF4;
  --spark:#9A6A12; --good:#2E6F4E; --warn:#8A6512;
  --shadow:0 1px 2px rgba(20,24,29,.05);
  --shadow-lift:0 10px 30px -18px rgba(12,27,42,.45);
  /* ヒーローは明暗どちらでも同じ表情にする（意図的な単一テーマ） */
  --hero-bg:#0C1B2A; --hero-bg-2:#112537;
  --paper:#F0EEE9; --paper-dim:rgba(240,238,233,.70);
  --pin:#E0A83F;
}
/* サイトの他ページ（/buy・結果・規約）が明るい配色のみなので、LPも明るい配色に固定する。
   ヒーローとCTAバンドの濃紺は、テーマ切替ではなく意匠として常に濃紺。 */

*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0; background:var(--ground); color:var(--ink);
  font-family:"Zen Kaku Gothic New","Hiragino Kaku Gothic ProN",Meiryo,sans-serif;
  font-size:15px; line-height:1.9; -webkit-font-smoothing:antialiased;
}
h1,h2,h3{margin:0; text-wrap:balance}
a{color:inherit}
:focus-visible{outline:2px solid var(--spark); outline-offset:3px; border-radius:4px}

.wrap{max-width:780px; margin:0 auto; padding:0 20px}
.eyebrow{
  font-family:"IBM Plex Mono",ui-monospace,monospace;
  font-size:11px; letter-spacing:.16em; color:var(--sub);
  text-transform:uppercase; margin:0 0 14px;
}

/* ---------- 固定ヘッダー（ヒーロー上では透過） ---------- */
.bar{
  position:fixed; top:0; left:0; right:0; z-index:30;
  background:var(--surface); color:var(--ink);
  border-bottom:1px solid var(--line);
  transition:background .25s ease, color .25s ease, border-color .25s ease;
}
.bar.is-top{background:transparent; color:var(--paper); border-bottom-color:transparent}
.bar-in{max-width:780px; margin:0 auto; padding:10px 20px; display:flex; align-items:center; justify-content:space-between; gap:10px}
.lock{display:flex; align-items:center; gap:8px; text-decoration:none; color:inherit}
.hi-sym{width:24px; height:24px; flex:0 0 auto}
.hi-wm{font-family:Jost,"Century Gothic",Futura,"Avenir Next","Helvetica Neue",Arial,sans-serif;
  letter-spacing:.16em; white-space:nowrap; line-height:1; font-size:15px; color:inherit}
.hi-wm b{font-weight:700}
.hi-wm i{font-style:normal; font-weight:300}
.bar-right{display:flex; align-items:center; gap:10px}
.chip{
  font-size:10.5px; font-weight:700; letter-spacing:.06em; color:inherit;
  border:1px solid currentColor; border-radius:999px; padding:3px 9px; white-space:nowrap; opacity:.8;
}
.burger{width:26px; height:24px; padding:5px 3px; background:none; border:0; cursor:pointer; display:flex; flex-direction:column; justify-content:space-between; color:inherit}
.burger span{display:block; height:2px; background:currentColor; border-radius:2px; transition:transform .18s ease,opacity .18s ease}
.burger.is-open span:nth-child(1){transform:translateY(6px) rotate(45deg)}
.burger.is-open span:nth-child(2){opacity:0}
.burger.is-open span:nth-child(3){transform:translateY(-6px) rotate(-45deg)}
.menu{max-width:780px; margin:0 auto; padding:2px 20px 10px; display:flex; flex-direction:column; border-top:1px solid var(--line)}
.menu[hidden]{display:none}
.menu a{display:flex; align-items:center; gap:11px; padding:11px 2px; font-size:14px; text-decoration:none; border-bottom:1px solid var(--line)}
.menu a .icb{color:var(--accent)}
.ic{width:1.15em; height:1.15em; flex:0 0 auto; vertical-align:-.2em; fill:none; stroke:currentColor; stroke-width:1.8; stroke-linecap:round; stroke-linejoin:round}
/* アイコンは角の丸い四角い枠に入れる（src/icons.py と同じ指定） */
.icb{display:inline-flex; align-items:center; justify-content:center; width:1.9em; height:1.9em; border-radius:.55em; flex:0 0 auto; vertical-align:middle;
  background:rgba(20,57,92,.08); background:color-mix(in srgb,currentColor 12%,transparent)}
.icb .ic{width:1.1em; height:1.1em; vertical-align:0}
/* 安心できる点は、文字の列ではなく小札で並べる（2026-11-08） */
.pills{display:flex; flex-wrap:wrap; gap:8px; margin:16px 0 0; padding:0; list-style:none}
.pills li{display:inline-flex; align-items:center; gap:6px; font-size:12.5px; line-height:1;
  color:var(--paper); border:1px solid rgba(240,238,233,.28); border-radius:999px; padding:7px 12px}
.pills li{padding:5px 12px 5px 6px}
.pills li .icb{color:var(--pin); width:1.75em; height:1.75em}
.menu a:last-child{border-bottom:0}
.menu a.is-cta{color:var(--accent); font-weight:700}

/* ---------- ヒーロー ---------- */
.hero{
  position:relative; isolation:isolate; overflow:hidden;
  background:radial-gradient(120% 90% at 78% 18%, var(--hero-bg-2) 0%, var(--hero-bg) 62%);
  color:var(--paper);
  padding-top:56px;
}
#map{position:absolute; inset:0; width:100%; height:100%; opacity:0; transition:opacity 1.1s ease .15s}
#map.is-in{opacity:1}
.hero::after{
  content:""; position:absolute; inset:0; pointer-events:none;
  background:
    linear-gradient(to bottom, rgba(12,27,42,.55) 0%, rgba(12,27,42,.15) 34%, rgba(12,27,42,.92) 100%),
    linear-gradient(to right, rgba(12,27,42,.86) 0%, rgba(12,27,42,.35) 58%, rgba(12,27,42,0) 100%);
}
.hero .wrap{position:relative; z-index:2; padding-top:44px; padding-bottom:46px}
.hero .eyebrow{color:var(--paper-dim)}
.hero h1{
  font-family:"Zen Kaku Gothic New",sans-serif; font-weight:900;
  font-size:clamp(26px,7.9vw,58px); letter-spacing:-.02em; line-height:1.18;
  white-space:nowrap; margin:0 0 14px;
}
.hero h1 .h1-sub{display:block; margin-top:12px; white-space:normal;
  font-size:clamp(12px,3.3vw,15px); font-weight:700; letter-spacing:.04em;
  line-height:1.6; color:var(--paper-dim)}
.hero h1 .h1-sub .nw{white-space:nowrap}
.hero .tag{
  font-family:"Zen Old Mincho",serif; font-weight:600;
  font-size:clamp(16px,4.2vw,22px); letter-spacing:.02em;
  margin:0 0 20px; color:var(--paper);
}
.hero .tag em{font-style:normal; border-bottom:1px solid var(--pin); padding-bottom:2px}
.hero .lead{font-size:15px; line-height:1.95; color:var(--paper-dim); max-width:32em; margin:0 0 28px}
.hero .lead b{color:var(--paper); font-weight:700}

/* ピン（地図上の物件マーカー） */
.pin{position:absolute; left:72%; top:34%; z-index:1; width:14px; height:14px; margin:-7px 0 0 -7px}
.pin i{position:absolute; inset:4px; border-radius:50%; background:var(--pin); display:block}
.pin b, .pin s{position:absolute; inset:0; border-radius:50%; border:1px solid var(--pin); opacity:0; animation:ping 3.6s ease-out infinite}
.pin s{animation-delay:1.8s}
@keyframes ping{0%{transform:scale(1); opacity:.85}70%{transform:scale(3.6); opacity:0}100%{opacity:0}}
/* スマホ用。輪が大きいと文字にかぶるので、広がり方を抑える。 */
@keyframes ping-sm{0%{transform:scale(1); opacity:.85}70%{transform:scale(2.6); opacity:0}100%{opacity:0}}
.pin-label{
  position:absolute; left:calc(72% + 16px); top:calc(34% - 9px); z-index:1;
  font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:10px; letter-spacing:.1em;
  color:var(--pin); white-space:nowrap; opacity:.9;
}
/* 561〜700pxの帯では、ピンとラベルが本文の上に乗る。
   ピンは hero の幅に対する72%で置いているのに、本文（.lead）の幅は
   32em で固定なので、画面が狭くなるほど本文の右端がピンに近づく。
   700px を切ると重なり、560px 以下は下の @media で右端に置き直している。
   その間は飾りのほうを消す。位置をずらして逃げると、本文を書き換えた
   ときにまた乗る。飾りなので、入らないなら出さないほうがよい。 */
@media (min-width:561px) and (max-width:700px){
  .pin, .pin-label{display:none}
}

.cta-row{display:flex; flex-wrap:wrap; gap:12px; align-items:center}
.btn{
  display:inline-flex; align-items:center; justify-content:center; gap:9px;
  padding:15px 26px; border-radius:11px; font-size:16px; font-weight:700;
  text-decoration:none; border:1px solid transparent; min-height:53px; cursor:pointer;
  transition:transform .14s ease, background .18s ease, box-shadow .18s ease;
}
.btn svg{width:15px; height:15px; flex:0 0 auto}
/* 診断の種類のアイコン（家・ビル・地図）。矢印より一回り大きく */
.btn .icb{width:32px; height:32px; border-radius:9px}
.btn .icb .ic{width:19px; height:19px}
.hero .btn-primary{background:var(--paper); color:var(--hero-bg); box-shadow:0 12px 28px -16px rgba(0,0,0,.9)}
.hero .btn-primary:hover{transform:translateY(-2px)}
.hero .btn-ghost{color:var(--paper); border-color:rgba(240,238,233,.38); background:rgba(240,238,233,.04)}
.hero .btn-ghost:hover{background:rgba(240,238,233,.11)}
.micro{font-size:12.5px; margin:16px 0 0; color:var(--paper-dim)}
.sample-link{display:inline-flex; align-items:center; gap:8px; margin-top:18px;
  padding:11px 18px; border-radius:999px; font-size:15px; font-weight:700;
  color:var(--paper); text-decoration:none; border:1px solid rgba(240,238,233,.45);
  background:rgba(240,238,233,.07)}
.sample-link:hover{background:rgba(240,238,233,.14)}
.sample-link svg{width:14px; height:14px; flex:0 0 auto}

/* 入力の手順。ファーストビューのすぐ下に置いて、「何をすればいいか」を
   スクロールせずに分からせる。URLではなく本文をコピーする点が伝わらないと
   最初のつまずきになるので、そこだけ太字にしている。 */
.howto{position:relative; z-index:2; background:rgba(240,238,233,.06);
  border-top:1px solid rgba(240,238,233,.14)}
.howto .wrap{padding:18px 20px}
.howto ol{margin:0; padding-left:0; list-style:none; counter-reset:h;
  display:grid; gap:10px}
.howto li{counter-increment:h; position:relative; padding-left:34px;
  font-size:14.5px; color:var(--paper); line-height:1.7}
.howto li::before{content:counter(h); position:absolute; left:0; top:1px;
  width:22px; height:22px; border-radius:50%; background:var(--pin);
  color:var(--hero-bg); font-size:12px; font-weight:700;
  display:flex; align-items:center; justify-content:center}
.howto p{margin:12px 0 0; font-size:12.5px; color:var(--paper-dim)}
@media (min-width:680px){
  .howto ol{grid-template-columns:repeat(3,1fr); gap:18px}
}
.sources{position:relative; z-index:2; border-top:1px solid rgba(240,238,233,.14); background:rgba(8,18,29,.5)}
.sources .wrap{padding:16px 20px}
.sources .k{display:block; margin-bottom:10px}
.sources dl{margin:0; display:grid; gap:8px}
.sources div{display:flex; gap:10px; align-items:baseline}
.sources dt{font-size:12.5px; font-weight:700; color:var(--paper);
  white-space:nowrap; min-width:7.5em}
.sources dd{margin:0; font-size:12.5px; color:var(--paper-dim); line-height:1.6}
@media (min-width:680px){
  .sources dl{grid-template-columns:repeat(3,1fr); gap:18px}
  .sources div{display:block}
  .sources dt{margin-bottom:3px}
}
.sources .k{font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:10px; letter-spacing:.14em; color:var(--pin); opacity:.85}

/* ---------- セクション共通 ---------- */
section{padding:52px 0; scroll-margin-top:56px}
section + section{border-top:1px solid var(--line)}
section h2{
  font-family:"Zen Old Mincho",serif; font-weight:600;
  font-size:clamp(21px,5.2vw,29px); line-height:1.62; letter-spacing:.01em; margin:0 0 10px;
}
section .sub{color:var(--sub); font-size:14px; margin:0 0 26px; max-width:36em}

/* 自分ごと化のためのチェックリスト。読ませるのではなく、目で拾わせる。 */
.checks{list-style:none; margin:18px 0 0; padding:0; display:grid; gap:10px}
.checks li{position:relative; padding-left:30px; font-size:15px; line-height:1.8}
.checks li::before{content:"☑"; position:absolute; left:0; top:0;
  color:var(--accent); font-size:16px}
@media (min-width:680px){
  .checks{grid-template-columns:1fr 1fr; gap:10px 24px}
}

.rows{display:flex; flex-direction:column; border-top:1px solid var(--line)}
.rowitem{display:flex; flex-direction:column; gap:5px; padding:19px 0; border-bottom:1px solid var(--line)}
.rowitem .q{font-family:"Zen Kaku Gothic New",sans-serif; font-size:17px; font-weight:700; margin:0}
.rowitem .a{font-size:14px; color:var(--sub); margin:0}
.rowitem .tagline{
  font-family:"IBM Plex Mono",ui-monospace,monospace; margin:0;
  font-size:10.5px; letter-spacing:.14em; color:var(--spark);
}
/* 見出しの小さなラベルは、枠で囲んだ札にする（2026-11-08）。地と枠は
   文字の色を薄めたもの。濃紺の帯の上では、文字の色に合わせて明るくなる。 */
.eyebrow,.rowitem .tagline,.sources .k{
  display:inline-flex; align-items:center; align-self:flex-start; width:max-content;
  max-width:100%; padding:5px 12px; border-radius:999px; line-height:1.3;
  border:1px solid rgba(20,57,92,.22); background:rgba(20,57,92,.05);
  border-color:color-mix(in srgb,currentColor 32%,transparent);
  background:color-mix(in srgb,currentColor 9%,transparent);
}
.eyebrow{color:var(--accent); font-weight:500}
.rowitem .tagline{padding:4px 10px; margin-bottom:4px}

/* ---------- 結果サンプル ---------- */
.sample{background:var(--surface); border:2px solid var(--ink);
  border-radius:16px; box-shadow:var(--shadow-lift); overflow:hidden}
.sample-head{display:flex; justify-content:space-between; align-items:center; gap:12px; padding:12px 18px; border-bottom:1px solid var(--line); background:var(--surface-2)}
.sample-head .t{font-size:12px; color:var(--sub)}
.stamp{font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:10px; letter-spacing:.14em; border:1px solid var(--line-strong); color:var(--sub); border-radius:4px; padding:2px 7px; white-space:nowrap}
.sample-body{padding:22px 18px}
.score{display:flex; align-items:flex-end; gap:14px; margin-bottom:8px}
.score .n{font-family:"Zen Kaku Gothic New",sans-serif; font-weight:900;
  font-size:clamp(64px,17vw,96px); line-height:.9; letter-spacing:-.03em;
  font-variant-numeric:tabular-nums}
.score .d{font-size:15px; color:var(--sub); padding-bottom:12px}
.verdict{font-size:clamp(15px,4vw,17px); font-weight:700; color:var(--good);
  margin:0 0 22px}
.bars{display:flex; flex-direction:column; gap:10px; margin-bottom:22px}
.b{display:grid; grid-template-columns:66px 1fr 52px; gap:10px; align-items:center}
.b .lbl{font-size:12.5px; color:var(--sub)}
.b .track{height:7px; background:var(--surface-2); border:1px solid var(--line); border-radius:999px; overflow:hidden}
.b .fill{display:block; height:100%; background:var(--accent); border-radius:999px}
.rangefig{margin:0 0 22px}
.rangefig svg{display:block; width:100%; height:auto}
/* SVG内の色はクラス経由で当てる（presentation属性のvar()は環境差がある） */
.r-band{fill:var(--accent-soft)}
.r-axis{stroke:var(--line)}
.r-cap{stroke:var(--line-strong)}
.r-med{stroke:var(--accent)}
.r-lbl{fill:var(--sub)}
.r-dot{fill:var(--spark)}
.r-ring{fill:none; stroke:var(--spark)}
.r-dotlbl{fill:var(--spark)}
.f-node{fill:var(--accent)}
.f-node-t{fill:var(--accent-ink)}
.f-box{fill:var(--surface-2); stroke:var(--line)}
.f-flow{fill:none; stroke:var(--line-strong)}
.f-t{fill:var(--ink)}
.f-s{fill:var(--sub)}
.f-rule{fill:none; stroke:var(--spark)}
.b .val{font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:11.5px; color:var(--sub); text-align:right; font-variant-numeric:tabular-nums}
.facts{display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:1px; background:var(--line); border:1px solid var(--line); border-radius:10px; overflow:hidden}
.fact{background:var(--surface); padding:13px 14px}
.fact .k{font-size:11px; color:var(--sub)}
.fact .v{font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:16px; font-weight:500; margin-top:3px; font-variant-numeric:tabular-nums}
.fact .v .u{font-size:11px}
.fact .v.warn{color:var(--warn)}
.fact .v.good{color:var(--good)}
.fact .n{font-size:11px; color:var(--sub); margin-top:2px}
.sample-note{font-size:12px; color:var(--sub); margin:16px 0 0}

/* ---------- ステップ ---------- */
.steps{display:flex; flex-direction:column}
.step{display:grid; grid-template-columns:34px 1fr; gap:16px; padding:20px 0; border-bottom:1px solid var(--line)}
.step:first-child{border-top:1px solid var(--line)}
.step .num{
  font-family:"IBM Plex Mono",ui-monospace,monospace; font-size:13px;
  color:var(--accent-ink); background:var(--accent); border-radius:9px;
  width:34px; height:34px; display:flex; align-items:center; justify-content:center; margin-top:4px;
}
.step h3{font-family:"Zen Kaku Gothic New",sans-serif; font-size:16px; font-weight:700; margin:4px 0}
.step p{margin:0; font-size:14px; color:var(--sub)}

/* ---------- 仕組み図 ---------- */
.figure{background:var(--surface); border:1px solid var(--line); border-radius:16px; padding:20px 18px; box-shadow:var(--shadow); margin-bottom:22px}
.figure svg{display:block; width:100%; height:auto}
.figure figcaption{font-size:12px; color:var(--sub); margin-top:12px}

.grid2{display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:14px}
.card{background:var(--surface); border:1px solid var(--line); border-radius:14px; padding:19px; box-shadow:var(--shadow)}
.card h3{font-family:"Zen Kaku Gothic New",sans-serif; font-size:15px; font-weight:700; margin:0 0 6px}
.card p{margin:0; font-size:13.5px; color:var(--sub)}

/* 立場の表明。点数を信じてよいか判断するのは結果を見た直後なので、
   サンプルのすぐ後ろに置く。詳しい説明は下の中立性セクションが担う。 */
.stance{background:var(--accent); color:var(--accent-ink)}
.stance .wrap{padding:28px 20px}
.stance .big{font-family:"Zen Old Mincho",serif; font-weight:600;
  font-size:clamp(19px,5vw,26px); line-height:1.6; margin:0 0 8px}
.stance p:last-child{margin:0; font-size:14px; line-height:1.9; opacity:.9}
.stance a{color:inherit; text-underline-offset:3px}

/* ---------- CTAバンド ---------- */
.band{position:relative; overflow:hidden; background:var(--hero-bg); color:var(--paper)}
.band::before{
  content:""; position:absolute; inset:0;
  background:radial-gradient(90% 120% at 12% 0%, rgba(158,195,230,.16) 0%, rgba(12,27,42,0) 60%);
}
.band .wrap{position:relative; padding:46px 20px}
.band h2{font-family:"Zen Old Mincho",serif; font-weight:600; font-size:clamp(20px,5vw,27px); line-height:1.6; margin:0 0 10px}
.band p{margin:0 0 22px; font-size:14px; color:var(--paper-dim); max-width:32em}
.band .btn-primary{background:var(--paper); color:var(--hero-bg)}
.band .btn-primary:hover{transform:translateY(-2px)}
.band .btn-ghost{color:var(--paper); border-color:rgba(240,238,233,.38)}
.band .btn-ghost:hover{background:rgba(240,238,233,.11)}
.soon{margin:24px 0 0; padding-top:16px; border-top:1px solid rgba(240,238,233,.18); font-size:13px; color:var(--paper-dim)}

/* ---------- FAQ ---------- */
details{border-bottom:1px solid var(--line)}
details:first-of-type{border-top:1px solid var(--line)}
summary{
  cursor:pointer; list-style:none; padding:17px 30px 17px 0; position:relative;
  font-family:"Zen Kaku Gothic New",sans-serif; font-size:15px; font-weight:700;
}
summary::-webkit-details-marker{display:none}
summary::after{content:"＋"; position:absolute; right:2px; top:16px; color:var(--sub); font-weight:400}
details[open] summary::after{content:"−"}
details p{margin:0 0 18px; font-size:14px; color:var(--sub); max-width:40em}

/* ---------- 免責・フッター ---------- */
.note{background:var(--surface-2); border:1px solid var(--line); border-radius:14px; padding:19px}
.note p{margin:0; font-size:13px; color:var(--sub)}
footer{padding:30px 0 46px; text-align:center}
footer p{margin:0 0 6px; font-size:12px; color:var(--sub); line-height:1.9}
footer a{color:var(--ink)}

/* 記事はジャンルごとに畳む。開くまでは見出しと本数だけ。
   リンクは閉じていてもHTMLにあるので、巡回からは全部見える。 */
.gtopics{margin:22px 0 0}
.gtopic summary{display:flex; align-items:baseline; gap:10px}
.gtopic summary span{font-size:12px; font-weight:400; color:var(--sub)}
.glist{list-style:none; padding:0; margin:0 0 14px}
.glist li{border-top:1px solid var(--line, rgba(240,238,233,.14))}
.glist a{display:block; padding:11px 2px 11px 12px; text-decoration:none;
  font-weight:700; font-size:14px; line-height:1.55}
.lead-sm{font-size:14px; line-height:1.9; max-width:34em; margin:0}
.reveal{opacity:0; transform:translateY(14px); transition:opacity .7s ease, transform .7s ease}
.reveal.is-in{opacity:1; transform:none}

@media (max-width:560px){
  .hero .wrap{padding-top:34px; padding-bottom:38px}
  /* スマホでは「買う前に、データで答え合わせ。」の行の右に置く。
     この行は240pxほどで終わるので、右側が空く（見出しは折り返さず
     幅いっぱい、本文とボタンも幅いっぱいなので、他に余地は無い）。
     ％ではなくpxで指定する。％だと本文を書き換えるたびに動いて、
     文字の上に乗ってしまう。
     輪は一回り小さくして、上の見出しと下の本文それぞれと間隔を取る。
     ラベルはピンの左側に置く（右側だと画面外にはみ出す）。
     注意：タグラインを長くすると、ラベルとぶつかる。 */
  .pin{left:auto; right:24px; top:183px; width:10px; height:10px;
    margin:-5px 0 0 -5px}
  .pin i{inset:3px}
  .pin b, .pin s{animation-name:ping-sm}
  .pin-label{left:auto; right:46px; top:176px; font-size:9px}
  section{padding:42px 0}
  .cta-row .btn{width:100%}
  .b{grid-template-columns:56px 1fr 48px}
}
@media (prefers-reduced-motion:reduce){
  html{scroll-behavior:auto}
  *{animation:none !important; transition:none !important}
  .reveal{opacity:1; transform:none}
  #map{opacity:1}
}
</style>
</head><body>

<div class="bar is-top" id="bar">
  <div class="bar-in">
    <a class="lock" href="/">
      HI_SYMBOL_PLACEHOLDER
      HI_WORDMARK_PLACEHOLDER
    </a>
    <div class="bar-right">
      <span class="chip">住宅購入診断</span>
      <button type="button" class="burger" id="burger" aria-label="メニューを開く" aria-expanded="false" aria-controls="menu">
        <span></span><span></span><span></span>
      </button>
    </div>
  </div>
  <nav class="menu" id="menu" hidden>
LP_MENU_PLACEHOLDER
    <a href="#wakaru">診断でわかること</a>
    <a href="#shikumi">仕組みと中立性</a>
    <a href="#faq">よくある質問</a>
  </nav>
</div>

<header class="hero">
  <canvas id="map" aria-hidden="true"></canvas>
  <span class="pin" aria-hidden="true"><b></b><s></s><i></i></span>
  <span class="pin-label" aria-hidden="true">検討中の物件</span>
  <div class="wrap">
    <p class="eyebrow">住宅購入 セカンドオピニオン</p>
    <!-- h1 にカテゴリ語とブランドの読みを入れる（2026-11-21）。キャッチだけだと、
         Google にとって何のサイトか分からず、トップの表示が90日で0回だった。 -->
    <h1>この家、かっていい？<span class="h1-sub"><span class="nw">住宅購入の無料診断ツール</span> <span class="nw">HOME INDEX（ホームインデックス）</span></span></h1>
    <p class="tag">買う前に、<em>データで答え合わせ。</em></p>
    <!-- 不安の列挙は下のチェックリストが、中立性は結果サンプル直後の帯が
         それぞれ担っている。ここは問いを1つと、何をするのかだけに絞る。 -->
    <p class="lead"><b>この価格で本当にいいのか。</b>
     確かめないまま決めるには、大きすぎる買い物です。
     公的データから、価格・災害リスク・返済までを<b>100点で採点</b>します。</p>
    <div class="cta-row">
      <a class="btn btn-primary" href="/buy">
        無料で診断する（戸建）
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8h11M9 4l4.2 4L9 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </a>
      <a class="btn btn-ghost" href="/mansion">マンションを診断する</a>
      <a class="btn btn-ghost" href="/land">土地を診断する</a>
    </div>
    <!-- 営業をしない旨の一語は、わざわざ言うことでかえって構えさせるので外した
         （2026-10-05）。中立性は、結果サンプル直後の帯が担っている。 -->
    <ul class="pills">
     <li>ICON_USER会員登録なし</li>
     <li>ICON_TAG料金なし</li>
     <li>ICON_CLOCK入力は約1分</li>
    </ul>
    <!-- 物件がまだ無い人の入口。小さな文字では見落とされるので、
         ボタンより一段弱い枠つきの導線にしている。 -->
    <a class="sample-link" href="/sample">物件がまだ無い方は、見本の結果を見る
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8h11M9 4l4.2 4L9 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></a>
  </div>
  <div class="howto">
    <div class="wrap">
      <ol>
        <li><b>SUUMO等で</b>気になる物件のページを開く</li>
        <li><b>説明文をコピー</b>（URLではなく、価格や面積が書かれた文章）<br>
          <a href="/copy-guide" style="color:var(--pin)">アプリでコピーできないときは</a></li>
        <li><b>貼り付けて診断</b>。100点の採点が出ます</li>
      </ol>
      <p>販売図面のPDFも、開いて文字をコピーすれば同じように読み取れます。</p>
    </div>
  </div>

  <div class="sources">
    <div class="wrap">
      <span class="k">DATA SOURCE</span>
      <dl>
        <div><dt>国土交通省</dt><dd>成約価格・災害リスク・用途地域・学区</dd></div>
        <div><dt>国土地理院</dt><dd>住所から座標の特定</dd></div>
        <div><dt>OpenStreetMap</dt><dd>スーパー・商業施設</dd></div>
      </dl>
    </div>
  </div>
</header>

<main>
  <section>
    <div class="wrap reveal">
      <p class="eyebrow">こんな状態ではありませんか</p>
      <h2>数千万円の買い物なのに、<br>手元にある判断材料が少なすぎる。</h2>
      <ul class="checks">
        <li>気に入った家だが、<b>この価格が妥当なのか分からない</b></li>
        <li>近隣の相場と比べて高いのか安いのか、調べ方が分からない</li>
        <li>「人気の物件です」と言われたが、確かめようがない</li>
        <li>ハザードマップを見ても、結局どう判断すればいいか分からない</li>
        <li>住宅ローンを<b>無理なく返し続けられるか不安</b></li>
        <li>買ったあとに後悔しないか、それだけが怖い</li>
      </ul>
      <p class="sub" style="margin-top:16px">ひとつでも当てはまるなら、まず採点してみてください。
       内見して、気に入って、でも決め手がない。その迷いを公的データで裏取りするためのツールです。</p>
      <div class="rows">
        <div class="rowitem">
          <p class="tagline">PRICE</p>
          <p class="q">この価格、高いのか安いのか分からない</p>
          <p class="a">周辺で実際にいくらで売買されたのか。近隣・同規模・同築年の成約事例から価格の幅を出し、提示価格がその中のどこに位置するかを示します。</p>
        </div>
        <div class="rowitem">
          <p class="tagline">RISK</p>
          <p class="q">災害リスクを、後から知るのが怖い</p>
          <p class="a">洪水・高潮・津波・土砂災害の指定状況を住所から自動で照合。用途地域や周辺施設（学校・医療・駅）もあわせて確認します。</p>
        </div>
        <div class="rowitem">
          <p class="tagline">LOAN</p>
          <p class="q">この返済、本当に続けられるのか</p>
          <p class="a">年収・頭金・金利から毎月の返済額と返済比率を計算。物件の点数だけでなく、あなたの家計に対して無理がないかまで含めて診断します。</p>
        </div>
      </div>
    </div>
  </section>

  <section id="wakaru">
    <div class="wrap reveal">
      <p class="eyebrow">診断でわかること</p>
      <h2>点数と、その根拠が返ってきます。</h2>
      <p class="sub">総合点だけでなく、6つの観点それぞれの内訳と、その点数になった根拠（採点に使った成約事例の一覧）まで表示します。</p>

      <div class="sample">
        <div class="sample-head">
          <span class="t">中古戸建／築19年・3,500万円　※表示は見本です</span>
          <span class="stamp">SAMPLE</span>
        </div>
        <div class="sample-body">
          <div class="score">
            <span class="n">75</span>
            <span class="d">／ 100点</span>
          </div>
          <p class="verdict">総合判定：条件を詰めれば買ってよい水準</p>

          <div class="rangefig">
            <svg viewBox="0 0 620 92" role="img" aria-label="成約事例の価格帯3,140万円から3,600万円に対し、提示価格3,500万円はレンジ内の上寄り。中央値は3,380万円。">
              <rect class="r-band" x="120" y="44" width="380" height="14" rx="7"/>
              <line class="r-axis" x1="30" y1="51" x2="590" y2="51" stroke-width="1"/>
              <line class="r-cap" x1="120" y1="38" x2="120" y2="64" stroke-width="1"/>
              <line class="r-cap" x1="500" y1="38" x2="500" y2="64" stroke-width="1"/>
              <line class="r-med" x1="322" y1="40" x2="322" y2="62" stroke-width="2" stroke-dasharray="3 3"/>
              <text class="r-lbl" x="322" y="80" text-anchor="middle" font-family="IBM Plex Mono, monospace" font-size="11">中央値 3,380</text>
              <text class="r-lbl" x="120" y="30" text-anchor="middle" font-family="IBM Plex Mono, monospace" font-size="11">3,140</text>
              <text class="r-lbl" x="500" y="30" text-anchor="middle" font-family="IBM Plex Mono, monospace" font-size="11">3,600</text>
              <circle class="r-dot" cx="440" cy="51" r="9"/>
              <circle class="r-ring" cx="440" cy="51" r="15" stroke-width="1" opacity=".45"/>
              <text class="r-dotlbl" x="440" y="22" text-anchor="middle" font-family="IBM Plex Mono, monospace" font-size="12">提示 3,500万円</text>
            </svg>
          </div>

          <div class="bars">
            <div class="b"><span class="lbl">物件</span><span class="track"><span class="fill" style="width:76%"></span></span><span class="val">19/25</span></div>
            <div class="b"><span class="lbl">立地</span><span class="track"><span class="fill" style="width:80%"></span></span><span class="val">16/20</span></div>
            <div class="b"><span class="lbl">価格</span><span class="track"><span class="fill" style="width:85%"></span></span><span class="val">17/20</span></div>
            <div class="b"><span class="lbl">リスク</span><span class="track"><span class="fill" style="width:60%"></span></span><span class="val">9/15</span></div>
            <div class="b"><span class="lbl">資金</span><span class="track"><span class="fill" style="width:80%"></span></span><span class="val">8/10</span></div>
            <div class="b"><span class="lbl">資産性</span><span class="track"><span class="fill" style="width:60%"></span></span><span class="val">6/10</span></div>
          </div>

          <div class="facts">
            <div class="fact">
              <div class="k">成約事例の価格帯</div>
              <div class="v good">3,140–3,600<span class="u">万円</span></div>
              <div class="n">近隣の成約6件から復元</div>
            </div>
            <div class="fact">
              <div class="k">提示価格の位置</div>
              <div class="v">レンジ内・上寄り</div>
              <div class="n">中央値比 ＋3.2%</div>
            </div>
            <div class="fact">
              <div class="k">洪水浸水想定</div>
              <div class="v warn">0.5–3.0<span class="u">m</span></div>
              <div class="n">土砂・津波の指定はなし</div>
            </div>
            <div class="fact">
              <div class="k">毎月返済／返済比率</div>
              <div class="v">10.4<span class="u">万円</span> ／ 21.4<span class="u">%</span></div>
              <div class="n">金利1.25%・35年・頭金300万円</div>
            </div>
          </div>

          <p class="sample-note"><b>100点は「良い家度」ではありません。</b>
           価格・立地・災害リスク・資金・資産性を公的データから評価した、
           <b>購入判断の目安</b>です。点数が低い物件は「買ってはいけない物件」
           ではなく、値引き交渉の材料や、契約前に確認すべきことが多い物件を
           意味します。</p>
          <p class="sample-note">※ 表示はサンプルです。実際の結果には、採点に使った成約事例が1件ずつ（所在・面積・築年・成約価格・類似度）並びます。</p>
        </div>
      </div>
    </div>
  </section>

  <section>
    <div class="wrap reveal">
      <p class="eyebrow">使い方</p>
      <h2>入力は約1分。物件ページのコピペから。</h2>
      <p class="sub">用意するものは、気になっている物件のページだけです。
       URLではなく、そこに書かれている<b>説明文</b>をコピーします。</p>
      <div class="steps">
        <div class="step">
          <span class="num">1</span>
          <div>
            <h3>物件ページの説明文を貼り付ける</h3>
            <p>SUUMOやアットホームのページ本文をコピーして貼るだけで、
             <b>価格・所在地・土地／建物面積・築年・駅徒歩・構造</b>を読み取ります。
             販売図面のPDFも、開いて文字をコピーすれば同じことができます。</p>
            <p class="fine">スマホアプリは文字を選択できません。
             <a href="/copy-guide">コピーの仕方はこちら</a></p>
          </div>
        </div>
        <div class="step">
          <span class="num">2</span>
          <div>
            <h3>読み取れた内容を確認して直す</h3>
            <p>自動で埋まった欄を目で確かめ、空いているところだけ手で入れます。
             戸建なら、必ず要るのは<b>所在地と価格の2つ</b>だけです
             （マンションは専有面積、土地は敷地面積も）。
             分かる項目を足すほど、点の確からしさが上がります。</p>
            <p class="fine">世帯年収と頭金は任意です。入れると、
             月々の返済額と返済負担率まで見られます。</p>
          </div>
        </div>
        <div class="step">
          <span class="num">3</span>
          <div>
            <h3>診断する</h3>
            <p>住所から座標を割り出し、公的データを照合して<b>100点で採点</b>します。
             数十秒で終わります。結果は<b>1枚の画像として保存</b>できるので、
             内見や商談の前に見返せます。</p>
            <p class="fine">確かめられなかった項目は点数に入れず、「未取得」と表示します。
             埋めた振りはしません。</p>
          </div>
        </div>
      </div>

      <div class="cta-row cta-mid">
        <a class="btn btn-primary" href="/buy">
          無料で診断する（戸建）
          <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8h11M9 4l4.2 4L9 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
        </a>
        <a class="btn btn-ghost" href="/mansion">マンションを診断する</a>
        <a class="btn btn-ghost" href="/land">土地を診断する</a>
      </div>
      <p class="sub" style="text-align:center;margin-top:10px">
       会員登録も費用もかかりません。</p>
    </div>
  </section>

  <div class="stance">
    <div class="wrap">
      <p class="big">不動産を売る立場の人間が、<br>何も売らないサービスとして運営しています。</p>
      <p>運営者は宅地建物取引士として、住宅の売買仲介に従事しています。
       販売図面に記載される情報がいかに限られているかは、実務のなかで
       日々目にしてきました。<br>
       STANCE_LINE_PLACEHOLDER
       <a href="/about">運営者について</a>　/
       <a href="#shikumi">なぜ中立だと言えるのか</a></p>
    </div>
  </div>


  <section id="shikumi">
    <div class="wrap reveal">
      <p class="eyebrow">なぜ中立だと言えるのか</p>
      <h2>物件を売らないから、<br>点数を盛る理由がない。</h2>
      <p class="sub">住所を起点に4系統の公的データを取り寄せ、<b>公開された配点ルール</b>で計算します。
       だから、なぜこの点数になったのかを1項目ずつ説明できます。
       点数はAIの判断ではなく計算の結果です（機械学習による推定は使っていません）。</p>

      <figure class="figure">
        <svg viewBox="0 0 660 250" role="img" aria-label="住所を起点に、成約価格・ハザード・用途地域と周辺施設・人口統計の4系統の公的データを取得し、公開された配点ルールで計算して100点の採点票と根拠一覧を出力する流れ図。">
          <g font-family="Zen Kaku Gothic New, sans-serif" font-size="12">
            <rect class="f-node" x="8" y="98" width="96" height="54" rx="10"/>
            <text class="f-node-t" x="56" y="121" text-anchor="middle" font-size="13" font-weight="700">住所</text>
            <text class="f-node-t" x="56" y="139" text-anchor="middle" font-size="10" opacity=".8">＋ 物件条件</text>

            <g class="f-flow" stroke-width="1.2">
              <path d="M104 125 C140 125 140 34 176 34"/>
              <path d="M104 125 C140 125 140 95 176 95"/>
              <path d="M104 125 C140 125 140 155 176 155"/>
              <path d="M104 125 C140 125 140 216 176 216"/>
            </g>

            <g class="f-box" stroke-width="1">
              <rect x="176" y="12" width="212" height="44" rx="9"/>
              <rect x="176" y="73" width="212" height="44" rx="9"/>
              <rect x="176" y="133" width="212" height="44" rx="9"/>
              <rect x="176" y="194" width="212" height="44" rx="9"/>
            </g>
            <g class="f-t" font-size="12.5">
              <text x="192" y="33">成約価格（近隣・同規模）</text>
              <text x="192" y="94">ハザード（洪水・土砂・津波）</text>
              <text x="192" y="154">用途地域・周辺施設</text>
              <text x="192" y="215">将来推計人口（250mメッシュ）</text>
            </g>
            <g class="f-s" font-family="IBM Plex Mono, monospace" font-size="9" letter-spacing="1">
              <text x="192" y="48">国土交通省</text>
              <text x="192" y="109">国土交通省・国土地理院</text>
              <text x="192" y="169">国土交通省</text>
              <text x="192" y="230">国土交通省</text>
            </g>

            <g class="f-flow" stroke-width="1.2">
              <path d="M388 34 C424 34 424 125 460 125"/>
              <path d="M388 95 C424 95 424 125 460 125"/>
              <path d="M388 155 C424 155 424 125 460 125"/>
              <path d="M388 216 C424 216 424 125 460 125"/>
            </g>

            <rect class="f-rule" x="460" y="86" width="86" height="78" rx="10" stroke-width="1.4" stroke-dasharray="4 3"/>
            <text class="f-t" x="503" y="116" text-anchor="middle" font-size="12" font-weight="700">配点ルール</text>
            <text class="f-s" x="503" y="134" text-anchor="middle" font-size="10">公開・変更履歴あり</text>
            <text class="f-s" x="503" y="150" text-anchor="middle" font-size="10">機械学習なし</text>

            <path class="f-flow" d="M546 125 H588" stroke-width="1.2"/>
            <path class="f-flow" d="M580 119 L588 125 L580 131" stroke-width="1.2"/>
            <rect class="f-node" x="588" y="92" width="64" height="66" rx="10"/>
            <text class="f-node-t" x="620" y="124" text-anchor="middle" font-size="20" font-weight="700" font-family="Zen Kaku Gothic New, sans-serif">100</text>
            <text class="f-node-t" x="620" y="142" text-anchor="middle" font-size="10" opacity=".85">点＋根拠</text>
          </g>
        </svg>
        <figcaption>住所から採点までの流れ。どの数値がどの出典から来たかは、結果画面で1項目ずつ確認できます。</figcaption>
      </figure>

      <div class="grid2">
        PROMISE_CARD_PLACEHOLDER
        <div class="card">
          <h3>使うのは公的データ</h3>
          <p>国土交通省の成約価格・災害リスク・将来推計人口、国土地理院の住所検索。商業施設については公的データに無いためOpenStreetMapを使用しています。出典はすべて結果画面に明示します。</p>
        </div>
        <div class="card">
          <h3>なぜその点数なのか、たどれる</h3>
          <p>点数は公開された配点ルールの計算結果です。採点に使った成約事例と類似度を1件ずつ並べるので、同じ計算を手で追いかけられます。推測で点をつけることはありません。</p>
        </div>
        <div class="card">
          <h3>推定であることを隠さない</h3>
          <p>価格の幅は推定であって絶対値ではありません。建物内部の劣化や液状化など、まだ取得していない要素は「未取得」と表示し、埋めた振りをしません。</p>
        </div>
      </div>
    </div>
  </section>
</main>

<div class="band">
  <div class="wrap">
    <h2>迷っている物件があれば、まず採点を。</h2>
    <p>入力は物件説明のコピペから。会員登録も費用もかかりません。</p>
    <div class="cta-row">
      <a class="btn btn-primary" href="/buy">
        無料で診断する（戸建）
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8h11M9 4l4.2 4L9 12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </a>
      <a class="btn btn-ghost" href="/mansion">マンションを診断する</a>
      <a class="btn btn-ghost" href="/land">土地を診断する</a>
    </div>
    <p class="soon">どちらも会員登録は不要です。マンションは管理費・修繕積立金も評価に含めます。</p>
  </div>
</div>

<section id="faq">
  <div class="wrap reveal">
    <p class="eyebrow">よくある質問</p>
    <h2>使う前に、よくいただく質問。</h2>
    <details>
      <summary>本当に無料ですか。あとから請求されませんか。</summary>
      <p>購入診断（戸建・マンション・土地）は無料で、会員登録も要りません。診断のあとに請求が来ることはありません。有料なのは、申し込んだ方だけが使うPRO（90日パス・1回払い・自動更新なし）で、申し込まない限り料金は発生しません。物件の仲介やローンの紹介も行わないため、診断後に営業の連絡が来ることもありません。</p>
    </details>
    <details>
      <summary>PROは何が違いますか。試せますか。</summary>
      <p>PROでは、内見や書類で分かったことを入れて診断し直し、重要事項説明の日に持っていく「契約前チェック」（PDF）を物件ごとに作れます。仲介業者に聞くこと、重要事項説明書で読む欄、諸費用まで含めた資金計画を1冊にまとめたものです。会員登録（メールアドレスだけ）をすると、1物件だけ無料で試せます。料金はプランの画面に書いています。</p>
    </details>
    <details>
      <summary>入力した年収や住所は保存されますか。</summary>
      <p>診断の計算に使うだけで、営業目的では利用しません。詳細はプライバシーポリシーに記載しています。気になる場合は、年収や頭金を概算で入力しても価格・リスクの診断は機能します。</p>
    </details>
    <details>
      <summary>物件のURLを貼れば診断できますか。</summary>
      <p>URLではなく、物件ページに書かれている説明文（価格・所在地・面積・築年・駅徒歩など）をコピーして貼り付けてください。ご自身がコピーした情報を解析する形をとっています。販売図面のPDFも、開いて文字をコピーすれば同じように読み取れます。</p>
    </details>
    <details>
      <summary>新築でも診断できますか。</summary>
      <p>できます。新築は近隣の新築成約事例を優先し、土地相当分と建物相当分を分けて価格を推定します。中古とは類似度の重み付けを変えています。</p>
    </details>
    <details>
      <summary>マンションには対応していますか。</summary>
      <p>対応しています。マンションは所在階・向き・専有面積あたりの単価など戸建と評価軸が違うため、別の診断として用意しています。管理費と修繕積立金は、国土交通省のガイドラインの目安と照らして評価に含めています。ただし修繕積立金の残高・大規模修繕の履歴・滞納の有無は公的データから取得できないため、点数には入れていません。</p>
    </details>
    <details>
      <summary>点数が低い物件は、買ってはいけないということですか。</summary>
      <p>違います。点数は「その価格と条件が、公的データから見てどのあたりに位置するか」を示すものです。低い点数は、値引き交渉の材料や、事前に確認すべき項目のリストとして使ってください。最終的な判断は、現地の確認と専門家への相談のうえで行ってください。</p>
    </details>
  </div>
</section>

SOUDAN_SECTION_PLACEHOLDER<section id="guides">
  <div class="wrap reveal">
    <p class="eyebrow">解説</p>
    <h2>点数の根拠は、記事で解説しています。</h2>
    <p class="lead-sm">どの公的データのどの区分を、何点として扱っているか。
     採点に使っている数字そのものを記事にしています。</p>
    GUIDE_LINKS_PLACEHOLDER
    <p class="fine"><a href="/guide">解説の一覧を見る →</a></p>
  </div>
</section>

<section>
  <div class="wrap">
    <div class="note">
      <p><b>ご利用にあたって。</b>本サービスの診断結果は公的データにもとづく推定であり、物件の価値や安全性を保証するものではありません。建物内部の劣化状況、境界や権利関係、地盤の詳細などは診断に含まれていません。売買契約の判断にあたっては、必ず宅地建物取引士・建築士・ファイナンシャルプランナー等の専門家にご確認ください。</p>
    </div>
  </div>
</section>

<footer>
  <div class="wrap">FOOTER_PLACEHOLDER</div>
</footer>

<script>
/* ---- ヘッダー：ヒーロー上は透過、スクロールで白背景 ---- */
(function(){
  var bar=document.getElementById("bar"), b=document.getElementById("burger"), m=document.getElementById("menu");
  function sync(){
    var open = m && !m.hidden;
    bar.classList.toggle("is-top", window.scrollY < 24 && !open);
  }
  window.addEventListener("scroll", sync, {passive:true});
  if(b && m){
    function set(open){
      m.hidden=!open;
      b.setAttribute("aria-expanded", open?"true":"false");
      b.setAttribute("aria-label", open?"メニューを閉じる":"メニューを開く");
      b.classList.toggle("is-open", open);
      sync();
    }
    b.addEventListener("click", function(e){ e.preventDefault(); e.stopPropagation(); set(m.hidden); });
    Array.prototype.forEach.call(m.querySelectorAll("a"), function(a){
      a.addEventListener("click", function(){ set(false); });
    });
    document.addEventListener("click", function(e){
      if(!m.hidden && !m.contains(e.target) && !b.contains(e.target)) set(false);
    });
    document.addEventListener("keydown", function(e){
      if(e.key==="Escape" && !m.hidden) set(false);
    });
  }
  sync();
})();

/* ---- ヒーロー背景：等高線と区画を手続き的に描く地形図 ---- */
(function(){
  var cv=document.getElementById("map");
  if(!cv || !cv.getContext) return;
  var ctx=cv.getContext("2d");

  // 毎回同じ絵になるよう、乱数は固定シードの線形合同法で回す
  function seeded(s){ return function(){ s=(s*1664525+1013904223)%4294967296; return s/4294967296; }; }

  function draw(){
    var dpr=Math.min(window.devicePixelRatio||1, 2);
    var w=cv.clientWidth, h=cv.clientHeight;
    if(!w || !h) return;
    cv.width=Math.round(w*dpr); cv.height=Math.round(h*dpr);
    ctx.setTransform(dpr,0,0,dpr,0,0);
    ctx.clearRect(0,0,w,h);

    var rand=seeded(20260820);

    // 等高線：3つの正弦波を重ねて地形の起伏をつくる
    ctx.lineWidth=1;
    for(var i=-6;i<26;i++){
      var y0=h*0.12 + i*(h*0.052);
      ctx.beginPath();
      for(var x=-20;x<=w+20;x+=6){
        var t=x/w;
        var y=y0
          + Math.sin(t*3.1 + i*0.22)*(h*0.075)
          + Math.sin(t*7.4 + i*0.11)*(h*0.026)
          + Math.sin(t*1.7 - i*0.30)*(h*0.045);
        if(x<=-20) ctx.moveTo(x,y); else ctx.lineTo(x,y);
      }
      ctx.strokeStyle = (i%5===0) ? "rgba(168,203,233,.30)" : "rgba(150,187,220,.15)";
      ctx.stroke();
    }

    // 区画：斜めに振った矩形のかたまり（宅地の割付のイメージ）
    ctx.save();
    ctx.translate(w*0.60, h*0.42);
    ctx.rotate(-0.19);
    ctx.lineWidth=1;
    for(var r=0;r<5;r++){
      for(var c=0;c<7;c++){
        if(rand()<0.24) continue;
        var pw=w*0.052*(0.7+rand()*0.6), ph=h*0.10*(0.7+rand()*0.5);
        var px=(c-3)*(w*0.058), py=(r-2)*(h*0.115);
        ctx.strokeStyle="rgba(198,222,244,.20)";
        ctx.strokeRect(px,py,pw,ph);
        if(rand()<0.22){ ctx.fillStyle="rgba(198,222,244,.06)"; ctx.fillRect(px,py,pw,ph); }
      }
    }
    ctx.restore();

    // 道路：太めの線を2本通して地図らしさを出す
    ctx.lineWidth=2.4;
    ctx.strokeStyle="rgba(226,238,250,.13)";
    ctx.beginPath();
    ctx.moveTo(-10,h*0.74); ctx.bezierCurveTo(w*0.3,h*0.62,w*0.55,h*0.58,w+10,h*0.30);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(w*0.36,-10); ctx.bezierCurveTo(w*0.42,h*0.35,w*0.66,h*0.52,w+10,h*0.80);
    ctx.stroke();
  }

  var t=null;
  function schedule(){ clearTimeout(t); t=setTimeout(draw,120); }
  window.addEventListener("resize", schedule);
  draw();
  requestAnimationFrame(function(){ cv.classList.add("is-in"); });
})();

/* ---- スクロールでセクションをふわりと出す ---- */
(function(){
  var els=document.querySelectorAll(".reveal");
  if(!("IntersectionObserver" in window)){
    Array.prototype.forEach.call(els, function(e){ e.classList.add("is-in"); });
    return;
  }
  var io=new IntersectionObserver(function(entries){
    entries.forEach(function(en){
      if(en.isIntersecting){ en.target.classList.add("is-in"); io.unobserve(en.target); }
    });
  }, {rootMargin:"0px 0px -12% 0px"});
  Array.prototype.forEach.call(els, function(e){ io.observe(e); });
})();
</script>
<script>
/* 1×1の画像を読むだけ。Cookieも識別子も無く、件数が1増えるだけ。
   HTMLを取るだけの巡回はここまで来ないので、実際にブラウザで
   開かれた回数と、取りに来られただけの回数を分けて見られる。 */
(function(){ try { new Image().src = "/_h.gif?" + Date.now(); } catch (e) {} })();
</script>
TABBAR_PLACEHOLDER
</body></html>
"""

# トップから各記事へ内部リンクを張る。記事は src/guides.py が持っている
# ので、増えれば自動で並ぶ。手で書くと、書き足すたびに直し忘れる。
#
# 23本が公開順に一列で並んでいた。増えるほど読みたいものに辿り着けない
# （点数の話を知りたい人と、災害の区域を調べたい人は別のものを探している）。
# /guide と同じ分類で束ねる。分類は src/guides.py の TOPICS が持つので、
# 片方だけ直して食い違う、ということが起きない。
#
# 棚が7つ、記事が50本を超えて、トップが記事の一覧で埋まった。ジャンルの
# 見出しと本数だけを出して、開くと記事が並ぶ（FAQと同じ ＋/− の作り）。
_LP_GUIDE_LINKS = (
    '<div class="gtopics">'
    + "".join(
        f'<details class="gtopic"><summary>{html.escape(title)}'
        f'<span>{len(items)}本</span></summary>'
        f'<ul class="glist">'
        + "".join(f'<li><a href="/guide/{g.slug}">{html.escape(g.title)}</a></li>'
                  for g in items)
        + '</ul></details>'
        for title, _note, items in guides.by_topic())
    + '</div>')

LP = (LP.replace("ICON_USER", icons.icon("user"))
        .replace("TABBAR_PLACEHOLDER",
                 "<style>" + TABBAR_CSS + "</style>" + tab_bar())
        # 戸建・マンション・土地のボタンに、種類のアイコンを付ける
        # icon() は Markup を返す。str と + でつなぐと str の側がエスケープされ、
        # href の引用符が &quot; になって壊れる。str() にしてからつなぐ。
        .replace("無料で診断する（戸建）\n", str(icons.icon("house")) + "無料で診断する（戸建）\n")
        .replace('href="/mansion">マンションを診断する',
                 'href="/mansion">' + str(icons.icon("building")) + "マンションを診断する")
        .replace('href="/land">土地を診断する',
                 'href="/land">' + str(icons.icon("land")) + "土地を診断する")
        .replace("ICON_TAG", icons.icon("tag"))
        .replace("ICON_CLOCK", icons.icon("clock"))
        .replace("GUIDE_LINKS_PLACEHOLDER", _LP_GUIDE_LINKS)
      .replace("LP_FONT_LINK_PLACEHOLDER", LP_FONT_LINK)
      .replace("ICON_LINKS_PLACEHOLDER", ICON_LINKS)
      .replace("HI_SYMBOL_PLACEHOLDER", symbol_small())
      .replace("HI_WORDMARK_PLACEHOLDER", WORDMARK)
      .replace("LP_MENU_PLACEHOLDER", lp_menu_links())
      .replace("FOOTER_PLACEHOLDER", FOOTER))

# 提携の不動産会社への相談窓口（2026-11-20）。提携先が設定されているときと、
# いないときで、約束の書き方を変える。いないときは今までどおり「紹介しない」
# と書く（それが事実なので）。設定されたら、窓口の入口と書き換えた約束を出す。
_LP_REF_OFF = {
    "PROMISE_CARD_PLACEHOLDER": (
        '<div class="card">\n          <h3>物件を売らない・紹介しない</h3>\n'
        '          <p>仲介手数料も紹介料も受け取りません。特定の物件や不動産会社へ'
        '誘導する仕組みを持ちません。</p>\n        </div>'),
    "SOUDAN_SECTION_PLACEHOLDER": "",
    "STANCE_LINE_PLACEHOLDER": (
        "HOME INDEX において、物件の仲介は行いません。仲介手数料および紹介料を\n"
        "       一切受け取らず、特定の物件・事業者へ誘導することもありません。\n"
        "       点数を上げる理由も、下げる理由もありません。"),
}


def _lp_ref_on() -> dict:
    area = referral_mod.area_label()
    fee = referral_mod.fee_line(referral_mod.partners())
    return {
        "PROMISE_CARD_PLACEHOLDER": (
            '<div class="card">\n          <h3>診断は中立。物件は売らない</h3>\n'
            '          <p>点数は、提携の有無と関係なく同じ計算で出します。仲介は'
            'しません。物件探しや購入の相談を希望された方にだけ、ご本人の申込みで'
            f'提携の不動産会社（{area}）をご案内します。</p>\n        </div>'),
        "SOUDAN_SECTION_PLACEHOLDER": (
            '<section id="soudan">\n  <div class="wrap reveal">\n'
            '    <p class="eyebrow">相談</p>\n'
            f'    <h2>物件探し・住み替え・空き家や相続の相談（{area}）</h2>\n'
            '    <p class="lead-sm">HOME INDEX は物件を売りません。物件探しや購入のほか、'
            '今の家を売って買い替える住み替え、空き家や相続した家・土地の売却の'
            f'相談を希望される方に、{area}の物件を扱う提携の不動産会社をご案内して'
            f'います。点数は提携と関係なく、同じ計算で出します。{fee}</p>\n'
            '    <p class="fine"><a href="/soudan?from=lp">相談の窓口を見る →</a></p>\n'
            '  </div>\n</section>\n\n'),
        "STANCE_LINE_PLACEHOLDER": (
            "HOME INDEX において、物件の仲介は行いません。点数は、提携の有無と\n"
            "       関係なく同じ計算で出します。物件探しや購入の相談を希望された方に\n"
            f"       だけ、ご本人の申込みで提携の不動産会社をご案内します。{fee}"),
    }


def _fill(page: str, parts: dict) -> str:
    for k, v in parts.items():
        page = page.replace(k, v)
    return page


def _lp_now() -> str:
    """いまの設定に合わせたトップページ。"""
    return _fill(LP, _lp_ref_on() if referral_mod.enabled() else _LP_REF_OFF)

GRADE_COLOR = {"A": "#15803d", "B": "#16a34a", "C": "#d97706",
               "D": "#dc2626", "E": "#b91c1c"}
GRADE_COMMENT = {"A": "非常に検討価値が高い", "B": "検討価値あり",
                 "C": "要検討", "D": "慎重に検討", "E": "要注意"}


def _vclass(v):
    return {"割安の可能性": "v-under", "概ね適正": "v-fair",
            "割高の可能性": "v-over"}.get(v, "v-none")


# 画面に出すときの言い換え。採点には英語の記号を使っているが、
# それがそのまま読む人の目に入っていた（「確信度 mid」「[medium]」）。
# 値は変えず、出すときだけ日本語にする。
_SEVERITY_JA = {"high": "重大", "medium": "中", "low": "軽微"}
_CONFIDENCE_JA = {"high": "高い", "mid": "ふつう", "low": "低い"}
# 調べた結果あてはまった、という状態のときだけ添える。「未確認」は
# 項目名（「ハザード未確認」）と同じことを二度言うので出さない。
# 資金計画にも _STATUS_JA があるので、名前を分けてある。同じ名前で
# 後ろに定義すると、そちらが勝って黙って別の言葉が出る。
_RISK_STATUS_JA = {"confirmed": "該当あり", "unknown": ""}
# 「管理」だと管理組合の運営や修繕履歴まで見ていると読めるが、実際に
# 見ているのは修繕積立金の水準と管理費の額。表示名だけ合わせる
# （config.json のキーと保存済みのデータは変えない）。
_CATEGORY_JA = {"管理": "管理費・修繕積立金"}


def _sevja(v):
    return _SEVERITY_JA.get(v, v)


def _riskstatusja(v):
    return _RISK_STATUS_JA.get(v, v)


def _catcolor(raw):
    if raw >= 0.8:
        return "#15803d"
    if raw >= 0.6:
        return "#16a34a"
    if raw >= 0.4:
        return "#d97706"
    return "#dc2626"


@app.route("/healthz")
def healthz():
    """死活監視。**先頭は必ず ok**（UptimeRobot が文字列で見ている）。

    市区町村コードの表が読めているかを添える。この表が空になると住所を
    解決できず、成約データを1件も取りに行かないまま「価格を評価できま
    せんでした」と出る。本番でそうなっていたことがあり、外から確かめる
    手段が無くて原因の切り分けに時間がかかった。
    """
    from src.citycode import BUNDLED_CITIES
    return f"ok cities={len(BUNDLED_CITIES)}", 200


_BILLING_TERMS = ("""<h2>第7条（有料プラン）</h2>
<p>本サービスには、無料で利用できる範囲と、有料プラン（以下「PRO」）があります。
PROの内容・料金・支払方法・提供時期は、申込みの最終確認画面および
<a href="/tokushoho">特定商取引法に基づく表記</a>に表示します。</p>
<p>PROの料金は、""" + PRICE_PLACEHOLDER + """です。
<b>1回のお支払いで、お支払いの完了から90日間ご利用いただけます。
自動で更新されることはなく、継続して請求することもありません。</b></p>
<p>利用期間の残りが14日以内になったときは、改めてお申し込みいただくことで、
残りの期間の末日から90日間延長できます。</p>
<h2>第8条（利用期間の終了）</h2>
<p>利用期間が終わると、PROは自動的に無料プランに切り替わります。
解約の手続きは必要ありません。</p>
<h2>第9条（返金）</h2>
<p>本サービスは役務の提供であり、その性質上、返品はできません。
<b>お支払いの完了後の取消しおよび返金は行いません。</b>
ただし、当方の責めに帰すべき事由により長期間サービスを提供できなかった場合は、
個別に対応します。</p>
<h2>第10条（保存データの扱い）</h2>
<p>利用期間が終わっても、保存された診断結果およびメモは消去しません。
無料プランの保存件数を超えている分についても、引き続き閲覧および比較が
できます。ただし、上限を超えている間は新たな保存ができません。</p>
<h2>第11条（料金の改定）</h2>
<p>料金を改定する場合は、<b>改定の1か月前までに本サービス上で告知します。</b>
改定は、お支払い済みの利用期間には影響しません。</p>
""" if billing_on() else "")

# 有料の条文が入ると、末尾の2条の番号がうしろへずれる。
_TAIL_N = 12 if billing_on() else 7

_TERMS_BODY = ("""
<p class="sub">最終改定日：2026年11月20日</p>
<h2>第1条（本サービス）</h2>
<p>「HOME INDEX（購入診断）」（以下「本サービス」）は、利用者が入力・貼り付けした物件情報と、
国土交通省 不動産情報ライブラリ・国土地理院等の公的データ、および OpenStreetMap に
もとづき、
住まいに関する<b>参考情報</b>を提供するものです。本サービスは不動産の売買・交換・貸借の
媒介・代理・査定・鑑定を行うものではなく、宅地建物取引業法上の取引・査定に該当しません。</p>
<p>本サービスは、物件探しや購入の相談を希望された利用者に、ご本人の申込みにより、
提携の不動産会社をご案内することがあります。提携先との相談・媒介契約・売買契約は
利用者と提携先との間のものであり、運営者はその当事者になりません。提携の有無は、
診断の点数に影響しません。</p>
<p>「HOME INDEX 住まいのサービス」のページには、成果報酬型の広告を掲載することが
あります。広告のリンク先のサービスは各事業者が提供するもので、運営者は保険の募集や
住宅ローンの申込みの取り次ぎを行いません。広告の掲載と報酬は、診断の点数に影響
しません。</p>
<h2>第2条（参考情報であること・免責）</h2>
<p>本サービスの診断結果（成約事例の価格帯・スコア・防災/人口情報等）は、AIと公的データによる
<b>目安・参考情報</b>であり、物件の価値・適法性・再建築可否・取引の可否・安全性を保証するものでは
ありません。掲載データは取得時点のもので、最新性・正確性・完全性を保証しません。
実際の購入判断・契約・重要事項の確認は、宅地建物取引士など有資格の専門家および現地確認を
前提としてください。本サービスの利用または利用不能により生じたいかなる損害についても、
運営者は法令上許容される範囲で責任を負いません。</p>
<h2>第3条（禁止事項）</h2>
<p>利用者は、次の行為を行ってはなりません。(1) 法令または公序良俗に反する行為、
(2) 本サービスや第三者の権利・利益を侵害する行為、(3) 自動化ツール等による過度なアクセス・
本サービスの運営を妨げる行為、(4) 取得した情報の権利者の許諾なき再配布・商用転用、
(5) 本サービスを不動産取引の唯一の判断根拠として用いること。</p>
<h2>第4条（データの出典・第三者コンテンツ）</h2>
<p>本サービスは、国土交通省 不動産情報ライブラリ（不動産取引価格情報、用途地域、
災害リスク、周辺施設、学区、将来推計人口等）、国土地理院（住所から座標の特定）、
および OpenStreetMap のデータを加工して利用しています。
OpenStreetMap のデータは © OpenStreetMap contributors によるもので、
Open Database License（ODbL）に基づいて利用しています。
各データの権利は各提供元に帰属し、その利用条件にも従います。
将来、統計データ等のために他の公的データを追加して利用する場合があります。</p>
<h2>第5条（貼り付け情報の取り扱い）</h2>
<p>物件説明の解析は、利用者ご自身が取得・入力した情報を利用者の私的利用の範囲で処理するものです。
物件情報サイト等の規約に反する形での情報取得・利用は行わないでください。</p>
<h2>第6条（変更・中断）</h2>
<p>運営者は、利用者への事前通知なく本サービスの内容を変更・中断・終了することがあります。</p>
""" + _BILLING_TERMS + """
<h2>第""" + str(_TAIL_N) + """条（準拠法・管轄）</h2>
<p>本規約は日本法に準拠し、本サービスに関する紛争は運営者所在地を管轄する裁判所を
第一審の専属的合意管轄とします。</p>
<h2>第""" + str(_TAIL_N + 1) + """条（運営者）</h2>
<p>運営者：""" + OPERATOR + """<br>お問い合わせ：""" + CONTACT + """</p>
""")

# アカウント機能を使うときだけ足す記載。DATABASE_URL が無いときは
# 空文字になり、ポリシーは今までどおり「保存しない」と述べる。
_ACC_COLLECT = ("""
あわせて、アカウントをご利用の場合はメールアドレスをお預かりします。"""
                if db.enabled() else "")

# 診断の記録。DBが無い環境では1行も残らないので、そのときは
# 「残します」と書かない。使っていない機能について約束を書くと、
# 書いてあることと、していることがずれる。
_OBS_STORE = ("""
<p>ただし、地域ごとの傾向を知り、サービスを改善するために、
<b>診断された物件の記録</b>を残します。残すのは次のものです。</p>
<ul>
<li>診断した日と、物件の種別（戸建・マンション・土地）</li>
<li>所在地は<b>町名まで</b>（丁目・番地は残しません）</li>
<li>価格・面積・築年・駅からの徒歩分・用途地域</li>
<li>総合点・グレード・情報充足度・カテゴリ別の点数・注意項目の種類</li>
</ul>
<p><b>利用者を結びつける情報は含めません。</b>アカウントのID・セッション・
IPアドレスのいずれも記録しないため、この記録から特定の方をたどることは
できません。<b>世帯年収・頭金・他の借入は残しません。</b>PROで入力された本人・配偶者それぞれの年収と、お子さまの年齢も同じです。</p>
<p>この記録は<b>3年間</b>保存し、それを過ぎたものは自動的に削除します。</p>
""" if db.enabled() else """
<p>現在は、診断された物件の記録も残していません。</p>
""")

_ACC_STORE = ("""<p>アカウントをご利用の場合に限り、利用者ご自身が「保存する」を
押した診断結果を、比較のためにお預かりします。保存されるのは、そのときの
点数・カテゴリ別の内訳・価格判定・返済額と、対象物件の所在地・価格などの
入力内容です。<b>世帯年収は保存しません</b>。本人・配偶者それぞれの年収、頭金、お子さまの年齢も同じです（返済額の計算結果のみを持ちます）。
保存した内容は、マイページからいつでも削除できます。</p>
<p>会員登録で1物件だけPROを試せる「お試し」を使った場合、どの物件で使ったかを
見分けるために、物件の種別と住所から作った符号（ハッシュ値）だけをお預かりします。
<b>住所そのものは保存しません。</b></p>
<p>ログインはパスワードを用いず、メールアドレス宛の使い捨てリンクで行います。
<b>パスワードは保管しません。</b>リンクの文字列そのものも保存せず、
照合用のハッシュのみを持ち、ログイン用は30分、保存用は24時間で、どちらも
1回かぎりで無効になります。</p>
<p>ログインせずに結果画面の「この結果を保存する」を使った場合は、メールのリンクが
押されるまでのあいだ（最長24時間）、保存する診断結果とメールアドレスをお預かりします。
リンクが押されたら保存し、期限を過ぎたものは削除します。</p>
<p>結果画面から、メールアドレスだけで契約前チェックを始めた場合も、リンクが押される
までのあいだ（最長24時間）、物件の価格・面積・築年などの入力と診断の要点、メール
アドレスをお預かりします。<b>年収・頭金・家族の入力はお預かりしません</b>
（リンクを開いた画面で入れ直していただきます）。</p>"""
              if db.enabled() else "")

_ACC_PURPOSE = ("""、(5) アカウントの認証と、保存された診断結果の保管・表示"""
                if db.enabled() else "")
# 相談の取り次ぎの番号。アカウント機能の有無で (5) と (6) がずれる。
_REF_PURPOSE_N = "(6)" if db.enabled() else "(5)"

_ACC_MAIL = ("""<h2>5-2. メールの送信</h2>
<p>ログイン用のリンクと、診断結果を保存するためのリンクの送信に、
メール配信事業者（Resend）を利用します。この目的のためにメールアドレスを
同社へ送信します。保存用のメールには、物件の種別・価格・点数を書きます
（<b>所在地は書きません</b>）。広告・宣伝のメールはお送りしません。</p>""" if db.enabled() else "")

_PRIVACY_BODY = ("""
<p class="sub">最終改定日：2026年12月7日</p>
<h2>1. 取得する情報</h2>
<p>本サービスは、診断のために利用者が入力・貼り付けした情報（物件の所在地・価格・面積・築年・
駅距離・種別、任意入力の世帯年収・頭金等。PROでは本人と配偶者それぞれの年収、お子さまの年齢）を処理します。あわせて、アクセスに伴う技術情報
（IPアドレス等）を、不正利用防止・レート制限の目的で一時的に参照する場合があります。
提携の不動産会社への相談を申し込まれた場合は、申込みフォームに入力されたお名前・
メールアドレス・電話番号・相談の種類・物件または地域・状況・時期・相談内容を取得します。"""
+ _ACC_COLLECT + """</p>
<h2>2. 利用目的</h2>
<p>取得した情報は、(1) 診断結果の生成・表示、(2) 本サービスの品質改善、
(3) 不正・過度なアクセスの防止、(4) 地域ごとの傾向の把握（下記3の記録による）""" + _ACC_PURPOSE + """、
""" + _REF_PURPOSE_N + """ 相談を申し込まれた方の、提携の不動産会社への取り次ぎ
の目的にのみ利用します。診断のために不要な情報は取得しません。</p>
<h2>3. 保存・安全管理</h2>
<p><b>入力されたものをそのまま保存することはありません。</b>丁目・番地を含む住所、
年収（世帯・本人・配偶者）・頭金・他の借入・お子さまの年齢は、診断の計算に使うだけで、サーバー上に残しません
（不正防止のためのアクセス記録を除く）。</p>
""" + _OBS_STORE + """
<p>取り扱いにあたっては適切な安全管理措置を講じます。
地図・座標情報は各提供元の利用条件に従って取り扱います。</p>
<p>診断結果の画面では、同じ端末で前に診断した物件と並べて見られるよう、
直近の診断の要点（番地を除いた所在地・価格・点数）を、利用者のブラウザの中
（localStorage）に残します。<b>この記録は当サービスには送信されません。</b>
画面の「この端末の記録を消す」で、いつでも消せます。</p>""" + _ACC_STORE + """
<p><b>提携の不動産会社への相談の申込み</b>は、取り次ぎの記録として、申込みから
1年間保存し、その後削除します。</p>
<h2>4. 第三者提供</h2>
<p>法令に基づく場合を除き、利用者の同意なく個人情報を第三者に提供しません。
提携の不動産会社への相談を申し込まれた場合に限り、申込みフォームで提供先の会社名と
提供する項目を示して同意をいただいたうえで、その項目を提携先に提供します。
診断の点数、年収・頭金などの家計に関する入力は、提携先に提供しません。
診断に必要な範囲で公的データAPI等の外部サービスに対し、住所等の照会を行う場合があります。</p>
<h2>5. 外部サービス</h2>
<p>本サービスは、国土交通省 不動産情報ライブラリ・国土地理院のAPI、および
OpenStreetMap の Overpass API を利用します。診断のために、<b>入力された住所</b>
（座標を求めるため）と、そこから得た座標・市区町村コードを送信します。
<b>年収・頭金・他の借入・お子さまの年齢などの家計に関する入力は、外部に送信していません。</b>
これらは当サービス内での計算にのみ用います。
これらへの照会内容は各提供元の規約・プライバシーポリシーに従います。</p>
<p>「HOME INDEX 住まいのサービス」のページには、成果報酬型の広告のリンクを掲載することが
あります。広告の配信事業者（株式会社インタースペースの「アクセストレード」など）は、
そのページで広告が表示されたときと、リンクが押されたときに、Cookie 等で表示の回数や成果を
計測することがあります。診断の画面には、この計測を置いていません。当サービスは、
どのリンクが何回押されたかの件数だけを数え、誰が押したかは記録しません。</p>
""" + _ACC_MAIL + """
<h2>6. お問い合わせ・開示等の請求</h2>
<p>本ポリシーに関するお問い合わせ、保有個人データの開示・訂正・削除等のご請求は、
下記までご連絡ください。</p>
<p>運営者：""" + OPERATOR + """<br>お問い合わせ：""" + CONTACT + """</p>
<h2>7. 改定</h2>
<p>本ポリシーは、必要に応じて改定することがあります。重要な変更は本ページに掲示します。</p>
""")


# ---- 運営者について --------------------------------------------------
# 誰が作ったのかを示すページ。YMYL（金銭にかかわる話題）では、
# 書き手が分からないと内容が評価されない。中立性の主張の裏付けでもある。

_ABOUT_BODY = ("""
<p class="sub">HOME INDEX は、個人が運営しているサービスです。</p>

<h2>運営責任者</h2>
<p><b>""" + OPERATOR + """</b><br>
宅地建物取引士。住宅の売買仲介に従事しています。</p>
ABOUT_EMPLOYER_PLACEHOLDER

<h2>開発の経緯</h2>
<p>売買仲介の実務において、購入を検討される方が手にできる判断材料は
限られています。販売図面に記載されるのは、価格・面積・築年・駅からの距離など、
ごく一部の項目にとどまります。</p>
<p>近隣の成約価格と比べて割高であるか、災害の想定区域に該当するか、
将来にわたって人口が維持される地域か。いずれも公開されている情報でありながら、
検討段階の方の手元には届いていないのが実情です。</p>
<p>本サービスは、その隔たりを公的データによって埋めることを目的として
開発しました。</p>

ABOUT_WINDOW_PLACEHOLDER<h2>本サービスが行わないこと</h2>
<ul>
<li><b>不動産の仲介・媒介は行いません。</b></li>
ABOUT_REF_PLACEHOLDER
<li><b>採点に人の判断を介在させません。</b>配点は公開したルールのとおりであり、
 個別の診断に手を加えることはありません。</li>
<li><b>事業者間の情報は使用しません。</b>利用しているのは、どなたでも
 参照できる公的データに限られます。</li>
</ul>

<h2>使用しているデータ</h2>
<p>国土交通省 不動産情報ライブラリ（成約価格・災害リスク・用途地域・学区・
将来推計人口）、国土地理院（住所からの座標特定）、OpenStreetMap（商業施設）。
出典は診断結果の画面にも表示しています。</p>
<p>取得できなかった項目は「未取得」と表示します。<b>良い評価としては
数えません。</b>「調べていない」ことを「問題なし」の扱いにしない、という
線の引き方です。</p>
<p>災害リスクのように、確かめないと安全だと言えない項目は、<b>点数の上限を
下げます</b>（見ていないのに満点にはしません）。年収のように、無くても物件の
評価そのものは変わらない項目は、中立の点を置いて<b>情報充足度を下げます</b>。
どちらの場合も、何が未確認かを結果の画面に書き出します。</p>
<p>不明な項目を推測で補うことはいたしません。</p>

<h2>お問い合わせ</h2>
<p>""" + CONTACT + """</p>
<p class="sub">診断結果に関するご意見、記載の誤りのご指摘をお寄せください。
公的データの解釈に誤りがあった場合は訂正いたします。</p>
""")

_ABOUT_JSONLD = (
    '<script type="application/ld+json">'
    '{"@context":"https://schema.org","@type":"ProfilePage",'
    '"mainEntity":{"@type":"Person","name":"' + OPERATOR + '",'
    '"jobTitle":"宅地建物取引士",'
    '"knowsAbout":["不動産売買仲介","中古住宅","住宅購入"],'
    '"description":"住宅の売買仲介に従事する宅地建物取引士。"}}'
    '</script>')


@app.route("/about")
def about():
    """運営者について。氏名が仮のままなら出さない。"""
    if not operator_named():
        from flask import abort
        abort(404)
    on = referral_mod.enabled()
    return _legal_page(
        "運営者について",
        _fill(_ABOUT_BODY, _about_parts(on)) + _ABOUT_JSONLD, path="/about",
        desc=("HOME INDEX の運営者です。宅地建物取引士が個人で運営して"
              "います。物件は売らず、仲介もしません。診断は中立です。" if on else
              "HOME INDEX の運営者です。宅地建物取引士が個人で運営して"
              "います。物件は売らず、仲介も紹介もしません。"))


# 提携先が無いときは今までどおり。あるときは、提携を点数に持ち込まない約束と、
# 本人が申し込むまで渡さない約束に書き換える。
_ABOUT_REF_OFF = ("<li><b>仲介手数料・紹介料は一切受け取りません。</b>特定の物件、事業者、\n"
                  " 金融機関へ誘導することもありません。</li>")


# 運営者の勤務先と、窓口の提携先の関係（2026-11-21）。提携先が勤務先なら、
# 診断が勤務先から独立していることと、窓口の提携先は勤務先であることを、
# 分けて書く。伏せると「勤務先とは関係のない」が事実でなくなる。
_ABOUT_EMPLOYER_OFF = (
    "<p>宅地建物取引業者に在籍しておりますが、<b>本サービスは勤務先とは関係のない、\n"
    "個人による運営</b>です。勤務先の業務として行うものではなく、勤務先が保有する\n"
    "情報を利用したものでもありません。</p>")
_ABOUT_EMPLOYER_ON = (
    "<p>宅地建物取引業者に所属しておりますが、<b>診断は、所属する会社の業務としてでは\n"
    "なく、個人で運営しています。</b>所属する会社が保有する情報も使っていません。\n"
    "ただし、相談の窓口の提携先は所属する会社です（下記）。</p>")


def _about_parts(on: bool) -> dict:
    emp = [p for p in referral_mod.partners() if p.get("operator_employer")] if on else []
    window = ""
    if emp:
        names = "、".join(html.escape(p["name"]) for p in emp)
        window = ("<h2>相談の窓口について</h2>\n"
                  f"<p>運営者は、宅地建物取引士として{names}に所属しています。"
                  "HOME INDEX の<a href=\"/soudan\">相談の窓口</a>でご案内している"
                  "提携先は、この会社です。</p>\n"
                  "<p>診断は、会社の業務とは切り離して個人で運営しています。採点の"
                  "ルールは公開しているとおりで、提携先の物件だからといって点数を"
                  "上げることはありません。会社が保有する情報も使っていません。</p>\n"
                  "<p>提携先をご案内するのは、物件探しや購入の相談を希望され、"
                  "ご本人が申し込まれた場合だけです。</p>\n\n")
    return {
        "ABOUT_EMPLOYER_PLACEHOLDER": _ABOUT_EMPLOYER_ON if emp else _ABOUT_EMPLOYER_OFF,
        "ABOUT_WINDOW_PLACEHOLDER": window,
        "ABOUT_REF_PLACEHOLDER": _about_ref_on() if on else _ABOUT_REF_OFF,
    }


def _about_ref_on() -> str:
    ps = referral_mod.partners()
    rel = "".join(f"<br>{html.escape(x)}" for x in referral_mod.relation_lines(ps))
    return ("<li><b>診断の点数に、提携を持ち込みません。</b>提携の不動産会社があっても、\n"
            " 点数は同じ計算で出します。提携先の物件を加点することもありません。</li>\n"
            "<li><b>ご本人が申し込むまで、情報を渡しません。</b>物件探しや購入の相談を\n"
            " 希望された方にだけ、<a href=\"/soudan\">提携の不動産会社（"
            + html.escape(referral_mod.area_label()) + "）</a>をご案内します。\n "
            + html.escape(referral_mod.fee_line(ps)) + rel + "</li>")


# ---- 提携の不動産会社への相談窓口（2026-11-20） ----------------------------
# 中身の決まりごとは src/referral.py の冒頭に書いた。ここは画面だけ。
_SOUDAN_CSS = (
    ".sform label{display:block;font-size:14px;font-weight:700;margin:16px 0 6px}"
    ".sform input[type=text],.sform input[type=email],.sform input[type=tel],"
    ".sform select,.sform textarea{width:100%;box-sizing:border-box;font-size:16px;"
    "padding:10px 12px;border:1px solid #ccc;border-radius:8px;background:#fff}"
    ".sform .opt{display:block;font-weight:400;font-size:14px;margin:6px 0}"
    ".sform .hint{font-size:12px;color:#666;font-weight:400;margin-left:6px}"
    ".sform .stop{display:none;background:#fff6e5;border:1px solid #e0b25b;"
    "border-radius:8px;padding:10px 12px;font-size:13px;margin:8px 0 0}"
    ".sform .agree{background:#f6f6f4;border-radius:10px;padding:12px 14px;"
    "margin:18px 0 0;font-size:13px;line-height:1.8}"
    ".sform .agree label{margin:0;font-weight:400;font-size:13px}"
    ".sform button{display:block;width:100%;margin:18px 0 0;background:#111;color:#fff;"
    "border:0;border-radius:10px;padding:14px;font-size:16px;font-weight:700}"
    ".sform button:disabled{background:#999}"
    ".sform .hp{position:absolute;left:-9999px;width:1px;height:1px;overflow:hidden}"
    ".errs{background:#fff1f0;border:1px solid #e3a6a1;border-radius:8px;"
    "padding:10px 14px;margin:12px 0;font-size:14px}"
    ".pcard{border:1px solid #111;border-radius:12px;padding:14px 16px;margin:12px 0}"
    ".pcard dl{display:grid;grid-template-columns:7em 1fr;gap:6px 10px;margin:0;"
    "font-size:14px}.pcard dt{color:#666}.pcard dd{margin:0}"
    ".flow{counter-reset:f;list-style:none;padding:0;margin:8px 0}"
    ".flow li{counter-increment:f;position:relative;padding:8px 0 8px 36px;"
    "border-bottom:1px solid #eee;font-size:14px}"
    ".flow li::before{content:counter(f);position:absolute;left:0;top:8px;width:24px;"
    "height:24px;border-radius:50%;background:#111;color:#fff;font-size:12px;"
    "display:flex;align-items:center;justify-content:center}"
)

_SOUDAN_RATE: dict = {}
_SOUDAN_LIMIT = 5          # 1日・1IPあたりの申込み（いたずらで提携先を埋めないため）


def _soudan_rate_ok(ip) -> bool:
    now = time.time()
    lst = [t for t in _SOUDAN_RATE.get(ip, []) if t > now - 86400]
    if len(lst) >= _SOUDAN_LIMIT:
        _SOUDAN_RATE[ip] = lst
        return False
    lst.append(now)
    _SOUDAN_RATE[ip] = lst
    return True


_SOUDAN_JS = """
<script>
(function(){
 var a=document.getElementById('agree'),b=document.getElementById('send'),
     st=document.getElementById('stopOther'),out=OUT_OF_AREA;
 var sb=document.getElementById('stageBox'),pl=document.getElementById('prefLabel');
 function upd(){
  var o=document.querySelector('input[name=other]:checked');
  var applied=!!(o&&o.value==='applied');
  st.style.display=applied?'block':'none';
  b.disabled=!a.checked||applied||out;
  var t=document.querySelector('input[name=topic]:checked');
  var buy=!t||t.value==='buy';
  if(sb)sb.style.display=buy?'':'none';
  if(pl)pl.textContent=buy?'探している都県':'家・土地のある都県';
 }
 a.addEventListener('change',upd);
 document.querySelectorAll('input[name=other],input[name=topic]').forEach(function(r){
  r.addEventListener('change',upd);});
 upd();
})();
</script>
"""


def _soudan_body(v=None, errs=None):
    """相談の窓口。v はフォームの値（診断から来たときは address と kind）。"""
    v = v or {}
    esc = html.escape
    ps = referral_mod.partners()
    area = referral_mod.area_label()
    address = (v.get("address") or "").strip()
    has_addr = bool(address)
    out_of_area = has_addr and not referral_mod.partners_for(address)

    def pcard(p):
        rel = (f'<dt>運営者との関係</dt><dd>{esc(p["relation"])}</dd>'
               if (p.get("relation") or "").strip() else "")
        return (f'<div class="pcard"><dl><dt>会社名</dt><dd>{esc(p["name"])}</dd>'
                f'<dt>免許</dt><dd>{esc(p["license"])}</dd>'
                f'<dt>対応地域</dt><dd>{esc("・".join(p["areas"]))}</dd>'
                + (f'<dt>扱う物件</dt><dd>{esc(p["handles"])}</dd>'
                   if p.get("handles") else "")
                + rel + '</dl></div>')

    def chk(name, val, default=False):
        cur = v.get(name)
        return " checked" if (cur == val or (cur is None and default)) else ""

    def sel(name, val):
        return " selected" if v.get(name) == val else ""

    if has_addr:
        where = ('<label>相談したい物件<span class="hint">診断から引き継ぎました</span></label>'
                 f'<input type="text" name="address" value="{esc(address)}">'
                 f'<input type="hidden" name="kind" value="{esc(v.get("kind", ""))}">')
    else:
        opts = "".join(f'<option value="{esc(p)}"{sel("pref", p)}>{esc(p)}</option>'
                       for p in referral_mod.served_prefs())
        where = ('<label id="prefLabel">探している都県</label><select name="pref">'
                 f'<option value="">選んでください</option>{opts}</select>'
                 '<label>市区町村<span class="hint">任意</span></label>'
                 f'<input type="text" name="area" value="{esc(v.get("area", ""))}"'
                 ' placeholder="例：横浜市港北区、世田谷区">')
    warn_area = ('<p class="stop" style="display:block">この物件は、提携先の対応地域'
                 f'（{esc(area)}）の外です。今はご案内できません。</p>'
                 if out_of_area else "")
    choose = ""
    if len(ps) > 1:
        choose = ('<label>相談する会社<span class="hint">対応地域を確かめて選んでください</span></label>'
                  + "".join(f'<span class="opt"><input type="radio" name="partner" '
                            f'value="{esc(p["key"])}"{chk("partner", p["key"])}> '
                            f'{esc(p["name"])}（{esc("・".join(p["areas"]))}）</span>'
                            for p in ps))
    names = "、".join(p["name"] for p in ps)
    # 相談の種類（2026-11-23）。診断から来たときは購入のまま。
    topic_html = "".join(
        f'<span class="opt"><input type="radio" name="topic" value="{k}"'
        f'{chk("topic", k, default=(k == "buy"))}> {esc(t)}</span>'
        for k, t in referral_mod.TOPICS.items())
    default_stage = "found" if has_addr else "search"
    stage_html = "".join(
        f'<span class="opt"><input type="radio" name="stage" value="{k}"'
        f'{chk("stage", k, default=(k == default_stage))}> {esc(t)}</span>'
        for k, t in referral_mod.STAGES.items())
    other_html = "".join(
        f'<span class="opt"><input type="radio" name="other" value="{k}"'
        f'{chk("other", k, default=(k == "none"))}> {esc(t)}</span>'
        for k, t in referral_mod.OTHERS.items())
    when_html = "".join(f'<option{sel("when", w)}>{esc(w)}</option>'
                        for w in referral_mod.WHENS)
    err_html = ('<div class="errs">' + "<br>".join(esc(e) for e in errs) + "</div>"
                if errs else "")
    paid = any(p.get("referral_fee") for p in ps)
    fee_more = "" if paid else ("受け取ることになった場合は、このページと窓口を"
                                "出す場所に書きます。")
    return f"""
<p>HOME INDEX は物件を売りません。仲介もしません。物件探し・購入、住み替え、
空き家や相続した家・土地の売却の相談を希望される方に、{esc(area)}の物件を扱う
<b>提携の不動産会社</b>をご案内しています。相談は無料です。</p>

<h2>提携の不動産会社</h2>
{"".join(pcard(p) for p in ps)}
<p class="sub">仲介は提携先が行います。契約に進んだ場合の仲介手数料は、提携先との
取り決めになります（上限は<a href="/guide/chukai-tesuryo-jougen">法律と告示</a>で決まっています）。</p>

<h2>HOME INDEX が約束すること</h2>
<ul>
<li><b>点数は同じ計算です。</b>提携しているかどうかで、診断の点数は変わりません。提携先の物件を加点することもありません。</li>
<li><b>申し込むまで、情報は渡しません。</b>このフォームを送ったときにだけ、下に書いた項目を提携先に渡します。診断の点数や、入力した年収・頭金は渡しません。</li>
<li><b>{esc(referral_mod.fee_line(ps))}</b>{fee_more}</li>
</ul>

<h2>流れ</h2>
<ol class="flow">
<li>このフォームを送る</li>
<li>提携先から、メールか電話で連絡が来る</li>
<li>提携先と相談する。物件探しや内見、売却に進むかは、ご自身で決めてください</li>
<li>購入や売却を頼む場合は、提携先と媒介契約を結ぶ</li>
</ol>

<h2 id="form">申込み</h2>
{err_html}
<form class="sform" method="post" action="/soudan/send">
<input type="hidden" name="from" value="{esc(v.get("from", ""))}">
<div class="hp" aria-hidden="true"><label>ウェブサイト<input type="text" name="website" tabindex="-1" autocomplete="off"></label></div>
<label>相談の種類</label>
{topic_html}
{where}
{warn_area}
{choose}
<div id="stageBox">
<label>いまの状況</label>
{stage_html}
</div>
<label>ほかの不動産会社とのやりとり</label>
{other_html}
<p class="stop" id="stopOther">ほかの会社で申込みや契約（売却なら媒介契約）に進んでいる物件は、
ご案内できません。進めている会社とのやりとりを、そのまま続けてください。</p>
<label>時期</label>
<select name="when">{when_html}</select>
<label>お名前</label><input type="text" name="name" value="{esc(v.get("name", ""))}" autocomplete="name">
<label>メールアドレス</label><input type="email" name="email" value="{esc(v.get("email", ""))}" autocomplete="email">
<label>電話番号<span class="hint">任意</span></label><input type="tel" name="tel" value="{esc(v.get("tel", ""))}" autocomplete="tel">
<label>相談したいこと<span class="hint">任意</span></label>
<textarea name="note" rows="4" placeholder="予算、広さ、通勤先、気になっている点など">{esc(v.get("note", ""))}</textarea>
<div class="agree"><label><input type="checkbox" name="agree" id="agree">
 上の項目（相談の種類・お名前・連絡先・物件または地域・状況・時期・相談したいこと）を、
 <b>{esc(names)}</b>に提供することに同意します。診断の点数や入力した年収などは渡しません。
 <a href="/privacy">プライバシーポリシー</a></label></div>
<button type="submit" id="send" disabled>提携の不動産会社に相談を申し込む</button>
</form>
""" + _SOUDAN_JS.replace("OUT_OF_AREA", "true" if out_of_area else "false")


def _soudan_page(body: str, done: bool = False):
    area = referral_mod.area_label()
    if done:
        return _legal_page("お申込みを受け付けました",
                           "<style>" + _SOUDAN_CSS + "</style>" + body)
    return _legal_page(
        f"購入・住み替え・売却の相談（{area}）",
        "<style>" + _SOUDAN_CSS + "</style>" + body, path="/soudan",
        desc=(f"{area}で物件探し・購入、住み替え、空き家や相続した家・土地の売却の"
              "相談を希望される方に、提携の不動産会社をご案内します。HOME INDEX は"
              "物件を売らず、仲介もしません。診断の点数は提携と関係なく同じ計算です。"))


@app.route("/soudan", methods=["GET", "POST"])
def soudan():
    """相談の窓口。提携先が設定されていなければ、ページごと無い。

    POST は診断の結果から来たとき（物件の住所を引き継ぐ）。住所をURLに
    載せないために POST で受ける。
    """
    if not referral_mod.enabled():
        from flask import abort
        abort(404)
    _seen("view_soudan")
    if request.method == "POST":
        f = request.form
        v = {"address": (f.get("address") or "").strip()[:120],
             "kind": f.get("kind", ""),
             "from": "result" if f.get("from") == "result" else "page"}
        if v["from"] == "result":
            metrics.bump("soudan_from_result")
    else:
        v = {"from": "lp" if request.args.get("from") == "lp" else "page"}
    return _soudan_page(_soudan_body(v))


@app.route("/soudan/send", methods=["POST"])
def soudan_send():
    if not referral_mod.enabled():
        from flask import abort
        abort(404)
    f = request.form
    if not _soudan_rate_ok(_client_ip()):
        return _soudan_page(_soudan_body(dict(f), [
            "本日の受付の上限に達しました。明日以降にお申し込みください。"]))
    r, errs = referral_mod.validate(f)
    if errs:
        return _soudan_page(_soudan_body(dict(f), errs))
    p = r["partner"]
    ok, why = mailer.send(referral_mod.notify_address(p), referral_mod.subject(r),
                          referral_mod.mail_html(r), referral_mod.mail_text(r))
    if not ok:
        # 個人の情報はログに出さない。
        print(f"[referral] 提携先 {p['key']} への送信に失敗: {why}")
        return _soudan_page(_soudan_body(dict(f), [
            "申込みを送れませんでした。時間をおいて、もう一度お試しください。"]))
    # 運営者にも同じものを控えとして送る（届いたかを確かめるため）。
    if "@" in CONTACT:
        mailer.send(CONTACT, "［控え］" + referral_mod.subject(r),
                    referral_mod.mail_html(r), referral_mod.mail_text(r))
    referral_mod.store(r)
    metrics.bump("soudan_sent")
    esc = html.escape
    rows = "".join(f"<tr><th>{esc(k)}</th><td>{esc(val)}</td></tr>"
                   for k, val in referral_mod.shared_rows(r))
    note = p.get("contact_note") or "提携先から、メールか電話でご連絡します。"
    body = f"""
<p><b>{esc(p["name"])}</b>にお申込みを送りました。{esc(note)}</p>
<h2>提携先に渡した内容</h2>
<table>{rows}</table>
<p class="sub">診断の点数、入力した年収・頭金は渡していません。
連絡が来ない場合や、申込みを取り消したい場合は、{esc(CONTACT)} までご連絡ください。</p>
<p><a href="/">トップへ戻る</a></p>
"""
    return _soudan_page(body, done=True)


# ---- HOME INDEX 住まいのサービス（グループのページ群、2026-11-23） ----------
# 決まりごとは src/group.py の冒頭。広告のリンクが1つも無ければ全部404。
_GROUP_CSS_PAGE = (
    "h2{margin-top:22px}"
)


def _group_page(title, body, path=None, desc=None):
    return _legal_page(title, "<style>" + group_mod.CSS + _GROUP_CSS_PAGE + "</style>"
                       + body, path=path, desc=desc)


@app.route("/services")
def services_hub():
    if not group_mod.enabled():
        from flask import abort
        abort(404)
    _seen("view_services")
    if request.args.get("from") in ("result", "land", "finance"):
        metrics.bump("services_from_" + request.args["from"])
    esc = html.escape
    cats = "".join(
        f'<a href="/services/{c}"><b>{esc(group_mod.CATEGORIES[c]["title"])}</b>'
        f'<span>{esc(group_mod.CATEGORIES[c]["lead"])}</span></a>'
        for c in group_mod.categories())
    soudan = ""
    if referral_mod.enabled():
        soudan = (f'<a href="/soudan?from=page"><b>住み替え・空き家・相続の相談'
                  f'（{esc(referral_mod.area_label())}）</b><span>提携の不動産会社を'
                  'ご案内します。広告ではなく、ご本人の申込みでつなぐ窓口です。'
                  f'{esc(referral_mod.fee_line(referral_mod.partners()))}</span></a>')
    body = ("<p>家を買うまでと、買ったあとに要る手続きのうち、比べて選ぶものを"
            "まとめました。何を確かめればよいかを先に書き、そのあとに見積もりや"
            "比較のサービスを載せています。</p>"
            f'<div class="gcats">{cats}{soudan}</div>'
            '<p class="sub">診断（<a href="/">HOME INDEX</a>）は中立のまま、広告を'
            '置いていません。このページの広告は、診断の点数に関係しません。</p>')
    return _group_page(group_mod.BRAND, body, path="/services",
                       desc=("家を買うまでと買ったあとに、比べて選ぶもの（注文住宅の依頼先・"
                             "住宅ローン・火災保険）の確かめ方と、見積もり・比較サービスの"
                             "広告をまとめたページです。"))


@app.route("/services/<cat>")
def services_category(cat):
    if cat not in group_mod.CATEGORIES or cat not in group_mod.categories():
        from flask import abort
        abort(404)
    _seen("view_services")
    if request.args.get("from") in ("result", "land", "finance"):
        metrics.bump("services_from_" + request.args["from"])
    esc = html.escape
    c = group_mod.CATEGORIES[cat]
    checks = "".join(
        f'<li><b>{esc(t)}</b><span>{esc(d)}</span><br>'
        f'<a href="{esc(href)}">{esc(lt)} →</a></li>'
        for t, d, href, lt in c["checks"])
    cards = "".join(group_mod.offer_card(o) for o in group_mod.offers(cat))
    body = (f'<p>{esc(c["lead"])}</p>'
            "<h2>比べる前に確かめること</h2>"
            f'<ul class="gchk">{checks}</ul>'
            "<h2>見積もり・比較のサービス（広告）</h2>"
            f'<p class="sub">{esc(c["stance"])}</p>'
            f"{cards}"
            f'<p class="sub"><a href="/services">{group_mod.BRAND}の一覧へ</a></p>')
    return _group_page(f'{c["title"]}｜{group_mod.BRAND}', body,
                       path=f"/services/{cat}",
                       desc=(c["lead"] + "確かめることと、見積もり・比較サービスの"
                             "広告をまとめました。"))


@app.route("/go/<key>")
def go_offer(key):
    """広告のリンクへ送る。件数だけ数える（誰が押したかは残さない）。"""
    o = group_mod.offer(key)
    if not o:
        from flask import abort
        abort(404)
    metrics.bump("go_" + o["category"])
    resp = redirect(o["url"], code=302)
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer-when-downgrade"
    return resp


@app.route("/terms")
def terms():
    return _legal_page("利用規約", with_price(_TERMS_BODY), path="/terms",
                       desc="HOME INDEX の利用規約です。"
                            "診断結果が参考情報であること、有料プランの"
                            "料金・解約・返金について定めています。")


@app.route("/privacy")
def privacy():
    return _legal_page(
        "プライバシーポリシー", _PRIVACY_BODY, path="/privacy",
        desc="HOME INDEX が取得する情報と、その扱いです。"
             "入力そのものは保存しません。診断された物件は町名までを記録し、"
             "3年で削除します。世帯年収・頭金は残しません。")


# ---- 特定商取引法に基づく表記 ----------------------------------------
# 有償で提供するときに義務が生じる。氏名（個人事業者は戸籍上の氏名）・住所・
# 電話番号は「請求があれば遅滞なく提供する」という省略規定の対象外で、
# 広告に表示しなければならない。
# 仮の値のまま出すと表示義務を満たさないので、揃うまでページごと出さない。

_TOKUSHO_BODY = ("""
<p class="sub">本表記は、有料プラン（PRO）の提供に関するものです。
 無料でご利用いただける範囲には課金は発生しません。</p>
<h2>販売事業者</h2>
<p>HOME INDEX（""" + OPERATOR + """）</p>
<h2>運営責任者</h2>
<p>""" + OPERATOR + """</p>
<h2>所在地</h2>
<p>""" + (OPERATOR_ADDRESS or "〔所在地〕") + """</p>
<h2>電話番号</h2>
<p>""" + (OPERATOR_TEL or "〔電話番号〕") + """<br>
<span class="sub">受付時間および連絡方法は、下記のメールでもお受けします。</span></p>
<h2>メールアドレス</h2>
<p>""" + CONTACT + """</p>
<h2>販売価格</h2>
<p>""" + PRICE_PLACEHOLDER + """<br>
<span class="sub">1回のお支払いで、お支払いの完了から90日間ご利用いただけます。
 <b>自動更新はありません。</b>継続して請求することもありません。</span></p>
<h2>商品代金以外に必要な費用</h2>
<p>インターネット接続に要する通信料は、お客様のご負担となります。
 それ以外に当方が申し受ける費用はありません。</p>
<h2>支払方法・支払時期</h2>
<p>クレジットカード決済。お申込み時に1回だけお支払いいただきます。</p>
<h2>サービスの提供時期</h2>
<p>決済の完了後、ただちにご利用いただけます。</p>
<h2>利用期間の終了・返金について</h2>
<p>90日が過ぎると、自動的に無料プランに切り替わります。解約の手続きは要りません。<br>
 <b>本サービスは役務の提供であり、性質上、返品はできません。</b>
 お支払いの完了後の取消し・返金はお受けしておりません。<br>
 利用期間の終了後も、保存された診断結果は消去されません。無料プランの保存件数を
 超えている分も引き続きご覧いただけます（新たな保存はできません）。</p>
<h2>動作環境</h2>
<p>インターネットに接続できる端末と、標準的なウェブブラウザ。</p>
""")


# 目印を書き損じると、規約に「〔ここに料金〕」がそのまま出る。
assert PRICE_PLACEHOLDER in _TOKUSHO_BODY, "特商法の料金欄の目印が無い"
assert (PRICE_PLACEHOLDER in _TERMS_BODY) == billing_on(), \
    "規約の料金欄の目印が、課金の有無と合っていない"


@app.route("/tokushoho")
def tokushoho():
    """特定商取引法に基づく表記。有料提供の準備が整うまでは出さない。"""
    if not billing_on():
        from flask import abort
        abort(404)
    return _legal_page("特定商取引法に基づく表記",
                       with_price(_TOKUSHO_BODY))


@app.route("/")
def index():
    """トップページ。サービスの説明を置き、診断（/buy）へ送る。"""
    _seen("view_lp")
    base = request.url_root.rstrip("/")
    return _lp_now().replace("CANONICAL_URL", base + "/")


@app.route("/buy")
def buy():
    """購入診断（戸建）の入力フォーム。以前の / がこのURLになった。"""
    _seen("view_buy")
    return render_template_string(FORM, v=_example_v(), listing="", banner=None)


# ---- 解説記事 --------------------------------------------------------
# 記事の中身は src/guides.py。ここは器だけを持つ。
#
# 法的なページ（_legal_page）と分けているのは、検索結果に出す前提の
# 作りが要るため。meta description、canonical、OGP、Article の構造化
# データ、パンくず。とくに author を /about の運営者に紐づけることが
# 効く。YMYL（金銭にかかわる話題）では、誰が書いたか分からない内容は
# 評価されない。

_GUIDE_CSS = (
    # 枠・色・余白は共通のものを使う（CARD_CSS）。解説は読みものなので、
    # 見出しと本文だけ自前にする。
    CARD_CSS
    + 'h1{font-size:21px;margin:0 0 8px;line-height:1.55;letter-spacing:0}'
    # カードの見出しは棒つきの札。長文の記事には向かないので罫に戻す。
    # ::before を content:none で消さないと、空の箱が残って字が寄る。
    'h2{display:block;font-size:17px;font-weight:700;margin:34px 0 10px;'
    'color:#111;border-left:3px solid #14395C;padding-left:10px;'
    'line-height:1.55;letter-spacing:0;'
    # 目次から飛んだとき、見出しが上のバーに隠れないようにする
    'scroll-margin-top:80px}'
    'h2::before{content:none}'
    # 長い記事では h2 だけだと節が大きくなりすぎる。中見出しを足す。
    # カードの棒つきの札は当てない（h2 と同じ理由）。
    'h3{font-size:15px;font-weight:700;margin:24px 0 6px;color:#111;'
    'letter-spacing:0;line-height:1.6;scroll-margin-top:80px}'
    'h3::before{content:none}'
    'p,li{font-size:15px;line-height:1.95}'
    'li{margin-bottom:4px}'
    'a{color:#111}'
    '.sub{color:var(--sub);font-size:13px;line-height:1.8}'
    '.meta{color:var(--sub);font-size:13px;margin:0 0 16px}'
    '.lead{background:#fafbfc;border:1px solid var(--line);border-radius:14px;'
    'padding:14px 16px;margin:0 0 6px}'
    # 条文をそのまま引くところ。私の言い換えと見分けがつくように。
    'blockquote{margin:12px 0;padding:12px 16px;border-left:3px solid var(--line);'
    'background:#fafbfc;border-radius:0 10px 10px 0;font-size:14.5px;'
    'line-height:1.9;color:#33404f}'
    '.formula{background:#fafbfc;border:1px solid var(--line);border-radius:10px;'
    'padding:11px 14px;text-align:center}'
    '.toc{border:1px solid var(--line);border-radius:14px;padding:14px 18px 15px;'
    'margin:20px 0 4px}'
    '.toc>span{display:block;font-size:11px;color:var(--sub);letter-spacing:.14em;'
    'margin-bottom:8px}'
    '.toc ol{margin:0;padding-left:1.35em}'
    '.toc li{font-size:14px;line-height:1.85;margin:0}'
    '.toc a{color:#1f2937;text-decoration:none}'
    '.toc a:hover{text-decoration:underline}'
    # 記事の表は枠のあるほうが読みやすい。共通の罫だけの表とは別に持つ。
    'table{border-collapse:collapse;width:100%;margin:12px 0}'
    'th,td{border:1px solid var(--line);padding:8px 10px;text-align:left;'
    'font-size:14px;letter-spacing:0}'
    'th{background:#fafbfc;font-weight:600;color:var(--ink)}'
    '.share{margin:26px 0 0;display:flex;align-items:center;gap:10px;'
    'flex-wrap:wrap;font-size:13px;color:#5f6773}'
    '.share a,.share button{display:inline-block;border:1px solid var(--line);'
    'border-radius:999px;padding:8px 15px;font-size:13px;color:#1f2937;'
    'background:#fff;text-decoration:none;cursor:pointer;font-family:inherit}'
    '.share a:hover,.share button:hover{border-color:#111}'
    '.after{margin-top:34px;border-left:3px solid #14395C;background:#fafbfc;'
    'padding:14px 16px;border-radius:0 14px 14px 0}'
    '.after p{margin:0;font-size:15px;line-height:1.85}'
    '.after a{color:#14395C;font-weight:700}'
    '.cards{list-style:none;padding:0;margin:0}'
    '.cards li{border-top:1px solid #f0f2f5;padding:16px 0;margin:0}'
    '.cards li:first-child{border-top:none;padding-top:4px}'
    '.cards a{font-weight:700;font-size:16px;text-decoration:none;line-height:1.5}'
    # 解説の一覧の分類は、押すと開く（2026-12-24）。90本近くを一列に並べると、
    # 読みたい分類に辿り着く前に画面が尽きる。リンクはHTMLに残すので巡回は辿れる。
    '.topic{border:1px solid var(--line);border-radius:14px;margin:10px 0;background:#fff}'
    '.topic>summary{list-style:none;cursor:pointer;padding:14px 16px;display:flex;'
    'align-items:center;justify-content:space-between;gap:12px}'
    '.topic>summary::-webkit-details-marker{display:none}'
    '.topic>summary h2{margin:0;font-size:17px;line-height:1.5}'
    '.topic>summary .note{display:block;font-size:13px;color:#5f6773;margin-top:2px;'
    'line-height:1.6}'
    '.topic>summary::after{content:"＋";flex:none;font-size:18px;color:#14395C;'
    'font-weight:700}'
    '.topic[open]>summary::after{content:"－"}'
    '.topic>summary:hover h2{color:#14395C}'
    '.topic .cards{padding:0 16px 6px;border-top:1px solid #f0f2f5}'
    '.newest .cards li{padding:10px 0}'
    '.newest .cards a{font-size:15px}'
    '.logo-img{height:64px;width:auto;max-width:100%;display:block}'
    + BRAND_CSS)


def _guide_base() -> str:
    return request.url_root.rstrip("/")


def _load_og_manifest():
    """記事ごとのOG画像の対応表。無ければ空。

    画像は tools/make_images.py で焼いてコミットする。実行時に作らない
    のは、本番のコンテナに日本語フォントが無いため。焼いていない記事は
    共通の画像に落ちるだけで、ページは普通に出る。
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "static", "og", "manifest.json")
    try:
        with open(path, encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return {}


OG_GUIDES = _load_og_manifest()


def _guide_og(base: str, g=None) -> str:
    """OG画像のURL。記事のものが焼いてあればそれを使う。"""
    if g is not None and g.slug in OG_GUIDES:
        return f"{base}/static/og/{g.slug}.png?v=1"
    return f"{base}/static/ogp.png?v=1"


_H2 = re.compile(r"<h2>(.*?)</h2>", re.S)


# 日本語は語のあいだに空白を置かない。記事のソースは読みやすさのために文の
# 途中で改行しているが、ブラウザは改行を空白1つとして描くので、「制度を 見て
# います」のように文の中に隙間が出ていた（全記事。2026-10-08に気づいた）。
# 改行の前後が日本語（またはリンク・太字の境目）のときだけ詰める。英数字どうしの
# 改行は語の区切りなので、空白として残す。
_JA_BREAK = re.compile(
    r"([^\x00-\x7f]|</a>|</b>)[ \t]*\r?\n[ \t]*(?=[^\x00-\x7f]|<a |<b>)")


# 改行を詰めない要素。
_KEEP_AS_IS = re.compile(
    r"(<(textarea|pre|script|style)\b.*?</\2>)", re.S | re.I)


def _join_ja_lines(text: str) -> str:
    """日本語どうしの間の改行を詰める。中身をそのまま見せる要素には触らない。

    textarea は利用者が貼った物件説明が入って戻ってくることがあり、改行を
    詰めると入力そのものを書き換えてしまう。pre・script・style も同じ理由。
    """
    out, pos = [], 0
    for m in _KEEP_AS_IS.finditer(text):
        out.append(_JA_BREAK.sub(r"\1", text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_JA_BREAK.sub(r"\1", text[pos:]))
    return "".join(out)


def _with_toc(body: str):
    """本文の見出しから目次を作り、あわせて見出しに id を振る。

    id を記事側に書かせない。書き忘れると目次のリンクだけが外れ、
    しかも見た目では気づけない。

    見出しが2つ以下の記事に目次は要らない。画面を占めるだけになる。
    """
    heads = []

    def tag(m):
        n = len(heads) + 1
        heads.append((f"h{n}", re.sub(r"<[^>]+>", "", m.group(1)).strip()))
        return f'<h2 id="h{n}">{m.group(1)}</h2>'

    body = _H2.sub(tag, body)
    if len(heads) < 3:
        return "", body
    items = "".join(f'<li><a href="#{i}">{html.escape(t)}</a></li>'
                    for i, t in heads)
    return f'<nav class="toc"><span>目次</span><ol>{items}</ol></nav>', body


def _jsonld(obj) -> str:
    """構造化データを埋め込む。閉じタグに化ける文字だけ逃がす。"""
    body = json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")
    return f'<script type="application/ld+json">{body}</script>'


def _guide_shell(title, description, path, head_extra, body, og=None) -> str:
    """記事と一覧に共通の外側。検索結果に出す前提の head を持つ。"""
    base = _guide_base()
    url = base + path
    t = html.escape(title)
    d = html.escape(description)
    return ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{t}｜HOME INDEX</title>'
            f'<meta name="description" content="{d}">'
            f'<link rel="canonical" href="{url}">'
            '<meta property="og:type" content="article">'
            '<meta property="og:site_name" content="HOME INDEX">'
            f'<meta property="og:title" content="{t}">'
            f'<meta property="og:description" content="{d}">'
            f'<meta property="og:url" content="{url}">'
            f'<meta property="og:image" content="{og or _guide_og(base)}">'
            '<meta property="og:image:width" content="1200">'
            '<meta property="og:image:height" content="630">'
            '<meta name="twitter:card" content="summary_large_image">'
            + FONT_LINK + ICON_LINKS + head_extra
            + f'<style>{_GUIDE_CSS}</style></head><body>'
            + brand_bar("解説")
            + '<div class="wrap">'
            + f'<div class="card">{brand_lockup("gd")}{body}</div>'
            + FOOTER + '</div></body></html>')


def _share_row(base, g) -> str:
    """記事を共有するボタン。記事だけに置く（診断結果には置かない）。

    診断結果を共有できる形にすると、住所や年収を含むURLが出回る作りに
    なる。結果画面の「画像として保存」は、中身を自分で見てから渡せる
    ので別の話。
    """
    url = f"{base}/guide/{g.slug}"
    q = urllib.parse.quote(url, safe="")
    t = urllib.parse.quote(g.title, safe="")
    return (
        '<p class="share"><span>この記事を共有</span>'
        f'<a href="https://x.com/intent/post?text={t}&amp;url={q}"'
        ' target="_blank" rel="noopener nofollow">X</a>'
        f'<a href="https://social-plugins.line.me/lineit/share?url={q}"'
        ' target="_blank" rel="noopener nofollow">LINE</a>'
        f'<button type="button" class="copy" data-url="{html.escape(url)}">'
        'URLをコピー</button></p>'
        '<script>document.querySelectorAll(".copy").forEach(function(b){'
        'b.addEventListener("click",function(){'
        'navigator.clipboard.writeText(b.dataset.url).then(function(){'
        'var o=b.textContent;b.textContent="コピーしました";'
        'setTimeout(function(){b.textContent=o},1600);})'
        '.catch(function(){});});});</script>')


def _breadcrumbs(base, extra=None):
    items = [{"@type": "ListItem", "position": 1, "name": "ホーム",
              "item": base + "/"},
             {"@type": "ListItem", "position": 2, "name": "解説",
              "item": base + "/guide"}]
    if extra:
        items.append({"@type": "ListItem", "position": 3, "name": extra})
    return {"@type": "BreadcrumbList", "itemListElement": items}


@app.route("/guide")
def guide_index():
    base = _guide_base()

    def _item(g):
        return (f'<li><a href="/guide/{g.slug}">{html.escape(g.title)}</a>'
                f'<p class="sub" style="margin:6px 0 0">'
                f'{html.escape(g.description)}</p>'
                f'<p class="meta" style="margin:6px 0 0">{g.published}</p></li>')

    # 公開順に一列だと、増えるほど読みたいものに辿り着けない。
    # 点数の話を知りたい人と、災害の区域を調べたい人は別のものを探している。
    # 分類は閉じておき、押すと開く（2026-12-24。一覧が長すぎた）。
    topics = guides.by_topic()
    groups = "".join(
        f'<details class="topic" id="t{i}"><summary><div>'
        f'<h2>{html.escape(title)}</h2>'
        f'<span class="note">{html.escape(note)}（{len(items)}本）</span>'
        f'</div></summary>'
        f'<ul class="cards">{"".join(_item(g) for g in items)}</ul></details>'
        for i, (title, note, items) in enumerate(topics, 1))
    newest = sorted(guides.all_guides(), key=lambda g: g.published,
                    reverse=True)[:5]
    latest = "".join(
        f'<li><a href="/guide/{g.slug}">{html.escape(g.title)}</a>'
        f'<p class="meta" style="margin:4px 0 0">{g.published}</p></li>'
        for g in newest)
    total = len(guides.all_guides())
    body = ('<h1>解説</h1>'
            '<p class="sub">診断で使っている数字の根拠を、記事で解説しています。'
            '出典は本文に明記します。</p>'
            f'<section class="newest"><h2>新しい記事</h2>'
            f'<ul class="cards">{latest}</ul></section>'
            f'<p class="sub" style="margin:22px 0 4px">全{total}本を分類しています。'
            '分類を押すと、記事の一覧が開きます。</p>'
            f'{groups}'
            # 分類へのリンク（/guide#t3）で来た人には、その分類を開いて見せる。
            '<script>(function(){try{var h=location.hash.slice(1);'
            'var d=h&&document.getElementById(h);'
            'if(d&&d.tagName==="DETAILS"){d.open=true;d.scrollIntoView();}'
            '}catch(e){}})();</script>')
    return _guide_shell(
        "解説", "住宅の購入判断に必要な公的データの読み方を、"
                "出典を示して解説します。HOME INDEX の診断で使っている数字の根拠です。",
        "/guide", _jsonld({"@context": "https://schema.org",
                           "@graph": [_breadcrumbs(base)]}), body)


@app.route("/guide/<slug>")
def guide_page(slug):
    g = guides.by_slug(slug)
    if g is None:
        from flask import abort
        abort(404)
    # 記事ごとの内訳はSearch Consoleで見る。ここは合計だけでよい。
    _seen("view_guide")
    base = _guide_base()
    article = {"@type": "Article", "headline": g.title,
               "description": g.description, "inLanguage": "ja",
               "datePublished": g.published, "dateModified": g.updated,
               "mainEntityOfPage": f"{base}/guide/{g.slug}",
               "publisher": {"@type": "Organization", "name": "HOME INDEX",
                             "url": base + "/"}}
    if operator_named():
        # 書き手を /about の運営者ページに紐づける。名前が仮のままなら
        # 出さない。誰でもない著者を名乗るくらいなら、著者を書かない。
        article["author"] = {"@type": "Person", "name": OPERATOR,
                             "url": base + "/about"}
    head = _jsonld({"@context": "https://schema.org",
                    "@graph": [article, _breadcrumbs(base, g.title)]})
    updated = (f"　更新 {g.updated}" if g.updated != g.published else "")
    toc, article = _with_toc(_join_ja_lines(g.body))
    body = ('<p class="meta"><a href="/guide">← 解説の一覧</a></p>'
            f'<h1>{html.escape(g.title)}</h1>'
            f'<p class="meta">{g.published}{updated}'
            + (f'　/　{html.escape(OPERATOR)}（宅地建物取引士）'
               '　<a href="/about">運営者について</a>' if operator_named() else '')
            + '</p>'
            f'<div class="lead"><p style="margin:0">{_join_ja_lines(g.lead)}</p></div>'
            + toc + article
            + '<div class="after"><p>この記事の数字は、診断の採点にそのまま'
              f'使っています。<a href="{g.cta_href}">{html.escape(g.cta_text)}'
              '</a>'
            + (f'　・　<a href="{g.cta2_href}">{html.escape(g.cta2_text)}</a>'
               if getattr(g, "cta2_href", "") else "")
            + '</p>'
            # 記事の評価をトップへ流す（2026-11-21）。トップへのリンクが文中に
            # 無く、トップは検索での表示が90日で0回だった。言葉でつなぐ。
            '<p>HOME INDEX（ホームインデックス）は、戸建・マンション・土地を'
            '購入前に公的データで100点採点する、<a href="/">住宅購入の無料'
            '診断ツール</a>です。</p></div>'
            + _share_row(base, g))
    return _guide_shell(g.title, g.description, f"/guide/{g.slug}", head, body,
                        og=_guide_og(base, g))


# サイトマップに載せるのはGETで開けるページだけ。
# 診断結果はPOSTでしか生成されず、固有のURLを持たないのでクロール対象にならない。
SITEMAP_PATHS = ["/", "/buy", "/mansion", "/land",
                 # 見本の結果。採点の中身と出典を、入力せずに見られる
                 # 実質的な内容ページ。**外部APIを叩く**ので、巡回が
                 # 増えると不動産情報ライブラリの呼び出し回数を使う。
                 # 戸建だけ載せていなかったのを揃えた。
                 "/sample", "/sample/land",
                 "/copy-guide", "/pro",
                 # 資金計画の見本。会員でなくても開ける固定のページで、
                 # 外部APIを叩かないので、巡回されても負荷にならない。
                 # 諸費用の内訳を根拠つきで並べた実質的な内容ページでもある。
                 "/sample/finance",
                 "/terms", "/privacy"]
if not billing_on():
    # 課金中は会員しか開けない。開けないURLを検索エンジンに出すと、
    # 来た人が案内ページに突き当たるだけになる。/pro は案内なので残す。
    # 位置は「/terms の手前」。数字で書くと、上の一覧に1つ足しただけで
    # 意図しない場所に入る（実際にずれた）。
    _i = SITEMAP_PATHS.index("/terms")
    SITEMAP_PATHS[_i:_i] = ["/pro/diagnose", "/pro/mansion", "/pro/land",
                            "/pro/finance"]
if operator_named():
    # 誰が作ったかは検索エンジンにも見せる（YMYLではここが効く）
    SITEMAP_PATHS.insert(3, "/about")
if billing_on():
    # 料金表。課金しているときだけ意味を持つ（していなければ試験公開の
    # 案内が出るだけ）。値段を調べる人が検索から辿り着く先なので載せる。
    SITEMAP_PATHS.append("/plan")
SITEMAP_PATHS += guides.paths()


def _require_metrics_key() -> None:
    """合鍵を知らない人には、この画面があること自体を見せない。

    会員のログインとは別。運営者用の画面のために会員へ管理者フラグを
    持たせると、その列を守る責任が増える。

    比較は compare_digest で。== は先頭から順に見て違えば即座に返すため、
    応答時間から何文字目まで合っているかを絞り込めてしまう。bytes で
    比べるのは、str だと非ASCIIで例外になり、日本語の鍵を設定した瞬間に
    画面が壊れるため。
    """
    import secrets
    from flask import abort
    key = (os.environ.get("METRICS_KEY") or "").strip()
    if not key or not secrets.compare_digest(
            (request.args.get("key") or "").encode("utf-8"),
            key.encode("utf-8")):
        abort(404)


@app.route("/metrics/data.csv")
def metrics_csv():
    """診断された物件の記録を書き出す。手元に置いて分析するためのもの。

    中身は observations テーブルそのまま。**利用者を結びつける鍵は
    入っていない**ので、1行は物件の観測であって誰かの行動ではない。

    Excel で開く前提なので BOM を付ける。付けないと日本語が化ける。
    """
    _require_metrics_key()
    import csv
    import datetime as _dt
    import io as _io
    from flask import Response
    buf = _io.StringIO()
    wr = csv.writer(buf, lineterminator="\n")
    wr.writerow(observations.COLUMNS)
    for r in observations.rows():
        wr.writerow([r[c] for c in observations.COLUMNS])
    today = _dt.date.today().isoformat()
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="homeindex-{today}.csv"'})


# 数字の画面で、項目を並べる順と見出し。ここに無い項目は「その他」に入る
# （EVENTS に足したのにここを直し忘れても、画面から消えない）。
_METRIC_GROUPS = (
    ("画面を見た", ("view_lp", "browser", "view_buy", "view_mansion",
                    "view_land", "view_guide", "view_sample",
                    "view_sample_finance")),
    ("ブラウザで開いた（巡回を除く・2026-11-01から）", (
        "h_view_buy", "h_view_mansion", "h_view_land", "h_view_guide",
        "h_view_sample", "h_plan_view", "h_pro_cta", "h_login_view",
        "h_plan_confirm")),
    ("診断と保存", ("diag_kodate", "diag_mansion", "diag_land", "pro_diag",
                    "paste_used", "paste_none", "saved", "recent_shown")),
    ("会員とPRO", ("signup", "save_mail_sent", "save_mail_done",
                   "trial_start", "plan_view", "pro_cta",
                   "login_view",
                   "login_plan", "login_sent", "login_open",
                   "login_plan_open", "plan_confirm",
                   "checkout", "pro_start", "pro_again", "pro_cancel")),
    ("どこから来たか", ("ref_search", "ref_ai", "ref_pamphlet", "ref_x",
                        "ref_threads", "ref_instagram", "ref_tiktok",
                        "ref_other", "ref_none")),
    ("ハザード未確認の理由（2026-11-01から）", metrics.HAZARD_GAPS),
    ("不具合", ("mail_failed",)),
)


# 数字の画面で、日ごとの行を出し始める日。これより前は記録が無い
# （診断の累計は 2026-09-05 から）。期間の選び方に関わらず出さない。
import datetime as _datetime  # noqa: E402
METRICS_SHOW_FROM = _datetime.date(2026, 9, 5)


@app.route("/metrics")
def metrics_page():
    """数字を見る画面。合鍵を知っている人だけ。

    会員のログインとは別にしてある。運営者用の画面のために、会員に
    管理者フラグを持たせたくない（持たせると、その列を守る責任が増える）。
    METRICS_KEY が未設定なら、この画面自体を出さない。
    """
    _require_metrics_key()

    # days は手でURLに書き足す前提の値。打ち間違いで500にしない。
    try:
        days = max(1, min(180, int(request.args.get("days") or 30)))
    except ValueError:
        days = 30
    import datetime
    tot = metrics.totals(days)
    rows = dict(metrics.by_day(days))
    ever, first_day = metrics.all_time()
    key_q = html.escape(request.args.get("key") or "")

    def rate(a, b):
        """見たいのは率。母数が0のときに割らない。"""
        return f"{round(tot[a] / tot[b] * 100)}%" if tot[b] else "—"

    def diag_of(vals):
        return sum(vals.get(n, 0) for n in ("diag_kodate", "diag_mansion",
                                             "diag_land"))

    diag = diag_of(tot)
    diag_ever = diag_of(ever)
    today_ = metrics.today()
    diag_today = diag_of(rows.get(today_.isoformat(), {}))

    # ---- 上の大きな数字 -------------------------------------------------
    # 以前は日ごとの表のいちばん上に「合計」の行があるだけで、横に30列以上
    # 並ぶ表を右へ送らないと、診断が何件かすら読めなかった。
    def tile(label, value, sub=""):
        return (f'<div class="mx-tile"><div class="k">{label}</div>'
                f'<div class="v">{value}</div>'
                + (f'<div class="s">{sub}</div>' if sub else "") + '</div>')

    since_ = metrics.since(days)
    tiles = "".join([
        tile(f"診断（直近{days}日）", f"{diag:,}",
             f"戸建 {tot['diag_kodate']}・マンション {tot['diag_mansion']}"
             f"・土地 {tot['diag_land']}"),
        tile("診断の累計", f"{diag_ever:,}",
             f"{first_day} から" if first_day else "まだありません"),
        tile("今日の診断", f"{diag_today:,}", today_.isoformat()),
        tile(f"会員登録（直近{days}日）", f"{tot['signup']:,}",
             f"累計 {ever['signup']:,}"),
        tile("PRO", f"購入 {tot['pro_start']}",
             f"うち延長・買い直し {tot['pro_again']}（累計 購入 {ever['pro_start']}）"),
        tile("トップをブラウザで開いた", f"{tot['browser']:,}",
             f"HTMLの取得 {tot['view_lp']:,} のうち {rate('browser', 'view_lp')}"),
    ])

    periods = "".join(
        (f'<b>{d}日</b>' if d == days else
         f'<a href="/metrics?key={key_q}&amp;days={d}">{d}日</a>')
        for d in (7, 30, 90, 180))

    # ---- どこから来たか（棒） -------------------------------------------
    refs = sorted(((metrics.EVENTS[n].replace("から来た", "").split("（")[0], tot[n])
                   for n in metrics.EVENTS if n.startswith("ref_")),
                  key=lambda x: -x[1])
    ref_max = max([n for _l, n in refs] + [1])
    ref_rows = "".join(
        f'<div class="mx-bar"><span class="l">{label}</span>'
        f'<span class="b"><i style="width:{n / ref_max * 100:.0f}%"></i></span>'
        f'<span class="n">{n:,}</span></div>'
        for label, n in refs)

    # ---- AIの回答から着いたページ ---------------------------------------
    def _page_name(path):
        if path.startswith("/guide/"):
            g = guides.by_slug(path[len("/guide/"):])
            if g:
                return g.title
        return {"/": "トップ", "/buy": "戸建の入力画面",
                "/mansion": "マンションの入力画面", "/land": "土地の入力画面",
                "/guide": "記事の一覧", "/plan": "プラン"}.get(path, path)

    lands = metrics.landings(days)
    if lands:
        ai_land = ("<h3 style=\"font-size:15px;margin:18px 0 4px\">"
                   "AIの回答から着いたページ</h3><table class=\"mx-ev\"><tbody>"
                   + "".join(
                       f'<tr><th class="rowlbl">{html.escape(_page_name(p))}'
                       f'<br><span class="sub">{html.escape(p)}</span></th>'
                       f'<td data-name="件数">{n}</td></tr>'
                       for p, n in lands)
                   + "</tbody></table>"
                   + f'<p class="sub" style="margin:4px 0 0">数え始めたのは'
                     f'{metrics.AI_LANDING_SINCE}です。最初に開いたページだけを'
                     f'数え、誰が来たかは持っていません。</p>')
    else:
        ai_land = (f'<p class="sub" style="margin:10px 0 0">AIの回答から着いた'
                   f'ページは、{metrics.AI_LANDING_SINCE}から数えています。'
                   f'この期間はまだありません。</p>')

    # ---- 診断から決済まで -----------------------------------------------
    steps = [("診断が出た", diag), ("プランの画面を見た", tot["plan_view"]),
             ("PROの壁に当たった", tot["pro_cta"]),
             ("申込のためにログイン画面へ", tot["login_plan"]),
             ("申込のためのリンクを開いた", tot["login_plan_open"]),
             ("申込の最終確認へ", tot["plan_confirm"]),
             ("決済画面へ進んだ", tot["checkout"]),
             ("パスを買った", tot["pro_start"])]
    # 画面を返した数には巡回が混ざる（2026-10-29に最終確認が13件）。
    # ブラウザで開かれた数を横に並べる。診断・決済・契約はフォームか
    # Stripe を通るので、巡回では増えない。
    step_human = {"プランの画面を見た": tot["h_plan_view"],
                  "PROの壁に当たった": tot["h_pro_cta"],
                  "申込の最終確認へ": tot["h_plan_confirm"]}

    def step_rows():
        out = []
        for i, (label, n) in enumerate(steps):
            if i == 0:
                pct = "—"
            else:
                prev = steps[i - 1][1]
                pct = f"{round(n / prev * 100)}%" if prev else "—"
            hum = step_human.get(label)
            out.append(f'<tr><th class="rowlbl">{label}</th>'
                       f'<td data-name="件数"><b>{n}</b></td>'
                       f'<td data-name="ブラウザで">'
                       f'{"—" if hum is None else hum}</td>'
                       f'<td data-name="前の段から">{pct}</td></tr>')
        return "".join(out)

    # ---- 入力で止まった欄 -----------------------------------------------
    _kind_ja = {"kodate": "戸建", "mansion": "マンション", "land": "土地"}
    _field_ja = {"address": "所在地", "price": "価格", "area": "面積",
                 "email": "メールアドレス"}
    misses = metrics.form_misses(days)
    miss_rows = "".join(
        f'<tr><th class="rowlbl">{_kind_ja.get(k, html.escape(k))}・'
        f'{_field_ja.get(fld, html.escape(fld))}'
        f'<br><span class="sub">{html.escape(k)}:{html.escape(fld)}</span></th>'
        f'<td data-name="件数">{n}</td></tr>'
        for k, fld, n in misses)
    form_miss = (
        '<h2 style="margin:26px 0 0">入力で止まった欄</h2>'
        '<p class="sub" style="margin:0 0 4px">必須の欄が空のまま「診断する」を'
        '押した回数を、欄ごとに。入力された値は受け取っていません。'
        f'数え始めたのは{metrics.FORM_MISS_SINCE}です。</p>'
        + (f'<table class="mx-ev"><tbody>{miss_rows}</tbody></table>'
           if miss_rows else
           '<p class="sub" style="margin:6px 0 0">この期間はまだありません。</p>')
        + f'<p class="sub" style="margin:6px 0 0">貼り付け {tot["paste_used"]}回のうち、'
          f'何も読み取れなかった {tot["paste_none"]}回'
          '（読み取れなかった回を数え始めたのは2026-11-01）。</p>')

    def _n(v, unit="", nd=0):
        """集計の数字。Noneは「—」。平均は母数と一緒に出すこと。"""
        if v is None:
            return "—"
        return f"{float(v):,.{nd}f}{unit}"

    obs_total = observations.count()
    kinds = "".join(
        f'<tr><th class="rowlbl">{_OBS_KIND_JA.get(r["kind"], r["kind"])}</th>'
        f'<td data-name="件数">{r["n"]}</td>'
        f'<td data-name="平均点">{_n(r["avg_score"], "点", 1)}</td>'
        f'<td data-name="平均の情報充足度">{_n(r["avg_suff"], "%", 0)}</td></tr>'
        for r in observations.by_kind(days))
    cities = "".join(
        f'<tr><th class="rowlbl">{r["pref"] or ""}{r["city"]}</th>'
        f'<td data-name="件数">{r["n"]}</td>'
        f'<td data-name="平均点">{_n(r["avg_score"], "点", 1)}</td>'
        f'<td data-name="平均価格">{_n((r["avg_price"] or 0) / 10000, "万円")}'
        f'</td></tr>'
        for r in observations.by_city(days))
    risks = "・".join(f"{name} {n}件"
                      for name, n in observations.common_risks(days)) or "—"

    # ---- 項目ごと：期間と累計を縦に ----------------------------------------
    # 横に30列並べると、スマートフォンでは右へ送り続けないと読めない。
    # 項目を行にして、数字は「期間」と「累計」の2列だけにする。
    placed = {n for _g, names in _METRIC_GROUPS for n in names}
    groups = list(_METRIC_GROUPS) + [
        ("その他", tuple(n for n in metrics.EVENTS if n not in placed))]
    event_rows = ""
    for gname, names in groups:
        names = [n for n in names if n in metrics.EVENTS]
        if not names:
            continue
        event_rows += f'<tr class="grp"><th colspan="3">{gname}</th></tr>'
        event_rows += "".join(
            f'<tr><th class="rowlbl">{metrics.EVENTS[n]}</th>'
            f'<td>{tot[n]:,}</td><td class="ever">{ever[n]:,}</td></tr>'
            for n in names)

    # ---- 日ごと：1日1行。押すとその日の内訳 ------------------------------
    # 記録の無い日も行として出す。抜けている日が見えないと、休んだ日と
    # 数えられなかった日の区別がつかない。
    day_list = [since_ + datetime.timedelta(days=i) for i in range(days)]
    # 記録を始める前の日は出さない（2026-10-23）。90日・180日を選ぶと、
    # 何も無い日が0件の行として並び、本当に0件だった日と見分けがつかない。
    day_list = [d for d in day_list
                if METRICS_SHOW_FROM <= d <= today_][::-1]
    diag_max = max([diag_of(rows.get(d.isoformat(), {})) for d in day_list] + [1])
    wd = "月火水木金土日"
    day_rows = []
    for d in day_list:
        vals = rows.get(d.isoformat(), {})
        dn = diag_of(vals)
        items = "".join(
            f'<li>{metrics.EVENTS[n]}<b>{vals[n]:,}</b></li>'
            for n in metrics.EVENTS if vals.get(n))
        day_rows.append(
            f'<details class="mx-day"><summary>'
            f'<span class="d">{d.month}/{d.day}<small>（{wd[d.weekday()]}）</small></span>'
            f'<span class="b"><i style="width:{dn / diag_max * 100:.0f}%"></i></span>'
            f'<span class="n">{dn}</span>'
            # 記事はブラウザで開かれた数（h_view_guide）。view_guide は名乗らない
            # 巡回が混ざり、検索からの流入と桁が合わない（2026-12-03）。
            f'<span class="o">開いた {vals.get("browser", 0)}・記事 {vals.get("h_view_guide", 0)}</span>'
            f'</summary>'
            + (f'<ul>{items}</ul>' if items else
               '<p class="sub" style="margin:6px 0 0">記録はありません</p>')
            + '</details>')

    mail_warn = (
        f'<div class="note" style="margin:14px 0;border-color:#fecaca;background:#fef2f2">'
        f'<b style="color:#b91c1c">ログインのメールを送れなかった {tot["mail_failed"]}回</b>。'
        'この数が0でないあいだ、誰もログインできず、会員登録もできません。'
        'Renderのログで差出人ドメインの認証を確かめてください。</div>'
        if tot["mail_failed"] else "")

    body_html = f'''
<style>
.card .sub{{font-size:12.5px;color:#64748b;line-height:1.7}}
.mx-period{{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0 0;font-size:14px}}
.mx-period a,.mx-period b{{padding:6px 12px;border-radius:999px;border:1px solid #e2e8f0;
  text-decoration:none;color:inherit}}
.mx-period b{{background:#0f172a;color:#fff;border-color:#0f172a}}
.mx-tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));
  gap:10px;margin:16px 0 4px}}
.mx-tile{{border:1px solid #e2e8f0;border-radius:12px;padding:12px 14px;background:#fff}}
.mx-tile .k{{font-size:12.5px;color:#64748b}}
.mx-tile .v{{font-size:26px;font-weight:800;line-height:1.25;margin-top:2px}}
.mx-tile .s{{font-size:12px;color:#94a3b8;margin-top:2px;line-height:1.5}}
.mx-bar{{display:grid;grid-template-columns:7.5em 1fr 3.5em;gap:8px;align-items:center;
  font-size:13.5px;padding:3px 0}}
.mx-bar .b,.mx-day .b{{height:10px;background:#f1f5f9;border-radius:5px;overflow:hidden}}
.mx-bar .b i,.mx-day .b i{{display:block;height:100%;background:#0f766e;border-radius:5px}}
.mx-bar .n,.mx-day .n{{text-align:right;font-variant-numeric:tabular-nums}}
table.mx-ev{{width:100%;border-collapse:collapse;font-size:13.5px}}
table.mx-ev th,table.mx-ev td{{padding:6px 4px;border-bottom:1px solid #f1f5f9;text-align:right;
  font-variant-numeric:tabular-nums}}
table.mx-ev th.rowlbl{{text-align:left;font-weight:400}}
table.mx-ev td.ever{{color:#64748b}}
table.mx-ev tr.grp th{{text-align:left;padding-top:14px;font-size:12.5px;color:#64748b;
  border-bottom:1px solid #e2e8f0}}
table.mx-ev thead th{{font-size:12px;color:#64748b;font-weight:600}}
.mx-day{{border-bottom:1px solid #f1f5f9}}
.mx-day summary{{display:grid;grid-template-columns:5.2em 1fr 2.4em;gap:8px;align-items:center;
  list-style:none;cursor:pointer;padding:8px 0;font-size:14px}}
.mx-day summary::-webkit-details-marker{{display:none}}
.mx-day summary .d small{{color:#94a3b8;font-size:11px}}
.mx-day summary .o{{grid-column:1 / -1;font-size:12px;color:#94a3b8;margin-top:-4px}}
.mx-day[open] summary{{font-weight:700}}
.mx-day ul{{list-style:none;margin:0 0 10px;padding:0;display:grid;
  grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:2px 16px;font-size:13px}}
.mx-day li{{display:flex;justify-content:space-between;gap:8px;border-bottom:1px dotted #e2e8f0;
  padding:3px 0}}
</style>
<div class="card">
 <h1>数字</h1>
 <p class="lead">日付は日本時間。個人も物件も記録していません。件数だけです。</p>
 <div class="mx-period">{periods}</div>
 <p class="sub" style="margin:6px 0 0">直近{days}日＝{since_.isoformat()}〜{today_.isoformat()}（今日を含む）。
  日付が進むと古い日が外れるので、期間の数字は減ることがあります。累計は減りません。</p>
 <div class="mx-tiles">{tiles}</div>
 {mail_warn}

 <h2 style="margin:26px 0 6px">どこから来たか</h2>
 {ref_rows}
 <p class="sub" style="margin:6px 0 0">Instagram を Threads と分けて数え始めたのは
  2026-09-18 です。それより前の Threads には Instagram が混ざっています。
  AIの回答から来た人を分けて数え始めたのは 2026-10-19 です。それより前は、
  Gemini は「検索」に、ChatGPT などは「他のサイト」に混ざっています。</p>

 {ai_land}

 <div class="note" style="margin:18px 0">
  <b>入力画面 → 診断</b>　{rate("diag_kodate", "view_buy")}（戸建）／
  {rate("diag_mansion", "view_mansion")}（マンション）／
  {rate("diag_land", "view_land")}（土地）<br>
  <b>ブラウザで開いた入力画面 → 診断</b>　{rate("diag_kodate", "h_view_buy")}（戸建）／
  {rate("diag_mansion", "h_view_mansion")}（マンション）／
  {rate("diag_land", "h_view_land")}（土地）<br>
  <b>診断 → 会員登録</b>　{tot["signup"]}人／診断{diag}件
 </div>

 <h2 style="margin:26px 0 0">診断から決済まで</h2>
 <p class="sub" style="margin:0 0 4px">どこで切れているかを見る。
  率は「ひとつ前の段から」です。ログイン済みの人は、ログインの2段を
  通らずに最終確認へ進みます。ログインの段を数え始めたのは2026-10-21です。</p>
 <table class="mx-ev">
  <thead><tr><th class="rowlbl">段</th><th>件数</th><th>ブラウザで</th><th>前の段から</th></tr></thead>
  <tbody>{step_rows()}</tbody>
 </table>
 <p class="sub" style="margin:4px 0 0">「ブラウザで」は、画面の中の画像が読み込まれた数です。
  HTMLを取るだけの巡回は入りません。{metrics.HUMAN_SINCE}から数えています。</p>

 {form_miss}

 <h2 style="margin:26px 0 0">日ごと</h2>
 <p class="sub" style="margin:0 0 4px">棒は診断の件数。押すと、その日の内訳が開きます。
  右の「開いた」はトップ、「記事」は解説記事が、ブラウザで開かれた回数です（巡回を除く。記事は2026-11-01から）。</p>
 {"".join(day_rows)}

 <h2 style="margin:26px 0 0">項目ごと</h2>
 <table class="mx-ev">
  <thead><tr><th class="rowlbl"></th><th>直近{days}日</th><th>累計</th></tr></thead>
  <tbody>{event_rows}</tbody>
 </table>

 <h2 style="margin:26px 0 0">診断された物件（{obs_total}件）</h2>
 <p class="sub" style="margin:0 0 4px">町名まで記録しています。
  利用者を結びつける情報は持っていません。
  <a href="/metrics/data.csv?key={key_q}">CSVで書き出す</a></p>
 <div class="tablewrap"><table class="cmp">
  <thead><tr><th class="rowlbl">種別</th><th>件数</th><th>平均点</th>
   <th>平均の情報充足度</th></tr></thead>
  <tbody>{kinds or '<tr><td colspan="4">まだありません</td></tr>'}</tbody>
 </table></div>
 <div class="tablewrap" style="margin-top:10px"><table class="cmp">
  <thead><tr><th class="rowlbl">市区町村</th><th>件数</th><th>平均点</th>
   <th>平均価格</th></tr></thead>
  <tbody>{cities or '<tr><td colspan="4">まだありません</td></tr>'}</tbody>
 </table></div>
 <p class="sub" style="margin:8px 0 0"><b>件数の少ない行の平均は、平均では
  ありません。</b>必ず件数と一緒に読んでください。</p>
 <p class="sub" style="margin:8px 0 0"><b>よく出た注意項目</b>　{risks}</p>
</div>'''
    return _account_page("数字", body_html, chip="運営")


@app.route("/robots.txt")
def robots():
    from flask import Response
    base = request.url_root.rstrip("/")
    # /go/ は広告のリンクへ送るだけの中継。巡回させない（2026-11-23）。
    body = (f"User-agent: *\nAllow: /\nDisallow: /go/\n\n"
            f"Sitemap: {base}/sitemap.xml\n")
    return Response(body, mimetype="text/plain")


def _group_paths():
    """住まいのサービスのページ。広告が設定されている分野だけ載せる。"""
    if not group_mod.enabled():
        return []
    return ["/services"] + [f"/services/{c}" for c in group_mod.categories()]


@app.route("/sitemap.xml")
def sitemap():
    """lastmod は、本物の更新日があるURLにだけ書く。

    毎回今日の日付を出すと軽視され、固定値を書くと嘘になる。だから長く
    書いていなかった。記事は `updated` という本物の日付を持っているので、
    そこだけ出す。**固定ページには付けない。**最終デプロイ日は、その
    ページが変わった日ではない。

    記事が37URL中24を占めるので、これで「どれが新しいか」は伝わる。
    """
    from flask import Response
    base = request.url_root.rstrip("/")
    mod = guides.lastmod()
    urls = "".join(
        f"<url><loc>{base}{p}</loc>"
        + (f"<lastmod>{mod[p]}</lastmod>" if p in mod else "")
        + "</url>"
        for p in SITEMAP_PATHS + _group_paths())
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           f"{urls}</urlset>")
    return Response(xml, mimetype="application/xml")


@app.route("/resolve_city", methods=["POST"])
def resolve_city():
    """住所から市区町村コード・町名を返す（手入力時の自動補完用）。"""
    from flask import jsonify
    addr = (request.form.get("address") or "").strip()
    if not addr:
        return jsonify({})
    try:
        code, name, dist = _resolve_city(addr)
        return jsonify({"city": code or "", "cityname": name or "",
                        "district": dist or ""})
    except Exception:
        return jsonify({})


@app.route("/parse", methods=["POST"])
def parse():
    text = request.form.get("listing", "")
    if text.strip():
        _bump("paste_used")
    if not text.strip():
        return render_template_string(FORM, v=_example_v(), listing="",
                                      banner="貼り付け欄が空です。物件説明を貼り付けてください。")
    p = parse_listing_text(text)
    # 築年は数えない。築年の書かれていない戸建は「新築・今年」と補うので、
    # 何も読めなかった貼り付けでも埋まってしまう（src/extract.py）。
    if not any(p.get(k) is not None for k in (
            "price_man", "address", "land", "building", "station")):
        _bump("paste_none")
    # 全国：住所から市区町村コード・町名を解決（神奈川以外も対応）
    if p.get("address"):
        try:
            code, cityname, dist = _resolve_city(p["address"])
            if code:
                p["city"] = code
            if dist and not p.get("district"):
                p["district"] = dist
        except Exception:
            pass
    return render_template_string(FORM, v=_v_from_parsed(p), listing=text,
                                  banner=_parse_banner(p))


@app.route("/fetch", methods=["POST"])
def fetch():
    url = request.form.get("url", "").strip()
    try:
        p = extract_from_url(url)
        return render_template_string(FORM, v=_v_from_parsed(p), listing="",
                                      banner="（実験的）URLから取得しました。" + _parse_banner(p))
    except Exception as e:
        return render_template_string(FORM, v=_example_v(), listing="",
                                      banner=f"URL取得に失敗しました：{e}")

def _form_values(f):
    """送られてきた値を戸建フォームの初期値に載せ替える。"""
    v = _example_v()
    for k in v:
        if k == "reno":
            v[k] = (f.get("reno") == "1")
        elif f.get(k) is not None:
            v[k] = f.get(k)
    return v


_EDIT_BANNER = ("<b>入力した内容を残してあります。</b>"
                "直したいところを書き換えて、もう一度診断してください。")


@app.route("/buy/edit", methods=["POST"])
def buy_edit():
    """結果から入力へ戻る（戸建）。

    住所や年収を含むので、クエリ文字列ではなくPOSTで受ける。
    """
    return render_template_string(FORM, v=_form_values(request.form),
                                  listing="", banner=_EDIT_BANNER)


@app.route("/mansion/edit", methods=["POST"])
def mansion_edit():
    """結果から入力へ戻る（マンション）。"""
    return render_template_string(
        MANSION_FORM, v=_mansion_form_values(request.form),
        directions=DIRECTIONS, listing="", banner=_EDIT_BANNER)


# 見本の結果は毎回同じなので、作ったものを持っておく。外部APIを叩き直す
# 意味がないうえ、SNSから来た人が最初に開く画面をいちばん速くしたい。
_SAMPLE_CACHE = {"html": None, "at": 0.0}
_SAMPLE_TTL = 6 * 60 * 60
# 外部APIが一時的に落ちているときの結果を、6時間固定してしまわないための印。
# SNSから来た人が最初に開く画面なので、痩せた結果を焼き付けると影響が長い。
#
# 以前は画面の文言そのものを印にしていた。**理由の文章は状況で変わる**
# （市区町村コードが取れない／政令市で区が分からない／本当に事例が無い）
# ので、文言に印を兼ねさせると書き直すたびに判定が壊れる。属性を印にする。
_PRICE_FAILED = 'data-price="none"'


@app.route("/sample")
def sample():
    """見本の物件を1件、そのまま採点して見せる。

    物件を持っていない人が、採点の中身と出典の見え方を確かめるための入口。
    URLで開けるようにしてあるのは、SNSに貼れるようにするため。
    """
    _seen("view_sample")
    now = time.time()
    if _SAMPLE_CACHE["html"] and now - _SAMPLE_CACHE["at"] < _SAMPLE_TTL:
        return _SAMPLE_CACHE["html"]
    from werkzeug.datastructures import ImmutableMultiDict
    import datetime
    if not _SEM.acquire(timeout=25):
        return redirect("/buy")
    try:
        html_ = _run_diagnose(ImmutableMultiDict(SAMPLE_HOUSE), datetime)
    finally:
        _SEM.release()
    # 価格が出ていない結果は残さない。次に開かれたときに採り直す。
    if isinstance(html_, str) and _PRICE_FAILED not in html_:
        _SAMPLE_CACHE.update(html=html_, at=now)
    return html_


@app.route("/diagnose", methods=["POST"])
def diagnose():
    f = request.form
    import datetime

    # 負荷・不正対策：1日あたりの回数制限（IP単位）
    if not _rate_ok(_client_ip()):
        return render_template_string(
            FORM, v=_example_v(), listing="",
            banner=(f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"
                    "時間をおいて再度お試しください。")), 429

    # 同時実行数を制限（無料枠のAPIレート・サーバー負荷を保護）
    if not _SEM.acquire(timeout=25):
        return render_template_string(
            FORM, v=_example_v(), listing="",
            banner="ただいまアクセスが集中しています。少し時間をおいて再度お試しください。"), 503
    try:
        return _run_diagnose(f, datetime)
    finally:
        _SEM.release()


def _finance_carry(subject, down_yen, loan_years, income_yen=None,
                   hh_form=None):
    """診断の入力から、資金計画のフォームを埋める値を作る。

    資金計画の金額欄はすべて万円。面積は㎡。単位を間違えると桁が
    変わるので、ここで一度だけ変換する。
    """
    def man_(yen):
        return str(int(round((yen or 0) / 10000))) if yen else ""

    import datetime
    byear = getattr(subject, "build_year", None)
    newbuild = "1" if getattr(subject, "property_type", "") == "shinchiku_kodate" \
        else "0"
    v = {"price": man_(getattr(subject, "price", None)),
         "newbuild": newbuild,
         "byear": str(byear) if byear else "",
         "down": man_(down_yen),
         "income": man_(income_yen),
         "loan_years": str(loan_years or ""),
         # 1982年以降の新築なら耐震基準に適合しているものとして扱う。
         # 記事（/guide/shin-taishin-kenchiku-kakunin）に書いたとおり、
         # 本当の境目は建築確認の日なので、境界の年は「不明」に倒す。
         "quake": ("yes" if byear and byear >= 1983 else
                   ("unknown" if byear else "unknown"))}
    # マンションの毎月の固定費。無料診断は返済負担率に含めているので、
    # 資金計画にも同じものを渡す（片方だけ甘い数字が出るのを防ぐ）。
    for key, attr in (("mfee", "management_fee"), ("rfund", "repair_fund")):
        val = getattr(subject, attr, None)
        if val:
            v[key] = str(int(val))
    land = getattr(subject, "land_area_m2", None)
    floor = getattr(subject, "building_area_m2", None) \
        or getattr(subject, "exclusive_area_m2", None)
    if land:
        v["land_area"] = str(land)
    if floor:
        v["floor_area"] = str(floor)
    # PROの診断で分けて入れてもらった年収・子どもの年齢も持っていく
    for k in HH_DEFAULTS:
        if hh_form is not None and hh_form.get(k):
            v[k] = hh_form.get(k)
    return v


def _edit_carry(action: str, f, keys) -> dict:
    """結果画面から入力画面へ戻すための持ち物。

    送られてきた値をそのまま返すだけ。診断し直すのではなく、入力欄を
    埋め直して見せるためのもの。年収や頭金も含むが、もともと同じ画面から
    送られてきた値なので、新しく外へ出すものは無い。
    """
    fields = {k: (f.get(k) or "") for k in keys if f.get(k)}
    # 引き継ぎと戻りで同じ入口を使うので、どちらから来たかを渡す。
    # 画面に出す案内が変わる。
    fields["edit"] = "1"
    return {"action": action, "fields": fields}


def _hazard_items(hz):
    """防災カードに並べる項目。(見出し, 中身, 種別) の並び。

    **見ていない層を「該当なし」に含めない。**

    この判定は _render_result の中に埋まっていて、単体で試せなかった。
    そのため score_risk 側だけを直したときに、ここが取り残された。
    津波を取りに行かない地域で、このカードは緑で「指定区域に該当なし」と
    出しながら、下の採点では「津波浸水想定を確認していません」と書く、
    という食い違いが起きた。外に出して、テストで押さえられる形にする。
    """
    if not getattr(hz, "checked", False):
        return [("防災", "未取得（要確認）", "muted")]
    items = []
    if hz.flood_rank:
        lbl = hz.flood_label + (f"（{hz.flood_river}）" if hz.flood_river else "")
        items.append(("洪水浸水", lbl, "warn"))
    if hz.sediment:
        items.append(("土砂災害", hz.sediment, "warn"))
    if hz.tsunami:
        items.append(("津波", "浸水想定域", "warn"))
    if hz.storm_surge:
        items.append(("高潮", "浸水想定域", "warn"))
    if getattr(hz, "danger_zone", None):
        items.append(("災害危険区域", hz.danger_zone, "warn"))
    if getattr(hz, "steep_slope", False):
        items.append(("急傾斜地", "崩壊危険区域", "warn"))
    if getattr(hz, "landslide_zone", False):
        items.append(("地すべり", "防止地区", "warn"))
    if getattr(hz, "embankment", None):
        items.append(("大規模盛土", hz.embankment, "warn"))
    liq = getattr(hz, "liquefaction", None)
    if liq:
        items.append(("液状化", liq,
                      "warn" if "しやすい" in liq else "ok"))
    # 提供元の利用条件で取りに行かなかった層。**見ていないものを
    # 「該当なし」に含めない。**score_risk 側は直してあったのに、
    # この表示カードだけ直っていなかった。津波を見ていない地域で
    # 「防災: 指定区域に該当なし」と緑で出しながら、下の採点では
    # 「津波浸水想定を確認していません」と書く、という食い違いが
    # 起きていた。
    blocked = list(getattr(hz, "restricted", None) or [])
    for name in blocked:
        items.append((name, "未取得（提供元の利用条件）", "muted"))
    if not items:
        items.append(("防災", "指定区域に該当なし", "ok"))
    elif blocked and len(items) == len(blocked):
        # 見た層はすべて該当なしだが、見ていない層がある。
        items.insert(0, ("防災", "見た範囲では該当なし", "ok"))

    # 提供元の利用条件で取りに行かなかった層。見ていないものを
    # 「該当なし」に含めない。
    blocked = list(getattr(hz, "restricted", None) or [])
    for name in blocked:
        items.append((name, "未取得（提供元の利用条件）", "muted"))
    if not items:
        items.append(("防災", "指定区域に該当なし", "ok"))
    elif blocked and len(items) == len(blocked):
        # 見た層はすべて該当なしだが、見ていない層がある。
        items.insert(0, ("防災", "見た範囲では該当なし", "ok"))
    return items


def _mark_foldable(cats, foldable):
    """行の中に畳めるものがあるかを入れる。cats をそのまま返す。"""
    for c in cats:
        c["fold"] = bool(foldable.get(c["name"]))
    return cats


def _price_why(subject) -> str:
    """価格を出せなかった理由。**「不足」で片づけない。**

    取りに行っていないのに「類似成約が不足」と書くのは嘘になる。実際に
    多いのは、住所から市区町村コードが決まらず成約データを1件も取得して
    いない場合と、政令指定都市で区が分からない場合の2つ。
    """
    from src.citycode import is_designated_city
    code = getattr(subject, "municipality_code", None)
    if not code:
        return ("住所から市区町村を特定できなかったため、成約データを"
                "取得していません。<b>都道府県から入力</b>すると改善します。")
    if is_designated_city(code):
        return ("政令指定都市は<b>区まで入力</b>が必要です"
                "（例：札幌市中央区）。成約データが市の単位では公開されて"
                "いないため、区が分からないと1件も取得できません。")
    return "近隣に、条件の近い成約が見つかりませんでした。"


def _saying(d):
    """結果の一行目。**新しい判断を足さない。**

    強み・弱み・要確認は、すでに画面に並んでいるものをそのまま使う。
    ここで文章を組み立てると、どこにも根拠の無い言い切りが増える。だから
    出すのは**カテゴリの名前と件数だけ**にする。中身は下の欄で読める。
    """
    def names(items):
        out = []
        for t in items or []:
            n = _CATEGORY_JA.get(t.split(": ", 1)[0], t.split(": ", 1)[0])
            if n not in out:
                out.append(n)
        return out

    good, bad = names(getattr(d, "strengths", None)),         names(getattr(d, "weaknesses", None))
    # 同じカテゴリが両方に出ることがある（「建てられる家」は延床が足りて
    # いても接道で引っかかる、など）。事実としては正しいが、1行目と2行目に
    # 同じ名前が並ぶと、読んだ人は画面の不具合だと思う。**気をつける側に
    # だけ残す。**良かった事実のほうは、下の強みの欄にそのまま出ている。
    good = [n for n in good if n not in bad]
    return dict(good=good, bad=bad,
                todo=len(getattr(d, "to_confirm", None) or []))


def _dock(sample_href=None, pro=False, handover=None, finance_carry=None):
    """下の固定バー。**画面ごとに中身が違う。**

    見本に「保存」「共有」を出しても使い道がない。PRO会員に「PROで詳しく」
    を出すのは失礼にあたる。出せるものだけ出す。
    """
    if sample_href:
        return dict(share=False, cta=sample_href, cta_text="自分の物件で診断する")
    cta, text = None, None
    if pro and finance_carry:
        cta, text = "#finance", "資金計画に進む"
    elif not pro and handover:
        cta, text = "#pro", "契約前チェック"
    return dict(share=True, cta=cta, cta_text=text)


def _pro_preview(res, subject, land=False):
    """無料の結果で、PROがこの物件で出すものを、件数と1件目だけ見せる。

    比較表は機能名の一覧で、払うと自分の物件で何が分かるのかが見えなかった
    （2026-10-18。プランの画面は67回開かれ、PROを開こうとしたのは3回）。
    計算は無料の時点で済ませられるので、中身の入口だけを先に見せる。
    落ちても結果画面は出す（見せられないだけで、診断は正しい）。
    """
    from src import pro_scoring, mansion_pro_scoring
    from src.models import ProDetail, MansionProDetail
    e = getattr(res, "enrichment", None)
    urb = getattr(e, "urbanization", None) if e else None
    out = {}
    try:
        if land:
            pts = disclosure.sheet(subject, e, "", urbanization=urb, land=True)
        else:
            is_m = isinstance(subject, MansionSubject)
            kind = "mansion" if is_m else (subject.property_type or "")
            if is_m:
                qs = mansion_pro_scoring.agent_questions(MansionProDetail(),
                                                         subject)
            else:
                qs = pro_scoring.agent_questions(
                    ProDetail(), subject, newbuild=(kind == "shinchiku_kodate"))
            if qs:
                out["q_count"] = len(qs)
                # 引用の中は句点で終えない（「…ますか」。の形にする）
                out["q_first"] = qs[0].split("。")[0]
            pts = disclosure.sheet(subject, e, kind, urbanization=urb)
        if pts:
            # どの物件でも見る欄より、この物件だから足した欄を先に見せる
            always = set(disclosure.catalogue()[0][1])
            first = next((x for x in pts if x.where not in always), pts[0])
            out.update(d_count=len(pts), d_where=first.where,
                       d_why=first.why, d_law=first.law)
    except Exception as ex:
        print(f"[pro-preview] 作れませんでした: {ex}")
        return None
    return out or None


def _render_result(res, subject, sctx, down_yen, loan_years,
                   free_diagnosis=None, carry=None, questions=None,
                   questions_note=None, redo=None, finance_carry=None,
                   disclosure_points=None, sample=False,
                   edit=None, household=None):
    """診断結果ページを描画する。戸建とマンションで共通。

    res は run_pipeline / run_mansion_pipeline のどちらの戻り値でもよい。
    sctx は物件の見出しに出す表示用の辞書（呼び出し側で組み立てる）。
    """
    import datetime
    p = res.price
    comps = []
    if p and p.comparables:
        for c in p.comparables[:8]:
            t = c.txn
            dlabel = t.district_name or "—"
            if t.distance_m is not None:
                dlabel += f"({int(t.distance_m)}m)"
            comps.append(dict(d=dlabel, y=t.build_year,
                              l=t.land_area_m2, b=t.building_area_m2,
                              price=man(t.trade_price), sim=c.similarity_score,
                              est=man(c.subject_price_estimate)))
    # 同じ建物の可能性がある成約（マンションのみ。断定はできないと明記する）
    same = []
    for c in getattr(res, "same_building", [])[:6]:
        t = c.txn
        area = t.land_area_m2 or t.building_area_m2
        unit = int(t.trade_price / area) if (area and t.trade_price) else None
        same.append(dict(period=(f"{t.period_year}年" if t.period_year else "—"),
                         area=(f"{area:.0f}" if area else "—"),
                         price=man(t.trade_price),
                         unit=(f"{unit:,}円/㎡" if unit else "—")))
    price_ctx = dict(has=bool(p and p.verdict != "判定不可"), same=same,
                     why=_price_why(subject),
                     same_label=(f"{subject.district_name}・{subject.build_year}年築"
                                 if same else ""))
    if price_ctx["has"]:
        price_ctx.update(verdict=p.verdict, vclass=_vclass(p.verdict),
                         dev=p.deviation_pct, low=man(p.estimate_low),
                         mid=man(p.estimate_mid), high=man(p.estimate_high),
                         conf=_CONFIDENCE_JA.get(p.confidence, p.confidence),
                         count=p.comparable_count,
                         disp=p.dispersion_pct,
                         ub=(f"{p.unit_building_median:,}円/㎡" if p.unit_building_median else "—"),
                         ul=(f"{p.unit_land_median:,}円/㎡" if p.unit_land_median else "—"),
                         comps=comps)

    d = res.diagnosis
    # 無料診断の結果から、入力をそのままPROへ持っていくための値。
    # 年収などを含むのでURLには載せず、hiddenでPOSTする。
    handover = None
    handover_action = handover_label = handover_unknowns = None
    if carry:
        handover = {k: v for k, v in carry["_fields"].items()
                    if v not in (None, "")}
        handover_action = carry["action"]
        handover_label = carry["label"]
        handover_unknowns = carry["unknowns"]
    # PROのときだけ、無料診断からどれだけ情報が埋まったかを見せる
    pro_delta = None
    if free_diagnosis is not None:
        pro_delta = dict(free_total=free_diagnosis.total_score,
                         free_suff=free_diagnosis.data_sufficiency,
                         total=d.total_score, suff=d.data_sufficiency,
                         diff=d.total_score - free_diagnosis.total_score)
    cats = [dict(name=_CATEGORY_JA.get(c.name, c.name),
                 points=c.points, weight=c.weight,
                 pct=int(round(c.raw * 100)), color=_catcolor(c.raw),
                 fold=False, reason=c.reason) for c in d.categories]
    dctx = dict(total=d.total_score, grade=d.grade, suff=d.data_sufficiency,
                comment=d.comment,
                risks=[dict(sev=_sevja(r.severity), type=r.type,
                            ev=r.evidence, status=_riskstatusja(r.status))
                       for r in d.critical_risks],
                strengths=d.strengths, weaknesses=d.weaknesses, confirm=d.to_confirm)
    L = res.loan
    extra = getattr(L, "monthly_extra", 0) or 0
    loan = dict(principal=man(L.principal), down=man(down_yen),
                rate="1.25", years=str(loan_years), monthly=f"{L.monthly_payment:,}円",
                burden=L.burden_ratio,
                extra=(f"{extra:,}円" if extra else None),
                total_monthly=f"{L.monthly_payment + extra:,}円")
    age = (datetime.date.today().year - subject.build_year) if subject.build_year else "—"

    # 見出しに出す物件情報（sctx）は呼び出し側が組み立てて渡す。
    # 戸建は「土地/建物」、マンションは「専有/階数/向き」と中身が違うため。

    # 立地・防災・人口カード
    en = res.enrichment
    enr = None
    if en:
        items = _hazard_items(en.hazard)
        fa = en.facility
        fac_bits = []
        if fa and fa.checked:
            if fa.nearest_station_m is not None:
                nm = f"（{fa.nearest_station_name}）" if fa.nearest_station_name else ""
                fac_bits.append(f"最寄駅 {fa.nearest_station_m}m{nm}")
            if fa.nearest_hospital_m is not None:
                fac_bits.append(f"病院 {fa.nearest_hospital_m}m")
            if fa.nearest_school_m is not None:
                fac_bits.append(f"学校 {fa.nearest_school_m}m")
            if fa.hospital_count_1km:
                fac_bits.append(f"1km内の医療 {fa.hospital_count_1km}件")
            if fa.nearest_preschool_m is not None:
                fac_bits.append(f"保育園・幼稚園 {fa.nearest_preschool_m}m")
            if fa.nearest_library_m is not None:
                fac_bits.append(f"図書館 {fa.nearest_library_m}m")
        shops = getattr(en, "shops", None)
        if shops is not None and getattr(shops, "checked", False):
            big = shops.nearest_big
            daily = shops.nearest_daily
            if big:
                fac_bits.append(
                    f"大型商業施設 {big.distance_m}m"
                    + (f"（{big.name}）" if big.name else ""))
            if daily:
                fac_bits.append(f"スーパー {daily.distance_m}m"
                                + (f"（{daily.name}）" if daily.name else ""))
            if not big and not daily:
                # 「無い」と断定しない。OpenStreetMap は有志が作る地図で、
                # 地域によって載っている店の数が違う。載っていないことは、
                # 存在しないことではない。
                fac_bits.append(
                    "商業施設は OpenStreetMap の範囲では見つかりませんでした")

        # 学区と将来推計人口。人口はメッシュの推計があればそちらを優先する。
        districts = []
        if getattr(en, "elementary_district", None):
            districts.append(f"小学校区 {en.elementary_district}")
        if getattr(en, "junior_district", None):
            districts.append(f"中学校区 {en.junior_district}")
        # e-Stat（市区町村の総人口）は使っていないので en.population は空。
        # 代わりに国交省の250mメッシュ将来推計を出す。市全体の人口より、
        # その地点に何人住んでいるかのほうが立地の判断に効く。
        pop_label = f"{en.population:,}人" if en.population else "—"
        if not en.population and getattr(en, "mesh_pop_now", None):
            pop_label = f"この地点周辺 約{round(en.mesh_pop_now):,}人（250mメッシュ）"
        trend = en.population_trend or "—"
        if getattr(en, "mesh_pop_change_pct", None) is not None:
            trend = f"この地点の推計 2050年に{en.mesh_pop_change_pct:+}%"

        enr = dict(use_district=en.use_district or "—",
                   population=pop_label,
                   trend=trend, hazard_items=items,
                   districts=("　/　".join(districts) if districts else None),
                   facilities=("　/　".join(fac_bits) if fac_bits else None))

    # スコアリング（円形ゲージ）
    import math
    circ = 2 * math.pi * 58
    ring_off = round(circ * (1 - d.total_score / 100.0), 1)
    grade_color = GRADE_COLOR.get(d.grade, "#0d9488")
    grade_comment = GRADE_COMMENT.get(d.grade, "")

    # 保存バー。DATABASE_URL が無ければ save は None のままで、
    # テンプレート側ごと出ない。改ざん防止のため、保存する中身は
    # ここで署名して hidden に載せる（受け取り側で署名を検証する）。
    save = None
    if accounts_on():
        kind = getattr(subject, "property_type", "") or ""
        title = f"{sctx.get('ptype', '物件')}　{sctx.get('address', '')}".strip()
        # ログインしていない人もメールで保存できる（2026-11-01）ので、
        # 署名した中身はいつでも載せる。
        save = {"logged_in": bool(current_user())}
        save["token"] = sign_snapshot(dict(
            kind=kind, title=title, address=sctx.get("address"),
            price=getattr(subject, "price", None),
            total=d.total_score, grade=d.grade,
            payload=saved.snapshot(
                res, subject, sctx, kind, enr, redo,
                # 頭金と年収は渡さない（保存しないと明言している）。
                fin=_finance_carry(subject, 0, loan_years))))

    if finance_carry is not None:
        # 資金計画のPDFに診断を載せるため、点数とリスクを署名して持ち回す。
        # 作り直すと外部APIを二度叩くうえ、画面と数字がずれ得る。
        finance_carry = dict(finance_carry)
        finance_carry["dx"] = sign_snapshot({
            "title": f"{sctx.get('ptype', '')}　{sctx.get('address', '')}".strip(),
            "total": d.total_score, "grade": d.grade,
            "suff": d.data_sufficiency,
            "cats": [[c.name, c.points, c.weight, c.reason]
                     for c in d.categories],
            "risks": [[r.severity, r.type, r.status, r.evidence]
                      for r in d.critical_risks],
            "ask": list(questions or [])[:20],
            "disc": [[p.where, p.law, p.why]
                     for p in (disclosure_points or [])][:30],
            "tk": accounts.trial_key(_trial_kind(subject),
                                     getattr(subject, "address", ""))})

    return render_template_string(
        RESULT, s=sctx, price_man=man(subject.price), age=age, save=save,
        # 前に診断した物件と並べる。無料の結果だけ（見本とPROは並べない）。
        recent=(None if sample or free_diagnosis is not None else _recent_entry(
            "mansion" if _trial_kind(subject) == "mansion" else "kodate",
            sctx.get("address"), getattr(subject, "price", None),
            d.total_score, d.grade, d.categories)),
        sample=bool(sample),
        p=price_ctx, d=dctx, loan=loan, hh=household,
        # 比較表の出し分け（マンション／新築戸建／中古戸建）と、無料の保存件数
        pc_kind=("mansion" if _trial_kind(subject) == "mansion" else
                 "new" if getattr(subject, "property_type", "")
                 == "shinchiku_kodate" else "kodate"),
        pc_save=saved.FREE_LIMIT,
        # どの行を畳めるか。**中に入れるものが無い行は畳まない。**空の箱を
        # 開かせると、押した人が損をする。「詳しく」の札が出ている行だけが
        # 開く形にすると、押せる場所が一目で分かる。
        # 価格はいつでも開く。**出せなかったときこそ理由が要る。**
        # has で絞っていたため、理由を書いた場所ごと描かれていなかった。
        cats=_mark_foldable(cats, {"価格": True,
                                   "立地": bool(enr), "資金": bool(loan)}),
        warnings=_public_warnings(res.warnings),
        enr=enr, ring_circ=round(circ, 1), ring_off=ring_off,
        grade_color=grade_color, grade_comment=grade_comment,
        pro=pro_delta, handover=handover,
        handover_action=handover_action, handover_label=handover_label,
        handover_unknowns=handover_unknowns, questions=questions,
        preview=(_pro_preview(res, subject) if carry else None),
        disc=disclosure_points,
        questions_note=questions_note, finance_carry=finance_carry,
        plan_price=(price_now()[1] if billing_on() else None),
        say=_saying(d),
        dock=_dock(sample_href=("/buy" if sample else None),
                   pro=bool(pro_delta), handover=handover,
                   finance_carry=finance_carry),
        edit=edit)


def _run_diagnose(f, datetime):
    address = (f.get("address") or "").strip()
    city = (f.get("city") or "").strip()
    district = (f.get("district") or "").strip()
    # 手入力で市区町村コードが空でも、住所から自動補完（保険）
    if not city and address:
        try:
            code, _nm, dist = _resolve_city(address)
            if code:
                city = code
            if dist and not district:
                district = dist
        except Exception:
            pass

    subject = SubjectProperty(
        property_type=f.get("ptype") or "chuko_kodate",
        price=to_yen(f.get("price")) or 0,
        address=address,
        land_area_m2=to_float(f.get("land")),
        building_area_m2=to_float(f.get("building")),
        build_year=to_int(f.get("byear")),
        municipality_code=city or None,
        district_name=district or None,
        station_walk_min=to_int(f.get("station")),
        bus_min=to_int(f.get("bus")),
        structure=(f.get("structure") or "").strip() or None,
        renovated=((f.get("reno") or "0").strip() == "1"))

    # 借入年数（未入力・範囲外は35年）
    loan_years = to_int(f.get("loan_years")) or 35
    loan_years = max(1, min(50, loan_years))

    mock = os.environ.get("SHINDAN_MOCK") == "1"
    res = run_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"), mock=mock,
        annual_income=to_yen(f.get("income")), down_payment=to_yen(f.get("down")) or 0,
        loan_years=loan_years,
        estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))

    ptype_ja = {"chuko_kodate": "中古戸建", "shinchiku_kodate": "新築戸建"}.get(
        subject.property_type, subject.property_type)
    dash = lambda v: v if v is not None else "—"
    age = (datetime.date.today().year - subject.build_year) \
        if subject.build_year else "—"
    specs = (f"土地 {dash(subject.land_area_m2)}㎡ ・ 建物 "
             f"{dash(subject.building_area_m2)}㎡ ・ 築{age}年 ・ "
             f"駅徒歩{dash(subject.station_walk_min)}分")
    skey = structure_mod.normalize(subject.structure)
    if skey:
        specs += f" ・ {structure_mod.label(skey)}"
    sctx = dict(address=subject.address, ptype=ptype_ja, specs=specs)
    # PROへ持っていく入力。PRO側のフォームと同じ name にそろえてある。
    carry = {
        "action": "/pro/start", "label": "購入診断(戸建)(PRO)",
        "unknowns": "建物の中の状態・設備の更新時期・接道や再建築の可否",
        "_fields": {
            "address": subject.address, "price": f.get("price") or "",
            "byear": f.get("byear") or "", "land": f.get("land") or "",
            "building": f.get("building") or "",
            "ptype": subject.property_type,
            "station": f.get("station") or "",
            "income": f.get("income") or "", "down": f.get("down") or "",
            "loan_years": str(loan_years),
            "structure": subject.structure or "",
            # 無料版は「リフォーム済み」の有無しか聞いていない。どの箇所かは
            # 分からないので、チェックを勝手に入れず、選び直してもらう。
            "renovated_hint": "1" if subject.renovated else ""}}
    # 再診断のためにフォームへ戻す値。キーは入力欄の name にそろえる。
    # 世帯年収・頭金は src/saved.py の NEVER_SAVE で落とされる。
    redo = {"kind": "kodate", "ptype": subject.property_type,
            "address": subject.address, "price": f.get("price") or "",
            "byear": f.get("byear") or "", "land": f.get("land") or "",
            "building": f.get("building") or "",
            "station": f.get("station") or "", "bus": f.get("bus") or "",
            "structure": subject.structure or "",
            "reno": "1" if subject.renovated else "",
            "loan_years": str(loan_years)}
    _bump("diag_kodate")
    _observe("kodate", subject, res)
    return _render_result(res, subject, sctx,
                          to_yen(f.get("down")) or 0, loan_years, carry=carry,
                          redo=redo, sample=bool(f.get("sample")),
                          finance_carry=_finance_carry(
                              subject, to_yen(f.get("down")) or 0, loan_years,
                              to_yen(f.get("income"))),
                          edit=_edit_carry("/buy/edit", f, _example_v()))



# ---- マンション診断 --------------------------------------------------
# 戸建とは別フロー。貼り付け自動入力はまだ無く、手入力だけ。
MANSION_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>中古マンションの購入診断｜成約価格・修繕積立金・災害リスク｜HOME INDEX</title>
<meta name="description" content="中古マンションの購入診断ツール。100点で採点します。近隣の成約価格との比較、修繕積立金が国土交通省の目安の幅に入っているか、災害リスク、返済負担率まで。所在地・価格・専有面積の3つで診断できます。無料。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/mansion">
<style>
MANSION_CSS_PLACEHOLDER
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("mansion") }}

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}

 <div class="banner">
  <b>この診断に含まれないもの：</b>修繕積立金の<b>残高</b>、大規模修繕の履歴、管理形態、
  滞納の有無。いずれもマンションの価値を左右しますが、公的データからは取得できません。
  重要事項説明でご確認ください。
 </div>

 <form class="card" method="post" action="/mansion_diagnose" data-miss="mansion">
  <label>所在地 <span class="req">必須</span></label>
  <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町2-3-4" required>
  <div class="hint"><b>番地まで入れると、判定が正確になります。</b>ハザードや用途地域は
   座標がその区域に入るかで見ているためです。丁目までだと、その付近の代表的な地点で
   判定します。市区町村コードは住所から自動で判定します。</div>

  <div class="row">
   <div><label>売出価格（万円） <span class="req">必須</span></label>
    <input name="price" value="{{v.price}}" placeholder="例）3480" required></div>
   <div><label>専有面積（㎡） <span class="req">必須</span></label>
    <input name="area" value="{{v.area}}" placeholder="例）70" required>
    <div class="hint">バルコニーは含めません</div></div>
  </div>

  <div class="row">
   <div><label>管理費（円／月）</label>
    <input name="mfee" value="{{v.mfee}}" placeholder="例）12000"></div>
   <div><label>修繕積立金（円／月）</label>
    <input name="rfund" value="{{v.rfund}}" placeholder="例）13000"></div>
  </div>
  <div class="hint">万円ではなく<b>円</b>で入力してください。物件ページに必ず
   載っています。<b>入れると「管理」の15点が実際に採点され</b>、返済負担率にも
   反映されます。<a href="/guide/shuzen-tsumitatekin-meyasu">修繕積立金の目安の見方</a></div>

  <details class="more">
   <summary>分かる項目を足す（マンション名・築年・階数・向きなど）</summary>
   <label>マンション名</label>
   <input name="name" value="{{v.name}}" placeholder="例）〇〇マンション">
   <div class="hint">建物の位置を正確に取るために使います。<b>成約事例を名前で検索することはできません</b>（取引価格情報は匿名化されていて建物名を含まないため）。同じ町名・同じ築年の成約を「同じ建物の可能性がある事例」として別枠で表示します。</div>

   <div class="row">
    <div><label>築年（西暦）</label>
     <input name="byear" value="{{v.byear}}" placeholder="例）2010"></div>
    <div><label>駅/バス停まで徒歩（分）</label>
     <input name="station" value="{{v.station}}" placeholder="例）8"></div>
    <div><label>駅までバス（分・バス便のみ）</label>
     <input name="bus" value="{{v.bus}}">
     <div class="hint">バス便のときだけ入力</div></div>
   </div>

   <div class="row">
    <div><label>所在階</label>
     <input name="floor" value="{{v.floor}}" placeholder="例）5"></div>
    <div><label>総階数</label>
     <input name="total_floors" value="{{v.total_floors}}" placeholder="例）10"></div>
    <div><label>向き</label>
     <select name="direction">
      {% for d in directions %}
      <option value="{{d}}" {{'selected' if v.direction==d else ''}}>{{d}}</option>
      {% endfor %}
     </select></div>
   </div>

   <div class="row">
    <div><label>リフォーム</label>
     <select name="reno">
      <option value="0" {{'selected' if not v.reno else ''}}>リフォームなし／不明</option>
      <option value="1" {{'selected' if v.reno else ''}}>リフォーム済み</option>
     </select>
     <div class="hint">築15年以上のリフォーム済みは、価格帯と資産性を調整します（内容は見ていません）</div></div>
    <div><label>頭金（万円・任意）</label>
     <input name="down" value="{{v.down}}" placeholder="例）500"></div>
   </div>

   <details class="more" style="margin-top:10px">
    <summary>住所から自動で判定できないとき</summary>
    <div class="hint">通常は入力不要です。住所を入れると自動で埋まります。
     空のまま診断しても構いません（その場合、成約事例の絞り込みが粗くなります）。</div>
    <div class="row">
     <div><label>市区町村コード</label>
      <input name="city" value="{{v.city}}" placeholder="住所から自動判定"></div>
     <div><label>町名</label>
      <input name="district" value="{{v.district}}" placeholder="住所から自動判定"></div>
    </div>
   </details>
  </details>

  <div class="row">
   <div><label>世帯年収（万円・任意）</label>
    <input name="income" value="{{v.income}}" placeholder="例）800"></div>
   <div><label>借入年数（年）</label>
    <input name="loan_years" value="{{v.loan_years}}" placeholder="35">
    <div class="hint">未入力は35年</div></div>
  </div>

  <button type="submit">このマンションを診断する</button>
  <p class="hint" style="margin:10px 0 0">診断された物件は、サービスの改善のために<b>町名まで</b>を記録します（丁目・番地、世帯年収・頭金は記録しません）。<a href="/privacy">くわしく</a></p>
  <div class="hint">診断結果は公的データにもとづく推定です。契約の判断は専門家の確認を前提としてください。</div>
 </form>

 <form class="card" method="post" action="/mansion_parse">
  <label>SUUMO等の文章から、まとめて入力する</label>
  <textarea name="listing" placeholder="例）中古マンション 〇〇県〇〇市〇〇町2-3-4 〇〇マンション 価格3,480万円 専有面積70.00㎡ 3LDK 5階/10階建 築2010年 南向き 管理費12,000円 修繕積立金13,000円 〇〇駅 徒歩8分">{{listing or ''}}</textarea>
  <button class="sub" type="submit">貼り付けから自動入力する</button>
  <div class="hint">URLではなく<b>物件ページの文章</b>を選択してコピーしてください。
   読み取った内容は上の欄に入るので、確認して直せます。マンション名だけは
   自動で取れないので、手で入れてください。<br>
   <a href="/copy-guide">スマホアプリで文字がコピーできない場合</a></div>
 </form>
<script>
(function(){
  var form = document.querySelector('form[action="/mansion_diagnose"]');
  if(!form) return;
  var addr = form.querySelector('input[name="address"]');
  var city = form.querySelector('input[name="city"]');
  var dist = form.querySelector('input[name="district"]');
  if(!addr || !city) return;
  var last = "";
  function resolve(){
    var a = (addr.value || "").trim();
    if(!a || a === last) return;
    last = a;
    var fd = new FormData();
    fd.append("address", a);
    var ph = city.placeholder;
    city.placeholder = "自動判定中…";
    fetch("/resolve_city", {method:"POST", body: fd})
      .then(function(r){ return r.json(); })
      .then(function(j){
        city.placeholder = ph || "";
        if(j && j.city){ city.value = j.city; }
        if(j && j.district && dist && !dist.value){ dist.value = j.district; }
      })
      .catch(function(){ city.placeholder = ph || ""; });
  }
  addr.addEventListener("change", resolve);
  addr.addEventListener("blur", resolve);
})();
</script>
</div></body></html>
"""

DIRECTIONS = ["不明", "南", "南東", "南西", "東", "西", "北東", "北西", "北"]

# 見た目は戸建フォームと同じにしたいので、CSSは FORM から借りる。
# 片方だけ直して見た目がずれる事故を防ぐため、コピーではなく参照にしている。
_FORM_CSS = FORM[FORM.index("<style>") + len("<style>"):FORM.index("</style>")]
MANSION_FORM = (MANSION_FORM
                .replace("MANSION_CSS_PLACEHOLDER", _FORM_CSS)
                .replace("FONT_LINK_PLACEHOLDER", FONT_LINK)
                .replace("BRAND_BAR", brand_bar("マンション診断"))
                .replace("</div></body></html>", FOOTER + "</div></body></html>"))


def _mansion_example_v():
    return dict(address="", name="", price="", area="", byear="", station="",
                bus="", floor="", total_floors="", direction="不明", city="",
                district="", reno=False, mfee="", rfund="", income="", down="",
                loan_years="35")


def _mansion_v_from_parsed(p):
    """抽出結果をフォームの値に移す。取れなかった項目は空のままにする。"""
    v = _mansion_example_v()
    if p.get("price_man") is not None:
        v["price"] = str(p["price_man"])
    if p.get("area") is not None:
        v["area"] = str(p["area"])
    for src_key, dst in (("byear", "byear"), ("station", "station"),
                         ("bus", "bus"),
                         ("floor", "floor"), ("total_floors", "total_floors"),
                         ("mfee", "mfee"), ("rfund", "rfund")):
        if p.get(src_key) is not None:
            v[dst] = str(p[src_key])
    for src_key, dst in (("address", "address"), ("city", "city"),
                         ("district", "district")):
        if p.get(src_key):
            v[dst] = p[src_key]
    if p.get("direction"):
        v["direction"] = p["direction"]
    # 記載が無ければ None。そのときは「なし／不明」のままにする。
    if p.get("renovated") is not None:
        v["reno"] = bool(p["renovated"])
    return v


def _mansion_parse_banner(p):
    """何が取れて何が取れなかったかを、そのまま伝える。"""
    labels = [("price_man", "価格"), ("area", "専有面積"), ("byear", "築年"),
              ("station", "駅徒歩"), ("floor", "所在階"),
              ("total_floors", "総階数"), ("direction", "向き"),
              ("mfee", "管理費"), ("rfund", "修繕積立金"),
              ("renovated", "リフォーム有無"), ("address", "所在地")]
    got = [name for k, name in labels if p.get(k) is not None]
    miss = [name for k, name in labels if p.get(k) is None]
    msg = ""
    if p.get("is_mansion") is False:
        msg += ("<b>戸建の物件情報のようです。</b>"
                "マンションでなければ<a href=\"/buy\">戸建の診断</a>をお使いください。<br>")
    msg += "読み取れた項目：" + ("、".join(got) if got else "なし")
    if miss:
        msg += "<br>読み取れなかった項目：" + "、".join(miss) + "（手で入力してください）"
    msg += "<br><b>金額と面積は必ず目視で確認してください。</b>"
    return msg


@app.route("/mansion")
def mansion():
    """マンション診断の入力フォーム。"""
    _seen("view_mansion")
    return render_template_string(MANSION_FORM, v=_mansion_example_v(),
                                  directions=DIRECTIONS, banner=None,
                                  listing="")


@app.route("/mansion_parse", methods=["POST"])
def mansion_parse():
    """貼り付けたテキストから項目を埋める。戸建の /parse と同じ役割。"""
    from src.extract import parse_mansion_text
    text = request.form.get("listing", "")
    if text.strip():
        _bump("paste_used")
    if not text.strip():
        return render_template_string(
            MANSION_FORM, v=_mansion_example_v(), directions=DIRECTIONS,
            listing="", banner="貼り付け欄が空です。物件説明を貼り付けてください。")
    p = parse_mansion_text(text)
    if not any(p.get(k) is not None for k in (
            "price_man", "address", "area", "byear", "station")):
        _bump("paste_none")
    if p.get("address") and not p.get("city"):
        try:
            code, _nm, dist = _resolve_city(p["address"])
            if code:
                p["city"] = code
            if dist and not p.get("district"):
                p["district"] = dist
        except Exception:
            pass
    return render_template_string(MANSION_FORM, v=_mansion_v_from_parsed(p),
                                  directions=DIRECTIONS, listing=text,
                                  banner=_mansion_parse_banner(p))


@app.route("/mansion_diagnose", methods=["POST"])
def mansion_diagnose():
    f = request.form

    if not _rate_ok(_client_ip()):
        return render_template_string(
            MANSION_FORM, v=_mansion_form_values(f), directions=DIRECTIONS,
            listing=f.get("listing", ""),
            banner=(f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"
                    "時間をおいて再度お試しください。")), 429
    if not _SEM.acquire(timeout=25):
        return render_template_string(
            MANSION_FORM, v=_mansion_form_values(f), directions=DIRECTIONS,
            listing=f.get("listing", ""),
            banner="ただいまアクセスが集中しています。少し時間をおいて再度お試しください。"), 503
    try:
        return _run_mansion_diagnose(f)
    finally:
        _SEM.release()


def _mansion_form_values(f):
    v = _mansion_example_v()
    for k in v:
        if f.get(k) is not None:
            v[k] = f.get(k)
    return v


def _run_mansion_diagnose(f):
    import datetime

    address = (f.get("address") or "").strip()
    city = (f.get("city") or "").strip()
    district = (f.get("district") or "").strip()
    if not city and address:
        try:
            code, _nm, dist = _resolve_city(address)
            if code:
                city = code
            if dist and not district:
                district = dist
        except Exception:
            pass

    area = to_float(f.get("area"))
    if not area or area <= 0:
        _form_miss("mansion", "area")
        return render_template_string(
            MANSION_FORM, v=_mansion_form_values(f), directions=DIRECTIONS,
            listing=f.get("listing", ""),
            banner="専有面積を入力してください。㎡単価で比較するため必須です。")

    direction = (f.get("direction") or "不明").strip()
    subject = MansionSubject(
        address=address,
        name=(f.get("name") or "").strip() or None,
        price=to_yen(f.get("price")) or 0,
        build_year=to_int(f.get("byear")),
        station_walk_min=to_int(f.get("station")),
        bus_min=to_int(f.get("bus")),
        exclusive_area_m2=area,
        floor=to_int(f.get("floor")),
        total_floors=to_int(f.get("total_floors")),
        direction=direction,
        municipality_code=city or None,
        district_name=district or None,
        management_fee=to_int(f.get("mfee")),
        repair_fund=to_int(f.get("rfund")),
        renovated=((f.get("reno") or "0").strip() == "1"))

    loan_years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    down_yen = to_yen(f.get("down")) or 0

    res = run_mansion_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"),
        mock=(os.environ.get("SHINDAN_MOCK") == "1"),
        annual_income=to_yen(f.get("income")), down_payment=down_yen,
        loan_years=loan_years,
        estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))

    age = (datetime.date.today().year - subject.build_year) \
        if subject.build_year else None
    bits = [f"専有 {area}㎡"]
    if subject.floor:
        bits.append(f"{subject.floor}階" + (f"/{subject.total_floors}階"
                                            if subject.total_floors else ""))
    if direction and direction != "不明":
        bits.append(f"{direction}向き")
    bits.append(f"築{age}年" if age is not None else "築年不明")
    if subject.bus_min:
        stop = (f"＋バス停徒歩{subject.station_walk_min}分"
                if subject.station_walk_min is not None else "")
        bits.append(f"駅までバス{subject.bus_min}分{stop}")
    else:
        bits.append(f"駅徒歩{subject.station_walk_min}分"
                    if subject.station_walk_min is not None else "駅徒歩不明")
    if subject.renovated:
        bits.append("リフォーム済み")
    if subject.management_fee or subject.repair_fund:
        monthly = (subject.management_fee or 0) + (subject.repair_fund or 0)
        bits.append(f"管理費等 月{monthly:,}円")
    sctx = dict(address=(f"{subject.address}　{subject.name}"
                         if subject.name else subject.address),
                ptype="中古マンション",
                specs=" ・ ".join(bits))
    carry = {
        "action": "/pro/mansion_start", "label": "購入診断(マンション)(PRO)",
        "unknowns": "修繕積立金の残高・大規模修繕の履歴・管理形態・滞納の有無",
        "_fields": {
            "address": subject.address, "name": subject.name or "",
            "price": f.get("price") or "", "area": f.get("area") or "",
            "byear": f.get("byear") or "", "station": f.get("station") or "",
            "bus": f.get("bus") or "",
            "floor": f.get("floor") or "",
            "total_floors": f.get("total_floors") or "",
            "direction": subject.direction or "不明",
            "mfee": f.get("mfee") or "", "rfund": f.get("rfund") or "",
            "income": f.get("income") or "", "down": f.get("down") or "",
            "loan_years": str(loan_years)}}
    redo = {"kind": "mansion", "address": subject.address,
            "name": subject.name or "", "price": f.get("price") or "",
            "area": f.get("area") or "", "byear": f.get("byear") or "",
            "station": f.get("station") or "", "bus": f.get("bus") or "",
            "floor": f.get("floor") or "",
            "total_floors": f.get("total_floors") or "",
            "direction": subject.direction or "不明",
            "layout": f.get("layout") or "",
            "mfee": f.get("mfee") or "", "rfund": f.get("rfund") or "",
            "reno": "1" if subject.renovated else "",
            "loan_years": str(loan_years)}
    _bump("diag_mansion")
    _observe("mansion", subject, res)
    return _render_result(res, subject, sctx, down_yen, loan_years,
                          carry=carry, redo=redo,
                          finance_carry=_finance_carry(
                              subject, down_yen, loan_years,
                              to_yen(f.get("income"))),
                          edit=_edit_carry("/mansion/edit", f,
                                           _mansion_example_v()))

# ---- 土地診断 -------------------------------------------------------
# 戸建・マンションと結果の中身が違うので、画面を分けている。
# 価格の推定は出さない（土地の㎡単価はばらつきが大きく、1本の数字にする
# 精度が無い）。代わりに「何が建てられるか」と「近隣がいくらで売買されて
# いるか」を出す。採点は src/land_scoring.py。

LAND_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>注文住宅の土地診断｜建ぺい率・容積率・坪単価を100点で採点｜HOME INDEX</title>
<meta name="description" content="注文住宅を建てる土地の診断ツール。100点で採点します。建ぺい率・容積率・前面道路から延床の上限を計算し、近隣の土地の成約から坪単価の分布を出します。無料・会員登録不要。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/land">
<style>
LAND_CSS_PLACEHOLDER
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("land", '<a href="/sample/land">見本の結果を見る</a>') }}

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}

 <div class="banner">
  <b>土地の価格は点数に入れていません。</b>土地の㎡単価はばらつきが大きく
  （実測で中央値の±40〜55%）、価格を1本の数字で出せる精度がありません。
  近隣でいくらで売買されているかの分布をそのままお見せします。
 </div>

 <form class="card" method="post" action="/land_diagnose" data-miss="land">
  <label>所在地 <span class="req">必須</span></label>
  <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町2-3-4" required>

  <div class="row">
   <div><label>土地の価格（万円） <span class="req">必須</span></label>
    <input name="price" value="{{v.price}}" placeholder="例）1800" required></div>
   <div><label>敷地面積 <span class="req">必須</span></label>
    <div class="unitrow">
     <input name="area" value="{{v.area}}" placeholder="例）120" required>
     <select name="area_unit" aria-label="面積の単位">
      <option value="m2" {{'selected' if v.area_unit != 'tsubo' else ''}}>㎡</option>
      <option value="tsubo" {{'selected' if v.area_unit == 'tsubo' else ''}}>坪</option>
     </select>
    </div>
    <div class="hint">広告が坪なら、単位を<b>坪</b>に変えてそのまま入れて
     ください。㎡への換算はこちらでします</div></div>
  </div>

  <div class="row">
   <div><label>建物の予算（万円）</label>
    <input name="budget" value="{{v.budget}}" placeholder="例）2500">
    <div class="hint"><b>本体工事のみの金額で構いません。</b>外構・地盤改良・
     諸費用は含めずに入れてください（結果で別に注意を出します）</div></div>
   <div><label>世帯人数</label>
    <input name="household" value="{{v.household}}" placeholder="例）4">
    <div class="hint">未入力は4人。延床が足りるかの基準に使います</div></div>
  </div>

  <div class="row">
   <div><label>建築条件</label>
    <select name="condition">
     {% for k, lbl in conditions %}
     <option value="{{k}}" {{'selected' if v.condition==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select>
    <div class="hint"><b>建築条件付きだと、建てる会社を選べません。</b>
     広告か契約書で分かります。点数には入れません（土地の欠点ではなく、
     買い方の制約なので）</div></div>
   <div></div>
  </div>

  <h3 class="sec">接道（ここが土地の成否を分けます）</h3>
  <div class="row">
   <div><label>前面道路の幅員（m）</label>
    <input name="road_width" value="{{v.road_width}}" placeholder="例）6">
    <div class="hint"><b>2つ以上の道路に接しているときは、いちばん広いほう</b>を
     入れてください。狭いほうを入れると、使えるはずの容積率より小さく出ます</div></div>
   <div><label>間口（m）</label>
    <input name="frontage" value="{{v.frontage}}" placeholder="例）8">
    <div class="hint">道路に接している長さ。建築基準法43条は<b>2m以上</b>を
     求めます。角地など2本の道路に接している場合は、前面道路（幅員の広い
     ほう）に接している長さを入れてください</div></div>
  </div>
  <div class="row">
   <div><label>道路の種類</label>
    <select name="road_type">
     {% for k, lbl in road_types %}
     <option value="{{k}}" {{'selected' if v.road_type==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select>
    <div class="hint">重要事項説明書か、市区町村の道路課で分かります</div></div>
   <div></div>
  </div>
LAND_SHAPE_FIELDS

  <details class="more">
   <summary>もっと詳しく入れる（任意）</summary>

   <div class="row">
    <div><label>最寄駅まで徒歩（分）</label>
     <input name="station" value="{{v.station}}" placeholder="例）8"></div>
    <div><label>駅までバス（分）</label>
     <input name="bus" value="{{v.bus}}" placeholder="例）12">
     <div class="hint">バス便のときだけ。徒歩欄にはバス停までの分を入れてください</div></div>
   </div>

   <div class="row">
    <div><label>用途地域</label>
     <select name="use_district">
      <option value="">住所から自動判定</option>
      {% for u in ["第一種低層住居専用地域", "第二種低層住居専用地域", "田園住居地域",
                   "第一種中高層住居専用地域", "第二種中高層住居専用地域",
                   "第一種住居地域", "第二種住居地域", "準住居地域",
                   "近隣商業地域", "商業地域", "準工業地域", "工業地域",
                   "工業専用地域"] %}
      <option value="{{u}}" {% if v.use_district == u %}selected{% endif %}>{{u}}</option>
      {% endfor %}
     </select>
     <div class="hint">販売図面に書いてあれば選んでください。用途地域・建ぺい率・
      容積率は、入力した値を優先して計算します</div></div>
   </div>
   <div class="row">
    <div><label>指定建ぺい率（%）</label>
     <input name="coverage" value="{{v.coverage}}" placeholder="住所から自動判定"></div>
    <div><label>指定容積率（%）</label>
     <input name="far" value="{{v.far}}" placeholder="住所から自動判定">
     <div class="hint">販売図面の数字があれば入れてください。住所が番地まで
      特定できないと、地図から引いた値が隣の区域のものになることがあります</div></div>
   </div>

   <details class="more" style="margin-top:10px">
    <summary>住所から自動で判定できないとき</summary>
    <div class="hint">通常は入力不要です。住所を入れると自動で埋まります。</div>
    <div class="row">
     <div><label>市区町村コード</label>
      <input name="city" value="{{v.city}}" placeholder="住所から自動判定"></div>
     <div><label>町名</label>
      <input name="district" value="{{v.district}}" placeholder="住所から自動判定"></div>
    </div>
   </details>
  </details>

  <div class="row">
   <div><label>世帯年収（万円・任意）</label>
    <input name="income" value="{{v.income}}" placeholder="例）800"></div>
   <div><label>頭金（万円・任意）</label>
    <input name="down" value="{{v.down}}" placeholder="例）500"></div>
  </div>
  <div class="row">
   <div><label>借入年数（年）</label>
    <input name="loan_years" value="{{v.loan_years}}" placeholder="35">
    <div class="hint">未入力は35年。土地と建物の<b>合計</b>で計算します</div></div>
   <div></div>
  </div>

  <button type="submit">この土地を診断する</button>
  <p class="hint" style="margin:10px 0 0">診断された物件は、サービスの改善のために<b>町名まで</b>を記録します（丁目・番地、世帯年収・頭金は記録しません）。<a href="/privacy">くわしく</a></p>
  <div class="hint">押したあと、公的データを集めるのに10〜30秒ほどかかります。
   診断結果は公的データにもとづく推定です。契約の判断は専門家の確認を
   前提としてください。</div>
 </form>

 <div class="card fixrow">
  <a class="btn sub" href="/sample/land" style="width:auto">見本の土地で結果を見る</a>
  <span class="muted">土地がまだ決まっていない方へ。採点の中身と出典を、
   そのまま見られます</span>
 </div>
<script>
(function(){
  var form = document.querySelector('form[action="/land_diagnose"]');
  if(!form) return;
  var addr = form.querySelector('input[name="address"]');
  var city = form.querySelector('input[name="city"]');
  var dist = form.querySelector('input[name="district"]');
  if(!addr || !city) return;
  var last = "";
  function resolve(){
    var a = (addr.value || "").trim();
    if(!a || a === last) return;
    last = a;
    var fd = new FormData();
    fd.append("address", a);
    var ph = city.placeholder;
    city.placeholder = "自動判定中…";
    fetch("/resolve_city", {method:"POST", body: fd})
      .then(function(r){ return r.json(); })
      .then(function(j){
        city.placeholder = ph || "";
        if(j && j.city){ city.value = j.city; }
        if(j && j.district && dist && !dist.value){ dist.value = j.district; }
      })
      .catch(function(){ city.placeholder = ph || ""; });
  }
  addr.addEventListener("change", resolve);
  addr.addEventListener("blur", resolve);
})();
</script>
</div></body></html>
"""

# 建築条件。注文住宅を探している人にとって、建築条件付きの土地は
# 「注文住宅の土地ではない」。知らずに診断を受けると、この診断がその人に
# とって嘘になるので、PROではなく無料で聞く。
LAND_CONDITIONS = [
    ("unknown", "わからない"),
    ("none", "建築条件なし（建てる会社を選べる）"),
    ("attached", "建築条件付き（売主指定の会社で建てる）"),
]

# 道路の種類。src/land_scoring.py の ROAD_TYPE_POINTS と同じキーを使う。
LAND_ROAD_TYPES = [
    ("unknown", "わからない"),
    ("公道", "公道（市道・県道・国道）"),
    ("私道", "私道"),
    ("位置指定", "位置指定道路"),
    ("none", "道路に接していない／通路のみ"),
]

# 土地の形・高さの欄。無料とPROの両方のフォームに置く。選択肢は
# src/land_scoring.py の LAND_SHAPES / LAND_LEVELS と同じものを使う。
from src.land_scoring import LAND_SHAPES as _LAND_SHAPES, \
    LAND_LEVELS as _LAND_LEVELS
LAND_SHAPE_FIELDS = ("""
  <h3 class="sec">土地の形と高さ</h3>
  <div class="row">
   <div><label>土地の形</label>
    <select name="land_shape">
     {% for k, lbl in land_shapes %}
     <option value="{{k}}" {{'selected' if v.land_shape==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select>
    <div class="hint">販売図面か公図で分かります。旗竿地は、竿の部分の幅を
     上の「間口」に入れてください。<b>竿の幅が4m以上なら、整形地と同じ扱い</b>です
     （<a href="/guide/hatazaochi-fuseikei-kouteisa">点数の付け方</a>）</div></div>
   <div><label>竿の部分の長さ（m・旗竿地のとき）</label>
    <input name="pole_length" value="{{v.pole_length}}" placeholder="例）15">
    <div class="hint">道路から奥の敷地までの通路の長さ。都道府県の条例で、
     長いほど広い幅を求められることがあります</div></div>
  </div>
  <div class="row">
   <div><label>道路との高さ・傾き</label>
    <select name="land_level">
     {% for k, lbl in land_levels %}
     <option value="{{k}}" {{'selected' if v.land_level==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select>
    <div class="hint">現地か、販売図面の断面図で分かります。高さ2mを超える
     がけは、宅地造成の規制や都道府県のがけ条例の対象になります</div></div>
   <div></div>
  </div>
""")
LAND_SHAPE_FIELDS = (LAND_SHAPE_FIELDS
                     .replace("land_shapes", repr(list(_LAND_SHAPES)))
                     .replace("land_levels", repr(list(_LAND_LEVELS))))

LAND_FORM = (LAND_FORM
             .replace("LAND_SHAPE_FIELDS", LAND_SHAPE_FIELDS)
             .replace("LAND_CSS_PLACEHOLDER",
                      _FORM_CSS + "\n .sec{font-size:15px;margin:22px 0 2px;"
                      "padding-top:14px;border-top:1px solid #e5e5e5}"
                      "\n .unitrow{display:flex;gap:8px;align-items:stretch}"
                      "\n .unitrow input{flex:1;min-width:0}"
                      "\n .unitrow select{flex:0 0 5.5em}")
             .replace("FONT_LINK_PLACEHOLDER", FONT_LINK)
             .replace("BRAND_BAR", brand_bar("土地診断"))
             .replace("</div></body></html>", FOOTER + "</div></body></html>"))


LAND_RESULT = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
{% if sample %}<title>見本の診断結果（土地・注文住宅）｜HOME INDEX</title>
<meta name="description" content="実在の住所で公的データを引いた見本の土地診断です。建ぺい率・容積率・前面道路から出した延床の上限、近隣の坪単価の分布、災害リスクを、入力せずにそのまま見られます。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/sample/land">
{% else %}<title>HOME INDEX｜{{s.address}}</title>{% endif %}
<style>
LAND_RESULT_CSS_PLACEHOLDER
 .big{font-size:26px;font-weight:800;margin:6px 0 0}
 .kv{display:flex;flex-wrap:wrap;gap:10px 26px;margin:10px 0 0}
 .kv div{font-size:14px}
 .kv b{display:block;font-size:12px;color:var(--sub);font-weight:600}
 .stop{background:#fef2f2;border:1px solid #fecaca;border-radius:12px;
   padding:14px 16px;margin-top:16px}
 .stop h2{color:#991b1b;margin:0 0 6px}
 .dist{display:flex;align-items:flex-end;gap:2px;height:52px;margin:10px 0 2px}
 .dist i{flex:1;background:#dbeafe;border-radius:3px 3px 0 0;display:block}
 .dist i.mid{background:#1d4ed8}
 /* 敷地の図。道路・敷地・建築面積はすべて同じ縮尺（src/land.py）。
    道路だけ別の縮尺で描くと、4mか6mかを見る意味が無くなる。 */
 svg.fig{display:block;width:100%;height:auto;margin:14px 0 2px}
 .fg-lot{fill:#eef4fb;stroke:#9db8d6;stroke-width:1.5}
 .fg-build{fill:#d8ead8;stroke:#6f9d6f;stroke-width:1.5}
 .fg-road{fill:#f3f4f6}
 .fg-center{stroke:#c6ced7;stroke-width:1.5;stroke-dasharray:6 5}
 .fg-lost{fill:#fdeeee;stroke:#e6a8a8;stroke-width:1.2;stroke-dasharray:4 4}
 .fg-2m{stroke:#9a3412;stroke-width:1.5;stroke-dasharray:7 4}
 .fg-dim{stroke:#6b7480;stroke-width:1}
 .fg-t{font-size:12px;fill:var(--ink)}
 .fg-n{font-size:12px;fill:var(--sub);
   font-family:"IBM Plex Mono",ui-monospace,monospace}
 .fg-b{font-size:12.5px;font-weight:700;fill:#3f6b3f}
 .fg-bn{font-size:12px;fill:#3f6b3f;
   font-family:"IBM Plex Mono",ui-monospace,monospace}
 .fg-warn{font-size:12px;font-weight:700;fill:#9a3412}
 /* 図は viewBox ごと縮むので、スマホでは字だけ大きくしておかないと
    7pxくらいになって読めない。数字はここの寸法（viewBox）の値。 */
 @media (max-width:560px){
  .fg-t,.fg-n,.fg-bn{font-size:20px}
  .fg-b,.fg-warn{font-size:21px}
  .fg-dim,.fg-center{stroke-width:1.6}
 }
</style></head><body>
BRAND_BAR
<div class="wrap" id="report">
 <a class="back" href="/land">← 別の土地を診断</a>

 {% if sample %}
 <div class="card no-print" style="border-color:#111;background:#fffbea">
  <h2 style="margin-top:0">{{ icon("help") }}これは見本の土地です</h2>
  <p class="muted" style="margin:6px 0 10px">
   実在の住所（丁目まで）で公的データを引いていますが、<b>価格・面積・
   接道の条件は説明のための数字</b>で、実際に売られている土地では
   ありません。採点の中身と出典の見え方を、そのままご覧いただくための
   ものです。</p>
  <p style="margin:0"><a class="btn" href="/land">自分の土地で診断する</a></p>
 </div>
 {% endif %}

 <div class="card hero">
  BRAND_LOCKUP
  <p class="sub">{{s.address}}</p>
  <h1>土地　{{s.price}}{% if s.budget %}　＋　建物予算 {{s.budget}}{% endif %}</h1>
  <p class="muted">{{s.specs}}</p>
  {% if edit %}
  <form method="post" action="{{edit.action}}" class="fixrow no-print">
   {% for k, val in edit.fields.items() %}
   <input type="hidden" name="{{k}}" value="{{val}}">
   {% endfor %}
   <button type="submit" class="fix">入力を修正する</button>
   <span class="muted">数字や住所を直して、もう一度診断できます。</span>
  </form>
  {% endif %}
  <div class="hero-score">
   <div class="ring">
    <svg viewBox="0 0 132 132" width="132" height="132">
     <circle cx="66" cy="66" r="58" fill="none" stroke="#e8eef2" stroke-width="12"/>
     <circle cx="66" cy="66" r="58" fill="none" stroke="{{grade_color}}" stroke-width="12"
       stroke-linecap="round" stroke-dasharray="{{ring_circ}}" stroke-dashoffset="{{ring_off}}"
       transform="rotate(-90 66 66)"/>
    </svg>
    <div class="num"><b style="color:{{grade_color}}">{{d.total}}</b><small>点 / 100</small></div>
   </div>
   <div class="gradebox">
    <div class="gletter" style="color:{{grade_color}}">{{d.grade}}</div>
    <div class="gcomment" style="color:{{grade_color}}">{{grade_comment}}</div>
   </div>
  </div>
  {% if say.good or say.bad or say.todo %}
  <div class="saying">
   {% if say.good %}<p class="good">{{ icon("check") }}<b>よかったのは</b>　{{say.good|join("・")}}</p>{% endif %}
   {% if say.bad %}<p class="bad">{{ icon("alert") }}<b>気をつけるのは</b>　{{say.bad|join("・")}}</p>{% endif %}
   {% if say.todo %}<p class="todo">{{ icon("help") }}<b>まだ確かめていないこと</b>　{{say.todo}}件</p>{% endif %}
  </div>
  {% endif %}
  <div class="suffwrap">
   <div class="lab"><span>情報充足度</span><span>{{d.suff}}%</span></div>
   <div class="suffbar"><span style="width:{{d.suff}}%"></span></div>
  </div>
  <div class="muted" style="font-size:13px;margin-top:8px"><b>点数ではありません。</b>
   採点に使えた情報の割合です。未確認の項目は点数に入れていません</div>
  {% if say.todo %}
  <div class="heroacts no-print"><a class="pri" href="#ask">確かめること {{say.todo}}件</a></div>
  {% endif %}
 </div>

 RECENT_CARD_PLACEHOLDER
 {% if save %}
 <div class="savebar no-print">
  {% if save.logged_in %}
   <form method="post" action="/save" style="margin:0">
    <input type="hidden" name="snap" value="{{save.token}}">
    <button type="submit">この結果を保存する</button>
   </form>
   <span class="why">保存すると、他の土地と項目ごとに並べて比べられます。
    <a href="/mypage">保存した物件を見る</a></span>
  {% else %}
   <style>
   .savemail{flex:1 1 320px;margin:0}
   .savemail .sm-h{display:block;font-weight:700;font-size:15px;margin:0 0 8px}
   .savemail .sm-row{display:flex;gap:8px;flex-wrap:wrap}
   .savemail input[type=email]{flex:1 1 200px;min-width:0;padding:11px 12px;
    border:1px solid #d0d5dd;border-radius:10px;font-size:16px;font-family:inherit}
   </style>
   <form method="post" action="/save/mail" class="savemail" id="save">
    <input type="hidden" name="snap" value="{{save.token}}">
    <span class="sm-h">この結果を保存する（メールアドレスだけ）</span>
    <span class="sm-row"><input type="email" name="email" required
      autocomplete="email" placeholder="you@example.com" aria-label="メールアドレス">
     <button type="submit">保存用のリンクを送る</button></span>
   </form>
   <span class="why">届いたリンクを押すと、保存が終わり、会員登録も済みます。
    保存した土地は、項目ごとに並べて比べられます。PROの契約前チェックも
    1物件ぶん無料で作れます（使う物件は、本命が決まってから選べます）。</span>
  {% endif %}
 </div>
 {% endif %}

 {% if capped %}
 <div class="stop">
  <h2>{{ icon("alert") }}この土地は、家を建てられない可能性があります</h2>
  <ul>{% for r in capped.reasons %}<li>{{r}}</li>{% endfor %}</ul>
  <p style="margin:8px 0 0;font-size:14px">
   総合点は<b>{{capped.limit}}点を上限</b>としています。減点ではなく頭打ちに
   しているのは、再建築ができない土地は<b>住宅ローンがまず通らない</b>ためです
   （金融機関が担保として評価しません）。他がどれほど良くても、
   家を建てる前提が崩れます。</p>
  <p style="margin:8px 0 0;font-size:14px">{{capped.escape}}</p>
 </div>
 {% endif %}

 {% if s.condition_attached %}
 <div class="card" style="border-color:#f59e0b;background:#fffbeb">
  <h2 style="margin-top:0;color:#92400e">{{ icon("alert") }}この土地は建築条件付きです</h2>
  <p style="margin:6px 0;font-size:14px">売主の指定する会社と、一定期間内に
   建築請負契約を結ぶ条件が付いています。<b>設計事務所や他の工務店では
   建てられません。</b>気に入った会社がすでにあるなら、この土地は
   その会社では建てられない、ということになります。</p>
  <p style="margin:6px 0;font-size:14px">条件を外せる場合もあります。
   外せるか、外すときにいくら上がるかを売主に確認してください。</p>
  <div class="foot">この点は<b>点数に入れていません。</b>土地そのものの
   欠点ではなく、買い方の制約だからです。下の点数は、この土地に
   家を建てるとしたらどうか、という評価です。</div>
 </div>
 {% endif %}

 {% if procedures %}
 <div class="card" style="border-color:#f59e0b;background:#fffbeb">
  <h2 style="margin-top:0;color:#92400e">{{ icon("clock") }}着工までに要る手続き</h2>
  {% for p in procedures %}<p style="margin:8px 0;font-size:14px">{{p}}</p>{% endfor %}
  <div class="foot">どちらも、いつ着工できるかに直接効きます。
   引渡しの時期や、つなぎ融資の期間を決める前に確かめてください。</div>
 </div>
 {% endif %}

 <div class="card">
  <h2>{{ icon("ruler") }}この土地に建てられる家</h2>
  {% if fig %}
  <svg class="fig" viewBox="0 0 {{fig.width}} {{fig.height}}" role="img"
    aria-label="{% if fig.pole %}竿の幅{{fig.frontage_m}}m・長さ{{fig.pole_length_m}}mの旗竿地として描いた敷地の模式図。{% else %}間口{{fig.frontage_m}}m・奥行き{{fig.depth_m}}mの長方形として描いた敷地の模式図。{% endif %}{% if fig.footprint %}建築面積の上限{{cap.footprint_m2}}平方メートルを重ねている。{% endif %}{% if fig.road_width_m %}前面道路の幅は{{fig.road_width_m}}m。{% endif %}{% if fig.setback %}道路が4m未満のため、およそ{{cap.setback_m2}}平方メートルが敷地として使えない。{% endif %}縮尺は合わせてあるが、土地の形は分かっていない。">
   <text class="fg-n" x="12" y="20">上が奥、下が道路側</text>
   {% if fig.road %}<rect class="fg-road" x="{{fig.road[0]}}" y="{{fig.road[1]}}" width="{{fig.road[2]}}" height="{{fig.road[3]}}"/>
   <line class="fg-center" x1="{{fig.road[0]}}" y1="{{fig.road[1] + fig.road[3] / 2}}" x2="{{fig.road[0] + fig.road[2]}}" y2="{{fig.road[1] + fig.road[3] / 2}}"/>
   {% if fig.road_label_inside %}<text class="fg-t" x="{{fig.width / 2}}" y="{{fig.road[1] + 17}}" text-anchor="middle">前面道路</text>
   <text class="fg-n" x="{{fig.width / 2}}" y="{{fig.road[1] + fig.road[3] - 7}}" text-anchor="middle">{{fig.road_width_m}} m</text>
   {% else %}<text class="fg-t" x="{{fig.road[0] + fig.road[2] + 6}}" y="{{fig.road[1] + fig.road[3] / 2 + 4}}">前面道路 {{fig.road_width_m}}m</text>{% endif %}{% endif %}
   {% if fig.outline %}<path class="fg-lot" d="{{fig.outline}}"/>
   {% else %}<rect class="fg-lot" x="{{fig.lot[0]}}" y="{{fig.lot[1]}}" width="{{fig.lot[2]}}" height="{{fig.lot[3]}}"/>{% endif %}
   {% if fig.setback %}<rect class="fg-lost" x="{{fig.setback[0]}}" y="{{fig.setback[1]}}" width="{{fig.setback[2]}}" height="{{fig.setback[3]}}"/>
   <line class="fg-2m" x1="{{fig.setback[0] - 24}}" y1="{{fig.setback[1]}}" x2="{{fig.width - 16}}" y2="{{fig.setback[1]}}"/>
   <text class="fg-warn" x="{{fig.width - 16}}" y="{{fig.setback[1] - 8}}" text-anchor="end">道の中心から 2m</text>{% endif %}
   {% if fig.footprint %}<rect class="fg-build" x="{{fig.footprint[0]}}" y="{{fig.footprint[1]}}" width="{{fig.footprint[2]}}" height="{{fig.footprint[3]}}"/>
   {% if fig.footprint_number_inside %}<text class="fg-bn" x="{{fig.width / 2}}" y="{{fig.footprint[1] + fig.footprint[3] / 2 + 5}}" text-anchor="middle">{{cap.footprint_m2}} ㎡</text>{% endif %}
   <text class="fg-b" x="{{fig.width - 16}}" y="20" text-anchor="end">■ 建築面積の上限{% if not fig.footprint_number_inside %} {{cap.footprint_m2}}㎡{% endif %}</text>{% endif %}
   <line class="fg-dim" x1="{{fig.front[0]}}" y1="{{fig.front[1] + 14}}" x2="{{fig.front[0] + fig.front[2]}}" y2="{{fig.front[1] + 14}}"/>
   <text class="fg-t" x="{{fig.front[0] + fig.front[2] + 10}}" y="{{fig.front[1] + 18}}">間口 {{fig.frontage_m}}m</text>
   {% if fig.pole %}<line class="fg-dim" x1="{{fig.pole[0] - 14}}" y1="{{fig.pole[1]}}" x2="{{fig.pole[0] - 14}}" y2="{{fig.pole[1] + fig.pole[3]}}"/>
   <text class="fg-t" x="{{fig.pole[0] - 20}}" y="{{fig.pole[1] + fig.pole[3] / 2 - 4}}" text-anchor="end">竿の長さ</text>
   <text class="fg-n" x="{{fig.pole[0] - 20}}" y="{{fig.pole[1] + fig.pole[3] / 2 + 13}}" text-anchor="end">{{fig.pole_length_m}} m</text>
   {% else %}<line class="fg-dim" x1="{{fig.lot[0] - 14}}" y1="{{fig.lot[1]}}" x2="{{fig.lot[0] - 14}}" y2="{{fig.lot[1] + fig.lot[3]}}"/>
   <text class="fg-t" x="{{fig.lot[0] - 20}}" y="{{fig.lot[1] + fig.lot[3] / 2 - 4}}" text-anchor="end">奥行き</text>
   <text class="fg-n" x="{{fig.lot[0] - 20}}" y="{{fig.lot[1] + fig.lot[3] / 2 + 13}}" text-anchor="end">{{fig.depth_m}} m</text>{% endif %}
  </svg>
  {% if fig.pole %}
  <div class="foot"><b>竿の幅と長さだけが入力どおりです。</b>奥の敷地は、
   残りの面積をほぼ正方形にして置いています。縮尺は道路も含めて合わせて
   ありますが、<b>実際の形・竿の位置・建物の置き場所は違います。</b>
   建築面積の四角は広さの目安で、どこに建てるかではありません。</div>
  {% else %}
  <div class="foot"><b>土地の形は分かっていません。</b>敷地面積と間口から
   奥行きを割り戻した長方形として描いています。縮尺は道路も含めて
   合わせてありますが、<b>実際の形・向き・建物の置き場所は違います。</b>
   建築面積の四角は広さの目安で、どこに建てるかではありません。</div>
  {% endif %}
  {% endif %}
  {% if cap.max_total_floor_m2 %}
   <p class="big">延床の上限 {{cap.floor_m2}}㎡<span class="muted"
     style="font-size:15px;font-weight:400">（{{cap.floor_tsubo}}坪）</span></p>
   <p class="muted">{{s.household}}人世帯{% if s.household_assumed %}
    （世帯人数の入力が無いため4人として計算）{% endif %}の誘導居住面積水準
    （一般型）は {{cap.guided}}㎡です。住生活基本計画（全国計画）別紙3、
    令和3年3月19日閣議決定によります。令和8年3月27日の新しい計画では
    この別紙が無くなりましたが、達成率は指標として今も測られています。
    <a href="/guide/yudo-kyoju-menseki-suijun">誘導居住面積水準とは</a></p>
   {% if s.household > 1 %}
   <p class="muted">お子さんの年齢による人数の割引（3歳未満は0.25人など）は、
    年齢を伺っていないため<b>反映していません</b>。小さいお子さんがいる場合、
    実際の水準はこれより小さくなります。</p>
   {% endif %}
   <div class="kv">
    <div><b>{% if cap.coverage_relaxed %}建ぺい率（緩和後）{% else %}指定建ぺい率{% endif %}</b>{{cap.coverage or "—"}}%{% if cap.coverage_relaxed %}
     <span class="muted" style="font-size:11px">指定{{cap.designated_coverage}}%</span>{% endif %}</div>
    <div><b>指定容積率</b>{{cap.designated_far or "—"}}%</div>
    <div><b>実際に使える容積率</b>{{cap.effective_far or "—"}}%</div>
    <div><b>建築面積の上限（1階）</b>{{cap.footprint_m2 or "—"}}㎡</div>
   </div>
   {% if cap.far_limited_by_road %}
   <div class="rsk" style="margin-top:12px">
    <b>前面道路で容積率が頭打ちになっています。</b>
    指定容積率は{{cap.designated_far}}%ですが、前面道路{{s.road_width}}mのため
    実際に使えるのは{{cap.road_far}}%までです（建築基準法52条2項）。
    広告に出ているのは指定容積率のほうなので、ここで落ちることを
    知らずに買う人がいます。
   </div>
   {% endif %}
   {% if cap.setback_m2 %}
   <div class="rsk">
    <b>セットバックが要ります。</b>前面道路が4m未満のため、
    およそ{{cap.setback_m2}}㎡が敷地として使えません
    （道の中心から2m下がる前提の概算）。上の数字はこれを引いたあとの値です。
   </div>
   {% endif %}
  {% else %}
   <p class="muted">建ぺい率・容積率が取得できなかったため、建てられる大きさを
    計算していません。販売図面の数字を「もっと詳しく入れる」に入れると計算できます。</p>
  {% endif %}
  {% for n in cap.notes %}<div class="rsk">{{n}}</div>{% endfor %}
  <div class="foot">斜線制限（道路斜線・北側斜線・隣地斜線）と日影規制は
   計算に入れていません。真北の向きと隣地の条件が要り、公的データからは
   取れないためです。実際の設計はこれより小さくなることがあります。
   {% if not pro %}角地の建ぺい率緩和と防火地域の緩和も入れていません
   （PROで確認できます）。{% endif %}</div>
 </div>

 {% if mk.count %}
 <div class="card">
  <h2>{{ icon("yen") }}近隣の土地取引</h2>
  {% if mk.has %}
   <p class="big">坪単価 {{mk.tlow}} 〜 {{mk.thigh}}<span class="muted"
     style="font-size:15px;font-weight:400">（中央値 {{mk.tmid}}）</span></p>
   <p style="font-size:15px;margin:2px 0 0">㎡単価 {{mk.low}} 〜 {{mk.high}}
    <span class="muted">（中央値 {{mk.mid}}）</span></p>
   <p class="muted">{{mk.where}}の土地の成約 {{mk.count}}件{{mk.years}}。
    ばらつきは中央値の±{{mk.spread}}%です。</p>
   {% if mk.subject_unit %}
   <div class="kv" style="margin-top:12px">
    <div><b>この土地の坪単価</b>{{mk.subject_tsubo}}</div>
    <div><b>この土地の㎡単価</b>{{mk.subject_unit}}</div>
    <div><b>近隣と比べると</b>{{mk.position}}</div>
   </div>
   {% endif %}
   <div class="foot"><b>点数には使っていません。</b>同じ町でも、角地か、
    間口が広いか、形がいびつか、道路が何mかで単価は大きく動きます。
    分布をそのままお見せするので、判断はご自身でなさってください。</div>
  {% else %}
   <p class="muted">{{mk.note}}</p>
  {% endif %}

  {% if matched %}
   {% if matched.has %}
   <h3 style="font-size:14px;margin:18px 0 2px">条件を揃えた分布</h3>
   <p class="muted" style="margin:0 0 4px">
    {{matched.applied|join("・")}}をこの土地に合わせた成約
    <b>{{matched.count}}件</b>（絞る前 {{matched.pool}}件）</p>
   <p class="big" style="margin:4px 0 0">坪単価 {{matched.tlow}} 〜 {{matched.thigh}}<span
     class="muted" style="font-size:15px;font-weight:400">（中央値 {{matched.tmid}}）</span></p>
   <p style="font-size:14px;margin:2px 0 0">㎡単価 {{matched.low}} 〜 {{matched.high}}
    <span class="muted">（中央値 {{matched.mid}}）・ばらつき ±{{matched.spread}}%</span></p>
   {% for n in matched.notes %}<div class="rsk">{{n}}</div>{% endfor %}
   <div class="foot"><b>絞れば正確になる、とは言えません。</b>
    比べる相手は近くなりますが、件数が減るぶん、少数の成約に振り回され
    やすくなります。上の絞る前の分布と、件数を一緒に見てください。
    中央値が動いたときは、条件のちがいが値段に効いているという意味です。</div>
   {% else %}
   <div class="foot" style="margin-top:14px">{{matched.note}}</div>
   {% endif %}
  {% endif %}

  {% if mk.traits %}
  <h3 style="font-size:14px;margin:16px 0 2px">この地域の土地の傾向</h3>
  <div class="kv">
   {% for t in mk.traits %}<div><b>{{t.k}}</b>{{t.v}}</div>{% endfor %}
  </div>
  <div class="foot"><b>対象地がそうだという意味ではありません。</b>
   近隣の成約にその条件がどれくらい含まれていたか、という数字です。
   何を確かめるべきかの見当をつけるためにお使いください。</div>
  {% endif %}
 </div>
 {% endif %}

 {% if d.strengths or d.weaknesses %}
 <div class="card">
  {% if d.strengths %}<h2 style="color:#0ea5e9">{{ icon("check") }}強み</h2><ul class="strong">
   {% for t in d.strengths %}<li>{{t}}</li>{% endfor %}</ul>{% endif %}
  {% if d.weaknesses %}<h2 style="margin-top:20px;color:#dc2626">{{ icon("alert") }}弱み</h2>
   <ul class="weak">
   {% for t in d.weaknesses %}<li>{{t}}</li>{% endfor %}</ul>{% endif %}
 </div>
 {% endif %}
{% macro rowhead(cat) %}
   <span class="rname">{{ cat_icon(cat.name) }}{{cat.name}}</span>
   <span class="rbar"><span style="width:{{cat.pct}}%;background:{{cat.color}}"></span></span>
   <span class="rpts">{{cat.points}} / {{cat.weight}}</span>
   {% if cat.fold %}<span class="more"><span class="lbl">詳しく</span><i class="chev"></i></span>
   {% else %}<span></span>{% endif %}
   <span class="rwhy">{{cat.reason}}</span>
{% endmacro %}
 <div class="rows">
  <h2 class="rowsttl">{{ icon("trend") }}スコア内訳</h2>
  {% for cat in cats %}
  {% if cat.fold %}
  <details class="row">
   <summary class="rowgrid">{{ rowhead(cat) }}</summary>
   <div class="rbody">
    {% if cat.name == "資金" %}
  <h2>{{ icon("wallet") }}{% if fin %}住宅ローン本体{% else %}資金{% endif %}</h2>
  <h2>{{ icon("wallet") }}{% if fin %}住宅ローン本体{% else %}資金{% endif %}</h2>
  <p class="big">総額 {{loan.total}}</p>
  <p class="muted">土地 {{s.price}} ＋ 建物予算 {{s.budget or "未入力"}}</p>
  <div class="kv">
   <div><b>借入額</b>{{loan.principal}}</div>
   <div><b>頭金</b>{{loan.down}}</div>
   <div><b>月々返済</b>{{loan.monthly}}</div>
   <div><b>返済負担率</b>{% if loan.burden %}{{loan.burden}}%{% else %}—{% endif %}</div>
  </div>
  <div class="foot"><b>この総額には、外構・地盤改良・付帯工事・諸費用が
   入っていません。</b>注文住宅ではこれらが数百万円単位でかかります。
   特に地盤改良は、地盤調査をするまで金額が分かりません。
   金利は年1.25%・元利均等で試算しています。</div>
HH_RESULT_PLACEHOLDER
    {% endif %}
   </div>
  </details>
  {% else %}
  <div class="row rowgrid">{{ rowhead(cat) }}</div>
  {% endif %}
  {% endfor %}
  <div class="foot">{{d.comment}}</div>
 </div>



 {% if d.risks %}
 <div class="card">
  <h2>{{ icon("alert") }}注意すること</h2>
  {% for r in d.risks %}
  <span class="rsk"><b>{{r.type}}</b>（{{r.sevja}}）　{{r.ev}}</span>
  {% endfor %}
 </div>
 {% endif %}

 {% if fin %}
 <div class="card">
  <h2>{{ icon("wallet") }}つなぎ融資</h2>
  {% if fin.has_interest %}
   <p class="big">利息 {{fin.interest}}</p>
   <p class="muted">土地の決済から建物の完成まで{{fin.days}}日。
    年{{fin.rate}}％で、立て替える{{fin.principal}}にかかる利息です。
    <b>この利息は住宅ローンとは別に、期間中ずっと払います。</b></p>
  {% else %}
   <p class="muted">つなぎ融資の利息を計算していません。</p>
  {% endif %}
  {% if fin.draws %}
  <div class="tablewrap">
   <table><tr><th>実行するお金</th><th>いつ</th><th style="text-align:right">金額</th>
    <th style="text-align:right">完成まで</th><th style="text-align:right">利息</th></tr>
   {% for d in fin.draws %}<tr><td>{{d.name}}</td><td>{{d.date}}</td>
    <td style="text-align:right">{{d.amount}}</td>
    <td style="text-align:right">{{d.days}}日</td>
    <td style="text-align:right">{{d.interest}}</td></tr>{% endfor %}
   </table>
  </div>
  {% endif %}
  {% for a in fin.assumed %}<div class="rsk"><b>前提</b>　{{a}}</div>{% endfor %}
  {% for n in fin.notes %}<div class="rsk">{{n}}</div>{% endfor %}
  <div class="foot">利息は「実行額 × 年利 × 日数 ÷ 365」で計算しています。
   つなぎ融資の事務手数料・印紙代・抵当権設定費用は金融機関ごとに違うため、
   金額を出していません。借入先にご確認ください。</div>
 </div>

 {% if fin.events %}
 <div class="card">
  <h2>{{ icon("clock") }}いつ、いくら要るか</h2>
  <div class="tablewrap">
   <table><tr><th>いつ</th><th>何のお金</th><th style="text-align:right">金額</th>
    <th>どこから</th></tr>
   {% for e in fin.events %}<tr><td>{{e.date}}</td><td>{{e.name}}
    {% if e.note %}<br><span class="muted" style="font-size:12px">{{e.note}}</span>{% endif %}</td>
    <td style="text-align:right">{{e.amount}}</td><td>{{e.source}}</td></tr>{% endfor %}
   </table>
  </div>
  <div class="foot"><b>手付金は融資の実行前に払います。</b>
   ここを知らずに「頭金ゼロ」と考えていると、契約の直前で詰まります。</div>
 </div>
 {% endif %}

 <div class="card">
  <h2>{{ icon("yen") }}総額の積み上げ</h2>
  <p class="big">{{fin.total}}<span class="muted"
    style="font-size:15px;font-weight:400">（金額の出ている項目の合計）</span></p>
  <div class="tablewrap">
   <table><tr><th>費目</th><th style="text-align:right">金額</th><th>中身</th></tr>
   {% for i in fin.costs %}<tr>
    <td>{{i.name}}</td>
    <td style="text-align:right">{% if i.known %}{{i.amount}}{% else %}—{% endif %}</td>
    <td class="muted" style="font-size:12px">{{i.basis}}</td></tr>{% endfor %}
   </table>
  </div>
  {% if fin.unknown_count %}
  <div class="rsk" style="margin-top:10px">
   <b>まだ金額の出ていない項目が{{fin.unknown_count}}件あります。</b>
   上の合計には入っていません。0円という意味ではなく、
   <b>いまは誰にも分からない</b>という意味です。地盤改良は地盤調査をするまで、
   解体は見積りを取るまで決まりません。公的な費用統計が無いので、
   目安の金額も出していません。
  </div>
  {% endif %}
 </div>
 {% endif %}



 {% if disc %}
 <div class="card">
  <h2>{{ icon("doc") }}重要事項説明書の、どこを見るか（{{disc|length}}件）</h2>
  <p class="muted" style="margin:6px 0 10px">
   重要事項説明書は契約の直前に渡され、その場で読み上げられます。
   30ページ近いものを初めて見て、聞きながら判断するのは無理があります。
   <b>この土地で効く欄を、根拠の条文つきで先に並べます。</b></p>
  {% for x in disc %}
  <div class="cat" style="border-top:1px solid var(--line);padding-top:10px">
   <div style="font-weight:700;font-size:14px">{{x.where}}</div>
   <div class="muted" style="font-size:12px">{{x.law}}</div>
   <div class="muted" style="margin-top:4px">{{x.why}}</div>
  </div>
  {% endfor %}
  <div class="foot"><b>良し悪しは書いていません。</b>どこに何が書かれるか
   までです。条文は e-Gov 法令検索で確かめています。担当者にそのまま
   「第何号の欄を見せてください」と言えます。<br>
   <b>更地では、石綿・耐震診断・住宅性能評価は説明事項ではありません</b>
   （規則第16条の4の3。宅地の売買は第1号から第3号の2まで）。
   並べていないのはそのためです。</div>
 </div>
 {% endif %}

 {% if land_check %}
 <div class="card" data-html2canvas-ignore id="check" style="border-color:#111">
  <h2>{{ icon("doc") }}契約前チェック（PDF）</h2>
  <p class="muted" style="margin:6px 0 10px">重要事項説明と契約の前に、手元に
   置いておく1冊です。この土地の点数と注意すること、<b>確認すること
   （回答を書き込む欄つき）</b>、重要事項説明書で読む欄、着工までの手続き、
   建てられる家、総額の積み上げ、つなぎ融資と支払いの時系列を、1つのPDFに
   まとめます。</p>
  <form method="post" action="/pro/land/check.pdf">
   <input type="hidden" name="dx" value="{{land_check}}">
   <button type="submit">契約前チェックを作る（PDF）</button>
  </form>
 </div>
 {% endif %}

 {% if d.confirm %}
 <div class="card" id="ask">
  <h2 style="margin-top:0">{{ icon("help") }}確認すること（{{d.confirm|length}}件）</h2>
  <p class="only-print">{{s.address}}　土地　{{s.price}}</p>
  <p class="muted no-print" style="margin:6px 0 10px">
   役所・仲介業者・売主に確かめることの一覧です。
   答えが分かったらもう一度診断すると、情報充足度が上がります。</p>
  <ol class="asklist">
   {% for t in d.confirm %}
   <li><label><input type="checkbox"><span>{{t}}</span></label></li>
   {% endfor %}
  </ol>
  <p class="no-print" style="margin:14px 0 0">
   <button type="button" class="sub" onclick="window.print()">この一覧だけ印刷する</button>
  </p>
  <p class="muted no-print" style="font-size:12px;margin:8px 0 0">
   市区町村の窓口や現地に持っていけます。チェックは印刷の前に付けるための
   もので、どこにも保存されません。</p>
 </div>
 {% endif %}

 {% if handover %}
 <div class="card" data-html2canvas-ignore style="border-color:#111">
  <h2 style="margin-top:0">{{ icon("sparkle") }}無料でここまで／PROでここまで</h2>
  <div class="tablewrap">
   <table class="pc">
    <thead><tr><th></th><th>無料</th><th>PRO</th></tr></thead>
    <tbody>
     {# 2026-10-23。土地のPROで実際に出るものを並べる。列は記号か短い語だけ。 #}
     <tr><th>採点・近隣の坪単価の分布<span class="pcs">計算は無料もPROも同じ</span></th>
      <td class="free">○</td><td>○</td></tr>
     <tr><th>現地と書類の答えを点数に反映<span class="pcs">ライフライン・地盤・擁壁・古家・接道の種類など</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>情報充足度</th>
      <td class="free">{{d.suff}}%</td><td>上がる</td></tr>
     <tr><th>建てられる広さの計算し直し<span class="pcs">角地の指定・セットバック後の実測面積</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>条件を揃えた成約の分布<span class="pcs">道路・広さ・建ぺい率が近いものだけ</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>つなぎ融資の利息と支払いの時系列</th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>総額の積み上げ<span class="pcs">付帯工事・外構・諸費用</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>手取り・教育費で見た返済<span class="pcs">無料は税込年収で計算</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>重説で読む欄・着工までの手続き<span class="pcs">農地転用・埋蔵文化財など</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>契約前チェック（PDF）<span class="pcs">上の内容と総額・つなぎ融資を1冊に</span></th>
      <td class="free">—</td><td>○</td></tr>
     <tr><th>結果の保存</th>
      <td class="free">{{pc_save}}件</td><td>無制限</td></tr>
    </tbody>
   </table>
  </div>
  <p class="muted" style="margin:10px 0 0">
   「無料」の列は、この診断の実際の数字です。採点の仕方は無料もPROも同じで、
   PROで甘くなることはありません。<br>
   角地の指定が確認できると、建ぺい率が10%上がり、建てられる1階の広さが
   変わります（建築基準法53条3項2号）。</p>
  {% if plan_price %}
  <p class="muted" style="margin:10px 0 0"><b>PRO　{{plan_price}}</b>
   ／ お申し込みにログインは要りません。会員登録（メールアドレスだけ）を
    すると、1物件だけ無料で試せます。1回払いで、自動更新はありません。</p>
  {% endif %}
  PLAN_LINKS_PLACEHOLDER
 </div>

 <div class="card" data-html2canvas-ignore style="border-color:#111">
  <h2 style="margin-top:0">{{ icon("wallet") }}つなぎ融資の利息は、この診断に入っていません</h2>
  <p style="font-size:14px;margin:6px 0">注文住宅は、土地の決済から建物の
   完成まで半年〜1年あります。その間は住宅ローンが実行されないので、
   土地代金と工事の前払い金を<b>つなぎ融資で立て替える</b>ことになります。
   その利息は、上の返済額とは<b>別に</b>かかります。</p>
  <p style="font-size:14px;margin:6px 0">PROでは、決済日と完成予定日から
   <b>つなぎ融資の利息</b>を計算し、<b>いつ・いくら手元から出ていくか</b>を
   時系列で出します。手付金のように、融資の前に現金で払うものも並べます。</p>
  {% if land_preview and land_preview.d_count %}
  <p style="font-size:14px;margin:6px 0">あわせて、重要事項説明書でこの土地について
   見る欄（<b>{{land_preview.d_count}}か所</b>）を、根拠の条文つきで並べます。
   たとえば「{{land_preview.d_where}}」の欄は、{{land_preview.d_why}}</p>
  {% endif %}
  {% if plan_price %}
  <p style="margin:12px 0 0"><b>{{plan_price}}</b>
   <span class="muted">／ 1回払いで、自動更新はありません。お申し込みに
   ログインは要りません。会員登録（メールアドレスだけ）をすると、1物件だけ
   無料で試せます。</span></p>
  {% endif %}
  <form method="post" action="/pro/land/start" style="margin-top:10px">
   {% for k, val in handover.items() %}
   <input type="hidden" name="{{k}}" value="{{val}}">
   {% endfor %}
   <button type="submit" style="width:auto;padding:11px 20px">
    PROで資金の流れまで見る</button>
  </form>
 </div>
 {% endif %}

 {{ referral_block(s.address, "land") }}{{ group_bridge("land") }}
 {% if warnings %}
 <div class="card">
  <h2>データについて</h2>
  <ul>{% for w in warnings %}<li class="muted">{{w}}</li>{% endfor %}</ul>
 </div>
 {% endif %}

 <div class="foot" style="background:#f9fafb;border:1px solid var(--line);
   border-radius:10px;padding:12px 14px;margin-top:8px">
  <b>免責</b>：本サービスは公的データにもとづく<b>参考情報</b>であり、
  土地の価値・適法性・再建築可否・取引の可否を保証するものではありません。
  建てられる大きさの計算は建築基準法の条文にもとづく概算で、斜線制限や
  日影規制、地点ごとの条件は入っていません。実際の設計・契約条件・重要事項は、
  建築士や宅地建物取引士など有資格の専門家の確認を前提としてください。
  掲載データは取得時点のもので、最新性・正確性を保証しません。
 </div>
 <p class="foot" style="text-align:center;font-weight:700;color:#111;font-size:13px">
  homeindex.jp　土地を100点で採点します</p>
</div>
<div class="dock no-print" data-html2canvas-ignore>
 {% if dock.share %}
 <button onclick="saveReport()" type="button">{{ icon("image") }} 画像</button>
 <button onclick="shareReport()" type="button">{{ icon("share") }} 共有</button>
 {% endif %}
 {% if dock.cta %}<a class="pri" href="{{dock.cta}}">{{dock.cta_text}}</a>{% endif %}
</div>
<div class="wrap no-print" style="padding-top:0">
 LAND_FOOTER_PLACEHOLDER
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
<script>
async function makeReportImage(){
  const el=document.getElementById('report');
  // 畳んだ <details> の中身は描かれない。撮る前に全部開き、
  // 閉じていたものだけ元に戻す（開いていたものは開いたままにする）。
  const shut=[...el.querySelectorAll('details:not([open])')];
  shut.forEach(d=>d.open=true);
  try{
    const canvas=await html2canvas(el,{scale:2,backgroundColor:'#ffffff',useCORS:true});
    return await new Promise(res=>canvas.toBlob(res,'image/png'));
  } finally { shut.forEach(d=>d.open=false); }
}
async function saveReport(){
  const blob=await makeReportImage();
  const url=URL.createObjectURL(blob);
  const a=document.createElement('a');
  a.href=url;a.download='HOME INDEX_土地診断.png';a.click();
  URL.revokeObjectURL(url);
}
async function shareReport(){
  try{
    const blob=await makeReportImage();
    const file=new File([blob],'HOME INDEX_土地診断.png',{type:'image/png'});
    if(navigator.canShare&&navigator.canShare({files:[file]})){
      await navigator.share({files:[file],title:'HOME INDEX 土地診断',
        text:'土地を100点で採点しました。',
        url:'https://homeindex.jp/?from=share'});
    }else{
      await saveReport();
      alert('この端末は共有に未対応のため、画像を保存しました。');
    }
  }catch(e){}
}
</script>
</body></html>
"""

_RESULT_CSS = RESULT[RESULT.index("<style>") + len("<style>"):
                     RESULT.index("</style>")]
# フッターは印（LAND_FOOTER_PLACEHOLDER）で差し込む。
# 以前は "</div></body></html>" の一致で足していたが、画像保存のボタンを
# 加えて末尾の形が変わった瞬間に、一致しなくなってフッターが黙って消えた。
# タグの並びに頼らず、置き場所を自分で書いておく。
assert "LAND_FOOTER_PLACEHOLDER" in LAND_RESULT
LAND_RESULT = (LAND_RESULT
               .replace("HH_RESULT_PLACEHOLDER", HH_RESULT)
               .replace("RECENT_CARD_PLACEHOLDER", RECENT_CARD)
               .replace("PLAN_LINKS_PLACEHOLDER", _PLAN_LINKS)
               .replace("LAND_RESULT_CSS_PLACEHOLDER", _RESULT_CSS)
               .replace("FONT_LINK_PLACEHOLDER", FONT_LINK)
               .replace("BRAND_BAR", brand_bar("土地診断"))
               .replace("BRAND_LOCKUP", brand_lockup("landlock"))
               .replace("LAND_FOOTER_PLACEHOLDER", FOOTER))


def _land_example_v():
    return dict(address="", price="", area="", area_unit="m2",
                budget="", household="", condition="unknown",
                road_width="", road_type="unknown", frontage="",
                station="", bus="", coverage="", far="", use_district="",
                city="", district="", income="", down="", loan_years="35",
                land_shape="unknown", land_level="unknown", pole_length="")


def _land_form_values(f):
    v = _land_example_v()
    for k in v:
        if f.get(k) is not None:
            v[k] = f.get(k)
    return v


@app.route("/land")
def land():
    """土地診断の入力フォーム。"""
    _seen("view_land")
    return render_template_string(LAND_FORM, v=_land_example_v(),
                                  road_types=LAND_ROAD_TYPES, conditions=LAND_CONDITIONS, banner=None)


# 見本の土地。実在の住所で公的データを引くが、価格と条件は説明用の数字。
# 船橋市前原西を選んだのは、土地の成約が5年で26件あり、私道23%・
# 幅員4m未満19%と、近隣の傾向まで出せる町だから（実測）。
SAMPLE_LAND = {
    "address": "千葉県船橋市前原西6丁目",
    "price": "2100", "area": "125", "budget": "2600", "household": "4",
    "road_width": "4", "road_type": "公道", "frontage": "9",
    "station": "12", "condition": "none",
    # 住所が丁目までなので、用途地域は周り150mで混在して決められない。
    # 見本は販売図面にあたる値を入れておく（代表点の公的データの値。2026-10-19確認）
    "use_district": "第一種中高層住居専用地域", "coverage": "60", "far": "200",
    # 見本は整形地・平坦。形と高さを未確認にすると、見本の要確認が増えるだけ
    "land_shape": "regular", "land_level": "flat",
    "loan_years": "35", "income": "700", "down": "500",
    "sample": "1",
}
_SAMPLE_LAND_CACHE = {"html": None, "at": 0.0}


@app.route("/sample/land")
def sample_land():
    """見本の土地を1件、そのまま採点して見せる。

    土地を持っていない人が、採点の中身と出典の見え方を確かめる入口。
    URLで開けるのは、SNSに貼れるようにするため。
    """
    _seen("view_sample")
    now = time.time()
    if _SAMPLE_LAND_CACHE["html"] and now - _SAMPLE_LAND_CACHE["at"] < _SAMPLE_TTL:
        return _SAMPLE_LAND_CACHE["html"]
    from werkzeug.datastructures import ImmutableMultiDict
    if not _SEM.acquire(timeout=25):
        return redirect("/land")
    try:
        html_ = _run_land_diagnose(ImmutableMultiDict(SAMPLE_LAND))
    finally:
        _SEM.release()
    if isinstance(html_, str):
        _SAMPLE_LAND_CACHE.update(html=html_, at=now)
    return html_


@app.route("/land/edit", methods=["POST"])
def land_edit():
    return render_template_string(
        LAND_FORM, v=_land_form_values(request.form),
        road_types=LAND_ROAD_TYPES, conditions=LAND_CONDITIONS,
        banner="入力を読み込みました。直してから、もう一度診断してください。")


@app.route("/land_diagnose", methods=["POST"])
def land_diagnose():
    f = request.form
    if not _rate_ok(_client_ip()):
        return render_template_string(
            LAND_FORM, v=_land_form_values(f), road_types=LAND_ROAD_TYPES, conditions=LAND_CONDITIONS,
            banner=(f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"
                    "時間をおいて再度お試しください。")), 429
    if not _SEM.acquire(timeout=25):
        return render_template_string(
            LAND_FORM, v=_land_form_values(f), road_types=LAND_ROAD_TYPES, conditions=LAND_CONDITIONS,
            banner="ただいまアクセスが集中しています。"
                   "少し時間をおいて再度お試しください。"), 503
    try:
        return _run_land_diagnose(f)
    finally:
        _SEM.release()


def _valid_use_district(v):
    """選ばれた用途地域が13種類のどれかなら返す。それ以外は入力なしとみなす。"""
    from src.enrichment import USE_DISTRICT_TOKENS
    v = (v or "").strip()
    return v if v in USE_DISTRICT_TOKENS else None


def _land_subject_from(f):
    """入力から LandSubject を組み立てる。無料とPROで共有する。

    二重に書くと、片方にだけ項目を足したときに静かに食い違う。
    戻り値は (subject, 市区町村コード, 町名, エラー文言)。
    エラー文言が返ったら、呼び出し側がフォームへ戻すこと。
    """
    address = (f.get("address") or "").strip()
    city = (f.get("city") or "").strip()
    district = (f.get("district") or "").strip()
    if not city and address:
        try:
            code, _nm, dist = _resolve_city(address)
            if code:
                city = code
            if dist and not district:
                district = dist
        except Exception:
            pass

    # 広告は坪で書かれることが多い。㎡への換算を利用者にやらせていたが、
    # そこで間違えると建ぺい率・容積率の計算がまるごとずれる。
    unit = (f.get("area_unit") or "m2").strip()
    if unit not in ("m2", "tsubo"):
        unit = "m2"
    area = to_m2(to_float(f.get("area")), unit)
    if not area or area <= 0:
        return None, city, district, ("敷地面積を入力してください。"
                                      "建てられる家の大きさを計算するのに必要です。")

    road_type = (f.get("road_type") or "unknown").strip()
    if road_type not in dict(LAND_ROAD_TYPES):
        road_type = "unknown"
    condition = (f.get("condition") or "unknown").strip()
    if condition not in dict(LAND_CONDITIONS):
        condition = "unknown"
    shape = (f.get("land_shape") or "unknown").strip()
    if shape not in dict(_LAND_SHAPES):
        shape = "unknown"
    level = (f.get("land_level") or "unknown").strip()
    if level not in dict(_LAND_LEVELS):
        level = "unknown"
    pole = to_float(f.get("pole_length"))
    if pole is not None and not (0 < pole < 200):
        pole = None

    return LandSubject(
        address=address,
        price=to_yen(f.get("price")) or 0,
        land_area_m2=area,
        building_budget=to_yen(f.get("budget")),
        household_size=to_int(f.get("household")),
        building_condition=condition,
        frontage_m=to_float(f.get("frontage")),
        road_width_m=to_float(f.get("road_width")),
        road_type=road_type,
        station_walk_min=to_int(f.get("station")),
        bus_min=to_int(f.get("bus")),
        municipality_code=city or None,
        district_name=district or None,
        coverage_ratio=to_int(f.get("coverage")),
        floor_area_ratio=to_int(f.get("far")),
        use_district=_valid_use_district(f.get("use_district")),
        land_shape=shape, land_level=level,
        pole_length_m=(pole if shape == "flag" else None)), city, district, None


def _run_land_diagnose(f):
    subject, city, district, err = _land_subject_from(f)
    if err:
        _form_miss("land", "area")
        return render_template_string(
            LAND_FORM, v=_land_form_values(f), road_types=LAND_ROAD_TYPES,
            conditions=LAND_CONDITIONS, banner=err)

    loan_years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    down_yen = to_yen(f.get("down")) or 0

    res = run_land_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"),
        mock=(os.environ.get("SHINDAN_MOCK") == "1"),
        annual_income=to_yen(f.get("income")), down_payment=down_yen,
        loan_years=loan_years,
        estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))
    _bump("diag_land")
    _observe("tochi", subject, res)
    return _render_land_result(res, subject, f, down_yen, loan_years)


# 重大度は high / medium / low で持っているが、そのまま画面に出さない。
def _public_warnings(warnings):
    """画面に出してよい注記だけにする。

    パイプラインの warnings には、例外をそのまま文字列にしたものが混ざる
    （接続エラーのURLやSSLの内部メッセージ）。読む人には意味が無いうえ、
    こちらの作りが漏れる。取れなかったという事実だけを一行で伝える。
    """
    out, failed = [], False
    for w in warnings:
        if ("失敗" in w) or ("http" in w.lower()) or ("Error" in w):
            failed = True
            continue
        out.append(w)
    if failed:
        out.insert(0, "一部の公的データを取得できませんでした。"
                      "取れなかった項目は点数に入れず、情報充足度を下げています。")
    return out[:6]


# 土地の打ち合わせは坪単価で進むことが多い。㎡単価だけだと読み替えが要る。
from src.land import M2_PER_TSUBO, to_m2  # noqa: E402  1坪 = 400/121 ㎡


def _tsubo_yen(unit_m2):
    """㎡単価（円）を坪単価の万円表記に直す。"""
    if not unit_m2:
        return None
    man = unit_m2 * M2_PER_TSUBO / 10000.0
    return f"{man:.1f}万円"


def _land_position(unit, low, mid, high):
    """対象地の㎡単価が分布のどこにいるか。断定的な言葉は使わない。"""
    if unit is None or mid is None:
        return ""
    if unit < low:
        return "近隣の成約より安いほうです"
    if unit > high:
        return "近隣の成約より高いほうです"
    return "近隣の成約の真ん中あたりです"


def _matched_ctx(m):
    """条件を揃えた分布の表示用。件数を必ず添える。"""
    if not m or not m.unit_mid:
        return dict(has=False, note=(m.notes[0] if (m and m.notes) else None))
    return dict(has=True, count=m.count, pool=m.pool,
                low=f"{m.unit_low:,}円", mid=f"{m.unit_mid:,}円",
                high=f"{m.unit_high:,}円", spread=m.spread_pct,
                tlow=_tsubo_yen(m.unit_low), tmid=_tsubo_yen(m.unit_mid),
                thigh=_tsubo_yen(m.unit_high),
                applied=m.applied, dropped=m.dropped, notes=m.notes)


def _render_land_result(res, subject, f, down_yen, loan_years,
                        fin=None, pro=False, procedures=None, matched=None,
                        disclosure_points=None, hh_ctx=None):
    from src.land import tsubo, site_diagram
    from src.land_scoring import guided_area_m2, DEFAULT_HOUSEHOLD, score_cap

    d = res.diagnosis
    c = res.capacity
    mkt = res.market
    e = res.enrichment

    household = subject.household_size or DEFAULT_HOUSEHOLD
    bits = [f"敷地 {subject.land_area_m2:.0f}㎡（{tsubo(subject.land_area_m2)}坪）"]
    if e and e.use_district:
        bits.append(e.use_district)
    if subject.road_width_m:
        bits.append(f"前面道路 {subject.road_width_m}m")
    if subject.frontage_m:
        bits.append(f"間口 {subject.frontage_m}m")
    if subject.road_type != "unknown":
        bits.append(dict(LAND_ROAD_TYPES)[subject.road_type])
    if subject.building_condition == "attached":
        bits.append("建築条件付き")
    elif subject.building_condition == "none":
        bits.append("建築条件なし")
    if subject.bus_min:
        bits.append(f"駅までバス{subject.bus_min}分")
    elif subject.station_walk_min is not None:
        bits.append(f"駅徒歩{subject.station_walk_min}分")
    sctx = dict(address=subject.address, price=man(subject.price),
                condition_attached=(subject.building_condition == "attached"),
                budget=(man(subject.building_budget)
                        if subject.building_budget else None),
                household=household,
                # 4人は既定値。前提を隠さないので、既定を使ったことを書く。
                household_assumed=not subject.household_size,
                road_width=subject.road_width_m,
                specs=" ・ ".join(bits))

    cap_ctx = dict(
        coverage=c.coverage_ratio, designated_coverage=c.designated_coverage,
        coverage_relaxed=c.coverage_relaxed,
        designated_far=c.designated_far,
        effective_far=c.effective_far, road_far=c.road_far,
        far_limited_by_road=c.far_limited_by_road,
        setback_m2=c.setback_m2,
        max_total_floor_m2=c.max_total_floor_m2,
        floor_m2=(f"{c.max_total_floor_m2:.0f}" if c.max_total_floor_m2 else None),
        floor_tsubo=tsubo(c.max_total_floor_m2),
        footprint_m2=(f"{c.max_footprint_m2:.0f}" if c.max_footprint_m2 else None),
        floors=c.floors_to_use_far,
        # 建ぺい率の緩和・容積を使い切る階数・法55条の高さ制限は、
        # 計算の途中で分かったこと。数字だけ出して黙っていると、
        # なぜその数字になったのかが読む人に分からない。
        #
        # 除くのは、このカードの別の場所で枠として出しているものだけ。
        # 「セットバック」を含む行をまとめて落としていたら、測量図の実測を
        # 使ったという注記まで消えていた。落とす条件は狭く書くこと。
        notes=[n for n in c.notes
               if "セットバックで使えません" not in n
               and "前面道路" not in n],
        guided=f"{guided_area_m2(household):.0f}")
    # 縮尺を合わせた図。面積か間口が無ければ None を返し、図は描かない。
    fig = site_diagram(subject.land_area_m2, subject.frontage_m,
                       road_width_m=subject.road_width_m,
                       footprint_m2=c.max_footprint_m2,
                       setback_m2=c.setback_m2,
                       shape=subject.land_shape,
                       pole_length_m=subject.pole_length_m)

    mk = dict(count=mkt.count if mkt else 0)
    if mkt and mkt.unit_mid:
        traits = []
        if mkt.private_road_pct is not None:
            traits.append(dict(k="私道に接していた割合", v=f"{mkt.private_road_pct}%"))
        if mkt.narrow_road_pct is not None:
            traits.append(dict(k="幅員4m未満だった割合", v=f"{mkt.narrow_road_pct}%"))
        if mkt.irregular_pct is not None:
            traits.append(dict(k="不整形だった割合", v=f"{mkt.irregular_pct}%"))
        mk.update(
            has=True,
            low=f"{mkt.unit_low:,}円", mid=f"{mkt.unit_mid:,}円",
            high=f"{mkt.unit_high:,}円", spread=mkt.spread_pct,
            tlow=_tsubo_yen(mkt.unit_low), tmid=_tsubo_yen(mkt.unit_mid),
            thigh=_tsubo_yen(mkt.unit_high),
            subject_tsubo=_tsubo_yen(mkt.subject_unit),
            where=(mkt.district or "市区町村全体"),
            years=(f"（{mkt.years[0]}〜{mkt.years[-1]}年）" if mkt.years else ""),
            subject_unit=(f"{mkt.subject_unit:,}円/㎡" if mkt.subject_unit else None),
            position=_land_position(mkt.subject_unit, mkt.unit_low,
                                    mkt.unit_mid, mkt.unit_high),
            traits=traits)
    elif mkt:
        mk["note"] = (mkt.notes[0] if mkt.notes
                      else "近隣の土地取引が見つかりませんでした")
    else:
        mk["note"] = "近隣の土地取引を取得できませんでした"

    sc = score_cap(subject.road_width_m, subject.frontage_m,
                   subject.road_type,
                   (e.use_district if e else None),
                   (e.urbanization if e else None))
    capped = None
    if sc and d.total_score >= sc.limit:
        capped = dict(
            limit=sc.limit, reasons=sc.reasons,
            escape=(d.to_confirm[0] if d.to_confirm else ""))

    cats = [dict(name=x.name, points=x.points, weight=x.weight,
                 pct=int(round(x.raw * 100)), color=_catcolor(x.raw),
                 fold=False, reason=x.reason) for x in d.categories]
    dctx = dict(total=d.total_score, grade=d.grade, suff=d.data_sufficiency,
                comment=d.comment, strengths=d.strengths,
                weaknesses=d.weaknesses, confirm=d.to_confirm,
                risks=[dict(sev=r.severity, type=r.type, ev=r.evidence,
                            sevja=_SEVERITY_JA.get(r.severity, r.severity))
                       for r in d.critical_risks])
    L = res.loan
    total_yen = (subject.price or 0) + (subject.building_budget or 0)
    loan = dict(total=man(total_yen), principal=man(L.principal),
                down=man(down_yen), monthly=f"{L.monthly_payment:,}円",
                burden=L.burden_ratio)

    # 保存。戸建・マンションと同じ入口（/save）を使う。
    # 土地は property_type を持たないので、種別は LAND_KIND で決め打つ。
    save = None
    if accounts_on():
        redo = dict(kind=LAND_KIND)
        redo.update({k: (f.get(k) or "")
                     for k in _land_pro_form_values(f) if f.get(k)})
        save = {"logged_in": bool(current_user())}
        save["token"] = sign_snapshot(dict(
            kind=LAND_KIND,
            title=f"土地　{subject.address}",
            address=subject.address, price=subject.price,
            total=d.total_score, grade=d.grade,
            payload=saved.snapshot(res, subject, sctx, LAND_KIND,
                                   None, redo)))

    # 無料の結果からPROへ入力を持っていくための値。年収などを含むので
    # URLには載せず、hiddenでPOSTする（戸建・マンションと同じ作り）。
    handover = None
    if not pro:
        handover = {k: v for k, v in _land_pro_form_values(f).items()
                    if v not in (None, "", "unknown")}

    # 契約前チェック（PDF）に載せる値。PROの結果のときだけ作る。
    # 作り直すと外部APIを二度叩くので、画面に出したものを署名して持ち回す。
    land_check = None
    if pro:
        land_check = sign_snapshot(_land_check_snapshot(
            subject, d, cap_ctx, fin, procedures, disclosure_points, loan))

    circ = 2 * 3.14159265 * 58
    return render_template_string(
        LAND_RESULT, s=sctx, d=dctx, cap=cap_ctx, mk=mk,
        say=_saying(d),
        # **敷地図は畳まない。**土地診断の目玉なので、最初の画面から絵が
        # 消えると何の画面か分からなくなる。畳めるのは資金だけ。
        cats=_mark_foldable(cats, {"資金": bool(loan)}),
        dock=_dock(sample_href=("/land" if f.get("sample") else None),
                   pro=bool(pro), handover=handover),
        fig=fig,
        loan=loan, capped=capped, warnings=_public_warnings(res.warnings),
        hh=hh_ctx, pc_save=saved.FREE_LIMIT, land_check=land_check,
        fin=fin, pro=pro, handover=handover, procedures=procedures,
        matched=matched, save=save, sample=bool(f.get("sample")),
        recent=(None if pro or f.get("sample") else _recent_entry(
            "land", subject.address, subject.price,
            d.total_score, d.grade, d.categories)),
        plan_price=(price_now()[1] if billing_on() else None),
        land_preview=(None if pro else _pro_preview(res, subject, land=True)),
        disc=[dict(where=x.where, law=x.law, why=x.why)
              for x in (disclosure_points or [])],
        ring_circ=round(circ, 1),
        ring_off=round(circ * (1 - d.total_score / 100.0), 1),
        grade_color=GRADE_COLOR.get(d.grade, "#0d9488"),
        grade_comment=GRADE_COMMENT.get(d.grade, ""),
        # PROの結果から「入力を修正する」を押したら、PROのフォームへ戻す。
        # 無料のフォームへ落としていたため、日付・現地の答え・都市計画の
        # 選択がすべて消えていた。戸建とマンションは /pro/start と
        # /pro/mansion_start へ正しく戻している。
        edit=_edit_carry("/pro/land/start" if pro else "/land/edit", f,
                         _land_pro_defaults() if pro else _land_example_v()))


# ---- PRO 土地診断 ---------------------------------------------------
# 無料の土地診断に、注文住宅の資金の流れを足す。
#
# 建売とマンションは決済の日に住宅ローンが実行されて終わる。注文住宅は
# 終わらない。土地の決済が半年〜1年先行し、その間はつなぎ融資で立て替える。
# その利息を誰も先に教えてくれない。ここを出すのがPROの最初の仕事。
#
# 金額を出せない費目（地盤改良・解体・引き込み）は、名前だけ出して金額を
# 書かない。公的な統計が無いことを確かめた（docs/土地PRO_設計.md 第7章）。

LAND_PRO_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>HOME INDEX｜PRO 土地診断（注文住宅）</title>
<meta name="description" content="土地の詳細診断。つなぎ融資の利息と支払いの時系列、現地と書類の確認19項目、重要事項説明書のどこを見るかまで出します。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/pro/land">
<style>
LAND_PRO_CSS_PLACEHOLDER
 .sec{font-size:15px;margin:22px 0 2px;padding-top:14px;
   border-top:1px solid #e5e5e5}
 .unitrow{display:flex;gap:8px;align-items:stretch}
 .unitrow input{flex:1;min-width:0}
 .unitrow select{flex:0 0 5.5em}
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("pro_land") }}
 <p class="lead">建売やマンションは、決済の日に住宅ローンが実行されて
  その日に終わります。<b>注文住宅は終わりません。</b>住宅ローンは建物が
  完成しないと実行されないので、土地代金と工事の前払い金を、その間ずっと
  立て替えることになります。</p>

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}
 {% if trial_note %}<div class="banner">{{ trial_note|safe }}</div>{% endif %}

 <form class="card" method="post" action="/pro/land">
  <label>所在地 <span class="req">必須</span></label>
  <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町2-3-4" required>

  <div class="row">
   <div><label>土地の価格（万円） <span class="req">必須</span></label>
    <input name="price" value="{{v.price}}" placeholder="例）1800" required></div>
   <div><label>敷地面積 <span class="req">必須</span></label>
    <div class="unitrow">
     <input name="area" value="{{v.area}}" placeholder="例）120" required>
     <select name="area_unit" aria-label="面積の単位">
      <option value="m2" {{'selected' if v.area_unit != 'tsubo' else ''}}>㎡</option>
      <option value="tsubo" {{'selected' if v.area_unit == 'tsubo' else ''}}>坪</option>
     </select>
    </div></div>
  </div>
  <div class="row">
   <div><label>建物の本体工事費（万円）</label>
    <input name="budget" value="{{v.budget}}" placeholder="例）2500">
    <div class="hint">本体工事だけの金額。付帯・外構は下で別に聞きます</div></div>
   <div><label>世帯人数</label>
    <input name="household" value="{{v.household}}" placeholder="例）4"></div>
  </div>
  <div class="row">
   <div><label>建築条件</label>
    <select name="condition">
     {% for k, lbl in conditions %}
     <option value="{{k}}" {{'selected' if v.condition==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select></div>
   <div></div>
  </div>

  <h3 class="sec">接道</h3>
  <div class="row">
   <div><label>前面道路の幅員（m）</label>
    <input name="road_width" value="{{v.road_width}}" placeholder="例）6">
    <div class="hint">2つ以上に接しているときは、いちばん広いほう</div></div>
   <div><label>間口（m）</label>
    <input name="frontage" value="{{v.frontage}}" placeholder="例）8">
    <div class="hint">道路に接している長さ</div></div>
  </div>
  <div class="row">
   <div><label>道路の種類</label>
    <select name="road_type">
     {% for k, lbl in road_types %}
     <option value="{{k}}" {{'selected' if v.road_type==k else ''}}>{{lbl}}</option>
     {% endfor %}
    </select></div>
   <div></div>
  </div>

LAND_SHAPE_FIELDS
  <h3 class="sec">支払いの予定（つなぎ融資の計算に使います）</h3>
  <div class="hint" style="margin-bottom:8px">日付は<b>予定で構いません</b>。
   入っている分だけ計算します。分からない日は空のままにしてください
   （仮に置いたときは、結果にそう書きます）。</div>
  <div class="row">
   <div><label>土地の契約予定日</label>
    <input type="date" name="contract_date" value="{{v.contract_date}}"></div>
   <div><label>手付金（万円）</label>
    <input name="deposit" value="{{v.deposit}}" placeholder="例）100">
    <div class="hint"><b>融資の実行前に払うので、現金が要ります</b></div></div>
  </div>
  <div class="row">
   <div><label>土地の決済予定日 <span class="req">必須</span></label>
    <input type="date" name="settlement" value="{{v.settlement}}">
    <div class="hint">つなぎ融資が始まる日</div></div>
   <div><label>建物の完成（引渡し）予定日 <span class="req">必須</span></label>
    <input type="date" name="completion" value="{{v.completion}}">
    <div class="hint">住宅ローンが実行され、つなぎ融資を一括返済する日</div></div>
  </div>
  <div class="row">
   <div><label>着工予定日</label>
    <input type="date" name="start_date" value="{{v.start_date}}"></div>
   <div><label>上棟予定日</label>
    <input type="date" name="framing_date" value="{{v.framing_date}}"></div>
  </div>
  <div class="row">
   <div><label>つなぎ融資の金利（年％）</label>
    <input name="bridge_rate" value="{{v.bridge_rate}}" placeholder="例）2.8">
    <div class="hint">金融機関に聞けば分かります。住宅ローン本体より
     高いのが普通です。<b>未入力なら利息は0円として出します</b>
     （こちらで勝手に置きません）</div></div>
   <div><label>自己資金のうち、土地代金に充てる額（万円）</label>
    <input name="own_funds" value="{{v.own_funds}}" placeholder="例）300">
    <div class="hint">この分だけ、つなぎ融資の元本と利息が減ります</div></div>
  </div>
  <div class="row">
   <div><label>着工金の割合（％）</label>
    <input name="start_pct" value="{{v.start_pct}}" placeholder="例）30"></div>
   <div><label>上棟時の中間金の割合（％）</label>
    <input name="framing_pct" value="{{v.framing_pct}}" placeholder="例）30">
    <div class="hint">請負契約書に書いてあります。未入力なら
     30％・30％で計算し、そう明記します</div></div>
  </div>

  <h3 class="sec">本体工事以外のお金</h3>
  <div class="row">
   <div><label>付帯工事費（万円）</label>
    <input name="extra_work" value="{{v.extra_work}}" placeholder="例）300">
    <div class="hint">給排水の引き込み、電気、空調、解体、地盤改良など</div></div>
   <div><label>外構工事費（万円）</label>
    <input name="exterior" value="{{v.exterior}}" placeholder="例）150">
    <div class="hint">駐車場・門・塀・植栽</div></div>
  </div>
  <div class="row">
   <div><label>諸費用（万円）</label>
    <input name="other_costs" value="{{v.other_costs}}" placeholder="例）250">
    <div class="hint">登記・火災保険・ローン手数料など</div></div>
   <div></div>
  </div>

  <h3 class="sec">現地と書類</h3>
  <div class="hint" style="margin-bottom:8px">
   買ったあとに出ていくお金は、ここでほぼ決まります。
   <b>未確認のままでも診断できます</b>が、そのぶん情報充足度は上がりません。
   分からない項目は「未確認」のままにして、確認先だけ受け取ってください。<br>
   <b>金額は出しません。</b>公的な費用統計が無く、根拠のない相場を
   出さない方針のためです。</div>

  {% for title, note, keys in site_sections %}
  <h4 style="font-size:14px;margin:16px 0 2px">{{title}}</h4>
  <div class="hint" style="margin-bottom:6px">{{note}}</div>
  {% for key in keys %}
  <div class="row">
   <div><label>{{site_labels[key]}}</label>
    <select name="{{key}}">
     {% for val, lbl in site_choices[key] %}
     <option value="{{val}}" {{'selected' if v[key]==val else ''}}>{{lbl}}</option>
     {% endfor %}
    </select></div>
   <div></div>
  </div>
  {% endfor %}
  {% endfor %}

  {% for title, note, keys in rule_sections %}
  <h3 class="sec">{{title}}</h3>
  <div class="hint" style="margin-bottom:6px">{{note|safe}}</div>
  {% for key in keys %}
  <div class="row">
   <div><label>{{rule_labels[key]}}</label>
    <select name="{{key}}">
     {% for val, lbl in rule_choices[key] %}
     <option value="{{val}}" {{'selected' if v[key]==val else ''}}>{{lbl}}</option>
     {% endfor %}
    </select></div>
   <div></div>
  </div>
  {% endfor %}
  {% endfor %}

  {% for title, note, keys in legal_sections %}
  <h3 class="sec">{{title}}</h3>
  <div class="hint" style="margin-bottom:6px">{{note|safe}}</div>
  {% for key in keys %}
  <div class="row">
   <div><label>{{legal_labels[key]}}</label>
    <select name="{{key}}">
     {% for val, lbl in legal_choices[key] %}
     <option value="{{val}}" {{'selected' if v[key]==val else ''}}>{{lbl}}</option>
     {% endfor %}
    </select></div>
   <div></div>
  </div>
  {% endfor %}
  {% endfor %}
  <div class="row">
   <div><label>セットバック後の有効面積（㎡・任意）</label>
    <input name="setback_actual" value="{{v.setback_actual}}" placeholder="例）114.8">
    <div class="hint">測量図に後退後の面積が入っていれば、そちらを使います。
     未入力なら、道の中心から2m下がる前提の概算で計算します</div></div>
   <div></div>
  </div>

  <h3 class="sec">住宅ローン本体</h3>
HH_FIELDS_PLACEHOLDER
  <div class="row">
   <div><label>頭金（万円）</label>
    <input name="down" value="{{v.down}}" placeholder="例）500"></div>
  </div>
  <div class="row">
   <div><label>借入年数（年）</label>
    <input name="loan_years" value="{{v.loan_years}}" placeholder="35"></div>
   <div></div>
  </div>

  <details class="more">
   <summary>住所から自動で判定できないとき</summary>
   <div class="row">
    <div><label>市区町村コード</label>
     <input name="city" value="{{v.city}}" placeholder="住所から自動判定"></div>
    <div><label>町名</label>
     <input name="district" value="{{v.district}}" placeholder="住所から自動判定"></div>
   </div>
   <div class="row">
    <div><label>用途地域</label>
     <select name="use_district">
      <option value="">住所から自動判定</option>
      {% for u in ["第一種低層住居専用地域", "第二種低層住居専用地域", "田園住居地域",
                   "第一種中高層住居専用地域", "第二種中高層住居専用地域",
                   "第一種住居地域", "第二種住居地域", "準住居地域",
                   "近隣商業地域", "商業地域", "準工業地域", "工業地域",
                   "工業専用地域"] %}
      <option value="{{u}}" {% if v.use_district == u %}selected{% endif %}>{{u}}</option>
      {% endfor %}
     </select>
     <div class="hint">販売図面に書いてあれば選んでください。用途地域・建ぺい率・
      容積率は、入力した値を優先して計算します</div></div>
   </div>
   <div class="row">
    <div><label>指定建ぺい率（％）</label>
     <input name="coverage" value="{{v.coverage}}" placeholder="住所から自動判定"></div>
    <div><label>指定容積率（％）</label>
     <input name="far" value="{{v.far}}" placeholder="住所から自動判定"></div>
   </div>
   <div class="row">
    <div><label>最寄駅まで徒歩（分）</label>
     <input name="station" value="{{v.station}}" placeholder="例）8"></div>
    <div><label>駅までバス（分）</label>
     <input name="bus" value="{{v.bus}}" placeholder="例）12"></div>
   </div>
  </details>

  <button type="submit">PROで診断する</button>
  <div class="hint">押したあと、公的データを集めるのに10〜30秒ほどかかります。</div>
 </form>
</div></body></html>
"""

from src import land_pro_scoring as lps  # noqa: E402

LAND_PRO_FORM = (LAND_PRO_FORM
                 .replace("LAND_SHAPE_FIELDS", LAND_SHAPE_FIELDS)
                 .replace("HH_FIELDS_PLACEHOLDER", HH_FIELDS)
                 .replace("LAND_PRO_CSS_PLACEHOLDER", _FORM_CSS)
                 .replace("FONT_LINK_PLACEHOLDER", FONT_LINK)
                 .replace("BRAND_BAR", brand_bar("PRO"))
                 .replace("</div></body></html>",
                          FOOTER + "</div></body></html>"))


def _land_pro_defaults():
    v = dict(_land_example_v())
    v.update(contract_date="", deposit="", settlement="", completion="",
             start_date="", framing_date="", bridge_rate="", own_funds="",
             start_pct="", framing_pct="", extra_work="", exterior="",
             other_costs="")
    for key in lps.CHOICES:
        v[key] = lps.UNKNOWN
    for key in lps.RULE_CHOICES:
        v[key] = lps.UNKNOWN
    for key in lps.LEGAL_CHOICES:
        v[key] = lps.UNKNOWN
    v["setback_actual"] = ""
    v.update(HH_DEFAULTS)
    return v


def _land_pro_form_values(f):
    v = _land_pro_defaults()
    for k in v:
        if f.get(k) is not None:
            v[k] = f.get(k)
    return _hh_values(v)


def _land_pro_page(v, banner=None):
    return render_template_string(LAND_PRO_FORM, v=v, banner=banner,
                                  road_types=LAND_ROAD_TYPES,
                                  conditions=LAND_CONDITIONS,
                                  site_sections=lps.SECTIONS,
                                  site_choices=lps.CHOICES,
                                  site_labels=lps.LABELS,
                                  rule_sections=lps.RULE_SECTIONS,
                                  rule_choices=lps.RULE_CHOICES,
                                  rule_labels=lps.RULE_LABELS,
                                  legal_sections=lps.LEGAL_SECTIONS,
                                  legal_choices=lps.LEGAL_CHOICES,
                                  legal_labels=lps.LEGAL_LABELS)


@app.route("/pro/land/start", methods=["POST"])
def pro_land_start():
    """無料の土地診断から、入力を引き継いでPROのフォームを開く。"""
    g = _require_pro(trial=("start", "land"))
    if g is not None:
        return g
    return _land_pro_page(
        _land_pro_form_values(request.form),
        banner=(_EDIT_BANNER if request.form.get("edit") else
                "無料診断の入力を引き継ぎました。"
                "支払いの予定を入れると、つなぎ融資の利息が出ます。"))


@app.route("/pro/land", methods=["GET", "POST"])
def pro_land():
    """土地のPRO診断。課金中はPRO会員だけ。"""
    g = _require_pro(trial=(("diag", "land")
                            if request.method == "POST" else "form"))
    if g is not None:
        return g
    if request.method == "GET":
        return _land_pro_page(_land_pro_defaults())
    if not _rate_ok(_client_ip()):
        return _land_pro_page(
            _land_pro_form_values(request.form),
            f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"), 429
    if not _SEM.acquire(timeout=25):
        return _land_pro_page(_land_pro_form_values(request.form),
                              "ただいまアクセスが集中しています。"), 503
    try:
        return _run_land_pro(request.form)
    finally:
        _SEM.release()





def _run_land_pro(f):
    from src.land_finance import bridge_loan, cash_timeline, land_total
    from src.land import build_capacity
    from src.land_scoring import score_buildable, score_cap, level_refund
    from src.scoring import grade_of, highlights

    subject, city, district, err = _land_subject_from(f)
    if err:
        return _land_pro_page(_land_pro_form_values(f), err)

    loan_years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    down_yen = to_yen(f.get("down")) or 0
    res = run_land_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"),
        mock=(os.environ.get("SHINDAN_MOCK") == "1"),
        annual_income=_hh_income(f), down_payment=down_yen,
        loan_years=loan_years,
        estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))

    detail = lps.detail_from(f)
    rules = lps.rule_detail_from(f)
    legal = lps.legal_detail_from(f)

    # 角地の指定があれば建ぺい率そのものが変わる（法53条3項2号）。
    # 点を足し引きするのではなく、建てられる大きさを計算し直す。
    # 測量図の実測があれば、セットバックの概算をやめて実測で計算し直す。
    usable = to_float(f.get("setback_actual"))
    if usable and not lps.corner_designated(rules):
        e = res.enrichment
        ud = e.use_district if e else None
        res.capacity = build_capacity(
            subject.land_area_m2,
            subject.coverage_ratio or (e.coverage_ratio if e else None),
            subject.floor_area_ratio or (e.floor_area_ratio if e else None),
            use_district=ud, road_width_m=subject.road_width_m,
            frontage_m=subject.frontage_m, usable_area_m2=usable)
        for i, c in enumerate(res.diagnosis.categories):
            if c.name == "建てられる家":
                res.diagnosis.categories[i] = score_buildable(
                    res.capacity, ud, subject.household_size)
                break

    if lps.corner_designated(rules):
        e = res.enrichment
        ud = e.use_district if e else None
        res.capacity = build_capacity(
            subject.land_area_m2,
            subject.coverage_ratio or (e.coverage_ratio if e else None),
            subject.floor_area_ratio or (e.floor_area_ratio if e else None),
            use_district=ud,
            road_width_m=subject.road_width_m,
            frontage_m=subject.frontage_m,
            corner_designated=True,
            usable_area_m2=to_float(f.get("setback_actual")))
        # 建ぺい率が変わったので、素点を出し直す。都市計画の足し引きは
        # このあとの上書きでまとめてかかるので、ここではかけない。
        for i, c in enumerate(res.diagnosis.categories):
            if c.name == "建てられる家":
                res.diagnosis.categories[i] = score_buildable(
                    res.capacity, ud, subject.household_size)
                break

    own = to_yen(f.get("own_funds")) or 0
    bridge = bridge_loan(
        land_price=subject.price or 0,
        building_price=subject.building_budget or 0,
        settlement=f.get("settlement"), start=f.get("start_date"),
        framing=f.get("framing_date"), completion=f.get("completion"),
        rate_pct=to_float(f.get("bridge_rate")) or 0.0,
        own_funds=own,
        start_pct=to_int(f.get("start_pct")),
        framing_pct=to_int(f.get("framing_pct")))
    total = land_total(
        subject.price or 0, subject.building_budget or 0,
        extra_work=to_yen(f.get("extra_work")),
        exterior=to_yen(f.get("exterior")),
        other_costs=to_yen(f.get("other_costs")),
        bridge_interest=bridge.interest,
        needs=lps.cost_needs(detail))
    events = cash_timeline(
        bridge, subject.price or 0, subject.building_budget or 0,
        own_funds=own, deposit=to_yen(f.get("deposit")),
        contract_date=f.get("contract_date"), settlement=f.get("settlement"),
        completion=f.get("completion"))

    # 無料のリスク（25点）を、現地と書類の答えで上書きする。
    # 配点は変えない。戸建PROと同じで、raw を差し替えて充足度を上げる。
    d = res.diagnosis
    extra_confirm = []
    from src.household import finance_category
    hc = _hh_check(f, res.loan, household_size=subject.household_size)
    for i, c in enumerate(d.categories):
        if c.name == "資金":
            d.categories[i] = finance_category(c, hc)
        elif c.name == "リスク":
            # 高さ・傾きを無料の欄で答えていれば、PROの「道路との高低差」で
            # 同じ事実をもう一度引かない。擁壁に検査済証があれば半分戻す。
            known_level = subject.land_level not in ("unknown", None)
            c, conf = lps.score_land_site(
                c, detail, skip_adjust=(("level",) if known_level else ()))
            c = level_refund(c, subject, detail.retaining)
            extra_confirm += conf
            c, conf = lps.score_land_heritage(c, legal)
            extra_confirm += conf
            d.categories[i] = c
        elif c.name == "建てられる家":
            d.categories[i], conf = lps.score_land_rules(c, rules)
            extra_confirm += conf
        elif c.name == "接道":
            d.categories[i], conf = lps.score_land_access(
                c, legal, subject.road_type)
            extra_confirm += conf
        elif c.name == "資産性":
            d.categories[i], conf = lps.score_land_asset(c, legal)
            extra_confirm += conf
    d.to_confirm = list(d.to_confirm) + extra_confirm
    d.total_score = max(0, min(100, int(round(
        sum(c.points for c in d.categories)))))
    cap = score_cap(subject.road_width_m, subject.frontage_m,
                    subject.road_type,
                    (res.enrichment.use_district if res.enrichment else None),
                    (res.enrichment.urbanization if res.enrichment else None))
    if cap and d.total_score > cap.limit:
        d.total_score = cap.limit
    d.grade = grade_of(d.total_score)
    d.data_sufficiency = int(round(
        sum(c.sufficiency * c.weight for c in d.categories)
        / sum(c.weight for c in d.categories) * 100))
    d.strengths, d.weaknesses = highlights(d.categories)

    # 条件を揃えた分布。対象地と近い成約だけで引き直す。
    from src.land_price import analyze_matched_market
    e2 = res.enrichment
    matched = analyze_matched_market(
        res.land_txns, dict(
            road_type=subject.road_type,
            road_width_m=subject.road_width_m,
            coverage_ratio=(subject.coverage_ratio
                            or (e2.coverage_ratio if e2 else None)),
            floor_area_ratio=(subject.floor_area_ratio
                              or (e2.floor_area_ratio if e2 else None)),
            land_area_m2=subject.land_area_m2),
        subject.district_name)

    urban = res.enrichment.urbanization if res.enrichment else None
    disc = disclosure.sheet(subject, res.enrichment, "", urban, land=True)
    procedures = [x for x in (lps.farmland_procedure(legal, urban),
                              lps.heritage_notice(legal)) if x]

    _bump("pro_diag")
    return _render_land_result(res, subject, f, down_yen, loan_years,
                               fin=_land_fin_ctx(bridge, total, events),
                               pro=True, procedures=procedures,
                               matched=_matched_ctx(matched),
                               disclosure_points=disc,
                               hh_ctx=_hh_ctx(hc))


def _land_check_snapshot(subject, d, cap, fin, procedures, disc, loan):
    """土地の契約前チェックに載せる値（文字列だけ）。"""
    def esc(x):
        return html.escape(str(x), quote=False) if x is not None else ""

    cap_lines = []
    if cap.get("floor_m2"):
        cap_lines.append(f"延床の上限 {cap['floor_m2']}㎡（{cap['floor_tsubo']}坪）")
    if cap.get("footprint_m2"):
        cap_lines.append(f"建築面積の上限 {cap['footprint_m2']}㎡")
    if cap.get("coverage") or cap.get("effective_far"):
        cap_lines.append(f"建ぺい率 {cap.get('coverage') or '—'}％ ／ "
                         f"容積率 {cap.get('effective_far') or '—'}％")
    cap_lines += [esc(n) for n in (cap.get("notes") or [])]
    snap = {
        "kind": "land",
        "title": f"土地（PRO）　{subject.address}",
        "total": d.total_score, "grade": d.grade, "suff": d.data_sufficiency,
        "cats": [[c.name, c.points, c.weight, esc(c.reason)]
                 for c in d.categories],
        "risks": [[r.severity, r.type, r.status, esc(r.evidence)]
                  for r in d.critical_risks],
        "ask_title": "確認すること（仲介業者・役所に聞く）",
        "ask": [esc(x) for x in (d.to_confirm or [])][:25],
        "disc": [[x.where, x.law, esc(x.why)] for x in (disc or [])][:30],
        "contents": ("1. この土地の要点　2. 確認すること（回答を書き込む欄つき）　"
                     "3. 重要事項説明書で読む欄　4. 着工までの手続き・建てられる家・"
                     "総額・つなぎ融資・支払いの時系列、の順に並べています。"),
        "procedures": [esc(p) for p in (procedures or [])],
        "cap": cap_lines,
        "loan": {"total": loan.get("total"), "principal": loan.get("principal"),
                 "monthly": loan.get("monthly"), "burden": loan.get("burden")},
        "tk": accounts.trial_key("land", subject.address),
    }
    if fin:
        snap["money"] = {
            "total": fin.get("total"), "unknown": fin.get("unknown_count"),
            # 「—」はPDFの書体で崩れるので、言葉で書く
            "costs": [[i["name"], i["amount"] if i["known"] else "未定",
                       esc(i["basis"])] for i in fin.get("costs") or []]}
        snap["bridge"] = {
            "interest": fin.get("interest") if fin.get("has_interest") else None,
            "days": fin.get("days"), "rate": fin.get("rate"),
            "principal": fin.get("principal"),
            "draws": [[x["name"], x["date"], x["amount"], f"{x['days']}日",
                       x["interest"]] for x in fin.get("draws") or []],
            "notes": [esc(n) for n in (fin.get("assumed") or [])]
                     + [esc(n) for n in (fin.get("notes") or [])]}
        snap["events"] = [[e["date"], esc(e["name"]), e["amount"],
                           esc(e.get("source") or "")]
                          for e in fin.get("events") or []]
    return snap


@app.route("/pro/land/check.pdf", methods=["POST"])
def pro_land_check_pdf():
    """土地の契約前チェック（PDF）。値は結果画面が署名して持ち回したもの。"""
    from flask import Response
    snap = _unsign_snapshot(request.form.get("dx") or "")
    if not snap or snap.get("kind") != "land":
        return redirect("/pro/land")
    g = _require_pro(trial="dx")
    if g is not None:
        return g
    from src.report import build_land_check_pdf
    quoted = urllib.parse.quote("HOME INDEX_契約前チェック（土地）.pdf")
    return Response(build_land_check_pdf(snap), mimetype="application/pdf",
                    headers={"Content-Disposition": (
                        "attachment; filename=\"pre-contract-check-land.pdf\"; "
                        f"filename*=UTF-8''{quoted}")})


def _land_fin_ctx(bridge, total, events):
    """資金の画面に渡す値。金額の表記は man_yen に通して揃える。"""
    from src.finance import man_yen as my

    def when(d):
        return f"{d.year}年{d.month}月{d.day}日" if d else "—"

    return dict(
        rate=bridge.rate_pct, days=bridge.days,
        principal=my(bridge.principal), interest=my(bridge.interest),
        has_interest=bool(bridge.interest),
        draws=[dict(name=x.name, date=when(x.date), amount=my(x.amount),
                    days=x.days, interest=my(x.interest))
               for x in bridge.drawdowns],
        notes=bridge.notes, assumed=bridge.assumed,
        # キー名を costs にしてあるのは、Jinja で fin.items と書くと
        # 辞書の items メソッドが先に返って落ちるため。
        costs=[dict(name=i.name, amount=my(i.amount), basis=i.basis,
                    known=i.amount is not None) for i in total.items],
        total=my(total.total), unknown_count=len(total.unknown),
        events=[dict(date=when(e.date), name=e.name, amount=my(e.amount),
                     source=e.source, note=e.note) for e in events])


# ---- PRO 購入診断（たたき台・戸建）--------------------------------
# 仕様書§4-A/§4-C。ここで受けた詳細は物件スコアとリスクにだけ反映し、
# 価格推定には渡さない（§1「点数は売るが円は売らない」）。
# 認証と課金はまだ噛ませていない。外側にログイン判定を足せる形にしてある。

# 選択肢の定義から入力欄を組み立てる。20個以上あるので手書きしない。
_PRO_CHOICES = {
    "condition": [("ok", "問題なし"), ("concern", "気になる点あり"),
                  ("unknown", "未確認")],
    "equipment": [("le5", "5年以内"), ("le10", "5〜10年"),
                  ("gt10", "10年超"), ("unknown", "未確認")],
    "yesno": [("done", "実施済み"), ("none", "なし"), ("unknown", "未確認")],
    "insulation": [("high", "高い（等級4相当以上）"), ("standard", "標準"),
                   ("low", "低い"), ("unknown", "未確認")],
    "cert_yesno": [("yes", "あり"), ("no", "なし"), ("unknown", "未確認")],
    "performance": [("construction", "建設住宅性能評価あり"),
                    ("design", "設計住宅性能評価のみ"),
                    ("existing", "既存住宅性能評価あり"),
                    ("none", "なし"), ("unknown", "未確認")],
    "energy": [("zeh", "ZEH水準"), ("meets", "省エネ基準に適合"),
               ("below", "適合していない"), ("unknown", "未確認")],
    "quake_grade": [("g3", "等級3"), ("g2", "等級2"),
                    ("g1", "等級1（建築基準法と同等）"), ("unknown", "未確認")],
    "road": [("ge4", "幅員4m以上に接道"), ("lt4", "幅員4m未満"),
             ("none", "接道なし"), ("unknown", "未確認")],
    "rebuild": [("yes", "再建築可"), ("no", "再建築不可"), ("unknown", "未確認")],
    "boundary": [("fixed", "確定済み"), ("unfixed", "未確定"),
                 ("unknown", "未確認")],
    "encroach": [("none", "なし"), ("exists", "あり"), ("unknown", "未確認")],
    "employment": [("seishain", "正社員"), ("keiyaku", "契約・派遣"),
                   ("jieigyo", "自営業"), ("part", "パート・アルバイト"),
                   ("unknown", "未回答")],
}

# 各項目に、どの種別で聞くかを付ける。
#   ""        … 中古でも新築でも聞く
#   chuko     … 中古だけ。新築では答えようがない（築0年の設備の更新時期など）
#   shinchiku … 新築だけ
#
# 新築の画面から中古前提の項目を消すのは、見た目の問題だけではない。
# 答えようのない項目を分母に残すと、いくら答えても情報充足度が上がりきらない。
# 採点側の分母は src/pro_scoring.py の property_fields() が持っている。
_PRO_SECTIONS = [
    ("chuko", "建物の中の状態", "実際に見て確認できたことを選んでください。未確認のままでも診断はできますが、情報充足度は上がりません。",
     [("leak", "雨漏りの跡", "condition", ""), ("termite", "シロアリ・腐朽", "condition", ""),
      ("tilt", "床の傾き", "condition", ""), ("plumbing", "給排水の不具合", "condition", ""),
      ("foundation", "基礎のひび", "condition", "")]),
    ("chuko", "主要設備の更新時期", "給湯器は寿命が短く、10年を超えると交換費用を見込む必要があります。",
     [("water_heater", "給湯器", "equipment", ""), ("kitchen", "キッチン", "equipment", ""),
      ("bath", "浴室", "equipment", ""), ("electrical", "電気設備・分電盤", "equipment", "")]),
    ("", "性能・診断", "住宅性能評価書や認定通知書が残っていれば、売主か仲介会社に確認できます。",
     [("quake_retrofit", "耐震補強", "yesno", "chuko"),
      ("inspection", "住宅診断（インスペクション）", "yesno", "chuko"),
      ("insulation", "断熱性能", "insulation", ""),
      ("energy_saving", "省エネ基準への適合", "energy", "")]),
    ("", "公的な認定・評価", "第三者の検査や基準に裏付けられているため、自己申告の項目より重く評価します。",
     [("long_term_excellent", "長期優良住宅の認定", "cert_yesno", ""),
      ("performance_cert", "住宅性能評価書", "performance", ""),
      ("quake_grade", "耐震等級", "quake_grade", ""),
      ("defect_insurance", "既存住宅売買瑕疵保険", "cert_yesno", "chuko")]),
    ("", "敷地・法規", "再建築の可否と接道は、将来の建て替えと売却に直結します。重要事項説明書で確認できます。",
     [("road_width", "接道", "road", ""), ("rebuildable", "再建築の可否", "rebuild", ""),
      ("boundary", "隣地との境界", "boundary", ""),
      ("encroachment", "越境（塀・屋根・配管）", "encroach", "")]),
]

_PRO_RENO = [("reno_water", "水回り"), ("reno_exterior", "外壁・屋根"),
             ("reno_interior", "内装"), ("reno_pipes", "給排水管")]


def _pro_select(name, kind):
    opts = "".join(
        f'<option value="{val}" {{{{\'selected\' if v.{name}==\'{val}\' else \'\'}}}}>{label}</option>'
        for val, label in _PRO_CHOICES[kind])
    return f'<select name="{name}">{opts}</select>'


def _ptype_attr(scope: str) -> str:
    return f' data-only="{scope}"' if scope else ""


def _pro_detail_html():
    """詳細入力のHTML。種別で出し分ける印だけ付け、実際に隠すのはCSS。

    サーバー側で組み立てを分けないのは、フォームの中で種別を選び直せる
    ようにするため。隠れた項目は未回答（unknown）のまま送られるので、
    採点には効かない。
    """
    out = []
    for scope, title, note, fields in _PRO_SECTIONS:
        out.append(f'<div class="card"{_ptype_attr(scope)}>')
        out.append(f"<h2 style=\"font-size:15px;margin:0 0 6px\">{title}</h2>")
        if note:
            out.append(f'<div class="hint" style="margin-bottom:8px">{note}</div>')
        for name, label, kind, fscope in fields:
            out.append(f"<div{_ptype_attr(fscope)}><label>{label}</label>"
                       f"{_pro_select(name, kind)}</div>")
        out.append("</div>")
    # リフォーム箇所はチェックボックス。新築には無い話なので中古だけ。
    out.append('<div class="card" data-only="chuko">'
               '<h2 style="font-size:15px;margin:0 0 6px">'
               "リフォームした箇所</h2>"
               '<div class="hint" style="margin-bottom:8px">'
               "箇所ごとに評価します。無料診断は有無だけを見ています。</div>")
    for name, label in _PRO_RENO:
        out.append(f'<label style="display:flex;align-items:center;gap:8px">'
                   f'<input type="checkbox" name="{name}" value="1" '
                   f'style="width:auto" {{{{\'checked\' if v.{name} else \'\'}}}}>'
                   f"{label}</label>")
    out.append("</div>")
    return "".join(out)


# お試し（会員登録で1物件）の案内。中身は _inject_trial_note が決める。
TRIAL_JINJA = ('{% if trial_note %}<div class="banner">{{ trial_note|safe }}</div>{% endif %}')

PRO_DIAGNOSE_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>購入診断(戸建)(PRO)｜HOME INDEX</title>
<meta name="description" content="戸建の詳細診断。雨漏り・シロアリ・傾き・設備の更新時期まで答えて、仲介業者に聞くことと重要事項説明書のどこを見るかを出します。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/pro/diagnose">
<style>
MANSION_CSS_PLACEHOLDER
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("pro_buy") }}
 TRIAL_BANNER_PLACEHOLDER
 <div class="banner">
  <b>成約事例の価格帯は無料診断と同じ計算です。</b>ここで入力していただく建物の状態や
  リフォームの内容は、<b>物件評価とリスクにのみ</b>反映し、価格の推定には使いません。
 </div>

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}

 <form method="post" action="/pro/diagnose">
  <div class="card">
   <h2 style="font-size:15px;margin:0 0 6px">物件の基本情報</h2>
   <label>所在地（必須）</label>
   <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町1-2-3" required>
   <div class="row">
    <div><label>売出価格（万円・必須）</label>
     <input name="price" value="{{v.price}}" required></div>
    <div><label>築年（西暦）</label>
     <input name="byear" value="{{v.byear}}"></div>
   </div>
   <div class="row">
    <div><label>土地面積（㎡）</label><input name="land" value="{{v.land}}"></div>
    <div><label>建物面積（㎡）</label><input name="building" value="{{v.building}}"></div>
    <div><label>駅/バス停まで徒歩（分）</label>
     <input name="station" value="{{v.station}}"></div>
    <div><label>駅までバス（分）</label><input name="bus" value="{{v.bus}}">
     <div class="hint">バス便のときだけ入力</div></div>
   </div>
   <div class="row">
    <div><label>種別</label>
     <select name="ptype" id="ptype">
      <option value="chuko_kodate" {{'selected' if v.ptype!='shinchiku_kodate' else ''}}>中古戸建</option>
      <option value="shinchiku_kodate" {{'selected' if v.ptype=='shinchiku_kodate' else ''}}>新築戸建</option>
     </select>
     <div class="hint">新築を選ぶと、答えようのない項目（設備の更新時期・
      耐震補強・リフォーム箇所など）は出しません。価格の比較に使う成約事例も
      新築のものに切り替わります。</div></div>
    <div><label>構造</label>
     <select name="structure">
      {% for val, lbl in structures %}
       <option value="{{val}}" {{'selected' if v.structure==val else ''}}>{{lbl}}</option>
      {% endfor %}
     </select>
     <div class="hint">国税庁の耐用年数（木造22年・RC47年など）を目安に、
      木造を基準として築年数を換算します。</div></div>
    <div></div>
   </div>
  </div>

<div id="detail" class="{{ 'is-new' if v.ptype=='shinchiku_kodate' else 'is-old' }}">
PRO_DETAIL_PLACEHOLDER
</div>
<style>
 /* 種別で聞く項目が変わる。隠すのはCSSだけで、項目そのものは残す。
    隠れた項目は未回答（unknown）のまま送られるので採点には効かない。
    採点側の分母は src/pro_scoring.py の property_fields が持っている。 */
 #detail.is-new [data-only="chuko"]{display:none}
 #detail.is-old [data-only="shinchiku"]{display:none}
</style>
<script>
(function(){
  var sel=document.getElementById("ptype"), box=document.getElementById("detail");
  if(!sel||!box) return;
  sel.addEventListener("change",function(){
    box.className = sel.value === "shinchiku_kodate" ? "is-new" : "is-old";
  });
})();
</script>

  <div class="card">
   <h2 style="font-size:15px;margin:0 0 6px">お住まいになる方について</h2>
   <div class="hint" style="margin-bottom:8px">返済の重さと、何年住むか（出口）を見るために使います。
    借入の可否を判断するものではありません。</div>
   <div class="row">
    <div><label>年齢</label><input name="age" value="{{v.age}}" placeholder="例）38"></div>
    <div><label>世帯人数</label><input name="household_size" value="{{v.household_size}}" placeholder="例）4"></div>
    <div><label>お子さまの人数</label><input name="children" value="{{v.children}}" placeholder="例）2"></div>
   </div>
   <div class="row">
    <div><label>雇用形態</label>EMPLOYMENT_SELECT</div>
    <div><label>勤続年数</label><input name="tenure_years" value="{{v.tenure_years}}" placeholder="例）10"></div>
    <div><label>何年住む見込みか</label><input name="hold_years" value="{{v.hold_years}}" placeholder="例）20"></div>
   </div>
HH_FIELDS_PLACEHOLDER
   <div class="row">
    <div><label>頭金（万円）</label><input name="down" value="{{v.down}}" placeholder="例）300"></div>
    <div><label>手元に残す額（万円）</label><input name="reserve" value="{{v.reserve}}" placeholder="例）200"></div>
   </div>
   <div class="row">
    <div><label>他の借入の月々返済（円）</label>
     <input name="other_debt" value="{{v.other_debt}}" placeholder="例）35000">
     <div class="hint">車・教育・カードなど。返済負担率に含めます</div></div>
    <div><label>借入年数（年）</label><input name="loan_years" value="{{v.loan_years}}"></div>
   </div>
  </div>

  <button type="submit">PROで診断する</button>
 </form>
</div></body></html>
"""


def _pro_defaults_full():
    v = {"address": "", "price": "", "byear": "", "land": "", "building": "",
         "station": "", "bus": "", "ptype": "chuko_kodate",
         "age": "", "household_size": "", "children": "",
         "employment": "unknown", "tenure_years": "", "hold_years": "",
         "income": "", "down": "", "reserve": "", "other_debt": "",
         "structure": "", "loan_years": "35"}
    for _s, _t, _n, fields in _PRO_SECTIONS:
        for name, _label, _kind, _scope in fields:
            v[name] = "unknown"
    for name, _label in _PRO_RENO:
        v[name] = False
    v.update(HH_DEFAULTS)
    return v


PRO_DIAGNOSE_FORM = (PRO_DIAGNOSE_FORM
                     .replace("HH_FIELDS_PLACEHOLDER", HH_FIELDS)
                     .replace("PRO_DETAIL_PLACEHOLDER", _pro_detail_html())
                     .replace("EMPLOYMENT_SELECT",
                              _pro_select("employment", "employment"))
                     .replace("MANSION_CSS_PLACEHOLDER", _FORM_CSS)
                     .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
                     .replace("TRIAL_BANNER_PLACEHOLDER", TRIAL_BANNER + TRIAL_JINJA)
                     .replace("BRAND_BAR", brand_bar("PRO"))
                     .replace("</div></body></html>",
                              FOOTER + "</div></body></html>"))


@app.route("/pro/start", methods=["POST"])
def pro_start():
    """無料診断の結果から、入力を引き継いでPROのフォームを開く。

    年収や検討中の住所を含むため、クエリ文字列ではなくPOSTで受ける
    （URLに残さない・アクセスログに出さない）。
    """
    g = _require_pro(trial=("start", "kodate"))
    if g is not None:
        return g
    v = _pro_form_values(request.form)
    if request.form.get("edit"):
        return render_template_string(PRO_DIAGNOSE_FORM, v=v,
                                      banner=_EDIT_BANNER)
    msg = ("無料診断の入力を引き継ぎました。"
           "以下の項目に答えるほど、情報充足度が上がります。")
    if request.form.get("renovated_hint") == "1":
        msg += ("<br>無料診断では「リフォーム済み」とだけ伺っています。"
                "PROは箇所ごとに評価するので、下の<b>リフォームした箇所</b>を"
                "選び直してください。")
    return render_template_string(PRO_DIAGNOSE_FORM, v=v, banner=msg)


@app.route("/pro/diagnose", methods=["GET", "POST"])
def pro_diagnose():
    """PROの購入診断（戸建）。課金中はPRO会員だけ。"""
    g = _require_pro(trial=(("diag", "kodate")
                            if request.method == "POST" else "form"))
    if g is not None:
        return g
    if request.method == "GET":
        return render_template_string(PRO_DIAGNOSE_FORM,
                                      v=_pro_defaults_full(), banner=None)
    if not _rate_ok(_client_ip()):
        return render_template_string(
            PRO_DIAGNOSE_FORM, v=_pro_form_values(request.form),
            banner=f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"), 429
    if not _SEM.acquire(timeout=25):
        return render_template_string(
            PRO_DIAGNOSE_FORM, v=_pro_form_values(request.form),
            banner="ただいまアクセスが集中しています。"), 503
    try:
        return _run_pro_diagnose(request.form)
    finally:
        _SEM.release()


def _pro_form_values(f):
    v = _pro_defaults_full()
    for k in v:
        if isinstance(v[k], bool):
            v[k] = (f.get(k) == "1")
        elif f.get(k) is not None:
            v[k] = f.get(k)
    return _hh_values(v)


def _run_pro_diagnose(f):
    """無料の診断を普通に走らせ、その結果にPROの回答を重ねる。"""
    import datetime
    from src.models import ProDetail, BuyerProfile
    from src.pro_scoring import apply_pro, agent_questions

    address = (f.get("address") or "").strip()
    city = district = ""
    if address:
        try:
            code, _nm, dist = _resolve_city(address)
            city, district = code or "", dist or ""
        except Exception:
            pass

    # 無料診断が新築と判定した物件を、PROで中古として採点しない。
    # 種別は推定価格の比較対象（新築の成約事例だけを見るか）まで変える。
    ptype = ("shinchiku_kodate" if f.get("ptype") == "shinchiku_kodate"
             else "chuko_kodate")
    subject = SubjectProperty(
        property_type=ptype, price=to_yen(f.get("price")) or 0,
        address=address, land_area_m2=to_float(f.get("land")),
        building_area_m2=to_float(f.get("building")),
        build_year=to_int(f.get("byear")),
        station_walk_min=to_int(f.get("station")),
        bus_min=to_int(f.get("bus")),
        municipality_code=city or None, district_name=district or None,
        structure=(f.get("structure") or "").strip() or None,
        renovated=any(f.get(n) == "1" for n, _l in _PRO_RENO))

    detail = ProDetail(
        **{name: (f.get(name) or "unknown")
           for _s, _t, _n, fields in _PRO_SECTIONS
           for name, _l, _k, _sc in fields},
        **{name: (f.get(name) == "1") for name, _l in _PRO_RENO})

    buyer = BuyerProfile(
        age=to_int(f.get("age")), household_size=to_int(f.get("household_size")),
        children=to_int(f.get("children")),
        employment=(f.get("employment") or "unknown"),
        tenure_years=to_int(f.get("tenure_years")),
        other_debt_monthly=to_int(f.get("other_debt")),
        own_funds=to_yen(f.get("down")), reserve=to_yen(f.get("reserve")),
        hold_years=to_int(f.get("hold_years")))

    loan_years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    down_yen = to_yen(f.get("down")) or 0

    res = run_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"),
        mock=(os.environ.get("SHINDAN_MOCK") == "1"),
        annual_income=_hh_income(f), down_payment=down_yen,
        loan_years=loan_years,
        estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))

    # 他の借入は毎月出ていくので、返済負担率に含めて計算し直す
    if buyer.other_debt_monthly:
        from src.loan import compute_loan
        res.loan = compute_loan(subject.price, down_yen, 0.0125, loan_years,
                                _hh_income(f),
                                monthly_extra=buyer.other_debt_monthly)

    free = res.diagnosis
    # 年収が本人と配偶者に分けて入っていれば、資金の点は手取りでつける
    from src.household import with_finance
    hc = _hh_check(f, res.loan, children=buyer.children,
                   household_size=buyer.household_size,
                   employment=buyer.employment)
    res.diagnosis = apply_pro(with_finance(free, hc), detail, subject, buyer)
    questions = agent_questions(detail, subject,
                                ptype == "shinchiku_kodate")
    questions_note = ("未回答だった項目です。建物の中の状態は売主が記入する"
                      "物件状況報告書に、境界や再建築の可否は測量図と"
                      "重要事項説明書に書かれています。")

    age = (datetime.date.today().year - subject.build_year) \
        if subject.build_year else None
    bits = []
    if subject.land_area_m2:
        bits.append(f"土地 {subject.land_area_m2}㎡")
    if subject.building_area_m2:
        bits.append(f"建物 {subject.building_area_m2}㎡")
    bits.append(f"築{age}年" if age is not None else "築年不明")
    if buyer.hold_years:
        bits.append(f"居住予定 {buyer.hold_years}年")
    sctx = dict(address=subject.address,
                ptype=("新築戸建（PRO）" if ptype == "shinchiku_kodate"
                       else "中古戸建（PRO）"),
                specs=" ・ ".join(bits))
    _bump("pro_diag")
    return _render_result(res, subject, sctx, down_yen, loan_years,
                          free_diagnosis=free, questions=questions,
                          questions_note=questions_note,
                          disclosure_points=disclosure.sheet(
                              subject, res.enrichment, subject.property_type,
                              urbanization=(res.enrichment.urbanization
                                            if res.enrichment else None)),
                          finance_carry=_finance_carry(
                              subject, down_yen, loan_years,
                              _hh_income(f), hh_form=f),
                          household=_hh_ctx(hc),
                          edit=_edit_carry("/pro/start", f,
                                           list(_pro_defaults_full()) + ["edit"]))


# ---- マンションPRO 購入診断 ----------------------------------------
# 無料版が「取得できない」として未評価のまま残している管理の中身を埋める。
# 戸建PROと同じく、価格推定には渡さない。

_MPRO_CHOICES = {
    "major_repair": [("recent", "実施あり（直近10年以内）"),
                     ("old", "実施あり（10年以上前）"),
                     ("never", "未実施"), ("unknown", "未確認")],
    "long_term_plan": [("long", "あり（30年以上）"),
                       ("short", "あり（期間が短い・不明）"),
                       ("none", "なし"), ("unknown", "未確認")],
    "management_form": [("full", "全部委託"), ("partial", "一部委託"),
                        ("self", "自主管理"), ("unknown", "未確認")],
    "manager_style": [("live_in", "常駐"), ("daily", "日勤"),
                      ("rounds", "巡回"), ("none", "なし"),
                      ("unknown", "未確認")],
    "arrears": [("none", "なし"), ("few", "少数あり"), ("many", "多い"),
                ("unknown", "未確認")],
    "reserve_increase": [("planned", "計画的な値上げ予定あり"),
                         ("steep", "急な値上げ予定あり"),
                         ("none", "予定なし"), ("unknown", "未確認")],
    "management_cert": [("certified", "認定あり"), ("applying", "申請中"),
                        ("none", "なし"), ("unknown", "未確認")],
    "common_area": [("good", "良好"), ("normal", "普通"),
                    ("concern", "気になる点あり"), ("unknown", "未確認")],
    "condition": [("ok", "問題なし"), ("concern", "気になる点あり"),
                  ("unknown", "未確認")],
    "equipment": [("le5", "5年以内"), ("le10", "5〜10年"),
                  ("gt10", "10年超"), ("unknown", "未確認")],
    "land_right": [("ownership", "所有権"), ("leasehold", "借地権"),
                   ("unknown", "未確認")],
    "quake_diagnosis": [("ok", "実施済み・問題なし"),
                        ("done", "実施済み・補強済み"),
                        ("need", "実施済み・要補強"),
                        ("never", "未実施"), ("unknown", "未確認")],
    "performance": [("construction", "建設住宅性能評価あり"),
                    ("design", "設計住宅性能評価のみ"),
                    ("existing", "既存住宅性能評価あり"),
                    ("none", "なし"), ("unknown", "未確認")],
    "cert_yesno": [("yes", "あり"), ("no", "なし"), ("unknown", "未確認")],
}

# 検討段階の買主が「いま答えられるか」で並べる。マンションの管理の中身は
# 重要事項調査報告書を見ないと分からないものが多く、それは売主か仲介業者が
# 契約前に取得するもので、内見の段階では手元に無いのが普通。だから答えられる
# ものから順に置き、答えられない項目は結果画面で質問文に変える。
_MPRO_SECTIONS = [
    ("① 手元の資料と、見てきた印象で答えられること",
     "物件ページや販売図面を見ながら、または内見で見た印象で選んでください。ここまで答えれば診断できます。",
     [("management_form", "管理形態", "management_form"),
      ("manager_style", "管理員の勤務", "manager_style"),
      ("common_area", "共用部の管理状態", "common_area"),
      ("land_right", "敷地の権利", "land_right"),
      ("plumbing", "専有部：給排水の不具合", "condition"),
      ("sash", "専有部：サッシ・建具の不具合", "condition"),
      ("mold", "専有部：結露・カビ", "condition"),
      ("tilt", "専有部：床の傾き", "condition"),
      ("water_heater", "設備：給湯器の更新", "equipment"),
      ("kitchen", "設備：キッチンの更新", "equipment"),
      ("bath", "設備：浴室の更新", "equipment")]),
    ("② 聞けば教えてもらえること",
     "いま分からなくても大丈夫です。「未確認」のまま進めると、最後にそのまま送れる質問文をまとめます。",
     [("major_repair", "大規模修繕の実施", "major_repair"),
      ("long_term_plan", "長期修繕計画", "long_term_plan"),
      ("reserve_increase", "修繕積立金の値上げ予定", "reserve_increase"),
      ("management_cert", "管理計画認定・管理適正評価", "management_cert"),
      ("quake_diagnosis", "耐震診断", "quake_diagnosis"),
      ("performance_cert", "住宅性能評価書", "performance"),
      ("defect_insurance", "既存住宅売買瑕疵保険", "cert_yesno")]),
    ("③ 契約前に受け取る書類で分かること",
     "重要事項調査報告書に書かれています。この段階で分からないのが普通なので、「未確認」のままで構いません。",
     [("arrears", "管理費等の滞納", "arrears")]),
]

_MPRO_RENO = [("reno_water", "水回り"), ("reno_interior", "内装"),
              ("reno_pipes", "給排水管")]


def _mpro_select(name, kind):
    opts = "".join(
        f'<option value="{val}" {{{{\'selected\' if v.{name}==\'{val}\' else \'\'}}}}>{label}</option>'
        for val, label in _MPRO_CHOICES[kind])
    return f'<select name="{name}">{opts}</select>'


def _mpro_detail_html():
    out = []
    for title, note, fields in _MPRO_SECTIONS:
        out.append('<div class="card">')
        out.append(f'<h2 style="font-size:15px;margin:0 0 6px">{title}</h2>')
        if note:
            out.append(f'<div class="hint" style="margin-bottom:8px">{note}</div>')
        for name, label, kind in fields:
            out.append(f"<label>{label}</label>{_mpro_select(name, kind)}")
        out.append("</div>")
    out.append('<div class="card"><h2 style="font-size:15px;margin:0 0 6px">'
               "リフォームした箇所</h2>")
    for name, label in _MPRO_RENO:
        out.append(f'<label style="display:flex;align-items:center;gap:8px">'
                   f'<input type="checkbox" name="{name}" value="1" '
                   f'style="width:auto" {{{{\'checked\' if v.{name} else \'\'}}}}>'
                   f"{label}</label>")
    out.append("</div>")
    return "".join(out)


MANSION_PRO_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>購入診断(マンション)(PRO)｜HOME INDEX</title>
<meta name="description" content="マンションの詳細診断。修繕積立金の残高と修繕履歴、管理の状態まで答えて、仲介業者に聞くことと重要事項説明書のどこを見るかを出します。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/pro/mansion">
<style>
MANSION_CSS_PLACEHOLDER
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("pro_mansion") }}
 TRIAL_BANNER_PLACEHOLDER
 <div class="banner">
  <b>成約事例の価格帯は無料診断と同じ計算です。</b>ここで入力していただく内容は、
  <b>管理・資産性・リスクにのみ</b>反映し、価格の推定には使いません。
 </div>

 {% if banner %}<div class="banner">{{banner|safe}}</div>{% endif %}

 <form method="post" action="/pro/mansion">
  <div class="card">
   <h2 style="font-size:15px;margin:0 0 6px">物件の基本情報</h2>
   <label>所在地（必須）</label>
   <input name="address" value="{{v.address}}" placeholder="例）〇〇県〇〇市〇〇町2-3-4" required>
   <label>マンション名</label>
   <input name="name" value="{{v.name}}" placeholder="例）〇〇マンション">
   <div class="row">
    <div><label>売出価格（万円・必須）</label>
     <input name="price" value="{{v.price}}" required></div>
    <div><label>専有面積（㎡・必須）</label>
     <input name="area" value="{{v.area}}" required></div>
   </div>
   <div class="row">
    <div><label>築年（西暦）</label><input name="byear" value="{{v.byear}}"></div>
    <div><label>駅/バス停まで徒歩（分）</label>
     <input name="station" value="{{v.station}}"></div>
    <div><label>駅までバス（分）</label><input name="bus" value="{{v.bus}}">
     <div class="hint">バス便のときだけ入力</div></div>
   </div>
   <div class="row">
    <div><label>所在階</label><input name="floor" value="{{v.floor}}"></div>
    <div><label>総階数</label><input name="total_floors" value="{{v.total_floors}}"></div>
    <div><label>向き</label>
     <select name="direction">
      {% for d in directions %}
      <option value="{{d}}" {{'selected' if v.direction==d else ''}}>{{d}}</option>
      {% endfor %}
     </select></div>
   </div>
   <div class="row">
    <div><label>管理費（円／月）</label><input name="mfee" value="{{v.mfee}}"></div>
    <div><label>修繕積立金（円／月）</label><input name="rfund" value="{{v.rfund}}"></div>
   </div>
  </div>

MPRO_DETAIL_PLACEHOLDER

  <div class="card">
   <h2 style="font-size:15px;margin:0 0 6px">お住まいになる方について</h2>
HH_FIELDS_PLACEHOLDER
   <div class="row">
    <div><label>頭金（万円）</label><input name="down" value="{{v.down}}"></div>
    <div><label>借入年数（年）</label><input name="loan_years" value="{{v.loan_years}}"></div>
   </div>
   <div class="row">
    <div><label>他の借入の月々返済（円）</label>
     <input name="other_debt" value="{{v.other_debt}}" placeholder="例）35000">
     <div class="hint">管理費・修繕積立金とあわせて返済負担率に含めます</div></div>
    <div><label>何年住む見込みか</label><input name="hold_years" value="{{v.hold_years}}"></div>
   </div>
  </div>

  <button type="submit">PROで診断する</button>
 </form>
</div></body></html>
"""


def _mpro_defaults():
    v = {"address": "", "name": "", "price": "", "area": "", "byear": "",
         "station": "", "bus": "", "floor": "", "total_floors": "",
         "direction": "不明",
         "mfee": "", "rfund": "",
         "income": "", "down": "", "loan_years": "35", "other_debt": "",
         "hold_years": ""}
    for _t, _n, fields in _MPRO_SECTIONS:
        for name, _label, _kind in fields:
            v[name] = "unknown"
    for name, _label in _MPRO_RENO:
        v[name] = False
    v.update(HH_DEFAULTS)
    return v


MANSION_PRO_FORM = (MANSION_PRO_FORM
                    .replace("HH_FIELDS_PLACEHOLDER", HH_FIELDS)
                    .replace("MPRO_DETAIL_PLACEHOLDER", _mpro_detail_html())
                    .replace("MANSION_CSS_PLACEHOLDER", _FORM_CSS)
                    .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
                    .replace("TRIAL_BANNER_PLACEHOLDER", TRIAL_BANNER + TRIAL_JINJA)
                    .replace("BRAND_BAR", brand_bar("PRO"))
                    .replace("</div></body></html>",
                             FOOTER + "</div></body></html>"))


def _mpro_form_values(f):
    v = _mpro_defaults()
    for k in v:
        if isinstance(v[k], bool):
            v[k] = (f.get(k) == "1")
        elif f.get(k) is not None:
            v[k] = f.get(k)
    return _hh_values(v)


@app.route("/pro/mansion_start", methods=["POST"])
def pro_mansion_start():
    """無料のマンション診断から、入力を引き継いでPROのフォームを開く。"""
    g = _require_pro(trial=("start", "mansion"))
    if g is not None:
        return g
    return render_template_string(
        MANSION_PRO_FORM, v=_mpro_form_values(request.form),
        directions=DIRECTIONS,
        banner=(_EDIT_BANNER if request.form.get("edit") else
                "無料診断の入力を引き継ぎました。"
                "管理の中身に答えるほど、情報充足度が上がります。"))


@app.route("/pro/mansion", methods=["GET", "POST"])
def pro_mansion():
    """マンションのPRO診断。課金中はPRO会員だけ。"""
    g = _require_pro(trial=(("diag", "mansion")
                            if request.method == "POST" else "form"))
    if g is not None:
        return g
    if request.method == "GET":
        return render_template_string(MANSION_PRO_FORM, v=_mpro_defaults(),
                                      directions=DIRECTIONS, banner=None)
    if not _rate_ok(_client_ip()):
        return render_template_string(
            MANSION_PRO_FORM, v=_mpro_form_values(request.form),
            directions=DIRECTIONS,
            banner=f"本日の診断回数の上限（{_RATE_LIMIT}回）に達しました。"), 429
    if not _SEM.acquire(timeout=25):
        return render_template_string(
            MANSION_PRO_FORM, v=_mpro_form_values(request.form),
            directions=DIRECTIONS,
            banner="ただいまアクセスが集中しています。"), 503
    try:
        return _run_mansion_pro(request.form)
    finally:
        _SEM.release()


def _run_mansion_pro(f):
    import datetime
    from src.models import MansionProDetail, BuyerProfile
    from src.mansion_pro_scoring import apply_pro_mansion, agent_questions

    address = (f.get("address") or "").strip()
    city = district = ""
    if address:
        try:
            code, _nm, dist = _resolve_city(address)
            city, district = code or "", dist or ""
        except Exception:
            pass

    area = to_float(f.get("area"))
    if not area or area <= 0:
        return render_template_string(
            MANSION_PRO_FORM, v=_mpro_form_values(f), directions=DIRECTIONS,
            banner="専有面積を入力してください。㎡単価で比較するため必須です。")

    subject = MansionSubject(
        address=address, name=(f.get("name") or "").strip() or None,
        price=to_yen(f.get("price")) or 0, build_year=to_int(f.get("byear")),
        station_walk_min=to_int(f.get("station")), bus_min=to_int(f.get("bus")),
        exclusive_area_m2=area,
        floor=to_int(f.get("floor")), total_floors=to_int(f.get("total_floors")),
        direction=(f.get("direction") or "不明").strip(),
        municipality_code=city or None, district_name=district or None,
        management_fee=to_int(f.get("mfee")), repair_fund=to_int(f.get("rfund")),
        renovated=any(f.get(n) == "1" for n, _l in _MPRO_RENO))

    detail = MansionProDetail(
        **{name: (f.get(name) or "unknown")
           for _t, _n, fields in _MPRO_SECTIONS for name, _l, _k in fields},
        **{name: (f.get(name) == "1") for name, _l in _MPRO_RENO})

    buyer = BuyerProfile(other_debt_monthly=to_int(f.get("other_debt")),
                         hold_years=to_int(f.get("hold_years")),
                         own_funds=to_yen(f.get("down")))

    loan_years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    down_yen = to_yen(f.get("down")) or 0

    res = run_mansion_pipeline(
        subject, reinfolib_key=os.environ.get("REINFOLIB_KEY"),
        google_key=os.environ.get("GOOGLE_KEY"),
        mock=(os.environ.get("SHINDAN_MOCK") == "1"),
        annual_income=_hh_income(f), down_payment=down_yen,
        loan_years=loan_years, estat_appid=os.environ.get("ESTAT_APPID"),
        estat_table=os.environ.get("ESTAT_TABLE", "0000020201"))

    # 他の借入も毎月出ていくので、管理費・修繕積立金と合わせて負担率に入れる
    if buyer.other_debt_monthly:
        from src.loan import compute_loan
        extra = ((subject.management_fee or 0) + (subject.repair_fund or 0)
                 + buyer.other_debt_monthly)
        res.loan = compute_loan(subject.price, down_yen, 0.0125, loan_years,
                                _hh_income(f), monthly_extra=extra)

    free = res.diagnosis
    from src.household import with_finance
    hc = _hh_check(f, res.loan)
    res.diagnosis = apply_pro_mansion(with_finance(free, hc), detail,
                                      subject, buyer)
    questions = agent_questions(detail, subject)
    questions_note = ("未回答だった項目です。管理の中身は、契約前に売主か"
                      "仲介業者が用意する重要事項調査報告書と、"
                      "総会議事録に書かれています。")

    age = (datetime.date.today().year - subject.build_year) \
        if subject.build_year else None
    bits = [f"専有 {area}㎡"]
    if subject.floor:
        bits.append(f"{subject.floor}階" + (f"/{subject.total_floors}階"
                                            if subject.total_floors else ""))
    bits.append(f"築{age}年" if age is not None else "築年不明")
    sctx = dict(address=(f"{subject.address}　{subject.name}"
                         if subject.name else subject.address),
                ptype="中古マンション（PRO）", specs=" ・ ".join(bits))
    _bump("pro_diag")
    return _render_result(res, subject, sctx, down_yen, loan_years,
                          free_diagnosis=free, questions=questions,
                          questions_note=questions_note,
                          disclosure_points=disclosure.sheet(
                              subject, res.enrichment, subject.property_type,
                              urbanization=(res.enrichment.urbanization
                                            if res.enrichment else None)),
                          finance_carry=_finance_carry(
                              subject, down_yen, loan_years,
                              _hh_income(f), hh_form=f),
                          household=_hh_ctx(hc),
                          edit=_edit_carry("/pro/mansion_start", f,
                                           list(_mpro_defaults()) + ["edit"]))


# ---- アカウント（ログイン・保存・比較・プラン） ----------------------
# DATABASE_URL が未設定のときは、この一連のルートは登録するが中身を出さない
# （accounts_on() が False なら案内だけ返す）。診断そのものは今までどおり動く。

_ACCOUNT_CSS = """
/* プランの画面：PROで出てくるもの。左に動詞、右に中身。 */
table.give{width:100%;border-collapse:collapse;font-size:14px;line-height:1.8}
table.give th{width:4.6em;text-align:left;vertical-align:top;padding:10px 8px 10px 0;white-space:nowrap;border-bottom:1px solid #eef0f3}
table.give td{padding:10px 0;border-bottom:1px solid #eef0f3}

 .lead{color:var(--sub);font-size:14px;line-height:1.9;margin:0 0 14px}
 .btn{display:inline-block;padding:13px 20px;background:#111;color:#fff;
   border:0;border-radius:999px;font-weight:700;font-size:15px;cursor:pointer;
   text-decoration:none;font-family:inherit}
 .btn.ghost{background:#eef2f7;color:#111}
 /* inline-block なので、横に並ぶときは文字間の余白で離れるが、折り返すと
    縦の隙間がゼロになり2つのボタンがくっついて見える。押し間違いのもと。 */
 .btn{margin-bottom:10px}
 .btn.sm{padding:8px 14px;font-size:13px;border-radius:999px}
 .btn:disabled{opacity:.45;cursor:default}
 input[type=email]{width:100%;padding:13px;border:1px solid #d1d5db;
   border-radius:10px;font-size:16px;font-family:inherit}
 .note{background:#fafbfc;border:1px solid var(--line);border-radius:14px;
   padding:13px 15px;font-size:14px;line-height:1.85;color:#374151}
 .warn{background:#fff7ed;border-color:#fed7aa;color:#9a3412}
 .ok{background:#ecfdf5;border-color:#a7f3d0;color:#065f46}
 .plan-badge{display:inline-block;border-radius:999px;padding:3px 10px;
   font-size:12px;font-weight:700;background:#eef2f7;color:#374151}
 .plan-badge.is-pro{background:#111;color:#fff}
 .items{list-style:none;padding:0;margin:12px 0 0}
 .items li{border-top:1px solid #f0f2f5;padding:14px 0;display:flex;
   gap:12px;align-items:flex-start}
 .items li:first-child{border-top:0}
 .items .pick{margin-top:3px;width:18px;height:18px;flex:0 0 auto}
 .items .body{flex:1;min-width:0}
 .items .ttl{font-size:15px;font-weight:700;line-height:1.5;
   word-break:break-word}
 .items .meta{font-size:13px;color:var(--sub);margin-top:4px}
 .items .sc{font-size:20px;font-weight:500;white-space:nowrap;margin-left:6px;
   font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
 .tablewrap{overflow-x:auto;-webkit-overflow-scrolling:touch;margin-top:10px}
 table.cmp{border-collapse:collapse;font-size:14px;min-width:100%}
 table.cmp th,table.cmp td{border-bottom:1px solid #f0f2f5;padding:10px 11px;
   text-align:left;white-space:nowrap;letter-spacing:0}
 table.cmp thead th{font-size:13px;color:#111;border-bottom:2px solid #111;
   vertical-align:bottom}
 table.cmp thead th span{display:block;font-weight:400;font-size:11px;
   color:#5f6773;margin-top:2px}
 table.cmp th.rowlbl{color:#5f6773;font-weight:600;position:sticky;left:0;
   background:#fff}
 table.cmp td.best{background:#ecfdf5;font-weight:700}
 table.cmp td.best::after{content:" ◎";color:#059669;font-size:11px}
 table.cmp tr.sect th{background:#f8fafc;color:#111;font-size:12px}
 /* スマホでは表を積む。横スクロールだと比べたい2列を同時に見られず、
    比較表の意味が無くなるため。DOMは共通でCSSだけ切り替える。 */
 @media (max-width:600px){
  .tablewrap{overflow:visible}
  table.cmp{display:block; min-width:0}
  table.cmp thead{display:none}
  table.cmp tbody{display:block}
  /* 列数は --n（保存件数、最大3）で決める。auto-fit にすると3件目が
     折り返して横に並ばず、比べられなくなる。 */
  table.cmp tr{display:grid; gap:7px; padding:12px 0;
    grid-template-columns:repeat(var(--n,2),minmax(0,1fr));
    border-bottom:1px solid #e5e7eb}
  table.cmp th.rowlbl{grid-column:1/-1; display:block; position:static;
    background:none; border:0; padding:0; white-space:normal; font-size:13px}
  table.cmp td{display:block; border:0; padding:7px 9px; white-space:normal;
    background:#f8fafc; border-radius:9px; font-size:14px; font-weight:700;
    overflow-wrap:anywhere}
  /* どの物件の値かを、セル自身に持たせる（見出し行を隠すため） */
  table.cmp td::before{content:attr(data-name); display:block; font-size:11px;
    color:#5f6773; font-weight:400; margin-bottom:3px;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap}
  /* この grid は比較表（2〜3件を横に並べる）のためのもの。値が1つ
     しかない表（特商法の確認画面、保存した診断の詳細）まで2列に割られ、
     本文が画面の半分に押し込められていた。1つしか無いなら全幅を使う。 */
  table.cmp td:only-of-type{grid-column:1/-1}
  /* data-name が無い表では ::before が空のまま高さだけ作っていた */
  table.cmp td:not([data-name])::before{display:none}
  table.cmp td.best{background:#ecfdf5; box-shadow:inset 0 0 0 1.5px #a7f3d0}
  table.cmp tr.sect{display:block; padding:16px 0 2px; border-bottom:0}
  table.cmp tr.sect th{background:none; padding:0}
  table.cmp tr.sect th:not(.rowlbl){display:none}
 }

 /* 保存した診断の詳細 */
 .sc-big{display:flex;align-items:baseline;gap:10px;margin:2px 0 4px}
 .sc-big b{font-size:44px;font-weight:500;line-height:1;
   font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
 .sc-big .g{font-size:22px;font-weight:700;
   font-family:Jost,"Century Gothic",Futura,sans-serif}
 .bars{margin-top:8px}
 .bars .b{margin:11px 0}
 .bars .top{display:flex;justify-content:space-between;gap:10px;
   font-size:15px;font-weight:500;align-items:baseline}
 .bars .top b{font-family:"IBM Plex Mono",ui-monospace,monospace;font-size:13px}
 .bars .top b{font-weight:700}
 .bars .track{height:6px;background:#eaeef3;border-radius:999px;
   overflow:hidden;margin:8px 0 6px}
 .bars .fill{display:block;height:100%}
 .bars .why{font-size:14px;color:var(--sub);line-height:1.75}
 .memo textarea{width:100%;min-height:110px;padding:12px;font-size:15px;
   border:1px solid #d1d5db;border-radius:10px;font-family:inherit;
   line-height:1.8;resize:vertical}
 .memo-read{white-space:pre-wrap;font-size:14px;line-height:1.9;
   background:#fafbfc;border:1px solid var(--line);border-radius:14px;
   padding:13px 15px}
 .items .memo-tag{font-size:12px;color:#5f6773;margin-top:5px;
   display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

 .selbar{position:sticky;bottom:0;background:#fff;border-top:1px solid var(--line);
   padding:12px 0;margin-top:6px;display:flex;gap:10px;align-items:center}
 .selbar .n{font-size:13px;color:#5f6773}
"""


_PRO_LOCKED_BODY = """
<div class="card">
 <h1>PROプランの機能です</h1>
 <p class="lead">この画面は、PROプランをご利用中の方にお使いいただけます。</p>
 <p>無料の購入診断は、そのままお使いいただけます。
  PROは、無料診断が「未確認」として点数に入れていない項目を、
  ご自身の回答で埋めて診断し直すためのものです。</p>
 <p>答えられなかった項目は<b>「仲介業者に聞くこと」</b>の一覧になり、
  あわせて<b>「重要事項説明書の、どこを見るか」</b>が、根拠の条文つきで出ます。
  諸費用・金利・繰上返済・住宅ローン控除まで含めた資金計画と、
  これらをまとめたPDFもご利用いただけます。</p>
 <p style="margin-top:14px">
  <a class="btn" href="/plan">プランを見る</a>
  <a class="btn ghost" href="/buy">無料で診断する</a></p>
</div>
"""


_PRO_GATE = """
<div class="card">
 <h1>ここから先はPROです</h1>
 <p class="lead">{{ intro }}</p>
 <div class="note" style="margin:14px 0">
  <b>PRO　{{ price_label }}</b><br>
  <span class="sub">お支払いの完了から90日間使えます。1回払いで、
   自動更新はありません。</span>
 </div>
 <p>PROでできること</p>
 <ul>
  <li>無料診断が「未確認」として点数に入れていない項目を、ご自身の回答で埋めて
   診断し直す</li>
  <li>答えられなかった項目が<b>「仲介業者に聞くこと」</b>の一覧になる</li>
  <li><b>「重要事項説明書の、どこを見るか」</b>が、根拠の条文つきで出る</li>
  <li>重要事項説明の日に持っていく<b>「契約前チェック」（PDF）</b>。聞くことの
   回答欄、重要事項説明書で読む欄、諸費用まで含めた資金計画を1冊に</li>
 </ul>
 <p><a href="/sample/finance.pdf">契約前チェックの見本（PDF）</a>で、中身をそのまま見られます。
  <a href="/plan">無料とPROのちがい</a>も先にご覧いただけます。</p>

 {% if fields %}
 <div class="note warn" style="margin-top:14px">
  <b>入力した内容はこの画面に残しています。</b>{{ login_note }}
 </div>
 {% endif %}

 <p style="margin-top:16px">
  {% if not logged_in %}
  <a class="btn" href="/login" target="_blank" rel="noopener">会員登録して1物件を無料で試す（別のタブ）</a>
  {% endif %}
  <a class="btn{% if not logged_in %} ghost{% endif %}" href="/plan/confirm">PROに申し込む</a>
  <a class="btn ghost" href="/plan">料金を見る</a>
 </p>

 {% if fields %}
 <form method="post" action="{{ action }}" style="margin-top:10px">
  {% for k, v in fields %}<input type="hidden" name="{{k}}" value="{{v}}">{% endfor %}
  <button class="btn" type="submit" style="width:auto">{{ retry_label }}</button>
 </form>
 {% endif %}
</div>
"""


def _pro_gate(trial_used: bool = False):
    """PROの入口で止めるときの画面。押す前に入れた内容を捨てない。

    ここは長らく redirect("/login") だった。ところが結果画面からPROへ進む
    ボタンはPOSTで、住所・価格・築年・面積・年収など13項目を hidden で
    運んでいる。302を返した時点でPOSTの中身は消え、ログインしても戻る先も
    無いので、診断のやり直しになっていた。

    保存ボタンと同じ形にする。ログインは別タブで開き、この画面は残す。
    戻ってもう一度押せば、運んできた内容がそのまま次へ行く。

    あわせて、押す前に分からなかったこと（料金・ログインが要ること・
    何が手に入るか）を、ここで先に見せる。
    """
    logged_in = bool(current_user())
    fields = [(k, v) for k, v in request.form.items()]         if request.method == "POST" else []
    # 2026-10-23。会員登録で1物件だけ無料で試せるようにし、申込みには
    # ログインを要らなくした（メールは決済の画面で入れてもらう）。
    if not logged_in:
        intro = ("この続きはPROプランでご覧いただけます。会員登録（メール"
                 "アドレスだけ）をすると、1物件だけ無料で試せます。"
                 "お申し込みには、ログインは要りません。")
    elif trial_used:
        intro = ("無料のお試しは、すでに別の物件で使いました。同じ物件"
                 "（同じ住所）なら、何度でも診断し直せます。ほかの物件を"
                 "PROで見るには、お申し込みが必要です。")
    else:
        intro = ("この続きはPROプランでご覧いただけます。無料のお試し"
                 "（1物件）は、物件の詳細診断から始められます。")
    body = render_template_string(
        _PRO_GATE, price_label=price_now()[1], fields=fields,
        logged_in=logged_in, action=request.path,
        retry_label="ログインしたら、ここをもう一度押す",
        login_note=("" if logged_in else
                    "会員登録とログインは別のタブで開きます。この画面は"
                    "そのまま残るので、ログインしたあと戻って下のボタンを"
                    "もう一度押すと、お試しとして続きが開きます。"),
        intro=intro)
    return _account_page("PROプラン", body, chip="PRO")


def _require_pro(trial=None):
    """PROの画面を開いてよいか。開いてよければ None。

    試験公開のあいだは誰でも使えた（料金をいただいていなかったため）。
    課金を始めた以上、同じものを無料で配り続けると、払う理由が無くなる。
    ここを塞がないと、プラン画面だけが有料で中身は全部開いたままになる。

    入口で止める。フォームは見せて結果だけ隠す作りにはしない。
    入力し終えてから「お金を払え」と言うのは、こちらの都合で相手の
    時間を使わせる形になる。
    """
    if not billing_on():
        return None
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    u = current_user()
    if accounts.is_pro(u):
        return None
    # お試し（会員登録で1物件）。trial はその場面：
    #   "form"        … 空の入力画面を開く。お試しが未使用のときだけ
    #   ("start", 種別) … 無料の結果から入力を引き継いで開く。未使用か、
    #                    お試しの物件（種別と住所が同じ）なら開ける
    #   ("diag", 種別) … 診断する。未使用ならこの物件で使い、使用済みなら
    #                    同じ物件（種別と住所が同じ）のときだけ通す
    #   "dx"          … 契約前チェック・資金計画。診断から持ち回した物件が
    #                    お試しの物件のときだけ通す
    if trial and u and _trial_allows(u, trial):
        return None
    # ここに来た人は、PROを開こうとして壁に当たった人。診断からPROへ
    # 進もうとした回数そのものなので、導線が効いているかはこれで読める。
    _did("pro_cta")
    return _pro_gate(trial_used=bool(u) and not accounts.trial_unused(u))


def _trial_allows(u, trial) -> bool:
    # 使い切った人に空のフォームを見せない。入力し終えてから止めると、
    # こちらの都合で相手の時間を使わせることになる（_require_pro の方針）。
    if trial == "form":
        return accounts.trial_unused(u)
    if isinstance(trial, tuple) and trial and trial[0] == "start":
        key = accounts.trial_key(trial[1], request.form.get("address"))
        return accounts.trial_unused(u) or (bool(key)
                                            and key == u.get("trial_key"))
    if trial == "dx":
        # 無料の結果から「契約前チェックを作る」を押したときも、お試しを
        # その物件で始められる（物件は、結果画面が署名して持ち回した指紋で決まる）
        snap = _unsign_snapshot(request.form.get("dx") or "") or {}
        tk = snap.get("tk")
        if not tk:
            return False
        if tk == u.get("trial_key"):
            return True
        if accounts.trial_unused(u) and accounts.use_trial(u["id"], tk):
            _bump("trial_start")
            return True
        return False
    if isinstance(trial, tuple) and trial and trial[0] == "diag":
        key = accounts.trial_key(trial[1], request.form.get("address"))
        if not key:
            return False
        if u.get("trial_key") == key:
            return True
        if accounts.trial_unused(u) and accounts.use_trial(u["id"], key):
            _bump("trial_start")
            return True
    return False


def _trial_kind(subject) -> str:
    """お試しの物件の種別。戸建（中古・新築）とマンションと土地の3つ。"""
    if getattr(subject, "exclusive_area_m2", None) is not None or \
            "mansion" in (getattr(subject, "property_type", "") or ""):
        return "mansion"
    return "kodate"


@app.context_processor
def _inject_trial_note():
    """PROの入力画面に出す、お試しの案内。"""
    try:
        if not billing_on() or not accounts_on():
            return {}
        u = current_user()
        # trial_state は、ログイン前の人への案内（結果画面・保存ボタン・
        # ログイン画面）にも使う。guest / unused / used / pro
        if not u:
            return {"trial_state": "guest"}
        if accounts.is_pro(u):
            return {"trial_state": "pro"}
        if accounts.trial_unused(u):
            return {"trial_state": "unused", "trial_note": (
                "<b>お試し中です。</b>1物件だけ、PROを無料でお使いいただけます。"
                "最初に診断した物件が、お試しの物件になります。"
                "使うまで減らないので、本命が決まってから使っても構いません。")}
        return {"trial_state": "used", "trial_note": (
            "<b>お試しの物件があります。</b>同じ物件（同じ住所）なら、入力を"
            "直して何度でも診断し直せます。ほかの物件はPROのお申し込みが"
            "必要です。")}
    except Exception:
        return {}


def _account_page(title, body, chip="マイページ", indexable=False, desc=None):
    """アカウント系ページの共通の枠。フォームと同じ見た目にそろえる。

    既定は noindex。ログイン後の画面（マイページ・保存・比較）は、本人しか
    意味を持たない上に、検索から直接来ても何も見えない。

    ただし料金表（/plan）は別。誰でも見られる公開ページで、料金を調べる人が
    検索から辿り着く先でもある。ここまで noindex にすると、**売っているものの
    値段が検索に一切出ない**ことになる。indexable=True で外す。
    """
    return ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            + ('' if indexable else '<meta name="robots" content="noindex">')
            + (f'<meta name="description" content="{desc}">' if desc else '')
            + f'{FONT_LINK}{ICON_LINKS}'
            f'<title>{title}｜HOME INDEX</title>'
            f'<style>{_FORM_CSS}{_ACCOUNT_CSS}</style></head><body>'
            + brand_bar(chip)
            + f'<div class="wrap">{body}{FOOTER}</div></body></html>')


_OFF_BODY = ('<div class="card"><h1>アカウント機能は準備中です</h1>'
             '<p class="lead">保存と比較は、もうすこしお待ちください。'
             '診断そのものは今までどおりご利用いただけます。</p>'
             '<a class="btn" href="/buy">診断にもどる</a></div>')


def _require_login():
    """ログインしていなければリダイレクト応答を返す。していれば None。

    ログインのあとに戻る先を持たせる。以前は戻り先が無く、申込の途中で
    ログインした人はマイページに着き、プランを探し直さないと決済に
    進めなかった（2026-10-20）。POSTの画面（決済を開く）は、その手前の
    最終確認へ戻す。
    """
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    if not current_user():
        back = request.path if request.method == "GET" else (
            "/plan/confirm" if request.path.startswith("/plan") else None)
        back = _safe_next(back)
        return redirect("/login" + (f"?next={urllib.parse.quote(back)}"
                                    if back else ""))
    return None


# ログインのあとに戻してよい先。外のサイトへ飛ばす踏み台にされないよう、
# このサイトの決まった画面だけにする。
_NEXT_OK = ("/plan", "/plan/confirm", "/mypage", "/pro")


def _safe_next(p):
    if not p or not isinstance(p, str):
        return None
    if not p.startswith("/") or p.startswith("//") or "\\" in p:
        return None
    path = p.split("?", 1)[0].split("#", 1)[0]
    if path in _NEXT_OK or path.startswith(("/pro/", "/save/claim/", "/trial/claim/")):
        return path
    return None


def _for_plan(nxt) -> bool:
    return bool(nxt) and nxt.startswith("/plan")


# ---- ログイン ------------------------------------------------------------

LOGIN_PAGE = """
<div class="card">
 <h1>ログイン</h1>
 {% if user %}
  <p class="lead">{{ user.email }} でログイン中です。</p>
  <a class="btn" href="/mypage">マイページへ</a>
 {% else %}
  {% if for_plan %}
  <div class="note" style="margin:0 0 12px"><b>PROのお申込みの続きです。</b>
   ログインすると、お申込みがこのアカウントに結びつきます。メールのリンクを
   押すと、<b>お申込みの確認画面に戻ります。</b>ログインせずに申し込むことも
   できます（メールアドレスは決済の画面で入れます）。</div>
  {% endif %}
  <p class="lead">パスワードはありません。メールアドレスを入れると、
   ログイン用のリンクをお送りします。<br>
   保存した診断を、あとから別の端末でも見られるようにするためのものです。
   {% if trial_state == 'guest' %}<br>会員登録すると、<b>1物件だけPROを無料で試せます</b>
   （その物件の契約前チェックのPDFも作れます）。登録しただけでは減らないので、
   本命が決まってから使えます。{% endif %}</p>
  {% if error %}<div class="note warn">{{ error }}</div><br>{% endif %}
  <form method="post" action="/login">
   {% if nxt %}<input type="hidden" name="next" value="{{ nxt }}">{% endif %}
   <label for="email" style="font-size:13px;font-weight:700">メールアドレス</label>
   <div style="margin:6px 0 14px"><input id="email" type="email" name="email"
     required autocomplete="email" placeholder="you@example.com"
     value="{{ email or '' }}"></div>
   <button class="btn" type="submit">ログイン用リンクを送る</button>
  </form>
  <p class="sub" style="margin-top:14px;line-height:1.9">
   ご登録のメールアドレスは、ログインと、保存した診断をお預かりするためだけに
   使います。広告メールはお送りしません。
   詳しくは<a href="/privacy">プライバシーポリシー</a>をご覧ください。</p>
 {% endif %}
</div>
"""

LOGIN_SENT = """
<div class="card">
 <h1>リンクをお送りしました</h1>
 <div class="note ok">{{ email }} 宛にログイン用のリンクを送りました。
  メールを開いて、{{ ttl }}分以内にリンクを押してください。{% if for_plan %}
  リンクを押すと、<b>お申込みの確認画面</b>に進みます。{% endif %}</div>
 <p class="lead" style="margin-top:14px">届かない場合は、迷惑メールに入っていないか
  ご確認ください。それでも見当たらなければ、
  <a href="/login">もう一度お試しください</a>。</p>
 {% if devlink %}
  <div class="note warn" style="margin-top:10px">
   <b>開発用の表示です。</b>メール送信が設定されていないため、リンクを直接出しています。<br>
   <a href="{{ devlink }}" style="word-break:break-all">{{ devlink }}</a></div>
 {% endif %}
</div>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    user = current_user()
    nxt = _safe_next(request.values.get("next"))
    for_plan = _for_plan(nxt)
    if user and nxt:
        return redirect(nxt)          # もうログインしているなら、そのまま先へ
    if request.method == "GET" or user:
        if request.method == "GET" and not user:
            _did("login_view")
            if for_plan:
                _did("login_plan")
        return _account_page("ログイン", render_template_string(
            LOGIN_PAGE, user=user, error=None, email=None, nxt=nxt,
            for_plan=for_plan), chip="ログイン")

    email = accounts.normalize_email(request.form.get("email"))
    err = None
    if not accounts.valid_email(email):
        err = "メールアドレスの形式をご確認ください。"
    if err:
        return _account_page("ログイン", render_template_string(
            LOGIN_PAGE, user=None, error=err, email=email, nxt=nxt,
            for_plan=for_plan), chip="ログイン")

    try:
        token = accounts.issue_login_token(email)
    except accounts.TooManyRequests as e:
        err = ("短い時間に何度も送信されています。しばらく置いてからお試しください。"
               if str(e) == "email" else
               "本日の送信上限に達しました。お手数ですが翌日にお試しください。")
        return _account_page("ログイン", render_template_string(
            LOGIN_PAGE, user=None, error=err, email=email, nxt=nxt,
            for_plan=for_plan), chip="ログイン")
    except Exception:
        return _account_page("ログイン", render_template_string(
            LOGIN_PAGE, user=None, email=email, nxt=nxt, for_plan=for_plan,
            error="ただいま混み合っています。時間をおいてお試しください。"),
            chip="ログイン")

    # 戻り先はリンクに載せる。メールのリンクは、申込みをしていたのとは
    # 別のブラウザ（メールアプリの中など）で開かれることが多く、
    # セッションに持たせても届かないため。
    link = urllib.parse.urljoin(request.url_root, f"login/{token}")
    if nxt:
        link += "?next=" + urllib.parse.quote(nxt)
    ok, msg = mailer.send_login_link(email, link, accounts.TOKEN_TTL_MIN)
    # メールを出せない環境（鍵未設定のローカル）では、画面にリンクを出す。
    # 本番でこれを出すと誰でもログインできてしまうので、鍵が無いときに限る。
    devlink = None if (ok or mailer.enabled()) else link
    if not ok and mailer.enabled():
        # 数えておく。ここが0でないあいだ、誰もログインできず、会員登録も
        # できない。気づく手立てが無いと、何日でも続いてしまう。
        metrics.bump("mail_failed")
        # msg は相手に見せてよい文面だけ（詳細は mailer 側でログに出る）。
        return _account_page("ログイン", render_template_string(
            LOGIN_PAGE, user=None, email=email, error=msg, nxt=nxt,
            for_plan=for_plan), chip="ログイン")
    if ok:
        _did("login_sent")
    return _account_page("確認", render_template_string(
        LOGIN_SENT, email=email, ttl=accounts.TOKEN_TTL_MIN, devlink=devlink,
        for_plan=for_plan), chip="ログイン")


@app.route("/login/<token>")
def login_verify(token):
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    try:
        user = accounts.consume_login_token(token)
    except Exception:
        user = None
    if user and user.get("_is_new"):
        _bump("signup")
    if not user:
        body = ('<div class="card"><h1>リンクが使えません</h1>'
                '<div class="note warn">期限が切れているか、すでに使われたリンクです。'
                'ログイン用のリンクは30分、保存用のリンクは24時間で使えなくなります。'
                'どちらも1回かぎりです。</div>'
                '<p style="margin-top:14px"><a class="btn" href="/login">'
                'もう一度送る</a></p></div>')
        return _account_page("ログイン", body, chip="ログイン"), 400
    session.clear()
    session["uid"] = user["id"]
    session.permanent = True
    nxt = _safe_next(request.args.get("next"))
    _did("login_open")
    if _for_plan(nxt):
        _did("login_plan_open")
    resp = redirect(nxt or "/mypage")
    if accounts.is_comped(user):
        resp.set_cookie(_OP_COOKIE, _op_signer().dumps(user["email"]),
                        max_age=_OP_COOKIE_DAYS * 86400, httponly=True,
                        secure=request.is_secure, samesite="Lax")
    return resp


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/")


# ---- 保存 ----------------------------------------------------------------
# 結果ページから戻ってくる内容は、こちらが署名したものだけを受け付ける。
# 署名が無いと、任意のJSONを保存させられてしまう。

def _snap_serializer():
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(app.secret_key, salt="hi-snapshot")


def sign_snapshot(meta: dict) -> str:
    return _snap_serializer().dumps(meta)


def _unsign_snapshot(token: str):
    from itsdangerous import BadSignature
    try:
        return _snap_serializer().loads(token)
    except BadSignature:
        return None
    except Exception:
        return None


@app.route("/save", methods=["POST"])
def save_diagnosis():
    r = _require_login()
    if r is not None:
        return r
    user = current_user()
    meta = _unsign_snapshot(request.form.get("snap") or "")
    if not meta:
        return redirect("/mypage")
    return _save_meta(user, meta)


def _save_meta(user, meta):
    """署名を確かめた中身を保存して、マイページへ戻す。"""
    try:
        saved.save(user, meta.get("kind", ""), meta.get("title", "診断結果"),
                   meta.get("address"), meta.get("price"),
                   int(meta.get("total") or 0), meta.get("grade") or "",
                   meta.get("payload") or {})
    except saved.LimitReached:
        return redirect("/mypage?full=1")
    except Exception:
        return redirect("/mypage?err=1")
    _bump("saved")
    return redirect("/mypage?added=1")


# ---- ログインしていない人の保存（2026-11-01）--------------------------------
# 以前は「会員登録して保存する」でログイン画面が別のタブに開き、メールの
# リンクを押してから元のタブに戻って、もう一度「保存」を押す必要があった。
# 10/21からの11日、ログインのメールは1通も送られていない。
# 結果画面でメールアドレスを入れるだけにし、届いたリンクを押せば
# ログイン（初めてなら会員登録）と保存が一度に終わるようにする。

_SAVE_KIND_JA = {"chuko_kodate": "中古戸建", "shinchiku_kodate": "新築戸建",
                 "chuko_mansion": "マンション", "tochi": "土地"}


def _save_summary(meta) -> str:
    """メールの本文に書く1行。所在地は書かない（打ち間違いで他人に届くため）。"""
    parts = [_SAVE_KIND_JA.get(meta.get("kind"), "物件")]
    if meta.get("price"):
        parts.append(man(meta.get("price")))
    if meta.get("total") is not None:
        parts.append(f"{meta.get('total')}点")
    s = "・".join(parts)
    return s + (f"（{meta.get('grade')}）" if meta.get("grade") else "")


SAVE_MAIL_FORM = """
<div class="card">
 <h1>この結果を保存する</h1>
 {% if error %}<div class="note warn">{{ error }}</div><br>{% endif %}
 <form method="post" action="/save/mail">
  <input type="hidden" name="snap" value="{{ snap }}">
  <label for="email" style="font-size:13px;font-weight:700">メールアドレス</label>
  <div style="margin:6px 0 14px"><input id="email" type="email" name="email"
    required autocomplete="email" placeholder="you@example.com"
    value="{{ email or '' }}"></div>
  <button class="btn" type="submit">保存用のリンクを送る</button>
 </form>
</div>
"""

SAVE_MAIL_SENT = """
<div class="card">
 <h1>保存用のリンクをお送りしました</h1>
 <div class="note ok">{{ email }} 宛にリンクを送りました。リンクを押すと、
  <b>この診断の保存が終わり、会員登録も済みます。</b>
  リンクは{{ ttl }}時間・1回かぎり有効です。</div>
 <p class="lead" style="margin-top:14px">届かない場合は、迷惑メールに入っていないか
  ご確認ください。この画面を閉じても、リンクはそのまま使えます。</p>
 {% if devlink %}
  <div class="note warn" style="margin-top:10px">
   <b>開発用の表示です。</b>メール送信が設定されていないため、リンクを直接出しています。<br>
   <a href="{{ devlink }}" style="word-break:break-all">{{ devlink }}</a></div>
 {% endif %}
</div>
"""


# ---- メールだけで、この物件の契約前チェックを作る（2026-11-28） -----------
# 会員登録（別タブでログイン→戻ってもう一度押す）をしないと、お試しが
# 始められなかった。30日で0件。結果の画面でメールアドレスを入れるだけにする。
# 届いたリンクがログインとお試しの開始を兼ねる（メールを受け取れる人だけが
# 使えるので、お試しは今までどおり1メールアドレスにつき1物件）。
#
# 預かるのは物件の側の値だけ。年収・頭金・家族の入力はサーバーに残さない
# （プライバシーポリシーの約束）。リンクを開いたら、その欄だけ入れ直してもらう。
_TRIAL_DROP = ({"income", "down", "reserve", "other_debt", "edit"}
               | set(HH_DEFAULTS))

TRIAL_MAIL_SENT = """
<div class="card">
 <h1>契約前チェックのリンクをお送りしました</h1>
 <div class="note ok">{{ email }} 宛にリンクを送りました。リンクを開くと、
  <b>この物件の資金計画の入力画面が開き、契約前チェック（PDF）まで作れます。</b>
  リンクは{{ ttl }}時間・1回かぎり有効です。</div>
 <p class="lead" style="margin-top:14px">届かない場合は、迷惑メールに入っていないか
  ご確認ください。この画面を閉じても、リンクはそのまま使えます。</p>
 <p class="sub">リンクを開くと会員登録も済み、この物件が無料のお試しの物件になります
  （お試しは1物件だけ）。年収と頭金はお預かりしていないので、開いた画面で
  入れ直してください。</p>
 {% if devlink %}
  <div class="note warn" style="margin-top:10px">
   <b>開発用の表示です。</b>メール送信が設定されていないため、リンクを直接出しています。<br>
   <a href="{{ devlink }}" style="word-break:break-all">{{ devlink }}</a></div>
 {% endif %}
</div>
"""


def _trial_mail(to, url, title, ttl_h):
    esc = html.escape
    subj = "【HOME INDEX】この物件の契約前チェックを作るリンク"
    body_html = (
        "<p>HOME INDEX で診断した物件の、契約前チェック（PDF）を作るためのリンクです。</p>"
        f"<p><b>{esc(title)}</b></p>"
        f'<p><a href="{esc(url)}">この物件の契約前チェックを作る</a></p>'
        "<p>リンクを開くと会員登録が済み、この物件が無料のお試し（1物件）に"
        "なります。年収と頭金はお預かりしていないので、開いた画面で入れ直して"
        f"ください。</p><p>このリンクは{ttl_h}時間で使えなくなります。1回だけ有効です。"
        "心当たりがない場合は破棄してください。</p><p>HOME INDEX</p>")
    text = ("HOME INDEX で診断した物件の、契約前チェック（PDF）を作るためのリンクです。\n\n"
            f"{title}\n\n{url}\n\n"
            "リンクを開くと会員登録が済み、この物件が無料のお試し（1物件）になります。\n"
            "年収と頭金はお預かりしていないので、開いた画面で入れ直してください。\n"
            f"このリンクは{ttl_h}時間で使えなくなります。1回だけ有効です。\n"
            "心当たりがない場合は破棄してください。")
    return mailer.send(to, subj, body_html, text)


@app.route("/trial/mail", methods=["POST"])
def trial_mail():
    """結果の画面から、メールアドレスだけで契約前チェックを始める。"""
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    f = request.form
    snap = _unsign_snapshot(f.get("dx") or "") or {}
    if not snap.get("tk"):
        return redirect("/")
    if current_user():
        # 別のタブでログイン済みなら、いつもの入口と同じに開く。
        return pro_finance_start()
    carry = {k: v for k, v in f.items()
             if k not in _TRIAL_DROP and k != "email" and v}
    email = accounts.normalize_email(f.get("email"))

    def again(err):
        return _account_page("契約前チェック", (
            '<div class="card"><h1>送れませんでした</h1>'
            f'<div class="note warn">{html.escape(err)}</div>'
            '<p style="margin-top:14px">ブラウザの「戻る」で結果の画面に戻り、'
            'もう一度お試しください。</p></div>'), chip="PRO")

    if not accounts.valid_email(email):
        return again("メールアドレスの形式をご確認ください。")
    ttl = accounts.SAVE_LINK_TTL_MIN
    try:
        token = accounts.issue_login_token(email, ttl_min=ttl)
        pid = saved.add_pending(email, sign_snapshot({"kind": "trial_check",
                                                     "carry": carry}), ttl)
    except accounts.TooManyRequests as e:
        return again("短い時間に何度も送信されています。しばらく置いてからお試しください。"
                     if str(e) == "email" else
                     "本日の送信上限に達しました。お手数ですが翌日にお試しください。")
    except Exception:
        return again("ただいま混み合っています。時間をおいてお試しください。")
    link = (urllib.parse.urljoin(request.url_root, f"login/{token}")
            + "?next=" + urllib.parse.quote(f"/trial/claim/{pid}"))
    ok, msg = _trial_mail(email, link, snap.get("title") or "診断した物件", ttl // 60)
    devlink = None if (ok or mailer.enabled()) else link
    if not ok and mailer.enabled():
        metrics.bump("mail_failed")
        return again(msg)
    if ok:
        _did("trial_mail_sent")
    return _account_page("契約前チェック", render_template_string(
        TRIAL_MAIL_SENT, email=email, ttl=ttl // 60, devlink=devlink), chip="PRO")


@app.route("/trial/claim/<pid>")
def trial_claim(pid):
    """メールのリンクの行き先。ログインは済んでいる（/login/<token> を通る）。"""
    r = _require_login()
    if r is not None:
        return r
    user = current_user()
    data = None
    try:
        data = _unsign_snapshot(saved.take_pending(pid, user["email"]) or "")
    except Exception:
        data = None
    if not data or data.get("kind") != "trial_check":
        return _account_page("契約前チェック", (
            '<div class="card"><h1>開けませんでした</h1>'
            '<div class="note warn">期限（24時間）が切れているか、すでに使ったか、'
            '別のメールアドレスで送ったリンクです。お手数ですが、もう一度診断して'
            '送り直してください。</div>'
            '<p style="margin-top:14px"><a class="btn" href="/buy">診断する</a></p>'
            '</div>'), chip="PRO"), 400
    carry = data.get("carry") or {}
    snap = _unsign_snapshot(carry.get("dx") or "") or {}
    tk = snap.get("tk")
    ok = accounts.is_pro(user) or (tk and tk == user.get("trial_key"))
    if not ok and tk and accounts.trial_unused(user) and accounts.use_trial(user["id"], tk):
        _bump("trial_start")
        ok = True
    _did("trial_mail_open")
    if not ok:
        return _account_page("契約前チェック", (
            '<div class="card"><h1>お試しは、すでに別の物件で使いました</h1>'
            '<div class="note warn">無料のお試しは1物件だけです。この物件で契約前'
            'チェックを作るには、PROのお申し込みが必要です。</div>'
            '<p style="margin-top:14px"><a class="btn" href="/plan">プランを見る</a></p>'
            '</div>'), chip="PRO")
    v = _pro_defaults()
    for k in v:
        if k == "newbuild":
            continue
        if carry.get(k):
            v[k] = carry.get(k)
    v["newbuild"] = (carry.get("newbuild") == "1")
    _hh_values(v)
    return render_template_string(
        PRO_FINANCE_FORM, v=v, **_finance_tmpl_kw(),
        banner=("<b>メールのリンクから開きました。この物件が無料のお試しの物件です。</b>"
                "価格・面積・築年は入っています。<b>年収と頭金はお預かりしていない"
                "ので、ここで入れてください。</b>計算すると、契約前チェック（PDF）を"
                "作れます。"))


@app.route("/save/mail", methods=["POST"])
def save_by_mail():
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    snap = request.form.get("snap") or ""
    meta = _unsign_snapshot(snap)
    if not meta:
        return redirect("/")
    user = current_user()
    if user:                       # 別のタブでログイン済みなら、そのまま保存
        return _save_meta(user, meta)
    email = accounts.normalize_email(request.form.get("email"))

    def again(err):
        return _account_page("保存", render_template_string(
            SAVE_MAIL_FORM, snap=snap, email=email, error=err), chip="保存")

    if not accounts.valid_email(email):
        return again("メールアドレスの形式をご確認ください。")
    ttl = accounts.SAVE_LINK_TTL_MIN
    try:
        token = accounts.issue_login_token(email, ttl_min=ttl)
        pid = saved.add_pending(email, snap, ttl)
    except accounts.TooManyRequests as e:
        return again("短い時間に何度も送信されています。しばらく置いてからお試しください。"
                     if str(e) == "email" else
                     "本日の送信上限に達しました。お手数ですが翌日にお試しください。")
    except Exception:
        return again("ただいま混み合っています。時間をおいてお試しください。")
    link = (urllib.parse.urljoin(request.url_root, f"login/{token}")
            + "?next=" + urllib.parse.quote(f"/save/claim/{pid}"))
    ok, msg = mailer.send_save_link(email, link, _save_summary(meta), ttl // 60)
    devlink = None if (ok or mailer.enabled()) else link
    if not ok and mailer.enabled():
        metrics.bump("mail_failed")
        return again(msg)
    if ok:
        _did("save_mail_sent")
    return _account_page("確認", render_template_string(
        SAVE_MAIL_SENT, email=email, ttl=ttl // 60, devlink=devlink), chip="保存")


@app.route("/save/claim/<pid>")
def save_claim(pid):
    """メールのリンクの行き先。ログインは済んでいる（/login/<token> を通る）。"""
    r = _require_login()
    if r is not None:
        return r
    user = current_user()
    meta = None
    try:
        meta = _unsign_snapshot(saved.take_pending(pid, user["email"]) or "")
    except Exception:
        meta = None
    if not meta:
        return _account_page("保存", (
            '<div class="card"><h1>保存できませんでした</h1>'
            '<div class="note warn">期限（24時間）が切れているか、すでに保存済みか、'
            '別のメールアドレスで送ったリンクです。お手数ですが、もう一度診断して'
            '保存してください。</div>'
            '<p style="margin-top:14px"><a class="btn" href="/mypage">'
            'マイページへ</a></p></div>'), chip="保存"), 400
    _did("save_mail_done")
    return _save_meta(user, meta)


SAVED_DETAIL = """
<div class="card">
 <a href="/mypage" style="font-size:14px">← 保存した物件へ</a>
 <p class="sub" style="margin:10px 0 2px">{{ it.address or '' }}</p>
 <h1 style="margin:0 0 2px">{{ short }}</h1>
 <p class="sub">{{ kindja(it.kind) }}
  {%- if it.price %}　売出 {{ man(it.price) }}{% endif %}
  　診断日 {{ it.created_at[:10] }}</p>
 {% if p.spec and p.spec.specs %}<p class="lead" style="margin:8px 0 0">{{ p.spec.specs }}</p>{% endif %}

 <div class="sc-big">
  <b>{{ p.total }}</b><span class="sub">/ 100点</span>
  <span class="g">{{ p.grade }}</span>
 </div>
 <p class="sub" style="margin:0">情報充足度 {{ p.sufficiency }}%
  未確認の項目は点数に入れていません</p>
 {% if p.comment %}<p class="lead" style="margin-top:10px">{{ p.comment }}</p>{% endif %}
</div>

<div class="card memo" style="margin-top:14px">
 <h2 style="margin-top:0">メモ</h2>
 <p class="lead">点数に出ないことを書き留めておけます。
  駐車場の停めやすさ、隣家との距離、内見したときの印象など。
  <b>採点には使いません。</b></p>
 <form method="post" action="/saved/{{ it.id }}/note">
  <textarea name="note" maxlength="{{ note_max }}"
    placeholder="例）駐車場が縦列で出し入れがしにくい。南隣が空き地で、将来建つと日当たりが変わりそう。">{{ it.note or '' }}</textarea>
  <div style="display:flex;gap:10px;align-items:center;margin-top:10px">
   <button class="btn" type="submit">メモを保存</button>
   <span class="sub">{{ note_max }}文字まで</span>
  </div>
 </form>
</div>

<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">価格と返済</h2>
 <table class="cmp" style="width:100%">
  <tbody>
   <tr><th class="rowlbl">価格の妥当性</th>
    <td>{% if p.price and p.price.verdict != '判定不可' %}{{ p.price.verdict }}
     （中央値比 {{ '%+.1f'|format(p.price.dev) if p.price.dev is not none else '—' }}%
      ・類似{{ p.price.count }}件）{% else %}判定不可（類似成約が不足）{% endif %}</td></tr>
   {% if p.price and p.price.mid %}
   <tr><th class="rowlbl">価格帯の中央値</th><td>{{ man(p.price.mid) }}</td></tr>
   {% endif %}
   {% if p.loan %}
   <tr><th class="rowlbl">月々の返済</th><td>{{ '{:,}'.format(p.loan.monthly) }}円</td></tr>
   <tr><th class="rowlbl">返済の負担率</th><td>{{ p.loan.burden }}%</td></tr>
   {% endif %}
  </tbody>
 </table>
</div>

<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">スコアの内訳</h2>
 <div class="bars">
  {% for c in p.categories %}
   <div class="b">
    <div class="top"><span>{{ c.name }}</span>
     <b>{{ c.points }} / {{ c.weight }}</b></div>
    <span class="track"><span class="fill"
      style="width:{{ c.pct }}%;background:{{ catcolor(c.pct / 100.0) }}"></span></span>
    {% if c.reason %}<div class="why">{{ c.reason }}</div>{% endif %}
   </div>
  {% endfor %}
 </div>
</div>

{% if p.risks %}
<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0;color:#9a3412">重大なリスク</h2>
 {% for r in p.risks %}
  <div class="rsk"><b>［{{ sevja(r.sev) }}］{{ r.type }}</b>{%
    if riskstatusja(r.status) %}（{{ riskstatusja(r.status) }}）{% endif %}
   {% if r.ev %}<br>{{ r.ev }}{% endif %}</div>
 {% endfor %}
</div>
{% endif %}

{% if p.enr %}
<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">{{ icon("pin") }}立地・防災・人口</h2>
 <table class="cmp" style="width:100%"><tbody>
  <tr><th class="rowlbl">用途地域</th><td>{{ p.enr.use_district }}</td></tr>
  <tr><th class="rowlbl">人口</th><td>{{ p.enr.population }}（動向 {{ p.enr.trend }}）</td></tr>
  {% if p.enr.districts %}<tr><th class="rowlbl">学区</th><td>{{ p.enr.districts }}</td></tr>{% endif %}
  {% if p.enr.facilities %}<tr><th class="rowlbl">周辺施設</th><td>{{ p.enr.facilities }}</td></tr>{% endif %}
 </tbody></table>
 {% if p.enr.hazard_items %}
  <div style="margin-top:10px">
   {% for h in p.enr.hazard_items %}<span class="hz {{ h.cls }}">{{ h.label }}</span>{% endfor %}
  </div>
 {% endif %}
</div>
{% endif %}

{% if p.strengths or p.weaknesses or p.confirm %}
<div class="card" style="margin-top:14px">
 {% if p.strengths %}<h2 style="margin-top:0;color:#0ea5e9">{{ icon("check") }}強み</h2>
  <ul class="strong">{% for x in p.strengths %}<li>{{ x }}</li>
  {% endfor %}</ul>{% endif %}
 {% if p.weaknesses %}<h2 style="margin-top:20px;color:#dc2626">{{ icon("alert") }}弱み</h2>
  <ul class="weak">{% for x in p.weaknesses %}<li>{{ x }}</li>{% endfor %}</ul>{% endif %}
 {% if p.confirm %}<h2>{{ icon("help") }}要確認（情報不足）</h2>
  <ul>{% for x in p.confirm %}<li>{{ x }}</li>{% endfor %}</ul>{% endif %}
</div>
{% endif %}

{% if p.fin or p.redo %}
<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">この物件で先に進む</h2>
 {% if p.redo %}
 <p class="lead">保存した入力を引き継いで、そのまま次へ進めます。</p>
 <form method="post" action="{{ '/pro/mansion_start' if is_mansion else '/pro/start' }}"
   style="display:inline-block;margin-right:10px">
  {% for k, val in p.redo.items() %}<input type="hidden" name="{{k}}" value="{{val}}">{% endfor %}
  <button class="btn" type="submit">詳細診断に進む（PRO）</button>
 </form>
 {% else %}
 <p class="lead">この物件は詳細診断（PRO）で保存されています。
  <b>次は資金計画です。</b></p>
 {% endif %}
 {% if p.fin %}
 <form method="post" action="/pro/finance_start" style="display:inline">
  {% for k, val in p.fin.items() %}<input type="hidden" name="{{k}}" value="{{val}}">{% endfor %}
  {% if dx %}<input type="hidden" name="dx" value="{{dx}}">{% endif %}
  <button class="btn{{ ' ghost' if p.redo else '' }}" type="submit">詳細な資金計画に進む（PRO）</button>
 </form>
 {% endif %}
 <p class="sub" style="margin-top:10px">
  物件の条件は引き継がれますが、<b>世帯年収と頭金はお預かりしていないため
  空欄</b>です。入れ直してください。{% if dx %}<br>
  資金計画のPDFには、この診断の点数・カテゴリ別の評価・重大リスク・
  重要事項説明書で確認することも入ります。{% endif %}</p>
</div>
{% endif %}

<div class="card" style="margin-top:14px">
 <p class="sub" style="margin:0">{{ it.created_at[:10] }}に診断した時点の結果です。
  公的データも配点も時間とともに変わるため、開くたびに計算し直すことはしていません。
  {% if p.redo %}下のボタンで、そのときの入力を戻して採り直せます。
  {% else %}時間が経っている場合は、もう一度診断し直してください。{% endif %}</p>
 {% if p.redo %}
  <p style="margin-top:12px">
   <a class="btn" href="/saved/{{ it.id }}/redo">最新のデータで再診断する</a></p>
  <p class="sub" style="margin-top:8px">物件の入力は戻りますが、
   <b>世帯年収と頭金はお預かりしていないため空欄</b>になります。</p>
 {% endif %}
 <p style="margin-top:12px">
  <a class="btn ghost sm" href="/buy">戸建をもう1件診断する</a>
  <a class="btn ghost sm" href="/mansion">マンションを診断する</a></p>
</div>
"""


@app.route("/saved/<int:sid>")
def saved_detail(sid):
    """保存した診断を見返す。保存した時点の内容をそのまま出す。"""
    r = _require_login()
    if r is not None:
        return r
    it = saved.get_one(current_user()["id"], sid)
    if not it:
        body = ('<div class="card"><h1>見つかりません</h1>'
                '<p class="lead">削除されたか、別のアカウントの保存です。</p>'
                '<a class="btn" href="/mypage">保存した物件へ</a></div>')
        return _account_page("保存した診断", body), 404
    p = it["payload"] or {}
    # 資金計画のPDFに、この診断をそのまま載せるための署名付きの持ち回し。
    # 作り直すと外部APIを二度叩くうえ、保存した時点の数字と変わり得る。
    dx = ""
    if p.get("fin"):
        dx = sign_snapshot({
            "title": (p.get("spec") or {}).get("address") or it["title"],
            "total": p.get("total"), "grade": p.get("grade"),
            "suff": p.get("sufficiency"),
            "cats": [[c.get("name"), c.get("points"), c.get("weight"),
                      c.get("reason")] for c in (p.get("categories") or [])],
            "risks": [[r.get("sev"), r.get("type"), r.get("status"),
                       r.get("ev")] for r in (p.get("risks") or [])],
            "ask": list(p.get("confirm") or [])[:20]})
    body = render_template_string(
        SAVED_DETAIL, it=it, p=p, man=man, kindja=_kindja,
        catcolor=_catcolor, short=short_label(it),
        sevja=_sevja, riskstatusja=_riskstatusja,
        is_mansion=("mansion" in (p.get("kind") or "")), dx=dx,
        note_max=saved.NOTE_MAX)
    return _account_page("保存した診断", body)


@app.route("/saved/<int:sid>/redo")
def saved_redo(sid):
    """保存した入力をフォームに戻し、最新の公的データで採り直してもらう。

    その場で計算し直さずフォームに戻すのは、値下げされていたり、
    あとから構造が分かっていたりするため。確認・修正してから診断できる。

    世帯年収と頭金は保存していないので空欄になる。入れ直していただく必要が
    あることを、画面で伝える。
    """
    r = _require_login()
    if r is not None:
        return r
    it = saved.get_one(current_user()["id"], sid)
    if not it:
        from flask import abort
        abort(404)
    redo = (it["payload"] or {}).get("redo")
    if not redo:
        # 入力を残す前に保存されたもの。作り直してもらうしかない。
        body = ('<div class="card"><h1>この保存からは再診断できません</h1>'
                '<p class="lead">再診断の仕組みを入れる前に保存されたため、'
                'そのときの入力が残っていません。'
                'お手数ですが、新しく診断してください。</p>'
                '<p><a class="btn" href="/buy">戸建を診断する</a> '
                '<a class="btn ghost" href="/mansion">マンションを診断する</a> '
                '<a class="btn ghost" href="/land">土地を診断する</a></p>'
                f'<p style="margin-top:12px"><a href="/saved/{sid}">'
                '保存した診断にもどる</a></p></div>')
        return _account_page("再診断", body)

    banner = ("以前の入力を戻しました。<b>最新の公的データで採り直します。</b>"
              "価格が変わっていれば直してから診断してください。<br>"
              "<b>世帯年収と頭金はお預かりしていないため、空欄です。</b>"
              "返済の評価も見たい場合は入れ直してください。")
    if redo.get("kind") == LAND_KIND:
        v = _land_pro_defaults()
        for k in v:
            if redo.get(k):
                v[k] = redo[k]
        # PROの項目まで戻す。PRO会員ならPROのフォーム、そうでなければ
        # 無料のフォームを開く（PROの欄を見せても入力できないため）。
        if _require_pro(trial="form") is None:
            return _land_pro_page(v, banner=banner)
        return render_template_string(
            LAND_FORM, v=_land_form_values(v), banner=banner,
            road_types=LAND_ROAD_TYPES, conditions=LAND_CONDITIONS)

    if redo.get("kind") == "mansion":
        v = _mansion_example_v()
        for k in ("address", "name", "price", "area", "byear", "station",
                  "bus", "floor", "total_floors", "direction", "layout",
                  "mfee", "rfund", "loan_years"):
            if redo.get(k):
                v[k] = redo[k]
        v["reno"] = redo.get("reno") == "1"
        return render_template_string(MANSION_FORM, v=v, listing="",
                                      directions=DIRECTIONS, banner=banner)

    v = _example_v()
    for k in ("address", "price", "byear", "land", "building", "station",
              "bus", "structure", "loan_years", "ptype"):
        if redo.get(k):
            v[k] = redo[k]
    v["reno"] = redo.get("reno") == "1"
    return render_template_string(FORM, v=v, listing="", banner=banner)


@app.route("/saved/<int:sid>/note", methods=["POST"])
def saved_note(sid):
    r = _require_login()
    if r is not None:
        return r
    saved.set_note(current_user()["id"], sid, request.form.get("note") or "")
    return redirect(f"/saved/{sid}")


@app.route("/saved/<int:sid>/delete", methods=["POST"])
def delete_saved(sid):
    r = _require_login()
    if r is not None:
        return r
    saved.delete(current_user()["id"], sid)
    return redirect("/mypage")


# ---- マイページ ----------------------------------------------------------

MYPAGE = """
<div class="card">
 <div style="display:flex;justify-content:space-between;align-items:baseline;
   gap:10px;flex-wrap:wrap">
  <h1 style="margin:0">保存した物件</h1>
  <span class="plan-badge {{ 'is-pro' if pro }}">{{ 'PRO' if pro else '無料プラン' }}</span>
 </div>
 <p class="lead" style="margin-top:8px">{{ user.email }}
  <span class="sub">保存 {{ items|length }} 件{% if limit %} / {{ limit }} 件{% endif %}</span></p>

 {% if added %}<div class="note ok">保存しました。</div>{% endif %}
 {% if full %}<div class="note warn">保存できる件数（{{ limit }}件）に達しています。
   いずれかを削除するか、PROにすると件数の制限がなくなります。</div>{% endif %}
 {% if limit and items|length > limit %}
  <div class="note">PROのときに保存した分が残っています。
   <b>これまでの保存はすべてご覧いただけます</b>が、
   いまの上限（{{ limit }}件）を超えているため、新しく保存するには
   いずれかを削除してください。</div>
 {% endif %}
 {% if err %}<div class="note warn">保存できませんでした。時間をおいてお試しください。</div>{% endif %}

 {% if not items %}
  <div class="note" style="margin-top:12px">まだ保存がありません。
   診断結果の画面にある「この結果を保存する」から追加できます。</div>
  <p style="margin-top:14px">
   <a class="btn" href="/buy">戸建を診断する</a>
   <a class="btn ghost" href="/mansion">マンションを診断する</a></p>
 {% else %}
  {# 削除フォームは「比べる」フォームの外に置く。<form>は入れ子にできず、
     入れ子にするとブラウザに捨てられて削除が効かなくなる。
     ボタン側から form="del<id>" で紐づける。 #}
  {% for it in items %}
   <form method="post" action="/saved/{{ it.id }}/delete" id="del{{ it.id }}"
     onsubmit="return confirm('この保存を削除します。よろしいですか？')"></form>
  {% endfor %}
  <form method="get" action="/compare">
   <ul class="items">
    {% for it in items %}
     <li>
      <input class="pick" type="checkbox" name="id" value="{{ it.id }}"
        id="p{{ it.id }}" aria-label="比較に含める"
        {% if items|length <= 3 %}checked{% endif %}>
      <div class="body">
       <a class="ttl" href="/saved/{{ it.id }}"
         style="display:block">{{ it.title }}</a>
       <div class="meta">{{ it.address or '—' }}</div>
       <div class="meta">{{ it.created_at[:10] }}　{{ kindja(it.kind) }}
        {%- if it.price %}　売出 {{ man(it.price) }}{% endif %}</div>
       {% if it.note %}<span class="memo-tag">📝 {{ it.note }}</span>{% endif %}
      </div>
      <div style="text-align:right">
       <div class="sc">{{ it.total_score }}<span class="sub">点</span></div>
       <button class="btn ghost sm" type="submit" form="del{{ it.id }}"
         style="margin-top:6px">削除</button>
      </div>
     </li>
    {% endfor %}
   </ul>
   <div class="selbar">
    <button class="btn" type="submit">選んだ物件を比べる</button>
    <span class="n">2件以上えらんでください</span>
   </div>
  </form>
 {% endif %}
</div>

<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">プランと設定</h2>
 <p class="lead">いまは<b>{{ 'PRO' if pro else '無料プラン' }}</b>です。
  {% if limit %}保存できるのは{{ limit }}件までです。{% else %}保存できる件数に制限はありません。{% endif %}</p>
 {% if trial_state == 'unused' %}
 <div class="note ok" style="margin:0 0 12px">PROのお試しが<b>1物件ぶん</b>残っています。
  使うまで減らないので、本命が決まったら、その物件の結果画面の「契約前チェック」から
  始めてください。その物件の契約前チェック（PDF）も作れます。</div>
 {% endif %}
 <p><a class="btn ghost sm" href="/plan">プランを見る</a></p>
 <form method="post" action="/logout" style="margin-top:14px">
  <button class="btn ghost sm" type="submit">ログアウト</button></form>
</div>
"""


# 保存の種別。土地は property_type を持たないので、こちらで決め打つ。
LAND_KIND = "tochi"


def _kindja(kind):
    return {"chuko_kodate": "中古戸建", "shinchiku_kodate": "新築戸建",
            "chuko_mansion": "中古マンション",
            LAND_KIND: "土地（注文住宅）"}.get(kind, "物件")


@app.route("/mypage")
def mypage():
    r = _require_login()
    if r is not None:
        return r
    user = current_user()
    items = saved.listing(user["id"])
    body = render_template_string(
        MYPAGE, user=user, items=items, man=man, kindja=_kindja,
        pro=accounts.is_pro(user), limit=saved.limit_for(user),
        added=request.args.get("added"), full=request.args.get("full"),
        err=request.args.get("err"))
    return _account_page("マイページ", body)


# ---- 比較 ----------------------------------------------------------------
# 「どちらが良いか」を行ごとに示すのが目的なので、単に並べるだけにはしない。
# ただし戸建とマンションは配点そのものが違うため、種別が混ざったときは
# カテゴリ別の行を出さない。出すと、比べてはいけないものを比べさせてしまう。

def _fmt_pct(v):
    return "—" if v is None else f"{v:+.1f}%"


def short_label(item):
    """狭い列に出すための短い名前。都道府県と市区町村を落として町名以降を使う。

    「神奈川県小田原市城山1-2-3」→「城山1-2-3」。
    住所が無いか短縮できないときは表題を切り詰めて使う。
    """
    import re as _re
    addr = (item.get("address") or "").strip()
    if addr:
        m = _re.match(r"^(?:.*?[都道府県])?(?:.*?[市区町村])?(.+)$", addr)
        rest = (m.group(1) if m else "").strip()
        if rest:
            return rest[:14]
        return addr[:14]
    return (item.get("title") or "物件")[:14]


def compare_rows(items):
    """比較表の行を組み立てる。best には「その行で優れている列」の番号を入れる。

    優劣を機械的に決められる行だけに印をつける。たとえば情報充足度は
    「物件の良さ」ではなく「診断の確かさ」なので、印はつけるが別の節に置く。
    """
    n = len(items)
    pays = [it["payload"] for it in items]

    def mk(label, vals, better=None, note=None):
        """better: 'max' | 'min' | None。比較できない値は None を入れておく。"""
        best = []
        nums = [v[1] for v in vals]
        usable = [x for x in nums if x is not None]
        if better and len(usable) >= 2 and len(set(usable)) > 1:
            target = max(usable) if better == "max" else min(usable)
            best = [i for i, x in enumerate(nums) if x == target]
        return dict(label=label, texts=[v[0] for v in vals], best=best,
                    note=note)

    rows = [mk("総合点", [(f'{p.get("total", "—")}点', p.get("total"))
                          for p in pays], "max"),
            mk("判定", [(p.get("grade", "—"), None) for p in pays])]

    price = []
    for p in pays:
        pr = p.get("price") or {}
        if pr.get("verdict") in (None, "判定不可"):
            price.append(("判定不可", None))
        else:
            dev = pr.get("dev")
            price.append((f'{pr["verdict"]}（{_fmt_pct(dev)}）', dev))
    rows.append(mk("価格の妥当性", price, "min",
                   "価格帯の中央値に対する差。マイナスが割安。"))

    rows.append(mk("月々の返済", [
        ((f'{(p.get("loan") or {}).get("monthly"):,}円'
          if (p.get("loan") or {}).get("monthly") else "—"),
         (p.get("loan") or {}).get("monthly")) for p in pays], "min"))
    rows.append(mk("返済の負担率", [
        ((f'{(p.get("loan") or {}).get("burden")}%'
          if (p.get("loan") or {}).get("burden") is not None else "—"),
         (p.get("loan") or {}).get("burden")) for p in pays], "min"))

    risks = []
    for p in pays:
        rs = [r for r in (p.get("risks") or []) if r.get("sev") in ("高", "中")]
        risks.append((f"{len(rs)}件" if rs else "なし", len(rs)))
    rows.append(mk("重大なリスク", risks, "min"))

    # data_sufficiency はすでに百分率（0〜100）で入っている。
    # 結果ページも {{d.suff}}% とそのまま出しているので、ここでも掛けない。
    rows.append(mk("情報の充足度", [
        ((f'{int(round(p["sufficiency"]))}%'
          if p.get("sufficiency") is not None else "—"), p.get("sufficiency"))
        for p in pays], "max",
        "物件の良し悪しではなく、診断の確かさです。"))

    # カテゴリ別は、種別がそろっているときだけ
    kinds = {it["kind"] for it in items}
    cats = []
    if len(kinds) == 1:
        names = [c["name"] for c in (pays[0].get("categories") or [])]
        for nm in names:
            vals = []
            for p in pays:
                hit = next((c for c in (p.get("categories") or [])
                            if c["name"] == nm), None)
                if hit:
                    vals.append((f'{hit["points"]}/{hit["weight"]}',
                                 hit["points"]))
                else:
                    vals.append(("—", None))
            cats.append(mk(nm, vals, "max"))
    return rows, cats, (len(kinds) > 1)


COMPARE = """
<div class="card">
 <a href="/mypage" style="font-size:14px">← 保存した物件へ</a>
 <h1 style="margin-top:10px">比べる</h1>
 {% if mixed %}
  <div class="note warn">戸建とマンションが混ざっています。
   この2つは配点の項目そのものが違うため、<b>カテゴリ別の比較は出していません</b>。
   総合点も、同じものさしで並べたものではない点にご注意ください。</div>
 {% endif %}
 <p class="lead">◎ は、その行で条件の良いほうです。
  合計点だけで決めず、気になる行を見てください。</p>

 <div class="tablewrap"><table class="cmp" style="--n:{{ cols }}">
  <thead><tr><th class="rowlbl">項目</th>
   {% for it in items %}<th>{{ shorts[loop.index0] }}<span>{{ kindja(it.kind) }}
     ／ {{ it.address or '—' }}</span></th>{% endfor %}
  </tr></thead>
  <tbody>
   {% for r in rows %}
    <tr><th class="rowlbl">{{ r.label }}{% if r.note %}<span class="sub"
      style="display:block;font-weight:400">{{ r.note }}</span>{% endif %}</th>
     {% for t in r.texts %}<td data-name="{{ shorts[loop.index0] }}"
       class="{{ 'best' if loop.index0 in r.best }}">{{ t }}</td>{% endfor %}
    </tr>
   {% endfor %}
   {% if items|selectattr('note')|list %}
    <tr><th class="rowlbl">メモ<span class="sub"
      style="display:block;font-weight:400">点数には入れていません</span></th>
     {% for it in items %}<td data-name="{{ shorts[loop.index0] }}"
       style="white-space:normal;font-weight:400">{{ it.note or '—' }}</td>{% endfor %}
    </tr>
   {% endif %}
   {% if cats %}
    <tr class="sect"><th class="rowlbl">カテゴリ別</th>
     {% for it in items %}<th></th>{% endfor %}</tr>
    {% for r in cats %}
     <tr><th class="rowlbl">{{ r.label }}</th>
      {% for t in r.texts %}<td data-name="{{ shorts[loop.index0] }}"
        class="{{ 'best' if loop.index0 in r.best }}">{{ t }}</td>{% endfor %}
     </tr>
    {% endfor %}
   {% endif %}
  </tbody>
 </table></div>
</div>

<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">それぞれの弱点</h2>
 <p class="lead">点数に出ない部分です。上の表で拮抗しているときは、こちらが決め手になります。</p>
 {% for it in items %}
  <h3 style="font-size:14px;margin:14px 0 4px">
   <a href="/saved/{{ it.id }}">{{ shorts[loop.index0] }}</a></h3>
  {% set w = it.payload.get('weaknesses') or [] %}
  {% if w %}<ul>{% for x in w %}<li>{{ x }}</li>{% endfor %}</ul>
  {% else %}<p class="sub">特筆すべき弱点は挙がっていません。</p>{% endif %}
 {% endfor %}
</div>

<div class="card" style="margin-top:14px">
 <h2 style="margin-top:0">もう1件くらべる</h2>
 {% if others %}
  <p class="lead">保存済みの物件を、この比較に足せます。</p>
  <ul class="items">
   {% for o in others %}
    <li>
     <div class="body">
      <span class="ttl">{{ o.short }}</span>
      <div class="meta">{{ kindja(o.kind) }}
       {%- if o.price %}　売出 {{ man(o.price) }}{% endif %}</div>
     </div>
     <div style="text-align:right">
      <div class="sc">{{ o.total_score }}<span class="sub">点</span></div>
      <a class="btn ghost sm" href="{{ o.href }}"
        style="margin-top:6px">くらべる</a>
     </div>
    </li>
   {% endfor %}
  </ul>
 {% else %}
  <p class="lead">ほかに保存された物件がありません。
   もう1件診断すると、ここに並べて比べられます。</p>
 {% endif %}
 <p style="margin-top:12px">
  <a class="btn ghost sm" href="/buy">戸建を診断する</a>
  <a class="btn ghost sm" href="/mansion">マンションを診断する</a>
  <a class="btn ghost sm" href="/mypage">保存した物件へ</a></p>
</div>

<div class="card" style="margin-top:14px">
 <p class="sub" style="margin:0">保存した時点の診断結果を並べています。
  公的データも配点も時間とともに変わるため、あとから再計算はしていません。
  日付の離れた結果を比べるときはご注意ください。</p>
</div>
"""


@app.route("/compare")
def compare():
    r = _require_login()
    if r is not None:
        return r
    user = current_user()
    try:
        ids = [int(x) for x in request.args.getlist("id")][:6]
    except ValueError:
        ids = []
    items = saved.get_many(user["id"], ids) if ids else []
    if len(items) < 2:
        body = ('<div class="card"><h1>比べる物件を選んでください</h1>'
                '<p class="lead">2件以上を選ぶと、項目ごとに並べて比べられます。</p>'
                '<a class="btn" href="/mypage">保存した物件へ</a></div>')
        return _account_page("比べる", body, chip="比べる")
    rows, cats, mixed = compare_rows(items)
    # まだ並べていない保存。ここから足せるようにする。
    # 6件を超えると表が読めなくなるので、そのときは出さない。
    others = []
    if len(items) < 6:
        shown = {int(i["id"]) for i in items}
        for r in saved.listing(user["id"]):
            if int(r["id"]) in shown:
                continue
            q = "&".join(f"id={i}" for i in ids + [r["id"]])
            others.append(dict(r, short=short_label(r), href=f"/compare?{q}"))
    body = render_template_string(COMPARE, items=items, rows=rows, cats=cats,
                                  mixed=mixed, kindja=_kindja, man=man,
                                  cols=min(len(items), 3), others=others,
                                  shorts=[short_label(i) for i in items])
    return _account_page("比べる", body, chip="比べる")


# ---- プラン --------------------------------------------------------------
# 2026-11-03から90日パス（1回払い・自動更新なし）。解約の画面は無い。

PLAN_PAGE = """
<div class="card">
 <h1>プラン</h1>
 <p class="lead">いまは<b>{{ 'PRO' if pro else '無料プラン' }}</b>をご利用中です。</p>
{% if comped %}
 <div class="note ok" style="margin-top:14px">
  <b>運営者のアカウントです。</b>PROを無料・期限なしでご利用いただけます。
  請求はありません。解約の手続きも要りません。
 </div>
{% elif not billing %}
 <div class="note warn" style="margin-top:14px">
  <b>PROは試験公開中です。</b>いまのところ料金はいただいていません。
  どなたでも<a href="/pro/diagnose">戸建</a>・<a href="/pro/mansion">マンション</a>・
  <a href="/pro/land">土地</a>の
  詳細診断をお試しいただけます。<br>
  有料でのご提供を始めるときは、事前にこのページでご案内します。
 </div>
{% elif pro and cancel_at %}
 <div class="note" style="margin-top:14px">
  <b>月額のころのご契約です。解約を受け付けました。</b>
  {{ cancel_at[:10] }}まで、これまでどおりPROをご利用いただけます。<br>
  その日以降は自動的に無料プランへ切り替わります。<b>追加の請求はありません。</b>
 </div>
{% elif pro and expires %}
 <div class="note ok" style="margin-top:14px">
  PROをご利用中です。<b>{{ expires_ja }}まで</b>お使いいただけます。<br>
  自動更新はありません。その日を過ぎると無料プランに戻り、
  <b>追加の請求はありません。</b>保存した診断は、そのあともご覧いただけます。
 </div>
 {% if can_buy %}
 <p style="margin-top:14px"><a class="btn" href="/plan/confirm">90日延長する</a></p>
 <p class="sub" style="margin-top:6px">いまの期限の後ろに90日を足します。残りの日数は
  そのまま使えます。</p>
 {% else %}
 <p class="sub" style="margin-top:10px">期限が14日以内になると、この画面から延長できます。</p>
 {% endif %}
 {% if has_customer %}
 <form method="post" action="/plan/billing" style="margin-top:10px">
  <button class="btn ghost sm" type="submit">領収書・お支払いの履歴</button></form>
 {% endif %}
{% elif pro %}
 <div class="note ok" style="margin-top:14px">PROをご利用中です。</div>
{% else %}
 <div class="pricebox">
  <span class="pl">PRO</span>
  <p class="pv">{{ price_label }}</p>
  <ul class="dneed">
   <li>{{ icon("check") }}1回払い</li>
   <li>{{ icon("clock") }}90日間使える</li>
   <li>{{ icon("check") }}自動更新なし</li>
   <li>{{ icon("house") }}物件はいくつでも同じ料金</li>
  </ul>
  <p class="pt"><b>1回払いで、お支払いの完了から90日間使えます。
   自動更新はありません。</b>90日が過ぎると無料プランに戻るだけで、
   解約の手続きも、追加の請求もありません。
   期間が終わっても、保存した診断はそのままご覧いただけます。</p>
  <a class="btn" href="/plan/confirm">PROに申し込む</a>
 </div>
 <p class="sub" style="margin-top:10px">
  <a href="/tokushoho">特定商取引法に基づく表記</a>　・
  <a href="/terms">利用規約</a>　・
  <a href="/privacy">プライバシーポリシー</a></p>
 <!-- 2026-10-18。プランの画面は67回開かれたが、PROを開こうとしたのは3回、
      申し込みは0。値段のすぐ後に、誰のためのものか、何が出てくるかを見せる。 -->
 <h2 style="margin:22px 0 4px">{{ icon("help") }}PROが役に立つのは、こういうとき</h2>
 <div class="fcards">
  <div class="fcard"><p class="fh">{{ icon("clock") }}内見の予約をした</p>
   <p>何を見て、何を聞けばいいかを決めておきたい</p></div>
  <div class="fcard"><p class="fh">{{ icon("doc") }}申込みや契約が近い</p>
   <p>重要事項説明書を、渡される前に読んでおきたい</p></div>
  <div class="fcard"><p class="fh">{{ icon("compare") }}候補を2〜3件に絞った</p>
   <p>諸費用まで含めて、お金の面で比べたい</p></div>
 </div>
 <p class="sub" style="margin-top:8px">まだ探し始めたばかりなら、無料の診断で十分です。
  物件が絞れてきたら、そのときに使ってください。</p>

 <h2 style="margin:22px 0 6px">{{ icon("doc") }}重要事項説明の日に持っていく1冊</h2>
 <p style="margin:0;line-height:1.9">物件ごとに「契約前チェック」をPDFで作ります。
  この物件の点数と注意すること、仲介業者に聞くこと（回答を書き込む欄つき）、
  重要事項説明書で読む欄、諸費用まで含めた資金計画を、1冊にまとめたものです。
  <a href="/sample/finance.pdf">見本（PDF）を開く</a></p>
 <p class="sub" style="margin-top:8px">会員登録（メールアドレスだけ）をすると、
  1物件だけ無料で試せます。お申し込みに、ログインは要りません。</p>

 <h2 style="margin:22px 0 4px">{{ icon("sparkle") }}物件ごとに出てくるもの</h2>
 <div class="fcards c2">
  <div class="fcard"><p class="fh">{{ icon("people") }}聞く</p>
   <p>仲介業者に聞くことの一覧。その物件の築年と、まだ分かっていない項目から
    組み立てます。たとえば「物件状況報告書（告知書）と設備表を見せて
    いただけますか」。</p>
   <div class="facts"><a href="/guide/nakai-gyousha-ni-kiku-koto">どんな質問が並ぶか</a></div></div>
  <div class="fcard"><p class="fh">{{ icon("doc") }}読む</p>
   <p>重要事項説明書で、その物件で効く欄。区域やハザードに当たった欄を足し、
    根拠の条文をつけて並べます。</p>
   <div class="facts"><a href="#juyo">並ぶ欄の一覧</a></div></div>
  <div class="fcard"><p class="fh">{{ icon("wallet") }}計算する</p>
   <p>諸費用・金利が上がった場合・住宅ローン控除まで入れた資金計画。
    契約前チェック（PDF）に入ります。</p>
   <div class="facts"><a href="/sample/finance">3,180万円の中古戸建の見本</a></div></div>
  <div class="fcard"><p class="fh">{{ icon("check") }}直す</p>
   <p>内見や書類で分かったことを入れると、点数に反映されます。
    採点の仕方は無料と同じで、甘くなることはありません。</p></div>
 </div>
 <p style="margin-top:16px">
  <a class="btn" href="/plan/confirm">PROに申し込む</a></p>
{% endif %}

 <h2 style="margin:22px 0 0">{{ icon("compare") }}無料とPROのちがい</h2>

 <div class="tablewrap"><table class="cmp">
  <thead><tr><th class="rowlbl">できること</th><th>無料</th><th>PRO</th></tr></thead>
  <tbody>
   <tr><th class="rowlbl">購入診断（戸建・マンション・土地）</th><td data-name="無料">○</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">診断結果の保存</th><td data-name="無料">{{ free_limit }}件</td>
    <td data-name="PRO">{% if pro_limit %}{{ pro_limit }}件{% else %}無制限{% endif %}</td></tr>
   <tr><th class="rowlbl">保存した物件の比較</th><td data-name="無料">○</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">土地：建てられる家の大きさ<span class="sub"
     style="display:block;font-weight:400">延床と建築面積の上限・前面道路による容積率の制限</span></th>
    <td data-name="無料">○</td><td data-name="PRO">角地・地区計画も</td></tr>
   <tr><th class="rowlbl">土地：近隣の坪単価の分布</th>
    <td data-name="無料">町名で</td><td data-name="PRO">条件を揃えて</td></tr>
   <tr><th class="rowlbl">詳細診断（PRO）</th><td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">土地：つなぎ融資の利息と、支払いの時系列<span class="sub"
     style="display:block;font-weight:400"><a href="#tochi">中身を見る</a></span></th>
    <td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">土地：現地と書類の確認（19項目）</th><td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">土地：重要事項説明書の、どこを見るか<span class="sub"
     style="display:block;font-weight:400"><a href="/sample/land">見本の診断を見る</a></span></th>
    <td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">仲介業者に聞くことの一覧</th><td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">重要事項説明書で確認すること<span class="sub"
     style="display:block;font-weight:400"><a href="#juyo">中身を見る</a></span></th>
    <td data-name="無料">—</td><td data-name="PRO">○</td></tr>
   <tr><th class="rowlbl">詳細な資金計画（PDF）<span class="sub"
     style="display:block;font-weight:400"><a href="/sample/finance">見本を見る</a></span></th>
    <td data-name="無料">—</td><td data-name="PRO">○</td></tr>
  </tbody>
 </table></div>

 <div class="card" id="tochi" style="margin-top:14px">
  <h2 style="margin-top:0">{{ icon("land") }}土地（注文住宅）で、PROが足すもの</h2>
  <p class="lead">建売やマンションは、決済の日に住宅ローンが実行されて
   その日に終わります。<b>注文住宅は終わりません。</b>土地の決済から
   建物の完成まで半年〜1年あり、その間は住宅ローンが実行されないので、
   土地代金と工事の前払い金を<b>つなぎ融資で立て替える</b>ことになります。
   その利息は、住宅ローンの返済とは別にかかります。</p>

  <p style="margin:14px 0 4px"><b>お金の流れ</b></p>
  <ul style="margin:0;padding-left:1.2em">
   <li>つなぎ融資の利息（実行ごとの金額・日数・利息）</li>
   <li>いつ・いくら手元から出ていくかの時系列。<b>手付金は融資の前に
    現金で払う</b>ことも並べます</li>
   <li>総額の積み上げ（土地＋本体＋付帯＋外構＋諸費用＋つなぎ利息）</li>
  </ul>

  <p style="margin:14px 0 4px"><b>現地と書類で確かめること</b></p>
  <ul style="margin:0;padding-left:1.2em">
   <li>ライフライン … 上下水道・ガスが引き込み済みか、本管が来ているか</li>
   <li>地盤と造成 … 地盤調査の結果、擁壁の検査済証、道路との高低差</li>
   <li>建てられる形 … 角地の指定、防火の指定、高度地区、地区計画</li>
   <li>買えるかどうか … 地目、埋蔵文化財包蔵地、私道の掘削承諾、境界確定</li>
  </ul>
  <p class="sub" style="margin-top:10px">
   <b>地目が農地なら、届出で済むのか許可が要るのかまで出します</b>
   （農地法4条・5条。市街化区域かどうかで変わります）。埋蔵文化財包蔵地は
   着工の60日前までに届出が要ります（文化財保護法93条）。どちらも、
   いつ着工できるかに直接効きます。</p>
  <p class="sub" style="margin-top:10px">
   <b>費用の目安は出しません。</b>地盤改良・解体・引き込みの費用には
   公的な統計がありません。探したうえで見つからなかったので、
   根拠のない相場を書く代わりに「いまは誰にも分からない」と出し、
   確認先だけをお伝えします。</p>
 </div>

 <div class="card" id="juyo" style="margin-top:14px">
  <h2 style="margin-top:0">{{ icon("doc") }}「重要事項説明書で確認すること」の中身</h2>
  <p class="lead">重要事項説明書は契約の直前に渡され、その場で読み上げられます。
   30ページ近いものを初めて見て、聞きながら判断するのは無理があります。
   <b>診断で分かったことから、この物件で効く欄を、根拠の条文つきで先に並べます。</b></p>
  {% for group, items in juyo %}
  <p style="margin:14px 0 4px"><b>{{ group }}</b></p>
  <ul style="margin:0;padding-left:1.2em">
   {% for it in items %}<li>{{ it }}</li>{% endfor %}
  </ul>
  {% endfor %}
  <p class="sub" style="margin-top:14px">
   該当しない区域の欄は出しません。並べる意味が無くなるためです。
   <b>良し悪しは書きません。</b>どこに何が書かれるかまでです。
   条文は e-Gov 法令検索で確かめています。</p>
 </div>

 <p style="margin-top:14px"><a class="btn ghost sm" href="/mypage">マイページへ</a></p>
</div>
"""


# ---- 申込の最終確認画面 --------------------------------------------------
# 特定商取引法（令和4年6月施行）は、注文確定の直前画面に
#   ①分量 ②販売価格・対価 ③支払の時期・方法 ④提供時期
#   ⑤申込みの撤回・解除に関すること ⑥申込期間（定めがある場合）
# を表示することを義務づけている。表示が無い、または誤認させる表示をした
# 場合、誤認して申し込んだ人は契約を取り消せる。
# ①は利用できる期間（90日・いつまでか）。⑤は「顧客が見やすい位置に」と
# されているので、規約へのリンクではなくこの画面に書く。
# ⑥は期間限定販売ではないため該当しない。
PLAN_CONFIRM = """
<div class="card">
 <a href="/plan" style="font-size:14px">← プランへもどる</a>
 <h1 style="margin-top:10px">お申込み内容の確認</h1>
 <p class="lead">下記の内容でお申込みになります。
  内容をご確認のうえ、いちばん下のボタンを押してください。</p>

 <div class="tablewrap"><table class="cmp">
  <tbody>
   <tr><th class="rowlbl">内容</th>
    <td>HOME INDEX PRO　90日パス{% if extend %}（延長）{% endif %}<br>
     <span class="sub">期間中、詳細診断・仲介業者に聞くことの一覧・
      重要事項説明書で確認することの一覧・契約前チェック（資金計画を含むPDF）を
      ご利用いただけます。診断の回数に制限はありません。
      {% if pro_limit %}診断結果の保存は{{ pro_limit }}件までです。{% else %}診断結果の保存にも件数の制限はありません。{% endif %}</span></td></tr>
   <tr><th class="rowlbl">利用期間</th>
    <td><b>{% if extend %}いまの期限の後ろに90日{% else %}お支払いの完了から90日間{% endif %}
     （{{ until_ja }}まで）</b></td></tr>
   <tr><th class="rowlbl">料金</th>
    <td><b>{{ price_label }}</b></td></tr>
   <tr><th class="rowlbl">支払総額</th>
    <td><b>{{ "{:,}".format(price_yen) }}円（税込）。これ以外の請求はありません。</b></td></tr>
   <tr><th class="rowlbl">支払方法</th><td>クレジットカード</td></tr>
   <tr><th class="rowlbl">支払時期</th>
    <td>お申込み時に1回だけ。<b>自動更新はありません。</b></td></tr>
   <tr><th class="rowlbl">提供時期</th>
    <td>決済の完了後、ただちにご利用いただけます。</td></tr>
   <tr><th class="rowlbl">期間の終了</th>
    <td>90日が過ぎると、自動的に無料プランに戻ります。<b>解約の手続きは要りません。</b></td></tr>
   <tr><th class="rowlbl">取消し・返金</th>
    <td>お支払いの完了後の取消し・返金はお受けしておりません。<br>
     <span class="sub">本サービスは役務の提供であり、性質上、返品はできません。</span></td></tr>
   <tr><th class="rowlbl">期間終了後の保存データ</th>
    <td>消去されません。無料プランの{{ free_limit }}件を超えている分も、
     引き続きご覧いただけます（新たな保存はできません）。</td></tr>
  </tbody>
 </table></div>

 <p class="sub" style="margin-top:14px">
  <a href="/tokushoho">特定商取引法に基づく表記</a>　・
  <a href="/terms">利用規約</a>　・
  <a href="/privacy">プライバシーポリシー</a></p>

 {% if guest %}
 <p class="note" style="margin-top:14px">ログインは要りません。<b>メールアドレスは、
  次の決済の画面で入力していただきます。</b>お支払いが済むと、そのアドレスで
  会員を作り、この端末ではそのままPROをお使いいただけます。パスワードは
  ありません。ほかの端末からは、そのアドレスに届くリンクでログインします。</p>
 {% endif %}
 <form method="post" action="/plan/subscribe" style="margin-top:16px">
  <button class="btn" type="submit">上記に同意して支払いへ進む</button>
 </form>
 <p class="sub" style="margin-top:8px">
  次の決済の画面でお支払いを確定すると、契約が成立します。</p>
</div>
"""


@app.route("/plan")
def plan_page():
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    _seen("plan_view")
    u = current_user()
    body = render_template_string(
        PLAN_PAGE, pro=accounts.is_pro(u), comped=accounts.is_comped(u),
        billing=billing_on(),
        cancel_at=(u or {}).get("plan_cancel_at"),   # 未ログインでも開ける
        price_label=price_now()[1],
        expires=(u or {}).get("plan_expires_at"),
        expires_ja=_until_ja((u or {}).get("plan_expires_at")),
        can_buy=_can_buy(u),
        has_customer=bool((u or {}).get("stripe_customer_id")),
        free_limit=saved.FREE_LIMIT, pro_limit=saved.PRO_LIMIT,
        juyo=disclosure.catalogue())
    return _account_page(
        "プラン", body, chip="プラン", indexable=True,
        desc="HOME INDEXの料金です。購入診断・診断結果の保存・物件の比較は"
             "無料。PROでは詳細診断、仲介業者に聞くことの一覧、重要事項説明書で"
             "確認することの一覧、詳細な資金計画のPDFをご利用いただけます。")


@app.route("/plan/confirm")
def plan_confirm():
    """申込の最終確認画面（特定商取引法の表示義務を満たす画面）。"""
    # 2026-10-23。ログインを先に求めない。メールアドレスは決済の画面で
    # 入れてもらい、支払いのあとで会員を作る（plan_done / Webhook）。
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    if not billing_on():
        from flask import abort
        abort(404)
    u = current_user()
    if not _can_buy(u):
        return redirect("/plan")
    _did("plan_confirm")
    body = render_template_string(
        PLAN_CONFIRM, price_label=price_now()[1], price_yen=price_now()[0],
        until_ja=_pass_until(u), extend=accounts.is_pro(u),
        free_limit=saved.FREE_LIMIT, pro_limit=saved.PRO_LIMIT,
        guest=not u)
    return _account_page("お申込みの確認", body, chip="プラン")


@app.route("/plan/subscribe", methods=["POST"])
def plan_subscribe():
    """Stripe Checkout を開く。カード番号はこのサーバーを通らない。"""
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    if not billing_on():
        from flask import abort
        abort(404)
    u = current_user()       # ログインしていなくてよい（2026-10-23）
    if not _can_buy(u):
        return redirect("/plan")
    base = request.url_root.rstrip("/")
    _did("checkout")
    try:
        url = billing.checkout_url(
            email=(u or {}).get("email"), user_id=(u or {}).get("id"),
            success_url=f"{base}/plan/done?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/plan/confirm",
            customer_id=(u or {}).get("stripe_customer_id") or None)
    except Exception as e:
        # 決済側の不調をそのまま500にしない。押した人には何が起きたかを
        # 伝え、こちらはログで拾う。
        print(f"[stripe] checkout failed: {e}")
        body = ('<div class="card"><h1>お手続きを開始できませんでした</h1>'
                '<p class="lead">決済サービスに接続できませんでした。'
                'お手数ですが、時間をおいてもう一度お試しください。'
                '続くようでしたらお問い合わせください。</p>'
                '<a class="btn ghost" href="/plan">プランへもどる</a></div>')
        return _account_page("エラー", body, chip="プラン"), 503
    return redirect(url, code=303)


def _checkout_email(sess) -> str:
    details = _sv(sess, "customer_details") or {}
    return accounts.normalize_email(
        _sv(details, "email") or _sv(sess, "customer_email") or "")


def _plan_done_guest(session_id):
    """ログインせずに申し込んだ人が、決済から戻ってきた画面。

    URLのセッションIDは信用しない。支払いが済んだかと、メールアドレスは
    Stripeに聞く。**この端末でそのままログインさせるのは、会員がこの
    決済で初めて作られ、まだ一度もログインしていないときだけ。**
    すでにある会員のメールアドレスで払われた場合は、他人のアドレスで
    払って乗っ取ることができてしまうので、ログイン用のリンクをメールで
    送り、本人に開いてもらう。
    """
    def page(lead):
        body = ('<div class="card"><h1>お申込みありがとうございます</h1>'
                f'<p class="lead">{lead}</p>'
                '<a class="btn" href="/pro">PROを使う</a>　'
                '<a class="btn ghost" href="/plan">プランを見る</a></div>')
        return _account_page("お申込み完了", body, chip="プラン")

    wait = ("決済の確認をしています。反映まで少し時間がかかることがあります。"
            "お申し込みのメールアドレスで、ログインしてください。")
    if not session_id or not billing.enabled():
        return page(wait)
    try:
        sess = billing.checkout_session(session_id)
    except Exception as e:
        print(f"[stripe] checkout lookup failed: {e}")
        return page(wait)
    if _sv(sess, "payment_status") != "paid":
        return page(wait)
    email = _checkout_email(sess)
    if not accounts.valid_email(email):
        return page(wait)
    u = accounts.ensure_user(email)
    try:
        # 同じ決済を二度は付けない（grant_pass）ので、Webhookが先に
        # 届いていても、ここで呼んでよい。
        _apply_stripe_event("checkout.session.completed", sess)
    except Exception as e:
        print(f"[stripe] catch-up failed: {e}")
    u = accounts.get_user(u["id"])
    sid = _sv(sess, "id")
    fresh = (not u.get("last_login_at") and sid
             and sid in (u.get("plan_pass_sessions") or "").split()
             and not _sv(sess, "client_reference_id"))
    if fresh:
        session.clear()
        session["uid"] = u["id"]
        session.permanent = True
        accounts.mark_logged_in(u["id"])
        return page(f"PROをご利用いただけます。{html.escape(email)} で会員を"
                    "作りました。ほかの端末からは、このアドレスでログイン"
                    "してください（届くリンクを開くだけです）。")
    try:
        token = accounts.issue_login_token(email)
        link = urllib.parse.urljoin(request.url_root,
                                    f"login/{token}?next=/pro")
        mailer.send_login_link(email, link, accounts.TOKEN_TTL_MIN)
    except Exception as e:
        print(f"[login] mail after checkout failed: {e}")
    return page(f"{html.escape(email)} は、すでに会員として登録されていました。"
                "ログイン用のリンクをそのアドレスにお送りしたので、メールの"
                "リンクを開いてください。PROはそのアカウントで使えます。")


@app.route("/plan/done")
def plan_done():
    """Checkout から戻ってきた画面。

    ここではプランを上げない。上げるのは署名を確かめた Webhook だけ。
    戻る前にブラウザを閉じる人がいるし、このURLは誰でも開ける。
    """
    if not accounts_on():
        return _account_page("準備中", _OFF_BODY)
    u = current_user()
    if not u:
        return _plan_done_guest(request.args.get("session_id"))
    # 延長のときは、払う前からPRO。PROかどうかでは判断できないので毎回聞く。
    _catch_up_from_checkout(u, request.args.get("session_id"))
    u = accounts.get_user(u["id"])
    pro = accounts.is_pro(u)
    until = _until_ja(u.get("plan_expires_at"))
    body = ('<div class="card"><h1>お申込みありがとうございます</h1>'
            + (f'<p class="lead">PROをご利用いただけます。<b>{until}まで</b>です。'
               '自動更新はありません。</p>'
               if pro and until else
               '<p class="lead">PROをご利用いただけます。</p>'
               if pro else
               '<p class="lead">決済の確認をしています。反映まで少し時間が'
               'かかることがあります。数分たっても切り替わらない場合は、'
               'お問い合わせください。</p>')
            + '<a class="btn" href="/pro">PROを使う</a>　'
              '<a class="btn ghost" href="/plan">プランを見る</a></div>')
    return _account_page("お申込み完了", body, chip="プラン")


@app.route("/plan/billing", methods=["POST"])
def plan_billing():
    """支払いの履歴と領収書（Stripeの画面へ）。"""
    r = _require_login()
    if r is not None:
        return r
    u = current_user()
    cid = u.get("stripe_customer_id")
    if not billing_on() or not cid:
        return redirect("/plan")
    base = request.url_root.rstrip("/")
    try:
        return redirect(billing.portal_url(cid, f"{base}/plan"), code=303)
    except Exception as e:
        print(f"[stripe] portal failed: {e}")
        return redirect("/plan")


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    """決済の結果を受け取る。プランが動くのはここだけ。

    署名を検証しないと、誰でもPOSTでPROになれる。検証に失敗したものは
    400で返す（Stripeは再送してくれる）。
    """
    sig = request.headers.get("Stripe-Signature", "")
    try:
        event = billing.verify_event(request.get_data(), sig)
    except Exception as e:
        print(f"[stripe] bad webhook: {e}")
        return "bad signature", 400

    kind = event["type"]
    obj = event["data"]["object"]
    try:
        _apply_stripe_event(kind, obj)
    except Exception as e:
        # 落ちたまま200を返すと、Stripeは成功と見なして再送しない。
        # 500で返して再送してもらう。
        print(f"[stripe] handling {kind} failed: {e}")
        return "error", 500
    return "", 200


def _sv(obj, key, default=None):
    """Stripeのオブジェクトからも、ふつうのdictからも値を取る。

    stripe-python の Session や Subscription は dict ではない。
    obj.get(...) を呼ぶと AttributeError を投げる（15.x で確認）。
    Webhookで届くのはこのオブジェクトなので、ここを間違えると
    受け取った瞬間に500になり、支払いがプランに反映されない。

    テストからは素のdictを渡したいので、両方に効く形にしておく。
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _apply_pass(sess):
    """90日パスの支払いを、会員のプランに落とす。

    Webhookと戻り画面の両方から呼ばれる。同じ決済で二度延ばさないのは
    accounts.grant_pass が受け持つ。
    """
    if _sv(sess, "payment_status") != "paid":
        return
    uid = _sv(sess, "client_reference_id")
    if not uid:
        # ログインせずに申し込んだ人。決済の画面で入れたメールアドレスで
        # 会員を引く。居なければ作る。
        email = _checkout_email(sess)
        if not accounts.valid_email(email):
            print("[stripe] checkout without client_reference_id or email")
            return
        u = accounts.ensure_user(email)
        if u.get("_is_new"):
            _bump("signup")
        uid = u["id"]
    before = accounts.get_user(uid)
    if _sv(sess, "customer"):
        accounts.set_stripe_ids(uid, _sv(sess, "customer"))
    if accounts.grant_pass(uid, _sv(sess, "id"), PASS_DAYS):
        _bump("pro_start")
        if accounts.bought_before(before):
            _bump("pro_again")


def _catch_up_from_checkout(user, session_id):
    """Webhookがまだ届いていないときの保険。

    正はWebhook。ただ、Webhookの設定を取り違えていたり、届くのが遅れ
    たりすると、払った人が「PROになっていない」画面を見ることになる。
    それが一番まずいので、戻ってきた人については、こちらからStripeに
    「この決済は済んでいるか」を聞きに行く。

    URLのセッションIDは信用しない。信用するのはStripeの答えのほうで、
    しかも client_reference_id がログイン中の本人と一致するときだけ
    適用する。他人のセッションIDを貼っても何も起きない。
    """
    if not session_id or not billing.enabled():
        return
    try:
        sess = billing.checkout_session(session_id)
    except Exception as e:
        print(f"[stripe] checkout lookup failed: {e}")
        return
    if _sv(sess, "payment_status") != "paid":
        return
    if str(_sv(sess, "client_reference_id") or "") != str(user["id"]):
        print("[stripe] session does not belong to this user")
        return
    try:
        _apply_stripe_event("checkout.session.completed", sess)
    except Exception as e:
        print(f"[stripe] catch-up failed: {e}")


def _apply_stripe_event(kind, obj):
    """イベントを会員のプランに落とす。知らないイベントは何もしない。"""
    if kind == "checkout.session.completed" and _sv(obj, "mode") == "payment":
        _apply_pass(obj)
        return

    if kind == "checkout.session.completed":
        # 月額のころのCheckout。新しくは作らない（2026-11-03）。
        uid = _sv(obj, "client_reference_id")
        cust = _sv(obj, "customer")
        sub_id = _sv(obj, "subscription")
        if not uid:
            # ログインせずに申し込んだ人（2026-10-23から）。決済の画面で
            # 入れたメールアドレスで会員を引く。居なければ作る。
            email = _checkout_email(obj)
            if not accounts.valid_email(email):
                print("[stripe] checkout without client_reference_id or email")
                return
            u = accounts.ensure_user(email)
            if u.get("_is_new"):
                _bump("signup")
            uid = u["id"]
        accounts.set_stripe_ids(uid, cust, sub_id)
        expires = None
        if sub_id:
            try:
                expires = billing.period_end(billing.subscription(sub_id))
            except Exception as e:
                print(f"[stripe] period lookup failed: {e}")
        accounts.set_plan(uid, accounts.PLAN_PRO, expires)
        accounts.set_cancel_at(uid, None)     # 再開なら解約予定を消す
        _bump("pro_start")
        return

    if kind in ("customer.subscription.updated",
                "customer.subscription.created"):
        u = accounts.user_by_customer(_sv(obj, "customer"))
        if not u:
            return
        accounts.set_stripe_ids(u["id"], subscription_id=_sv(obj, "id"))
        # active / trialing のあいだはPRO。支払いが止まれば free に落ちる。
        active = _sv(obj, "status") in ("active", "trialing")
        plan = accounts.PLAN_PRO if active else accounts.PLAN_FREE
        end = billing.period_end(obj)
        accounts.set_plan(u["id"], plan, end)
        # Stripe側（ポータルや管理画面）で解約された場合もここに来る。
        # cancel_at_period_end を見ておけば、画面の表示がずれない。
        accounts.set_cancel_at(
            u["id"], end if _sv(obj, "cancel_at_period_end") else None)
        return

    if kind == "customer.subscription.deleted":
        u = accounts.user_by_customer(_sv(obj, "customer"))
        if not u:
            return
        # 期間末に到達しての削除。ここで期限も消す。
        accounts.set_plan(u["id"], accounts.PLAN_FREE, None)
        accounts.set_cancel_at(u["id"], None)
        accounts.set_stripe_ids(u["id"], subscription_id="")
        return


# ---- コピーの仕方 ----------------------------------------------------
# SUUMOやアットホームのスマホアプリは、画面の文字をそのまま選択できない。
# 「コピペしてください」とだけ書いても、アプリしか使っていない人はそこで
# 止まってしまう。回避のしかたを1ページにまとめて、フォームから案内する。

COPY_GUIDE = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>物件情報のコピーの仕方｜HOME INDEX</title>
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/copy-guide">
<meta name="description" content="SUUMOやアットホームのスマホアプリで文字がコピーできないときの対処。スクリーンショットから文字を読み取ってコピーする手順を、iPhone・Androidそれぞれで説明します。">
FONT_LINK_PLACEHOLDER
<style>
MANSION_CSS_PLACEHOLDER
 /* 手順の中の補足。本文より一段落として、読み飛ばせるようにする。 */
 .step .fine{font-size:13px; color:var(--sub); line-height:1.8; margin-top:6px}
 .step .fine a{color:var(--pin)}
 .cta-mid{margin-top:26px; justify-content:center}
 .steps{counter-reset:s; display:grid; gap:14px; margin:14px 0 0}
 .step{display:grid; grid-template-columns:30px 1fr; gap:14px}
 .step .n{width:30px;height:30px;border-radius:50%;background:#111;color:#fff;
   font-size:14px;font-weight:700;display:flex;align-items:center;
   justify-content:center;margin-top:2px}
 .step h3{font-size:15px;margin:4px 0 4px}
 .step p{margin:0;font-size:14px;color:var(--sub);line-height:1.85}
 .fig{margin:6px 0 0}
 .fig svg{display:block;width:100%;height:auto}
 .os{border:1px solid var(--line);border-radius:12px;padding:16px;margin-top:12px}
 .os h3{margin:0 0 6px;font-size:15px}
</style></head><body>
BRAND_BAR
<div class="wrap">
 <a href="/buy" style="color:#111;font-size:14px">← 診断にもどる</a>
 <h1>物件情報のコピーの仕方</h1>
 <p class="aim">SUUMOやアットホームの<b>スマホアプリは、画面の文字をそのまま選択できません</b>。
  「コピーして貼り付けてください」と言われても手が止まってしまうので、
  やり方をまとめました。</p>

 <div class="card">
  <h2 style="font-size:16px;margin:0 0 4px">まずこれを試してください</h2>
  <p class="hint" style="margin-bottom:10px">アプリではなく<b>ブラウザ</b>（Safari・Chrome）で
   同じ物件ページを開くと、文字を普通に選択してコピーできます。
   アプリの共有ボタンから「ブラウザで開く」を選ぶのが早いです。<br>
   これができるなら、以下の手順は不要です。</p>
 </div>

 <div class="card">
  <h2 style="font-size:16px;margin:0 0 4px">アプリしか使えないときは、画面を撮ってから文字を読み取る</h2>
  <p class="hint">スマホには、写真の中の文字を認識してコピーする機能が入っています。
   物件ページを撮影して、その写真から文字を取り出します。</p>
  <div class="fig">COPY_FLOW_SVG</div>

  <div class="steps">
   <div class="step"><span class="n">1</span><div>
    <h3>物件ページを表示したまま、スクリーンショットを撮る</h3>
    <p>価格・所在地・面積・築年・駅からの徒歩分が写るようにしてください。
     1枚に収まらなければ、スクロールして複数枚に分けて構いません。</p></div></div>
   <div class="step"><span class="n">2</span><div>
    <h3>写真から文字を読み取る</h3>
    <p>端末ごとの手順は下にまとめています。</p></div></div>
   <div class="step"><span class="n">3</span><div>
    <h3>読み取った文字をコピーして、診断の貼り付け欄に貼る</h3>
    <p>複数枚に分けた場合は、続けて貼り付けてください。順番は問いません。</p></div></div>
  </div>

  <div class="os">
   <h3>iPhone の場合</h3>
   <p class="hint">写真アプリでスクリーンショットを開き、<b>文字の部分を長押し</b>します。
    または画面の隅に出る<b>テキスト認識のアイコン</b>を押すと、文字が選べる状態になります。
    そのまま範囲を選んで「コピー」。<br>
    日本語の読み取りは iOS 16 以降で使えます。うまくいかない場合は、
    次のGoogleアプリを使う方法をお試しください。</p>
  </div>

  <div class="os">
   <h3>Android の場合</h3>
   <p class="hint">Google フォトでスクリーンショットを開き、下部の<b>「レンズ」</b>を押します。
    文字が認識されたら、範囲を選んで「テキストをコピー」。<br>
    機種によっては、スクリーンショットを撮った直後に出る通知から
    直接コピーできることもあります。</p>
  </div>

  <div class="os">
   <h3>パソコンの場合</h3>
   <p class="hint">ブラウザで物件ページを開き、必要な範囲をドラッグして選択し、
    Ctrl+C（Macは⌘+C）でコピーしてください。</p>
  </div>
 </div>

 <div class="card">
  <h2 style="font-size:16px;margin:0 0 4px">読み取りがうまくいかないときは</h2>
  <p class="hint"><b>販売図面のPDFがあれば、開いて文字を選択・コピーし、
   診断画面の貼り付け欄に貼ってください。</b>物件ページの文章より項目がそろって
   いることが多く、こちらのほうが確実です。<br>
   <b>文字が選択できないPDF</b>は、紙をスキャンした画像です。この場合、中身は
   画像なので文字を取り出せません。<br>
   どちらも難しければ、<b>手入力でも構いません</b>。
   <b>所在地と価格だけで診断できます</b>（土地は所在地・価格・敷地面積）。
   面積・築年・駅からの徒歩分などを足すほど、点の確からしさ
   （情報充足度）が上がります。</p>
 </div>

 <div class="card">
  <h2 style="font-size:16px;margin:0 0 4px">コピーする範囲</h2>
  <p class="hint">物件ページの説明文をまるごと貼っていただいて構いません。
   多すぎて困ることはありません。読み取れなかった項目は、貼り付けたあとの画面で
   手直しできます。<br><br>
   なお解析するのは、<b>ご自身がコピーした情報</b>です（私的利用の範囲）。
   URLを送信して物件ページを自動で読みにいくことはしていません。</p>
 </div>

 <a class="cta" href="/buy" style="display:block;text-align:center;margin-top:18px;
   padding:15px;background:#111;color:#fff;border-radius:10px;font-weight:700;
   text-decoration:none">戸建の診断にもどる</a>
 <a class="cta" href="/mansion" style="display:block;text-align:center;margin-top:10px;
   padding:15px;background:#eef2f7;color:#111;border-radius:10px;font-weight:700;
   text-decoration:none">マンションの診断にもどる</a>
 <a class="cta" href="/land" style="display:block;text-align:center;margin-top:10px;
   padding:15px;background:#eef2f7;color:#111;border-radius:10px;font-weight:700;
   text-decoration:none">土地の診断にもどる</a>
</div></body></html>
"""


def _copy_flow_svg():
    """スクリーンショットから文字を取り出す流れの図。

    画像ファイルではなくSVGにしてあるので、拡大しても崩れず、
    スマホの細い画面でも読める。
    """
    phones = [
        (0, "アプリの物件ページ", "文字を選べない"),
        (1, "スクリーンショット", "画面を撮る"),
        (2, "文字を読み取る", "長押し／レンズ"),
        (3, "診断に貼り付け", "コピーして貼る"),
    ]
    out = ['<svg viewBox="0 0 640 200" role="img" aria-label="'
           'アプリの物件ページをスクリーンショットで撮り、写真から文字を読み取って'
           'コピーし、診断の貼り付け欄に貼るまでの流れ。">']
    for i, title, note in phones:
        x = 12 + i * 158
        out.append(f'<rect x="{x}" y="18" width="96" height="132" rx="12" '
                   'fill="none" stroke="#c7cfd8" stroke-width="2"/>')
        out.append(f'<rect x="{x + 34}" y="24" width="28" height="5" rx="2.5" '
                   'fill="#c7cfd8"/>')
        # 画面の中身をそれらしく数本の線で表す
        for j in range(4):
            w = [64, 52, 70, 44][j]
            fill = "#14395c" if (i == 2 and j in (1, 2)) else "#e1e5eb"
            out.append(f'<rect x="{x + 14}" y="{44 + j * 18}" width="{w}" '
                       f'height="9" rx="4.5" fill="{fill}"/>')
        if i == 2:
            out.append(f'<rect x="{x + 10}" y="{58}" width="{76}" height="{34}" '
                       'rx="6" fill="none" stroke="#e0a83f" stroke-width="2"/>')
        out.append(f'<text x="{x + 48}" y="170" text-anchor="middle" '
                   'font-size="12" font-weight="700" fill="#14181d">'
                   f'{title}</text>')
        out.append(f'<text x="{x + 48}" y="187" text-anchor="middle" '
                   f'font-size="11" fill="#68707b">{note}</text>')
        if i < 3:
            ax = x + 108
            out.append(f'<path d="M{ax} 84 h30 M{ax + 24} 78 l6 6 -6 6" '
                       'fill="none" stroke="#c7cfd8" stroke-width="2" '
                       'stroke-linecap="round" stroke-linejoin="round"/>')
    out.append("</svg>")
    return "".join(out)


COPY_GUIDE = (COPY_GUIDE
              .replace("COPY_FLOW_SVG", _copy_flow_svg())
              .replace("MANSION_CSS_PLACEHOLDER", _FORM_CSS)
              .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
              .replace("BRAND_BAR", brand_bar("コピーの仕方"))
              .replace("</div></body></html>",
                       FOOTER + "</div></body></html>"))


@app.route("/copy-guide")
def copy_guide():
    """物件情報のコピーの仕方。フォームの注意書きから案内している。

    テンプレートとして描く。以前は文字列のまま返していて、canonical が
    「{{ request.url_root... }}/copy-guide」のまま出ていた。Google はそれを
    相対URLとして読み、存在しないページ（404）として報告していた
    （2026-10-23、Search Console で見つけた）。
    """
    return render_template_string(COPY_GUIDE)


PRO_FINANCE_FORM = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
<title>詳細な資金計画｜HOME INDEX PRO</title>
<meta name="description" content="仲介手数料・印紙税・登録免許税・不動産取得税・司法書士報酬・火災保険を積み上げ、金利上昇・繰上返済・住宅ローン控除・引渡日の精算まで試算します。">
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/pro/finance">
<style>
 :root{--bg:#f5f7fa;--card:#fff;--ink:#1f2937;--sub:#5f6773;--acc:#111111;--line:#e5e5e5}
 *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--ink);
  font-family:-apple-system,"Segoe UI","Hiragino Kaku Gothic ProN",Meiryo,sans-serif}
 .wrap{max-width:760px;margin:0 auto;padding:20px 16px}
 h1{font-size:21px;margin:8px 0 2px} .lead{color:var(--sub);margin:0 0 16px;font-size:13.5px;line-height:1.8}
 .card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px;margin-bottom:16px}
 h2{font-size:14px;margin:0 0 4px;letter-spacing:.04em}
 .h2sub{font-size:12px;color:var(--sub);margin:0 0 10px}
 label{display:block;font-size:12.5px;color:var(--sub);margin:11px 0 4px}
 input,select{width:100%;padding:12px;border:1px solid var(--line);border-radius:9px;
  font-size:16px;font-family:inherit;background:#fff}
 .row{display:flex;gap:12px}.row>div{flex:1;min-width:0}
 .hint{font-size:11.5px;color:var(--sub);margin-top:3px;line-height:1.7}
 button{margin-top:18px;width:100%;padding:15px;background:var(--acc);color:#fff;border:0;
  border-radius:10px;font-size:16px;font-weight:600;cursor:pointer;min-height:50px}
 button:hover{background:#333}
 .tag{display:inline-block;font-size:10.5px;font-weight:700;letter-spacing:.06em;
  background:#e5e5e5;color:#111;border-radius:999px;padding:3px 9px;margin-left:6px}
 BRAND_CSS_PLACEHOLDER
 @media (max-width:560px){.row{flex-direction:column;gap:0}}
</style></head><body>
BRAND_BAR
<div class="wrap">
 {{ diag_intro("pro_finance") }}
 TRIAL_NOTE_PLACEHOLDER
 {% if banner %}<p style="background:#eef4fa;border:1px solid #cddcea;border-radius:10px;padding:12px 14px;font-size:14px;line-height:1.8;margin:12px 0">{{banner|safe}}</p>{% endif %}

 <form method="post" action="/pro/finance">
  <input type="hidden" name="dx" value="{{v.dx}}">
  <div class="card">
   <h2>物件と価格</h2>
   <p class="h2sub">金額はすべて万円で入力してください</p>
   <div class="row">
    <div><label>売買価格（万円・必須）</label>
     <input name="price" id="price" value="{{v.price}}" placeholder="例）3480" required></div>
    <div><label>種別</label>
     <select name="newbuild" id="newbuild">
      <option value="0" {{'selected' if not v.newbuild else ''}}>中古</option>
      <option value="1" {{'selected' if v.newbuild else ''}}>新築建売</option>
     </select>
     <div class="hint">新築のときだけ表題登記・保存登記を計上します</div></div>
   </div>
   <div id="ratio_block">
    <label>土地の割合（％）</label>
    <input name="land_ratio" id="land_ratio" value="{{v.land_ratio}}" placeholder="60">
    <div class="hint">売買価格を土地と建物に振り分ける割合です。下の内訳が自動で入ります。
     実際の内訳が分かる場合は、下の欄を直接書き換えてください。<br>
     <b>【築{{old_years}}年以上の建物については{{old_ratio}}％以下推奨】</b></div>
   </div>
   <div id="newbuild_block" class="hint" style="display:none;margin-top:11px">
    新築建売は建物を一律 <b>{{nb_building}}万円</b> とし、売買価格から差し引いた額を土地価格とします。
    実際の内訳が分かる場合は、下の欄を直接書き換えてください。</div>
   <div class="row">
    <div><label>うち土地価格（万円）</label>
     <input name="land_price" id="land_price" value="{{v.land_price}}" placeholder="自動計算"></div>
    <div><label>うち建物価格（万円）</label>
     <input name="building_price" id="building_price" value="{{v.building_price}}" placeholder="自動計算"></div>
   </div>
   <div class="hint">内訳は登録免許税と不動産取得税の計算に使います。割合による推定であることは根拠欄に明記されます。</div>
   <div class="row">
    <div><label>土地の固定資産税評価額（万円）</label>
     <input name="land_assessed" value="{{v.land_assessed}}" placeholder="分かれば入力"></div>
    <div><label>建物の固定資産税評価額（万円）</label>
     <input name="building_assessed" value="{{v.building_assessed}}" placeholder="分かれば入力"></div>
   </div>
   <div class="row">
    <div><label>固定資産税・都市計画税の年税額（円）</label>
     <input name="tax_yearly" value="{{v.tax_yearly}}" placeholder="例）120000"></div>
    <div><label>土地面積（㎡）</label>
     <input name="land_area" value="{{v.land_area}}" placeholder="例）120"></div>
   </div>
   <div class="hint"><b>この3つは、売主の「固定資産税の課税明細書（納税通知書）」に
    まとめて載っています。</b>仲介会社が日割精算のために取り寄せる書類なので、
    見せてもらえます。入れると、登録免許税と不動産取得税が推定から実額に変わり、
    引渡日の精算も出せます。<br>
    <b>マンションの場合</b>、課税明細書の評価額と地積は、すでに敷地権の持分ぶんです。
    自分で割合を掛ける必要はありません。販売図面から出すなら
    「敷地権の割合 × 敷地面積」が土地面積です。</div>
   <div class="row">
    <div><label>建物の床面積（㎡）</label>
     <input name="floor_area" value="{{v.floor_area}}" placeholder="例）95"></div>
   </div>
   <div class="row">
    <div><label>管理費（円／月・マンションのみ）</label>
     <input name="mfee" value="{{v.mfee}}" placeholder="例）12000"></div>
    <div><label>修繕積立金（円／月・マンションのみ）</label>
     <input name="rfund" value="{{v.rfund}}" placeholder="例）13000"></div>
   </div>
   <div class="hint">住み続ける限り毎月出ていく金額なので、借入可能額の計算で
    返済負担率の枠から先に差し引きます。戸建なら空欄のままにしてください。</div>
  </div>

  <div class="card">
   <h2>建物の新築時期</h2>
   <p class="h2sub">不動産取得税の控除額が新築時期で変わります</p>
   <div class="row">
    <div><label>新築年（西暦）</label><input name="byear" value="{{v.byear}}" placeholder="例）2010"></div>
    <div><label>月（任意）</label><input name="bmonth" value="{{v.bmonth}}" placeholder="不明なら空欄"></div>
    <div><label>日（任意）</label><input name="bday" value="{{v.bday}}" placeholder="不明なら空欄"></div>
   </div>
   <div class="hint">月日が不明なら空欄で構いません。その場合は<b>不利側（控除額の小さい方）</b>で試算します。</div>
   <label>耐震基準への適合</label>
   <select name="quake">
    <option value="yes" {{'selected' if v.quake=='yes' else ''}}>適合（1982年以降の新築、または適合証明あり）</option>
    <option value="no" {{'selected' if v.quake=='no' else ''}}>不適合（取得後に耐震改修する）</option>
    <option value="unknown" {{'selected' if v.quake=='unknown' else ''}}>不明</option>
   </select>
  </div>

  <div class="card">
   <h2>借入とご自身の条件</h2>
   <div class="row">
    <div><label>頭金（万円）</label><input name="down" value="{{v.down}}" placeholder="0"></div>
    <div></div>
   </div>
HH_FIELDS_PLACEHOLDER
   <div class="row">
    <div><label>借入年数（年）</label><input name="loan_years" value="{{v.loan_years}}" placeholder="35"></div>
    <div><label>金利（％）</label><input name="rate" value="{{v.rate}}" placeholder="1.25"></div>
   </div>
   <div class="row">
    <div><label>地震保険</label>
     <select name="quake_ins">
      <option value="0" {{'selected' if not v.quake_ins else ''}}>付けない</option>
      <option value="1" {{'selected' if v.quake_ins else ''}}>付ける</option>
     </select></div>
    <div><label>オプション費用（カーテン・照明・外構など）</label>
     <select name="option_cost">
      <option value="0" {{'selected' if not v.option_cost else ''}}>計上しない</option>
      <option value="1" {{'selected' if v.option_cost else ''}}>計上する</option>
     </select></div>
   </div>
  </div>

  <div class="card">
   <h2>{{ icon("wallet") }}住宅ローン控除</h2>
   <p class="h2sub">住宅の省エネ性能によって借入限度額と控除期間が変わります</p>
   <label>住宅の区分</label>
   <select name="deduction_cat">
    {% for c in categories %}<option value="{{c}}" {{'selected' if v.deduction_cat==c else ''}}>{{c}}</option>{% endfor %}
   </select>
   <div class="hint">性能の証明書が無い一般的な中古住宅は「その他」です。</div>
   <div class="row">
    <div><label>買取再販住宅</label>
     <select name="resale">
      <option value="0" {{'selected' if not v.resale else ''}}>いいえ</option>
      <option value="1" {{'selected' if v.resale else ''}}>はい（宅建業者がリフォームして販売）</option>
     </select></div>
    <div><label>子育て世帯・若者夫婦世帯</label>
     <select name="kosodate">
      <option value="0" {{'selected' if not v.kosodate else ''}}>いいえ</option>
      <option value="1" {{'selected' if v.kosodate else ''}}>はい</option>
     </select>
     <div class="hint">19歳未満の扶養親族がいる、または夫婦のいずれかが40歳未満</div></div>
   </div>
  </div>

  <div class="card">
   <h2>引渡日の精算（任意）</h2>
   <p class="h2sub">決済当日、売主に払うお金です。諸費用とは別に要ります</p>
   <div class="row">
    <div><label>引渡日</label>
     <input type="date" name="handover" value="{{v.handover}}"></div>
    <div><label>起算日</label>
     <select name="proration_start">
      <option value="0101" {{'selected' if v.proration_start!='0401' else ''}}>1月1日（関東で一般的）</option>
      <option value="0401" {{'selected' if v.proration_start=='0401' else ''}}>4月1日（関西で一般的）</option>
     </select></div>
   </div>
   <div class="hint">固定資産税を納めるのは、その年の<b>1月1日時点の所有者</b>です
    （地方税法第343条・第359条）。買主に納税義務はありません。だから精算金は
    税金ではなく、<b>売買代金の一部として売主に払うお金</b>で、法律ではなく
    契約の取り決めです。<b>起算日をどちらにするかで金額が変わります。</b>
    売買契約書の定めが優先します。</div>
  </div>

  <div class="card">
   <h2>繰上返済のシミュレーション（任意）</h2>
   <div class="row">
    <div><label>繰上返済額（万円）</label><input name="prepay" value="{{v.prepay}}" placeholder="使わないなら空欄"></div>
    <div><label>何年後に返済するか</label><input name="prepay_after" value="{{v.prepay_after}}" placeholder="10"></div>
    <div><label>方式</label>
     <select name="prepay_kind">
      <option value="期間短縮型" {{'selected' if v.prepay_kind=='期間短縮型' else ''}}>期間短縮型</option>
      <option value="返済額軽減型" {{'selected' if v.prepay_kind=='返済額軽減型' else ''}}>返済額軽減型</option>
     </select></div>
   </div>
  </div>

  <button type="submit">資金計画を試算する</button>
 </form>
<script>
(function(){
  var price = document.getElementById('price');
  var ratio = document.getElementById('land_ratio');
  var land  = document.getElementById('land_price');
  var bldg  = document.getElementById('building_price');
  var nb    = document.getElementById('newbuild');
  var rblk  = document.getElementById('ratio_block');
  var nblk  = document.getElementById('newbuild_block');
  var NB_BUILDING = {{nb_building}};
  if(!price || !ratio || !land || !bldg || !nb) return;
  var manual = false;
  function num(el){ var n = parseFloat((el.value||'').replace(/,/g,'')); return isNaN(n) ? null : n; }
  function isNew(){ return nb.value === '1'; }
  function toggle(){
    if(rblk) rblk.style.display = isNew() ? 'none' : '';
    if(nblk) nblk.style.display = isNew() ? '' : 'none';
  }
  function split(){
    if(manual) return;
    var p = num(price);
    if(p === null){ return; }
    if(isNew()){
      var b = Math.min(NB_BUILDING, p);
      bldg.value = Math.round(b);
      land.value = Math.round(Math.max(0, p - b));
      return;
    }
    var r = num(ratio);
    if(r === null){ return; }
    var l = Math.round(p * r / 100);
    land.value = l;
    bldg.value = Math.round(p - l);
  }
  price.addEventListener('input', split);
  ratio.addEventListener('input', split);
  nb.addEventListener('change', function(){ toggle(); split(); });
  function markManual(){ manual = true; }
  land.addEventListener('input', markManual);
  bldg.addEventListener('input', markManual);
  toggle();
})();
</script>
 <p class="hint" style="text-align:center;margin-top:12px">
  ※ 税率・料率は公的資料にもとづきますが、試算結果は目安です。実際の金額は金融機関・仲介会社・所管の税務署および都道府県にご確認ください。</p>
</div></body></html>
"""

PRO_FINANCE_RESULT = """
<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
FONT_LINK_PLACEHOLDER
{% if sample %}<title>詳細な資金計画の見本（諸費用の内訳つき）｜HOME INDEX</title>
<link rel="canonical" href="{{ request.url_root.rstrip('/') }}/sample/finance">
<meta name="description" content="中古戸建3,180万円を例に、仲介手数料・印紙税・登録免許税・不動産取得税・司法書士報酬・火災保険の内訳、金利が上がった場合の返済額、繰上返済の効果、住宅ローン控除、引渡日の精算金までを試算した見本です。根拠と出典つき。">
{% else %}<title>資金計画の結果｜HOME INDEX PRO</title>{% endif %}
<style>
CARD_CSS_PLACEHOLDER
 a.back{color:var(--acc);text-decoration:none;font-size:14px}
 .sub{color:var(--sub);font-size:15px;margin:0 0 8px}
 .big{font-size:26px;font-weight:700;margin:6px 0;
  font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
 /* 脇に添える一言は本文の書体に戻す。等幅のままだと間延びする。 */
 .big .sub{font-size:14px;margin:0 0 0 12px;
  font-family:-apple-system,"Segoe UI","Hiragino Kaku Gothic ProN",Meiryo,sans-serif}
 @media (max-width:560px){ .big .sub{display:block;margin:3px 0 0} }
 .kv{display:flex;justify-content:space-between;padding:9px 0;
  border-bottom:1px solid #f0f2f5;font-size:15px}
 .kv:last-child{border-bottom:0}
 /* 全体像の金額はタイルに並べる（2026-11-08） */
 .kvgrid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:10px 0 12px}
 .kvgrid .kv{flex-direction:column;align-items:flex-start;justify-content:flex-start;
  gap:2px;border:1px solid #eef1f4;border-radius:12px;padding:10px 12px;background:#fafbfc}
 .kvgrid .kv:last-child{border-bottom:1px solid #eef1f4}
 .kvgrid .kv span{font-size:12px;color:var(--sub)}
 .kvgrid .kv b{font-size:16px}
 .kv b{font-weight:700}
 th,td{vertical-align:top}
 th{white-space:nowrap}
 td.num{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;
  font-family:"IBM Plex Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
 .basis{font-size:12.5px;color:var(--sub);line-height:1.75;margin-top:3px}
 .st{display:inline-block;font-size:11px;border-radius:999px;padding:3px 9px;
  white-space:nowrap;border:1px solid var(--line)}
 .st-computed{color:#2f5233;border-color:#bbf7d0}
 .st-estimated{color:#3f4a5a}
 .st-unknown{color:#6b7480}
 .foot{color:var(--sub);font-size:11.5px;line-height:1.9;margin-top:10px}
 .warn{background:#fafafa;border:1px solid var(--line);border-radius:10px;padding:12px 14px;
  font-size:12px;color:var(--sub);line-height:1.85}
 .tablewrap{overflow-x:auto}
 button{width:100%;padding:15px;background:var(--acc);color:#fff;border:0;
  border-radius:10px;font-size:16px;font-weight:600;cursor:pointer;min-height:50px;
  font-family:inherit}
 button:hover{background:#333}
 BRAND_CSS_PLACEHOLDER
 .backform{margin:0}
 button.backbtn{width:auto;margin:0;padding:0;border:none;background:none;
   color:var(--acc);font-size:14px;font-family:inherit;cursor:pointer}
 button.backbtn:hover{text-decoration:underline}
 @media (max-width:560px){.wrap{padding:16px 12px}.card{padding:16px}table{font-size:12px}}
</style></head><body>
BRAND_BAR
<div class="wrap">
 {% if sample %}
 <header class="dhero" style="margin-top:6px">
  <span class="tag">見本　PRO 詳細な資金計画</span>
  <h1>詳細な資金計画（見本）</h1>
  <p class="dsub">PROの「詳細な資金計画」が、どんな内容で出るかをそのままご覧いただく
   ものです。<b>中身は隠していません。</b>実在の売り出し物件ではなく、
   {{sample_note}}を例にした試算です。前提に置いた数字は、このページの下に
   すべて書いています。</p>
  <div class="facts">
   <a href="/sample/finance.pdf">{{ icon("doc") }}この内容をPDFで見る</a>
   <a href="/buy">{{ icon("search") }}自分の物件を無料で診断する</a>SAMPLE_PLAN_LINK
  </div>
 </header>
 {% else %}
 <form method="post" action="/pro/finance_start" class="backform">
  {% for k, val in form.items() %}<input type="hidden" name="{{k}}" value="{{val}}">{% endfor %}
  <input type="hidden" name="edit" value="1">
  <button type="submit" class="backbtn">← 条件を変えて試算する</button>
 </form>

 <form method="post" action="/pro/finance.pdf" class="card" style="text-align:center">
  {% for k, val in form.items() %}<input type="hidden" name="{{k}}" value="{{val}}">{% endfor %}
  <button type="submit" style="margin-top:0">PDFレポートを保存</button>
  <p class="sub" style="margin:8px 0 0">
   この試算結果を1つのPDFにまとめます。住宅ローンの相談や家族との共有にお使いください。{% if form.dx %}<br>
   <b>診断の結果から進んだので、点数・カテゴリ別の評価・重大リスク・仲介業者に聞くこと・重要事項説明書で確認することも同じPDFに入ります。</b>{% endif %}</p>
 </form>
 {% endif %}

 <div class="card">
  <h2>{{ icon("wallet") }}資金の全体像</h2>
  <p class="big">月々 約 {{s.monthly}}{% if s.burden %}<span class="sub">返済負担率 {{s.burden}}%</span>{% endif %}</p>
  <div class="kvgrid">
   <div class="kv"><span>物件価格</span><b>{{s.price}}</b></div>
   <div class="kv"><span>諸費用（判明分）</span><b>{{s.costs}}</b></div>
   <div class="kv"><span>必要総額</span><b>{{s.total}}</b></div>
   <div class="kv"><span>頭金</span><b>{{s.down}}</b></div>
   <div class="kv"><span>借入額</span><b>{{s.principal}}</b></div>
  </div>
  <p class="sub">金利 {{s.rate}}％ ／ {{s.years}}年 ／ 元利均等返済</p>
  <div class="warn">借入額は<b>必要総額から頭金を差し引いた額</b>です（諸費用を借入に含める前提）。
   保証料と抵当権設定の登録免許税は借入額に比例するため、借入額と諸費用が釣り合うまで計算を繰り返しています。
   諸費用を現金で用意する場合は、その分を頭金に加えて入力してください。</div>
 </div>

 <div class="card">
  <h2>{{ icon("yen") }}諸費用の内訳</h2>
  <div class="tablewrap">
  <table><tr><th>項目</th><th style="text-align:right">金額</th><th>区分</th></tr>
  {% for c in costs %}
   <tr><td>{{c.name}}<div class="basis">{{c.basis}}</div>
    {% if c.note %}<div class="basis">※ {{c.note}}</div>{% endif %}</td>
    <td class="num">{{c.amount}}</td>
    <td><span class="st st-{{c.status}}">{{c.status_ja}}</span></td></tr>
  {% endfor %}
  </table></div>
  {% if reg_total %}<p class="sub" style="margin-top:10px">登記費用の小計（登録免許税＋司法書士報酬{% if s.newbuild %}＋表題・保存登記{% endif %}）：<b>{{reg_total}}</b></p>{% endif %}
  {% if unknown %}<div class="warn" style="margin-top:10px"><b>算出していない項目</b>：{{unknown}}<br>
   情報が足りないため金額を出していません。合計にも含めていません。</div>{% endif %}
 </div>

 <div class="card">
  <h2>{{ icon("trend") }}金利が上がったら</h2>
  <p class="sub">将来の予測ではなく、その金利になった場合の返済額です。</p>
  <div class="tablewrap">
  <table><tr><th>金利</th><th style="text-align:right">月々</th><th style="text-align:right">現在との差</th><th style="text-align:right">総返済額</th></tr>
  {% for r in scenarios %}<tr><td>{{r.label}}（{{r.rate}}％）</td><td class="num">{{r.monthly}}</td>
   <td class="num">{{r.diff}}</td><td class="num">{{r.total}}</td></tr>{% endfor %}
  </table></div>
 </div>

 {% if prepay %}
 <div class="card">
  <h2>{{ icon("arrow") }}繰上返済の効果</h2>
  <p class="sub">{{prepay.after}}年後に {{prepay.amount}} を繰上返済した場合（{{prepay.kind}}）</p>
  {% if prepay.months_saved %}<div class="kv"><span>返済期間の短縮</span><b>{{prepay.months_saved}}</b></div>{% endif %}
  <div class="kv"><span>軽減される利息</span><b>{{prepay.interest_saved}}</b></div>
  <div class="kv"><span>繰上返済後の月々</span><b>{{prepay.new_monthly}}</b></div>
 </div>
 {% endif %}

 <div class="card">
  <h2>{{ icon("wallet") }}住宅ローン控除</h2>
  {% if deduction.ok %}
   <p class="sub">{{deduction.basis}}</p>
   <p class="big">最大 {{deduction.total}}</p>
   <div class="kv"><span>借入限度額</span><b>{{deduction.limit}}</b></div>
   <div class="kv"><span>控除期間</span><b>{{deduction.years}}年</b></div>
   <div class="tablewrap" style="margin-top:10px">
   <table><tr><th>年目</th>{% for y in deduction.yearly %}<th style="text-align:right">{{loop.index}}</th>{% endfor %}</tr>
    <tr><td>控除額</td>{% for y in deduction.yearly %}<td class="num">{{y}}</td>{% endfor %}</tr></table></div>
  {% else %}
   <p class="sub">{{deduction.basis}}</p>
  {% endif %}
  {% for n in deduction.notes %}<p class="foot">・{{n}}</p>{% endfor %}
 </div>

 {% if proration %}
 <div class="card">
  <h2>{{ icon("clock") }}引渡日の精算</h2>
  <p class="sub">{{proration.handover}}に引き渡す場合。起算日は{{proration.start}}です。
   <b>諸費用とは別に、決済当日に売主へ払います。</b></p>
  <div class="tablewrap">
  <table><tr><th>項目</th><th style="text-align:right">金額</th></tr>
  {% for i in proration.rows %}
   <tr><td>{{i.name}}<div class="basis">{{i.basis}}</div>
    {% if i.note %}<div class="basis">※ {{i.note}}</div>{% endif %}</td>
    <td class="num">{{i.amount}}</td></tr>
  {% endfor %}
  </table></div>
  {% if proration.total %}
  <div class="kv" style="margin-top:10px"><span>決済当日に必要な現金（精算金）</span>
   <b>{{proration.total}}</b></div>
  {% endif %}
  <div class="warn" style="margin-top:10px">これは<b>目安</b>です。起算日、引渡日を
   どちらの負担にするか、うるう年の数え方は、いずれも<b>売買契約書の定めが優先</b>
   します。金額は契約前に必ず確かめてください。</div>
 </div>
 {% endif %}

 {% if hh %}
 <div class="card">
  <h2>{{ icon("wallet") }}手取りで見た返済{% if hh.edu %}と教育費{% endif %}</h2>
HH_RESULT_PLACEHOLDER
 </div>
 {% endif %}

 {% if afford %}
 <div class="card">
  <h2>{{ icon("user") }}年収からみた借入の目安</h2>
  <div class="kv"><span>返済負担率の上限</span><b>{{afford.limit}}％</b></div>
  <div class="kv"><span>毎月の住居費の上限</span><b>{{afford.monthly}}</b></div>
  {% if afford.extra %}
  <div class="kv"><span>うち管理費・修繕積立金</span><b>−{{afford.extra}}</b></div>
  <div class="kv"><span>返済に回せる額</span><b>{{afford.repayment}}</b></div>
  {% endif %}
  <div class="kv"><span>借入可能額</span><b>{{afford.principal}}</b></div>
  <div class="kv"><span>頭金を加えた購入可能額</span><b>{{afford.price}}</b></div>
  <p class="foot">{{afford.note}}</p>
 </div>
 {% endif %}

 {% if sample %}
 <div class="card" style="border-color:#111">
  <h2>{{ icon("help") }}この見本の前提</h2>
  <p class="sub">実在の物件ではありません。上の金額は、すべて次の数字から
   計算しています。ご自身の物件では、これらを入力していただきます。</p>
  <div class="tablewrap"><table>
   {% for k, val in sample_given %}<tr><th>{{k}}</th><td>{{val}}</td></tr>{% endfor %}
  </table></div>
  <p class="foot">固定資産税評価額・年税額は、この価格帯・築年でよくある水準を
   置いたものです。実際の額は、売主が持っている固定資産税の課税明細書か、
   市区町村の名寄帳で確かめられます。仲介業者に頼めば取り寄せてもらえます。</p>
 </div>
 {% endif %}

 <div class="card">
  <h2>{{ icon("doc") }}この試算の根拠</h2>
  {% for s in sources %}<p class="foot">・{{s}}</p>{% endfor %}
  <div class="warn" style="margin-top:10px">
   税率・料率は取得時点の公的資料にもとづきます。法改正で変わること、また不動産取得税の税率は
   <b>標準税率</b>であり都道府県の条例で異なり得ることにご注意ください。
   実際の金額は金融機関・仲介会社・所管の税務署および都道府県にご確認ください。
   本試算は物件の価格を評価するものではありません。
  </div>
 </div>
 {{ group_bridge("finance") }}
</div></body></html>
"""

PRO_FINANCE_FORM = (PRO_FINANCE_FORM
                    .replace("HH_FIELDS_PLACEHOLDER", HH_FIELDS)
                    .replace("TRIAL_NOTE_PLACEHOLDER", TRIAL_NOTE)
                    .replace("BRAND_CSS_PLACEHOLDER", BRAND_CSS)
                    .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
                    .replace("BRAND_BAR", brand_bar("PRO"))
                    .replace("</div></body></html>",
                             FOOTER + "</div></body></html>"))
PRO_FINANCE_RESULT = (PRO_FINANCE_RESULT
                      .replace("HH_RESULT_PLACEHOLDER", HH_RESULT)
                      .replace("CARD_CSS_PLACEHOLDER", CARD_CSS)
                      .replace("SAMPLE_PLAN_LINK",
                               '<a href="/plan">' + str(icons.icon("compare"))
                               + '無料とPROのちがい</a>'
                               if accounts_on() else '')
                      .replace("BRAND_CSS_PLACEHOLDER", BRAND_CSS)
                      .replace("FONT_LINK_PLACEHOLDER", FONT_LINK + ICON_LINKS)
                      .replace("BRAND_BAR", brand_bar("PRO"))
                      .replace("</div></body></html>", FOOTER + "</div></body></html>"))

_STATUS_JA = {"computed": "計算", "estimated": "推定", "unknown": "未確認"}


def _pro_defaults():
    """フォームの初期値。数値は空にし、目安はプレースホルダで示す。

    土地の割合だけは設定値（finance_config.json）を初期表示する。
    これは物件データではなく按分の設定のため。
    """
    from src.finance import FCONFIG
    ratio = FCONFIG.get("price_split", {}).get("land_ratio")
    return dict(**HH_DEFAULTS, price="", newbuild=False, land_price="", building_price="",
                land_assessed="", building_assessed="",
                land_ratio=(f"{ratio * 100:.0f}" if ratio else ""),
                land_area="", floor_area="", mfee="", rfund="",
                tax_yearly="", handover="", proration_start="0101",
                byear="", bmonth="", bday="", quake="yes",
                down="", income="", loan_years="", rate="",
                dx="",   # 診断からの引き継ぎ（署名済み）。無ければ空
                quake_ins=False, option_cost=False,
                deduction_cat="その他", resale=False, kosodate=False,
                prepay="", prepay_after="", prepay_kind="期間短縮型")


# ---- PROの入口 --------------------------------------------------------
# PROは長らく3つのフォームがフッターに並んでいるだけで、/pro は404だった。
# 申し込んだ人が最初に着く場所が無く、何が使えるのかを説明する場所も
# 無かった。ここがその場所になる。

_PRO_HUB_TRIAL = ('' if billing_on() else
                  '<b>試験公開中で、いまは無料で使えます。</b>')

def _fcard(ic, title, body, links=(), note=""):
    """機能のカード1枚（/pro）。links は (行き先, 文言) の組。"""
    acts = "".join(f'<a href="{h}">{t}</a>' for h, t in links)
    return (f'<div class="fcard"><p class="fh">{icons.icon(ic)}{title}</p>'
            f'<p>{body}</p>'
            + (f'<p class="sub">{note}</p>' if note else '')
            + (f'<div class="facts">{acts}</div>' if acts else '') + '</div>')


# 2026-11-08。見出しと段落が続くだけだったので、機能ごとのカードにした。
# 文面は前の段落から取っている。
_PRO_HUB_BODY = (
    '<p class="sub" style="font-size:14px">PROは、無料診断が「未確認」として点数に'
    '入れていない項目を、ご自身の回答で埋めるためのものです。' + _PRO_HUB_TRIAL + '</p>'
    '<div class="fcards">'
    + _fcard("house", "購入診断（PRO）",
             "建物内部の状態、設備の更新時期、リフォームした箇所、接道と再建築の可否、"
             "マンションなら大規模修繕の履歴や管理形態。無料診断では未確認としていた"
             "項目に答えると、その分だけ評価に反映され、情報充足度が上がります。",
             [("/pro/diagnose", "戸建で始める"), ("/pro/mansion", "マンションで始める"),
              ("/pro/land", "土地で始める")])
    + _fcard("people", "仲介業者に聞くことの一覧",
             "答えられなかった項目は消えるのではなく、<b>仲介業者に確認すること</b>の"
             "一覧になって出てきます。",
             [("/guide/nakai-gyousha-ni-kiku-koto", "どんな質問が並ぶか")])
    + _fcard("doc", "重要事項説明書の、どこを見るか",
             "重要事項説明書は契約の直前に渡され、その場で読み上げられます。診断で"
             "分かったこと（市街化調整区域か、ハザードの区域に入るか、旧耐震か、"
             "区分所有か）から、<b>この物件で特に効く欄</b>を根拠の条文つきで先に"
             "並べます。",
             note="良し悪しは書きません。どこに何が書かれるかまでです。")
    + _fcard("wallet", "詳細な資金計画",
             "仲介手数料・印紙税・登録免許税・不動産取得税・司法書士報酬・火災保険を"
             "積み上げ、金利が上がったときの返済額、繰上返済の効果、住宅ローン控除の"
             "見込みまで試算します。引渡日の精算金（決済当日に売主へ払う現金）も"
             "出します。結果はPDFで保存できます。",
             [("/sample/finance", "見本をそのまま見る"), ("/pro/finance", "資金計画を試算する")],
             note="購入診断の結果画面から進むと、価格・面積・築年・借入の条件は"
                  "そのまま引き継がれます。入力し直す必要はありません。")
    + (_fcard("bookmark", "保存と比較",
              "診断の結果を保存しておくと、あとから見返せます。複数の物件を保存すれば、"
              "点数・カテゴリ別の評価・リスクを横並びで比べられます。物件ごとにメモを"
              "残すこともできます。",
              [("/mypage", "保存した診断"), ("/compare", "物件を比べる")])
       if db.enabled() else "")
    + '</div>'
    + _fcard("yen", "価格帯の計算は、無料版と同じです",
             "PROで入力していただく内容は、<b>物件の評価とリスクにだけ</b>反映します。"
             "成約事例の価格帯の計算には渡していません。同じ物件なら、無料でもPROでも"
             "価格帯は同じ数字になります。")
)


@app.route("/pro")
def pro_hub():
    """PROの入口。ここは案内なので、会員でなくても開ける。"""
    return _legal_page(
        "PRO", _PRO_HUB_BODY, path="/pro",
        desc="HOME INDEX PRO でできること。仲介業者に聞くことの一覧、"
             "重要事項説明書のどこを見るか、諸費用まで含めた資金計画、"
             "土地のつなぎ融資の利息と支払いの時系列。")


def _finance_tmpl_kw():
    """資金計画フォームに渡す設定値。設定ファイルから毎回読み直す。"""
    from src.finance import FCONFIG
    cats = list(FCONFIG.get("loan_deduction", {}).get("existing", {}).keys())
    cats = [c for c in cats if not c.startswith("_")]
    ps = FCONFIG.get("price_split", {})
    return dict(
        categories=cats,
        nb_building=int((ps.get("new_build_building_price") or 0) / 10000),
        old_years=ps.get("old_building_hint_years", 30),
        old_ratio=int((ps.get("old_building_hint_ratio") or 0) * 100))


@app.route("/pro/finance", methods=["GET", "POST"])
def pro_finance():
    g = _require_pro(trial="dx")
    if g is not None:
        return g
    if request.method == "GET":
        return render_template_string(PRO_FINANCE_FORM, v=_pro_defaults(),
                                      **_finance_tmpl_kw())
    return render_template_string(PRO_FINANCE_RESULT, **_pro_compute(request.form))


@app.route("/pro/finance_start", methods=["POST"])
def pro_finance_start():
    """診断の結果から資金計画へ、入力を引き継いで開く。

    年収と住所を含むので、クエリ文字列ではなくPOSTで受ける
    （URLに残さない・アクセスログに出さない）。/pro/start と同じ理由。
    """
    g = _require_pro(trial="dx")
    if g is not None:
        return g
    f = request.form
    v = _pro_defaults()
    for k in v:
        if k == "newbuild":
            continue
        if f.get(k):
            v[k] = f.get(k)
    v["newbuild"] = (f.get("newbuild") == "1")
    _hh_values(v)
    return render_template_string(
        PRO_FINANCE_FORM, v=v, **_finance_tmpl_kw(),
        banner=(_EDIT_BANNER if f.get("edit") else
                "<b>診断の入力を引き継ぎました。</b>"
                "価格・面積・築年・借入の条件は入っています。"
                "土地と建物の按分や、繰上返済の条件を足すと精度が上がります。"))


def _pro_compute(f):
    """フォーム値から試算結果のコンテキストを作る。HTMLとPDFで共用する。"""
    from src.finance import (purchase_costs, registration_cost_total,
                             rate_scenarios, prepayment, loan_deduction,
                             affordable_loan, proration, man_yen, FCONFIG)
    from src.loan import compute_loan

    v = {k: (f.get(k) or "") for k in _pro_defaults()}
    v["newbuild"] = (f.get("newbuild") == "1")
    v["quake_ins"] = (f.get("quake_ins") == "1")
    v["option_cost"] = (f.get("option_cost") == "1")
    v["resale"] = (f.get("resale") == "1")
    v["kosodate"] = (f.get("kosodate") == "1")

    price = to_yen(f.get("price")) or 0
    down = to_yen(f.get("down")) or 0
    income = _hh_income(f)
    years = max(1, min(50, to_int(f.get("loan_years")) or 35))
    rate = (to_float(f.get("rate")) or 1.25) / 100.0
    quake_map = {"yes": True, "no": False, "unknown": None}

    # 内訳が空なら土地の割合で按分する（JSが動かない場合の保険）
    land_price = to_yen(f.get("land_price"))
    building_price = to_yen(f.get("building_price"))
    if land_price is None and building_price is None and price:
        ps = FCONFIG.get("price_split", {})
        if v["newbuild"]:
            # 新築建売は建物を定額とし、残りを土地とする
            fixed = ps.get("new_build_building_price")
            if fixed:
                building_price = min(int(fixed), price)
                land_price = max(0, price - building_price) or None
        else:
            pct = to_float(f.get("land_ratio"))
            if pct is None:
                pct = (ps.get("land_ratio") or 0) * 100
            if pct:
                land_price = int(round(price * pct / 100.0))
                building_price = price - land_price

    def _costs(principal):
        return purchase_costs(
            price,
            land_price=land_price,
            building_price=building_price,
            loan_amount=principal or None,
            land_assessed=to_yen(f.get("land_assessed")),
            building_assessed=to_yen(f.get("building_assessed")),
            land_area_m2=to_float(f.get("land_area")),
            floor_area_m2=to_float(f.get("floor_area")),
            build_year=to_int(f.get("byear")),
            build_month=to_int(f.get("bmonth")),
            build_day=to_int(f.get("bday")),
            quake_conforming=quake_map.get(f.get("quake"), None),
            earthquake_insurance=v["quake_ins"],
            new_build=v["newbuild"],
            option_cost=v["option_cost"])

    # 借入額＝必要総額−頭金。ただし諸費用のうち保証料と抵当権の登録免許税は
    # 借入額に比例するため、借入額と諸費用が相互に依存する。反復して収束させる。
    principal = max(0, price - down)
    for _ in range(8):
        costs = _costs(principal)
        nxt = max(0, price + costs.total - down)
        if nxt == principal:
            break
        principal = nxt
    costs = _costs(principal)

    L = compute_loan(price + costs.total, down, rate, years, income)
    sctx = dict(price=man_yen(price), costs=man_yen(costs.total),
                total=man_yen(price + costs.total), down=man_yen(down),
                principal=man_yen(principal), monthly=f"{L.monthly_payment:,}円",
                burden=L.burden_ratio, rate=f.get("rate") or "1.25",
                years=years, newbuild=v["newbuild"])

    cctx = [dict(name=c.name, amount=man_yen(c.amount),
                 basis=c.basis, status=c.status, note=c.note,
                 status_ja=_STATUS_JA.get(c.status, c.status))
            for c in costs.items]
    reg = registration_cost_total(costs)

    scen = [dict(label=s.label, rate=f"{s.annual_rate*100:.2f}",
                 monthly=f"{s.monthly:,}円",
                 diff=("—" if s.diff_monthly == 0 else f"{s.diff_monthly:+,}円"),
                 total=man_yen(s.total))
            for s in rate_scenarios(principal, years, rate)]

    pctx = None
    pre_yen = to_yen(f.get("prepay"))
    if pre_yen and principal:
        after_y = max(1, to_int(f.get("prepay_after")) or 10)
        pr = prepayment(principal, rate, years, pre_yen, after_y * 12,
                        f.get("prepay_kind") or "期間短縮型")
        pctx = dict(after=after_y, amount=man_yen(pre_yen), kind=pr.kind,
                    months_saved=(f"{pr.months_saved // 12}年{pr.months_saved % 12}ヶ月"
                                  if pr.months_saved else None),
                    interest_saved=man_yen(pr.interest_saved),
                    new_monthly=f"{pr.new_monthly:,}円")

    d = loan_deduction(principal, rate, years,
                       category=f.get("deduction_cat") or "その他",
                       is_resale=v["resale"], is_kosodate=v["kosodate"],
                       # 所得の要件は人ごと。世帯の合計ではなく本人の年収で見る
                       self_income=to_yen(f.get("income_self")),
                       floor_area_m2=to_float(f.get("floor_area")),
                       build_year=to_int(f.get("byear")))
    dctx = dict(ok=(d.total > 0), basis=d.basis, total=man_yen(d.total),
                limit=man_yen(d.limit), years=d.years,
                yearly=[man_yen(y) for y in d.yearly], notes=d.notes)

    monthly_extra = (to_int(f.get("mfee")) or 0) + (to_int(f.get("rfund")) or 0)
    # 精算金は売主に払うもの。諸費用の合計（＝借入額の反復計算の元）には
    # 足さない。決済当日に要る現金として別に出す。
    pr = proration(f.get("handover"), f.get("proration_start") or "0101",
                   tax_yearly=to_int(f.get("tax_yearly")),
                   monthly_fees=monthly_extra)
    prctx = None
    if pr.has_any:
        prctx = dict(
            start=pr.start_label, handover=pr.handover,
            total=man_yen(pr.total) if pr.total else None,
            # Jinjaで proration.items と書くと辞書の .items メソッドに
            # 解決されてしまう。名前を変えて避ける。
            rows=[dict(name=i.name,
                        amount=(man_yen(i.amount) if i.amount is not None
                                else "—"),
                        basis=i.basis, note=i.note) for i in pr.items])
    actx = None
    if income:
        a = affordable_loan(income, rate, years, down,
                            monthly_extra=monthly_extra)
        actx = dict(limit=f"{a.burden_limit:.0f}", monthly=f"{a.max_monthly:,}円",
                    principal=man_yen(a.max_principal), price=man_yen(a.max_price),
                    note=a.note, extra=(f"{a.monthly_extra:,}円"
                                        if a.monthly_extra else None),
                    repayment=f"{a.max_repayment:,}円")

    # 手取りで見た返済。管理費・修繕積立金も毎月出ていくので含める
    from types import SimpleNamespace
    hc = _hh_check(f, SimpleNamespace(monthly_payment=L.monthly_payment,
                                      monthly_extra=monthly_extra))

    seen, sources = set(), []
    for c in costs.items:
        if c.source and c.source not in seen:
            seen.add(c.source)
            sources.append(c.source)
    if d.source and d.source not in seen:
        sources.append(d.source)

    return dict(
        s=sctx, costs=cctx, reg_total=(man_yen(reg) if reg else None),
        unknown="・".join(costs.unknown_items) if costs.unknown_items else None,
        scenarios=scen, prepay=pctx, deduction=dctx, afford=actx,
        proration=prctx, sources=sources, hh=_hh_ctx(hc),
        monthly_extra=(f"{monthly_extra:,}円" if monthly_extra else None),
        form={k: (f.get(k) or "") for k in _pro_defaults()})


@app.route("/pro/finance.pdf", methods=["POST"])
def pro_finance_pdf():
    """試算結果をPDFレポートとして返す。計算はHTML版と同じ経路を使う。"""
    g = _require_pro(trial="dx")
    if g is not None:
        return g
    from flask import Response
    from src.report import build_finance_pdf
    ctx = _pro_compute(request.form)
    # 署名が合わないもの・無いものは黙って落とす。診断の節が出ないだけで、
    # 資金計画のPDFとしては成立する。
    ctx["diag"] = _unsign_snapshot(request.form.get("dx") or "")
    pdf = build_finance_pdf(ctx)
    # 診断から来たときは「契約前チェック」の1冊になる（src/report.py）
    if ctx["diag"]:
        name, ascii_name = "HOME INDEX_契約前チェック.pdf", "pre-contract-check.pdf"
    else:
        name, ascii_name = "HOME INDEX_資金計画.pdf", "finance-plan.pdf"
    quoted = urllib.parse.quote(name)
    return Response(pdf, mimetype="application/pdf", headers={
        "Content-Disposition": (f"attachment; filename=\"{ascii_name}\"; "
                                f"filename*=UTF-8''{quoted}")})


# ---- 資金計画の見本（会員でなくても見られる）--------------------------
# PROの3つのうち、入力したその場で価値が完結するのはこれだけ。中身を見せずに
# 売ろうとすると、買う理由が言葉の説明しか残らない。
#
# この計算は外部APIを一切使わない（src.finance の純計算）。/sample の診断は
# 不動産情報ライブラリに依存するので落ちることがあるが、こちらは必ず出る。
# だから見本を丸ごと公開でき、キャッシュも要らない。
#
# 数字は実在の売り出し物件ではない。評価額と年税額は「この価格帯・築年でよく
# ある水準」を置いたもので、そのことをページ下部に全部書く。書かずに出すと、
# 見た人が自分の物件の額として持ち帰ってしまう。
# 数字は積み上げで整合させてある。適当に置くと、実務を知っている人には
# すぐ分かるし、見た人が持ち帰る額も狂う。
#
#  土地 評価額1,700万／実勢2,680万 ＝ 63%。固定資産税評価額は公示価格の
#  7割が目安で、公示価格は実勢のやや下。この比率になる。
#  建物 評価額300万。再建築価格 95㎡×16万円 ≒ 1,520万に、木造28年の
#  経年減点補正の下限0.2をかけた水準。
#  年税額 110,000円。土地は小規模住宅用地で1/6（都計税は1/3）、
#  建物はそのまま。1.4%＋0.3%で積むと、この額になる。
SAMPLE_FINANCE = {
    "price": "3180",            # 万円。/sample の見本物件と同じ価格
    "land_price": "2680", "building_price": "500",       # 万円
    "land_assessed": "1700", "building_assessed": "300",  # 万円
    "land_area": "110", "floor_area": "95",            # ㎡
    "byear": "1998", "bmonth": "6", "bday": "15",
    "quake": "yes",             # 1998年築なので新耐震
    "tax_yearly": "110000",     # 円／年（固定資産税＋都市計画税）
    "down": "500", "income": "600", "loan_years": "35", "rate": "1.25",
    "proration_start": "0101",
    "prepay": "300", "prepay_after": "10", "prepay_kind": "期間短縮型",
    "deduction_cat": "その他",
    "newbuild": "0", "quake_ins": "1", "option_cost": "0",
    "resale": "0", "kosodate": "0",
}
SAMPLE_FINANCE_NOTE = "千葉県船橋市の築28年・木造の中古戸建"


def _next_march_first():
    """次に来る3月1日。引渡しがいちばん多い時期に合わせる。

    固定の日付を書くと、そのうち「過去の日付で精算している」見本になる。
    月をずらすだけだと、秋に開いたときの精算金が1〜2万円になり、
    「決済当日に別途現金が要る」という話がいちばん伝わらない額で出る。
    起算日1月1日なら、3月引渡しで年税額の8割強を買主が負担する。
    """
    import datetime
    t = datetime.date.today()
    y = t.year if (t.month, t.day) < (3, 1) else t.year + 1
    return datetime.date(y, 3, 1)


def _sample_finance_ctx():
    """見本の試算コンテキスト。"""
    from werkzeug.datastructures import ImmutableMultiDict
    f = dict(SAMPLE_FINANCE)
    day = _next_march_first()
    f["handover"] = day.isoformat()
    ctx = _pro_compute(ImmutableMultiDict(f))
    ctx["sample"] = True
    ctx["sample_note"] = SAMPLE_FINANCE_NOTE
    ctx["sample_given"] = [
        ("物件", f"{SAMPLE_FINANCE_NOTE}（見本）"),
        ("売出価格", "3,180万円"),
        ("価格の内訳", "土地 2,680万円 ／ 建物 500万円（按分の仮定）"),
        ("面積", "土地 110㎡ ／ 延床 95㎡"),
        ("築年", "1998年6月（新耐震）"),
        ("固定資産税評価額", "土地 1,700万円 ／ 建物 300万円（仮定）"),
        ("固定資産税・都市計画税", "年 110,000円（仮定）"),
        ("頭金", "500万円"),
        ("借入", "35年 ／ 金利 年1.25％ ／ 元利均等"),
        ("世帯年収", "600万円"),
        ("地震保険", "付ける"),
        ("引渡日", f"{day.year}年3月1日（起算日 1月1日）"),
        ("繰上返済", "10年後に300万円（期間短縮型）"),
        ("住宅ローン控除の区分", "その他（省エネ基準に適合しない中古）"),
    ]
    return ctx


@app.route("/sample/finance")
def sample_finance():
    _seen("view_sample_finance")
    return render_template_string(PRO_FINANCE_RESULT, **_sample_finance_ctx())


def _sample_check_diag():
    """見本の契約前チェックの前半。失敗したら None（資金計画だけ出す）。"""
    try:
        from src.models import ProDetail
        from src.pro_scoring import agent_questions
        subj = SubjectProperty(
            property_type="chuko_kodate", price=31_800_000,
            address=SAMPLE_FINANCE_NOTE, land_area_m2=110,
            building_area_m2=95, build_year=1998)
        return {
            "title": f"中古戸建（見本）　{SAMPLE_FINANCE_NOTE}",
            "ask": agent_questions(ProDetail(), subj)[:20],
            "disc": [[p.where, p.law, p.why] for p in
                     disclosure.sheet(subj, None, "chuko_kodate")][:30]}
    except Exception as e:
        print(f"[sample] check diag failed: {e}")
        return None


@app.route("/sample/finance.pdf")
def sample_finance_pdf():
    """見本のPDF。ダウンロードではなく、その場で開く。

    スマホでPDFをダウンロードさせると別アプリに移る。見本は「中身を見せる」
    ためのものなので、そこで離脱させたくない。inline で渡す。
    """
    from flask import Response
    from src.report import build_finance_pdf
    ctx = _sample_finance_ctx()
    # 見本も「契約前チェック」の形で見せる。聞くことと重説で読む欄は、
    # 見本の物件（実在しない）について、本番と同じコードで組み立てる。
    # 点数は見本では出さない（実在しない物件に点を付けても意味がない）。
    ctx["diag"] = _sample_check_diag()
    quoted = urllib.parse.quote("HOME INDEX_契約前チェックの見本.pdf")
    return Response(build_finance_pdf(ctx), mimetype="application/pdf",
                    headers={"Content-Disposition":
                             ("inline; filename=\"finance-plan-sample.pdf\"; "
                              f"filename*=UTF-8''{quoted}")})


# ローカル起動のポート。5000が別のプロセスに使われているときは
# 環境変数 PORT で変えられる（例: $env:PORT=5001; python app.py）。
LOCAL_PORT = int(os.environ.get("PORT", "5000"))


def open_browser():
    webbrowser.open(f"http://127.0.0.1:{LOCAL_PORT}")


if __name__ == "__main__":
    threading.Timer(1.3, open_browser).start()
    print(f"ブラウザで http://127.0.0.1:{LOCAL_PORT} を開いてください（自動で開きます）")
    print("停止するには Ctrl+C を押してください")
    app.run(host="127.0.0.1", port=LOCAL_PORT, debug=False)
