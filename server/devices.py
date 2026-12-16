# -*- coding: utf-8 -*-
"""トキワ 機器制御層(フェーズ2)。レシートプリンター CT-S601・ドロワー・
リライトカードR/W TCP300II を、会計フローから使うための入口をまとめる。

★機器モード(ENABLED)がOFFの間は、どの関数も機器に一切送信せず
  {"skipped": "機器OFFモード"} を返す。宝飾ナビがCOMポートを使っていても安全。
  切替は起動方法で行う(app.py 引数 "kiki"。機器ありで起動.bat)。

接続方式(docs/hardware-report.md の実測に基づく):
- レシート: スプーラー経由RAW印字(win32print)を優先。双方向サポートONのまま共存できる。
  win32print(pywin32)が無い環境では直接COM(pyserial)にフォールバック
  (この場合はプリンターの「双方向サポート」をOFFにする必要がある)。
- ドロワー: レシートと同じ経路に ESC p を送る(プリンター背面キック端子)。
- カード: hardware/tcp300ii.py の自作ドライバ(COM3・磁気トラック2)。

カードの磁気データ(トキワ形式・方式B):
  "TKW" + 顧客ID(そのまま平文)。例: TKW01-4335
  宝飾ナビ形式(60文字の独自エンコード)のカードは初回挿入時に店員が顧客を選んで
  紐付け→この形式に書き換える。以後はカード挿入だけで顧客を自動呼出できる。
"""
import contextlib
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hardware"))

import taxes   # 消費税の計算。★税率と税額の出し方は taxes.py 1か所にまとめてある

# app.py の main() が起動引数に応じて True にする(既定は必ずOFF)
ENABLED = False

# 本番機実測値。機器構成が変わったらここを直す
PRINTER_NAME = "CITIZEN CT-S601"   # Windowsスプーラーのプリンター名(RAW印字)
PRINTER_COM = "COM7"               # 直接COMフォールバック用
CARD_PORT = "COM3"                 # TCP300II

RECEIPT_WIDTH = 34                 # 印字桁数。桁数テストでは36桁=432ドットまで出たが、432は印字幅の
                                   # 上限ちょうど(余白ゼロ)で、紙の左右の遊びで右端が欠けた(2026-07-31実測。
                                   # ¥998→¥99・109pt→109p 等)。安全マージン2桁を引いて34桁=408ドットに
# 店名・電話・インボイス登録番号は store_info.py が唯一の正(帳票側と共通)
import store_info                  # noqa: E402
STORE_TEL = store_info.STORE_TEL
STORE_REG_NO = store_info.INVOICE_REG_NO
LOGO_PATH = os.path.join(os.path.dirname(__file__), "..", "assets", "logo.png")
# PAPER_DOTS は実機で確定済み(2026-07-30 桁数テスト): 36桁=432ドットが折り返さず印字された
# → 実効印字幅は 432ドット(=54mm。CT-S601の58mm紙の最大値)。
# 中央寄せテストの目盛りが400ドット過ぎまで印字されていたこととも整合する。
PAPER_DOTS = 432                   # 実効印字幅(ドット)。中央寄せの基準
LOGO_DOTS = 336                    # ロゴ印字幅の上限(ドット≒42mm)。最大432まで上げられる(紙幅いっぱい)
LOGO_MAX_H = 336                   # ロゴ高さの上限(ドット≒42mm)。実機の見比べでGパターンを採用(2026-07-30)
LOGO_OFFSET_DOTS = -12             # 中央寄せの微調整。右へずらすドット数(負=左へ。1ドット単位)。
                                   # 文字は34桁(408dot)の枠中央=204dot、ロゴは物理幅432dotの中央=216dot と
                                   # 基準がずれるため、-12 で文字と同じ軸に揃える(2026-07-31 実機写真で確認)
LOGO_DITHER = False                # 二値化方式: False=しきい値(ベタ塗り・線画ロゴ向き。エッジがパリッと出る)
                                   #             True=Floyd-Steinbergディザ(濃淡・グラデのあるロゴ向き)
LOGO_THRESHOLD = 160               # しきい値方式のときの白黒境界(0-255。上げると太く・黒く印字される)

ESC = b"\x1b"
GS = b"\x1d"
FS = b"\x1c"
DRAWER_KICK = ESC + b"p" + b"\x00\x19\xfa"  # ESC p 0 25 250 (2番ピン)


def _skip():
    return {"skipped": True, "message": "機器OFFモードのため送信していません(機器ありで起動.bat でON)"}


# ── レシート印字 ──────────────────────────────────────

def _w(s):
    """印字幅(全角=2桁・半角=1桁)。"""
    return sum(2 if ord(c) > 0xFF else 1 for c in s)


def _pad_line(left, right):
    """左右寄せの1行。"""
    space = RECEIPT_WIDTH - _w(left) - _w(right)
    return left + " " * max(1, space) + right


def _center(s, width=None):
    """中央寄せの1行(手動スペース詰め)。ESC a の中央寄せはラスタ画像に効かない・
    機種や漢字モードで挙動が揺れるため、印字桁数から自前で計算する(確実)。
    width: 2倍角(GS ! 0x11)の行は1文字が2倍幅になるため RECEIPT_WIDTH//2 を渡す。"""
    return " " * max(0, ((width or RECEIPT_WIDTH) - _w(s)) // 2) + s


def _wrap(text, width=None):
    """幅に収まるよう折り返して行のリストを返す(長い品名のはみ出し防止)。"""
    width = width or RECEIPT_WIDTH
    lines, cur, cw = [], "", 0
    for c in str(text):
        w = 2 if ord(c) > 0xFF else 1
        if cw + w > width:
            lines.append(cur)
            cur, cw = c, w
        else:
            cur += c
            cw += w
    if cur:
        lines.append(cur)
    return lines or [""]


def _raster_from_image(img, offset_dots=0):
    """1bit画像(PIL)をESC/POSのラスタ画像(GS v 0)に変換する。

    offset_dots: 左に入れる白ドット数。**ビット単位でずらす**ので1ドット刻みで位置調整できる
    (ESC $ の絶対位置指定はラスタに効かない機種があるため、データ側でずらす確実な方法にする)。
    """
    w, h = img.size
    px = img.load()
    off = max(0, int(offset_dots))
    row_bytes = (off + w + 7) // 8
    data = bytearray()
    for y in range(h):
        row = bytearray(row_bytes)
        for x in range(w):
            if px[x, y] == 0:            # 黒
                bit = off + x
                row[bit >> 3] |= 0x80 >> (bit & 7)
        data += row
    head = GS + b"v0" + b"\x00" + bytes([row_bytes & 0xFF, row_bytes >> 8, h & 0xFF, h >> 8])
    return bytes(head) + bytes(data)


def _logo_raster():
    """assets/logo.png をESC/POSのラスタ画像(GS v 0)に変換して返す。
    高解像度PNG → LANCZOS縮小 → 二値化(LOGO_DITHERで しきい値/ディザ を切替)。
    ラスタにはESC aの中央寄せが効かないため、左に白ドットを足して紙幅の中央に寄せる
    (微調整は LOGO_OFFSET_DOTS)。
    Pillowが無い・ロゴが無い・変換失敗のときは None(呼び出し側が文字の店名にフォールバック)。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(LOGO_PATH).convert("LA")
        # 透過PNG対策: 透明部分は白として扱う
        bg = Image.new("L", img.size, 255)
        bg.paste(img.getchannel("L"), mask=img.getchannel("A"))
        img = bg
        # 絵柄の周りの白い縁を自動で切り落とす。縁ごと縮小すると絵柄が小さくなり
        # 上下に大きな空白が出るため(実ロゴは絵柄が画像の高さ30%しかなかった 2026-07-30)
        bbox = img.point(lambda p: 255 if p < 240 else 0).getbbox()
        if bbox:
            img = img.crop(bbox)
        # 幅・高さ両方の上限に収める(縦横比は維持)。幅は8の倍数に丸める
        scale = min(LOGO_DOTS / img.width, LOGO_MAX_H / img.height)
        w = max(8, int(img.width * scale) // 8 * 8)
        h = max(1, round(img.height * w / img.width))
        img = img.resize((w, h), Image.LANCZOS)  # 高解像度ロゴからの縮小でも輪郭を滑らかに
        if LOGO_DITHER:
            img = img.convert("1")  # Floyd-Steinbergディザ(濃淡をドット密度で再現)
        else:
            img = img.point(lambda p: 0 if p < LOGO_THRESHOLD else 255, mode="1")
        offset = max(0, (PAPER_DOTS - w) // 2) + LOGO_OFFSET_DOTS   # 中央寄せ + 実機に合わせた微調整
        return _raster_from_image(img, offset)
    except Exception:  # noqa: BLE001 ロゴが読めなくてもレシートは出す
        return None


# ── 機器に送る漢字の変換(2026-12-16 店の報告で判明) ──────────────────
# 店の報告:「﨑山様のカードが『?山 美登里 様』と印字される」。
# 原因はここだった。機器へ送る時に **shift_jis** へ変換していたが、「﨑」(立つ崎)は
# shift_jis(JIS X 0208)に無く、errors="replace" が黙って「?」に差し替えて送っていた。
# カードは送られたとおり「?」を刷っていただけで、DBの名前は正しい。
#
# 直し方は2段構え:
#   1) **CP932**(Windows版のShift-JIS)に変える。﨑・髙・栁・濵・德・瀨・曻 などが通る
#   2) それでも表せない字(ほとんどが Unicode のサロゲート = JIS第3・第4水準)は
#      **常用の字に置き換える**。「?山」より「崎山」のほうがお客様に失礼がないため(店の指定)
#
# ★機器のフォントに旧字が無い場合の逃げ道として KANJI_MODE="jis" を用意してある。
#   実機でカードを1枚刷ってみて﨑が出なければ、設定画面で「常用漢字に置き換える」を選ぶ。
#   (設定 device_kanji_mode。各 build_* に dict の "kanji_mode" で渡ってくる)

# CP932 にも無い字 → 常用の字。人名で実際に出てくるものだけを入れる
DEVICE_KANJI_FALLBACK = {
    "\U00020BB7": "吉",   # 𠮷 つちよし
    "\U0002363A": "橋",   # 𣘺
    "\U0002123D": "土",   # 𡈽
    "\U0002000B": "丈",   # 𠀋
    "\U0002550E": "崎",   # 𥔎
    "\U000265A0": "崎",   # 𦖠 ではなく異体の崎(見つかれば崎へ)
    "\U00026C29": "瀬",   # 𦰩系の異体
    "\U0002A6B2": "亀",   # 𪚲
}

# CP932 にはあるが、機器のフォントに無いかもしれない旧字・異体字 → 常用の字。
# KANJI_MODE="jis"(実機で出ないと分かった時)だけ使う。
DEVICE_KANJI_VARIANT = {
    "﨑": "崎", "髙": "高", "栁": "柳", "濵": "濱", "德": "徳", "瀨": "瀬",
    "曻": "昇", "靏": "鶴", "﨤": "返", "彅": "薙", "舘": "館", "嶋": "島",
    "冨": "富", "寬": "寛", "祐": "祐", "琢": "琢", "逸": "逸",
}


def device_text(text, kanji_mode="auto"):
    """機器に**実際に印字される**文字列を返す(置き換えが起きた後の姿)。
    画面の予告(「崎山 美登里 と印字されます」)もこの関数の結果をそのまま使う。
    ★ここと device_bytes が食い違うと「画面の予告と紙が違う」になるので、
      必ずこの関数で姿を決めてから、その文字列をバイト列にする。"""
    enc = "shift_jis" if kanji_mode == "jis" else "cp932"
    out = []
    for ch in str(text or ""):
        if kanji_mode == "jis" and ch in DEVICE_KANJI_VARIANT:
            ch = DEVICE_KANJI_VARIANT[ch]
        try:
            ch.encode(enc)
            out.append(ch)
            continue
        except UnicodeEncodeError:
            pass
        alt = DEVICE_KANJI_FALLBACK.get(ch) or DEVICE_KANJI_VARIANT.get(ch)
        if alt:
            try:
                alt.encode(enc)
                out.append(alt)
                continue
            except UnicodeEncodeError:
                pass
        out.append("?")        # どうしても表せない字。ここまで来ることは稀
    return "".join(out)


def device_bytes(text, kanji_mode="auto"):
    """機器へ送るバイト列。印字される姿(device_text)をそのまま符号化する。"""
    enc = "shift_jis" if kanji_mode == "jis" else "cp932"
    return device_text(text, kanji_mode).encode(enc, "replace")


def name_print_info(name, kanji_mode="auto"):
    """お名前が機器でどう印字されるかを調べる。画面の予告・カルテの印に使う。
    返り値: {"text": 刷られる姿, "changed": 変わるなら True, "pairs": [(元, 後), ...]}"""
    src = str(name or "")
    out = device_text(src, kanji_mode)
    pairs = []
    if len(src) == len(out):      # 1文字→1文字の置き換えなので位置で対応が取れる
        pairs = [(a, b) for a, b in zip(src, out) if a != b]
    return {"text": out, "changed": out != src, "pairs": pairs}


def build_receipt_bytes(r):
    """レシートのESC/POSバイト列を組み立てる。r = db_query.receipt_data() の dict。
    漢字はShift-JIS(FS C 1)・FS &/FS . で漢字モード切替(実測2026-07-12)。"""
    _km = r.get("kanji_mode") or "auto"

    def sj(text):
        return device_bytes(text, _km)

    buf = bytearray()
    buf += ESC + b"@"            # 初期化
    buf += FS + b"C" + b"\x01"   # 漢字コード = Shift-JIS
    buf += FS + b"&"             # 漢字モードON
    # 中央寄せは _center()(スペース詰め)で行う。ESC a はラスタに効かず機種差もあるため使わない
    logo = _logo_raster()
    if logo:
        buf += logo              # ロゴ画像(あれば店名の代わりに。中央寄せ済みラスタ)
        buf += b"\n"
    else:
        buf += GS + b"!" + b"\x01"   # 縦2倍
        buf += sj(_center(store_info.STORE_NAME) + "\n")
        buf += GS + b"!" + b"\x00"
    buf += sj(_center("御計算書") + "\n")
    buf += sj(_center(f"TEL {STORE_TEL}") + "\n")
    if STORE_REG_NO:               # インボイス登録番号(適格簡易請求書の必須記載事項)
        buf += sj(_center(f"登録番号 {STORE_REG_NO}") + "\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    buf += sj(f"日付: {r['sold_at']} 伝票#{r['slip_id']}\n")
    # ★2026-09-02: お客様の名前は印字しない(店の指定)。レシートは店頭や袋の中で
    #   人目に触れるため。誰の売上かは伝票#から辿れるので、控えとしては困らない。
    #   ※領収書の宛名だけは別(宛名が無いと領収書として使えないため残す)。
    if r.get("staff"):
        buf += sj(f"担当: {r['staff']}\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    # ★8%(軽減税率)が混ざる時だけ、その品名の頭に ※ を付ける(適格請求書の要件
    #   「軽減税率の対象品目である旨」)。混ざっていない時は今までどおり付けない。
    show_mark = bool(r.get("has_reduced"))
    for line in r["lines"]:
        name, amount = line[0], line[1]
        lp = line[2] if len(line) > 2 else None
        # ★変数名を line_rate にしている。下の割引率も rate という名前を使っており、
        #   同じ名前だと読む人が取り違える(税率と割引率は全くの別物)
        line_rate = taxes.normalize_rate(line[3] if len(line) > 3 else None)
        nm = str(name or "お品物")
        if show_mark and line_rate == taxes.REDUCED_RATE:
            nm = taxes.REDUCED_MARK + nm
        amt = f"\\{amount:,}"
        wide = _w(nm) + len(amt) + 1 > RECEIPT_WIDTH
        if lp and amount < lp:
            # 定価より安く売った明細: 品名 → 「 定価\79,200 33%引   \53,000」(宝飾ナビと同じ見せ方)
            rate = round((lp - amount) / lp * 100)
            for seg in _wrap(nm):
                buf += sj(seg + "\n")
            buf += sj(_pad_line(f" 定価\\{lp:,} {rate}%引", amt) + "\n")
        elif wide:
            for seg in _wrap(nm):
                buf += sj(seg + "\n")
            buf += sj(_pad_line("", amt) + "\n")
        else:
            buf += sj(_pad_line(nm, amt) + "\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    # 適格簡易請求書の記載要件: 税率ごとに区分した対価の額と消費税額。
    # ★2026-09-02: 8%(軽減税率)に対応。使われている税率ごとに1組ずつ並べる。
    #   10%だけの時は今までと同じ見た目(「10%対象」1組)。
    #   税額は**税率ごとに区切ってから**出す(まとめて割ると1円ずれる。taxes.py 参照)。
    bd = r.get("tax_breakdown")
    if not bd:   # 古い呼び出し(税率が無いデータ)への保険。全部10%とみなす
        bd = taxes.split_by_rate([{"amount": r["total"], "tax_rate": taxes.STANDARD_RATE}])
    for rate in sorted(bd, reverse=True):
        buf += sj(_pad_line(f"{rate}%対象", f"\\{bd[rate]['total']:,}") + "\n")
        buf += sj(_pad_line("(内消費税)", f"\\{bd[rate]['tax']:,}") + "\n")
    buf += sj(_pad_line("合計(税込)", f"\\{r['total']:,}") + "\n")
    if show_mark:
        buf += sj(taxes.REDUCED_NOTE + "\n")   # ※の凡例(これも要件)
    for method, amount in r["payments"]:
        label = f"{amount:,}pt" if method == "ポイント" else f"\\{amount:,}"
        buf += sj(_pad_line(f"  {method}", label) + "\n")
    if r.get("deposit"):
        buf += sj(_pad_line("お預かり", f"\\{r['deposit']:,}") + "\n")
        buf += sj(_pad_line("お釣り", f"\\{r['deposit'] - r['cash_due']:,}") + "\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    # ポイント(使用/加算/残高)。カード券面の代わりに残高が分かる(レシート残高印字)
    # ★2026-09-02: 既定では刷らない。ポイントは「カードが無いと使えない」運用のため、
    #   カードを入れていない会計に出しても意味がない。レジ画面で指定された時だけ出す
    #   (カードを保持すると自動でON。カード無しでも手で出せる)。
    #   ★ただし**ポイントを実際に使った会計は必ず出す**。使ったのに紙に残らないと、
    #     お客様と残高の行き違いが起きるため(返品明細と同じ考え方)。
    if r.get("show_points") or r.get("points_used"):
        if r.get("points_used"):
            buf += sj(_pad_line("ご使用ポイント", f"{r['points_used']:,}pt") + "\n")
        buf += sj(_pad_line("加算ポイント", f"{r.get('earned', 0):,}pt") + "\n")
        buf += sj(_pad_line("ポイント残高", f"{r.get('point_balance', 0):,}pt") + "\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    # 感謝の一文(設定画面で変更可。修理のお客様向けに中立な文言に変える等。空=印字なし)
    thanks = str(r.get("thanks", "お買上げありがとうございます") or "").strip()
    if thanks:
        buf += sj(_center(thanks) + "\n")
    # レシート下部メッセージ。この会計だけの一言(note)を上に、全レシート共通(message)を下に。
    # どちらも空なら何も印字しない。
    for text in (r.get("note"), r.get("message")):
        text = str(text or "").strip()
        if not text:
            continue
        buf += b"\n"
        for ln in text.splitlines():
            for seg in _wrap(ln):
                buf += sj(_center(seg) + "\n")
    buf += FS + b"."             # 漢字モードOFF
    # カッターは印字ヘッドより上にあるため、送りが少ないと最終行が切断位置にかかる
    # (実機で最下行が切れた 2026-07-29)。6行送ってからカットする
    buf += b"\n\n\n\n\n\n"
    buf += GS + b"V" + b"\x00"   # フルカット
    return bytes(buf)


def build_receipt_doc_bytes(r):
    """領収書のESC/POSバイト列。r = db_query.receipt_doc_data() の dict。

    記載事項: 宛名・金額・但し書き・日付・発行者(店名/TEL/登録番号)。
    収入印紙は「金銭の受領」5万円以上で必要なため、判定結果に応じて
    貼付欄またはクレジット利用の注記を印字する(貼り忘れ・貼りすぎの防止)。
    登録番号と税率区分も入れており、適格簡易請求書としても使える。
    """
    _km = r.get("kanji_mode") or "auto"

    def sj(text):
        return device_bytes(text, _km)

    buf = bytearray()
    buf += ESC + b"@"
    buf += FS + b"C" + b"\x01"
    buf += FS + b"&"
    logo = _logo_raster()
    if logo:
        buf += logo
        buf += b"\n"
    buf += GS + b"!" + b"\x11"          # 縦横2倍
    buf += sj(_center("領 収 書", width=RECEIPT_WIDTH // 2) + "\n")
    buf += GS + b"!" + b"\x00"
    if r.get("reissue"):
        buf += sj(_center("(再発行)") + "\n")
    buf += sj("\n")
    # 宛名(下線代わりに罫線を敷いて手書きの領収書らしく)
    buf += sj(f"{r['to_name']} 様\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    # 金額(一番大きく。¥と桁区切りで改ざんしにくくする)
    buf += GS + b"!" + b"\x11"
    buf += sj(_center(f"\\{r['total']:,}-", width=RECEIPT_WIDTH // 2) + "\n")
    buf += GS + b"!" + b"\x00"
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    buf += sj(f"但 {r['note']}\n")
    buf += sj("上記正に領収いたしました\n")
    buf += sj("\n")
    # ★明細(2026-11-27 店の指定)。画面で「明細を載せる」を選んだ時だけ入ってくる
    if r.get("show_lines") and r.get("lines"):
        for ln in r["lines"]:
            mark = taxes.REDUCED_MARK if taxes.normalize_rate(ln.get("tax_rate")) == taxes.REDUCED_RATE else ""
            buf += sj(_pad_line(f"{mark}{ln.get('name','')}", f"\\{int(ln.get('amount') or 0):,}") + "\n")
        buf += sj("-" * RECEIPT_WIDTH + "\n")
    # ★税率ごとに出す(2026-11-27)。それまで「10%対象」の決め打ちで、8%が混ざると
    #   内訳だけが嘘になっていた(税額の計算自体は税率ごとで正しかった)。
    #   適格請求書は「税率ごとに区分した合計額と適用税率」が要件。
    by_rate = r.get("by_rate") or [{"rate": 10, "total": r["total"], "tax": r["tax"]}]
    for b in by_rate:
        buf += sj(_pad_line(f"{b['rate']}%対象", f"\\{b['total']:,}") + "\n")
        buf += sj(_pad_line("  (内消費税)", f"\\{b['tax']:,}") + "\n")
    if any(b["rate"] == taxes.REDUCED_RATE for b in by_rate):
        buf += sj(taxes.REDUCED_NOTE + "\n")
    for method, amount in r.get("payments", []):
        label = f"{amount:,}pt" if method == "ポイント" else f"\\{amount:,}"
        buf += sj(_pad_line(f"  {method}", label) + "\n")
    buf += sj("\n")
    # 収入印紙(印紙税法: 金銭の受領5万円以上。信用取引は対象外)
    if r.get("stamp_required"):
        buf += sj("+----------------+\n")
        buf += sj("|  収入印紙貼付欄  |\n")
        buf += sj("|                |\n")
        buf += sj("|   (消印をする)   |\n")
        buf += sj("+----------------+\n")
    elif r.get("credit_methods"):
        buf += sj("・".join(r["credit_methods"]) + "利用のため\n")
        buf += sj("収入印紙は不要です\n")
    buf += sj("\n")
    buf += sj(f"発行日: {r['issued_at']}  伝票#{r['slip_id']}\n")
    buf += sj("-" * RECEIPT_WIDTH + "\n")
    buf += sj(store_info.STORE_NAME + "\n")
    buf += sj(f"TEL {STORE_TEL}\n")
    if STORE_REG_NO:
        buf += sj(f"登録番号 {STORE_REG_NO}\n")
    buf += FS + b"."
    buf += b"\n\n\n\n\n\n"
    buf += GS + b"V" + b"\x00"
    return bytes(buf)


def build_void_receipt_bytes(r):
    """返品レシートのESC/POSバイト列。r = db_query.void_receipt_data() の dict。

    返品は現金が出ていく取引なので、お客様控と店控(受領サイン欄つき)の2枚を出す。
    取消日時・担当者・理由も印字し、紙の上でも「誰がなぜ返品したか」を追えるようにする。
    """
    _km = r.get("kanji_mode") or "auto"

    def sj(text):
        return device_bytes(text, _km)

    def one(kind, sign=False):
        buf = bytearray()
        buf += ESC + b"@"
        buf += FS + b"C" + b"\x01"
        buf += FS + b"&"
        logo = _logo_raster()
        if logo:
            buf += logo
            buf += b"\n"
        buf += GS + b"!" + b"\x11"          # 縦横2倍
        buf += sj(_center("返 品 明 細", width=RECEIPT_WIDTH // 2) + "\n")
        buf += GS + b"!" + b"\x00"
        buf += sj(_center(f"({kind})") + "\n")
        buf += sj("-" * RECEIPT_WIDTH + "\n")
        # ★2026-09-02: お客様に渡す控には名前を印字しない(店の指定)。
        #   店に残す「店控」だけは、誰の返品かが分かるように名前を残す
        #   (サインをもらう紙なので、店内で保管するもの)。
        if sign and r.get("customer"):
            buf += sj(f"{r['customer']} 様\n")
        buf += sj(f"元の売上: {r['sold_at']} 伝票#{r['slip_id']}\n")
        buf += sj(f"区分: {r['kind']}\n")
        buf += sj("-" * RECEIPT_WIDTH + "\n")
        # ★8%が混ざる時だけ品名に ※(適格請求書の要件。売上のレシートと同じ扱い)
        show_mark = bool(r.get("has_reduced"))
        for ln in r["lines"]:
            name, amount = ln[0], ln[1]
            line_rate = taxes.normalize_rate(ln[2] if len(ln) > 2 else None)
            nm = str(name or "お品物")
            if show_mark and line_rate == taxes.REDUCED_RATE:
                nm = taxes.REDUCED_MARK + nm
            for seg in _wrap(nm):
                buf += sj(seg + "\n")
            buf += sj(_pad_line("", f"-\\{amount:,}") + "\n")
        buf += sj("-" * RECEIPT_WIDTH + "\n")
        buf += GS + b"!" + b"\x01"          # 縦2倍(返金額を目立たせる)
        buf += sj(_pad_line("返金額", f"\\{r['total']:,}") + "\n")
        buf += GS + b"!" + b"\x00"
        # 税率ごとの内訳(返金も税率別に出す。元の売上と同じ税率で戻している)
        bd = r.get("tax_breakdown")
        if not bd:
            bd = taxes.split_by_rate([{"amount": r["total"], "tax_rate": taxes.STANDARD_RATE}])
        for rate in sorted(bd, reverse=True):
            if len(bd) > 1:
                buf += sj(_pad_line(f"{rate}%対象", f"\\{bd[rate]['total']:,}") + "\n")
            buf += sj(_pad_line("(内消費税)", f"\\{bd[rate]['tax']:,}") + "\n")
        if show_mark:
            buf += sj(taxes.REDUCED_NOTE + "\n")
        # 元の支払方法(返金の手段の目安。クレジットはカード会社経由で現金は動かない)
        if r.get("payments"):
            buf += sj("元のお支払い:\n")
            for method, amount in r["payments"]:
                label = f"{amount:,}pt" if method == "ポイント" else f"\\{amount:,}"
                buf += sj(_pad_line(f"  {method}", label) + "\n")
            if not r.get("cash_refund"):
                buf += sj("※現金以外のお支払いのため\n")
                buf += sj("  返金方法は店頭でご確認ください\n")
        # ポイントの調整(付与分の取消・使用分の返還)。残高の行き違いを防ぐため必ず出す
        if r.get("point_delta"):
            d = int(r["point_delta"])
            buf += sj(_pad_line("ポイント調整", f"{d:+,}pt") + "\n")
        if r.get("point_balance") is not None:
            buf += sj(_pad_line("ポイント残高", f"{int(r['point_balance']):,}pt") + "\n")
        buf += sj("-" * RECEIPT_WIDTH + "\n")
        if r.get("voided_at"):
            buf += sj(f"取消日時: {r['voided_at']}\n")
        if r.get("voided_staff"):
            buf += sj(f"取消担当: {r['voided_staff']}\n")
        if r.get("voided_reason"):
            for seg in _wrap("理由: " + r["voided_reason"]):
                buf += sj(seg + "\n")
        buf += sj("\n")
        if sign:
            buf += sj("上記の返金を受け取りました\n\n")
            buf += sj("お客様サイン\n")
            buf += sj("_" * RECEIPT_WIDTH + "\n")
        else:
            buf += sj(_center("上記を返品・返金いたしました") + "\n")
        buf += FS + b"."
        buf += b"\n\n\n\n\n\n"
        buf += GS + b"V" + b"\x00"          # フルカット(2枚に切り分ける)
        return bytes(buf)

    return one("お客様控") + one("店控", sign=True)


def print_void_receipt(doc, drawer=None):
    """返品レシートを印字する。現金で受け取った売上の返品ならドロワーも開ける
    (現金を返すため)。クレジット等のみの返品では開けない。"""
    if not ENABLED:
        return _skip()
    data = build_void_receipt_bytes(doc)
    open_drawer_now = doc.get("cash_refund", False) if drawer is None else bool(drawer)
    if open_drawer_now:
        data += DRAWER_KICK
    warn = printer_trouble()
    try:
        via, job = _send_to_printer(data)
    except Exception as e:  # noqa: BLE001
        return {"error": f"返品レシートの印字に失敗: {e}"}
    warn = warn or _wait_job_done(job)
    res = {"ok": True, "via": via, "drawer": open_drawer_now}
    if warn:
        res["warn"] = warn
    return res


def _log(op, result):
    """機器の結果を logs/エラー_今日.txt に残す。★成功も残すこと。

    2026-08-29、「トキワは送信成功と返すのに紙が出ない」ことがあり、原因は宝飾ナビの
    古い印刷ジョブがキューに詰まっていたことだった。**成功していた事実**が残っていれば
    「Windowsまでは渡っていた=詰まりを疑う」と辿れる。個人情報は書かない。
    """
    try:
        import applog
        if result.get("error"):
            applog.write("機器", f"{op} 失敗: {result['error']} "
                                 f"(プリンタ名={PRINTER_NAME} / COM={PRINTER_COM})")
        elif result.get("warn"):
            # ★送信そのものは通ったが、紙が出ていない可能性がある。成功として流さない
            applog.write("機器", f"{op} ★出ていない可能性: {result['warn']} "
                                 f"({result.get('via') or '-'}経由 / プリンタ名={PRINTER_NAME})")
        elif result.get("skipped"):
            applog.write("機器", f"{op} 送信せず: {result.get('message') or '機器OFFモード'}")
        else:
            applog.write("機器", f"{op} 成功({result.get('via') or '-'}経由)")
    except Exception:  # noqa: BLE001 ログで業務を止めない
        pass
    return result


def print_receipt_doc(doc):
    """領収書を印字する(レシートプリンタ)。"""
    if not ENABLED:
        return _log("領収書", _skip())
    warn = printer_trouble()     # ★領収書は結果を待つ画面なので①だけ(②はしない)
    try:
        via, job = _send_to_printer(build_receipt_doc_bytes(doc))
    except Exception as e:  # noqa: BLE001
        return _log("領収書", {"error": f"領収書の印字に失敗: {e}"})
    res = {"ok": True, "via": via}
    if warn:
        res["warn"] = warn
    return _log("領収書", res)


# ── レシートが出ていない時に気づくための仕組み(2026-09-20 店の指定)────────────
# 店の報告:「レシートが出ていないことがあるが、たいていプリンターの電源を入れ直すと直る」。
# 理由: トキワは**Windowsの印刷キューに渡しているだけ**で、渡せた時点で「成功」と返して
#   いた。プリンターの電源が入っていない・止まっているとキューに溜まったままになり、
#   トキワは成功、店員は「出ない」、電源を入れ直すと溜まった分が一気に出る——となる。
#   2026-08-29 にも同じことがあった(宝飾ナビの古い印刷ジョブが詰まっていた)。
# 対策は2段階:
#   ① 送る前に、プリンターの様子(オフライン/紙切れ/エラー/**溜まっている数**)を見る
#      → 数ミリ秒。全部の印字で行う
#   ② 送った後に、自分の印刷物がキューから消えるかを見る(消えれば受け取られた)
#      → 正常なら0.2〜1秒で抜ける。詰まっていれば上限まで待って知らせる
#      → ★レジの画面は**レシートを待っていない**ので、店員の待ち時間は変わらない。
#        領収書は結果を待つ画面なので ② は行わない(wait=False)。
# ★USBのプリンターは電源が切れていても Windows が「正常」と答えることがあるため、
#   **溜まっている数**の方が当てになる。両方見る。
PRINT_WAIT_SEC = 2.0     # ②で待つ上限(秒)。実機で足りなければここを増やす

# Windowsのプリンター状態(GetPrinter level 2 の Status)。値はWin32の定数そのまま
_PRINTER_BITS = [
    (0x00000080, "プリンターがオフラインです(電源が入っていないか、ケーブルが抜けています)"),
    (0x00001000, "プリンターが使えない状態です"),
    (0x00000002, "プリンターがエラー状態です"),
    (0x00000010, "紙が切れています"),
    (0x00000008, "紙が詰まっています"),
    (0x00400000, "カバーが開いています"),
    (0x00000001, "印刷が一時停止になっています"),
    (0x00100000, "プリンター側で操作待ちになっています"),
]


def printer_trouble():
    """①送る前の見立て。困りごとがあれば文言、無ければ None。
    ★見られない環境(pywin32なし)では黙って None(余計な警告を出さない)。"""
    try:
        import win32print
    except ImportError:
        return None
    try:
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
    except Exception:  # noqa: BLE001 状態が見られなくても印字はする
        return None
    status = int(info.get("Status") or 0)
    for bit, msg in _PRINTER_BITS:
        if status & bit:
            return msg
    jobs = int(info.get("cJobs") or 0)
    if jobs:
        return ("印刷待ちが %d件 たまっています(前の分が出ていない可能性があります)" % jobs)
    return None


def _wait_job_done(job_id, timeout=None):
    """②送った後、自分の印刷物がキューから消えるまで見る。
    戻り: None=出た / 文言=まだ残っている(詰まっている)。"""
    if not job_id:
        return None
    try:
        import win32print
    except ImportError:
        return None
    limit = time.time() + (PRINT_WAIT_SEC if timeout is None else timeout)
    try:
        h = win32print.OpenPrinter(PRINTER_NAME)
    except Exception:  # noqa: BLE001
        return None
    try:
        while time.time() < limit:
            try:
                ids = [j.get("JobId") for j in win32print.EnumJobs(h, 0, 99, 1)]
            except Exception:  # noqa: BLE001
                return None
            if job_id not in ids:
                return None                     # キューから消えた = プリンターが受け取った
            time.sleep(0.15)
    finally:
        try:
            win32print.ClosePrinter(h)
        except Exception:  # noqa: BLE001
            pass
    return "プリンターに送りましたが、%.0f秒たっても印刷が始まりません(詰まっています)" % PRINT_WAIT_SEC


def _send_to_printer(data: bytes):
    """スプーラーRAW(優先) → 直接COM の順で送る。戻り (経路, 印刷物の番号)。
    ★印刷物の番号は②の確認に使う(直接COMの時は番号が無いので None)。"""
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        job = None
        try:
            job = win32print.StartDocPrinter(h, 1, ("トキワ レシート", None, "RAW"))
            win32print.StartPagePrinter(h)
            win32print.WritePrinter(h, data)
            win32print.EndPagePrinter(h)
            win32print.EndDocPrinter(h)
        finally:
            win32print.ClosePrinter(h)
        return "spooler", job
    except ImportError:
        pass  # pywin32なし → 直接COMへ(双方向サポートOFFが必要)
    import serial
    ser = serial.Serial(PRINTER_COM, 115200, timeout=2)
    try:
        ser.write(data)
        ser.flush()
    finally:
        ser.close()
    return "com", None


def print_receipt(receipt, drawer=True):
    """レシートを印字し、必要ならドロワーを開ける。
    ★①送る前の様子見と②送った後の詰まり確認を行う(2026-09-20)。レジの画面は
      レシートを待っていないので、②で数秒かかっても店員の待ち時間は変わらない。"""
    if not ENABLED:
        return _log("レシート", _skip())
    data = build_receipt_bytes(receipt)
    if drawer:
        data += DRAWER_KICK
    warn = printer_trouble()                       # ① 送る前
    try:
        via, job = _send_to_printer(data)
    except Exception as e:  # noqa: BLE001 機器エラーで会計を壊さない(呼び出し側でトースト表示)
        return _log("レシート", {"error": f"レシート印字に失敗: {e}"})
    warn = warn or _wait_job_done(job)             # ② 送った後
    res = {"ok": True, "via": via, "drawer": bool(drawer)}
    if warn:
        res["warn"] = warn + ("。ドロワーも開いていない可能性があります" if drawer else "")
    return _log("レシート", res)


def open_drawer():
    """ドロワーだけ開ける(売掛入金の現金授受など)。"""
    if not ENABLED:
        return _log("ドロワー", _skip())
    warn = printer_trouble()
    try:
        via, job = _send_to_printer(bytes(DRAWER_KICK))
    except Exception as e:  # noqa: BLE001
        return _log("ドロワー", {"error": f"ドロワーを開けられませんでした: {e}"})
    res = {"ok": True, "via": via}
    if warn:
        res["warn"] = warn + "。ドロワーが開いていない可能性があります"
    return _log("ドロワー", res)


# ── リライトカード(TCP300II) ──────────────────────────

CARD_PREFIX = "TKW"  # トキワ形式の磁気: "TKW"+顧客ID

# ── COM3 の開き方(2026-09-19 店の報告を受けて作り直し)────────────────────────
# 症状: 「カードの紐付けが必ずエラーになる」。ログに残っていたのは
#   `could not open port 'COM3': OSError(22, 'パラメーターが間違っています。', None, 87)`
# ★これは**カードでも磁気でもなく、装置との通信口(COM3)を開けなかった**というWindowsの
#   エラー(87)。実際、同じ日のログでカードへの書き込み自体は何度も成功している。
# 分かったこと:
#   ・排出が 87 で失敗した直後、**同じ排出がすぐ成功している**(11:23:26)。
#     → **1回やり直すだけで大半は助かる**のに、やり直しを入れていなかった。
#   ・トキワは操作のたびに COM3 を開いて閉じている。開閉が多いほどこの手のエラーを踏む。
#   ・**同時に触らないための鍵が無かった**。ブラウザのタブを2つ開いていると(店の写真で確認)、
#     片方の「カードを読む」は最大30秒 COM3 を開いたまま待つので、その間にもう片方から
#     書き込むと**必ず**開けずに失敗する。「紐付けが必ず失敗する」の説明がつく。
_CARD_LOCK = threading.Lock()
_CARD_WAIT = 2.0        # ほかの操作が使っている時に待つ秒数
_PORT_HELP = ("カード読取機(%s)を開けませんでした。**宝飾ナビが起動していないか**、"
              "トキワの画面を2つ開いていないかご確認ください"
              "(片方でカードの読み取りを待っていると開けません)。"
              "直らない時はUSBを挿し直してください")


class CardPortError(Exception):
    """COM3を開けなかった(カードや磁気の問題ではない)。"""


@contextlib.contextmanager
def _card_dev(retries=3):
    """カード読取機を開く。★開けなかったら少し待ってやり直す(0.3秒→0.6秒→1.2秒)。
    Windowsはポートを閉じた直後や機器が認識し直している最中に開けないことがあり、
    その多くは**数百ミリ秒待てば開く**(2026-09-19 ログで確認)。"""
    from tcp300ii import TCP300II
    dev, last = None, None
    for i in range(max(1, retries)):
        if i:
            time.sleep(0.3 * (2 ** (i - 1)))
        try:
            dev = TCP300II(CARD_PORT)
            break
        except Exception as e:  # noqa: BLE001 開けない理由は機器・OS側にある
            last = e
    if dev is None:
        raise CardPortError("%s(%s)" % (_PORT_HELP % CARD_PORT, last))
    try:
        yield dev
    finally:
        dev.close()


def _card_busy():
    return {"error": "ほかの操作でカード読取機を使っています(カードの読み取りを待っているかもしれません)。"
                     "少し待ってからもう一度押してください。"
                     "★トキワの画面を2つ開いていると起きやすくなります(1つにしてください)。"}


def _log_card(op, result):
    """カードの操作を logs/エラー_今日.txt に残す(2026-09-18 追加)。

    作った理由:
      「レジは打てて、ポイントも付いたのに、カードが出てこなかった。赤い帯のエラーは
      出ていたが内容を覚えていない」という報告があった(店)。赤帯(⚠のお知らせ)は
      押すまで消えない作りだが、**次のお知らせが出れば消える**ので後から読めない。
      レシート・ドロワーは 2026-08-29 から残していたが、**カードだけ残していなかった**。

    ★成功も残す。「磁気は書けていた/券面で失敗した」の切り分けが原因究明の決め手になる。
    ★氏名は書かない(顧客IDまで)。券面に印字する名前はログに出さない。
    """
    try:
        import applog
        if result.get("error"):
            applog.write("カード", f"{op} 失敗: {result['error']} (COM={CARD_PORT})")
        elif result.get("skipped"):
            applog.write("カード", f"{op} 送信せず: 機器OFFモード")
        elif result.get("face_error"):
            # 磁気は書けたが券面で失敗。呼出は使えるので「持っている」扱いにしている
            applog.write("カード", f"{op} 磁気は成功・券面で失敗: {result['face_error']} "
                                   f"(顧客 {result.get('customer_id') or '-'} / COM={CARD_PORT})")
        elif result.get("unknown"):
            applog.write("カード", f"{op} 宝飾ナビ形式のカードでした(紐付け待ち・装置内に保持)")
        elif result.get("no_card"):
            applog.write("カード", f"{op} カードは入っていませんでした(空押し)")
        else:
            held = "・装置内に保持" if result.get("held") else ""
            applog.write("カード", f"{op} 成功(顧客 {result.get('customer_id') or '-'}{held})")
    except Exception:  # noqa: BLE001 ログで業務を止めない
        pass
    return result


def card_read(timeout=30.0):
    """カード挿入を待って磁気(トラック2)を読む(鍵を取ってから実行・ログを残す入口)。"""
    return _with_card_lock("カード読取", _card_read, timeout)


def card_link(customer_id, timeout=30.0, keep=False):
    """磁気にトキワ形式を書き込む(鍵を取ってから実行・ログを残す入口)。"""
    return _with_card_lock("磁気書込(紐付け)", _card_link, customer_id, timeout, keep)


def card_issue(customer_id, face, timeout=60.0):
    """カードに書き込む: 磁気→券面→排出(鍵を取ってから実行・ログを残す入口)。"""
    return _with_card_lock("カード書き込み(磁気+券面)", _card_issue, customer_id, face, timeout)


def card_face_print(face):
    """券面だけ書き換えて排出する(鍵を取ってから実行)。会計確定後の券面更新はここを通る。"""
    return _with_card_lock("券面書換(会計後)", _card_face_print, face)


def card_eject():
    """装置内のカードを排出する(鍵を取ってから実行・ログを残す入口)。"""
    return _with_card_lock("カード排出", _card_eject)


def _with_card_lock(op, fn, *args):
    """カードの操作を1つずつ行う(2026-09-19)。★同時に2つ走ると COM3 を開けず必ず失敗する。
    待っても空かない時は、待ち続けずに**理由を返す**(店員が固まったと思わないように)。"""
    if not ENABLED:
        return _log_card(op, _skip())
    if not _CARD_LOCK.acquire(timeout=_CARD_WAIT):
        return _log_card(op, _card_busy())
    try:
        return _log_card(op, fn(*args))
    except CardPortError as e:
        return _log_card(op, {"error": str(e)})
    finally:
        _CARD_LOCK.release()


def _card_read(timeout=30.0):
    """カード挿入を待って磁気(トラック2)を読む。読んだ後カードは装置内に残る。
    トキワ形式: 顧客を返し、カードは保持したまま(宝飾ナビと同じ運用。会計確定時に
    券面を書き換えて排出する。会計しない場合は card_eject で返す)。2026-07-31 案A採用。
    未知カード: 続けて card_link で書換できるように保持。
    戻り {customer_id, held} | {unknown: true, raw} | {error} | {skipped}。"""
    if not ENABLED:
        return _skip()
    try:
        from tcp300ii import TCP300II, status_text
        with _card_dev() as dev:
            status, payload = dev.read_track2_fmt("4", resp_timeout=timeout)  # 逆7bit(宝飾ナビ/トキワ共通)
            if status != 0x20:
                try:
                    dev.reset()
                except Exception:  # noqa: BLE001
                    pass
                return {"error": "カードを読めませんでした: " + status_text(status)}
            raw = payload.decode("ascii", "replace").strip()
            if raw.startswith(CARD_PREFIX):
                cid = raw[len(CARD_PREFIX):]
                return {"customer_id": cid, "raw": raw, "held": True}
            return {"unknown": True, "raw": raw,
                    "message": "宝飾ナビ形式のカードです。顧客を選んで紐付けるとトキワ形式に書き換わります(カードは入れたまま)"}
    except Exception as e:  # noqa: BLE001
        return {"error": f"カード読取に失敗: {e}"}


def _card_link(customer_id, timeout=30.0, keep=False):
    """装置内のカード(または新たに挿入されたカード)へ、トキワ形式
    ("TKW"+顧客ID)を逆7bitで磁気書込する。初回紐付け(方式B)と再発行の両方に使う。

    keep=True … 書いたあと**排出せずに装置内へ保持する**(2026-09-04 店の指定)。
      レジで宝飾ナビ形式のカードを紐付けた直後は、そのまま会計に進みたい。
      ここで一度出すと、券面をポイント入りで書くために**もう一度入れ直す**ことになる。
      保持したままなら、会計確定時にいつもの流れ(券面書換→排出)に合流でき、
      **カードの出し入れは1回で済む**うえ、券面のポイントも**会計後の残高**になる。
    """
    if not ENABLED:
        return _skip()
    cid = str(customer_id or "").strip()
    if not cid:
        return {"error": "顧客が指定されていません"}
    data = (CARD_PREFIX + cid).encode("ascii", "replace")
    try:
        from tcp300ii import TCP300II, status_text
        with _card_dev() as dev:
            status = dev.write_track2(data, dataset_cmd=TCP300II.DATASET_REV7)
            if status != 0x20:
                # ★書けなかった時は必ず出す。装置に残すと次のお客様が使えない
                _eject_safe(dev)
                return {"error": "磁気書込に失敗: " + status_text(status)}
            if not keep:
                _eject_safe(dev)
            return {"ok": True, "customer_id": cid, "written": CARD_PREFIX + cid,
                    "held": bool(keep)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"カード書込に失敗: {e}"}


def _card_issue(customer_id, face, timeout=60.0):
    """ポイントカードに書き込む: 1回の挿入で「磁気書込(TKW+顧客ID)→券面印字→排出」まで行う。
    ★新品のカードにも、既に持っているカードの書き直しにも同じ処理を使う
      (画面の「💳 カードに書き込む」。以前は「会員証発行」という名前だった)。

    新品(磁気が空)のカードでも使える。読み取りを挟まずいきなり書き込むため、
    ★挿入されたカードの磁気は問答無用で上書きされる(予備カード・新品カードで使うこと)。
    face は db_query.card_face_data() の dict(名前・有効期限・ポイント・メッセージ)。
    """
    if not ENABLED:
        return _skip()
    cid = str(customer_id or "").strip()
    if not cid:
        return {"error": "顧客が指定されていません"}
    data = (CARD_PREFIX + cid).encode("ascii", "replace")
    try:
        from tcp300ii import TCP300II, status_text
        with _card_dev() as dev:
            # (1) 磁気書込。カードが入っていなければ装置が挿入を待つ
            status = dev.write_track2(data, dataset_cmd=TCP300II.DATASET_REV7,
                                      resp_timeout=timeout)
            if status != 0x20:
                return {"error": "磁気書込に失敗: " + status_text(status) +
                                 "(カードは装置内に残っています。取り出して再実行してください)"}
            # (2) 券面印字 → 排出(46h)。磁気は書けたので、ここで失敗しても呼出は使える
            st = dev.print_buffer_clear()
            if st != 0x20:
                _eject_safe(dev)
                return {"ok": True, "face_error": "印字バッファクリアに失敗: " + status_text(st),
                        "customer_id": cid, "written": CARD_PREFIX + cid}
            for c in build_card_face_cmds(face.get("name") or "", face.get("issued"),
                                          face.get("expiry"), face.get("points"),
                                          face.get("message") or "",
                                          face.get("kanji_mode") or "auto"):
                st = dev.set_print_text(c)
                if st != 0x20:
                    _eject_safe(dev)
                    return {"ok": True, "face_error": "印字データ設定に失敗: " + status_text(st),
                            "customer_id": cid, "written": CARD_PREFIX + cid}
            st = dev.erase_print_eject()
            if st != 0x20:
                _eject_safe(dev)
                return {"ok": True, "face_error": "券面の消去+印字に失敗: " + status_text(st),
                        "customer_id": cid, "written": CARD_PREFIX + cid}
            return {"ok": True, "customer_id": cid, "written": CARD_PREFIX + cid}
    except Exception as e:  # noqa: BLE001
        return {"error": f"ポイントカードへの書き込みに失敗: {e}"}


# ── 券面リライト印字(カード表面の文字の書き換え) ──
# 座標系(2026-07-29 実機グリッド印字で確定):
#   ・Yは小さいほど上(Y23〜319が使える。白枠上端≈Y0)
#   ・白枠内で印字できるのは X0〜約255(X240の目盛りが右端ぎりぎりだった)
#   ・文字は全角≈24ドット幅・半角≈12ドット幅
# 配置方向: '0'(縦置き+上書き)=カードを縦に持って横書き(宝飾ナビと同じ向き)。
# 縦置きグリッドの実測(2026-07-29): 使える範囲は X0〜約300 / Y約20〜230
#   (Y40〜Y200は白枠内・Y280は枠外の赤地。X240の目盛りは枠内に収まる)
FACE_DIR = "0"
FACE_LABEL_X = 20     # 項目名のX
FACE_VALUE_X = 130    # 値のX(有効期限=全角4文字96ドットの右に余白)
FACE_MAX_X = 300      # 白枠の右端
FACE_RIGHT_X = 290    # 右揃えの基準X(枠ぎりぎりだと欠けるため10ドット内側)
FACE_TOP_Y = 40       # 1行目のY(Y小=上)
FACE_LINE_H = 45      # 行送り。長い名前の5行構成(最終行Y220)でも下端230に収まる


def _dots(s):
    """印字幅(ドット)。全角24・半角12。"""
    return sum(24 if ord(c) > 0xFF else 12 for c in str(s))


ESC_B = b"\x1b"  # 41hテキスト中のESCシーケンス(文字サイズ指定等)


def _cmd(x, y, payload: bytes):
    """41hデータ列1件(ヘッダー+テキスト)。テキストにカンマを含み得るためヘッダーは常に付ける。"""
    return f"{FACE_DIR},{x},{y},".encode("ascii") + payload


def build_card_face_cmds(name, issued, expiry, points, message="", kanji_mode="auto"):
    """券面レイアウトを41hコマンドのデータ列(複数)にして返す(2026-07-29 レイアウト確定版)。
      お名前 ＋ 名前(縦倍)  … 長い名前(値幅170ドット超)は次の行に通常サイズで
      有効期限(通常)
      ポイント ＋ 数値(縦横倍)
      フリーメッセージ 最大2行(ラベルなし・全角22文字まで。空なら印字しない)
    発行日は券面から廃止(DBで見られるため)。余白は4ドットで詰める。
    ESC E11/E21/E22 で文字サイズを行ごとに明示する(前の行のサイズを引きずらない)。"""
    def sj(t):
        return device_bytes(t, kanji_mode)

    name_v = f"{name} 様"
    cmds = []
    long_name = FACE_VALUE_X + _dots(name_v) > FACE_MAX_X
    # 1行目: お名前ラベル(通常) + 名前(縦倍48ドット)。下端揃え
    y = FACE_TOP_Y + 28  # 縦倍の分だけ下端を下げる(上端は枠上部ぎりぎり)
    if not long_name:
        cmds.append(_cmd(FACE_LABEL_X, y, ESC_B + b"E11" + sj("お名前")))
        cmds.append(_cmd(FACE_VALUE_X, y, ESC_B + b"E21" + sj(name_v)))
    else:  # 長い名前: ラベル行の下に全幅・通常サイズで(行が1本増える)
        cmds.append(_cmd(FACE_LABEL_X, y, ESC_B + b"E11" + sj("お名前")))
        y += 28
        cmds.append(_cmd(30, y, ESC_B + b"E11" + sj(name_v)))
    # 有効期限(通常24ドット)
    y += 28
    cmds.append(_cmd(FACE_LABEL_X, y, ESC_B + b"E11" + sj("有効期限")))
    cmds.append(_cmd(FACE_VALUE_X, y, ESC_B + b"E11" + sj(str(expiry or ""))))
    # ポイント(数値は名前と同じ縦倍48ドット)。ラベルと下端揃え・数値は右揃え(桁が増えても右端が揃う)
    y += 52
    label = "ポイント"
    cmds.append(_cmd(FACE_LABEL_X, y, ESC_B + b"E11" + sj(label)))
    pts = f"{int(points or 0):,}"
    # 安全弁: 右揃えでラベルに重なる桁数になったら、数値を通常サイズ(半角12ドット)に落とす。
    # それでも重なる場合はラベルの右隣から左揃え(欠けさせない・重ねないことを優先)
    label_end = FACE_LABEL_X + _dots(label) + 8   # ラベル右端+余白
    size, unit = b"E21", 24                        # 縦倍(半角24ドット)
    x = FACE_RIGHT_X - len(pts) * unit
    if x < label_end:
        size, unit = b"E11", 12                    # 通常サイズにして幅を半分に
        x = FACE_RIGHT_X - len(pts) * unit
        if x < label_end:
            x = label_end                          # それでも入らなければ左揃えで逃がす
    cmds.append(_cmd(x, y, ESC_B + size + sj(pts)))
    # フリーメッセージ(通常・ラベルなし)。ポイントとの間に半行(16ドット)の余白を入れる。
    # 長い名前の時は行が1本増えているため1行まで
    gap = 16
    for seg in _face_message_lines(message, max_lines=1 if long_name else 2):
        y += 28 + gap
        gap = 0  # 余白はメッセージ1行目の前だけ
        cmds.append(_cmd(FACE_LABEL_X, y, ESC_B + b"E11" + sj(seg)))
    return cmds


def _face_message_lines(message, max_lines=2):
    """券面メッセージを枠幅(全角11文字=264ドット)で最大2行に整形する。改行も尊重。"""
    out = []
    width = FACE_MAX_X - FACE_LABEL_X
    for raw in str(message or "").splitlines():
        raw = raw.strip()
        cur, cw = "", 0
        for c in raw:
            w = 24 if ord(c) > 0xFF else 12
            if cw + w > width:
                out.append(cur)
                cur, cw = c, w
            else:
                cur += c
                cw += w
        if cur:
            out.append(cur)
    return [s for s in out if s][:max_lines]


def build_card_grid_cmds():
    """座標グリッド(較正用)の41hデータ列。カードに座標の目盛りを印字し、写真から
    白枠の正確な範囲(X/Yの上限下限)を割り出すために使う。
    縦置き(FACE_DIR='0')の座標範囲: X0〜319 / Y0〜479。"""
    cmds = []
    for y in (40, 120, 200, 280, 360, 440):
        cmds.append(f"{FACE_DIR},0,{y},Y{y}".encode("ascii"))
    for x in (80, 160, 240):
        cmds.append(f"{FACE_DIR},{x},40,X{x}".encode("ascii"))
    return cmds


def _card_face_print(face):
    """カード券面を消去→印字→排出する(46h)。face={name, issued, expiry, points}。
    カードが装置内に無ければ挿入を待つ。磁気は触らない(磁気書換は card_link)。"""
    if not ENABLED:
        return _skip()
    try:
        from tcp300ii import TCP300II, status_text
        with _card_dev() as dev:
            st = dev.print_buffer_clear()
            if st != 0x20:
                return {"error": "印字バッファクリアに失敗: " + status_text(st)}
            for c in build_card_face_cmds(face.get("name") or "", face.get("issued"),
                                          face.get("expiry"), face.get("points"),
                                          face.get("message") or "",
                                          face.get("kanji_mode") or "auto"):
                st = dev.set_print_text(c)
                if st != 0x20:
                    return {"error": "印字データ設定に失敗: " + status_text(st)}
            st = dev.erase_print_eject()
            if st != 0x20:
                return {"error": "券面の消去+印字に失敗: " + status_text(st)}
            return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"error": f"券面印字に失敗: {e}"}


def _card_eject():
    """装置内のカードを排出する(紐付け中止・画面の「⏏ カード排出」)。

    ★「カードが入っていなかった」を失敗として返さない(2026-09-18)。
      排出ボタンをどの画面からでも押せるようにしたので、空押しは普通に起こる。
      装置は 0x22「処理対象カード無し」を返すだけなので、no_card として知らせ、
      画面では赤帯ではなく「カードは入っていませんでした」と出す。
    """
    if not ENABLED:
        return _skip()
    try:
        from tcp300ii import TCP300II, status_text
        with _card_dev() as dev:
            try:
                _, status, _payload = dev.eject()
            except Exception:  # noqa: BLE001 読取直後のDLE拒否などはリセットで押し出す
                _eject_safe(dev)
                return {"ok": True, "note": "リセットで排出しました"}
            if status == 0x22:
                return {"ok": True, "no_card": True}
            if status != 0x20:
                return {"error": "カード排出に失敗: " + status_text(status)}
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"error": f"カード排出に失敗: {e}"}


def _eject_safe(dev):
    """排出。読取直後にDLE拒否される個体差があるため、失敗したらリセットで排出する。"""
    try:
        dev.eject()
    except Exception:  # noqa: BLE001
        try:
            dev.reset()
        except Exception:  # noqa: BLE001
            pass


def hw_status():
    """機器モードと接続情報(画面の設定・診断表示用)。"""
    return {"enabled": ENABLED, "printer": PRINTER_NAME, "printerCom": PRINTER_COM,
            "cardPort": CARD_PORT}

# メモ: 券面レイアウトの座標(FACE_*)は実機の印字結果を見て調整する。
# テストは 券面印字テスト.bat (hardware/card_face_test.py) で行う。
