"""tokiwa.db から画面用データ(TOKIWA_DATA と同一形状)を組み立て、会計を書き込む。

UIの描画コードを変えずに済むよう、埋め込み版と同じ配列の並びで返す。
"""
import contextlib, hashlib, json, re, secrets, sqlite3, datetime, unicodedata

import taxes   # 消費税の計算。★税率と税額の出し方はここ1か所。画面側(TAXブロック)と対で持つ
# 機器に送る漢字の変換(﨑→? の件。2026-12-16)。**機器に送るのと同じ関数**で
# 「お名前がどう刷られるか」を判定するために読む。送信そのものは行わない。
import devices


@contextlib.contextmanager
def write_lock(con):
    """お金・在庫を動かす処理を排他する(BEGIN IMMEDIATE)。

    SQLiteの既定(遅延トランザクション)では、書き込みロックは最初のINSERT/UPDATEまで
    取られない。そのため「在庫を確認 → 伝票を作る」のような読んでから書く処理は、
    店内共有で2台が同時に会計すると**両方が確認を通過して二重販売が成立し得る**。
    BEGIN IMMEDIATE で最初から書き込みロックを取り、他方は busy_timeout の間待つ。

    ・入れ子で呼ばれた場合(既にトランザクション中)は何もしない=外側のロックに任せる
    ・例外時は ROLLBACK。途中まで書いた伝票が残らない
    ・内側で con.commit() を呼ばないこと(ロックが切れて排他の意味がなくなる)
    """
    if con.in_transaction:
        yield
        return
    prev = con.isolation_level
    con.isolation_level = None          # トランザクションを自前で管理する
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            con.execute("ROLLBACK")
            raise
        con.execute("COMMIT")
    finally:
        con.isolation_level = prev

GLASS_PAT = re.compile(r"メガネ|眼鏡|レンズ|フレーム|ﾒｶﾞﾈ|ﾚﾝｽﾞ|ﾌﾚｰﾑ")

# 仕入先マスタでメガネに割り当てたジャンル名(SUPPLIER_GENRES の1つ)。
# 品名が型番だけの商品(POLICE VPLP39J 等)は文字では判定できないので、
# 「メガネのメーカーから仕入れた品か」で補う(2026-09-05)。
GLASSES_GENRE = "メガネ"
# 処方箋の紐付け候補で、メガネと判定できなかった購入を出す上限(新しい順)
RX_OTHER_MAX = 100


def normjp(s):
    """検索照合用の正規化(1か所に集約)。全角/半角・半角カナ/全角カナ・大文字/小文字の
    違いを吸収する。NFKC(全角英数→半角・半角カナ→全角カナ等)＋casefold(大小文字)。
    ここを直せば、これを使う全項目の照合ルールが一斉に変わる。SQLiteにも関数登録して使う。"""
    if s is None:
        return None
    return unicodedata.normalize("NFKC", str(s)).casefold()


_KANJI_DIGITS = {"〇": 0, "零": 0, "一": 1, "二": 2, "三": 3, "四": 4,
                 "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
# 「丁目/番地/番/号」の**直前にある漢数字だけ**を数字に直す。
# ★地名まで直すと「一ノ瀬町」が「1ノ瀬町」になってしまうので、必ず単位の直前に限ること。
_RE_KANJI_BEFORE_UNIT = re.compile(r"[〇零一二三四五六七八九十]+(?=(?:丁目|番地|番|号))")
_RE_ADDR_UNIT = re.compile(r"丁目|番地|番|号")
# 数字にはさまれている時だけ、区切りの記号として扱う(地名の「の」「ノ」を壊さないため)
_RE_ADDR_SEP = re.compile(r"(?<=\d)[\s　]*[のノ‐‑–—−ー―－-][\s　]*(?=\d)")
_RE_ADDR_SPACE = re.compile(r"[\s　]+")
_RE_DIGITS = re.compile(r"\d+")
ADDR_PAD = 6   # 番地の桁合わせ。文字のまま比べても数の順になるようにする


def _kanji_to_num(m):
    """十八→18 / 二十→20 / 三十五→35 / 十→10 / 五→5"""
    s = m.group(0)
    if "十" not in s:
        return "".join(str(_KANJI_DIGITS.get(c, "")) for c in s)
    a, _, b = s.partition("十")
    tens = 1 if a == "" else _KANJI_DIGITS.get(a, 1)
    ones = 0 if b == "" else _KANJI_DIGITS.get(b, 0)
    return str(tens * 10 + ones)


def addr_sort_key(s):
    """住所の**並べ替え用**のものさし(2026-10-28 店の指摘)。表示は元の文字のまま。

    ★番地の書き方が揃っていないせいで、同じ場所の方が一覧でバラバラになっていた。
      「1-8」と「1丁目8番地」が別物として並び、間に別の番地の方が入ってしまう。
      さらに番地が**文字として**比べられていたため「10」が「2」より前に来ていた。
    そこで、比べる時だけ次の形に揃える:
      ・全角/半角・大文字小文字をならす(NFKC + casefold)
      ・「丁目/番地/番/号」→「-」、数字にはさまれた「の・ノ・ー・−」→「-」
      ・漢数字→数字(★「丁目」等の直前だけ。「一ノ瀬町」を壊さないため)
      ・空白を詰め、数字は ADDR_PAD 桁にそろえる
        → **ただの文字の比較でも数の順**になる(SQLiteのORDER BYでもJSでも同じ結果)
    ★画面側(tokiwa-ui.html の addrSortKey)と**同じ決まり**にすること。
      サーバーで並べる表(複合検索)と画面で並べる表(顧客管理)で順番が食い違わないため。
    """
    t = unicodedata.normalize("NFKC", str(s or "")).casefold()
    t = _RE_KANJI_BEFORE_UNIT.sub(_kanji_to_num, t)
    t = _RE_ADDR_UNIT.sub("-", t)
    t = _RE_ADDR_SEP.sub("-", t)
    t = _RE_ADDR_SPACE.sub("", t)
    t = re.sub(r"-+", "-", t).rstrip("-")
    return _RE_DIGITS.sub(lambda m: m.group(0).zfill(ADDR_PAD), t)


def norm_code(s):
    """バーコード/商品番号の照合用に幅を正規化する。スキャナやレジの入力欄が全角(かな)
    モードだと数字が全角(２０５…)で入るため、NFKC で全角英数・全角ハイフン等を半角へ揃える。
    商品番号は英字(R-5000 等)の大小を区別する必要があるので casefold はしない(幅だけ揃える)。"""
    if s is None:
        return ""
    return unicodedata.normalize("NFKC", str(s)).strip()
FRAME_PAT = re.compile(r"フレーム|ﾌﾚｰﾑ|frame", re.I)
LENS_PAT = re.compile(r"レンズ|ﾚﾝｽﾞ|lens|非球面|累進", re.I)


def _rx_misassign(stored_flag, lens_name, frame_name):
    """処方箋の宝飾誤登録フラグを表示用に補正する(②即効の補正)。
    レンズ名/フレーム名に「メガネ・眼鏡・レンズ・フレーム」を含むものは正当なメガネ品なので
    誤登録扱いにしない(取込時の判定漏れ=全角レンズ等による誤検知を、再取込前でも消す)。"""
    if not stored_flag:
        return False
    for nm in (lens_name, frame_name):
        if nm and GLASS_PAT.search(str(nm)):
            return False
    return True

# 旧・宝飾ナビ由来のゴミ担当名(担当者フィールドにランク/DM/ライオンズ等を無理やり
# 詰め込んだ複合タグ)を判定する。例:「Aランク：三輪」「Ｌ○○」「ライオンズ」。
# レジ会計担当のワンタップ表示から外す/一括整理の対象にする。
_JUNK_STAFF_PAT = re.compile(r"ランク|ライオンズ|Ｌｉｏｎｓ|Lions|ＤＭ|[：:]")


def _is_junk_staff_name(name):
    """担当者名が旧タグ(本物の店員でない)っぽいかを判定する。"""
    if not name:
        return False
    return bool(_JUNK_STAFF_PAT.search(str(name)))


def glass_kind(*texts):
    """フレーム/レンズの別を判定(分類名や品名から)"""
    s = " ".join(t for t in texts if t)
    if FRAME_PAT.search(s):
        return "frame"
    if LENS_PAT.search(s):
        return "lens"
    return ""



def ensure_schema(con):
    """後付けした列がDBに無ければ自動で足す(冪等)。pull直後にmigrate_dbを忘れても
    サーバーが動くための保険。列不足でクエリが落ちて『在庫0件』等になるのを防ぐ。"""
    # 仕入先マスタ(分類フラグ付き)。無ければ作る
    con.execute("""CREATE TABLE IF NOT EXISTS supplier_master (
        name  TEXT PRIMARY KEY,   -- 仕入先名(products.supplier と一致)
        genre TEXT,                -- 商品ジャンル: 宝石/メガネ/時計/その他(未設定はNULL)
        fucho_head TEXT            -- 符丁の頭(メーカー符丁カナ)。漢字名でも正しく出すため名前と別管理
    )""")
    # 汎用マスタ(商品分類・保管場所・支払方法など「名前の一覧」型を1テーブルで管理)
    con.execute("""CREATE TABLE IF NOT EXISTS master_items (
        master_type TEXT NOT NULL,   -- category / location / pay_method ...
        name        TEXT NOT NULL,
        PRIMARY KEY (master_type, name)
    )""")
    # 写真プール: まとめて撮影した未割当の商品写真(商品登録前に一括アップロードしておき、
    # 商品登録・修正の時にここから選んで紐づける)。割り当てたら行を消す(ファイルは残す)。
    con.execute("""CREATE TABLE IF NOT EXISTS photo_pool (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        filename    TEXT NOT NULL,
        uploaded_at TEXT
    )""")
    # レジ入出金: 顧客の買い物と無関係な現金の出入り(代引手数料・収入印紙・両替・経費等)。
    # amountは +入金 / -出金。日報のレジ締め金額・入出金合計に反映する。顧客IDは持たない。
    con.execute("""CREATE TABLE IF NOT EXISTS cash_movements (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        category    TEXT,                -- 区分(経費/両替/代引手数料/収入印紙/その他)
        amount      INTEGER NOT NULL,    -- +入金 / -出金
        note        TEXT,
        staff_name  TEXT,
        occurred_at TEXT                 -- 発生日 YYYY-MM-DD
    )""")
    # アプリ設定(キー・バリュー)。顧客ランク基準などをJSONで保存する。
    con.execute("""CREATE TABLE IF NOT EXISTS app_settings (
        key   TEXT PRIMARY KEY,
        value TEXT
    )""")
    # 棚卸し(実地在庫の照合)。現物を確認した商品を記録し、在庫台帳との差異を出す。
    con.execute("""CREATE TABLE IF NOT EXISTS stocktake_checks (
        product_key TEXT PRIMARY KEY,
        checked_at  TEXT
    )""")
    # ★売上金額の訂正の記録(2026-11-07 店の指定)。「売った金額が違っていた」を、
    #   取消して打ち直さずに直せるようにする。それまでは取消→打ち直ししか手が無く、
    #   掛売だと**入金の記録が2件並んで「二重に受け取ったのか」と混乱する**状態だった。
    #   ★明細の金額そのものを直す(領収書・保証書・購入履歴がすべてそろうため)。
    #     ただし**元の金額は必ずここに残す**(電子帳簿保存法「訂正の事実と内容を
    #     確認できること」。取消の voided_by/voided_reason と同じ考え方)。
    #   ★日報はこの記録を見て「売った日は訂正前の金額・訂正した日に差額のマイナス」を出す
    #     (締めた日の日報は後から変えない、という2026-08-06の決めごとに合わせる)。
    con.execute("""CREATE TABLE IF NOT EXISTS sale_line_corrections (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        line_id      INTEGER NOT NULL,
        slip_id      INTEGER,
        old_amount   INTEGER NOT NULL,   -- 訂正前の金額
        new_amount   INTEGER NOT NULL,   -- 訂正後の金額
        corrected_at TEXT NOT NULL,      -- 訂正した日時
        corrected_by TEXT,               -- ログインユーザー(詐称できない)
        corrected_staff TEXT,            -- 操作した担当者(必須)
        reason       TEXT,               -- 訂正の理由(必須)
        recv_applied INTEGER             -- 売掛の残高から引いた額
    )""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_slc_line ON sale_line_corrections(line_id)")
    # ★明細の組み替え(2026-11-18 店の指定)。1点を2点に分ける/3点を2点にまとめる。
    #   ★合計は変えない決まりなので、売上・日報・売掛・ポイント・買上累計は動かない。
    con.execute("""CREATE TABLE IF NOT EXISTS sale_line_regroups (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        slip_id      INTEGER,
        done_at      TEXT NOT NULL,
        done_by      TEXT,
        done_staff   TEXT,
        reason       TEXT,
        before_json  TEXT,   -- 元が何行でいくらだったか
        after_json   TEXT,   -- 組み替え後
        total        INTEGER
    )""")
    # ★支払方法の訂正(2026-11-29 店の指定)。「現金で受け取ったのにクレジットで打った」等。
    #   それまで支払方法を後から直す手が無く、取消して打ち直すしかなかった。
    #   合計は変えないので売上・日報の金額は動かず、内訳だけが正しくなる。
    con.execute("""CREATE TABLE IF NOT EXISTS slip_payment_corrections (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        slip_id      INTEGER,
        corrected_at TEXT NOT NULL,
        corrected_by TEXT,
        corrected_staff TEXT,
        reason       TEXT,
        before_json  TEXT,   -- 元の支払内訳
        after_json   TEXT,   -- 直したあと
        total        INTEGER
    )""")
    # ★棚卸しの「控え」(2026-11-05 店の指定)。棚卸しを始めた瞬間の在庫を丸ごと写し取る。
    #   それまでは分母が**今この瞬間の在庫**だったため、営業しながら何日もかけると
    #     ・確認済みの商品が売れると**進捗が巻き戻る**
    #     ・期間中に仕入れた商品が「未確認」として出てくる
    #     ・棚に無い商品が「売れた」のか「紛失」のか区別できない
    #   という状態だった。控えを固定すれば、営業中に何日かけても数が動かない。
    #   ★上代・下代も写し取る。後から価格を直しても**年度末の在庫金額が変わらない**ため。
    con.execute("""CREATE TABLE IF NOT EXISTS stocktake_batches (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        taken_at     TEXT NOT NULL,     -- 控えを取った日時(＝基準日)
        note         TEXT,              -- 「2026年度末」など
        closed_at    TEXT,              -- 締めた日時(NULL=進行中)
        total_count  INTEGER,           -- 基準日の在庫点数
        total_list   INTEGER,           -- 基準日の上代合計
        total_cost   INTEGER,           -- 基準日の下代合計
        auto_key     TEXT               -- 自動で取った控えの目印(例 FY-2026-12)。二重取り防止
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS stocktake_snapshot (
        batch_id    INTEGER NOT NULL,
        product_key TEXT NOT NULL,
        product_no  TEXT, name TEXT, category TEXT, location TEXT, supplier TEXT,
        list_price  INTEGER, cost_price INTEGER,
        PRIMARY KEY (batch_id, product_key)
    )""")
    # ログインユーザー(ロール別アクセス制御④)。schema.sql と同形。無いDBでも動くように。
    con.execute("""CREATE TABLE IF NOT EXISTS app_users (
        user_id      TEXT PRIMARY KEY,
        store_code   TEXT,
        display_name TEXT,
        role         TEXT NOT NULL DEFAULT 'staff',  -- admin=管理者/staff=社員/part=パート
        pass_hash    TEXT,                            -- NULL=未設定(初回ログイン時に本人が設定)
        active       INTEGER NOT NULL DEFAULT 1
    )""")
    # ログインセッション(トークン→ユーザー)。サーバー再起動してもログイン状態が残るようDBに置く。
    con.execute("""CREATE TABLE IF NOT EXISTS app_sessions (
        token      TEXT PRIMARY KEY,
        user_id    TEXT NOT NULL,
        created_at TEXT
    )""")
    # ユーザーが1人もいなければ初期管理者を作る(パスワードは初回ログイン時に設定)
    if not con.execute("SELECT 1 FROM app_users LIMIT 1").fetchone():
        con.execute("INSERT INTO app_users(user_id, display_name, role) VALUES ('admin', '管理者', 'admin')")
        con.commit()

    def cols(t):
        try:
            return {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        except sqlite3.Error:
            return set()
    adds = [
        ("products", "image_file", "TEXT"),
        ("products", "brand", "TEXT"),
        ("products", "metal", "TEXT"),
        ("sale_lines", "voided", "INTEGER DEFAULT 0"),
        ("sale_lines", "voided_at", "TEXT"),
        ("sales_slips", "voided", "INTEGER DEFAULT 0"),
        ("customers", "district", "TEXT"),
        ("customers", "exclude_stats", "INTEGER DEFAULT 0"),
        ("customers", "tel2", "TEXT"), ("customers", "note", "TEXT"),
        ("customers", "postal", "TEXT"), ("customers", "address2", "TEXT"),
        ("customers", "email", "TEXT"),
        ("customer_families", "linked_customer_id", "TEXT"),
        ("receivable_entries", "method", "TEXT"),  # 売掛入金の支払方法(現金/銀行振込/カード/その他。空=現金扱い)
        ("repairs", "photo_files", "TEXT"),  # 修理お預かり品の写真ファイル名(カンマ区切り。B-6)
        ("products", "fucho", "TEXT"),  # 符丁(下代を隠す店内符牒。仕入先頭文字＋数字部)。パートには送らない
        # 値札(タグ)に刷る2項目。宝飾ナビから引き継ぐ(2026-08-03 実データで所在を特定)
        ("products", "maker_no", "TEXT"),  # 品番(仕入先の商品コード)。宝飾ナビ d_siire.strsirsycode
        ("products", "tag_name", "TEXT"),  # タグ用の短い品名。宝飾ナビ d_item.strtaghinname
        # 仕入伝票番号(仕入先の納品書・伝票の番号)。2026-09-05 追加。
        # ★登録した商品を後から実務で追う時のカギになる項目(宝飾ナビにもあった)。
        #   宝飾ナビ側の元データは d_siire(仕入テーブル)にあるが、d_siire は**取込を
        #   一切実装していない**(scripts/diag_unused_columns.py 参照)。よって
        #   既存の21万件は空のままで、これから登録する商品にだけ入る。
        ("products", "purchase_slip_no", "TEXT"),
        # 伝票日付(仕入先の伝票に書かれた日付)。2026-09-05 追加。
        # ★宝飾ナビ d_siire.datdendate。実データで88.2%(148,377件)入っており、
        #   納品書No(12.5%)よりずっと入力率が高い。「いつ仕入れたか」を追える。
        #   products.registered_at(登録日=トキワに登録した日)とは別物。
        ("products", "purchase_slip_date", "TEXT"),
        ("supplier_master", "fucho_head", "TEXT"),  # 仕入先ごとの符丁頭カナ(漢字名対策)
        # 仕入先コード(宝飾ナビ m_siiresaki.strsircode)。2026-09-03 追加。
        # ★取込時は「コード→名前」の変換に使うだけで**保存していなかった**ため、
        #   既存DBには入っていない。scripts/fill_supplier_codes.py で後から埋める
        #   (再取込は不要)。空のままでも画面は動く(コード順では末尾に並ぶ)。
        ("supplier_master", "code", "TEXT"),
        # トキワでポイントカードを書いた日(2026-09-04)。★カードの重複発行を防ぐため。
        # これが入っていれば「確実に持っている」。空でも、宝飾ナビ由来のポイント履歴が
        # あれば「昔のカードを持っているはず」と推測できる(card_state_map を参照)。
        ("customers", "card_written_at", "TEXT"),
        # ★お客様が「ポイントカードは要らない」とおっしゃった記録(2026-09-04)。
        #   これが無いと、来店のたびに毎回お尋ねしてしまう(お客様は毎回断ることになる)。
        #   「まだ聞いていない人」と「断られた人」を区別するために持つ。
        ("customers", "card_declined_at", "TEXT"),
        # ログイン画面・ユーザー管理での並び順(小さい順)。未設定(NULL)は末尾＝新しく作った人は下に付く
        ("app_users", "sort_order", "INTEGER"),
        # 2026-09-01の最終取込で宝飾ナビから引き継ぐ項目(2026-08-29 実データ診断で列を特定)。
        # ここまで取込漏れだったもの。9/1を逃すと二度と入れられないため優先して足した。
        ("products", "sub_stone", "TEXT"),      # 脇石の石種。d_item.strsecode → m_ishi
        ("products", "sub_carat1", "TEXT"),     # 脇石1の重量。d_item.cursubjuryo1
        ("products", "sub_carat2", "TEXT"),     # 脇石2の重量。d_item.cursubjuryo2
        ("products", "sub_category", "TEXT"),   # 中分類。d_item.strcbuncode → m_cbunrui
        ("customers", "dm_note", "TEXT"),       # DM備考。d_user.strbikname1(転居先不明/手紙出さない/受取拒否)
        ("products", "is_consignment", "INTEGER DEFAULT 0"),  # 受託品フラグ(売上になっても残す。後日精算の識別用)
        # ★消費税(2026-09-02)。8%(軽減税率)の商品を扱うことになったので税率を持たせる。
        #   products = その商品の税率 / sale_lines = 会計した時点の税率を焼き付けたもの。
        #   明細に焼き付けるのは、あとで商品の税率を直しても**過去の伝票を変えない**ため。
        ("products", "tax_rate", "INTEGER"),
        ("sale_lines", "tax_rate", "INTEGER"),
        ("products", "consign_settled", "INTEGER DEFAULT 0"),  # 受託の後日精算(原価入力)が済んだか
        ("prescriptions", "frame_type", "TEXT"),  # フレームの種類(セル/メタル/ツーポ/ナイロール)
        # ポイント履歴の「お買上げ日」(宝飾ナビ d_pointhistory.dathakko)。2026-09-06 追加。
        # ★これまで occurred_at にこの列を入れていたため、履歴の日付が全部
        #   「2011-09-02」等の同じ日付になっていた。宝飾ナビの画面が日付として
        #   出しているのは**処理日時(datinpdate)**の方。occurred_at は処理日時にし、
        #   お買上げ日はこの列に分けて持つ(宝飾ナビと同じ2列)。
        ("point_transactions", "bought_at", "TEXT"),
        # メガネレンズのカラー(2026-09-10)。宝飾ナビは商品の**ブランド欄**にカラー品番
        # (COPR50F 等)を入れて管理していた(m_brand.strbrname で確認)。処方箋側には
        # 項目が無いので、トキワで持つ。紐付けたレンズ商品のブランドを初期値に入れ、
        # 番号なし(手打ち)のレンズでも手で書けるようにする。
        ("prescriptions", "lens_color", "TEXT"),
        # 処方箋のメモ(2026-09-19 店の指定)。「前回きつめと言われた」「鼻パッド低めで」など、
        # **その処方箋についての話**を残す欄。顧客メモ(人について)・商品情報(買い物について)
        # では次に作り直す時に見つけにくいため。★宝飾ナビの「アイ備考2」(d_shohosen.strbiko2)
        # の取込先もここ(取込は別途)。
        ("prescriptions", "note", "TEXT"),
        # ★代表フラグ(2026-09-10 店の指定で復活)。宝飾ナビ d_user.lngdaihyoflg。
        #   同じご家族に何通もDMを出さないための印。家族5人でも「代表(奥様など)」に
        #   印を付けておけば、DMは1通で済む。1=代表 / 0・空=そうでない。
        ("customers", "is_family_rep", "INTEGER"),
        ("receivables", "slip_id", "INTEGER"),    # 起票元の売上伝票(併用払いの内訳を辿るため)
        # 入金履歴にも起票元の伝票を持たせる(2026-09-14)。★これが無いと「どの入金履歴が
        # どの売上のものか」を辿れず、売上を取り消しても履歴の「掛売」行を相殺できない。
        # 実際に、打ち直した売上の「掛売 ¥50,000」が履歴に残り、2件掛売があったように見えた。
        ("receivable_entries", "slip_id", "INTEGER"),
        ("products", "ring_fingers", "TEXT"),  # はめる指(複数可。カンマ区切り)
        ("products", "ring_size", "TEXT"),     # リングサイズ(フリー入力。#10.5 や 12号 等)
        ("sales_slips", "receipt_note", "TEXT"),  # その会計だけのレシート一言(再印字でも同じ内容が出る)
        # 取消(訂正・返品)の記録。電子帳簿保存法の「訂正・削除の事実と内容を確認できること」
        # に対応し、店舗運営上も「誰が・なぜ取り消したか」を追えるようにする(2026-07-31)。
        #   voided_by    … ログインユーザー(認証済み・詐称できない=監査の証拠)
        #   voided_staff … 取消操作をした担当者(レジと同じワンタップ選択・実務の記録)
        #   voided_reason… 取消理由(必須。「誰が」より「なぜ」が後から効く)
        ("sale_lines", "voided_by", "TEXT"),
        ("sale_lines", "voided_staff", "TEXT"),
        ("sale_lines", "voided_reason", "TEXT"),
        ("sales_slips", "voided_at", "TEXT"),
        ("sales_slips", "voided_by", "TEXT"),
        ("sales_slips", "voided_staff", "TEXT"),
        ("sales_slips", "voided_reason", "TEXT"),
        # ホームの「お声がけ」で、同じ用件を二度出さないための鍵。
        # 例「誕生日:1234:2026」「修理納期:57」。✓を押すとこの鍵つきで履歴に記録し、
        # 次からその用件は一覧に出さない(2026-08-06 追加)。
        ("approach_history", "ref_key", "TEXT"),
        # 返金方法(現金/クレジット/ポイント等)。取消時に選ぶ。返品日の現金締めに
        # 現金返金だけを反映するために必要(2026-08-06 税理士確認に基づく)。
        ("sale_lines", "refund_method", "TEXT"),
        ("sales_slips", "refund_method", "TEXT"),
        # レジ入出金の取消(2026-09-24 店の指定・案1)。★行は消さず「打ち消しの行」を足す。
        # 消す方式にしなかったのは、間違えた記録ごと消えると**なぜその日の現金が
        # 合わなかったのか**を後から追えなくなるため(売上の取消と同じ考え方)。
        #   void_of       … この行が打ち消している元の行のid(打ち消しの行だけ入る)
        #   voided_by_id  … この行を打ち消した行のid(元の行だけ入る。二重取消を防ぐ鍵)
        #   voided_by     … 取り消したログインユーザー(サーバーが入れる=詐称できない)
        #   voided_reason … 取消理由(必須。「誰が」より「なぜ」が後から効く)
        #   operator      … 記録した時のログインユーザー
        ("cash_movements", "void_of", "INTEGER"),
        ("cash_movements", "voided_by_id", "INTEGER"),
        ("cash_movements", "voided_by", "TEXT"),
        ("cash_movements", "voided_reason", "TEXT"),
        ("cash_movements", "operator", "TEXT"),
        # 自動で取った在庫の控えの目印(同じ期末で二重に取らないため)。2026-11-16
        ("stocktake_batches", "auto_key", "TEXT"),
        # ★組み替えで消えた明細の印(2026-11-18)。voided=1 にして集計からは外すが、
        #   「取消」ではないので**日報の返品行・返金の内訳には出さない**。
        #   合計は残った行で保たれているため、返品のマイナスを立てると二重に減る。
        ("sale_lines", "void_kind", "TEXT"),
        # 金額の訂正で、差額のうちポイントで返した分(2026-11-29)
        ("sale_line_corrections", "point_applied", "INTEGER"),
    ]
    changed = False
    for table, col, decl in adds:
        c = cols(table)
        if c and col not in c:
            try:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                changed = True
            except sqlite3.Error:
                pass
    # staff.is_register(レジ会計担当としてワンタップバーに出すか)。デフォルトは
    # 0(非表示)。宝飾ナビ由来の担当者は数百件規模になりがちで、全員表示→不要な
    # ものだけ手動でOFFにする方式だとクリック数が膨大になるため、逆に全員非表示から
    # 必要な人だけマスタ画面でONにする運用にする(実店舗は数人〜十数人のため負担が少ない)。
    scols = cols("staff")
    if scols and "is_register" not in scols:
        try:
            con.execute("ALTER TABLE staff ADD COLUMN is_register INTEGER DEFAULT 0")
            changed = True
        except sqlite3.Error:
            pass
    # 後付けの索引(既存DBにも自動で張る)。schema.sql と対で管理すること。
    # idx_rx_line: 明細→処方箋の逆引き。この抜けが原因で、明細の多い顧客の詳細表示に
    # 10秒超かかっていた(2026-08-06)。「検索に使う外部キーには必ず索引」の原則。
    try:
        con.execute("CREATE INDEX IF NOT EXISTS idx_rx_line ON prescriptions(sale_line_id)")
        changed = True
    except sqlite3.Error:
        pass
    if changed:
        con.commit()


def stock_stats(con):
    """在庫サマリ(状態=在庫の商品のみ)。上代=list_price(税込)、下代=cost_price(税別)。
    粗利率 = (1 - 下代×(1+消費税率) / 上代) × 100 … 下代を税込換算して上代(税込)と比較。
    ※消費税率は当面10%固定。会計確定・返品でリアルタイムに変わるので、UIからも取り直せる。"""
    con.row_factory = sqlite3.Row
    TAX_RATE = 0.10
    srow = con.execute("""SELECT COUNT(*) c, COALESCE(SUM(list_price),0) lt, COALESCE(SUM(cost_price),0) ct
                          FROM products WHERE state='在庫'""").fetchone()
    s_count, s_list, s_cost = srow["c"], srow["lt"] or 0, srow["ct"] or 0
    s_margin = round((1 - (s_cost * (1 + TAX_RATE)) / s_list) * 100, 1) if s_list else 0
    return {"count": s_count, "listTotal": s_list, "costTotal": s_cost,
            "marginRate": s_margin, "taxRate": TAX_RATE}


def stocktake_scan(con, product_no):
    """棚卸しのスキャン: 商品番号で在庫品を1点、現物確認済みにする(棚卸台帳に記録)。
    ・在庫状態の同番号のうち、まだ未確認の1点を確認済みにする(同番号が複数あれば繰り返しスキャンで順に)。
    ・在庫状態でない番号(売却済み等)は警告を返す。存在しない番号はエラー。
    ・同じ品番の在庫が複数ある場合(移行データに少数あり)は same_no / remaining を返し、
      「同番号がもう何点あるか」を画面に出せるようにする(現物を1点ずつスキャンすれば全部消える)。"""
    con.row_factory = sqlite3.Row
    no = str(product_no or "").strip()
    if not no:
        raise ValueError("商品番号を入力してください")
    where, wargs = _resolve_code_conditions(no)  # バーコードは品番(先頭5桁)等で照合
    rows = con.execute(
        f"SELECT product_key, product_no, name, state, location, list_price "
        f"FROM products WHERE {where}", wargs).fetchall()
    if not rows:
        # ★桁数不足・チェックデジット不一致など「バーコードの読み取り失敗」らしい入力は、
        #   「商品が台帳にない」とは別のメッセージにする(2026-08-03)。
        #   実機テストで、値札のバーコードが規格(80%)未満の縮小率のため読み取りエラーが
        #   一定数出ることを確認した。読み取り失敗を「商品が登録されていない」と誤解されると
        #   現場が混乱するため、数字だけで8桁以上(=手入力の5桁品番より明らかに長い、
        #   スキャンらしい入力)なのに一致しない場合は、専用のメッセージで案内する。
        #   ※13桁ちょうどでチェックデジットも正しい「正常なEAN-13」は _resolve_code_conditions
        #     の時点で候補条件に入るため、ここに来る13桁はほぼ誤読(桁抜け・桁化け)。
        digits_only = norm_code(no)
        if digits_only.isdigit() and len(digits_only) >= 8:
            return {"result": "scan_failed", "product_no": no,
                    "message": "バーコードの読み取りに失敗しました(桁数不足や誤読の可能性)"}
        return {"result": "not_found", "product_no": no, "message": "その商品番号は台帳にありません"}
    instock = [r for r in rows if r["state"] == "在庫"]
    if not instock:
        return {"result": "not_instock", "product_no": no, "name": rows[0]["name"],
                "message": "この番号は在庫状態ではありません(売却済み等)"}
    # ★控えを取った後に入った商品は今回の対象外。読んでも進まないので、その場で伝える
    #   (黙って受け付けると「読んだのに数が増えない」と混乱するため。2026-11-05)
    b = stocktake_open_batch(con)
    if b:
        in_snap = {r[0] for r in con.execute(
            "SELECT product_key FROM stocktake_snapshot WHERE batch_id=? AND product_key IN (%s)"
            % ",".join("?" * len(instock)), [b["id"]] + [r["product_key"] for r in instock])}
        if not in_snap:
            return {"result": "not_in_batch", "product_no": no, "name": instock[0]["name"],
                    "message": "この商品は今回の棚卸しの対象外です"
                               "(" + str(b["taken_at"]) + " に控えを取った後に入った商品)"}
        instock = [r for r in instock if r["product_key"] in in_snap]
    checked_keys = {r[0] for r in con.execute(
        "SELECT product_key FROM stocktake_checks WHERE product_key IN (%s)" %
        ",".join("?" * len(instock)), [r["product_key"] for r in instock])}
    target = next((r for r in instock if r["product_key"] not in checked_keys), None)
    if not target:
        return {"result": "already", "product_no": no, "name": instock[0]["name"],
                "message": "この番号の在庫は全て確認済みです"}
    con.execute("INSERT OR REPLACE INTO stocktake_checks(product_key, checked_at) VALUES (?, datetime('now','localtime'))",
                (target["product_key"],))
    # 開始日時が未設定なら、最初のスキャンで記録(リセットせず使い始めた場合の保険)
    if not _stocktake_started(con):
        _set_setting(con, "stocktake_started_at", datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    con.commit()
    # 同じ品番の在庫が他にもある場合、残りの未確認点数を返す(現物を1点ずつスキャンすれば消える)
    remaining = sum(1 for r in instock
                    if r["product_key"] != target["product_key"] and r["product_key"] not in checked_keys)
    return {"result": "ok", "product_no": target["product_no"] or no, "name": target["name"],
            "location": target["location"], "product_key": target["product_key"],
            "list_price": target["list_price"], "same_no": len(instock), "remaining": remaining}


def _set_setting(con, key, value):
    con.execute("INSERT INTO app_settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _stocktake_started(con):
    row = con.execute("SELECT value FROM app_settings WHERE key='stocktake_started_at'").fetchone()
    return row[0] if row and row[0] else None


FISCAL_MONTH_KEY = "fiscal_month"        # 決算月(既定12)。設定・マスターから変えられる
ACTIVE_BATCH_KEY = "stocktake_active_batch"   # いま数えている控え(無ければ棚卸しをしていない)


def fiscal_month(con):
    """決算月(1〜12)。既定は12月。"""
    r = con.execute("SELECT value FROM app_settings WHERE key=?", (FISCAL_MONTH_KEY,)).fetchone()
    try:
        m = int(str(r[0])) if r and r[0] else 12
    except (TypeError, ValueError):
        m = 12
    return m if 1 <= m <= 12 else 12


def set_fiscal_month(con, month):
    try:
        m = int(str(month).strip())
    except (TypeError, ValueError):
        raise ValueError("決算月は1〜12の数字で選んでください")
    if not 1 <= m <= 12:
        raise ValueError("決算月は1〜12で選んでください")
    _set_setting(con, FISCAL_MONTH_KEY, str(m))
    con.commit()
    return {"fiscal_month": m}


def _month_last_day(y, m):
    return datetime.date(y + (m // 12), (m % 12) + 1, 1) - datetime.timedelta(days=1)


def last_fiscal_end(today, month):
    """今日より前に過ぎた直近の決算期末の日付を返す。
    ★期末の当日はまだ終わっていないので、控えは**翌日以降**に取る。"""
    end = _month_last_day(today.year, month)
    if today <= end:
        end = _month_last_day(today.year - 1, month)
    return end


def take_stock_snapshot(con, note=None, auto_key=None):
    """★在庫の控えを1件作る(2026-11-16 作り直し)。**記録するだけ**。

    ★棚卸しの進捗(stocktake_checks)には**一切触らない**。
      ここを一緒にすると、毎年末の自動の控えが**数えている途中の棚卸しを消してしまう**
      (2026-11-16 店とのやりとりで気づいた。1日で終わらないから複数日かけるのが目的
       なのに、それを消しては本末転倒)。
    上代・下代も写し取るので、あとから価格を直しても**その時点の在庫金額は変わらない**。
    auto_key … 自動で取った控えの目印(同じ期末で二重に取らないため)
    """
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with write_lock(con):
        cur = con.execute("INSERT INTO stocktake_batches(taken_at, note, auto_key) VALUES (?,?,?)",
                          (now, (str(note or "").strip() or None), auto_key))
        bid = cur.lastrowid
        con.execute("""INSERT INTO stocktake_snapshot
                       (batch_id,product_key,product_no,name,category,location,supplier,list_price,cost_price)
                       SELECT ?,product_key,product_no,name,category,location,supplier,list_price,cost_price
                       FROM products WHERE state='在庫'""", (bid,))
        row = con.execute("""SELECT COUNT(*), COALESCE(SUM(list_price),0), COALESCE(SUM(cost_price),0)
                             FROM stocktake_snapshot WHERE batch_id=?""", (bid,)).fetchone()
        con.execute("""UPDATE stocktake_batches SET total_count=?, total_list=?, total_cost=?
                       WHERE id=?""", (row[0], row[1], row[2], bid))
    return {"ok": True, "batch_id": bid, "taken_at": now, "note": note,
            "total_count": row[0], "total_list": row[1], "total_cost": row[2]}


def auto_fiscal_snapshot(con, today=None):
    """★決算期末の控えを自動で取る(2026-11-16 店の指定)。押し忘れを無くすため。

    自動バックアップと同じ「日付が変わったか見る」仕組みから呼ぶ。期末の**翌日以降**に
    初めて起動した時に取れるので、**大晦日に店のPCを落としていても大丈夫**
    (翌朝の起動時はまだ1件も売れていないので、期末の在庫と同じ)。
    同じ期末で二重に取らないよう auto_key で見分ける。
    取るだけで、棚卸しの進捗には触らない。
    戻り: 取ったら控えの情報 / 取る必要が無ければ None

    ★**期末から31日を過ぎていたら取らない**(2026-11-23 動作確認で見つけた不具合)。
      これが無いと「期末より後ならいつでも取る」ため、たとえば**11月に初めて起動**した
      だけで、**その日の在庫が「2025年12月末(年度末)」という名前で控えられる**
      (11か月ぶんずれた中身に、年度末という名前が付く)。年度末の在庫金額は決算で使う
      数字なので、**間違ったものが黙って残るのが一番まずい**。
      新しいDBに入れ替えた直後・長く起動していなかった時も同じ事故になる。
      → 期末の翌日〜31日以内(=翌月のうち)に起動した時だけ取る。大晦日にPCを
        落としていても翌月のうちに1度起動すれば取れるので、店の運用は変わらない。
      ★取らなかった時は auto_key を残さないので、**次の年度末はきちんと取れる**。
        その年のぶんが要る時は、棚卸し画面から手で控えを取れる(名前も自分で付けられる)。
    """
    today = today or datetime.date.today()
    m = fiscal_month(con)
    end = last_fiscal_end(today, m)
    if not (0 < (today - end).days <= 31):
        return None
    key = "FY-%04d-%02d" % (end.year, end.month)
    if con.execute("SELECT 1 FROM stocktake_batches WHERE auto_key=?", (key,)).fetchone():
        return None
    # ★在庫が1件も無い時は取らない(DBを入れ替えた直後などに空の控えを作らない)
    if not con.execute("SELECT 1 FROM products WHERE state='在庫' LIMIT 1").fetchone():
        return None
    return take_stock_snapshot(con, "%d年%d月末(年度末)" % (end.year, end.month), auto_key=key)


def stocktake_open_batch(con):
    """いま数えている控えを返す。棚卸しをしていなければ None。"""
    con.row_factory = sqlite3.Row
    r = con.execute("SELECT value FROM app_settings WHERE key=?", (ACTIVE_BATCH_KEY,)).fetchone()
    if not r or not r[0]:
        return None
    return con.execute("SELECT * FROM stocktake_batches WHERE id=?", (r[0],)).fetchone()


def stocktake_start(con, batch_id=None, note=None):
    """★棚卸しを始める(2026-11-16 作り直し)。**どの控えを数えるか**を決める。

    batch_id を渡せばその控え(例: 自動で取った年度末)を数える。渡さなければ
    **その場で新しく控えを取って**数える(月末以外に棚卸しをしたい時)。
    ★数えた記録(stocktake_checks)はここでだけ消える。自動の控えでは消えない。
    """
    con.row_factory = sqlite3.Row
    if batch_id:
        b = con.execute("SELECT * FROM stocktake_batches WHERE id=?", (int(batch_id),)).fetchone()
        if not b:
            raise ValueError("その控えが見つかりません")
        bid, taken_at = b["id"], b["taken_at"]
        info = {"batch_id": bid, "taken_at": taken_at, "note": b["note"],
                "total_count": b["total_count"], "total_list": b["total_list"],
                "total_cost": b["total_cost"], "reused": True}
    else:
        r = take_stock_snapshot(con, note)
        bid, taken_at = r["batch_id"], r["taken_at"]
        info = dict(r, reused=False)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    with write_lock(con):
        con.execute("DELETE FROM stocktake_checks")
        con.execute("UPDATE stocktake_batches SET closed_at=NULL WHERE id=?", (bid,))
        _set_setting(con, ACTIVE_BATCH_KEY, str(bid))
        _set_setting(con, "stocktake_started_at", now)
    info["ok"] = True
    info["started_at"] = now
    return info


def rename_stocktake_batch(con, batch_id, note):
    """控えに名前を付ける/変える(「2026年度末」など)。"""
    if not con.execute("SELECT 1 FROM stocktake_batches WHERE id=?", (int(batch_id),)).fetchone():
        raise ValueError("その控えが見つかりません")
    con.execute("UPDATE stocktake_batches SET note=? WHERE id=?",
                (str(note or "").strip()[:60] or None, int(batch_id)))
    con.commit()
    return {"ok": True, "batch_id": int(batch_id), "note": note}


def stocktake_close(con):
    """棚卸しを締める。★控えはそのまま残るので、年度末在庫の帳票はいつでも出せる。"""
    b = stocktake_open_batch(con)
    if not b:
        raise ValueError("進行中の棚卸しがありません")
    con.execute("UPDATE stocktake_batches SET closed_at=? WHERE id=?",
                (datetime.datetime.now().strftime("%Y-%m-%d %H:%M"), b["id"]))
    _set_setting(con, ACTIVE_BATCH_KEY, "")
    con.commit()
    return {"ok": True, "batch_id": b["id"]}


def stocktake_summary(con):
    """棚卸しの進捗と差異。★分母は「控え」(基準日の在庫)なので、営業中に売れても
    仕入れても動かない(2026-11-05)。

    未確認を2つに分ける:
      ・この期間に売れた … レジを通った＝その時点で現物があった証拠。**探さなくてよい**
      ・見つからない   … まだ棚にあるはずなのに確認できていない。これが本当の差異
    ★取消・返品で在庫に戻った商品は「また棚にある」ので、**見つからない側**に入る
      (今の状態で判定しているので自動でそうなる)。
    控えが無い(まだ一度も始めていない)時は、今までどおり**今の在庫**で数える。
    """
    con.row_factory = sqlite3.Row
    b = stocktake_open_batch(con)
    if not b:
        # 控えが無い場合(古いDB・まだ始めていない)。従来の数え方で出す
        total = con.execute("SELECT COUNT(*) FROM products WHERE state='在庫'").fetchone()[0]
        checked = con.execute("""SELECT COUNT(*) FROM stocktake_checks s
                                 JOIN products p ON p.product_key=s.product_key AND p.state='在庫'""").fetchone()[0]
        unchecked = [{"product_no": r["product_no"], "name": r["name"], "location": r["location"],
                      "list_price": r["list_price"], "why": "見つからない"}
                     for r in con.execute(
                         """SELECT product_no,name,location,list_price FROM products p
                            WHERE p.state='在庫'
                              AND p.product_key NOT IN (SELECT product_key FROM stocktake_checks)
                            ORDER BY product_no""")]
        return {"started": False, "total": total, "checked": checked, "unchecked": unchecked,
                "unchecked_count": len(unchecked), "sold_count": 0, "missing_count": len(unchecked),
                "added_count": 0, "started_at": _stocktake_started(con) if checked > 0 else None,
                "taken_at": None, "note": None, "total_list": None, "total_cost": None}

    bid = b["id"]
    total = b["total_count"] or 0
    checked = con.execute("SELECT COUNT(*) FROM stocktake_checks c "
                          "JOIN stocktake_snapshot s ON s.batch_id=? AND s.product_key=c.product_key",
                          (bid,)).fetchone()[0]
    unchecked, sold, missing = [], 0, 0
    for r in con.execute("""SELECT s.product_no, s.name, s.location, s.list_price, s.cost_price,
                                   COALESCE(p.state,'(削除済み)') state
                            FROM stocktake_snapshot s
                            LEFT JOIN products p ON p.product_key = s.product_key
                            WHERE s.batch_id=?
                              AND s.product_key NOT IN (SELECT product_key FROM stocktake_checks)
                            ORDER BY s.product_no""", (bid,)):
        # ★今「在庫」でないものは、控えを取った後に出ていった=レジを通った(または受託等へ)。
        #   現物があった証拠になるので探さなくてよい。在庫のままなら本当に見つかっていない。
        why = "見つからない" if r["state"] == "在庫" else "この期間に売れた"
        if why == "見つからない":
            missing += 1
        else:
            sold += 1
        unchecked.append({"product_no": r["product_no"], "name": r["name"],
                          "location": r["location"], "list_price": r["list_price"],
                          "why": why, "state": r["state"]})
    # 控えを取った後に入った商品(今回の対象外。数だけ知らせる)
    added = con.execute("""SELECT COUNT(*) FROM products p WHERE p.state='在庫'
                           AND p.product_key NOT IN
                               (SELECT product_key FROM stocktake_snapshot WHERE batch_id=?)""",
                        (bid,)).fetchone()[0]
    return {"started": True, "batch_id": bid, "taken_at": b["taken_at"], "note": b["note"],
            "total": total, "total_list": b["total_list"], "total_cost": b["total_cost"],
            "checked": checked, "unchecked": unchecked, "unchecked_count": len(unchecked),
            "sold_count": sold, "missing_count": missing, "added_count": added,
            "started_at": b["taken_at"]}


def stocktake_batches(con):
    """控えの一覧(年度末在庫の帳票で選ぶため)。新しい順。"""
    con.row_factory = sqlite3.Row
    act = stocktake_open_batch(con)
    act_id = act["id"] if act else None
    return [{"id": r["id"], "taken_at": r["taken_at"], "note": r["note"], "closed_at": r["closed_at"],
             "total_count": r["total_count"], "total_list": r["total_list"], "total_cost": r["total_cost"],
             "auto": bool(r["auto_key"]), "active": r["id"] == act_id}
            for r in con.execute("SELECT * FROM stocktake_batches ORDER BY id DESC")]


def stocktake_stock_report(con, batch_id):
    """★年度末在庫の帳票(2026-11-05 店の指定)。控えを取った時点の在庫を、
    その時点の上代・下代で出す。**後から価格を直しても金額は変わらない**。"""
    con.row_factory = sqlite3.Row
    try:
        bid = int(batch_id)
    except (TypeError, ValueError):
        raise ValueError("控えが指定されていません")
    b = con.execute("SELECT * FROM stocktake_batches WHERE id=?", (bid,)).fetchone()
    if not b:
        raise ValueError("その控えが見つかりません")
    rows = [{"product_no": r["product_no"], "name": r["name"], "category": r["category"],
             "location": r["location"], "supplier": r["supplier"],
             "list_price": r["list_price"], "cost_price": r["cost_price"]}
            for r in con.execute("""SELECT * FROM stocktake_snapshot WHERE batch_id=?
                                    ORDER BY category, product_no""", (bid,))]
    # 分類ごとの小計(決算の内訳に使えるように)
    by_cat = {}
    for r in rows:
        c = by_cat.setdefault(r["category"] or "(分類なし)", {"count": 0, "list": 0, "cost": 0})
        c["count"] += 1
        c["list"] += r["list_price"] or 0
        c["cost"] += r["cost_price"] or 0
    return {"batch": {"id": b["id"], "taken_at": b["taken_at"], "note": b["note"],
                      "closed_at": b["closed_at"], "total_count": b["total_count"],
                      "total_list": b["total_list"], "total_cost": b["total_cost"]},
            "rows": rows,
            "by_category": [dict(category=k, **v) for k, v in sorted(by_cat.items())]}


def stocktake_reset(con):
    """棚卸しの確認記録を全消去(新しい棚卸しを始める)。★その場で控えを取り直す。"""
    return stocktake_start(con)


# ── ホームの「今週のお声がけ」 ────────────────────────────────────────────
# 期間の決め方は店の運用に合わせて決めた(2026-08-06)。ここを直せば全部追随する。
CARE_POINT_DAYS = 30    # ポイント失効の何日前から出すか
CARE_REPAIR_DAYS = 7    # 修理の引渡予定日の何日前から出すか
CARE_MAX = 12           # ホームに一度に出す最大件数(超えた分は「他○件」)


def _add_years(d, years):
    """日付にN年足す。2月29日は28日に寄せる(閏年でない年に存在しないため)。"""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return d.replace(year=d.year + years, day=28)


def _parse_date(s):
    """'YYYY-MM-DD'(時刻が付いていても可)を date にする。読めなければ None。"""
    t = str(s or "")[:10]
    try:
        return datetime.date.fromisoformat(t)
    except ValueError:
        return None


def _care_skip_outreach(r):
    """こちらから連絡する用件(誕生日・記念日・ポイント)の対象外か。

    DMを出さない相手は外す。**とくに死去された方の誕生日をお声がけ候補に出すのは
    事故なので必ず外す。**集計対象外(ななし等)も連絡先として扱わない。
    ※修理納期はこの判定を通さない。お預かり品を返す義務があり、連絡の可否とは別のため。
    """
    if r["exclude_stats"]:
        return True
    return bool(dm_block_reason(r["address"])) or dm_is_blocked(r["dm_ok"])


def care_list(con):
    """ホームの「今週のお声がけ」に出す項目を集める。

    4種類。期間は店の運用に合わせて決めた(2026-08-06):
      誕生日      … 今月ぶん全部。ただし**過ぎた日は出さない**
      結婚記念日  … 同じ
      ポイント失効 … 失効日(最終購入日 + card_expiry_years年)の30日前から
      修理納期    … 引渡予定日の7日前から。**過ぎた分は出し続け overdue=1 で強調**

    ✓を押した用件は approach_history に ref_key つきで記録され、二度と出てこない。
    """
    con.row_factory = sqlite3.Row
    today = datetime.date.today()
    mm = f"{today.month:02d}"

    done = {r["ref_key"] for r in con.execute(
        "SELECT ref_key FROM approach_history WHERE COALESCE(ref_key,'')<>''")}
    items = []

    def add(kind, r, when, ref_key, detail="", overdue=False):
        if ref_key in done:
            return
        items.append({
            "kind": kind, "customer_id": r["customer_id"], "name": r["name"],
            "staff_name": r["staff_name"], "date": when.isoformat(),
            "when_text": f"{when.month}/{when.day}", "detail": detail,
            "overdue": 1 if overdue else 0, "ref_key": ref_key,
        })

    # ── 誕生日・結婚記念日(今月ぶん・過ぎた日は出さない) ──
    for kind, col in (("誕生日", "birthday"), ("結婚記念日", "wedding_day")):
        for r in con.execute(f"""SELECT customer_id,name,staff_name,address,dm_ok,exclude_stats,
                                        {col} d
                                 FROM customers
                                 WHERE COALESCE({col},'')<>'' AND substr({col},6,2)=?""", (mm,)):
            d = _parse_date(r["d"])
            if not d or d.day < today.day or _care_skip_outreach(r):
                continue
            add(kind, r, datetime.date(today.year, today.month, d.day),
                f"{kind}:{r['customer_id']}:{today.year}")

    # ── ポイント失効間近(失効日の30日前から) ──
    years = max(1, int(point_settings(con).get("card_expiry_years") or 5))
    for r in con.execute("""SELECT c.customer_id,c.name,c.staff_name,c.address,c.dm_ok,
                                   c.exclude_stats, b.balance,
                                   MAX(s.sold_at) last_buy
                            FROM customers c
                            JOIN point_balances b ON b.customer_id=c.customer_id AND b.balance>0
                            LEFT JOIN sales_slips s ON s.customer_id=c.customer_id
                                 AND COALESCE(s.voided,0)=0
                            GROUP BY c.customer_id"""):
        last = _parse_date(r["last_buy"])
        if not last or _care_skip_outreach(r):
            continue
        expiry = _add_years(last, years)
        left = (expiry - today).days
        if 0 <= left <= CARE_POINT_DAYS:
            add("ポイント失効", r, expiry,
                f"ポイント失効:{r['customer_id']}:{expiry.year}",
                detail=f"{r['balance']:,}pt({expiry.month}/{expiry.day}まで)")

    # ── 修理納期(7日前から。過ぎた分も出し続ける) ──
    for r in con.execute("""SELECT rp.id, rp.item_name, rp.promised_at,
                                   c.customer_id, c.name, c.staff_name
                            FROM repairs rp JOIN customers c ON c.customer_id=rp.customer_id
                            WHERE COALESCE(rp.promised_at,'')<>''
                                  AND COALESCE(rp.status,'') <> '引渡済み'"""):
        d = _parse_date(r["promised_at"])
        if not d:
            continue
        left = (d - today).days
        if left <= CARE_REPAIR_DAYS:
            add("修理納期", r, d, f"修理納期:{r['id']}",
                detail=r["item_name"] or "", overdue=left < 0)

    # 期限が近い順。過ぎているものを先頭に出す(放置が一番まずいため)
    items.sort(key=lambda x: (not x["overdue"], x["date"]))
    return {"items": items[:CARE_MAX], "total": len(items)}


def record_care_done(con, p):
    """ホームの「お声がけ」の✓。アプローチ履歴に記録し、同じ用件を二度出さないようにする。

    undo=1 で取り消す(押し間違いを戻せるようにする。記録を消すだけ)。
    """
    cid = str(p.get("customer_id") or "").strip()
    ref_key = str(p.get("ref_key") or "").strip()
    if not cid or not ref_key:
        raise ValueError("お声がけの対象が指定されていません")
    with write_lock(con):
        if p.get("undo"):
            con.execute("DELETE FROM approach_history WHERE ref_key=?", (ref_key,))
        else:
            # 二重に押されても履歴が増えないようにする
            row = con.execute("SELECT 1 FROM approach_history WHERE ref_key=?", (ref_key,)).fetchone()
            if not row:
                con.execute("""INSERT INTO approach_history
                                 (customer_id,approach_date,kind,title,staff_name,done,ref_key)
                               VALUES (?,?,?,?,?,1,?)""",
                            (cid, datetime.date.today().isoformat(),
                             str(p.get("kind") or ""), str(p.get("title") or ""),
                             p.get("staff_name"), ref_key))
    con.commit()
    return {"ok": True, "care": care_list(con)}


def build_blob(con):
    """全画面ぶんのデータを1つのdictにまとめて返す(埋め込み版と同一形状)。"""
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    # 売上合算(累計・2026年度・最終購入日)を明細から算出
    totals, y2026, last_buy = {}, {}, {}
    for r in cur.execute("""
        SELECT s.customer_id cid, SUM(l.amount) tot,
               SUM(CASE WHEN s.sold_at LIKE '2026%' THEN l.amount ELSE 0 END) y26,
               MAX(s.sold_at) last
        FROM sales_slips s JOIN sale_lines l ON l.slip_id = s.slip_id
        WHERE s.customer_id IS NOT NULL AND l.amount IS NOT NULL
              AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
        GROUP BY s.customer_id"""):
        totals[r["cid"]] = r["tot"] or 0
        y2026[r["cid"]] = r["y26"] or 0
        last_buy[r["cid"]] = r["last"]

    customers = []
    for r in cur.execute("""SELECT customer_id,name,kana,tel,staff_name,address,birthday,gender,wedding_day,
                                   is_test,note,postal,address2,tel2,email,rank,dm_ok,district,exclude_stats,
                                   store_code,is_family_rep
                            FROM customers ORDER BY is_test DESC, CAST(customer_id AS INTEGER)"""):
        cid = r["customer_id"]
        customers.append([
            cid, r["name"], r["kana"], r["tel"], r["staff_name"], r["address"],
            r["birthday"], r["gender"], totals.get(cid, 0), y2026.get(cid, 0), r["wedding_day"],
            r["is_test"], r["note"], last_buy.get(cid),   # 11=テスト印 12=用途 13=最終購入日
            r["postal"], r["address2"],                    # 14=郵便番号 15=建物名等
            r["tel2"], r["email"],                         # 16=携帯電話(TEL2) 17=eメール
            r["rank"], r["dm_ok"], r["district"], r["exclude_stats"],  # 18=ランク 19=DM 20=地区 21=集計対象外
            # 22=店舗コード(顧客管理の絞り込み用。2026-09-06)。d_user の管理店舗(strkanritenpo)由来
            r["store_code"],
            r["is_family_rep"],   # 23=代表フラグ(家族に1通だけDMを出すための印。2026-09-10)
        ])

    def group(sql, key_idx=0):
        d = {}
        for row in cur.execute(sql):
            vals = list(row)
            d.setdefault(str(vals[key_idx]), []).append(vals[1:])
        return d

    sales = group("""SELECT s.customer_id, s.sold_at, COALESCE(l.free_name, p.name), l.info,
                            l.amount, s.pay_method, s.staff_name, p.product_no
                     FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
                     LEFT JOIN products p ON l.product_key = p.product_key
                     WHERE s.customer_id IS NOT NULL
                           AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
                     ORDER BY s.sold_at DESC""")

    families = group("""SELECT customer_id, name, relation, gender, birthday, linked_customer_id, id
                        FROM customer_families ORDER BY id""")

    urikake = group("""SELECT customer_id, id, product_name, bought_at, down_payment, balance, last_paid_at,
                              slip_id
                       FROM receivables ORDER BY bought_at DESC, id DESC""")
    # 売掛行の末尾に「同じ会計での支払内訳」を入れる(現金＋クレジット＋掛売の併用払いで、
    # 現金/クレジットをいくら受け取ったかを売掛明細から確認できるようにする)
    _pt = slip_pay_texts(con)
    for _rows in urikake.values():
        for _r in _rows:
            _r[6] = _pt.get(_r[6]) or None
    urikake_hist = group("""SELECT customer_id, entry_date, entry_type, product_name, amount, paid, method
                            FROM receivable_entries ORDER BY entry_date DESC""")

    # ★同じ日付の中は id(採番順)で決着させる(2026-09-06)。occurred_at は**日付だけ**なので、
    #   同じ日に2件以上動くと並び順が決まらず、SQLiteは登録順(=古い順)で返していた。
    #   そのため**その日に足した行が一番下**に出ていた。画面はこの順で描くだけなので、
    #   さらに「履歴の先頭=最新残高」を使う残高表示(renderPoint)まで古い値になり得た。
    point_tx = group("""SELECT customer_id, occurred_at, tx_type, add_points, use_points, balance,
                               bought_at
                        FROM point_transactions ORDER BY occurred_at DESC, id DESC""")
    points = {str(r["customer_id"]): r["balance"]
              for r in cur.execute("SELECT customer_id, balance FROM point_balances")}
    card_state = card_state_map(con)

    approach = group("""SELECT customer_id, approach_date, kind, title, staff_name
                        FROM approach_history ORDER BY approach_date DESC""")

    rx = {}
    for r in cur.execute("SELECT * FROM prescriptions ORDER BY id DESC"):
        name_l, name_f = r["lens_name"], r["frame_name"]
        # 誤登録判定は取込時に商品分類で確定済み(jewelry_misassign)の値のみを使う。
        # 商品名の文字列に対する正規表現の再判定はPT/SV等の短い断片で誤検知するため行わない。
        misassign = bool(r["jewelry_misassign"])
        rx.setdefault(str(r["customer_id"]), []).append({
            "id": r["id"], "rx_no": r["rx_no"], "purpose": r["purpose"],
            "lens_name": name_l, "frame_name": name_f,
            "lens_price": r["lens_price"], "frame_price": r["frame_price"], "total": r["total_sell"],
            "misassign": misassign, "sale_line_id": r["sale_line_id"],
            "sph_r": r["sph_r"], "sph_l": r["sph_l"], "cyl_r": r["cyl_r"], "cyl_l": r["cyl_l"],
            "ax_r": r["ax_r"], "ax_l": r["ax_l"], "pri_r": r["pri_r"], "pri_l": r["pri_l"],
            "base_r": r["base_r"], "base_l": r["base_l"],
            "pri2_r": r["pri2_r"], "pri2_l": r["pri2_l"], "base2_r": r["base2_r"], "base2_l": r["base2_l"],
            "add_r": r["add_r"], "add_l": r["add_l"],
            "pd_far_both": r["pd_far_both"], "pd_far_r": r["pd_far_r"], "pd_far_l": r["pd_far_l"],
            "pd_near_both": r["pd_near_both"], "pd_near_r": r["pd_near_r"], "pd_near_l": r["pd_near_l"],
            "naked_both": r["naked_both"], "naked_r": r["naked_r"], "naked_l": r["naked_l"],
            "corrected_both": r["corrected_both"], "corrected_r": r["corrected_r"], "corrected_l": r["corrected_l"],
            "handler": r["handler"], "rx_date": r["rx_date"],
        })

    # 処方箋に未紐付けの「メガネ関連の購入明細」(処方箋追加時に選べる候補)
    linked = set(r[0] for r in cur.execute(
        "SELECT sale_line_id FROM prescriptions WHERE sale_line_id IS NOT NULL"))
    # ★ここは単体HTML(埋め込みデータ)用なので**メガネと判定できたものだけ**にする。
    #   全顧客ぶんの明細22万件を入れるとファイルが巨大になるため。
    #   「判定から外れた購入も選べる」のは customer_detail(1人ぶんを都度取得)側で行う。
    #   マイナス金額(宝飾ナビの赤黒)を外すのと仕入先ジャンルで拾うのは、こちらにも入れる。
    rx_candidates = {}
    for r in cur.execute("""
        SELECT s.customer_id cid, l.line_id, s.sold_at, l.amount,
               COALESCE(l.free_name, p.name) nm, p.is_glasses g, p.category cat,
               p.brand brand,
               (SELECT 1 FROM supplier_master sm
                 WHERE sm.name = p.supplier AND sm.genre = ?) gsup
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        WHERE s.customer_id IS NOT NULL
              AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0""", (GLASSES_GENRE,)):
        nm = r["nm"] or ""
        is_glass = (r["g"] == 1 or r["gsup"] == 1 or bool(GLASS_PAT.search(nm))
                    or free_name_genre(nm) == "メガネ")
        if is_glass and r["line_id"] not in linked and (r["amount"] or 0) >= 0:
            rx_candidates.setdefault(str(r["cid"]), []).append(
                [r["line_id"], r["sold_at"], nm, r["amount"], glass_kind(r["cat"], nm), 1,
                 RX_BUCKET_GLASS, r["brand"]])   # [7]=ブランド欄(レンズのカラー)

    products = []
    # ★並びは search_products の rows と同じにする(画面が同じ番号で読むため)。
    #   11=ブランド 12=地金 13=仕入伝票番号
    for r in cur.execute("""SELECT product_no,name,category,list_price,state,location,
                                   center_stone,center_carat,product_key,image_file,cost_price,supplier,
                                   brand,metal,purchase_slip_no
                            FROM products ORDER BY product_no"""):
        stone = r["center_stone"] or ""
        if stone and r["center_carat"]:
            stone += f' {r["center_carat"]}ct'
        products.append([r["product_no"], r["name"], r["category"], r["list_price"],
                         r["state"], r["location"], stone or None, r["product_key"], r["image_file"],
                         r["cost_price"], r["supplier"], r["brand"], r["metal"],
                         r["purchase_slip_no"]])

    repairs = []
    for r in cur.execute("""SELECT id,repair_no,customer_id,item_name,issue,estimate,
                                   received_at,promised_at,status,completed_at,staff_name,note,photo_files
                            FROM repairs ORDER BY id DESC"""):
        repairs.append({
            "id": r["id"], "repair_no": r["repair_no"], "customer_id": r["customer_id"],
            "item_name": r["item_name"], "issue": r["issue"], "estimate": r["estimate"],
            "received_at": r["received_at"], "promised_at": r["promised_at"],
            "status": r["status"], "completed_at": r["completed_at"],
            "staff_name": r["staff_name"], "note": r["note"],
            "photos": [x for x in (r["photo_files"] or "").split(",") if x],
        })

    # 在庫サマリ(状態=在庫の商品のみ)。会計確定・返品でリアルタイムに変わるため /api/stock_stats でも取り直せる。
    stock_summary = stock_stats(con)

    # 支払方法の内訳(フラット配列)。日報等で「支払方法別の実額」を正確に集計するために使う
    # (1会計が複数方法に分かれる場合、明細1行ごとの支払方法は代表ラベルに過ぎないため)
    tenders = []
    for r in cur.execute("""SELECT s.sold_at, sp.method, sp.amount, s.customer_id
                            FROM sale_payments sp JOIN sales_slips s ON s.slip_id = sp.slip_id
                            WHERE (COALESCE(s.voided,0)=0
                                   OR substr(COALESCE(s.voided_at,''),1,10) <> s.sold_at)
                            ORDER BY s.sold_at DESC"""):
        tenders.append([r["sold_at"], r["method"], r["amount"], str(r["customer_id"])])

    # 店舗の一覧(顧客管理の絞り込みに出す)。数件しかないので毎回そのまま渡す
    stores = [[r["store_code"], r["name"]] for r in cur.execute(
        "SELECT store_code, name FROM stores ORDER BY store_code")]

    return dict(customers=customers, sales=sales, families=families, points=points, stores=stores,
                cardState=card_state,
                pointTx=point_tx, urikake=urikake, urikakeHist=urikake_hist,
                approach=approach, rx=rx, rxCandidates=rx_candidates, products=products,
                repairs=repairs, tenders=tenders, stockStats=stock_summary,
                care=care_list(con),
                pointSettings=point_settings(con),
                # 本番運用の開始日。処方箋の紐付け候補で「これより前を隠す」判定に使う
                opStart=OPERATION_START,
                tagSettings=tag_settings(con),
                warrantySettings=warranty_settings(con))


def build_blob_light(con):
    """起動時にブラウザへ渡す軽量データ。重い明細(売上/処方箋/処方箋候補/ポイント履歴/
    アプローチ/商品)は含めず、顧客一覧と小さな集計だけを返す(全データ一括送信=60MB超を回避)。
    重い明細は必要時に取得する:
      顧客詳細 → /api/customer_detail  / 商品 → /api/products
      日報・期間集計 → /api/daily_sales, /api/slip_lines
    """
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    # 一覧表示に要る集計値(累計・当年度・最終購入日)は明細から先に算出しておく
    totals, y_cur, last_buy = {}, {}, {}
    cur_year = str(datetime.date.today().year)
    for r in cur.execute("""
        SELECT s.customer_id cid, SUM(l.amount) tot,
               SUM(CASE WHEN s.sold_at LIKE ? THEN l.amount ELSE 0 END) yc,
               MAX(s.sold_at) last
        FROM sales_slips s JOIN sale_lines l ON l.slip_id = s.slip_id
        WHERE s.customer_id IS NOT NULL AND l.amount IS NOT NULL
              AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
        GROUP BY s.customer_id""", (cur_year + "%",)):
        totals[r["cid"]] = r["tot"] or 0
        y_cur[r["cid"]] = r["yc"] or 0
        last_buy[r["cid"]] = r["last"]

    customers = []
    for r in cur.execute("""SELECT customer_id,name,kana,tel,staff_name,address,birthday,gender,wedding_day,
                                   is_test,note,postal,address2,tel2,email,rank,dm_ok,district,exclude_stats,
                                   store_code,is_family_rep
                            FROM customers ORDER BY is_test DESC, CAST(customer_id AS INTEGER)"""):
        cid = r["customer_id"]
        customers.append([
            cid, r["name"], r["kana"], r["tel"], r["staff_name"], r["address"],
            r["birthday"], r["gender"], totals.get(cid, 0), y_cur.get(cid, 0), r["wedding_day"],
            r["is_test"], r["note"], last_buy.get(cid),
            r["postal"], r["address2"], r["tel2"], r["email"],
            r["rank"], r["dm_ok"], r["district"], r["exclude_stats"],  # 18=ランク 19=DM 20=地区 21=集計対象外
            # 22=店舗コード(顧客管理の絞り込み用。2026-09-06)。d_user の管理店舗(strkanritenpo)由来
            r["store_code"],
            r["is_family_rep"],   # 23=代表フラグ(家族に1通だけDMを出すための印。2026-09-10)
        ])

    def group(sql, key_idx=0):
        d = {}
        for row in cur.execute(sql):
            vals = list(row)
            d.setdefault(str(vals[key_idx]), []).append(vals[1:])
        return d

    # 顧客詳細で使うが小さい(合計0.5MB程度)ものと、日報/売掛集計で全件走査するものは
    # 起動時に持っておく(遅延化しても効果が薄く、集計側の作り直しが増えるため)
    families = group("""SELECT customer_id, name, relation, gender, birthday, linked_customer_id, id
                        FROM customer_families ORDER BY id""")
    urikake = group("""SELECT customer_id, id, product_name, bought_at, down_payment, balance, last_paid_at,
                              slip_id
                       FROM receivables ORDER BY bought_at DESC, id DESC""")
    # 売掛行の末尾に「同じ会計での支払内訳」を入れる(現金＋クレジット＋掛売の併用払いで、
    # 現金/クレジットをいくら受け取ったかを売掛明細から確認できるようにする)
    _pt = slip_pay_texts(con)
    for _rows in urikake.values():
        for _r in _rows:
            _r[6] = _pt.get(_r[6]) or None
    urikake_hist = group("""SELECT customer_id, entry_date, entry_type, product_name, amount, paid, method
                            FROM receivable_entries ORDER BY entry_date DESC""")
    points = {str(r["customer_id"]): r["balance"]
              for r in cur.execute("SELECT customer_id, balance FROM point_balances")}
    card_state = card_state_map(con)

    repairs = []
    for r in cur.execute("""SELECT id,repair_no,customer_id,item_name,issue,estimate,
                                   received_at,promised_at,status,completed_at,staff_name,note,photo_files
                            FROM repairs ORDER BY id DESC"""):
        repairs.append({
            "id": r["id"], "repair_no": r["repair_no"], "customer_id": r["customer_id"],
            "item_name": r["item_name"], "issue": r["issue"], "estimate": r["estimate"],
            "received_at": r["received_at"], "promised_at": r["promised_at"],
            "status": r["status"], "completed_at": r["completed_at"],
            "staff_name": r["staff_name"], "note": r["note"],
            "photos": [x for x in (r["photo_files"] or "").split(",") if x],
        })

    stock_summary = stock_stats(con)

    tenders = []
    for r in cur.execute("""SELECT s.sold_at, sp.method, sp.amount, s.customer_id
                            FROM sale_payments sp JOIN sales_slips s ON s.slip_id = sp.slip_id
                            WHERE (COALESCE(s.voided,0)=0
                                   OR substr(COALESCE(s.voided_at,''),1,10) <> s.sold_at)
                            ORDER BY s.sold_at DESC"""):
        tenders.append([r["sold_at"], r["method"], r["amount"], str(r["customer_id"])])

    # 担当者(有効なもの)。各画面の担当者プルダウンをマスタ連動にするため。
    # staffテーブルが空なら顧客の担当者名から拾ってフォールバック(サンプルDB等)
    staff = [r["name"] for r in cur.execute("SELECT name FROM staff WHERE active=1 ORDER BY name")]
    if not staff:
        staff = [r["staff_name"] for r in cur.execute(
            "SELECT DISTINCT staff_name FROM customers WHERE staff_name IS NOT NULL AND staff_name<>'' ORDER BY staff_name")]
    # レジ会計担当のワンタップバーに出す担当者(is_register=1 の有効な人だけ。デフォルトOFF)。
    # 並び順は担当者番号(staff_code)順。番号の無い人は末尾に名前順で。
    # 誰も設定していない(全部OFF)場合に限り staff 全体にフォールバック(会計不能を防ぐ安全策)。
    register_staff = [r["name"] for r in cur.execute(
        "SELECT name FROM staff WHERE active=1 AND COALESCE(is_register,0)=1 "
        "ORDER BY (staff_code IS NULL OR staff_code=''), CAST(staff_code AS INTEGER), name")]
    if not register_staff:
        register_staff = staff
    # 担当者の「番号」入力(コード検索)用。有効な担当者のcode/nameペア
    staff_codes = [[r["staff_code"], r["name"]] for r in cur.execute(
        "SELECT staff_code, name FROM staff WHERE active=1")]

    stores = [[r["store_code"], r["name"]] for r in cur.execute(
        "SELECT store_code, name FROM stores ORDER BY store_code")]

    return dict(customers=customers, families=families, points=points, stores=stores,
                cardState=card_state,
                urikake=urikake, urikakeHist=urikake_hist,
                repairs=repairs, tenders=tenders, stockStats=stock_summary, staff=staff,
                registerStaff=register_staff, staffCodes=staff_codes,
                cashMovements=list_cash_movements(con),
                pointSettings=point_settings(con),
                # 本番運用の開始日。処方箋の紐付け候補で「これより前を隠す」判定に使う
                opStart=OPERATION_START,
                tagSettings=tag_settings(con),
                warrantySettings=warranty_settings(con),
                lite=True)  # lite=True で「明細は遅延取得」とUIに知らせる


def _col(r, key, default=None):
    """sqlite3.Row から列を安全に取り出す(古いDBに新しい列が無い場合は default)。
    ensure_schema で列を足す前のDBや、SELECT に含めていない場合でも落ちないようにする。"""
    try:
        return r[key]
    except (IndexError, KeyError):
        return default


def _rx_row(r):
    """prescriptions の1行を画面用dictに変換(build_blob と customer_detail で共用)。"""
    return {
        "id": r["id"], "rx_no": r["rx_no"], "purpose": r["purpose"],
        "lens_name": r["lens_name"], "frame_name": r["frame_name"],
        "frame_type": _col(r, "frame_type"),  # セル/メタル/ツーポ/ナイロール
        "lens_color": _col(r, "lens_color"),  # レンズのカラー(商品のブランド欄由来)
        "lens_price": r["lens_price"], "frame_price": r["frame_price"], "total": r["total_sell"],
        "misassign": _rx_misassign(r["jewelry_misassign"], r["lens_name"], r["frame_name"]),
        "sale_line_id": r["sale_line_id"],
        "sph_r": r["sph_r"], "sph_l": r["sph_l"], "cyl_r": r["cyl_r"], "cyl_l": r["cyl_l"],
        "ax_r": r["ax_r"], "ax_l": r["ax_l"], "pri_r": r["pri_r"], "pri_l": r["pri_l"],
        "base_r": r["base_r"], "base_l": r["base_l"],
        "pri2_r": r["pri2_r"], "pri2_l": r["pri2_l"], "base2_r": r["base2_r"], "base2_l": r["base2_l"],
        "add_r": r["add_r"], "add_l": r["add_l"],
        "pd_far_both": r["pd_far_both"], "pd_far_r": r["pd_far_r"], "pd_far_l": r["pd_far_l"],
        "pd_near_both": r["pd_near_both"], "pd_near_r": r["pd_near_r"], "pd_near_l": r["pd_near_l"],
        "naked_both": r["naked_both"], "naked_r": r["naked_r"], "naked_l": r["naked_l"],
        "corrected_both": r["corrected_both"], "corrected_r": r["corrected_r"], "corrected_l": r["corrected_l"],
        "handler": r["handler"], "rx_date": r["rx_date"],
        "note": _col(r, "note"),              # 処方箋のメモ(自由入力)
    }


def pay_fallback(pay_method, credit_kind=None):
    """支払方法の表示文字列を作る。移行データは「掛売区分」が空のことが多く、そのまま出すと
    購入履歴の支払が「—」になってしまう。宝飾ナビの運用では
      掛売区分あり→その区分 / クレジット種別あり→クレジット / どちらも空→現金
    なので、この順で埋める(日報の `pay_method or "現金"` と表示を揃える)。"""
    pm = str(pay_method or "").strip()
    ck = str(credit_kind or "").strip()
    if pm and ck and ck not in pm:
        return f"{pm}({ck})"
    if pm:
        return pm
    if ck:
        return f"クレジット({ck})" if ck != "クレジット" else ck
    return "現金"


# ── 日報CSVの「支払方法ごとの列」(2026-09-03)────────────────────────
# Excelで方法ごとに縦に足せるように、金額を方法別の列に分ける。
# ★列と、支払方法→列 の対応は**ここが唯一の正**。画面は daily_sales の応答で
#   受け取って列を作るだけなので、方法が増えた時もここだけを直せばよい。
# ★カードとクレジットは同じ列にまとめる(店の指定 2026-09-03)。
#   売掛入金は「カード」、レジ売上は「クレジット」と呼び名が違うだけで同じ支払いのため。
PAY_COLUMNS = ["現金", "カード・クレジット", "PayPay", "振込", "商品券", "掛売", "分割", "その他"]
PAY_COLUMN_OF = {
    "現金": "現金",
    "クレジット": "カード・クレジット", "カード": "カード・クレジット",
    "PayPay": "PayPay", "ペイペイ": "PayPay",
    "銀行振込": "振込", "振込": "振込",
    # 商店街の商品券など、現物で預かる券(2026-10-08 店の指定)。
    # ★現金ではないので現金締めには入れない。CSVでは独立した列にして、
    #   「いくら券で受け取ったか」を月末に合わせられるようにする。
    "商品券": "商品券", "ギフト券": "商品券", "ギフトカード": "商品券",
    "掛売": "掛売", "分割": "分割",
}


def pay_column(method):
    """支払方法の名前を、日報CSVの列名に直す。知らない方法は「その他」へ。
    ★カード会社名などの括弧書きは落としてから照合する。表示用の文字列は
      「クレジット(VISA)」の形になることがあり、そのままだと**クレジットが
      「その他」に落ちる**(2026-09-03 の検算で実際に見つけた)。"""
    m = re.sub(r"[(（].*$", "", str(method or "")).strip()
    return PAY_COLUMN_OF.get(m, "その他")


def _allocate_pay(rows, parts, fallback):
    """1つの会計で受け取った金額を、その会計の明細に順に割り当てて rows[i]["pay_split"] に入れる。
    ★「按分」ではなく「順に埋める」方式にしている。按分だと端数の丸めで、
      列の合計(方法ごとの受取)か行の合計(明細の金額)のどちらかが必ず1円ずれるため。
      この方式なら**両方ぴったり合う**(整数のまま引き算するだけなので丸めが起きない)。
      どの明細にどの方法を当てるかは順番次第で、そこに意味は無い。合計だけが意味を持つ。
      ※明細が1本 or 支払方法が1つの会計(ほとんどがこれ)では、素直に全額が入る。"""
    if not parts:      # 支払の内訳が無い古いデータ。伝票の支払方法で全額を1つの列に
        parts = [(fallback, sum(r["amount"] for r in rows))]
    rest = [[pay_column(m), a] for m, a in parts]
    for r in rows:
        need, split = r["amount"], {}
        for p in rest:
            if need <= 0:
                break
            if p[1] <= 0:
                continue
            take = min(need, p[1])
            split[p[0]] = split.get(p[0], 0) + take
            p[1] -= take
            need -= take
        if need > 0:   # 受取の記録が売上に足りない(データの不整合)。落とさず「その他」に出す
            split["その他"] = split.get("その他", 0) + need
        r["pay_split"] = split


# ── ポイントカードの持ち有無(2026-09-04)────────────────────────────
# 同じお客様にカードを2枚渡してしまうのを防ぐための判定。3つの状態がある。
#   "T" … トキワでカードを書いた(customers.card_written_at)。★確実
#   "N" … 宝飾ナビ時代のカードを持っているはず。★ほぼ確実
#         判定: ポイント履歴に **ref_slip_id が空の行**がある。
#         取込(import_csv)は伝票と紐付けずに入れ、トキワの会計(checkout)は必ず
#         伝票IDを入れるので、空＝宝飾ナビ由来と言い切れる(日付に頼らない)。
#   (無し) … どちらも無い＝カードを持っていない見込み(新規)
CARD_STATE_TOKIWA = "T"
CARD_STATE_NAVI = "N"
CARD_STATE_DECLINED = "X"   # お客様が「要らない」とおっしゃった(次回から聞かない)


# ★トキワ自身が作るポイント履歴の区分(2026-11-29)。
#   「宝飾ナビ時代のカードをお持ちのはず(N)」の判定から外すために使う。下のコメント参照。
TOKIWA_POINT_TX = ("手動修正", "返品調整", "顧客変更", "伝票分割", "金額訂正",
                   "支払訂正", "ポイント移動")


def card_state_map(con):
    """{顧客ID: "T"/"N"/"X"} を返す。どれでもない人は入れない(通信量を抑えるため)。
    ★優先順は T > N > X。カードを持っているなら「不要」より「持っている」が大事で、
      書いた事実(T)は推測(N)より確か。

    ★「N(宝飾ナビ時代のカードをお持ちのはず)」の根拠は**取り込んだポイント履歴がある**こと。
      ところが判定が「伝票に紐づかない履歴があるか」だけだったため、
      **トキワで手動修正を1回しただけで N になっていた**(2026-11-29 に気づいて修正)。
      カードを作ったことのないお客様に「お持ちのはず、まず伺ってください」と出てしまい、
      「お作りしましょうか?」の案内も「不要」の記録も出なくなっていた。
      → トキワ自身が書いた区分(手動修正・ポイント移動など)は根拠から外す。
    """
    out = {}
    for r in con.execute(
            "SELECT DISTINCT customer_id FROM point_transactions "
            "WHERE ref_slip_id IS NULL AND COALESCE(tx_type,'') NOT IN (%s)"
            % ",".join("?" * len(TOKIWA_POINT_TX)), TOKIWA_POINT_TX):
        out[str(r[0])] = CARD_STATE_NAVI
    for r in con.execute("SELECT customer_id FROM customers "
                         "WHERE COALESCE(card_declined_at,'')<>''"):
        out.setdefault(str(r[0]), CARD_STATE_DECLINED)   # 持っていない人だけ「不要」
    for r in con.execute("SELECT customer_id FROM customers "
                         "WHERE COALESCE(card_written_at,'')<>''"):
        out[str(r[0])] = CARD_STATE_TOKIWA      # 書いた事実が最優先
    return out


def set_card_declined(con, customer_id, on=True, staff=""):
    """「ポイントカードは要らない」の記録を付ける/外す。
    ★外せるようにしておく(「やっぱり作る」は普通にあるため)。"""
    cid = str(customer_id or "").strip()
    if not cid:
        raise ValueError("顧客が指定されていません")
    if on:
        val = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if staff:
            val += " " + str(staff)
    else:
        val = None
    con.execute("UPDATE customers SET card_declined_at=? WHERE customer_id=?", (val, cid))
    con.commit()
    return {"customer_id": cid, "card_declined_at": val}


def mark_card_written(con, customer_id):
    """カードを書いたことを記録する(磁気を書けた時点で呼ぶ)。
    ★券面の印字に失敗しても磁気は書けているので「持っている」として扱う。"""
    cid = str(customer_id or "").strip()
    if not cid:
        return None
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con.execute("UPDATE customers SET card_written_at=? WHERE customer_id=?", (now, cid))
    con.commit()
    return now


def clear_card_written(con, customer_id):
    """「カードを書いた」記録を取り消す(2026-09-10 店の指摘で追加)。

    ★他のお客様のカードを入れて書いてしまった時のため。実際に、ご家族のカードを
      入れたまま別のお客様の画面で書き込んでしまい、**持っていない方に「カードあり」の
      印が残る**ことが起きた。取り消す手段が無いと、その方の画面には以後ずっと
      「ポイントカードあり」と出て、来店のたびに誤った前提で接客することになる。
    ★カードそのものには何もしない(磁気も券面も触らない)。トキワ側の記録を消すだけ。
    """
    cid = str(customer_id or "").strip()
    if not cid:
        raise ValueError("顧客が指定されていません")
    con.execute("UPDATE customers SET card_written_at=NULL WHERE customer_id=?", (cid,))
    con.commit()
    return {"customer_id": cid, "card_written_at": None}


def slip_pay_texts(con, where_sql="", args=()):
    """伝票ごとの支払表示 {slip_id: "現金 ¥50,000 / クレジット ¥50,000"} を返す。
    現金＋クレジットの併用払いは sale_payments に内訳が入っているので、
    2種類以上あるときだけ金額つきで並べる(1種類なら金額は伝票合計と同じなので方法だけ)。"""
    rows = con.execute(
        "SELECT sp.slip_id, sp.method, sp.amount FROM sale_payments sp "
        "JOIN sales_slips s ON s.slip_id = sp.slip_id " + where_sql +
        " ORDER BY sp.slip_id, sp.id", args).fetchall()
    by_slip = {}
    for r in rows:
        by_slip.setdefault(r["slip_id"], []).append((r["method"] or "現金", int(r["amount"] or 0)))
    out = {}
    for sid, parts in by_slip.items():
        parts = [(m, a) for m, a in parts if a]
        if len(parts) > 1:
            out[sid] = " / ".join(f"{m} ¥{a:,}" for m, a in parts)
        elif parts:
            out[sid] = parts[0][0]
    return out


def name_print_check(con, name):
    """お名前が機器(カード券面・レシート)でどう刷られるかを返す。
    ★レジ画面の赤い札・領収書の宛名欄・カードのダイアログが、どれも**同じ答え**を
      見るようにするための窓口。画面側に変換表を持たせると必ずズレる。"""
    return devices.name_print_info(name, point_settings(con)["device_kanji_mode"])


def customer_detail(con, cid):
    """1顧客ぶんの重い明細(売上/処方箋/処方箋候補/ポイント履歴/アプローチ)を返す。
    顧客詳細を開いた時にだけ呼ぶ(遅延取得)。UIの D.sales[id] 等と同じ形状。"""
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cid = str(cid)

    # 品名の差し替え表: 明細ID → 処方箋の正式名(レンズ名優先、無ければフレーム名)。
    # レジでは「メガネレンズ」等の仮名で会計し、後から処方箋で正式名を入れるため、
    # 購入一覧の品名は処方箋側を優先して表示する(v0.25.0からの仕様)。
    # ★明細1行ごとにサブクエリで処方箋を引く書き方はしない。顧客の処方箋を1回だけ
    #   取って辞書で突き合わせる(下の処方箋候補と同じパターン。意図が読める形を優先)。
    rx_names = {}
    for r in cur.execute("""SELECT sale_line_id, lens_name, frame_name FROM prescriptions
                            WHERE customer_id = ? AND sale_line_id IS NOT NULL
                            ORDER BY id""", (cid,)):
        nm = r["lens_name"] or r["frame_name"]
        if nm:
            rx_names.setdefault(r["sale_line_id"], nm)  # 同じ明細に複数あれば最初の1件

    sales = [list(r) for r in cur.execute("""
        SELECT s.sold_at, COALESCE(l.free_name, p.name) AS disp_name,
               l.info, l.amount, s.pay_method, s.staff_name, p.product_no, l.line_id, s.slip_id,
               s.credit_kind, p.image_file, l.product_key
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        WHERE s.customer_id = ?
              AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
        ORDER BY s.sold_at DESC""", (cid,))]

    # 支払表示を埋める(移行データの空欄対策＋現金/クレジット併用の内訳)。
    # 行の並びは [0]買上日 [1]品名 [2]商品情報 [3]金額 [4]支払 [5]担当 [6]商品番号
    #            [7]line_id [8]slip_id [9]credit_kind [10]画像 [11]商品キー → [4]を表示用に
    # 置き換え、[9]は画像ファイル名に詰め替えてUIへ渡す(popで[11]の商品キーは[10]へ繰り上がる)。
    # ★商品キー([10])は購入履歴→商品詳細のジャンプに使う。宝飾ナビは同じ商品番号を
    #   複数の商品に使い回すことがあり(実データ診断で17組確認)、番号では特定できない。
    pay_texts = slip_pay_texts(con, "WHERE s.customer_id = ?", (cid,))
    for row in sales:
        rx_nm = rx_names.get(row[7])             # [7]=line_id。処方箋の正式名を優先
        orig_name = row[1]                       # 置き換える前(=商品台帳)の名前
        row[1] = rx_nm or row[1]
        row[4] = pay_texts.get(row[8]) or pay_fallback(row[4], row[9])
        row[9] = row.pop(10)  # [9]=商品画像(サムネイル用)。元[11]の商品キーが[10]になる
        # ★[11]=商品台帳の名前(処方箋の名前で置き換えた時だけ入れる。2026-09-10)。
        #   置き換わったことが画面から分からず、店が**「レンズ」という商品を探してしまう**
        #   ことがあった(実際の商品は「遠近両用2NAI160-12-BLPレンズ」)。両方見えるようにする。
        row.append(orig_name if (rx_nm and orig_name and orig_name != rx_nm) else None)

    # 取消(返品)済みの明細。監査ログとして「取消済みも表示」トグルON時のみ画面に出す。
    # 形状は sales と同じ並び＋[9]取消日時・[10]取消した担当者・[11]取消理由・[12]ログインユーザー。
    # 「誰が・なぜ取り消したか」を残すのは電子帳簿保存法の訂正削除履歴への対応(2026-07-31)。
    sales_voided = [list(r) for r in cur.execute("""
        SELECT s.sold_at, COALESCE(l.free_name, p.name) AS disp_name,
               l.info, l.amount, s.pay_method, s.staff_name, p.product_no, l.line_id, s.slip_id,
               l.voided_at,
               COALESCE(l.voided_staff, s.voided_staff, ''),
               COALESCE(l.voided_reason, s.voided_reason, ''),
               COALESCE(l.voided_by, s.voided_by, ''),
               s.credit_kind
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        WHERE s.customer_id = ? AND (COALESCE(l.voided,0)=1 OR COALESCE(s.voided,0)=1)
        ORDER BY s.sold_at DESC""", (cid,))]
    for row in sales_voided:  # 取消済み一覧も支払の表示を揃える([9]〜[12]の取消情報は維持)
        row[4] = pay_texts.get(row[8]) or pay_fallback(row[4], row.pop())

    point_tx = [list(r) for r in cur.execute("""
        SELECT occurred_at, tx_type, add_points, use_points, balance, bought_at
        FROM point_transactions WHERE customer_id = ?
        ORDER BY occurred_at DESC, id DESC""", (cid,))]   # ★同日は id で決着(上の build_blob と同じ)

    approach = [list(r) for r in cur.execute("""
        SELECT approach_date, kind, title, staff_name
        FROM approach_history WHERE customer_id = ? ORDER BY approach_date DESC""", (cid,))]

    rx = [_rx_row(r) for r in cur.execute(
        "SELECT * FROM prescriptions WHERE customer_id = ? ORDER BY id DESC", (cid,))]

    linked = set(r[0] for r in cur.execute(
        "SELECT sale_line_id FROM prescriptions WHERE customer_id = ? AND sale_line_id IS NOT NULL", (cid,)))
    # 処方箋に紐付けられる購入明細の候補(2026-09-05 に3点直した)。
    #   1行 = [明細ID, 買上日, 品名, 金額, frame/lens, メガネと判定できたか(1/0)]
    # ★(1)マイナス金額は出さない。宝飾ナビの「赤黒」(訂正時に同額マイナスの伝票を立てて
    #      相殺する方式)がそのまま移行されており、打ち消し用の行が候補に混ざっていた。
    #      「-14,800円の購入」を処方箋に紐付ける意味は無い。
    #   ★(2)仕入先のジャンルでも判定する。品名が型番だけ(POLICE VPLP39J 等)だと文字では
    #      引けないが、メガネのメーカーから仕入れた品ならメガネと分かる。
    #   ★(3)判定から外れた購入も候補に出す(下のグループへ)。判定の精度をいくら上げても
    #      漏れは残るが、「出ない」と手の打ちようが無い。出過ぎるのは選べば済む。
    rx_candidates, rx_others = [], []
    for r in cur.execute("""
        SELECT l.line_id, s.sold_at, l.amount,
               COALESCE(l.free_name, p.name) nm, p.is_glasses g, p.category cat,
               p.brand brand,
               (SELECT 1 FROM supplier_master sm
                 WHERE sm.name = p.supplier AND sm.genre = ?) gsup
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        WHERE s.customer_id = ?
              AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
        ORDER BY s.sold_at DESC, l.line_id DESC""", (GLASSES_GENRE, cid)):
        if r["line_id"] in linked or (r["amount"] or 0) < 0:
            continue
        nm = r["nm"] or ""
        # ★番号なしの明細は品名の決め打ちでも見る(仕入先が無いのでこれしか手がかりが無い)
        is_glass = (r["g"] == 1 or r["gsup"] == 1 or bool(GLASS_PAT.search(nm))
                    or free_name_genre(nm) == "メガネ")
        # [7]=その商品のブランド欄。宝飾ナビはここにレンズのカラー(COPR50F 等)を
        #     入れているので、処方箋で選んだ時にカラー欄の初期値として使う(2026-09-10)
        row = [r["line_id"], r["sold_at"], nm, r["amount"], glass_kind(r["cat"], nm),
               1 if is_glass else 0, rx_bucket(is_glass, nm, r["cat"]), r["brand"]]
        (rx_candidates if is_glass else rx_others).append(row)
    # その他は新しい順に上限まで(何百件も並べると、肝心のメガネが探しにくくなるため)。
    # ★「メガネか分からないもの」を先に入れる。宝石・時計と分かったものに枠を食われると、
    #   本当に選びたい品(型番だけのレンズ等)が上限で切られてしまう
    rx_others.sort(key=lambda x: 0 if x[6] == RX_BUCKET_UNKNOWN else 1)
    rx_candidates += rx_others[:RX_OTHER_MAX]

    # 顧客メモ(宝飾ナビ d_user_memo の memo01〜10 を取り込んだもの)。
    # ★これまで取込済みなのに画面のどこにも出していなかった(2026-08-17に判明)。
    #   接客の申し送りが書かれている実務上大事な情報なので、基本情報に出す。
    #   宝飾ナビと同じく seq(memo01→10)の順に並べる。編集は8月末の完全移行までは付けない
    #   (再取込でメモを入れ直すため、トキワで書いた分が消えてしまう)。
    memos = [r["body"] for r in cur.execute(
        "SELECT body FROM customer_memos WHERE customer_id=? AND COALESCE(body,'')<>'' "
        "ORDER BY COALESCE(seq, 9999), id", (cid,))]

    # 基本情報に出す補足(顧客一覧の配列には持たせず、詳細を開いた時だけ取る)。
    # 2.5万件の一覧に列を足すとページの読み込みが重くなるため。
    row = cur.execute("SELECT registered_at, ring_size, pierce FROM customers WHERE customer_id=?",
                      (cid,)).fetchone()
    extra = {"registered_at": row["registered_at"], "ring_size": row["ring_size"],
             "pierce": row["pierce"]} if row else {}

    # ★ポイント残高もここで返す(2026-09-06)。画面が持っている残高は「会計」と
    #   「ポイント手動修正」でしか更新しておらず、**顧客変更(付替)・顧客統合のあと、
    #   および別の端末で会計したあとは古い残高が出たまま**になっていた
    #   (実際に、付替後に 15pt と出ていて実は 28pt だった)。
    #   お客様にお伝えする数字なので、詳細を開いたら必ず現在値に直す。
    bal_row = cur.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()

    # ★売掛もここで返す(2026-09-14)。これまで売掛は起動時のデータ(build_blob)だけに
    #   入っていたため、**売上を取り消して売掛が消えても画面に残ったまま**になっていた。
    #   形は起動時のデータと同じ(画面が同じ番号で読むため)。
    urikake = [list(r) for r in cur.execute(
        """SELECT id, product_name, bought_at, down_payment, balance, last_paid_at, slip_id
           FROM receivables WHERE customer_id = ? ORDER BY bought_at DESC, id DESC""", (cid,))]
    _pt = slip_pay_texts(con, "WHERE s.customer_id = ?", (cid,))
    for _r in urikake:
        _r[6] = _pt.get(_r[6]) or None      # [6]=同じ会計での支払内訳(併用払いの確認用)
    urikake_hist = [list(r) for r in cur.execute(
        """SELECT entry_date, entry_type, product_name, amount, paid, method
           FROM receivable_entries WHERE customer_id = ?
           ORDER BY entry_date DESC, id DESC""", (cid,))]

    # ★お名前が機器(カード券面・レシート)でどう刷られるかを返す(2026-12-16 店の指定)。
    #   「﨑山」が「?山」と刷られていた件。画面の印と、カード書き込み前の予告に使う。
    #   ★判定はサーバー側(CP932で表せるかを実際に試す)。画面に表を持たせると、
    #     機器に送る本物の変換とズレて「画面は大丈夫と言ったのに紙が違う」になるため。
    nm_row = cur.execute("SELECT name FROM customers WHERE customer_id=?", (cid,)).fetchone()
    card_name = devices.name_print_info(nm_row[0] if nm_row else "",
                                        point_settings(con)["device_kanji_mode"])
    return {"sales": sales, "salesVoided": sales_voided, "rx": rx, "rxCandidates": rx_candidates,
            "cardName": card_name,
            "pointTx": point_tx, "approach": approach, "memos": memos, "extra": extra,
            "points": int(bal_row[0] or 0) if bal_row else None,
            "urikake": urikake, "urikakeHist": urikake_hist}


# 在庫一覧の並び替えで指定できる列(キー→実カラム。ホワイトリストでSQLインジェクション防止)
PRODUCT_SORT_COLS = {"no": "product_no", "name": "name", "cat": "category",
                     "list": "list_price", "cost": "cost_price", "state": "state",
                     "loc": "location", "supplier": "supplier",
                     "slip": "purchase_slip_no"}


def _ean13_base(code):
    """スキャン値が EAN-13(13桁の数字・チェックデジット一致)なら、商品識別に使う
    先頭10桁を返す。宝飾ナビのタグは 管理番号の先頭4区画(XXXXX-Y-ZZ-WW=10桁)＋'00'＋
    チェックデジット の EAN-13。末尾区画(VVV)はバーコードに入らないため先頭10桁で照合する。
    手入力の商品番号(R-5000 / 17543-1-01-20-130 等)は EAN-13 でないので None を返す。
    スキャナが全角数字(２０５…)で入力しても照合できるよう先に幅を半角へ正規化する。"""
    s = norm_code(code)
    if len(s) != 13 or not s.isdigit():
        return None
    digs = [int(c) for c in s]
    chk = (10 - sum(d * (3 if i % 2 else 1) for i, d in enumerate(digs[:12])) % 10) % 10
    if chk != digs[12]:
        return None
    return s[:10]


def _resolve_code_conditions(code):
    """スキャン/入力値から products.product_no 照合用の (whereSQL, args) を返す。
    EAN-13 バーコードなら次の3通りに当てる(全角モードで入力されても半角化して照合)。
      ① 先頭5桁 = 品番。実データの商品番号は5桁の品番(例 20556)なので、これが本線。
      ② 先頭10桁で前方一致。商品番号にフル管理番号(20556-1-02-23-130)が入っている場合の保険。
      ③ 13桁そのまま。バーコードの数字を商品番号にしている場合の保険。
    ※バーコードには管理番号の末尾区画(VVV)が入らないため、同じ品番の在庫が複数あると
      バーコードだけでは個体を特定できない(呼び出し側で候補から選ぶ)。"""
    raw = norm_code(code)
    base = _ean13_base(raw)
    if base:
        return ("(product_no = ? OR product_no = ? OR REPLACE(product_no,'-','') LIKE ?)",
                [raw, base[:5], base + "%"])
    return ("product_no = ?", [raw])


def search_products(con, q="", cat="", state="", supplier="", genre="", sort="no", order="desc",
                    limit=50, offset=0, key=""):
    """商品検索(在庫一覧・レジの商品ピッカー用)。全商品(21万件)を送らずサーバーで絞り込む。
    戻り値 {rows:[...], total:N}。rows は
      [商品番号,品名,分類,上代,状態,置場,石,商品キー,画像,下代,仕入先,ブランド,地金,仕入伝票番号]。
    末尾寄りの商品キー(product_key)はレジで在庫引落・購入履歴の紐付けに使う内部キー。
    sort/order で並び替え(サーバー側。ページングと整合させるため)。"""
    con.row_factory = sqlite3.Row
    try:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        limit, offset = 50, 0
    where, args = [], []
    # ★商品キーが分かっている時は、それだけで引く(2026-09-10)。
    #   購入履歴→商品情報のジャンプが、これまで**商品番号で検索してから20件の中を
    #   キーで探す**作りだったため、同じ番号の商品が大量にある番号(実データの「*10」など)
    #   では本物が20件に入らず、**まったく別の商品が開いていた**(店から報告)。
    #   キーは商品を一意に決めるので、必ず1件になり取り違えようがない。
    if key:
        where.append("product_key = ?")
        args.append(str(key))
    elif q:
        # ★半角で入れても全角で入れても当たるようにする(2026-10-10 店の指定)。
        #   打った字・データの両方を normjp に通してから照合する。これで
        #     ・品名「ＰＯＬＩＣＥ」を半角「POLICE」で探しても出る(逆も)
        #     ・半角カナ「ﾈｯｸﾚｽ」と全角カナ「ネックレス」がどちらでも当たる
        #     ・商品番号・納品書Noの全角数字(１２３)と半角(123)も同じ扱いになる
        #     ・英字の大文字小文字も区別しない
        #   照合の決まりは normjp の1か所だけ(顧客検索・検索分析と同じ土台)。
        #   ※以前は打った字だけを半角化して**生のデータ**に当てていたため、
        #     データ側が全角で入っている品(宝飾ナビ由来に多い)は出なかった。
        like = "%" + normjp(q).replace("%", "").replace("_", "") + "%"
        base = _ean13_base(q)  # バーコード(EAN-13)なら品番(先頭5桁)と管理番号(先頭10桁)で照合
        if base:
            where.append("(normjp(product_no) LIKE ? OR normjp(name) LIKE ? OR product_no = ? "
                         "OR REPLACE(product_no,'-','') LIKE ?)")
            args += [like, like, base[:5], base + "%"]
        else:
            # ★仕入伝票番号も照合する(2026-09-05)。納品書の番号を入れると、その伝票で
            #   仕入れた商品がまとめて出る = 実務で商品を追う時の入口になるため。
            where.append("(normjp(product_no) LIKE ? OR normjp(name) LIKE ? "
                         "OR normjp(purchase_slip_no) LIKE ?)")
            args += [like, like, like]
    if cat:
        where.append("category = ?"); args.append(cat)
    if state:
        # ★カンマ区切りで複数の状態を渡せる(例 "在庫,受託")。2026-09-28 追加。
        #   店頭には宝飾ナビから引き継いだ**受託(メーカーの預かり品)が数百点**あり、
        #   レジで番号から呼べるようにするため。1つだけの時は今までと同じ動き。
        sts = [x.strip() for x in str(state).split(",") if x.strip()]
        if len(sts) == 1:
            where.append("state = ?"); args.append(sts[0])
        elif sts:
            where.append("state IN (%s)" % ",".join(["?"] * len(sts))); args += sts
    if supplier:
        where.append("supplier = ?"); args.append(supplier)
    if genre:
        # 仕入先ジャンルで絞り込み(仕入先マスタで該当ジャンルに設定された仕入先の商品のみ)
        where.append("supplier IN (SELECT name FROM supplier_master WHERE genre = ?)")
        args.append(genre)
    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    col = PRODUCT_SORT_COLS.get(sort, "product_no")
    direction = "DESC" if str(order).lower() == "desc" else "ASC"
    order_sql = f" ORDER BY {col} {direction}, product_no"  # col/directionは固定候補のみで安全
    total = con.execute("SELECT COUNT(*) FROM products" + wsql, args).fetchone()[0]
    rows = []
    for r in con.execute(
            "SELECT product_no,name,category,list_price,cost_price,state,location,"
            "center_stone,center_carat,supplier,product_key,image_file,brand,metal,purchase_slip_no "
            "FROM products" + wsql + order_sql + " LIMIT ? OFFSET ?", args + [limit, offset]):
        stone = r["center_stone"] or ""
        if stone and r["center_carat"]:
            stone += f' {r["center_carat"]}ct'
        rows.append([r["product_no"], r["name"], r["category"], r["list_price"],
                     r["state"], r["location"], stone or None, r["product_key"], r["image_file"],
                     r["cost_price"], r["supplier"], r["brand"], r["metal"],
                     r["purchase_slip_no"]])  # [11]=ブランド [12]=地金 [13]=仕入伝票番号
    return {"rows": rows, "total": total}


def product_categories(con):
    """商品分類の一覧(在庫一覧の絞り込みプルダウン用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT category FROM products WHERE category IS NOT NULL AND category<>'' ORDER BY category")]


def product_suppliers(con):
    """仕入先の一覧(在庫一覧・レジの商品ピッカーの絞り込みプルダウン用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT supplier FROM products WHERE supplier IS NOT NULL AND supplier<>'' ORDER BY supplier")]


SUPPLIER_GENRES = ("宝石", "メガネ", "時計", "その他")


def sync_supplier_master(con):
    """商品に登場する仕入先名を仕入先マスタに取り込む(未登録のみ・分類はNULL)。"""
    con.execute("""INSERT OR IGNORE INTO supplier_master(name, genre)
                   SELECT DISTINCT supplier, NULL FROM products
                   WHERE supplier IS NOT NULL AND supplier<>''""")
    con.commit()


def list_supplier_master(con):
    """仕入先マスタ一覧(分類割り当て画面用)。コード・名前・ジャンル・商品件数・在庫数を返す。
    在庫数は state='在庫' の商品のみを数える(現在店頭にある枠)。並び替えはUI側で行う。"""
    sync_supplier_master(con)
    con.row_factory = sqlite3.Row
    rows = []
    for r in con.execute("""SELECT m.name, m.code, m.genre, m.fucho_head,
                                   (SELECT COUNT(*) FROM products p WHERE p.supplier = m.name) cnt,
                                   (SELECT COUNT(*) FROM products p WHERE p.supplier = m.name AND p.state='在庫') stock
                            FROM supplier_master m ORDER BY m.name"""):
        rows.append({"name": r["name"], "code": r["code"], "genre": r["genre"],
                     "fucho_head": r["fucho_head"], "count": r["cnt"], "stock": r["stock"]})
    return rows


def set_supplier_code(con, name, code):
    """仕入先コードを設定/変更する。空で解除。
    ★同じコードを2つの仕入先に付けると、コード順に並べた時に見分けが付かなくなるので断る。"""
    name = str(name or "").strip()
    if not name:
        raise ValueError("仕入先が指定されていません")
    code = norm_code(code)[:20] or None
    if code:
        dup = con.execute("SELECT name FROM supplier_master WHERE code=? AND name<>?",
                          (code, name)).fetchone()
        if dup:
            raise ValueError(f"そのコードは「{dup[0]}」で既に使われています")
    con.execute("""INSERT INTO supplier_master(name, code) VALUES(?,?)
                   ON CONFLICT(name) DO UPDATE SET code=excluded.code""", (name, code))
    con.commit()
    return {"name": name, "code": code}


def save_supplier(con, p):
    """仕入先の 追加/改名/削除(2026-10-12 店の指定)。
    ★それまで仕入先を**足す入口がどこにも無かった**。一覧は products.supplier を
      拾って作るだけ(sync_supplier_master)なので、「その名前の商品が1件も無い
      新しいメーカー」は登録できず、仕入登録のプルダウンにも出せなかった。

    仕入先名は products.supplier に**文字列そのもの**で入っている(IDではない)ので、
    改名は**マスタと商品台帳を同時に**直す必要がある。片方だけ直すと、次に一覧を
    開いた時に sync_supplier_master が古い名前を拾い直して**2つに増える**。
    そのため改名・削除は1つのトランザクション(tx)で行う。

    断る場合:
      ・追加 … 同じ名前が既にある(気づかず二重に作ると、商品が2つに分かれる)
      ・改名 … 新しい名前が既にある。★黙って合流させると元に戻せないため
               (本当に統合したい時は別の機能として作る)
      ・削除 … その仕入先の商品が1件でもある。消しても sync が拾い直して復活する上、
               商品側の仕入先名が宙に浮く
    """
    action = str(p.get("action") or "").strip()
    name = str(p.get("name") or "").strip()
    if not name:
        raise ValueError("仕入先名を入力してください")
    if action == "add":
        if con.execute("SELECT 1 FROM supplier_master WHERE name=?", (name,)).fetchone():
            raise ValueError(f"「{name}」は既に登録されています")
        con.execute("""INSERT INTO supplier_master(name, code, genre, fucho_head)
                       VALUES(?,?,?,?)""",
                    (name, norm_code(p.get("code"))[:20] or None,
                     (str(p.get("genre") or "").strip() or None),
                     (str(p.get("fucho_head") or "").strip()[:2] or None)))
        con.commit()
        return {"ok": True, "action": "add", "name": name}
    if action == "rename":
        new = str(p.get("new_name") or "").strip()
        if not new:
            raise ValueError("新しい仕入先名を入力してください")
        if new == name:
            return {"ok": True, "action": "rename", "name": name, "moved": 0}
        if con.execute("SELECT 1 FROM supplier_master WHERE name=?", (new,)).fetchone():
            raise ValueError(f"「{new}」は既にあります。まとめたい場合は言ってください")
        if not con.execute("SELECT 1 FROM supplier_master WHERE name=?", (name,)).fetchone():
            raise ValueError("その仕入先が見つかりません")
        with write_lock(con):   # マスタと商品台帳を一緒に直す(片方だけ直ると2つに増える)
            con.execute("UPDATE supplier_master SET name=? WHERE name=?", (new, name))
            cur = con.execute("UPDATE products SET supplier=? WHERE supplier=?", (new, name))
            moved = cur.rowcount or 0
        return {"ok": True, "action": "rename", "name": new, "old_name": name, "moved": moved}
    if action == "delete":
        if not con.execute("SELECT 1 FROM supplier_master WHERE name=?", (name,)).fetchone():
            raise ValueError("その仕入先が見つかりません")
        cnt = con.execute("SELECT COUNT(*) FROM products WHERE supplier=?", (name,)).fetchone()[0]
        if cnt:
            raise ValueError(f"「{name}」の商品が {cnt:,} 件あるので削除できません"
                             "(先に商品の仕入先を変えてください)")
        con.execute("DELETE FROM supplier_master WHERE name=?", (name,))
        con.commit()
        return {"ok": True, "action": "delete", "name": name}
    raise ValueError("不明な操作です")


def product_brands(con):
    """商品に登場するブランド名の一覧(登録・修正フォームの入力候補用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT brand FROM products WHERE brand IS NOT NULL AND brand<>'' ORDER BY brand")]


def product_metals(con):
    """商品に登場する地金の一覧(重複除去。詳細検索の候補用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT metal FROM products WHERE metal IS NOT NULL AND metal<>'' ORDER BY metal")]


def product_stones(con):
    """商品に登場する中石(石種)の一覧(重複除去。詳細検索の候補用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT center_stone FROM products WHERE center_stone IS NOT NULL AND center_stone<>'' ORDER BY center_stone")]


def prescription_purposes(con):
    """処方箋に登場する用途の一覧(重複除去。詳細検索の候補用)。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT purpose FROM prescriptions WHERE purpose IS NOT NULL AND purpose<>'' ORDER BY purpose")]


def search_options(con):
    """詳細検索フォームのプルダウン候補をまとめて返す(重複除去済み)。"""
    return {"categories": product_categories(con), "brands": product_brands(con),
            "metals": product_metals(con), "stones": product_stones(con),
            "suppliers": product_suppliers(con), "purposes": prescription_purposes(con)}


def set_supplier_genre(con, name, genre):
    """仕入先のジャンルを設定/変更する。"""
    name = str(name or "").strip()
    if not name:
        raise ValueError("仕入先が指定されていません")
    genre = (genre or "").strip() or None
    if genre is not None and genre not in SUPPLIER_GENRES:
        raise ValueError("不正なジャンルです")
    con.execute("""INSERT INTO supplier_master(name, genre) VALUES(?,?)
                   ON CONFLICT(name) DO UPDATE SET genre=excluded.genre""", (name, genre))
    con.commit()
    return {"name": name, "genre": genre}


def supplier_fucho_head(con, name):
    """仕入先の符丁文字(メーカー頭カナ)を返す。未登録は ''。符丁の1文字目に使う。"""
    name = str(name or "").strip()
    if not name:
        return ""
    r = con.execute("SELECT fucho_head FROM supplier_master WHERE name=?", (name,)).fetchone()
    return (r[0] or "") if r else ""


def set_supplier_fucho(con, name, head):
    """仕入先の符丁文字(メーカー頭カナ)を設定/変更する。空で解除。
    濁点付きカナ(半角だと2文字)も許容するため2文字まで受ける。"""
    name = str(name or "").strip()
    if not name:
        raise ValueError("仕入先が指定されていません")
    head = str(head or "").strip()[:2] or None
    con.execute("""INSERT INTO supplier_master(name, fucho_head) VALUES(?,?)
                   ON CONFLICT(name) DO UPDATE SET fucho_head=excluded.fucho_head""", (name, head))
    con.commit()
    return {"name": name, "fucho_head": head}


def sale_kind4(is_glasses, category, place):
    """売上を4分類(催事/メガネ/時計/店頭)に振り分ける(B-9)。
    優先順: (1)催事=購入場所が店頭以外 → (2)メガネ=is_glasses → (3)時計=分類に「時計」
    → (4)店頭=残り。店の目視集計に合わせ、催事(店外イベント)を最優先で切り出す。
    ※分類ルールは実データの購入場所コードの実態を見て今後調整可。"""
    pl = str(place or "").strip()
    if pl and pl not in ("店頭", "本店", "01", "0", "店内"):
        return "催事"
    if is_glasses:
        return "メガネ"
    if "時計" in str(category or ""):
        return "時計"
    return "店頭"


# ── 日報・帳票の集計ルール(2026-08-06 顧問税理士の確認に基づき確定) ──────────
# 締めた日の日報は後から変えない。判断基準は「売った日と同じ日に取り消したか」。
#   ・当日中の取消(締め前) … 訂正扱い。売上にも返品にも出さない(5回打ち直したら最終だけ残る)
#   ・日をまたいだ取消     … 売った日の日報はそのまま。**取消した日**の日報にマイナスの
#     返品行を出す(元の売上日を注記)。現金締めには返金方法が現金の分だけ反映する。
# SQL片: 「この明細は売った日のうちに取り消された(=訂正)」
_SAME_DAY_VOID = "(COALESCE(l.voided,0)=1 AND substr(COALESCE(l.voided_at,''),1,10) = s.sold_at)"
# ★金額の訂正も取消と同じ決まりにする(2026-11-07)。
#   当日中の訂正 … 訂正後の金額をそのまま出す(打ち直したのと同じ)
#   日をまたいだ訂正 … **売った日は訂正前の金額のまま**。差額は**訂正した日**にマイナスで出す
#   SQL片: 「売った日の時点ではいくらだったか」= 後日訂正されていれば最初の訂正前の金額
_AMOUNT_ON_SALE_DAY = """COALESCE((SELECT c.old_amount FROM sale_line_corrections c
                                   WHERE c.line_id = l.line_id
                                     AND substr(c.corrected_at,1,10) > s.sold_at
                                   ORDER BY c.id LIMIT 1), l.amount)"""
# ★「組み替え」で外した明細だけは、取消とまったく別扱い(2026-11-18)。
#   組み替えは**合計が1円も変わらない**のが条件なので、金額は残った行がそのまま持っている。
#   そのため、ふつうの取消のように「売った日は残して取消日にマイナス」をすると**二重に減る**。
#   → 集計では**最初から無かったもの**として、売上にも返品にも一切出さない。
#   (日報の合計は組み替えの前後で必ず同じ。内訳の品名と金額の割り方だけが変わる)
_REGROUPED = "COALESCE(l.void_kind,'') = '組み替え'"


def daily_sales(con, date):
    """指定日のレジ売上明細(日報・ホームタイル用)。全売上をブラウザに持たずサーバーで集計。
    売上行は「売った日」基準(後日取消でも残す)。返品行は「取消した日」に ret=1 で出す。"""
    con.row_factory = sqlite3.Row
    out = []
    # 現金＋クレジット併用の内訳(sale_payments)を先に引いておき、支払欄に金額つきで出す
    pay_texts = slip_pay_texts(con, "WHERE s.sold_at = ?", (str(date),))
    # 支払方法ごとの列(CSV)に使う内訳。伝票単位で入っているので、あとで明細へ割り当てる
    pay_parts = {}
    for r in con.execute(
            "SELECT sp.slip_id, sp.method, sp.amount FROM sale_payments sp "
            "JOIN sales_slips s ON s.slip_id = sp.slip_id WHERE s.sold_at = ? "
            "ORDER BY sp.slip_id, sp.id", (str(date),)):
        if r["amount"]:
            pay_parts.setdefault(r["slip_id"], []).append((r["method"] or "現金", int(r["amount"])))
    by_slip = {}      # 割り当ては会計(伝票)ごとに行うので、いったん伝票でまとめる
    for r in con.execute(f"""
        SELECT s.slip_id, s.customer_id cid, c.name cname,
               COALESCE(l.free_name, p.name) item, l.info,
               {_AMOUNT_ON_SALE_DAY} amount, l.tax_rate, s.pay_method, s.credit_kind,
               s.staff_name, p.is_glasses ig, p.category cat, s.place place
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        LEFT JOIN customers c ON c.customer_id = s.customer_id
        WHERE s.sold_at = ? AND NOT {_SAME_DAY_VOID} AND NOT {_REGROUPED}""", (str(date),)):
        row = {"cid": r["cid"], "name": r["cname"] or r["cid"], "item": r["item"],
               "info": r["info"], "amount": r["amount"] or 0,
               # 税率(2026-09-02)。日報の消費税を税率ごとに出すため
               "tax_rate": taxes.normalize_rate(r["tax_rate"]),
               "pay": pay_texts.get(r["slip_id"]) or pay_fallback(r["pay_method"], r["credit_kind"]),
               "staff": r["staff_name"],
               "kind4": sale_kind4(r["ig"], r["cat"], r["place"])}
        # 列に振り分ける時は**素の支払方法**を使う(表示用の「クレジット(VISA)」ではなく)
        by_slip.setdefault(r["slip_id"], {"fallback": r["pay_method"],
                                          "rows": []})["rows"].append(row)
    for sid, g in by_slip.items():
        _allocate_pay(g["rows"], pay_parts.get(sid, []), g["fallback"])
        out.extend(g["rows"])
    # 返品行: この日に取り消された明細(当日訂正は除く)をマイナスで出す
    for r in con.execute(f"""
        SELECT s.customer_id cid, c.name cname,
               COALESCE(l.free_name, p.name) item, l.info, l.amount, l.tax_rate,
               l.refund_method rm, s.pay_method, s.credit_kind,
               s.sold_at orig, l.voided_staff vstaff,
               p.is_glasses ig, p.category cat, s.place place
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        LEFT JOIN customers c ON c.customer_id = s.customer_id
        WHERE COALESCE(l.voided,0)=1 AND substr(COALESCE(l.voided_at,''),1,10) = ?
              AND COALESCE(l.void_kind,'') <> '組み替え'
              AND NOT {_SAME_DAY_VOID}""", (str(date),)):
        method = r["rm"] or pay_fallback(r["pay_method"], r["credit_kind"])
        out.append({"cid": r["cid"], "name": r["cname"] or r["cid"], "item": r["item"],
                    "info": r["info"], "amount": -(r["amount"] or 0),
                    "tax_rate": taxes.normalize_rate(r["tax_rate"]),   # 返品も元の税率で戻す
                    "pay": f"返金({method})", "refund_method": method,
                    # 返品は1明細=1方法なので割り当ては不要。マイナスのまま同じ列へ
                    "pay_split": {pay_column(method): -(r["amount"] or 0)},
                    "staff": r["vstaff"], "ret": 1,
                    "note": f"{r['orig']}購入分の返品",
                    "kind4": sale_kind4(r["ig"], r["cat"], r["place"])})
    # ★金額を訂正した行(2026-11-07)。日をまたいだ訂正は、売った日の日報は変えず
    #   **訂正した日**に差額を出す(取消と同じ決まり)。当日中の訂正は上の売上行に
    #   訂正後の金額が入っているので、ここには出さない(二重計上を防ぐ)。
    for r in con.execute("""
        SELECT s.customer_id cid, c.name cname,
               COALESCE(l.free_name, p.name) item, l.info, l.tax_rate,
               s.pay_method, s.credit_kind, s.sold_at orig,
               cr.old_amount, cr.new_amount, cr.corrected_staff cstaff, cr.reason,
               p.is_glasses ig, p.category cat, s.place place
        FROM sale_line_corrections cr
        JOIN sale_lines l ON l.line_id = cr.line_id
        JOIN sales_slips s ON s.slip_id = l.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        LEFT JOIN customers c ON c.customer_id = s.customer_id
        WHERE substr(cr.corrected_at,1,10) = ? AND substr(cr.corrected_at,1,10) <> s.sold_at
              AND COALESCE(l.voided,0)=0""", (str(date),)):
        diff = int(r["new_amount"] or 0) - int(r["old_amount"] or 0)   # 減額ならマイナス
        if not diff:
            continue
        method = pay_fallback(r["pay_method"], r["credit_kind"])
        out.append({"cid": r["cid"], "name": r["cname"] or r["cid"], "item": r["item"],
                    "info": r["info"], "amount": diff,
                    "tax_rate": taxes.normalize_rate(r["tax_rate"]),
                    "pay": f"金額訂正({method})", "refund_method": method,
                    "pay_split": {pay_column(method): diff},
                    "staff": r["cstaff"], "ret": 1 if diff < 0 else 0,
                    "note": f"{r['orig']}購入分の金額訂正"
                            f"（¥{int(r['old_amount'] or 0):,}→¥{int(r['new_amount'] or 0):,}）",
                    "kind4": sale_kind4(r["ig"], r["cat"], r["place"])})
    return out


def payment_totals(con, frm, to=None):
    """期間の支払方法別の合計(日報の「内訳」用)。現金＋クレジット併用でも、
    sale_payments の内訳ごとに集計するので「現金がいくら/クレジットがいくら」が分かる。
    sale_payments に内訳が無い伝票(移行データ)は、伝票の支払方法で明細金額を寄せる。

    集計ルール(_SAME_DAY_VOID のコメント参照):
      受け取ったお金は「売った日」に計上(後日取消でも売った日の締めは変えない)。
      返金は「取消した日」に返金方法でマイナス計上。
      伝票まるごと当日中の取消だけは訂正扱いで最初から無かったことにする。"""
    con.row_factory = sqlite3.Row
    to = to or frm
    # 「伝票まるごと売った日のうちに取消」(訂正)。お金は動かなかった扱いにする
    same_day_slip = ("(COALESCE(s.voided,0)=1 AND "
                     "substr(COALESCE(s.voided_at,''),1,10) = s.sold_at)")
    totals, seen = {}, set()
    for r in con.execute(f"""
        SELECT sp.method m, COALESCE(SUM(sp.amount),0) t, GROUP_CONCAT(DISTINCT s.slip_id) ids
        FROM sale_payments sp JOIN sales_slips s ON s.slip_id = sp.slip_id
        WHERE s.sold_at >= ? AND s.sold_at <= ? AND NOT {same_day_slip}
        GROUP BY sp.method""", (str(frm), str(to))):
        totals[r["m"] or "現金"] = totals.get(r["m"] or "現金", 0) + int(r["t"] or 0)
        for i in str(r["ids"] or "").split(","):
            if i:
                seen.add(int(i))
    for r in con.execute(f"""
        SELECT s.slip_id, s.pay_method pm, s.credit_kind ck, COALESCE(SUM(l.amount),0) t
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        WHERE s.sold_at >= ? AND s.sold_at <= ? AND NOT {same_day_slip} AND NOT {_REGROUPED}
        GROUP BY s.slip_id""", (str(frm), str(to))):
        if r["slip_id"] in seen:
            continue  # 内訳がある伝票は二重計上しない
        k = pay_fallback(r["pm"], r["ck"])
        totals[k] = totals.get(k, 0) + int(r["t"] or 0)
    # ★金額の訂正(2026-11-29 動作確認で見つけた不具合の修正)。
    #   支払内訳は sale_payments をそのまま足しているので、金額を訂正すると
    #   **売った日の内訳が訂正後の金額になってしまう**(日をまたいだ訂正でも)。
    #   日報の決まりは「売った日は変えず、訂正した日に差額を出す」なので、
    #   daily_sales と同じように売った日へ差額を**戻し**、訂正した日へ**出す**。
    for r in con.execute(f"""
        SELECT s.pay_method pm, s.credit_kind ck, s.sold_at,
               substr(cr.corrected_at,1,10) cdate,
               COALESCE(cr.old_amount,0) oldv, COALESCE(cr.new_amount,0) newv
        FROM sale_line_corrections cr
        JOIN sale_lines l ON l.line_id = cr.line_id
        JOIN sales_slips s ON s.slip_id = l.slip_id
        WHERE substr(cr.corrected_at,1,10) <> s.sold_at AND NOT {same_day_slip}
              AND (s.sold_at >= ? AND s.sold_at <= ?
                   OR substr(cr.corrected_at,1,10) >= ? AND substr(cr.corrected_at,1,10) <= ?)
        """, (str(frm), str(to), str(frm), str(to))):
        d = int(r["newv"]) - int(r["oldv"])      # 減額ならマイナス
        if not d:
            continue
        k = pay_fallback(r["pm"], r["ck"])
        if str(frm) <= str(r["sold_at"]) <= str(to):
            totals[k] = totals.get(k, 0) - d     # 売った日は訂正前の金額に戻す
        if str(frm) <= str(r["cdate"]) <= str(to):
            totals[k] = totals.get(k, 0) + d     # 訂正した日に差額を出す
    # 返金: 取消した日が期間内の明細をマイナス計上(当日訂正の伝票は上で除外済みなので触らない)
    for r in con.execute(f"""
        SELECT l.refund_method rm, s.pay_method pm, s.credit_kind ck, COALESCE(SUM(l.amount),0) t
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        WHERE COALESCE(l.voided,0)=1
              AND COALESCE(l.void_kind,'') <> '組み替え'
              AND substr(COALESCE(l.voided_at,''),1,10) >= ? AND substr(COALESCE(l.voided_at,''),1,10) <= ?
              AND NOT {same_day_slip} AND NOT {_SAME_DAY_VOID}
        GROUP BY rm, pm, ck""", (str(frm), str(to))):
        k = r["rm"] or pay_fallback(r["pm"], r["ck"])
        totals[k] = totals.get(k, 0) - int(r["t"] or 0)
    return [{"method": k, "amount": v} for k, v in
            sorted(totals.items(), key=lambda kv: -kv[1]) if v]


def slip_lines(con, frm, to, staff="", supplier="", store=""):
    """期間の売上伝票明細(売上集計・CSV用)。期間・担当者・仕入先・店舗で絞り込む。

    ★仕入先(2026-10-05 店の指定)は**商品台帳の仕入先**で絞る。したがって
      **番号なしの明細(電池交換・修理など台帳に無いもの)は、仕入先を指定すると出ない**。
      商品に紐づいていない売上に「仕入先」は存在しないため(黙って混ぜない)。
    ★店舗(2026-10-05)は伝票の店舗コードで絞る。並べ替え用に伝票番号も返す。
    ★仕入先は**列としても返す**(2026-11-29 店の指定)。絞り込みには前から使っていたのに
      結果に出ていなかった(絞れるのに見えない状態だった)。
    """
    con.row_factory = sqlite3.Row
    args = [str(frm), str(to)]
    staffsql = ""
    if staff:
        staffsql = " AND s.staff_name = ?"
        args.append(staff)
    if supplier:
        staffsql += " AND p.supplier = ?"
        args.append(supplier)
    if store:
        staffsql += " AND COALESCE(s.store_code,'') = ?"
        args.append(store)
    out = []
    pay_texts = slip_pay_texts(con, "WHERE s.sold_at >= ? AND s.sold_at <= ?", (str(frm), str(to)))
    for r in con.execute(f"""
        SELECT s.slip_id, s.slip_no, s.sold_at, s.customer_id cid, c.name cname,
               COALESCE(l.free_name, p.name) item, l.amount, s.pay_method, s.credit_kind, s.staff_name,
               p.is_glasses ig, p.category cat, s.place place, p.cost_price cost,
               p.supplier supplier
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        LEFT JOIN customers c ON c.customer_id = s.customer_id
        WHERE s.sold_at >= ? AND s.sold_at <= ? AND NOT {_SAME_DAY_VOID}
              AND NOT {_REGROUPED}""" + staffsql + """
        ORDER BY s.sold_at""", args):
        out.append({"date": r["sold_at"], "name": r["cname"] or r["cid"], "item": r["item"],
                    "amount": r["amount"] or 0,
                    "pay": pay_texts.get(r["slip_id"]) or pay_fallback(r["pay_method"], r["credit_kind"]),
                    "staff": r["staff_name"],
                    # 伝票番号(2026-10-05)。画面の「印刷順序」で伝票順に並べるために返す
                    "slip": r["slip_no"] or r["slip_id"], "slip_id": r["slip_id"],
                    # 下代(原価)。CSVに出す(2026-09-28 店の指定)。★商品台帳に無い明細
                    # (番号なしの売上)と、原価が未入力の受託品は空になる。
                    # ★パート権限には app.py がこの値を落とす(サーバー側で強制)
                    "cost": r["cost"],
                    # ★仕入先(2026-11-29 店の指定)。絞り込みには前から使っていたが、
                    #   列として出していなかった。番号なしの明細(修理・電池交換など
                    #   台帳に無いもの)は商品が無いので空になる。受託品はメーカー名が入る
                    "supplier": r["supplier"],
                    "kind4": sale_kind4(r["ig"], r["cat"], r["place"])})
    # 返品行: 取消した日が期間内の明細をマイナスで出す(当日訂正は出さない)。
    # 売上行と同じ形＋ret/noteを持ち、日付順に混ぜて返す
    for r in con.execute(f"""
        SELECT substr(l.voided_at,1,10) vdate, s.slip_id, s.slip_no, s.customer_id cid, c.name cname,
               COALESCE(l.free_name, p.name) item, l.amount,
               l.refund_method rm, s.pay_method, s.credit_kind, s.sold_at orig,
               l.voided_staff vstaff, p.is_glasses ig, p.category cat, s.place place, p.cost_price cost,
               p.supplier supplier
        FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
        LEFT JOIN products p ON l.product_key = p.product_key
        LEFT JOIN customers c ON c.customer_id = s.customer_id
        WHERE COALESCE(l.voided,0)=1
              AND substr(COALESCE(l.voided_at,''),1,10) >= ? AND substr(COALESCE(l.voided_at,''),1,10) <= ?
              AND NOT {_SAME_DAY_VOID}
              AND NOT {_REGROUPED}""" + staffsql.replace("s.staff_name", "l.voided_staff") + """
        ORDER BY vdate""", args):
        method = r["rm"] or pay_fallback(r["pay_method"], r["credit_kind"])
        out.append({"date": r["vdate"], "name": r["cname"] or r["cid"], "item": r["item"],
                    "amount": -(r["amount"] or 0),
                    "pay": f"返金({method})", "staff": r["vstaff"], "ret": 1,
                    "slip": r["slip_no"] or r["slip_id"], "slip_id": r["slip_id"],
                    # 返品行は金額がマイナスなので、下代もマイナスでそろえる
                    # (Excelで縦に足した時に、売上と返品が正しく相殺されるように)
                    "cost": (-int(r["cost"]) if r["cost"] not in (None, "") else None),
                    "supplier": r["supplier"],
                    "note": f"{r['orig']}購入分の返品",
                    "kind4": sale_kind4(r["ig"], r["cat"], r["place"])})
    out.sort(key=lambda x: x["date"])
    return out


def customer_ranking(con, frm="", to="", kind="", limit=100, exclude=True):
    """購入額の顧客ランキング(B-4)。期間・対象カテゴリで絞り込み、合計購入額の多い順に返す。
      frm/to  … 販売日の期間(空なら全期間=累計)
      kind    … "" 全て / "メガネ"=メガネ商品のみ / "宝飾"=メガネ以外
      exclude … True で「集計対象外(ななし等)」と検証ペルソナを除外(既定)
    戻り値: [{customer_id,name,rank,total,count}] を total 降順で。"""
    con.row_factory = sqlite3.Row
    try:
        limit = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        limit = 100
    where = ["s.customer_id IS NOT NULL", "l.amount IS NOT NULL",
             "COALESCE(l.voided,0)=0", "COALESCE(s.voided,0)=0"]
    args = []
    if frm:
        where.append("s.sold_at >= ?"); args.append(str(frm))
    if to:
        where.append("s.sold_at <= ?"); args.append(str(to))
    if kind == "メガネ":
        where.append("p.is_glasses = 1")
    elif kind == "宝飾":
        where.append("COALESCE(p.is_glasses,0) = 0")
    if exclude:
        where.append("COALESCE(c.exclude_stats,0) = 0 AND COALESCE(c.is_test,0) = 0")
    sql = ("""SELECT s.customer_id cid, c.name cname, c.rank rank,
                     SUM(l.amount) total, COUNT(*) cnt
              FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
              LEFT JOIN products p ON l.product_key = p.product_key
              LEFT JOIN customers c ON c.customer_id = s.customer_id
              WHERE """ + " AND ".join(where) +
           " GROUP BY s.customer_id ORDER BY total DESC LIMIT ?")
    out = []
    for r in con.execute(sql, args + [limit]):
        out.append({"customer_id": r["cid"], "name": r["cname"] or r["cid"],
                    "rank": r["rank"], "total": r["total"] or 0, "count": r["cnt"]})
    return out


def prescription_search(con, frm="", to="", purpose="", misassign_only=False):
    """メガネ処方箋の横断検索(B-4)。顧客をまたいで処方箋を期間・用途で絞り込む。
    行から元の顧客詳細へ遷移できるよう customer_id と顧客名も返す。"""
    con.row_factory = sqlite3.Row
    where, args = ["1=1"], []
    if frm:
        where.append("rx.rx_date >= ?"); args.append(str(frm))
    if to:
        where.append("rx.rx_date <= ?"); args.append(str(to))
    if purpose:
        where.append("rx.purpose = ?"); args.append(purpose)
    if misassign_only:
        where.append("rx.jewelry_misassign = 1")
    out = []
    for r in con.execute("""
        SELECT rx.id, rx.customer_id cid, c.name cname, rx.rx_no, rx.rx_date, rx.purpose,
               rx.lens_name, rx.frame_name, rx.total_sell, rx.handler, rx.jewelry_misassign mis
        FROM prescriptions rx LEFT JOIN customers c ON c.customer_id = rx.customer_id
        WHERE """ + " AND ".join(where) + " ORDER BY rx.rx_date DESC, rx.id DESC LIMIT 500", args):
        mis = _rx_misassign(r["mis"], r["lens_name"], r["frame_name"])
        if misassign_only and not mis:
            continue  # 名称がメガネ品(誤検知)の行は「誤登録のみ」から除外
        out.append({"id": r["id"], "customer_id": r["cid"], "customer": r["cname"] or r["cid"],
                    "rx_no": r["rx_no"], "rx_date": r["rx_date"], "purpose": r["purpose"],
                    "lens_name": r["lens_name"], "frame_name": r["frame_name"],
                    "total": r["total_sell"], "handler": r["handler"], "misassign": mis})
    return out


def _dm_ok_conds():
    """「DM可のみ」の絞り込み条件を (SQL群, 引数) で返す。
    DM可 = DM区分が「送らない」系でなく、住所の先頭にDM不可の印(ＴＴＴ等)も無い顧客。
    空欄は「可」として残す(店の運用で、出したくない時だけ値を入れているため)。
    ★詳細検索と複合検索の両方が呼ぶ。判定を変えるならここだけを直せば両方に効く
      (以前は詳細検索にしか無く、片方だけ直す危険があった。2026-09-02 集約)。"""
    conds = ["normjp(COALESCE(c.dm_ok,'')) NOT IN (%s)" % ",".join("?" for _ in _DM_NO_NORM)]
    args = list(_DM_NO_NORM)
    conds.append("(%s)" % " AND ".join(
        "normjp(COALESCE(c.address,'')) NOT LIKE ?" for _ in DM_BLOCK_REASONS))
    args.extend(normjp(k * 3) + "%" for k in DM_BLOCK_REASONS)
    return conds, args


def detailed_customer_search(con, p):
    """顧客の横断詳細検索(B-4拡張)。顧客属性＋購入商品属性＋処方箋属性をANDで絞り込み、
    条件に合う顧客の一覧を返す(DM・お声がけ抽出用)。
      p(すべて任意):
        顧客属性: name(氏名/カナ/ID部分一致), staff(担当名), rank, birth_month(1-12),
                  district(部分一致), gender('男'/'女'), dm_ok('1'=DM可のみ),
                  last_buy('none'|'1'|'3'|'5'), exclude('1'=集計対象外/検証を除外・既定)
        購入商品: p_category, p_brand, p_metal, p_stone(部分一致), p_supplier, p_name(品名部分一致),
                  buy_from, buy_to(買上日の期間), prod_match('same'=同一商品で全条件 / 'any'=別々の購入でも可)
        処方箋:   rx_purpose, rx_lens(レンズ名/フレーム名の部分一致), rx_from, rx_to(処方日の期間)
    戻り値: {rows:[[id,name,kana,tel,rank,district,total,staff]], count, truncated}"""
    con.row_factory = sqlite3.Row
    g = lambda k: str((p or {}).get(k) or "").strip()
    where, args = ["COALESCE(c.is_test,0)=0"], []

    # ── 顧客属性 ──
    if g("exclude") != "0":  # 既定で集計対象外(ななし等)を除外
        where.append("COALESCE(c.exclude_stats,0)=0")
    if g("name"):
        nn = "%" + normjp(g("name")) + "%"
        where.append("(normjp(c.name) LIKE ? OR normjp(c.kana) LIKE ? OR c.customer_id = ?)")
        args += [nn, nn, g("name")]
    if g("staff"):
        where.append("c.staff_name = ?"); args.append(g("staff"))
    if g("rank"):
        where.append("c.rank = ?"); args.append(g("rank"))
    if g("birth_month"):
        try:
            where.append("substr(c.birthday,6,2) = ?"); args.append("%02d" % int(g("birth_month")))
        except ValueError:
            pass
    if g("district"):
        where.append("normjp(c.district) LIKE ?"); args.append("%" + normjp(g("district")) + "%")
    if g("gender"):
        where.append("c.gender = ?"); args.append(g("gender"))
    if g("dm_ok") == "1":
        # 判定は _dm_ok_conds() に集約(複合検索と共通)。
        # 従来は `COALESCE(c.dm_ok,0)=1` と数値の1を比べていたが、実際に入っている値は
        # 「送る/送らない」「可/不可」等の文字列で、一件も一致せず絞れていなかった。
        dmc, dma = _dm_ok_conds()
        where.extend(dmc); args.extend(dma)

    # 最終購入(購入の最新日)。none=購入履歴なし / N=N年以上購入なし(購入はあるが古い)
    lb = g("last_buy")
    live_sales = ("SELECT 1 FROM sale_lines sl JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                  "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0")
    if lb == "none":
        where.append("NOT EXISTS(" + live_sales + ")")
    elif lb in ("1", "3", "5"):
        import datetime as _dt
        cutoff = (_dt.date.today() - _dt.timedelta(days=365 * int(lb))).isoformat()
        where.append("(SELECT MAX(ss.sold_at) FROM sale_lines sl JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                     "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0) < ?")
        args.append(cutoff)

    # ── 購入商品属性(EXISTS) ──
    def prod_conds():
        conds, a = [], []
        if g("p_category"):
            conds.append("pr.category = ?"); a.append(g("p_category"))
        if g("p_brand"):
            conds.append("pr.brand = ?"); a.append(g("p_brand"))
        if g("p_metal"):
            conds.append("pr.metal = ?"); a.append(g("p_metal"))
        if g("p_stone"):
            conds.append("normjp(pr.center_stone) LIKE ?"); a.append("%" + normjp(g("p_stone")) + "%")
        if g("p_supplier"):
            conds.append("pr.supplier = ?"); a.append(g("p_supplier"))
        if g("p_name"):
            conds.append("normjp(COALESCE(sl.free_name, pr.name)) LIKE ?"); a.append("%" + normjp(g("p_name")) + "%")
        return conds, a

    def exists_sale(extra_conds, extra_args):
        base = ("EXISTS(SELECT 1 FROM sale_lines sl JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                "LEFT JOIN products pr ON sl.product_key=pr.product_key "
                "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0")
        a = []
        for cnd in extra_conds:
            base += " AND " + cnd
        a += extra_args
        if g("buy_from"):
            base += " AND ss.sold_at >= ?"; a.append(g("buy_from"))
        if g("buy_to"):
            base += " AND ss.sold_at <= ?"; a.append(g("buy_to"))
        return base + ")", a

    pconds, pargs = prod_conds()
    has_period = bool(g("buy_from") or g("buy_to"))
    if pconds or has_period:
        if g("prod_match") == "any" and pconds:
            # 別々の購入でもよい: 各条件を個別のEXISTSにする(期間は各EXISTSに適用)
            for cnd, av in zip(pconds, pargs):
                sql, a = exists_sale([cnd], [av])
                where.append(sql); args += a
            if not pconds and has_period:
                sql, a = exists_sale([], [])
                where.append(sql); args += a
        else:
            # 既定(same): 同一商品(=同じ売上明細)が全条件を満たす
            sql, a = exists_sale(pconds, pargs)
            where.append(sql); args += a

    # ── 処方箋属性(EXISTS) ──
    rxc, rxa = [], []
    if g("rx_purpose"):
        rxc.append("rx.purpose = ?"); rxa.append(g("rx_purpose"))
    if g("rx_lens"):
        rl = "%" + normjp(g("rx_lens")) + "%"
        rxc.append("(normjp(rx.lens_name) LIKE ? OR normjp(rx.frame_name) LIKE ?)")
        rxa += [rl, rl]
    if g("rx_from"):
        rxc.append("rx.rx_date >= ?"); rxa.append(g("rx_from"))
    if g("rx_to"):
        rxc.append("rx.rx_date <= ?"); rxa.append(g("rx_to"))
    if rxc:
        where.append("EXISTS(SELECT 1 FROM prescriptions rx WHERE rx.customer_id=c.customer_id AND "
                     + " AND ".join(rxc) + ")")
        args += rxa

    total_sub = ("(SELECT COALESCE(SUM(sl.amount),0) FROM sale_lines sl JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                 "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0)")
    LIMIT = 2000
    sql = ("SELECT c.customer_id id, c.name, c.kana, c.tel, c.rank, c.district, c.staff_name staff, "
           + total_sub + " total FROM customers c WHERE " + " AND ".join(where)
           + " ORDER BY total DESC LIMIT ?")
    rows = []
    for r in con.execute(sql, args + [LIMIT + 1]):
        rows.append([r["id"], r["name"], r["kana"], r["tel"], r["rank"], r["district"],
                     r["total"] or 0, r["staff"]])
    truncated = len(rows) > LIMIT
    if truncated:
        rows = rows[:LIMIT]
    return {"rows": rows, "count": len(rows), "truncated": truncated}


# ══ 複合検索(宝飾ナビの「多目的複合検索」に相当。2026-09-02 第1段)══════════════
# 条件を「行」で足していく検索。詳細検索と違い、同じ項目を何度でも足せる。
#   ・同じ項目を2回足す  → OR (担当者 1〜100 「または」 200〜250)
#   ・違う項目どうし     → AND(担当者の条件 「かつ」 ランクの条件)
# 店の使い方: 担当者コードを「からまで」で何区間も足してDMの宛先を作る。
#
# ★項目の定義(MULTI_FIELDS)は**ここが唯一の正**。画面は /api/multi_search_fields で
#   受け取って描くだけなので、項目を足す時はここだけを直せばよい(画面と対で持たない)。
#   第2段で購入まわり(買上日・回数・金額・地金・宝石名・製品・ジャンル)、
#   第3段で残り(転居・備考3・度数SPH)を足す予定。no は宝飾ナビの項目番号に合わせている。
#
# scope … "customer" = 顧客そのものの条件 / "product" = 買った品の条件。
#          product の行だけが「1つ上と同じ商品」でまとめられる(下の _multi_chunks)。
MULTI_FIELDS = [
    # ── 顧客の条件 ──
    {"no": 1, "key": "postal", "label": "郵便番号", "type": "range_text", "group": "顧客",
     "scope": "customer", "hint": "ハイフンは無視して数字だけで比べます"},
    # 地区区分はマスタの値なので一覧から「から〜まで」で選ぶ(2026-09-03。以前は部分一致)
    {"no": 2, "key": "district", "label": "地区区分", "type": "choice", "group": "顧客",
     "scope": "customer"},
    {"no": 3, "key": "staff_code", "label": "担当者", "type": "range_num", "group": "顧客",
     "scope": "customer",
     "hint": "担当者番号。欄をクリックすると「番号: 名前」の一覧から選べます。"
             "番号が数字でない担当者は範囲に入りません"},
    {"no": 4, "key": "rank", "label": "顧客ランク", "type": "choice", "group": "顧客",
     "scope": "customer"},
    {"no": 5, "key": "gender", "label": "性別", "type": "choice", "group": "顧客",
     "scope": "customer"},
    {"no": 6, "key": "age", "label": "年齢", "type": "range_num", "group": "顧客",
     "scope": "customer", "hint": "今日時点の満年齢。生年月日が空の人は該当しません"},
    {"no": 7, "key": "birth_month", "label": "誕生月", "type": "range_month", "group": "顧客",
     "scope": "customer"},
    {"no": 8, "key": "wedding_month", "label": "結婚記念月", "type": "range_month", "group": "顧客",
     "scope": "customer"},
    {"no": 9, "key": "pierce", "label": "ピアス穴", "type": "choice", "group": "顧客",
     "scope": "customer"},
    {"no": 13, "key": "registered_at", "label": "登録日", "type": "range_date", "group": "顧客",
     "scope": "customer"},
    # ── 買ったものの条件(第2段) ──
    {"no": 14, "key": "buy_date", "label": "買上日", "type": "range_date", "group": "購入",
     "scope": "product"},
    {"no": 15, "key": "buy_count", "label": "回数", "type": "range_num", "group": "購入",
     "scope": "customer", "hint": "買物の回数(伝票の数)。累計で数えます(買上日の指定とは連動しません)"},
    {"no": 16, "key": "buy_total", "label": "金額", "type": "range_num", "group": "購入",
     "scope": "customer", "hint": "累計の買上金額(円)。取消した売上は数えません"},
    {"no": 18, "key": "motive", "label": "用途(購入動機)", "type": "choice", "group": "購入",
     "scope": "product"},
    {"no": 19, "key": "metal", "label": "地金", "type": "choice", "group": "購入",
     "scope": "product"},
    {"no": 20, "key": "stone", "label": "宝石名", "type": "like", "group": "購入",
     "scope": "product", "hint": "中石・脇石のどちらかに含まれていれば該当します"},
    {"no": 22, "key": "category", "label": "製品(分類)", "type": "choice", "group": "購入",
     "scope": "product"},
    # ↓宝飾ナビには無いが、今の「詳細検索」にはある項目。これが無いと詳細検索を畳めない
    {"key": "brand", "label": "ブランド", "type": "choice", "group": "購入", "scope": "product"},
    {"key": "supplier", "label": "仕入先", "type": "choice", "group": "購入", "scope": "product"},
    {"key": "pname", "label": "品名", "type": "like", "group": "購入", "scope": "product",
     "hint": "番号なしの明細(修理・電池など)は、その品名で探します"},
    {"key": "genre", "label": "ジャンル", "type": "genre", "group": "購入", "scope": "customer",
     "hint": "「それだけしか買っていない」は、修理・電池など番号なしの明細を数えません"},
    {"key": "last_buy", "label": "最終購入日", "type": "range_date", "group": "購入",
     "scope": "customer",
     "hint": "一度も買っていない人は該当しません(その人を探す時は「回数」を 0 〜 0 に)"},
    # ── その他の顧客の条件(第3段) ──
    {"no": 10, "key": "dm_mark", "label": "転居・DM不可の印", "type": "choice", "group": "顧客",
     "scope": "customer", "hint": "住所の先頭に付けている記号(ＴＴＴ=転居 等)で判定します"},
    {"no": 12, "key": "memo3", "label": "備考3", "type": "like", "group": "顧客",
     "scope": "customer"},
    {"key": "memo_any", "label": "顧客メモ(どれでも)", "type": "like", "group": "顧客",
     "scope": "customer", "hint": "メモ01〜10のどれかに含まれていれば該当します"},
    {"key": "store", "label": "店舗", "type": "choice", "group": "顧客", "scope": "customer"},
    # 代表フラグ(2026-09-10 復活)。同じご家族に何通もDMを出さないための印
    {"key": "family_rep", "label": "代表フラグ", "type": "choice", "group": "顧客",
     "scope": "customer",
     "hint": "宝飾ナビの「代表」に相当します。家族5人でも代表(奥様など)だけに絞ってDMを出せます"},
    {"key": "points", "label": "現残ポイント", "type": "range_num", "group": "顧客",
     "scope": "customer", "hint": "ポイントの記録が無い人は 0 として扱います"},
    # ── メガネ処方箋の条件(第3段) ──
    {"no": 23, "key": "sph", "label": "度数(SPH)", "type": "range_dec", "group": "処方箋",
     "scope": "rx", "hint": "右目・左目のどちらかが範囲に入れば該当。小数・マイナスで入れます(例 -3.00 〜 -1.00)"},
    {"key": "rx_purpose", "label": "用途(レンズ種類)", "type": "choice", "group": "処方箋",
     "scope": "rx"},
    {"key": "rx_name", "label": "レンズ・フレーム名", "type": "like", "group": "処方箋",
     "scope": "rx"},
    {"key": "rx_date", "label": "処方日", "type": "range_date", "group": "処方箋", "scope": "rx"},
]
MULTI_BY_KEY = {f["key"]: f for f in MULTI_FIELDS}

# 年齢は「今日のYYYYMMDD − 誕生日のYYYYMMDD」を10000で割って出す。
# 365.25で割る書き方は誕生日の前後で1歳ずれるため使わない。
_AGE_EXPR = ("(CAST(strftime('%Y%m%d','now','localtime') AS INTEGER) "
             "- CAST(strftime('%Y%m%d', c.birthday) AS INTEGER)) / 10000")

# 生きている売上明細(取消したものは数えない)。回数・金額の集計に使う
_LIVE_LINES = ("FROM sale_lines sl JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
               "WHERE ss.customer_id=c.customer_id "
               "AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0")

# 比べる対象のSQL式(範囲条件で使う)
_MULTI_EXPR = {
    "postal": "replace(replace(COALESCE(c.postal,''),'-',''),'ー','')",
    "staff_code": "CAST(c.staff_code AS INTEGER)",
    "age": _AGE_EXPR,
    "birth_month": "CAST(substr(c.birthday,6,2) AS INTEGER)",
    "wedding_month": "CAST(substr(c.wedding_day,6,2) AS INTEGER)",
    "registered_at": "c.registered_at",
    # 回数=買物の回数(伝票の数)。同じ日に2点買っても1回と数える
    "buy_count": "(SELECT COUNT(DISTINCT ss.slip_id) " + _LIVE_LINES + ")",
    "buy_total": "(SELECT COALESCE(SUM(sl.amount),0) " + _LIVE_LINES + ")",
    "last_buy": "(SELECT MAX(ss.sold_at) " + _LIVE_LINES + ")",
    # ポイントの記録が無い人は 0(残高0と同じ扱い。記録の有無で漏れないように)
    "points": ("COALESCE((SELECT pb.balance FROM point_balances pb "
               "WHERE pb.customer_id=c.customer_id),0)"),
}
MULTI_NO_MARK = "印なし"   # 転居・DM不可の印が付いていない人
# ★空欄よけ。これが無いと「登録日 〜2020-01-01」で**登録日が空の人まで**該当してしまう
#   (空文字はどんな文字列より小さいため)。範囲条件は必ず値がある人だけを対象にする。
_MULTI_GUARD = {
    "postal": "COALESCE(c.postal,'')<>''",
    "staff_code": "c.staff_code GLOB '[0-9]*'",
    "age": "COALESCE(c.birthday,'')<>''",
    "birth_month": "COALESCE(c.birthday,'')<>''",
    "wedding_month": "COALESCE(c.wedding_day,'')<>''",
    "registered_at": "COALESCE(c.registered_at,'')<>''",
    # 一度も買っていない人を「最終購入日 〜◯年前」に混ぜない(MAXがNULLになるため)
    "last_buy": "EXISTS(SELECT 1 " + _LIVE_LINES + ")",
}


def _multi_num(f, v):
    """範囲欄の数字を読む。全角で打たれても拾う(NFKC)。
    ★先頭の数字だけを見る。担当者の欄は候補から選ぶと「001: 簗瀬 允則」のように
      名前ごと入るため(「30歳」「1000円」のような打ち方も通る)。"""
    m = re.match(r"[+-]?\d+", unicodedata.normalize("NFKC", str(v)).strip())
    if not m:
        raise ValueError("「%s」には数字を入れてください(入力: %s)" % (f["label"], v))
    return int(m.group(0))


def _multi_special(f, row):
    """列をそのまま比べられない顧客の条件(住所の印・顧客メモ・店舗)。
    扱わない項目なら (None, []) を返し、呼び出し側の通常処理に任せる。"""
    key = f["key"]
    if key not in ("dm_mark", "memo3", "memo_any", "store"):
        return None, []
    vals = _row_values(row)
    if not vals:
        return None, []
    if key == "dm_mark":
        # 店の運用: DMを出さない相手は住所の先頭に記号を3つ重ねて書いている(ＴＴＴ=転居 等)
        marks = [normjp(k * 3) + "%" for k in DM_BLOCK_REASONS]
        parts, args = [], []
        for v in vals:      # 「から〜まで」で複数選ばれたら、どれかに当たれば該当(OR)
            if v == MULTI_NO_MARK:
                parts.append("(" + " AND ".join("normjp(COALESCE(c.address,'')) NOT LIKE ?"
                                                for _ in marks) + ")")
                args += marks
                continue
            k = next((k for k, name in DM_BLOCK_REASONS.items() if name == v), None)
            if k:
                parts.append("normjp(COALESCE(c.address,'')) LIKE ?")
                args.append(normjp(k * 3) + "%")
        return ("(" + " OR ".join(parts) + ")", args) if parts else (None, [])
    if key == "store":
        return _in_sql("c.store_code", vals)
    if key == "family_rep":
        # 「代表」=1 / 「代表でない」=0または未設定。★未設定を「代表でない」に含めるのは、
        #   印を付けていない人が**どちらを選んでも出てこない**状態を作らないため。
        parts = []
        if "代表" in vals:
            parts.append("COALESCE(c.is_family_rep,0)=1")
        if "代表でない" in vals:
            parts.append("COALESCE(c.is_family_rep,0)=0")
        return ("(" + " OR ".join(parts) + ")", []) if parts else (None, [])
    inner = "normjp(COALESCE(m.body,'')) LIKE ?"
    if key == "memo3":
        inner += " AND m.seq=3"
    return ("(" + " OR ".join(
        "EXISTS(SELECT 1 FROM customer_memos m WHERE m.customer_id=c.customer_id AND " + inner + ")"
        for _ in vals) + ")", ["%" + normjp(v) + "%" for v in vals])


def _row_values(row):
    """選択式の項目が送ってくる値。画面で「から〜まで」を選ぶと、その間にある選択肢を
    画面側が並べて `values` で送ってくる(★一覧の**並び順**で切り出す。文字コード順で
    比べると、画面に見えている並びと結果がずれるため)。`value` は1つだけ選んだ時の形。"""
    vs = row.get("values")
    if isinstance(vs, list):
        vs = [str(x) for x in vs if str(x or "").strip() != ""]
        if vs:
            return vs
    v = str(row.get("value") or "").strip()
    return [v] if v else []


def _in_sql(expr, vals):
    """値が1つなら =、複数なら IN。"""
    if len(vals) == 1:
        return "(%s = ?)" % expr, list(vals)
    return "(%s IN (%s))" % (expr, ",".join("?" for _ in vals)), list(vals)


def _multi_dec(f, v):
    """小数の入る範囲欄(度数など)を読む。全角やプラス記号付きでも拾う。
    _multi_num と同じく、先頭の数字だけを見る(「-3.00D」のような打ち方も通す)。"""
    m = re.match(r"[+-]?\d+(\.\d+)?", unicodedata.normalize("NFKC", str(v)).strip())
    if not m:
        raise ValueError("「%s」には数字を入れてください(入力: %s)" % (f["label"], v))
    return float(m.group(0))


def _multi_condition(f, row):
    """条件1行を (SQL, 引数) にする。空欄の行は (None, []) を返して無視する。
    「から」だけ=以上 / 「まで」だけ=以下 / 両方=その範囲。逆に入れても入れ替えて通す。"""
    t, key = f["type"], f["key"]
    sp = _multi_special(f, row)
    if sp[0]:
        return sp
    if key in ("dm_mark", "memo3", "memo_any", "store"):
        return None, []      # 上で扱う項目。空欄だっただけなので無視する
    if t in ("like", "choice"):
        vals = _row_values(row)
        if not vals:
            return None, []
        # 選択肢が多すぎて一覧にできなかった項目は、文字の一部で探す(row の like フラグ)
        if t == "like" or row.get("like"):
            return ("(" + " OR ".join("normjp(COALESCE(c.%s,'')) LIKE ?" % key for _ in vals) + ")",
                    ["%" + normjp(v) + "%" for v in vals])
        return _in_sql("c." + key, vals)

    lo, hi = str(row.get("from") or "").strip(), str(row.get("to") or "").strip()
    if not lo and not hi:
        return None, []
    if t in ("range_num", "range_month"):
        lov = _multi_num(f, lo) if lo else None
        hiv = _multi_num(f, hi) if hi else None
    elif key == "postal":
        cv = lambda x: re.sub(r"\D", "", unicodedata.normalize("NFKC", x))
        lov, hiv = (cv(lo) or None) if lo else None, (cv(hi) or None) if hi else None
        if lov is None and hiv is None:
            return None, []
    else:
        lov, hiv = (lo or None), (hi or None)

    expr = _MULTI_EXPR[key]
    parts = [_MULTI_GUARD[key]] if key in _MULTI_GUARD else []
    args = []
    if lov is not None and hiv is not None:
        if lov > hiv:
            lov, hiv = hiv, lov
        parts.append("%s BETWEEN ? AND ?" % expr); args += [lov, hiv]
    elif lov is not None:
        parts.append("%s >= ?" % expr); args.append(lov)
    else:
        parts.append("%s <= ?" % expr); args.append(hiv)
    return "(" + " AND ".join(parts) + ")", args


# ── 買ったものの条件(EXISTS の中身)────────────────────────────────
# EXISTS の外枠。sl=売上明細 / ss=伝票 / pr=商品(番号なし品は pr が無いので LEFT JOIN)
_PROD_EXISTS = ("EXISTS(SELECT 1 FROM sale_lines sl "
                "JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                "LEFT JOIN products pr ON sl.product_key=pr.product_key "
                "WHERE ss.customer_id=c.customer_id "
                "AND COALESCE(sl.voided,0)=0 AND COALESCE(ss.voided,0)=0 AND %s)")

# ジャンルの判定。★日報の4分類(sale_kind4)とは別もの。
#   日報は「どこで売ったか」を優先して 催事/メガネ/時計/店頭 に振り分けるが、
#   ここは「何を買ったか」で見る(催事で買った指輪も宝石として扱いたいため)。
#   番号なしの明細(修理・電池・レンズ等)は商品が無いので「その他」にまとめる。
# ── 番号なしの明細(修理・電池・レンズ等)のジャンル判定 ────────────────────
# ★番号なしの明細は商品マスタを作らないので、**仕入先もジャンルも持てない**。
#   商品名の文字だけが手がかりなので、店の運用に合わせて決め打ちする(2026-09-05 店の指定)。
#   → 仕入先の設定は関係なく効く。番号なしでも分類されるようになる。
# ★上から順に見て、最初に当たったものを採る。並び順に意味がある:
#   「メガネ修理」は"修理"ではなく**メガネ**、「時計修理」は**時計**にしたいため。
# ★ここが唯一の正。複合検索のジャンル絞り込みと、処方箋の紐付け候補の
#   メガネ判定が、どちらもこの表を使う(2か所に書き写さない)。
FREE_NAME_GENRE = [
    (("電池",), "時計"),                                          # 電池交換
    (("レンズ", "ﾚﾝｽﾞ", "メガネ", "眼鏡", "ﾒｶﾞﾈ", "フレーム", "ﾌﾚｰﾑ"), "メガネ"),
    (("時計", "ﾄｹｲ", "バンド", "ﾊﾞﾝﾄﾞ"), "時計"),
    (("宝石", "ジュエリー", "ｼﾞｭｴﾘｰ", "指輪", "リング", "ネックレス", "ピアス"), "宝石"),
]


# トキワで本番運用を始めた日。これより前の購入は宝飾ナビからの移行データで、
# ★赤黒(訂正の打ち消し)が相殺されていないなど、そのままでは扱いにくい。
# 処方箋の紐付け候補では既定でこの日より前を隠す(チェックを入れれば出せる)。
OPERATION_START = "2026-09-01"

# 処方箋の紐付け候補の仕分け(3段階)。
#   glass   … メガネと分かったもの(既定で表示)
#   unknown … メガネか分からないもの(既定で表示。型番だけの品名はここ)
#   other   … 宝石・時計と分かったもの(既定で隠す。電池交換などが並んで邪魔になるため)
# ★「隠す」だけで消しはしない。出ないと手の打ちようが無くなるため、
#   画面の「すべて表示」で必ず出せるようにしてある。
RX_BUCKET_GLASS, RX_BUCKET_UNKNOWN, RX_BUCKET_OTHER = "glass", "unknown", "other"


def rx_bucket(is_glass, name, category=""):
    """処方箋の紐付け候補を3段階に仕分ける。"""
    if is_glass:
        return RX_BUCKET_GLASS
    if free_name_genre(name) in ("宝石", "時計"):
        return RX_BUCKET_OTHER
    if category and "時計" in str(category):
        return RX_BUCKET_OTHER
    return RX_BUCKET_UNKNOWN


def free_name_genre(name):
    """番号なしの明細の品名から宝石/メガネ/時計を決める。当たらなければ「その他」。"""
    t = str(name or "")
    for words, genre in FREE_NAME_GENRE:
        if any(w in t for w in words):
            return genre
    return "その他"


def _free_genre_sql(col):
    """上の表を SQL の CASE 式にする。★画面・検索で判定がずれないよう1か所から作る。
    ※当てる語は上の定数だけ(利用者の入力は入らない)ので、そのまま埋め込んでよい。"""
    parts = []
    for words, genre in FREE_NAME_GENRE:
        cond = " OR ".join("%s LIKE '%%%s%%'" % (col, w) for w in words)
        parts.append("WHEN (%s) THEN '%s'" % (cond, genre))
    return "CASE " + " ".join(parts) + " ELSE 'その他' END"


# 番号なしは品名の決め打ちで、在庫品はメガネフラグと分類で分ける
_GENRE_EXPR = ("CASE WHEN sl.product_key IS NULL OR pr.product_key IS NULL THEN "
               + _free_genre_sql("COALESCE(sl.free_name,'')") + " "
               "WHEN COALESCE(pr.is_glasses,0)=1 THEN 'メガネ' "
               "WHEN COALESCE(pr.category,'') LIKE '%時計%' THEN '時計' "
               "ELSE '宝石' END")
MULTI_GENRES = ["宝石", "メガネ", "時計", "その他"]


def _prod_condition(f, row):
    """買ったものの条件1行を、EXISTS の中に入れる SQL にする。空欄なら (None, [])。"""
    key = f["key"]
    if key == "buy_date":
        lo, hi = str(row.get("from") or "").strip(), str(row.get("to") or "").strip()
        parts, args = [], []
        if lo:
            parts.append("ss.sold_at >= ?"); args.append(lo)
        if hi:
            parts.append("ss.sold_at <= ?"); args.append(hi)
        return ("(" + " AND ".join(parts) + ")", args) if parts else (None, [])
    vals = _row_values(row)
    if not vals:
        return None, []
    if key == "stone":     # 中石と脇石の両方を見る
        parts, args = [], []
        for v in vals:
            nv = "%" + normjp(v) + "%"
            parts.append("(normjp(COALESCE(pr.center_stone,'')) LIKE ? "
                         "OR normjp(COALESCE(pr.sub_stone,'')) LIKE ?)")
            args += [nv, nv]
        return "(" + " OR ".join(parts) + ")", args
    if key == "pname":     # 番号なし品は free_name が品名
        return ("(" + " OR ".join("normjp(COALESCE(sl.free_name, pr.name, '')) LIKE ?"
                                  for _ in vals) + ")", ["%" + normjp(v) + "%" for v in vals])
    col = {"motive": "ss.motive", "metal": "pr.metal", "category": "pr.category",
           "brand": "pr.brand", "supplier": "pr.supplier"}[key]
    if row.get("like"):    # 選択肢が多すぎて一覧にできなかった項目
        return ("(" + " OR ".join("normjp(COALESCE(%s,'')) LIKE ?" % col for _ in vals) + ")",
                ["%" + normjp(v) + "%" for v in vals])
    return _in_sql(col, vals)


def _genre_condition(row):
    """ジャンルの条件。
       買ったことがある … そのジャンルの明細が1つでもある
       それだけしか…    … そのジャンルがあり、かつ**他のジャンル**が1つも無い
                          (「その他」=修理・電池などは数えない。買物のうちに入れないため)"""
    v = str(row.get("value") or "").strip()
    if not v:
        return None, []
    has = _PROD_EXISTS % (_GENRE_EXPR + " = ?")
    if str(row.get("mode") or "any") != "only":
        return "(" + has + ")", [v]
    other = _PROD_EXISTS % (_GENRE_EXPR + " NOT IN (?, 'その他')")
    return "(" + has + " AND NOT " + other + ")", [v, v]


# ── メガネ処方箋の条件(EXISTS の中身)──────────────────────────────
_RX_EXISTS = ("EXISTS(SELECT 1 FROM prescriptions rx "
              "WHERE rx.customer_id=c.customer_id AND %s)")


def _sph_sql(op, args):
    """度数(SPH)。右目・左目のどちらかが範囲に入れば該当。
    ★度数は文字列で入っている('-2.25' 等)。空欄や 'S-2.00' のような数でない値は
      CAST すると 0 になり、「-1.00〜1.00」の範囲に**空欄の人が全員入ってしまう**ので、
      数字らしい形のものだけを対象にする。"""
    parts = []
    for side in ("r", "l"):
        col = "rx.sph_" + side
        parts.append("(COALESCE(%s,'') <> '' AND %s GLOB '[-+.0-9]*' AND %s GLOB '*[0-9]*' "
                     "AND CAST(%s AS REAL) %s)" % (col, col, col, col, op))
    return "(" + " OR ".join(parts) + ")", args + args


def _rx_condition(f, row):
    """処方箋の条件1行を、EXISTS の中に入れる SQL にする。空欄なら (None, [])。"""
    key = f["key"]
    if key == "rx_date":
        lo, hi = str(row.get("from") or "").strip(), str(row.get("to") or "").strip()
        parts, args = [], []
        if lo:
            parts.append("rx.rx_date >= ?"); args.append(lo)
        if hi:
            parts.append("rx.rx_date <= ?"); args.append(hi)
        return ("(" + " AND ".join(parts) + ")", args) if parts else (None, [])
    if key == "sph":
        lo, hi = str(row.get("from") or "").strip(), str(row.get("to") or "").strip()
        lov = _multi_dec(f, lo) if lo else None
        hiv = _multi_dec(f, hi) if hi else None
        if lov is None and hiv is None:
            return None, []
        if lov is not None and hiv is not None:
            if lov > hiv:
                lov, hiv = hiv, lov
            return _sph_sql("BETWEEN ? AND ?", [lov, hiv])
        if lov is not None:
            return _sph_sql(">= ?", [lov])
        return _sph_sql("<= ?", [hiv])
    vals = _row_values(row)
    if not vals:
        return None, []
    if key == "rx_purpose" and not row.get("like"):
        return _in_sql("rx.purpose", vals)
    col = "rx.purpose" if key == "rx_purpose" else None
    if col:
        return ("(" + " OR ".join("normjp(COALESCE(%s,'')) LIKE ?" % col for _ in vals) + ")",
                ["%" + normjp(v) + "%" for v in vals])
    parts, args = [], []            # rx_name: レンズ名・フレーム名のどちらか
    for v in vals:
        nv = "%" + normjp(v) + "%"
        parts.append("(normjp(COALESCE(rx.lens_name,'')) LIKE ? "
                     "OR normjp(COALESCE(rx.frame_name,'')) LIKE ?)")
        args += [nv, nv]
    return "(" + " OR ".join(parts) + ")", args


# 「1つ上と同じ〜」でまとめられる条件の種類。product=同じ1点の商品 / rx=同じ1枚の処方箋
MULTI_SCOPES = {"product": _PROD_EXISTS, "rx": _RX_EXISTS}


def _multi_chunks(rows):
    """買ったものの条件を「かたまり」に分ける。
    「1つ上と同じ商品」にチェックが無い行が新しいかたまりの始まり、
    チェックがある行は直前のかたまりに加わる。かたまり=同じ1点の商品で全部を満たす。"""
    out = []
    for r in rows:
        if r.get("same_prev") and out:
            out[-1].append(r)
        else:
            out.append([r])
    return out


def _chunk_sql(chunk, tmpl):
    """かたまり1つを EXISTS 1つにする。かたまりの中は
    「同じ項目どうしは OR、違う項目どうしは AND」(画面全体の規則と同じ)。"""
    by_field, args = {}, []
    for r in chunk:
        by_field.setdefault(r["field"], []).append(r)
    parts = []
    for lst in by_field.values():
        parts.append("(" + " OR ".join(x["sql"] for x in lst) + ")")
        for x in lst:
            args += x["args"]
    return tmpl % " AND ".join(parts), args


MULTI_CHOICE_MAX = 1000   # 一覧(プルダウン)に出せる選択肢の上限


def _multi_choices(con, col):
    """選択肢を実データから作る。マスタ未登録の値も拾えるようにDISTINCTで取る。"""
    return [r[0] for r in con.execute(
        "SELECT DISTINCT %s v FROM customers WHERE COALESCE(%s,'')<>'' "
        "AND COALESCE(is_test,0)=0 ORDER BY v LIMIT ?" % (col, col), (MULTI_CHOICE_MAX + 1,))]


def _motive_choices(con):
    """購入動機。マスタと実データの両方から集める(取込済みで未登録の値も選べるように)。"""
    vals = {r[0] for r in con.execute(
        "SELECT DISTINCT motive FROM sales_slips WHERE COALESCE(motive,'')<>'' LIMIT 300")}
    with contextlib.suppress(sqlite3.Error):
        vals |= {r[0] for r in con.execute(
            "SELECT name FROM master_items WHERE master_type='motive'")}
    return sorted(vals)


def multi_search_fields(con):
    """複合検索の項目一覧を画面へ渡す。選択肢もここで埋める。"""
    # 顧客の欄は customers から、買ったものの欄は商品・伝票から作る
    getters = {
        "motive": lambda: _motive_choices(con),
        "metal": lambda: product_metals(con),
        "category": lambda: product_categories(con),
        "brand": lambda: product_brands(con),
        "supplier": lambda: product_suppliers(con),
        "rx_purpose": lambda: prescription_purposes(con),
        "family_rep": lambda: ["代表", "代表でない"],
        # 住所の印。「印なし」も選べるようにする(印が付いていない人を探せる)
        "dm_mark": lambda: list(DM_BLOCK_REASONS.values()) + [MULTI_NO_MARK],
        # 店舗はコードで絞るが、画面には名前を出す({v:値, t:表示})
        "store": lambda: [{"v": r[0], "t": "%s: %s" % (r[0], r[1])} for r in con.execute(
            "SELECT store_code, name FROM stores ORDER BY store_code")],
    }
    out = []
    for f in MULTI_FIELDS:
        d = dict(f)
        if f["type"] == "genre":
            d["options"] = MULTI_GENRES
        elif f["type"] == "choice":
            opts = getters[f["key"]]() if f["key"] in getters else _multi_choices(con, f["key"])
            if len(opts) > MULTI_CHOICE_MAX:
                # ★種類が多すぎて一覧にできない場合は、黙って切り詰めない。
                #   切り詰めると「選べない値がある」ことに気づけず、DMの宛先が
                #   静かに漏れる。文字の一部で探す欄に切り替えて、理由も画面に出す。
                d["type"] = "like"
                d["like"] = True
                d["hint"] = ((d.get("hint", "") + " ※種類が%d以上あり一覧にできないため、"
                              "文字の一部で探してください") % MULTI_CHOICE_MAX).strip()
            else:
                d["options"] = opts
        if f["key"] == "staff_code":
            # 番号だけでは誰か分からないので、番号と名前の一覧を添える(入力欄の候補に出す)。
            # ★候補は「001: 簗瀬 允則」の1行だけにする。value と label を別にすると
            #   ブラウザが2行(値の行と説明の行)で描き、同じ内容が重なって見えるうえ、
            #   一度に出る候補の数が半分になる(2026-09-03 店の指摘)。
            #   入力欄には名前ごと入るが、範囲の判定は先頭の数字だけを見る(_multi_num)。
            d["list"] = [{"v": "%s: %s" % (r[0], r[1]), "t": "%s: %s" % (r[0], r[1])}
                         for r in con.execute(
                "SELECT staff_code, name FROM staff WHERE COALESCE(staff_code,'')<>'' "
                "ORDER BY (staff_code GLOB '[0-9]*') DESC, CAST(staff_code AS INTEGER), staff_code")]
        out.append(d)
    return {"fields": out}


def _this_year():
    """今年(暦年)。「今年の購入金額」の対象。"""
    return datetime.date.today().strftime("%Y")


# 住所は「住所1＋住所2(建物名など)」をつないで1つの住所として出す(2026-09-05 店の指定)。
# ★宛名や訪問に使うので、建物名まで入って初めて住所として役に立つ。
#   どちらかが空でも余分な空白が残らないよう TRIM する(両方空なら空欄=並べ替えでは最後)。
_ADDR_EXPR = "TRIM(COALESCE(c.address,'') || ' ' || COALESCE(c.address2,''))"

# 一覧に出す列と、その並べ替えに使うSQL。★画面の列と対になっているので、
# 列を足す時は両方(ここと tokiwa-ui.html の MS_COLS)を直すこと。
MULTI_SORTS = {
    "name": "c.name", "kana": "c.kana", "tel": "c.tel", "rank": "c.rank",
    # ★住所は addrkey を通して並べる(2026-10-28 店の指摘)。そのまま並べると
    #   「1-8」と「1丁目8番地」が離れ、間に別の番地の方が入ってしまう。addr_sort_key 参照。
    "address": "addrkey(" + _ADDR_EXPR + ")", "staff": "c.staff_name", "age": _AGE_EXPR,
    "total": ("(SELECT COALESCE(SUM(sl.amount),0) FROM sale_lines sl "
              "JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
              "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 "
              "AND COALESCE(ss.voided,0)=0)"),
    # 今年の購入金額。暦年(1月〜12月)で数える
    "year_total": ("(SELECT COALESCE(SUM(sl.amount),0) FROM sale_lines sl "
                   "JOIN sales_slips ss ON sl.slip_id=ss.slip_id "
                   "WHERE ss.customer_id=c.customer_id AND COALESCE(sl.voided,0)=0 "
                   "AND COALESCE(ss.voided,0)=0 "
                   "AND substr(ss.sold_at,1,4) = strftime('%Y','now','localtime'))"),
}

# チェックの有無で並べる時のキー。他と違って画面が持っている情報(選んだ顧客ID)が要るので、
# MULTI_SORTS には入れず、payload の selected を使って組み立てる
MULTI_SORT_CHECKED = "checked"

MULTI_PAGE_MAX = 500    # 1ページに出す最大件数(画面が重くなるのを防ぐ)
MULTI_IDS_MAX = 50000   # 「全選択」やラベル印刷に渡す顧客IDの上限(顧客総数は約2.5万)


def multi_customer_search(con, payload):
    """複合検索。条件行を項目ごとにまとめ、同じ項目はOR・違う項目はANDで絞る。
      payload: {conditions:[{field, from, to, value, mode, same_prev}],
                exclude:'1'(既定・集計対象外を除く), dm_ok:1(DM可のみ), limit, offset,
                sort(MULTI_SORTSのキー・既定 total), order('asc'/'desc'・既定 desc)}
        ・from/to … 範囲の項目 / value … 選ぶ・部分一致の項目
        ・mode      … ジャンルだけ。'any'=買ったことがある / 'only'=それだけしか買っていない
        ・same_prev … 買ったもの/処方箋の条件だけ。true=1つ上の行と同じ1点の商品
                      (処方箋なら同じ1枚)で満たす
        ・include_family … 1=当たった人の家族(顧客として登録され、つながっている人)も含める
        ・only_selected … 1=条件を使わず、selected の顧客IDだけを一覧に出す(選択中の確認用)。
                      ★この時は DM可のみ・集計対象外・家族を含める も効かせない
      戻り値: {rows: 表示するページぶん, count: 該当総数, ids: 該当者すべての顧客ID,
               offset, limit, ids_truncated, sort, order, year}
        rows の並び: [ID, 顧客名, カナ, 電話, 年齢, ランク, 住所, 今年の購入, 累計購入, 担当, 生年月日]
          ・住所 … 住所1＋住所2(建物名など)をつないだもの
          ・年齢と生年月日は対で返す(画面は「1975-03-08(50歳)」の形で1列に出す)
    ★rows はページぶんだけ、ids は全件。「全選択」で1ページ目以外も選べるようにするため。"""
    con.row_factory = sqlite3.Row
    p = payload or {}
    # ★「選択中だけ表示」(2026-09-05)。条件で絞るのではなく、いま選んでいる人を
    #   そのまま一覧に出す(並べ替え・ページ送り・CSVは条件で絞った時と全く同じ)。
    #   ★この時は絞り込み(DM可のみ・集計対象外を除く・家族を含める)を**一切かけない**。
    #   選んだ人が黙って消えると「入れたはずの人が居ない」ことに気づけないため。
    only_selected = str(p.get("only_selected") or "") in ("1", "True", "true")
    if only_selected:
        p = dict(p, conditions=[], dm_ok="", exclude="0", include_family="0")
    where, args = ["COALESCE(c.is_test,0)=0"], []
    if only_selected:
        # 選んだ顧客IDは数万件になり得るので、★JSONの配列を**1つの引数**で渡す
        # (IN (?,?,…) だと SQLite の引数の数の上限に当たる)
        where.append("c.customer_id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps([str(x) for x in (p.get("selected") or [])]))
    if str(p.get("exclude") or "1") != "0":
        where.append("COALESCE(c.exclude_stats,0)=0")
    if str(p.get("dm_ok") or "") in ("1", "True", "true"):
        dmc, dma = _dm_ok_conds()
        where.extend(dmc); args.extend(dma)

    # 顧客の条件は項目ごとにまとめる(同じ項目の行は OR でつなぐ)。
    # dict は入れた順を保つので、画面に並べた順のままSQLになる
    groups = {}
    scoped = {sc: [] for sc in MULTI_SCOPES}     # product / rx はまとめられるので別に持つ
    builders = {"product": _prod_condition, "rx": _rx_condition}
    for row in (p.get("conditions") or []):
        f = MULTI_BY_KEY.get(str(row.get("field") or ""))
        if not f:
            continue        # 知らない項目は黙って無視(画面の作り替え中でも落ちないように)
        sc = f.get("scope", "customer")
        if f["type"] == "genre":
            sql, a = _genre_condition(row)
            if sql:
                groups.setdefault(f["key"], []).append((sql, a))
        elif sc in MULTI_SCOPES:
            sql, a = builders[sc](f, row)
            if sql:
                scoped[sc].append({"field": f["key"], "sql": sql, "args": a,
                                   "same_prev": bool(row.get("same_prev"))})
        else:
            sql, a = _multi_condition(f, row)
            if sql:
                groups.setdefault(f["key"], []).append((sql, a))

    # 買ったもの・処方箋の条件。「1つ上と同じ〜」でまとめた行は1つの EXISTS
    # (＝同じ1点の商品 / 同じ1枚の処方箋が全部を満たす)。まとめていない1行だけの条件は、
    # 同じ項目どうしを OR でつなぐ(地金PT / 地金K18 の2行=「どちらかを買った人」)。
    for sc, tmpl in MULTI_SCOPES.items():
        for chunk in _multi_chunks(scoped[sc]):
            if len(chunk) > 1:
                sql, a = _chunk_sql(chunk, tmpl)
                where.append(sql); args += a
            else:
                r = chunk[0]
                groups.setdefault(sc + ":" + r["field"], []).append(
                    (tmpl % r["sql"], r["args"]))

    for lst in groups.values():
        where.append("(" + " OR ".join(s for s, _ in lst) + ")")
        for _, a in lst:
            args += a

    w, pre = " AND ".join(where), ""
    if str(p.get("include_family") or "") in ("1", "True", "true"):
        # 「家族を含む」= 条件に当たった人 ＋ その人と家族としてつながっている顧客。
        # ★つながりが登録されている家族(相互リンク)だけが増える。手入力しただけの
        #   家族(顧客として登録されていない人)は宛先にできないので増えない。
        # 条件は base に1回だけ書く(引数も1回だけで済むように WITH を使う)
        pre = "WITH base AS (SELECT c.customer_id FROM customers c WHERE " + w + ") "
        w = ("COALESCE(c.is_test,0)=0 AND (c.customer_id IN (SELECT customer_id FROM base) "
             "OR EXISTS(SELECT 1 FROM customer_families cf WHERE "
             "(cf.linked_customer_id = c.customer_id "
             "AND cf.customer_id IN (SELECT customer_id FROM base)) "
             "OR (cf.customer_id = c.customer_id "
             "AND cf.linked_customer_id IN (SELECT customer_id FROM base))))")

    ids = [r[0] for r in con.execute(
        pre + "SELECT c.customer_id FROM customers c WHERE " + w + " LIMIT ?",
        args + [MULTI_IDS_MAX + 1])]
    ids_truncated = len(ids) > MULTI_IDS_MAX
    if ids_truncated:
        ids = ids[:MULTI_IDS_MAX]

    try:
        limit = max(1, min(int(p.get("limit") or 200), MULTI_PAGE_MAX))
    except (TypeError, ValueError):
        limit = 200
    try:
        offset = max(0, int(p.get("offset") or 0))
    except (TypeError, ValueError):
        offset = 0

    # 並べ替え。ページ送りがあるので**サーバー側で並べる**(画面で並べ替えると
    # 今出ている200件の中だけが並び替わり、「1位」が本当の1位でなくなる)
    sort = str(p.get("sort") or "total")
    if sort != MULTI_SORT_CHECKED and sort not in MULTI_SORTS:
        sort = "total"
    desc = str(p.get("order") or "desc").lower() != "asc"
    dirn = "DESC" if desc else "ASC"
    order_args = []
    if sort == MULTI_SORT_CHECKED:
        # チェックの付いた人でまとめる。選んだ顧客IDは数万件になり得るので、
        # ★JSONの配列を**1つの引数**で渡す(IN (?,?,…) だと引数の数の上限に当たる)
        sel = [str(x) for x in (p.get("selected") or [])]
        order_sql = ("ORDER BY (c.customer_id IN (SELECT value FROM json_each(?))) %s, "
                     "c.customer_id" % dirn)
        order_args = [json.dumps(sel)]
    else:
        expr = MULTI_SORTS[sort]
        # 空欄(未入力)は昇順でも降順でも**必ず最後**にする。先頭に来ると一覧が読みにくいため。
        # 最後に顧客IDを添えて、同じ値の時の並びが毎回同じになるようにする(ページ送りで
        # 同じ人が2回出たり抜けたりしないため)
        order_sql = ("ORDER BY (%s IS NULL OR %s = '') , %s %s, c.customer_id"
                     % (expr, expr, expr, dirn))
    rows = [[r["id"], r["name"], r["kana"], r["tel"], r["age"], r["rank"], r["address"],
             r["ytotal"] or 0, r["total"] or 0, r["staff"], r["birthday"]]
            for r in con.execute(
                pre + "SELECT c.customer_id id, c.name, c.kana, c.tel, c.rank, "
                + _ADDR_EXPR + " address, c.staff_name staff, "
                + _AGE_EXPR + " age, c.birthday, "
                + MULTI_SORTS["year_total"] + " ytotal, " + MULTI_SORTS["total"] + " total "
                "FROM customers c WHERE " + w + " " + order_sql
                + " LIMIT ? OFFSET ?", args + order_args + [limit, offset])]
    return {"rows": rows, "count": len(ids), "ids": ids, "offset": offset,
            "limit": limit, "ids_truncated": ids_truncated,
            "sort": sort, "order": "desc" if desc else "asc",
            "year": _this_year()}


# ── ポイント設定(ルールマスタ) ──
# 店の運用に合わせて設定画面から変更できる。app_settings に保存し、無ければ既定値。
#   point_rate_yen    … 何円の買上で1pt(既定100=100円で1pt。旧デモの200円は撤廃)
#   point_use_no_grant… 1=ポイントを使った会計はポイントを付与しない(宝飾ナビと同じ運用)
#   card_expiry_years … カード有効期限 = 最終購入日 + N年(既定5年。券面リライト印字で使用)
# ※機器モード(レシート・カード機器を使うか)は設定ではなく「起動方法」で決まる
#   (server/app.py の HW_ENABLED。トキワ起動.bat=OFF / 機器ありで起動.bat=ON)。
POINT_SETTING_DEFAULTS = {
    "point_rate_yen": 100,
    "point_use_no_grant": 1,
    "card_expiry_years": 5,
    "card_message": "",   # 券面のフリーメッセージ(最大2行・全角22文字。空=印字なし)
    "receipt_message": "",  # レシート下部メッセージ(最大4行。空=印字なし)
    "receipt_thanks": "お買上げありがとうございます",  # レシートの感謝の一文(1行。空=印字なし)
    # ★機器に送る漢字の扱い(2026-12-16)。"auto"=CP932で旧字もそのまま送る(既定)。
    #   "jis"=機器のフォントに旧字が無い場合の逃げ道で、﨑→崎 のように常用の字へ置き換える。
    #   実機でカードを1枚刷ってみて﨑が出なければ "jis" にする。詳細は devices.py。
    "device_kanji_mode": "auto",
}


def point_settings(con):
    """ポイント運用ルールを返す(未設定の項目は既定値)。
    文字列の設定は「保存された空文字」も尊重する(例: 感謝の一文を空=印字なしにする)。
    数値の設定だけは空・不正値を既定値扱いにする。"""
    out = dict(POINT_SETTING_DEFAULTS)
    for k in out:
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        if row is None:
            continue
        if isinstance(POINT_SETTING_DEFAULTS[k], int):
            try:
                out[k] = int(row[0])
            except (ValueError, TypeError):
                pass
        else:
            out[k] = str(row[0])
    return out


def save_point_settings(con, p):
    """ポイント運用ルールを保存する。不正値は現行値のまま(黙って壊さない)。"""
    cur = point_settings(con)

    def norm(key, lo, hi):
        try:
            v = int(str(p.get(key)).replace(",", ""))
        except (ValueError, TypeError):
            return cur[key]
        return min(hi, max(lo, v))

    # 券面メッセージ: 改行は2行まで・制御文字除去・全体100文字まで
    msg = str(p.get("card_message", cur["card_message"]) or "")
    msg = "\n".join(ln.strip() for ln in msg.splitlines()[:2] if ln.strip())[:100]
    # レシート下部メッセージ: 改行は4行まで・全体200文字まで
    rmsg = str(p.get("receipt_message", cur["receipt_message"]) or "")
    rmsg = "\n".join(ln.strip() for ln in rmsg.splitlines()[:4] if ln.strip())[:200]
    # 感謝の一文: 1行のみ・36桁(全角18文字)に収まるよう50文字で切る。空=印字なし
    thanks = str(p.get("receipt_thanks", cur["receipt_thanks"]) or "")
    thanks = thanks.splitlines()[0].strip()[:50] if thanks.strip() else ""
    vals = {
        "point_rate_yen": norm("point_rate_yen", 1, 100000),
        "point_use_no_grant": 1 if str(p.get("point_use_no_grant", cur["point_use_no_grant"])) in ("1", "True", "true") else 0,
        "card_expiry_years": norm("card_expiry_years", 1, 99),
        "card_message": msg,
        "receipt_message": rmsg,
        "receipt_thanks": thanks,
        # 知らない値が来たら既定の auto に寄せる(黙って壊さない)
        "device_kanji_mode": "jis" if str(p.get("device_kanji_mode", cur["device_kanji_mode"])) == "jis" else "auto",
    }
    for k, v in vals.items():
        _set_setting(con, k, str(v))
    con.commit()
    return vals


# ── 値札(タグ)の印字位置(app_settings に保存) ──
#   tag_offset_x / tag_offset_y … 印字位置をmm単位でずらす補正(右・下が＋)。
# プリンタの給紙のクセを吸収するための値。端末(ブラウザ)ではなくDBに置くのは、
#   ・レジPCから開いても他のPCから店内共有で開いてもURLが変わるため、ブラウザ保存だと
#     保存領域が分かれて「昨日合わせたのにズレる」が起きる
#   ・バックアップに含まれるので、PCの入れ替えや故障で設定が消えない
# ため。値札プリンタは1台なので、店で1つ持てば足りる(2台になったら要見直し)。
#   tag_scale_x / tag_scale_y  … 印字倍率の補正(%)。プリンタが全体を縮小/拡大して刷る分を戻す。
#     実機(Apeos C3530)で、4行ぶん128mmが3mm以上詰まる=約2%縮む事象が出たため用意した
#     (2026-08-03)。印刷ダイアログの倍率100%で直るのが本筋だが、機種によっては
#     ドライバが余白ぶん自動縮小するため、その分をこちらで戻せるようにしておく。
# ※表裏の180°回転(旧 tag_reverse)は設定から外した(2026-08-03)。台紙の帯の向きと
#   給紙の向きが固定の店では選ぶ余地がなく、「使う人に意識させたくない」との指示で
#   UI側の固定値 TAG_REVERSE(tokiwa-ui.html)に移した。DBに残った旧 tag_reverse の
#   行は読まれないだけで無害。
TAG_SETTING_DEFAULTS = {
    "tag_offset_x": 0.0,
    "tag_offset_y": 0.0,
    "tag_scale_x": 100.0,
    "tag_scale_y": 100.0,
}
TAG_OFFSET_MAX = 20.0            # ±20mm。実機で約10mm下へずれる事象があったため10→20に拡げた
                                 # (2026-08-03)。これを超えるなら用紙設定側の問題
TAG_SCALE_MIN, TAG_SCALE_MAX = 90.0, 110.0   # ±10%。これ以上ズレるなら設定側の問題


def _clamp_num(v, lo, hi):
    """数値にして lo〜hi に収める。数値でない・NaN・Inf は例外にする。"""
    f = float(str(v).strip())
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError("数値ではありません")
    return max(lo, min(hi, round(f, 2)))


def _clamp_tag_setting(key, v):
    """項目に応じた範囲で丸める(位置はmm・倍率は%)。"""
    if key.startswith("tag_scale"):
        return _clamp_num(v, TAG_SCALE_MIN, TAG_SCALE_MAX)
    return _clamp_num(v, -TAG_OFFSET_MAX, TAG_OFFSET_MAX)


# 保証書の印字位置の微調整(2026-10-04 店の指定)。刷り上がった紙を見て、
# **紙の上での向き**で入れる(＋で右/下へ)。A4とA5で別に覚える。
# ★端末ではなくDBに置く = どのPCから刷っても同じ位置になる(値札の補正と同じ考え方)。
WARRANTY_SETTING_DEFAULTS = {
    "warranty_a4_offset_x": 0.0, "warranty_a4_offset_y": 0.0,
    "warranty_a5_offset_x": 0.0, "warranty_a5_offset_y": 0.0,
}
WARRANTY_OFFSET_MAX = 30.0       # ±30mm。これを超えるなら座標そのものか用紙設定の問題


def warranty_settings(con):
    """保証書の印字位置の微調整を返す(未設定は0)。"""
    out = dict(WARRANTY_SETTING_DEFAULTS)
    for k in out:
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        if row is not None and str(row[0]).strip() != "":
            try:
                out[k] = _clamp_num(row[0], -WARRANTY_OFFSET_MAX, WARRANTY_OFFSET_MAX)
            except (ValueError, TypeError):
                pass
    return out


def save_warranty_settings(con, p):
    """保証書の微調整を保存する。不正値は現行値のまま(黙って壊さない)。"""
    cur = warranty_settings(con)
    for k in WARRANTY_SETTING_DEFAULTS:
        if k not in p:
            continue
        try:
            cur[k] = _clamp_num(p.get(k), -WARRANTY_OFFSET_MAX, WARRANTY_OFFSET_MAX)
        except (ValueError, TypeError):
            pass
    for k, v in cur.items():
        _set_setting(con, k, str(v))
    con.commit()
    return cur


def tag_settings(con):
    """値札の印字位置・倍率の補正を返す(未設定は既定値)。"""
    out = dict(TAG_SETTING_DEFAULTS)
    for k in out:
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        if row is not None and str(row[0]).strip() != "":
            try:
                out[k] = _clamp_tag_setting(k, row[0])
            except (ValueError, TypeError):
                pass
    return out


def save_tag_settings(con, p):
    """値札の補正を保存する。不正値は現行値のまま(黙って壊さない)。"""
    cur = tag_settings(con)
    for k in TAG_SETTING_DEFAULTS:
        if k not in p:
            continue
        try:
            cur[k] = _clamp_tag_setting(k, p.get(k))
        except (ValueError, TypeError):
            pass    # 数値でなければ現行値を維持
    for k, v in cur.items():
        _set_setting(con, k, str(v))
    con.commit()
    return tag_settings(con)


def tag_print_data(con, keys):
    """値札に刷る項目を、渡された商品キーの**順番のまま**返す(2026-09-05)。

    ★値札に何を刷るかの定義はここが唯一の正。画面は受け取って台紙に並べるだけ。
      商品一覧の行(search_products)には持たせない——タグ品名・品番・符丁は
      一覧に出さない項目で、21万件の検索を重くしたくないため。
    ★見つからないキー(消された商品など)は黙って飛ばす。並び=印刷する面の順なので、
      呼び側は返ってきた件数で「何面ぶん刷るか」を数え直すこと。
    """
    ks = [str(k) for k in (keys or []) if str(k or "").strip()]
    if not ks:
        return []
    con.row_factory = sqlite3.Row
    found = {}
    # 選んだ商品は数百件になり得るので、IN (?,?,…) ではなくJSONの配列を1引数で渡す
    for r in con.execute(
            "SELECT product_key,product_no,name,tag_name,maker_no,fucho,list_price,state "
            "FROM products WHERE product_key IN (SELECT value FROM json_each(?))",
            (json.dumps(ks),)):
        found[str(r["product_key"])] = {
            "product_key": str(r["product_key"]), "product_no": r["product_no"],
            "name": r["name"], "tag_name": r["tag_name"], "maker_no": r["maker_no"],
            "fucho": r["fucho"], "list_price": r["list_price"], "state": r["state"]}
    return [found[k] for k in ks if k in found]


# ── バックアップ設定(app_settings に保存。実処理は server/backup.py) ──
#   backup_enabled … 1=自動バックアップON(サーバー起動時＋1日1回)
#   backup_dirs    … 追加の保存先(改行区切り)。店外=外付けHDD・クラウド同期フォルダ。
#                    空でも店内 db/backups には必ず取る
#   backup_keep    … 保存先ごとに残す世代数(1世代だけだと壊れた状態で上書きした時に復旧不能)
#   backup_last_*  … 最終実行の記録(設定ではなくシステムが書く。画面表示用)
BACKUP_SETTING_DEFAULTS = {
    "backup_enabled": 1,
    "backup_dirs": "",
    "backup_keep": 14,
    "backup_last_at": "",
    "backup_last_result": "",
}


def backup_settings(con):
    """バックアップ設定＋最終実行の記録を返す(未設定は既定値)。"""
    out = dict(BACKUP_SETTING_DEFAULTS)
    for k in out:
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        if row is not None and str(row[0]).strip() != "":
            if isinstance(BACKUP_SETTING_DEFAULTS[k], int):
                try:
                    out[k] = int(row[0])
                except (ValueError, TypeError):
                    pass
            else:
                out[k] = str(row[0])
    return out


def save_backup_settings(con, p):
    """バックアップ設定を保存する(最終実行の記録は書き換えない)。"""
    cur = backup_settings(con)
    try:
        keep = int(str(p.get("backup_keep", cur["backup_keep"])).replace(",", ""))
    except (ValueError, TypeError):
        keep = cur["backup_keep"]
    keep = min(365, max(1, keep))   # 1世代だけの運用は危険なため下限1・上限365
    # 保存先: 1行1パス・空行と重複を除く(最大5か所)
    dirs, seen = [], set()
    for ln in str(p.get("backup_dirs", cur["backup_dirs"]) or "").splitlines():
        d = ln.strip().strip('"')
        if d and d not in seen:
            seen.add(d)
            dirs.append(d)
    vals = {
        "backup_enabled": 1 if str(p.get("backup_enabled", cur["backup_enabled"])) in ("1", "True", "true") else 0,
        "backup_dirs": "\n".join(dirs[:5]),
        "backup_keep": keep,
    }
    for k, v in vals.items():
        _set_setting(con, k, str(v))
    con.commit()
    return backup_settings(con)


def record_backup_result(con, at, message):
    """バックアップの実行結果を記録する(画面に最終実行として表示する)。"""
    _set_setting(con, "backup_last_at", str(at or ""))
    _set_setting(con, "backup_last_result", str(message or "")[:500])
    con.commit()


def backup_counts(con):
    """前回バックアップ時の主要テーブル件数({テーブル名: 件数})。無ければ空。
    次回との比較で件数の急減(誤削除の兆候)を検知するために使う。"""
    row = con.execute("SELECT value FROM app_settings WHERE key='backup_counts'").fetchone()
    if not row or not str(row[0]).strip():
        return {}
    try:
        d = json.loads(row[0])
        return d if isinstance(d, dict) else {}
    except (ValueError, TypeError):
        return {}


def save_backup_counts(con, counts):
    """主要テーブル件数を記録する(次回の比較の基準になる)。"""
    _set_setting(con, "backup_counts", json.dumps(counts, ensure_ascii=False))
    con.commit()


def record_integrity_result(con, at, summary, checks):
    """データ点検の結果を記録する(画面の「最終点検」に表示する)。"""
    _set_setting(con, "integrity_last_at", str(at or ""))
    _set_setting(con, "integrity_last_summary", str(summary or "")[:500])
    _set_setting(con, "integrity_last_checks", json.dumps(checks or [], ensure_ascii=False))
    con.commit()


def integrity_status(con):
    """最後に実行したデータ点検の結果を返す(未実行なら空)。"""
    out = {"integrity_last_at": "", "integrity_last_summary": "", "checks": []}
    for k in ("integrity_last_at", "integrity_last_summary"):
        row = con.execute("SELECT value FROM app_settings WHERE key=?", (k,)).fetchone()
        if row:
            out[k] = str(row[0] or "")
    row = con.execute("SELECT value FROM app_settings WHERE key='integrity_last_checks'").fetchone()
    if row and str(row[0]).strip():
        try:
            c = json.loads(row[0])
            out["checks"] = c if isinstance(c, list) else []
        except (ValueError, TypeError):
            pass
    return out


def adjust_points(con, p, operator=""):
    """ポイントの手動修正(±)。宝飾ナビの「カードを入れてポイント修正」に相当する画面操作。
    理由を必須にして履歴(point_transactions)に「手動修正」として残す(監査できるように)。

    ★2026-09-10: パート権限でも使えるようにした(店の指定)。レジで気づいた食い違いを
      その場で直せないと、社員を待つ間お客様を待たせることになるため。
      代わりに **operator(ログインユーザー)を履歴に残す**。理由だけでは「誰が直したか」が
      分からず、残高を直接動かす操作としては記録が足りなかった。
    """
    cid = str(p.get("customer_id") or "").strip()
    if not cid:
        raise ValueError("顧客が指定されていません")
    try:
        delta = int(str(p.get("delta")).replace(",", "").replace("+", ""))
    except (ValueError, TypeError):
        raise ValueError("修正ポイントを整数で入力してください(例: 500 / -300)")
    if delta == 0:
        raise ValueError("0ポイントの修正はできません")
    reason = str(p.get("reason") or "").strip()
    if not reason:
        raise ValueError("修正理由を入力してください(履歴に残ります)")
    # 残高の読み書きを排他する(別端末の会計・返品と同時に走ると残高が上書きし合うため)
    with write_lock(con):
        row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
        bal = int(row[0] or 0) if row else 0
        newbal = bal + delta
        if newbal < 0:
            raise ValueError(f"残高が0未満になります(現在 {bal:,} pt)")
        today = datetime.date.today().isoformat()
        con.execute("""INSERT INTO point_transactions
            (customer_id,tx_type,points,add_points,use_points,balance,product_name,occurred_at)
            VALUES (?,?,?,?,?,?,?,?)""",
            (cid, "手動修正", abs(delta), delta if delta > 0 else None,
             -delta if delta < 0 else None, newbal,
             (f"手動修正: {reason}" + (f"(操作: {operator})" if operator else ""))[:200], today))
        con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                       ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance, updated_at=excluded.updated_at""",
                    (cid, newbal, today))
    return {"customer_id": cid, "balance": newbal, "delta": delta,
            "occurred_at": today, "reason": reason, "operator": operator}


def transfer_points(con, p, operator=""):
    """★ポイントを別のお客様に移す(2026-11-29 店の指定)。

    店の場面: 息子さんと母様がそれぞれメガネを購入し、**息子さんが全額お支払い**。
    処方箋の関係でレジは別々に打つ(運用はこのままでよい)が、
    **ポイントは全部 息子さんに付けてほしい**と言われた。

    それまでは「母様の画面で手動修正(−)」「息子さんの画面で手動修正(＋)」の**2回打ち**
    しか手が無く、次の事故が起こりえた:
      ・**片方だけやって終わる**(引いたのに足し忘れ＝ポイントが消える)
      ・数字を打ち間違えて**合計が合わなくなる**
      ・**移した先のカードの書き換えを忘れる**(券面だけ古い数字が残る)
    → 引く・足すを**1回の操作で必ずセットにする**。合計は動かない。

    ★カードは磁気に顧客IDしか入っておらず、**券面に刷った数字**が残高の見た目になる。
      移したら**両方のお客様のカードを書き換える必要がある**ので、戻り値で知らせる
      (2026-09に「6,534ptのカードが0ptで刷り直された」事故があり、券面の数字と
       台帳の食い違いは店頭で必ず混乱する)。
    ★ランクは買上累計の金額で決まるので、ポイントを移しても**両方のランクは動かない**。
    ★パート権限でも使える(手動修正と同じ扱い)。代わりにログインユーザーを履歴に残す。
    """
    con.row_factory = sqlite3.Row
    frm = str(p.get("from_id") or "").strip()
    to = str(p.get("to_id") or "").strip()
    staff = str(p.get("staff") or "").strip()
    reason = str(p.get("reason") or "").strip()[:200]
    if not frm or not to:
        raise ValueError("移す元と移す先のお客様を選んでください")
    if frm == to:
        raise ValueError("同じお客様です。別のお客様を選んでください")
    try:
        pts = int(str(p.get("points") or 0).replace(",", "").replace("+", "").strip())
    except (TypeError, ValueError):
        raise ValueError("移すポイントを数字で入力してください")
    if pts <= 0:
        raise ValueError("移すポイントは1以上で入力してください")
    if not staff:
        raise ValueError("操作した担当者を選んでください")
    if not reason:
        raise ValueError("移す理由を入力してください")
    names = {}
    for cid in (frm, to):
        r = con.execute("SELECT name FROM customers WHERE customer_id=?", (cid,)).fetchone()
        if not r:
            raise ValueError("お客様が見つかりません(ID %s)" % cid)
        names[cid] = r["name"] or cid
    today = datetime.date.today().isoformat()
    with write_lock(con):      # 2つの残高を同時に動かすので必ず排他する
        def bal_of(cid):
            r = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
            return int((r[0] if r else 0) or 0)
        from_bal, to_bal = bal_of(frm), bal_of(to)
        if from_bal < pts:
            raise ValueError(f"{names[frm]} 様のポイントが足りません"
                             f"（残高 {from_bal:,}pt / 移す {pts:,}pt）")
        new_from, new_to = from_bal - pts, to_bal + pts
        tail = f"(操作: {operator})" if operator else ""
        for cid, newbal, use_p, add_p, body in (
                (frm, new_from, pts, None,
                 f"ポイント移動: {names[to]}(ID {to}) 様へ {pts:,}pt / {reason}{tail}"),
                (to, new_to, None, pts,
                 f"ポイント移動: {names[frm]}(ID {frm}) 様から {pts:,}pt / {reason}{tail}")):
            con.execute("""INSERT INTO point_transactions
                             (customer_id,tx_type,points,add_points,use_points,balance,
                              product_name,occurred_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (cid, "ポイント移動", pts, add_p, use_p, newbal, body[:200], today))
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (cid, newbal, today))
    cards = card_state_map(con)
    return {"ok": True, "points": pts,
            "from_id": frm, "from_name": names[frm], "from_balance": new_from,
            "to_id": to, "to_name": names[to], "to_balance": new_to,
            "from_card": cards.get(frm, ""), "to_card": cards.get(to, ""),
            "occurred_at": today, "staff": staff, "reason": reason, "operator": operator}


# 顧客ランクの既定基準(B-5)。宝飾ナビの合計金額ランク(1が最上位)に準拠。
# (下限金額, ランク名) を上から判定。設定画面で変更した場合は app_settings に保存される。
RANK_RULES = [
    (1000000, "1"), (500000, "2"), (300000, "3"), (200000, "4"),
    (100000, "5"), (50000, "6"), (9800, "7"), (1, "8"), (0, "9"),
]


def get_rank_rules(con):
    """顧客ランク基準を返す([[下限金額,ランク名],...]・下限の降順)。未設定なら既定値。"""
    row = con.execute("SELECT value FROM app_settings WHERE key='rank_rules'").fetchone()
    if row and row[0]:
        try:
            rules = [[int(r[0]), str(r[1])] for r in json.loads(row[0]) if str(r[1]).strip() != ""]
            if rules:
                rules.sort(key=lambda x: x[0], reverse=True)
                return rules
        except (ValueError, TypeError, IndexError):
            pass
    return [[lo, lab] for lo, lab in RANK_RULES]


def set_rank_rules(con, rules):
    """顧客ランク基準を保存する。rules=[[下限金額,ランク名],...]。"""
    clean = []
    for r in (rules or []):
        try:
            lo = int(str(r[0]).replace(",", ""))
        except (ValueError, TypeError, IndexError):
            continue
        lab = str(r[1]).strip() if len(r) > 1 else ""
        if lab != "":
            clean.append([lo, lab])
    if not clean:
        raise ValueError("有効な基準がありません(金額とランク名を入力してください)")
    clean.sort(key=lambda x: x[0], reverse=True)
    con.execute("INSERT INTO app_settings(key,value) VALUES('rank_rules',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(clean, ensure_ascii=False),))
    con.commit()
    return {"rules": clean}


def rank_for_amount(total, rules=None):
    """合計購入額から基準に沿ったランク名を返す。"""
    t = total or 0
    rules = rules if rules is not None else [list(x) for x in RANK_RULES]
    for lo, label in rules:
        if t >= lo:
            return label
    return rules[-1][1] if rules else ""


def compute_rank_updates(con, kind="", date_from="", date_to="", include_bottom=False):
    """全顧客の合計購入額から新ランクを算出し、現ランクと異なる顧客の一覧を返す(プレビュー)。
      kind: ""=全て / "宝飾" / "メガネ"。集計対象外・検証ペルソナ・取消明細は対象外。
      date_from/date_to: 集計する買上日の期間(YYYY-MM-DD、空なら全期間)。
      include_bottom: True なら最下位ランク(既定"9")の顧客も更新対象に含める(復活可)。
                      False(既定)なら最下位ランクの顧客は据え置き。
    ・distribution: ランクごとの「現在の人数 / 再計算後の人数」内訳(提案B)。
    戻り値: {rules, updates, total_customers, bottom_rank, skipped_bottom,
             include_bottom, distribution, date_from, date_to}"""
    con.row_factory = sqlite3.Row
    rules = get_rank_rules(con)
    bottom_rank = rules[-1][1] if rules else "9"
    where = ["s.customer_id IS NOT NULL", "l.amount IS NOT NULL",
             "COALESCE(l.voided,0)=0", "COALESCE(s.voided,0)=0"]
    args = []
    if kind == "メガネ":
        where.append("p.is_glasses=1")
    elif kind == "宝飾":
        where.append("COALESCE(p.is_glasses,0)=0")
    if date_from:
        where.append("s.sold_at >= ?"); args.append(str(date_from))
    if date_to:
        where.append("s.sold_at <= ?"); args.append(str(date_to))
    totals = {}
    for r in con.execute("""SELECT s.customer_id cid, SUM(l.amount) t
                            FROM sale_lines l JOIN sales_slips s ON l.slip_id = s.slip_id
                            LEFT JOIN products p ON l.product_key = p.product_key
                            WHERE """ + " AND ".join(where) + " GROUP BY s.customer_id", args):
        totals[r["cid"]] = r["t"] or 0
    labels = [r[1] for r in rules]
    dist_cur = {lab: 0 for lab in labels}   # 現在ランク別の人数
    dist_calc = {lab: 0 for lab in labels}  # 基準どおり再計算した場合の人数
    other_cur = 0  # ランク未設定・基準外の現ランク
    updates = []
    n = 0
    skipped_bottom = 0
    for r in con.execute("""SELECT customer_id, name, rank FROM customers
                            WHERE COALESCE(is_test,0)=0 AND COALESCE(exclude_stats,0)=0"""):
        n += 1
        cur_rank = r["rank"] or ""
        if cur_rank in dist_cur:
            dist_cur[cur_rank] += 1
        else:
            other_cur += 1
        cid = r["customer_id"]
        total = totals.get(cid, 0) or 0
        newr = rank_for_amount(total, rules)
        if newr in dist_calc:
            dist_calc[newr] += 1
        # 最下位ランクの顧客は既定で据え置き(include_bottom=True なら含める)
        if not include_bottom and cur_rank == bottom_rank:
            skipped_bottom += 1
            continue
        if cur_rank != newr:
            updates.append({"customer_id": cid, "name": r["name"] or cid,
                            "old": r["rank"], "new": newr, "total": total})
    updates.sort(key=lambda u: u["total"], reverse=True)
    distribution = [{"rank": lab, "min": rules[i][0],
                     "cur": dist_cur[lab], "calc": dist_calc[lab]}
                    for i, lab in enumerate(labels)]
    return {"rules": rules, "updates": updates, "total_customers": n,
            "bottom_rank": bottom_rank, "skipped_bottom": skipped_bottom,
            "include_bottom": bool(include_bottom), "distribution": distribution,
            "other_cur": other_cur, "date_from": date_from or "", "date_to": date_to or ""}


def apply_rank_updates(con, kind="", date_from="", date_to="", include_bottom=False):
    """compute_rank_updates の変更をまとめて customers.rank に反映する。"""
    res = compute_rank_updates(con, kind, date_from, date_to, include_bottom)
    cur = con.cursor()
    for u in res["updates"]:
        cur.execute("UPDATE customers SET rank=? WHERE customer_id=?", (u["new"], u["customer_id"]))
    con.commit()
    return {"updated": len(res["updates"])}


def _ensure_documents_table(con):
    """発行履歴テーブルを(無ければ)作る。既存DBでもマイグレーション不要で動くように。"""
    con.execute("""CREATE TABLE IF NOT EXISTS issued_documents (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        doc_type   TEXT NOT NULL,          -- 'quote'=見積書 / 'invoice'=請求書
        issued_at  TEXT NOT NULL,          -- 発行日 YYYY-MM-DD
        to_name    TEXT,                   -- 宛名
        keisho     TEXT,                   -- 敬称(様/御中)
        total      INTEGER,                -- 合計(税込)
        tax        INTEGER,                -- 内消費税
        lines_json TEXT,                   -- 明細 [{name,amount},...] のJSON
        created_at TEXT DEFAULT (datetime('now','localtime'))
    )""")
    # 領収書も履歴に残すために足した列(2026-09-05)。★見積書・請求書は残していたのに、
    # 一番残すべき領収書が残っていなかった(二重発行を確かめられない状態だった)。
    # 既存DBでもマイグレーション不要で動くように、無ければ足す。
    have = {r[1] for r in con.execute("PRAGMA table_info(issued_documents)")}
    for col, typ in (("slip_id", "INTEGER"),     # どの会計の領収書か
                     ("note", "TEXT"),           # 但し書き
                     ("issue_mode", "TEXT"),     # 発行方法(レシート / A4)
                     ("seq", "INTEGER"),         # その伝票で何回目の発行か(1=初回)
                     ("due_date", "TEXT")):      # 請求書のお支払期限(2026-12-02)
        if col not in have:
            # ★同時に2つの通信が走ると、両方とも「列が無い」と見て足しに行き、
            #   後の方が「duplicate column name」で落ちる(2026-11-29 動作確認で発生)。
            #   店内共有で2台が同時に開いた時にも起きる。ensure_schema と同じく、
            #   足せなかった時は黙って流す(欲しい列は結局そこにある)。
            try:
                con.execute(f"ALTER TABLE issued_documents ADD COLUMN {col} {typ}")
            except sqlite3.Error:
                pass


RECEIPT_DOC_TYPE = "領収書"


def receipt_doc_count(con, slip_id):
    """その伝票で領収書を何回発行したかを数える(0=まだ)。
    ★画面の覚えではなくDBで数える。ブラウザを閉じても、別のPCから出しても正しく数えられる。"""
    _ensure_documents_table(con)
    r = con.execute("SELECT COUNT(*) FROM issued_documents WHERE doc_type=? AND slip_id=?",
                    (RECEIPT_DOC_TYPE, str(slip_id))).fetchone()
    return int(r[0] or 0) if r else 0


def receipt_doc_history(con, slip_id):
    """その伝票の領収書の発行履歴(古い順)。発行画面に「発行済みです」と出すために使う。"""
    _ensure_documents_table(con)
    con.row_factory = sqlite3.Row
    return [{"seq": r["seq"], "issued_at": r["issued_at"], "to_name": r["to_name"],
             "note": r["note"], "issue_mode": r["issue_mode"], "total": r["total"],
             "created_at": r["created_at"]}
            for r in con.execute(
                "SELECT seq,issued_at,to_name,note,issue_mode,total,created_at "
                "FROM issued_documents WHERE doc_type=? AND slip_id=? ORDER BY id",
                (RECEIPT_DOC_TYPE, str(slip_id)))]


def save_receipt_doc(con, doc, mode=""):
    """領収書の発行を履歴に残す(★発行ボタンを押した時点で残す。店の指定 2026-09-05)。
    ★「出していないのに出したことになる」より「出したのに残らない」方が危険なため、
      A4のプレビューで印刷を取りやめた場合も残す(発行方法に「A4(押した)」と入る)。
      二重発行の確認が目的なので、疑わしいものは残す側に倒している。

    ★印字した明細も残す(2026-11-27)。それまで lines_json は "[]" で空だった。
      明細を画面で**書き換えられる**ようにしたので、残さないと「何と書いて渡したか」が
      後から確かめられない(高額の領収書では実際に聞かれる。店控と同じ内容が記録に
      残っている状態にしておく)。発行履歴の一覧からも中身が見える。"""
    _ensure_documents_table(con)
    seq = receipt_doc_count(con, doc.get("slip_id")) + 1
    # ★印字した時だけ残す。載せなかった明細まで記録すると「何を書いて渡したか」が
    #   かえって分からなくなる(紙は但し書き1行なのに履歴には明細がある、という食い違い)
    try:
        lines_json = json.dumps(
            [{"name": x.get("name"), "amount": int(x.get("amount") or 0),
              "tax_rate": x.get("tax_rate")} for x in (doc.get("lines") or [])],
            ensure_ascii=False) if doc.get("show_lines") else "[]"
    except (TypeError, ValueError):
        lines_json = "[]"
    cur = con.cursor()
    cur.execute("""INSERT INTO issued_documents
                   (doc_type,issued_at,to_name,keisho,total,tax,lines_json,
                    slip_id,note,issue_mode,seq)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (RECEIPT_DOC_TYPE, doc.get("issued_at") or datetime.date.today().isoformat(),
                 doc.get("to_name"), "様", int(doc.get("total") or 0), int(doc.get("tax") or 0),
                 lines_json, str(doc.get("slip_id")), doc.get("note"), mode or "", seq))
    con.commit()
    return {"id": cur.lastrowid, "seq": seq}


def save_document(con, p):
    """発行した見積書/請求書を履歴に保存する。"""
    _ensure_documents_table(con)
    lines = p.get("lines") or []
    cur = con.cursor()
    # ★請求書は「いつまでの約束で渡したか」も残す(2026-12-02)。入金をお願いする時の根拠。
    cur.execute("""INSERT INTO issued_documents(doc_type,issued_at,to_name,keisho,total,tax,lines_json,due_date)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (p.get("doc_type"), p.get("issued_at") or datetime.date.today().isoformat(),
                 p.get("to_name"), p.get("keisho"),
                 int(p.get("total") or 0), int(p.get("tax") or 0),
                 json.dumps(lines, ensure_ascii=False),
                 (p.get("due_date") or None)))
    con.commit()
    return {"id": cur.lastrowid}


def list_documents(con, limit=100):
    """発行履歴の一覧(新しい順)。明細も含めて返し、UIで呼び出し→編集できるようにする。"""
    _ensure_documents_table(con)
    con.row_factory = sqlite3.Row
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 100
    out = []
    # ★領収書も同じ表に入っている。伝票番号・何回目・発行方法も返す(2026-11-27)。
    #   画面は種別を「請求書 / それ以外=見積書」の**2択**で出しており、
    #   領収書が「見積書」と表示され、「呼び出す」で見積書として開けてしまっていた。
    #   種別を3つに分けて出せるよう、判別に要る列をここで渡す。
    for r in con.execute("""SELECT id,doc_type,issued_at,to_name,keisho,total,tax,lines_json,
                                   slip_id,note,issue_mode,seq,due_date
                            FROM issued_documents ORDER BY id DESC LIMIT ?""", (limit,)):
        try:
            lines = json.loads(r["lines_json"] or "[]")
        except (ValueError, TypeError):
            lines = []
        out.append({"id": r["id"], "doc_type": r["doc_type"], "issued_at": r["issued_at"],
                    "to_name": r["to_name"], "keisho": r["keisho"], "total": r["total"],
                    "tax": r["tax"], "lines": lines,
                    "slip_id": r["slip_id"], "note": r["note"],
                    "issue_mode": r["issue_mode"], "seq": r["seq"],
                    "due_date": r["due_date"]})
    return out


def set_product_image(con, product_key, image_file):
    """商品の写真ファイル名を更新する(B-7 撮影・登録)。実ファイルの保存はサーバー側で行う。"""
    pk = str(product_key or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    cur = con.execute("UPDATE products SET image_file=? WHERE product_key=?", (image_file, pk))
    con.commit()
    if cur.rowcount == 0:
        raise ValueError("対象の商品が見つかりません")
    return {"product_key": pk, "image_file": image_file}


def clear_product_image(con, product_key):
    """商品の写真を外す(間違って登録した写真を取り消す用)。商品自体は削除しない。
    直前まで紐づいていたファイル名を返すので、実ファイルの削除はapp.py側で行う。"""
    pk = str(product_key or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    row = con.execute("SELECT image_file FROM products WHERE product_key=?", (pk,)).fetchone()
    if not row:
        raise ValueError("対象の商品が見つかりません")
    old_file = row[0]
    con.execute("UPDATE products SET image_file=NULL WHERE product_key=?", (pk,))
    con.commit()
    return {"product_key": pk, "removed_file": old_file}


# ── 写真プール(まとめて撮影→後で商品に割り当て) ──
def add_photo_pool_entry(con, filename):
    """アップロード済みの1枚をプールに登録する(実ファイル保存はapp.py側)。"""
    con.execute("INSERT INTO photo_pool(filename, uploaded_at) VALUES (?,?)",
                (filename, datetime.datetime.now().isoformat(timespec="seconds")))
    con.commit()
    return con.execute("SELECT last_insert_rowid()").fetchone()[0]


def list_photo_pool(con):
    """未割当の写真プール一覧(古い=先に撮った順)。件数が多くなりやすいので撮影順消化を想定。"""
    return [{"id": r[0], "filename": r[1], "uploaded_at": r[2]}
            for r in con.execute("SELECT id, filename, uploaded_at FROM photo_pool ORDER BY id")]


def assign_photo_pool(con, pool_id, product_key):
    """プールの1枚を商品に割り当てる(商品のimage_fileに設定し、プールから外す)。"""
    row = con.execute("SELECT filename FROM photo_pool WHERE id=?", (pool_id,)).fetchone()
    if not row:
        raise ValueError("対象の写真が見つかりません(他の人が使用済みかもしれません)")
    fname = row[0]
    set_product_image(con, product_key, fname)
    con.execute("DELETE FROM photo_pool WHERE id=?", (pool_id,))
    con.commit()
    return {"product_key": str(product_key), "image_file": fname}


def delete_photo_pool_row(con, pool_id):
    """プールから1枚を除外する(使わない写真の整理用)。実ファイル削除はapp.py側で行う。"""
    row = con.execute("SELECT filename FROM photo_pool WHERE id=?", (pool_id,)).fetchone()
    if not row:
        raise ValueError("対象の写真が見つかりません")
    con.execute("DELETE FROM photo_pool WHERE id=?", (pool_id,))
    con.commit()
    return row[0]


# 汎用マスタの定義(「名前の一覧」型)。table/col は使用件数と改名時のデータ追随に使う。
# ※table/col はここの固定値のみ(ユーザー入力ではない)なのでSQL的に安全。
MASTERS = {
    "category":   {"label": "商品分類",   "table": "products",      "col": "category"},
    "brand":      {"label": "ブランド",   "table": "products",      "col": "brand"},
    "stone":      {"label": "石種",       "table": "products",      "col": "center_stone"},
    "metal":      {"label": "地金",       "table": "products",      "col": "metal",
                   "seed": ["Pt900", "Pt950", "K18", "K18YG", "K18WG",
                            "K18PG", "K24", "K14", "SV925"]},
    "district":   {"label": "地区",       "table": "customers",     "col": "district"},
    "location":   {"label": "保管場所",   "table": "products",      "col": "location"},
    "motive":     {"label": "購入動機",   "table": "sales_slips",   "col": "motive"},
    "pay_method": {"label": "支払方法",   "table": "sale_payments", "col": "method",
                   "seed": ["現金", "クレジット", "PayPay", "掛売", "分割"]},
    "rank":       {"label": "顧客ランク", "table": "customers",     "col": "rank",
                   "seed": ["SA", "A", "B", "C", "VIP"]},
}


def master_types():
    """管理できるマスタの一覧(マスタ管理TOPのプルダウン用)。"""
    return [{"type": k, "label": v["label"]} for k, v in MASTERS.items()]


def _master_cfg(mtype):
    cfg = MASTERS.get(mtype)
    if not cfg:
        raise ValueError("不明なマスタです")
    return cfg


def sync_master(con, mtype):
    """既存データ(＋seed)に登場する値をマスタに取り込む(未登録のみ)。
    table/col が無いマスタ(地金など)は seed のみ取り込む。"""
    cfg = _master_cfg(mtype)
    for nm in cfg.get("seed", []):
        con.execute("INSERT OR IGNORE INTO master_items(master_type,name) VALUES (?,?)", (mtype, nm))
    t, c = cfg.get("table"), cfg.get("col")
    if t and c:
        con.execute(f"""INSERT OR IGNORE INTO master_items(master_type,name)
                        SELECT ?, {c} FROM {t} WHERE {c} IS NOT NULL AND {c}<>'' GROUP BY {c}""", (mtype,))
    con.commit()


def list_master_items(con, mtype):
    """マスタの項目一覧＋各項目の使用件数(削除時の警告に使う)。
    table/col が無いマスタは使用件数を常に0で返す。"""
    cfg = _master_cfg(mtype)
    sync_master(con, mtype)
    t, c = cfg.get("table"), cfg.get("col")
    items = []
    for r in con.execute("SELECT name FROM master_items WHERE master_type=? ORDER BY name", (mtype,)):
        cnt = con.execute(f"SELECT COUNT(*) FROM {t} WHERE {c}=?", (r[0],)).fetchone()[0] if (t and c) else 0
        items.append({"name": r[0], "count": cnt})
    return {"type": mtype, "label": cfg["label"], "items": items}


def save_master_item(con, p):
    """マスタ項目の 追加/改名/削除。改名時は実データの該当列も追随して置換する
    (table/col が無いマスタはマスタ一覧のみ更新)。"""
    mtype = p.get("type")
    cfg = _master_cfg(mtype)
    action = p.get("action")
    name = str(p.get("name") or "").strip()
    t, c = cfg.get("table"), cfg.get("col")
    cur = con.cursor()
    if action == "add":
        if not name:
            raise ValueError("名称を入力してください")
        cur.execute("INSERT OR IGNORE INTO master_items(master_type,name) VALUES (?,?)", (mtype, name))
    elif action == "rename":
        new = str(p.get("new_name") or "").strip()
        if not name or not new:
            raise ValueError("名称を入力してください")
        if new != name:
            cur.execute("INSERT OR IGNORE INTO master_items(master_type,name) VALUES (?,?)", (mtype, new))
            cur.execute("DELETE FROM master_items WHERE master_type=? AND name=?", (mtype, name))
            if t and c:
                cur.execute(f"UPDATE {t} SET {c}=? WHERE {c}=?", (new, name))  # 実データも追随
    elif action == "delete":
        cur.execute("DELETE FROM master_items WHERE master_type=? AND name=?", (mtype, name))
        # ※実データの値は残す(表示はできる)。マスタのプルダウン候補から消えるだけ。
    else:
        raise ValueError("不明な操作です")
    con.commit()
    return {"ok": True, "type": mtype, "action": action}


def sync_staff_from_names(con):
    """記録に登場する担当者名で staff テーブルに無いものを取り込む(コードは自動採番)。
    取込済みのstaffがある場合は既存を尊重し、名前が未登録のものだけ足す。"""
    existing = {r[0] for r in con.execute("SELECT name FROM staff")}
    row = con.execute("SELECT MAX(CAST(staff_code AS INTEGER)) FROM staff WHERE staff_code GLOB '[0-9]*'").fetchone()
    nxt = (row[0] or 0) + 1
    for r in con.execute("SELECT DISTINCT staff_name FROM customers WHERE staff_name IS NOT NULL AND staff_name<>''"):
        nm = r[0]
        if nm and nm not in existing:
            con.execute("INSERT OR IGNORE INTO staff(staff_code,name,active) VALUES (?,?,1)", (str(nxt), nm))
            existing.add(nm)
            nxt += 1
    con.commit()


# 担当者が実データで紐づく場所(名前で照合)。使用件数=削除時の警告に使う。
STAFF_USAGE = [("customers", "staff_name"), ("sales_slips", "staff_name"),
               ("approach_history", "staff_name"), ("prescriptions", "handler"),
               ("repairs", "staff_name")]


def _staff_usage_map(con):
    """担当者名→使用件数(5テーブル合算)。GROUP BYで一括集計して高速化。"""
    usage = {}
    for t, c in STAFF_USAGE:
        try:
            for r in con.execute(f"SELECT {c}, COUNT(*) FROM {t} WHERE {c} IS NOT NULL AND {c}<>'' GROUP BY {c}"):
                usage[r[0]] = usage.get(r[0], 0) + r[1]
        except sqlite3.Error:
            pass
    return usage


def list_staff(con):
    """担当者マスタ一覧。code/name/active＋使用件数(顧客/売上/アプローチ/処方箋/修理の合算)。
    並び順はデフォルトで番号(staff_code)の昇順。"""
    sync_staff_from_names(con)
    umap = _staff_usage_map(con)
    con.row_factory = sqlite3.Row
    return [{"code": r["staff_code"], "name": r["name"], "active": bool(r["active"]),
             "register": bool(r["is_register"]), "count": umap.get(r["name"], 0)}
            for r in con.execute(
                "SELECT staff_code,name,active,COALESCE(is_register,0) is_register "
                "FROM staff ORDER BY CAST(staff_code AS INTEGER)")]


def save_staff(con, p):
    """担当者の 追加(code空)/更新(name・active)/削除(action=delete)。"""
    code = str(p.get("code") or "").strip()
    name = str(p.get("name") or "").strip()
    active = 1 if p.get("active", 1) else 0
    cur = con.cursor()
    if p.get("action") == "delete":
        if not code:
            raise ValueError("担当者が指定されていません")
        cur.execute("DELETE FROM staff WHERE staff_code=?", (code,))
        con.commit()
        return {"deleted": code}
    if p.get("action") == "cleanup":  # ゴミ担当(旧タグ)の一括整理
        return purge_junk_staff(con)
    # register(レジ会計担当としてワンタップバーに出すか)。payloadに含まれる時だけ更新
    has_reg = "register" in p
    register = 1 if p.get("register") else 0
    if not code:  # 新規
        if not name:
            raise ValueError("担当者名を入力してください")
        row = con.execute("SELECT MAX(CAST(staff_code AS INTEGER)) FROM staff WHERE staff_code GLOB '[0-9]*'").fetchone()
        code = str((row[0] or 0) + 1)
        reg_new = register if has_reg else 0  # 手動追加も既定はレジ表示OFF(必要な人だけON)
        cur.execute("INSERT INTO staff(staff_code,name,active,is_register) VALUES (?,?,?,?)",
                    (code, name, active, reg_new))
    else:  # 更新
        if name:
            cur.execute("UPDATE staff SET name=?, active=? WHERE staff_code=?", (name, active, code))
        else:
            cur.execute("UPDATE staff SET active=? WHERE staff_code=?", (active, code))
        if has_reg:
            cur.execute("UPDATE staff SET is_register=? WHERE staff_code=?", (register, code))
    con.commit()
    return {"code": code, "name": name, "active": bool(active)}


def list_junk_staff(con):
    """ゴミ担当(旧タグらしき担当者)を一覧。整理プレビュー用。使用件数と処理予定を付ける。"""
    umap = _staff_usage_map(con)
    con.row_factory = sqlite3.Row
    out = []
    for r in con.execute("SELECT staff_code,name,active FROM staff ORDER BY name"):
        if _is_junk_staff_name(r["name"]):
            cnt = umap.get(r["name"], 0)
            out.append({"code": r["staff_code"], "name": r["name"], "count": cnt,
                        # 使用0件は削除、使用ありは停止(データ参照を壊さない)
                        "plan": "delete" if cnt == 0 else "deactivate"})
    return out


def purge_junk_staff(con):
    """ゴミ担当(旧タグ)を一括整理。使用0件は削除、使用ありは停止＋レジ非表示にする
    (実データの担当者名は残るので過去伝票の参照は壊れない)。件数を返す。"""
    junk = list_junk_staff(con)
    cur = con.cursor()
    deleted, deactivated = [], []
    for s in junk:
        if s["plan"] == "delete":
            cur.execute("DELETE FROM staff WHERE staff_code=?", (s["code"],))
            deleted.append(s["name"])
        else:
            cur.execute("UPDATE staff SET active=0, is_register=0 WHERE staff_code=?", (s["code"],))
            deactivated.append(s["name"])
    con.commit()
    return {"deleted": deleted, "deactivated": deactivated,
            "count": len(deleted) + len(deactivated)}


def sample_in_stock_key(con):
    """会計デモ用に、在庫状態の商品を1つ選んでその product_key を返す。"""
    row = con.execute("SELECT product_key FROM products WHERE state='在庫' AND name IS NOT NULL LIMIT 1").fetchone()
    return row[0] if row else None


CUSTOMER_FIELDS = ("name", "kana", "gender", "birthday", "wedding_day", "tel", "tel2",
                   "email", "postal", "address", "address2", "rank", "district", "dm_ok",
                   "staff_name", "ring_size", "pierce", "note", "exclude_stats",
                   "is_family_rep")


def upsert_customer(con, payload):
    """顧客の新規登録/編集。customer_id が空なら採番して新規、あれば更新。"""
    cur = con.cursor()
    cid = str(payload.get("customer_id") or "").strip()
    vals = {k: (payload.get(k) or None) for k in CUSTOMER_FIELDS}
    vals["exclude_stats"] = 1 if payload.get("exclude_stats") else 0  # NULLでなく0/1で保持(集計除外の判定用)
    is_new = not cid
    if is_new:
        row = con.execute("SELECT MAX(CAST(customer_id AS INTEGER)) FROM customers").fetchone()
        cid = str((row[0] or 0) + 1)
        cols = ["customer_id"] + list(CUSTOMER_FIELDS) + ["store_code", "registered_at"]
        ph = ",".join("?" * len(cols))
        cur.execute(f"INSERT INTO customers({','.join(cols)}) VALUES ({ph})",
                    [cid] + [vals[k] for k in CUSTOMER_FIELDS] + ["01", None])
    else:
        setclause = ",".join(f"{k}=?" for k in CUSTOMER_FIELDS)
        cur.execute(f"UPDATE customers SET {setclause} WHERE customer_id=?",
                    [vals[k] for k in CUSTOMER_FIELDS] + [cid])
    con.commit()
    return {"customer_id": cid, "new": is_new}


# 顧客に紐づくテーブル(重複マージで付け替える対象)。列を増やしたらここも直すこと。
# ★漏らすと「マージしたのに履歴が消えた」事故になるため、schema.sql の customer_id 参照を
#   全て洗い出して列挙している(2026-08-01 時点で全12参照)。
CUSTOMER_LINKED_TABLES = ("sales_slips", "receivables", "receivable_entries",
                          "point_transactions", "approach_history", "prescriptions",
                          "repairs", "customer_memos", "customer_families")


def _digits(s):
    """数字だけを取り出す。★全角の数字(０９０…)も拾う(2026-09-02)。
    以前は半角だけを見ていたため、全角で入っている電話番号が「数字なし」になり、
    重複チェックの対象から外れていた。宝飾ナビから引き継いだデータには
    全角で入力された番号が混じり得るので、幅をそろえてから取り出す。"""
    return re.sub(r"[^0-9]", "", unicodedata.normalize("NFKC", str(s or "")))


def _last_purchase(con, cid):
    """最終購入日(customers に列が無いため売上から求める)。"""
    r = con.execute("""SELECT MAX(s.sold_at) FROM sales_slips s
                       WHERE s.customer_id=? AND COALESCE(s.voided,0)=0""", (cid,)).fetchone()
    return r[0] if r else None


def find_duplicate_customers(con, limit=200):
    """重複の疑いがある顧客を探す。判定は次の2通り(強い順)。

      tel  … 電話番号(数字だけにして比較)が一致。最も確実
      name … 氏名+カナ(記号・空白を除いて比較)が一致。同姓同名の別人もあるため要確認

    ★自動では統合しない。同じ電話番号のご家族など「重複でない」ケースがあるため、
      必ず画面で中身を見比べてから統合する運用にする。
    """
    con.row_factory = sqlite3.Row
    # 累計購入額・最終購入日は customers に列が無く売上から集計する設計のため、ここで算出する
    rows = con.execute("""SELECT c.customer_id, c.name, c.kana, c.tel, c.tel2, c.address, c.birthday,
                                 COALESCE(t.total,0) total_amount, t.last_at last_purchase_at
                          FROM customers c
                          LEFT JOIN (SELECT s.customer_id cid, SUM(l.amount) total, MAX(s.sold_at) last_at
                                     FROM sales_slips s JOIN sale_lines l ON l.slip_id = s.slip_id
                                     WHERE COALESCE(s.voided,0)=0 AND COALESCE(l.voided,0)=0
                                     GROUP BY s.customer_id) t ON t.cid = c.customer_id
                          WHERE COALESCE(c.is_test,0)=0""").fetchall()
    # 判定(2026-08-13 厳格化): 「電話だけ一致」は同居家族を、「氏名だけ一致」は同姓同名を
    # 大量に拾い、一覧が使い物にならなかった(実テストで数百組)。重複と呼べるのは
    #   nametel  … 氏名+電話番号の両方が一致(ダミー電話は _tel_key が除外)
    #   namebirth… 氏名+生年月日の両方が一致(電話が未登録の古い顧客向けの控え)
    by_tel, by_name = {}, {}   # 変数名は流用: by_tel=氏名+電話 / by_name=氏名+生年月日
    for r in rows:
        nk = normjp(str(r["name"] or ""))
        if not nk:
            continue
        for t in (r["tel"], r["tel2"]):
            tk = _tel_key(t)
            if tk:
                by_tel.setdefault(nk + "|" + tk, []).append(r)
        bd = str(r["birthday"] or "").strip()
        if bd:
            by_name.setdefault(nk + "|" + bd, []).append(r)

    def pack(r):
        return {"customer_id": r["customer_id"], "name": r["name"], "kana": r["kana"],
                "tel": r["tel"], "tel2": r["tel2"], "address": r["address"],
                "birthday": r["birthday"], "total": int(r["total_amount"] or 0),
                "last": r["last_purchase_at"]}

    groups, seen = [], set()
    for kind, table in (("nametel", by_tel), ("namebirth", by_name)):
        for key, members in table.items():
            if len(members) < 2:
                continue
            ids = tuple(sorted(m["customer_id"] for m in members))
            if ids in seen:
                continue
            seen.add(ids)
            groups.append({"kind": kind, "key": key,
                           "members": [pack(m) for m in members]})
    groups.sort(key=lambda g: (0 if g["kind"] == "nametel" else 1, -len(g["members"])))
    return {"groups": groups[:limit], "total": len(groups)}


def customer_merge_preview(con, keep_id, merge_id):
    """統合前の確認用データ。2件の顧客情報と「何がどれだけ移るか」を返す。
    ★実行はしない(画面で中身を見比べてもらうための材料)。"""
    keep_id, merge_id = str(keep_id or "").strip(), str(merge_id or "").strip()
    if not keep_id or not merge_id:
        raise ValueError("統合する顧客が指定されていません")
    if keep_id == merge_id:
        raise ValueError("同じ顧客は統合できません")
    con.row_factory = sqlite3.Row
    out = {"keep_id": keep_id, "merge_id": merge_id, "customers": {}, "moves": {}}
    for cid in (keep_id, merge_id):
        r = con.execute("SELECT * FROM customers WHERE customer_id=?", (cid,)).fetchone()
        if not r:
            raise ValueError(f"顧客({cid})が見つかりません")
        bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
        d = {k: r[k] for k in r.keys()}
        d["points"] = int(bal[0] or 0) if bal else 0
        # 累計購入額・最終購入日は売上から集計(customers には列が無い)
        t = con.execute("""SELECT COALESCE(SUM(l.amount),0), MAX(s.sold_at)
                           FROM sales_slips s JOIN sale_lines l ON l.slip_id = s.slip_id
                           WHERE s.customer_id=? AND COALESCE(s.voided,0)=0
                             AND COALESCE(l.voided,0)=0""", (cid,)).fetchone()
        d["total_amount"] = int(t[0] or 0)
        d["last_purchase_at"] = t[1]
        d["sales_count"] = con.execute(
            "SELECT COUNT(*) FROM sales_slips WHERE customer_id=? AND COALESCE(voided,0)=0", (cid,)).fetchone()[0]
        d["receivable_balance"] = con.execute(
            "SELECT COALESCE(SUM(balance),0) FROM receivables WHERE customer_id=?", (cid,)).fetchone()[0]
        d["repairs"] = con.execute("SELECT COUNT(*) FROM repairs WHERE customer_id=?", (cid,)).fetchone()[0]
        d["prescriptions"] = con.execute(
            "SELECT COUNT(*) FROM prescriptions WHERE customer_id=?", (cid,)).fetchone()[0]
        out["customers"][cid] = d
    # 移動する件数(統合される側)
    for t in CUSTOMER_LINKED_TABLES:
        try:
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE customer_id=?", (merge_id,)).fetchone()[0]
        except sqlite3.Error:
            n = 0
        if n:
            out["moves"][t] = n
    out["moves_points"] = out["customers"][merge_id]["points"]
    return out


def merge_customers(con, keep_id, merge_id, operator=None):
    """重複顧客を統合する。merge_id の履歴を全て keep_id へ付け替え、merge_id を削除する。

    ★取り消せない操作なので、呼び出し側は必ず customer_merge_preview で
      中身を確認してから実行すること。
    ポイント残高は合算する(どちらのポイントも失わせない)。統合の記録は
    ポイント履歴と統合される側の顧客名を残した形で customer_memos に残す。
    """
    prev = customer_merge_preview(con, keep_id, merge_id)   # 存在チェックも兼ねる
    keep_id, merge_id = prev["keep_id"], prev["merge_id"]
    keep_name = prev["customers"][keep_id].get("name") or keep_id
    merge_name = prev["customers"][merge_id].get("name") or merge_id
    moved = {}
    with write_lock(con):
        for t in CUSTOMER_LINKED_TABLES:
            try:
                cur = con.execute(f"UPDATE {t} SET customer_id=? WHERE customer_id=?", (keep_id, merge_id))
                if cur.rowcount:
                    moved[t] = cur.rowcount
            except sqlite3.Error:
                pass
        # 家族リンクの相手側も付け替える(自分自身が家族になる行は消す)
        try:
            con.execute("UPDATE customer_families SET linked_customer_id=? WHERE linked_customer_id=?",
                        (keep_id, merge_id))
            con.execute("DELETE FROM customer_families WHERE customer_id=linked_customer_id")
        except sqlite3.Error:
            pass
        # ポイント残高は合算(統合される側の残高を足す)
        add = int(prev["customers"][merge_id]["points"] or 0)
        keep_bal = int(prev["customers"][keep_id]["points"] or 0)
        newbal = keep_bal + add
        today = datetime.date.today().isoformat()
        if add:
            con.execute("""INSERT INTO point_transactions
                             (customer_id,tx_type,points,add_points,balance,product_name,occurred_at)
                           VALUES (?,?,?,?,?,?,?)""",
                        (keep_id, "統合", add, add, newbal,
                         f"顧客統合: {merge_name}({merge_id})から移管", today))
        con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                       ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                         updated_at=excluded.updated_at""", (keep_id, newbal, today))
        con.execute("DELETE FROM point_balances WHERE customer_id=?", (merge_id,))
        # 統合の記録を残す(誰がいつ統合したか。元の顧客IDと氏名も残す)
        try:
            con.execute("""INSERT INTO customer_memos(customer_id, body, updated_at)
                           VALUES (?,?,?)""",
                        (keep_id,
                         f"[顧客統合 {today}] {merge_name}(ID {merge_id})を統合しました"
                         f"(操作: {operator or '不明'})。移動: "
                         + "・".join(f"{k} {v}件" for k, v in moved.items()) or "なし",
                         today))
        except sqlite3.Error:
            pass
        con.execute("DELETE FROM customers WHERE customer_id=?", (merge_id,))
    return {"ok": True, "keep_id": keep_id, "merge_id": merge_id,
            "keep_name": keep_name, "merge_name": merge_name,
            "moved": moved, "points_added": add, "point_balance": newbal}


TEL_MIN_DIGITS = 6   # これ未満は電話番号とみなさない(内線・入力途中を拾わないため)


def _tel_key(t):
    """電話番号を比較用に正規化する。短すぎる番号と「ダミー番号」は None(判定に使わない)。

    実データには 1111111111 / 1111-11-1111 のような穴埋めの番号が大量にあり、
    これを「同じ電話」と数えると無関係な顧客同士が重複扱いになる(2026-08-13 テストで発覚)。
    数字の種類が2種類以下の番号はダミーとみなす。

    ★2026-09-02 修正: 下限を9桁から**6桁**に下げた。店では市外局番を書かない
    「32-0688」のような書き方が普通で、数字にすると6桁しかない。9桁の条件だと
    **その顧客は全員「電話なし」扱いになり、重複チェックが一度も働かなかった**
    (実際に同じ人が二重登録された)。ダミーの判定は「数字の種類が2種類以下」で
    足りるので、桁数で弾く必要はない(000000・111111 はそちらで除外される)。
    ※この関数を使う判定は**いずれも「氏名と電話の両方が一致」**を条件にしているため、
      桁数を下げても無関係な人が重複扱いになることはない。
    """
    d = _digits(t)
    if len(d) < TEL_MIN_DIGITS or len(set(d)) <= 2:
        return None
    return d


def check_customer_duplicate(con, tel=None, name=None, kana=None, exclude_id=None):
    """登録前の重複チェック(2026-08-13 判定を厳格化)。
    「電話だけ一致」は同居のご家族、「氏名だけ一致」は同姓同名の別人を大量に拾って
    警告が意味を失うため、**氏名と電話番号の両方が一致した時だけ**警告する。
    ★登録は止めない(それでも別人のケースはあり得るため)。"""
    con.row_factory = sqlite3.Row
    hits = []
    ex = str(exclude_id or "")
    nk = normjp(str(name or ""))
    tk = _tel_key(tel)
    if nk and tk:
        for r in con.execute("""SELECT customer_id, name, kana, tel, tel2, address
                                FROM customers WHERE COALESCE(is_test,0)=0"""):
            if r["customer_id"] == ex:
                continue
            if normjp(str(r["name"] or "")) == nk and tk in (_tel_key(r["tel"]), _tel_key(r["tel2"])):
                hits.append({"customer_id": r["customer_id"], "name": r["name"], "kana": r["kana"],
                             "tel": r["tel"], "address": r["address"],
                             "last": _last_purchase(con, r["customer_id"]),
                             "why": "氏名と電話番号が同じ"})
    return {"hits": hits[:10]}


RELATION_FALLBACK = "家族"


def reverse_relation(relation, my_gender=None):
    """自分(A)から見た相手(B)の続柄 → 相手(B)から見た自分(A)の続柄を返す。

    家族関係は双方向で1つの事実なので、A側に登録したらB側にも行を作る。その時
    B側の続柄を機械的に決められる範囲だけ埋め、決められない分は「家族」にする。
      夫 ⇄ 妻                    … 確実に決まる
      長男・次男・長女・次女 → 父/母 … A の性別で決まる(性別が未入力なら決まらない)
      父・母 → 何番目の子か       … データからは決めようがないので「家族」
    決められない時に NULL ではなく「家族」を返すのは、NULLだと画面表示が「ー」になり
    未入力なのか壊れているのか区別できないため(2026-08-13の不具合)。
    ★画面側の reverseRelation()(tokiwa-ui.html)と対で持っている。片方だけ直さないこと。
    """
    r = str(relation or "").strip()
    if r == "夫":
        return "妻"
    if r == "妻":
        return "夫"
    if r in ("長男", "次男", "長女", "次女", "子", "息子", "娘"):
        g = str(my_gender or "").strip()
        if g.startswith("男"):
            return "父"
        if g.startswith("女"):
            return "母"
    return RELATION_FALLBACK


def add_family(con, p):
    """家族を追加する。
    A(自由入力): {customer_id, name, relation, gender, birthday}
    B(登録済み顧客とリンク): {customer_id, linked_customer_id, relation, reverse_relation} を渡すと、
      相手顧客の氏名等をコピーして双方向に登録(相手側にも本人を家族として追加)。
      reverse_relation(相手から見た本人の続柄)は画面で指定できる。省略時は
      reverse_relation() で機械的に裏返す。
    """
    cid = str(p.get("customer_id") or "").strip()
    if not cid:
        raise ValueError("顧客が指定されていません")
    cur = con.cursor()
    new_id = None
    linked = str(p.get("linked_customer_id") or "").strip() or None
    if linked:
        # B: 相手顧客の情報を取得
        row = con.execute("SELECT name,gender,birthday FROM customers WHERE customer_id=?", (linked,)).fetchone()
        if not row:
            raise ValueError("リンク先の顧客が見つかりません")
        if linked == cid:
            raise ValueError("自分自身は家族に登録できません")
        me = con.execute("SELECT name,gender,birthday FROM customers WHERE customer_id=?", (cid,)).fetchone()
        rel = p.get("relation") or None
        # 相手側の続柄: 画面で選ばれていればそれを使い、無ければ機械的に裏返す
        rrel = str(p.get("reverse_relation") or "").strip() or reverse_relation(rel, me[1] if me else None)
        # 既に同じリンクがあれば重複させない(続柄は画面の指定で上書きする)
        dup = con.execute("SELECT id FROM customer_families WHERE customer_id=? AND linked_customer_id=?",
                          (cid, linked)).fetchone()
        if dup:
            new_id = dup[0]
            cur.execute("UPDATE customer_families SET relation=? WHERE id=?", (rel, new_id))
        else:
            cur.execute("""INSERT INTO customer_families(customer_id,name,relation,gender,birthday,linked_customer_id)
                           VALUES (?,?,?,?,?,?)""",
                        (cid, row[0], rel, row[1], row[2], linked))
            new_id = cur.lastrowid
        # 双方向: 相手側にも本人を家族として登録する。
        # dupの場合もここを通す: 片側だけ削除された後の登録し直しで、欠けた側を修復するため。
        rev = con.execute("SELECT id FROM customer_families WHERE customer_id=? AND linked_customer_id=?",
                          (linked, cid)).fetchone()
        if rev:
            reverse_id = rev[0]
            cur.execute("UPDATE customer_families SET relation=? WHERE id=?", (rrel, reverse_id))
        elif me:
            cur.execute("""INSERT INTO customer_families(customer_id,name,relation,gender,birthday,linked_customer_id)
                           VALUES (?,?,?,?,?,?)""", (linked, me[0], rrel, me[1], me[2], cid))
            reverse_id = cur.lastrowid
        else:
            reverse_id = None
    else:
        # A: 自由入力
        if not p.get("name"):
            raise ValueError("家族の氏名を入力してください")
        cur.execute("""INSERT INTO customer_families(customer_id,name,relation,gender,birthday,linked_customer_id)
                       VALUES (?,?,?,?,?,?)""",
                    (cid, p.get("name"), p.get("relation"), p.get("gender"), p.get("birthday"), None))
        new_id = cur.lastrowid
        reverse_id = None
    con.commit()
    # reverse_id / reverse_relation: 相手側の行のidと続柄(画面が相手側の表示を更新するために返す)
    return {"customer_id": cid, "ok": True, "id": new_id,
            "reverse_id": reverse_id, "reverse_relation": rrel if linked else None}


def update_family(con, p):
    """家族1件を修正する。リンク(B)行は続柄のみ変更(氏名等は相手顧客に追随)。自由入力(A)行は全項目。
    リンク行は**相手側の対の行の続柄も一緒に直す**(2026-08-17)。片側だけ直せると
    「Aでは妻なのにBでは家族のまま」というズレが残り、どちらが正しいか分からなくなるため。
    reverse_relation の指定が無ければ reverse_relation() で機械的に裏返す。"""
    fid = p.get("id")
    if not fid:
        raise ValueError("対象の家族が指定されていません")
    row = con.execute("SELECT customer_id, linked_customer_id FROM customer_families WHERE id=?", (fid,)).fetchone()
    if not row:
        raise ValueError("対象の家族が見つかりません")
    relation = p.get("relation") or None
    reverse_id = None
    rrel = None
    if row[1]:  # リンク(B)
        con.execute("UPDATE customer_families SET relation=? WHERE id=?", (relation, fid))
        rev = con.execute("""SELECT id FROM customer_families
                             WHERE customer_id=? AND linked_customer_id=?""", (row[1], row[0])).fetchone()
        if rev:
            rrel = str(p.get("reverse_relation") or "").strip()
            if not rrel:
                g = con.execute("SELECT gender FROM customers WHERE customer_id=?", (row[0],)).fetchone()
                rrel = reverse_relation(relation, g[0] if g else None)
            con.execute("UPDATE customer_families SET relation=? WHERE id=?", (rrel, rev[0]))
            reverse_id = rev[0]
    else:       # 自由入力(A)
        name = (p.get("name") or "").strip()
        if not name:
            raise ValueError("家族の氏名を入力してください")
        con.execute("UPDATE customer_families SET name=?, relation=?, gender=?, birthday=? WHERE id=?",
                    (name, relation, p.get("gender") or None, p.get("birthday") or None, fid))
    con.commit()
    return {"id": fid, "customer_id": row[0], "linked": row[1],
            "reverse_id": reverse_id, "reverse_relation": rrel}


def delete_family(con, family_id):
    """家族1件を削除する。リンク行(B方式)の場合は**相手側の対の行も一緒に削除**する。
    (2026-08-13 変更。片側だけ消すと「Aから消したのにB側にAが残る」という
     非対称な状態になり、テストで混乱を招いたため。家族関係は双方向で1つの事実)"""
    if not family_id:
        raise ValueError("対象の家族が指定されていません")
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT customer_id, linked_customer_id FROM customer_families WHERE id=?",
                      (family_id,)).fetchone()
    if not row:
        raise ValueError("対象の家族が見つかりません")
    con.execute("DELETE FROM customer_families WHERE id=?", (family_id,))
    reverse_deleted = None
    if row["linked_customer_id"]:
        rev = con.execute("""SELECT id FROM customer_families
                             WHERE customer_id=? AND linked_customer_id=?""",
                          (row["linked_customer_id"], row["customer_id"])).fetchone()
        if rev:
            con.execute("DELETE FROM customer_families WHERE id=?", (rev["id"],))
            reverse_deleted = rev["id"]
    con.commit()
    return {"deleted": family_id, "customer_id": row["customer_id"],
            "linked_customer_id": row["linked_customer_id"], "reverse_deleted": reverse_deleted}


PRODUCT_FIELDS = ("product_no", "name", "category", "brand", "metal", "supplier", "cost_price",
                  "list_price", "location", "center_stone", "center_carat",
                  "color", "clarity", "cut", "cert_no", "info", "fucho",
                  "maker_no", "tag_name", "ring_fingers", "ring_size", "tax_rate",
                  "purchase_slip_no", "purchase_slip_date")

# 符丁(下代を隠す店内符牒)。数字→カナ「エビスアキナイカミ」対応表。
_FUCHO_DIGITS = {"1": "ｴ", "2": "ﾋ", "3": "ｽ", "4": "ｱ", "5": "ｷ",
                 "6": "ﾅ", "7": "ｲ", "8": "ｶ", "9": "ﾐ", "0": "ｹ"}


def fucho_encode(cost_price, head=""):
    """下代(cost_price)の【上3桁】を『エビスアキナイカミ』で符牒化し、頭にメーカー符丁文字(head)を付ける。
    head は仕入先マスタに登録した符丁カナ(supplier_fucho_head で取得)。漢字名対策として
    仕入先名そのものではなく登録済みのカナを使う。
    同じ数字が連続したら 先頭1文字＋「ﾀ」1つ にまとめる(2連でも3連以上でも ﾀ は1つ)。
    例: head='ｳ'・下代30800(上3桁=308) → ｳｽｹｶ / 下代12200(上3桁=122) → ｳｴﾋﾀ。cost が無ければ ''。"""
    digits = "".join(ch for ch in str(cost_price or "") if ch.isdigit())[:3]  # 下代の上3桁のみ
    if not digits:
        return ""
    out = []
    i = 0
    while i < len(digits):
        d = digits[i]
        out.append(_FUCHO_DIGITS.get(d, ""))
        j = i + 1
        while j < len(digits) and digits[j] == d:
            j += 1
        if j - i >= 2:
            out.append("ﾀ")  # 連続はまとめて ﾀ 1つ
        i = j
    return str(head or "") + "".join(out)


def add_products(con, payload):
    """商品(仕入)の登録。個数(qty)を指定すると、その数だけ同じ内容で作る(2026-09-02)。

    ★同じお菓子を10個仕入れるようなケース用。トキワは「1商品=1点」で在庫を数えるので、
      数量の列は持たせず**行を10本作る**(棚卸し・在庫一覧・レジの数え方を変えないため)。
    ★商品番号を手で指定した場合は個数1だけ。番号が重複してしまうため。
    戻り: {"count": 作った数, "first_no":, "last_no":, "products": [add_product と同じ形, ...]}
    """
    try:
        qty = int(str(payload.get("qty") or 1).strip() or 1)
    except (TypeError, ValueError):
        raise ValueError("個数は数字で入力してください")
    if qty < 1 or qty > 100:
        raise ValueError("個数は1〜100で入力してください")
    if qty > 1 and str(payload.get("product_no") or "").strip():
        raise ValueError("商品番号を指定した場合、個数は1だけです"
                         "(同じ番号の商品が増えてしまうため。空欄にすると自動採番で連番になります)")
    out = [add_product(con, payload) for _ in range(qty)]
    return {"count": len(out), "first_no": out[0]["product_no"], "last_no": out[-1]["product_no"],
            "products": out}


def add_product(con, payload):
    """商品(仕入)の新規登録。product_no 空なら自動採番。state は '在庫'。"""
    cur = con.cursor()
    vals = {k: (payload.get(k) or None) for k in PRODUCT_FIELDS}
    # 消費税率。既定は10%。8%(軽減税率)を選べる(飲食料品など)
    vals["tax_rate"] = taxes.normalize_rate(payload.get("tax_rate"))
    name = (vals["name"] or "").strip()
    if not name:
        raise ValueError("商品名は必須です")
    row = con.execute("SELECT MAX(CAST(product_key AS INTEGER)) FROM products").fetchone()
    key = str((row[0] or 0) + 1)
    pno = str(vals["product_no"] or "").strip()
    if not pno:
        # 自動採番は店の5桁系列(22XXX)の続き。6桁以上(別系列)・9桁(過去メガネ)・
        # "*"等のプレースホルダ番号は基準から除外する(それらに引っ張られて桁が増えるのを防ぐ)。
        row = con.execute(
            "SELECT MAX(CAST(product_no AS INTEGER)) FROM products "
            "WHERE product_no GLOB '[0-9]*' AND LENGTH(product_no)<=5").fetchone()
        pno = str((row[0] or 0) + 1).zfill(5)
    vals["product_no"] = pno
    for k in ("cost_price", "list_price"):
        if vals[k] is not None:
            try:
                vals[k] = int(str(vals[k]).replace(",", ""))
            except ValueError:
                raise ValueError("価格は数字で入力してください")
    if not str(vals.get("fucho") or "").strip():  # 符丁が空なら下代＋仕入先から自動生成
        vals["fucho"] = fucho_encode(vals.get("cost_price"), supplier_fucho_head(con, vals.get("supplier"))) or None
    is_glasses = 1 if ("メガネ" in (vals["category"] or "") or "メガネ" in name) else 0
    cols = ["product_key"] + list(PRODUCT_FIELDS) + ["state", "is_glasses", "registered_at"]
    cur.execute(
        f"INSERT INTO products({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
        [key] + [vals[k] for k in PRODUCT_FIELDS]
        + ["在庫", is_glasses, payload.get("registered_at") or None])
    con.commit()
    stone = vals["center_stone"] or ""
    if stone and vals["center_carat"]:
        stone += f' {vals["center_carat"]}ct'
    return {"product_key": key, "product_no": pno,
            "row": [pno, name, vals["category"], vals["list_price"], "在庫",
                    vals["location"], stone or None]}


def add_consignment(con, payload):
    """受託品(催事等でメーカーの品をその場でレジに通すため)を1件作成する。
    Phase 1(A方式): メーカー(仕入先)と金額だけで即作成。原価は納品書が届くまで未確定(NULL)、
    state='受託'・is_consignment=1。会計するとほかの商品と同じく 売上 になる。品名は任意(既定 受託品)。
    後日、メーカーの納品書で原価・正式品番を入れて精算するのは Phase 2。"""
    cur = con.cursor()
    supplier = str(payload.get("supplier") or "").strip()
    if not supplier:
        raise ValueError("メーカー(仕入先)を選んでください")
    name = str(payload.get("name") or "").strip() or "受託品"
    try:
        amount = int(str(payload.get("amount") or 0).replace(",", ""))
    except ValueError:
        raise ValueError("金額は数字で入力してください")
    row = con.execute("SELECT MAX(CAST(product_key AS INTEGER)) FROM products").fetchone()
    key = str((row[0] or 0) + 1)
    pno = "受託" + key  # 内部キーは常にユニーク。見える番号も受託と分かる形にする
    is_glasses = 1 if GLASS_PAT.search(name) else 0
    cur.execute("""INSERT INTO products(product_key,product_no,name,supplier,list_price,state,
                                        is_consignment,is_glasses,registered_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (key, pno, name, supplier, amount, "受託", 1, is_glasses,
                 datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    con.commit()
    return {"product_key": key, "product_no": pno, "name": name,
            "amount": amount, "supplier": supplier}


def consignment_list(con):
    """受託品(is_consignment=1)の一覧。後日精算(納品書で原価入力)用。
    未精算(原価未確定)を先頭に、メーカー別・新しい順。売れた日も付ける。"""
    con.row_factory = sqlite3.Row
    rows = []
    for r in con.execute("""
        SELECT p.product_key, p.name, p.supplier, p.list_price, p.cost_price,
               COALESCE(p.consign_settled,0) settled, p.state,
               (SELECT MAX(s.sold_at) FROM sale_lines l JOIN sales_slips s ON s.slip_id=l.slip_id
                WHERE l.product_key=p.product_key AND COALESCE(l.voided,0)=0) sold_at
        FROM products p
        WHERE COALESCE(p.is_consignment,0)=1
        ORDER BY settled ASC, p.supplier, CAST(p.product_key AS INTEGER) DESC"""):
        rows.append({"product_key": r["product_key"], "name": r["name"], "supplier": r["supplier"],
                     "list_price": r["list_price"], "cost_price": r["cost_price"],
                     "settled": r["settled"], "state": r["state"], "sold_at": r["sold_at"]})
    return {"rows": rows}


def consignment_to_stock(con, p, operator=None):
    """受託品(メーカーの預かり品)を買い取って、自店の在庫にする(2026-10-01 店の指定)。

    納品書が来て正式に仕入れた受託品を、普通の在庫品と同じ扱いにするための操作。
    これが無いと、仕入登録で**同じ品をもう1件作る**ことになり、台帳に2つ並んで
    棚卸しが必ず合わなくなる。

    ★対象は **state='受託' のものだけ**。売れた品(state='売上')を在庫に戻すと
      売上と在庫が食い違うため断る(買い取りが要るのは店頭に残っている品だけ)。
    ★下代(仕入価格)は必須。入れないと粗利が出ず、値札の符丁も作れない。
    ★記録を stock_events に「受託→在庫(買取)」として残す(いつ買い取ったかを後から追える)。
    """
    pk = str(p.get("product_key") or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    try:
        cost = int(str(p.get("cost") if p.get("cost") not in (None, "") else "").replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("下代(仕入価格)を数字で入力してください")
    if cost < 0:
        raise ValueError("下代は0以上で入力してください")
    con.row_factory = sqlite3.Row
    with write_lock(con):   # 別端末の会計と同時に走って state が食い違わないように
        r = con.execute("SELECT name, state, supplier FROM products WHERE product_key=?",
                        (pk,)).fetchone()
        if not r:
            raise ValueError("その商品が商品台帳に見つかりません")
        if r["state"] != "受託":
            raise ValueError(f"「{r['name'] or pk}」は受託品ではありません(状態: {r['state']})。"
                             "この操作は受託品だけに使えます")
        supplier = str(p.get("supplier") or "").strip() or r["supplier"]
        slip_no = str(p.get("purchase_slip_no") or "").strip() or None
        slip_date = str(p.get("purchase_slip_date") or "").strip() or None
        # 符丁(下代を隠す店内符牒)は仕入登録と同じ作り方でここでも入れる
        fucho = fucho_encode(cost, supplier_fucho_head(con, supplier)) or None
        con.execute("""UPDATE products
                       SET state='在庫', is_consignment=0, cost_price=?, supplier=?,
                           fucho=?, purchase_slip_no=COALESCE(?,purchase_slip_no),
                           purchase_slip_date=COALESCE(?,purchase_slip_date)
                       WHERE product_key=?""",
                    (cost, supplier, fucho, slip_no, slip_date, pk))
        con.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta)
                       VALUES (?,?,?)""", (pk, "受託→在庫(買取)", 1))
    return {"product_key": pk, "name": r["name"], "state": "在庫", "cost_price": cost,
            "supplier": supplier, "fucho": fucho, "operator": operator,
            "purchase_slip_no": slip_no, "purchase_slip_date": slip_date}


def settle_consignment(con, p):
    """受託品の後日精算: 原価(下代)を入れて確定。以降は粗利が正しく計算される。
    精算済みでも原価を入れ直せば更新できる(訂正用)。"""
    pk = str(p.get("product_key") or "").strip()
    if not pk:
        raise ValueError("対象が指定されていません")
    try:
        cost = int(str(p.get("cost") or 0).replace(",", ""))
    except ValueError:
        raise ValueError("原価は数字で入力してください")
    if cost < 0:
        raise ValueError("原価は0以上で入力してください")
    row = con.execute("SELECT COALESCE(is_consignment,0) FROM products WHERE product_key=?", (pk,)).fetchone()
    if not row or not row[0]:
        raise ValueError("対象の受託品が見つかりません")
    con.execute("UPDATE products SET cost_price=?, consign_settled=1 WHERE product_key=?", (cost, pk))
    con.commit()
    return consignment_list(con)


def get_product(con, product_key):
    """商品1件の全項目を返す(修正フォームの初期表示用)。search_products の一覧行より
    項目数が多い(カラー・クラリティ・カット・鑑定書No・備考も含む)。"""
    pk = str(product_key or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    con.row_factory = sqlite3.Row
    r = con.execute(
        "SELECT product_key,product_no,name,category,brand,metal,supplier,cost_price,list_price,location,"
        "center_stone,center_carat,color,clarity,cut,cert_no,info,fucho,state,image_file,"
        "maker_no,tag_name,ring_fingers,ring_size,purchase_slip_no,purchase_slip_date "
        "FROM products WHERE product_key=?", (pk,)).fetchone()
    if not r:
        raise ValueError("商品が見つかりません")
    out = dict(r)
    out["buyers"] = product_buyers(con, pk)
    return out


# 保証書の用紙の分かれ目。10万円以上=A4、それ以外=A5(2026-08-06 店の運用で決定)
WARRANTY_A4_MIN = 100000


def warranty_data(con, line_id):
    """保証書に刷る値を1明細ぶん集める。

    台紙(A4/A5)に**値と写真だけを重ね刷り**するので、枠・題字・保証文言は返さない。
    用紙は買上金額で決まる: 10万円以上=A4 / それ以外=A5。
    """
    con.row_factory = sqlite3.Row
    r = con.execute("""SELECT s.sold_at, s.staff_name, l.amount, l.free_name,
                              c.customer_id, c.name cname,
                              p.product_no, p.name pname, p.cert_no,
                              p.center_stone, p.center_carat, p.image_file
                       FROM sale_lines l JOIN sales_slips s ON s.slip_id = l.slip_id
                       LEFT JOIN customers c ON c.customer_id = s.customer_id
                       LEFT JOIN products p ON p.product_key = l.product_key
                       WHERE l.line_id = ?
                             AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0""",
                    (line_id,)).fetchone()
    if not r:
        raise ValueError("保証書を作る明細が見つかりません(取消済みの可能性があります)")

    # 石の情報。★宝飾ナビの「脇石1・脇石2」はトキワに取り込んでいないため、
    #   中石だけになる(実物の保証書は「BO28.720ct D2.550ct」のように脇石も入る)。
    #   8月末の実データ再取込で脇石の列を足すまでは中石のみで刷る。
    stone = " ".join(x for x in [
        (r["center_stone"] or "").strip(),
        (f'{str(r["center_carat"]).strip()}ct' if str(r["center_carat"] or "").strip() else ""),
    ] if x)

    d = _parse_date(r["sold_at"])
    amount = r["amount"] or 0
    return {
        "date_text": f"{d.year} 年 {d.month} 月 {d.day} 日" if d else "",
        "product_no": r["product_no"] or "",
        "cert_no": r["cert_no"] or "",
        "customer_name": r["cname"] or "",
        "customer_id": str(r["customer_id"] or ""),
        "product_name": r["pname"] or r["free_name"] or "",
        "stone": stone,
        "staff_name": r["staff_name"] or "",
        "image_file": r["image_file"] or "",
        "amount": amount,
        "paper": "a4" if amount >= WARRANTY_A4_MIN else "a5",
    }


def product_buyers(con, product_key):
    """この商品を買った方を新しい順で返す(商品詳細から購入履歴へ飛ぶために使う)。

    同じ品が「売れて → 返品されて → また売れた」場合は複数件になるため一覧で返す。
    画面は先頭(最後の売上)を出し、2件以上あれば「他○件」と添える。
    取消済みの明細・伝票は数えない(売れていないことになるため)。
    """
    con.row_factory = sqlite3.Row
    rows = []
    for b in con.execute("""SELECT s.customer_id cid, c.name cname, s.sold_at, s.slip_id
                            FROM sale_lines l JOIN sales_slips s ON s.slip_id = l.slip_id
                            LEFT JOIN customers c ON c.customer_id = s.customer_id
                            WHERE l.product_key = ?
                                  AND COALESCE(l.voided,0)=0 AND COALESCE(s.voided,0)=0
                                  AND s.customer_id IS NOT NULL
                            ORDER BY s.sold_at DESC""", (str(product_key),)):
        rows.append({"customer_id": str(b["cid"]), "name": b["cname"],
                     "sold_at": b["sold_at"], "slip_id": b["slip_id"]})
    return rows


def update_product(con, payload):
    """商品情報の修正(B-7: 登録内容の確認・修正)。product_key必須。
    state(在庫/売上/受託/返品)と image_file はここでは変更しない
    (会計・返品・写真登録の各機能が管理しているため、競合を避けて触れない)。"""
    pk = str(payload.get("product_key") or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    vals = {k: (payload.get(k) or None) for k in PRODUCT_FIELDS}
    name = (vals["name"] or "").strip()
    if not name:
        raise ValueError("商品名は必須です")
    for k in ("cost_price", "list_price"):
        if vals[k] is not None:
            try:
                vals[k] = int(str(vals[k]).replace(",", ""))
            except ValueError:
                raise ValueError("価格は数字で入力してください")
    if not str(vals.get("fucho") or "").strip():  # 符丁が空なら下代＋仕入先から自動生成
        vals["fucho"] = fucho_encode(vals.get("cost_price"), supplier_fucho_head(con, vals.get("supplier"))) or None
    is_glasses = 1 if ("メガネ" in (vals["category"] or "") or "メガネ" in name) else 0
    sets = ",".join(f"{k}=?" for k in PRODUCT_FIELDS) + ",is_glasses=?"
    cur = con.execute(f"UPDATE products SET {sets} WHERE product_key=?",
                       [vals[k] for k in PRODUCT_FIELDS] + [is_glasses, pk])
    con.commit()
    if cur.rowcount == 0:
        raise ValueError("対象の商品が見つかりません")
    return get_product(con, pk)


def delete_product(con, product_key):
    """商品の削除(誤登録の訂正用)。販売履歴(sale_lines)に紐づく商品は削除しない
    (削除すると購入履歴の商品名解決ができなくなるため)。画像ファイル名を返すので、
    実ファイルの削除はapp.py側(ディスク操作)で行う。"""
    pk = str(product_key or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")
    used = con.execute("SELECT COUNT(*) FROM sale_lines WHERE product_key=? AND COALESCE(voided,0)=0", (pk,)).fetchone()[0]
    if used:
        raise ValueError(f"この商品は販売履歴({used}件)と紐づいているため削除できません。誤登録の場合は内容の修正をご利用ください。")
    row = con.execute("SELECT image_file FROM products WHERE product_key=?", (pk,)).fetchone()
    if not row:
        raise ValueError("対象の商品が見つかりません")
    image_file = row[0]
    con.execute("DELETE FROM products WHERE product_key=?", (pk,))
    con.commit()
    return {"deleted": pk, "image_file": image_file}


def update_sale_line(con, p):
    """購入明細の品名・商品情報を直す。
    仕入れた在庫品ではない明細(product_key が無い行)は商品台帳が無く、これまで顧客詳細から
    何も直せなかったため。金額は売上集計・累計購入額に影響するのでここでは変更しない
    (返品・訂正=取消してから打ち直す運用にする)。

    ★在庫品・受託品(product_key がある行)は**商品情報だけ**直せる(2026-09-28 店の指定)。
      品名は商品台帳が唯一の正なので触らない(明細側で書き換えると台帳とズレる)。
      商品情報は「その1回の会計の話」(特別割引券を使用・受託(メーカー)など)で
      台帳の話ではないため、あとから書き足せないと記録が残らない。
    """
    try:
        line_id = int(p.get("line_id"))
    except (TypeError, ValueError):
        raise ValueError("明細が指定されていません")
    row = con.execute("SELECT product_key, COALESCE(voided,0) v FROM sale_lines WHERE line_id=?",
                      (line_id,)).fetchone()
    if not row:
        raise ValueError("明細が見つかりません")
    if row[1]:
        raise ValueError("取消済みの明細は編集できません")
    info = str(p.get("info") or "").strip() or None
    if row[0]:
        # 在庫品・受託品: 商品情報だけ直す(品名は商品台帳が正なので触らない)
        con.execute("UPDATE sale_lines SET info=? WHERE line_id=?", (info, line_id))
        con.commit()
        return {"line_id": line_id, "info": info, "info_only": True}
    name = str(p.get("name") or "").strip()
    if not name:
        raise ValueError("品名を入力してください")
    con.execute("UPDATE sale_lines SET free_name=?, info=? WHERE line_id=?", (name, info, line_id))
    # この明細に処方箋が紐づいている場合は、処方箋側の品名も合わせる(表示のねじれを防ぐ)
    con.execute("UPDATE prescriptions SET lens_name=? "
                "WHERE sale_line_id=? AND COALESCE(lens_name,'')<>'' ", (name, line_id))
    con.commit()
    return {"line_id": line_id, "name": name, "info": info}


def link_sale_line_product(con, p):
    """番号なしで売った明細に、あとから商品番号(商品台帳)を紐づける(2026-09-19 店の指定)。

    作った理由:
      催事や取り寄せで「**先に番号なしで売って、後日 納品書が来てから商品を登録する**」
      ことがある。これまでの手は2つだけだった:
        ・品名だけ直す(`update_sale_line`) … 自由入力の文字を書き換えるだけで、
          商品台帳とは結びつかない
        ・**取消して打ち直す** … 取消レシートが出て、ポイントも売掛も動いてしまう
      さらに、後から登録した商品は**必ず「在庫」で入る**ため、実際は売れているのに
      **在庫に残り続け、棚卸しが合わなくなる**(商品の修正では状態を変えられない)。
      → この関数で、明細と商品を結び、**在庫からも落とす**。

    決め事:
      ・**金額は触らない**。実際に受け取った金額が正しいため。
      ・**定価は登録された商品のものを入れ、割引率を計算し直す**(店の指定「ア」)。
        割引率は宝飾ナビの取込・レジの表示と同じ「%(0〜100)」で入れる。
      ・在庫を落とすので `stock_events` にも1行残す(レジの会計と同じ形)。
      ・★二重販売の防止。すでに売れている商品・別の明細に紐づいている商品は断る。
    """
    try:
        line_id = int(p.get("line_id"))
    except (TypeError, ValueError):
        raise ValueError("明細が指定されていません")
    pk = str(p.get("product_key") or "").strip()
    if not pk:
        raise ValueError("商品が指定されていません")

    con.row_factory = sqlite3.Row
    row = con.execute("""SELECT l.line_id, l.slip_id, l.product_key, l.amount,
                                COALESCE(l.voided,0) v, s.customer_id
                         FROM sale_lines l JOIN sales_slips s ON s.slip_id = l.slip_id
                         WHERE l.line_id=?""", (line_id,)).fetchone()
    if not row:
        raise ValueError("明細が見つかりません")
    if row["v"]:
        raise ValueError("取消済みの明細には紐づけられません")
    if row["product_key"]:
        raise ValueError("この明細にはすでに商品番号が付いています(番号なしの明細にだけ使えます)")

    prod = con.execute("""SELECT product_key, product_no, name, list_price, state, tax_rate
                          FROM products WHERE product_key=?""", (pk,)).fetchone()
    if not prod:
        raise ValueError("その商品が商品台帳に見つかりません")
    if prod["state"] == "売上":
        raise ValueError(f"「{prod['name'] or pk}」はすでに販売済みです(在庫にありません)")
    if prod["state"] != "在庫":
        raise ValueError(f"「{prod['name'] or pk}」は在庫状態ではありません(状態: {prod['state']})")
    used = con.execute("""SELECT COUNT(*) FROM sale_lines
                          WHERE product_key=? AND COALESCE(voided,0)=0""", (pk,)).fetchone()[0]
    if used:
        raise ValueError(f"「{prod['name'] or pk}」はすでに別の売上明細に紐づいています")

    # 定価と割引率(店の指定「ア」)。定価が無い/金額が定価以上なら割引率は空にする
    amount = int(row["amount"] or 0)
    list_price = int(prod["list_price"] or 0) or None
    disc = None
    if list_price and 0 < amount < list_price:
        disc = round((list_price - amount) / list_price * 1000) / 10.0

    con.execute("""UPDATE sale_lines SET product_key=?, free_name=NULL, list_price=?, discount_rate=?
                   WHERE line_id=?""", (pk, list_price, disc, line_id))
    con.execute("UPDATE products SET state='売上' WHERE product_key=?", (pk,))
    con.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta,ref_slip_id)
                   VALUES (?,?,?,?)""", (pk, "売上引落", -1, row["slip_id"]))
    # この明細に処方箋が紐づいていれば、品名のねじれを防ぐため合わせる(update_sale_line と同じ)
    con.execute("UPDATE prescriptions SET lens_name=? "
                "WHERE sale_line_id=? AND COALESCE(lens_name,'')<>''", (prod["name"], line_id))
    con.commit()
    return {"line_id": line_id, "customer_id": row["customer_id"], "product_key": pk,
            "product_no": prod["product_no"], "name": prod["name"],
            "list_price": list_price, "discount_rate": disc, "amount": amount}


def add_prescription(con, p):
    """メガネ処方箋の新規登録/編集。id があれば更新、無ければ採番して新規。
    合計金額はレンズ金額+フレーム金額を優先(無ければ total_sell を使用)。"""
    cur = con.cursor()

    def v(k):
        x = p.get(k)
        x = str(x).strip() if x is not None else ""
        return x or None

    def n_int(k):
        try:
            return int(str(p.get(k)).replace(",", ""))
        except (TypeError, ValueError):
            return None

    lens_price, frame_price = n_int("lens_price"), n_int("frame_price")
    total = (lens_price or 0) + (frame_price or 0)
    if not total:
        total = n_int("total_sell")

    cols = ("purpose", "lens_name", "frame_name", "frame_type", "lens_color", "note",
            "sph_r", "sph_l", "cyl_r", "cyl_l", "ax_r", "ax_l", "pri_r", "pri_l", "base_r", "base_l",
            "pri2_r", "pri2_l", "base2_r", "base2_l", "add_r", "add_l",
            "pd_far_both", "pd_far_r", "pd_far_l", "pd_near_both", "pd_near_r", "pd_near_l",
            "naked_both", "naked_r", "naked_l", "corrected_both", "corrected_r", "corrected_l",
            "handler", "rx_date")
    vals = [v(c) for c in cols]
    slid = n_int("sale_line_id")

    def _sync_sale_line_name():
        # 処方箋で品名(レンズ/フレーム)を直したら、紐づく購入明細(番号なし行)の表示名も
        # 合わせて更新する。これで購入一覧の品名も処方箋の修正が反映される。
        # 在庫品(product_key有り)の名前は商品側が正なので触らない(番号なし行のみ)。
        # ★レンズ名はレンズの明細、フレーム名はフレームの明細へ**別々に**書く(2026-09-06)。
        #   処方箋が持てる紐付け(sale_line_id)は1件だけなので、以前は「レンズ名、無ければ
        #   フレーム名」をその1件に書いており、**フレーム名だけ直しても購入履歴が直らなかった**。
        #   画面から反映先(lens_line_id / frame_line_id)を受け取り、それぞれに書く。
        targets = []
        lens_nm, frame_nm = v("lens_name"), v("frame_name")
        for lid, nm in ((n_int("lens_line_id"), lens_nm), (n_int("frame_line_id"), frame_nm)):
            if lid and nm:
                targets.append((lid, nm))
        # 反映先が分からない時(古い画面からの保存など)は、紐付けている明細に
        # 「レンズ名、無ければフレーム名」を書く(従来の動き)
        if slid and not any(lid == slid for lid, _ in targets) and (lens_nm or frame_nm):
            targets.append((slid, lens_nm or frame_nm))
        done = set()
        for lid, nm in targets:
            if lid in done:      # 同じ明細を2度書かない(先に決まった方=レンズを優先)
                continue
            done.add(lid)
            cur.execute("UPDATE sale_lines SET free_name=? WHERE line_id=? AND product_key IS NULL",
                        (nm, lid))

    rx_id = n_int("id")
    if rx_id:  # 編集(既存を更新)
        setclause = ",".join(f"{c}=?" for c in cols) + ",lens_price=?,frame_price=?,total_sell=?,sale_line_id=?"
        cur.execute(f"UPDATE prescriptions SET {setclause} WHERE id=?",
                    vals + [lens_price, frame_price, total, slid, rx_id])
        _sync_sale_line_name()
        con.commit()
        row = con.execute("SELECT rx_no FROM prescriptions WHERE id=?", (rx_id,)).fetchone()
        return {"id": rx_id, "rx_no": row[0] if row else None, "total": total}

    n = con.execute("SELECT COUNT(*) FROM prescriptions").fetchone()[0]
    rx_no = f"RX-{n + 1:04d}"
    cur.execute(f"""INSERT INTO prescriptions
        (customer_id,rx_no,{",".join(cols)},lens_price,frame_price,total_sell,sale_line_id,jewelry_misassign)
        VALUES (?,?,{",".join("?" * len(cols))},?,?,?,?,0)""",
        [str(p.get("customer_id")), rx_no] + vals + [lens_price, frame_price, total, slid])
    _sync_sale_line_name()
    con.commit()
    return {"id": cur.lastrowid, "rx_no": rx_no, "total": total}


REPAIR_STATUSES = ["預かり中", "修理中", "連絡済み", "引渡済み"]


def add_repair(con, p):
    """修理伝票の新規登録(預かり)。伝票番号を採番して返す。"""
    cur = con.cursor()

    def n_int(k):
        try:
            return int(str(p.get(k)).replace(",", ""))
        except (TypeError, ValueError):
            return None

    n = con.execute("SELECT COUNT(*) FROM repairs").fetchone()[0]
    repair_no = f"R-{n + 1:06d}"
    cur.execute("""INSERT INTO repairs
        (repair_no,customer_id,item_name,issue,estimate,received_at,promised_at,status,staff_name,note)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (repair_no, str(p.get("customer_id")), p.get("item_name"), p.get("issue"),
         n_int("estimate"), p.get("received_at"), p.get("promised_at"), "預かり中",
         p.get("staff_name"), p.get("note")))
    con.commit()
    return {"id": cur.lastrowid, "repair_no": repair_no, "status": "預かり中"}


def add_repair_photos(con, repair_id, filenames):
    """修理伝票に写真ファイル名を追加する(既存に追記)。戻り値は更新後の全ファイル名リスト。"""
    if not repair_id:
        raise ValueError("修理伝票が指定されていません")
    row = con.execute("SELECT photo_files FROM repairs WHERE id=?", (repair_id,)).fetchone()
    if not row:
        raise ValueError("対象の修理伝票が見つかりません")
    cur = [x for x in (row[0] or "").split(",") if x]
    cur.extend([f for f in (filenames or []) if f])
    con.execute("UPDATE repairs SET photo_files=? WHERE id=?", (",".join(cur), repair_id))
    con.commit()
    return {"id": repair_id, "photos": cur}


def update_repair_status(con, p):
    """修理の進捗を更新(預かり中→修理中→連絡済み→引渡済み)。引渡済みの完了日はサーバー日時を正とする。"""
    repair_id = p.get("id")
    status = p.get("status")
    if status not in REPAIR_STATUSES:
        raise ValueError(f"不正な状態です: {status}")
    completed_at = datetime.date.today().isoformat() if status == "引渡済み" else None
    con.execute("UPDATE repairs SET status=?, completed_at=? WHERE id=?",
                (status, completed_at, repair_id))
    con.commit()
    return {"id": repair_id, "status": status, "completed_at": completed_at}


def add_receivable_payment(con, p):
    """売掛の入金を記録する(特定の売掛行の残高を減らし、入金履歴に1行追加)。"""
    receivable_id = p.get("receivable_id")
    amount = p.get("amount")
    if not receivable_id or not amount or int(amount) <= 0:
        raise ValueError("入金額を正しく入力してください")
    amount = int(amount)
    paid_at = p.get("paid_at") or datetime.date.today().isoformat()
    row = con.execute("SELECT customer_id, balance FROM receivables WHERE id=?", (receivable_id,)).fetchone()
    if not row:
        raise ValueError("対象の売掛が見つかりません")
    cid, balance = row[0], row[1] or 0
    new_balance = balance - amount
    method = (p.get("method") or "現金").strip() or "現金"  # 現金/銀行振込/カード/その他
    cur = con.cursor()
    cur.execute("UPDATE receivables SET balance=?, last_paid_at=? WHERE id=?", (new_balance, paid_at, receivable_id))
    cur.execute("""INSERT INTO receivable_entries(customer_id,entry_type,entry_date,product_name,amount,paid,note,method)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (cid, "入金", paid_at, None, None, amount, p.get("note"), method))
    con.commit()
    return {"receivable_id": receivable_id, "new_balance": new_balance, "paid_at": paid_at,
            "amount": amount, "method": method}


def add_receivable_payment_bulk(con, p):
    """顧客の売掛に、**金額だけ**でまとめて入金する(2026-09-20 店の指定・案1)。

    作った理由:
      店は「売掛をつけたら、あとは**合計金額で管理**していく」運用。今までは
      **売掛1件(=1商品)ごとに入金**する作りだったので、お客様が「3万円」と持って
      こられた時に、**店員がどの商品に充てるかを決めないといけなかった**。
      これは余計な判断で、間違いの元でもある。

    決め事(すべて店の指定):
      ・充当は**買上日の古いものから**順に(ア)。端数は次の売掛へ繰り越す
      ・**入金履歴は1行にまとめる**(ア)。充当の内訳は備考に書く
        (お客様の通帳のように「いつ・いくら入れたか」が1行で見えるのが自然)
      ・合計残高を**超える時は画面側でポップアップ**を出してから呼ぶ(イ)。
        ★超えた分は**預り**として備考に残す。残高はマイナスにしない
    ★記録は今までどおり**商品ごとに残る**ので、請求書・入金履歴・滞留月数・
      「何を買った売掛か」は全部そのまま使える。
    ★1件ずつの入金(add_receivable_payment)も残してある。店が画面で選ぶ。
    """
    cid = str(p.get("customer_id") or "").strip()
    try:
        amount = int(str(p.get("amount")).replace(",", "").replace("¥", ""))
    except (TypeError, ValueError):
        raise ValueError("入金額を正しく入力してください")
    if not cid or amount <= 0:
        raise ValueError("入金額を正しく入力してください")
    paid_at = p.get("paid_at") or datetime.date.today().isoformat()
    method = (p.get("method") or "現金").strip() or "現金"

    con.row_factory = sqlite3.Row
    rows = list(con.execute("""SELECT id, product_name, bought_at, balance FROM receivables
                               WHERE customer_id=? AND COALESCE(balance,0) > 0
                               ORDER BY COALESCE(bought_at,'9999-99-99') ASC, id ASC""", (cid,)))
    if not rows:
        raise ValueError("このお客様に残っている売掛がありません")
    total = sum(int(r["balance"] or 0) for r in rows)

    cur = con.cursor()
    rest, allocs = amount, []
    for r in rows:
        if rest <= 0:
            break
        bal = int(r["balance"] or 0)
        use = min(bal, rest)
        rest -= use
        new_bal = bal - use
        cur.execute("UPDATE receivables SET balance=?, last_paid_at=? WHERE id=?",
                    (new_bal, paid_at, r["id"]))
        allocs.append({"id": r["id"], "product_name": r["product_name"], "bought_at": r["bought_at"],
                       "before": bal, "applied": use, "after": new_bal})
    over = rest      # 合計残高を超えたぶん(預り)

    # ★入金履歴は1行。内訳は備考に書く(店の指定 ア)
    parts = ["%s %s円" % ((a["product_name"] or "(品名なし)"), format(a["applied"], ","))
             for a in allocs]
    note = "まとめて入金: " + " / ".join(parts) if parts else "まとめて入金"
    if over:
        note += " / ★預り %s円(残高を超えた分。次回にお使いください)" % format(over, ",")
    if p.get("note"):
        note += " / " + str(p.get("note")).strip()
    cur.execute("""INSERT INTO receivable_entries(customer_id,entry_type,entry_date,product_name,amount,paid,note,method)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (cid, "入金", paid_at, None, None, amount, note[:500], method))
    con.commit()
    return {"customer_id": cid, "amount": amount, "paid_at": paid_at, "method": method,
            "before_total": total, "after_total": max(0, total - amount),
            "over": over, "allocations": allocs}


def receivable_summary(con):
    """売掛残高のある顧客ごとの合計(売掛管理の一覧用)。誰がいくら・件数・最古買上日・
    最終入金日を返し、総合計と対象顧客数も付ける。残高の多い順。"""
    con.row_factory = sqlite3.Row
    rows, total = [], 0
    for r in con.execute("""
        SELECT r.customer_id cid, c.name cname, c.staff_name staff, c.tel tel,
               COUNT(*) cnt, SUM(r.balance) bal, MAX(r.last_paid_at) last_paid, MIN(r.bought_at) oldest
        FROM receivables r LEFT JOIN customers c ON c.customer_id = r.customer_id
        WHERE COALESCE(r.balance,0) > 0
        GROUP BY r.customer_id
        HAVING SUM(r.balance) > 0
        ORDER BY bal DESC"""):
        bal = r["bal"] or 0
        total += bal
        rows.append({"customer_id": r["cid"], "name": r["cname"] or r["cid"], "staff": r["staff"],
                     "tel": r["tel"], "count": r["cnt"], "balance": bal,
                     "last_paid": r["last_paid"], "oldest": r["oldest"]})
    return {"rows": rows, "total": total, "count": len(rows)}


def add_receivable(con, p):
    """既存顧客に売掛(未回収残高)を手動で追加する。レジ会計を経由しない過去分の登録用。
    payload: {customer_id, product_name, amount, bought_at}"""
    cid = str(p.get("customer_id") or "").strip()
    if not cid:
        raise ValueError("顧客が指定されていません")
    try:
        amount = int(str(p.get("amount")).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("金額を数字で入力してください")
    if amount <= 0:
        raise ValueError("売掛金額を正しく入力してください")
    bought_at = p.get("bought_at") or datetime.date.today().isoformat()
    name = p.get("product_name") or None
    cur = con.cursor()
    cur.execute("""INSERT INTO receivables(customer_id,product_name,bought_at,down_payment,balance,last_paid_at)
                   VALUES (?,?,?,?,?,?)""", (cid, name, bought_at, 0, amount, None))
    rid = cur.lastrowid
    cur.execute("""INSERT INTO receivable_entries(customer_id,entry_type,entry_date,product_name,amount,paid)
                   VALUES (?,?,?,?,?,?)""", (cid, "掛売", bought_at, name, amount, None))
    con.commit()
    return {"id": rid, "customer_id": cid, "product_name": name, "bought_at": bought_at,
            "down_payment": 0, "balance": amount, "last_paid_at": None}


def update_receivable(con, p):
    """売掛1件の修正(商品名・残高・買上日)。入力ミスの訂正用。"""
    rid = p.get("id")
    if not rid:
        raise ValueError("対象の売掛が指定されていません")
    row = con.execute("SELECT customer_id FROM receivables WHERE id=?", (rid,)).fetchone()
    if not row:
        raise ValueError("対象の売掛が見つかりません")
    try:
        balance = int(str(p.get("amount")).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("金額を数字で入力してください")
    if balance < 0:
        raise ValueError("残高は0以上で入力してください")
    name = p.get("product_name") or None
    bought_at = p.get("bought_at") or None
    con.execute("UPDATE receivables SET product_name=?, balance=?, bought_at=? WHERE id=?",
                (name, balance, bought_at, rid))
    con.commit()
    return {"id": rid, "customer_id": row[0], "product_name": name, "bought_at": bought_at,
            "balance": balance}


def delete_receivable(con, rid):
    """売掛1件を削除(誤登録の訂正用)。売掛残高から消える。

    ★入金履歴には「取消」の行を足して相殺する(2026-09-14)。
      以前は receivables を消すだけで入金履歴には何も残さなかったため、
      **取り消した売上の「掛売 ¥50,000」がそのまま履歴に並び、2件掛売があったように
      見えていた**(店の指摘)。履歴は消さず、読めば分かる形にする(赤黒と同じ考え方だが、
      こちらは「取消」と明示するので意図が読める)。
    """
    if not rid:
        raise ValueError("対象の売掛が指定されていません")
    con.row_factory = sqlite3.Row
    row = con.execute("""SELECT customer_id, product_name, COALESCE(balance,0) bal,
                                COALESCE(down_payment,0) down, bought_at, slip_id
                         FROM receivables WHERE id=?""", (rid,)).fetchone()
    if not row:
        raise ValueError("対象の売掛が見つかりません")
    con.execute("DELETE FROM receivables WHERE id=?", (rid,))
    _add_void_entry(con, row["customer_id"], row["product_name"],
                    int(row["bal"] or 0) + int(row["down"] or 0), row["slip_id"],
                    "売掛の削除(誤登録の訂正)")
    con.commit()
    return {"deleted": rid, "customer_id": row["customer_id"]}


def _add_void_entry(con, cid, product_name, amount, slip_id, note):
    """入金履歴に「取消」の行を足す(金額はマイナスで入れて相殺と分かるようにする)。"""
    con.execute("""INSERT INTO receivable_entries
                     (customer_id,entry_type,entry_date,product_name,amount,paid,note,slip_id)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (str(cid), "取消", datetime.date.today().isoformat(),
                 product_name, -int(amount or 0), None, str(note or "")[:200], slip_id))


def void_receivables_for_slip(con, slip_id, reason=""):
    """伝票を取り消した時に、その伝票から起票した売掛を落とす(2026-09-14 店の指定)。

    ルール(店と決めた3つ):
      ・伝票まるごと取消 × **入金がまだ無い** … 売掛を消して「取消」の履歴を残す
      ・伝票まるごと取消 × **入金済み**       … **自動では消さない**。受け取ったお金の
        記録を勝手に消すと、返金の実態と帳簿が合わなくなるため。件数を返して画面で知らせる
      ・**明細1行だけの取消**                … 売掛には触らない(呼び出し側で呼ばない)。
        売掛は伝票単位で起票しているので、1行だけ消した時にいくら減らすべきかを
        自動で決められない
    戻り値 {"cleared": 件数, "cleared_amount": 金額, "kept": 件数, "kept_amount": 金額}
    """
    con.row_factory = sqlite3.Row
    rows = list(con.execute("""SELECT id, customer_id, product_name, COALESCE(balance,0) bal,
                                      COALESCE(down_payment,0) down, last_paid_at
                               FROM receivables WHERE slip_id=?""", (int(slip_id),)))
    cleared_amt, kept_amt, cleared, kept = 0, 0, 0, 0
    for r in rows:
        paid = bool(str(r["last_paid_at"] or "").strip()) or int(r["down"] or 0) > 0
        if paid:                       # 入金済みは触らない(店が返金の手当てをする)
            kept += 1
            kept_amt += int(r["bal"] or 0)
            continue
        con.execute("DELETE FROM receivables WHERE id=?", (r["id"],))
        _add_void_entry(con, r["customer_id"], r["product_name"], int(r["bal"] or 0),
                        int(slip_id), "売上の取消" + (": " + reason if reason else ""))
        cleared += 1
        cleared_amt += int(r["bal"] or 0)
    return {"cleared": cleared, "cleared_amount": cleared_amt,
            "kept": kept, "kept_amount": kept_amt}


def slip_receivable_count(con, slip_id):
    """その伝票から起票した売掛の件数と金額(明細1行の取消で「触っていない」と知らせる用)。"""
    r = con.execute("""SELECT COUNT(*), COALESCE(SUM(balance),0) FROM receivables
                       WHERE slip_id=? AND COALESCE(balance,0) > 0""", (int(slip_id),)).fetchone()
    return {"count": int(r[0] or 0), "amount": int(r[1] or 0)}


def add_cash_movement(con, p, operator=None):
    """レジ入出金(代引手数料・収入印紙・両替・経費等)を記録する。amountは +入金 / -出金。"""
    try:
        amount = int(str(p.get("amount")).replace(",", ""))
    except (TypeError, ValueError):
        raise ValueError("金額を数字で入力してください")
    if amount == 0:
        raise ValueError("金額を入力してください(出金はマイナス)")
    occurred_at = p.get("occurred_at") or datetime.date.today().isoformat()
    cur = con.cursor()
    cur.execute("""INSERT INTO cash_movements(category,amount,note,staff_name,occurred_at,operator)
                   VALUES (?,?,?,?,?,?)""",
                (p.get("category") or "その他", amount, p.get("note"), p.get("staff_name"),
                 occurred_at, operator))
    con.commit()
    return {"id": cur.lastrowid, "category": p.get("category") or "その他", "amount": amount,
            "note": p.get("note"), "staff_name": p.get("staff_name"), "occurred_at": occurred_at,
            "operator": operator, "void_of": None, "voided_by_id": None,
            "voided_by": None, "voided_reason": None}


def void_cash_movement(con, movement_id, operator, reason):
    """レジ入出金の記録を取り消す(2026-09-24 店の指定・案1)。

    ★記録は消さず、**同じ日付・同じ区分で符号が逆の「打ち消しの行」を足す**。
      日報の入出金合計は足し引きで自動的に正しくなり、明細には
      「間違えた行」「打ち消した行」の両方が残るので、後から経緯を追える。
      (電子帳簿保存法の「訂正・削除の事実と内容を確認できること」にも沿う)

    ★打ち消しの行の日付は**元の行と同じ日**にする。今日の日付で入れてしまうと、
      間違えた日の現金が合わないまま残り、その日の締めが永遠に合わなくなる。
    """
    try:
        mid = int(movement_id)
    except (TypeError, ValueError):
        raise ValueError("取り消す記録が指定されていません")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("取消理由を入力してください(記録に残ります)")
    con.row_factory = sqlite3.Row
    with write_lock(con):   # 同じ行を2つの端末から同時に取り消さないように
        r = con.execute("""SELECT id,category,amount,note,staff_name,occurred_at,
                                  void_of,voided_by_id FROM cash_movements WHERE id=?""",
                        (mid,)).fetchone()
        if not r:
            raise ValueError("その記録が見つかりません(すでに消えている可能性があります)")
        if r["void_of"]:
            raise ValueError("打ち消しの記録そのものは取り消せません。"
                             "元の記録を見直してください")
        if r["voided_by_id"]:
            raise ValueError("この記録はすでに取り消されています")
        head = (r["category"] or "入出金") + " " + ("+" if (r["amount"] or 0) >= 0 else "−") \
            + f"{abs(int(r['amount'] or 0)):,}"
        note = f"【取消】{r['occurred_at']} の {head} を取消: {reason}"
        cur = con.cursor()
        cur.execute("""INSERT INTO cash_movements
                       (category,amount,note,staff_name,occurred_at,
                        void_of,voided_by,voided_reason,operator)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                    (r["category"], -int(r["amount"] or 0), note[:200], r["staff_name"],
                     r["occurred_at"], mid, operator, reason, operator))
        new_id = cur.lastrowid
        con.execute("""UPDATE cash_movements SET voided_by_id=?, voided_by=?, voided_reason=?
                       WHERE id=?""", (new_id, operator, reason, mid))
        # ★ここで con.commit() は呼ばない(write_lock が COMMIT する。呼ぶとロックが切れる)
    return {"voided_id": mid, "reason": reason, "operator": operator,
            "entry": {"id": new_id, "category": r["category"], "amount": -int(r["amount"] or 0),
                      "note": note[:200], "staff_name": r["staff_name"],
                      "occurred_at": r["occurred_at"], "void_of": mid,
                      "voided_by": operator, "voided_reason": reason, "operator": operator,
                      "voided_by_id": None}}


def list_cash_movements(con, limit=500):
    """レジ入出金の一覧(新しい順)。画面の日報・ホーム集計に使う。"""
    con.row_factory = sqlite3.Row
    try:
        limit = max(1, min(int(limit), 2000))
    except (TypeError, ValueError):
        limit = 500
    return [{"id": r["id"], "category": r["category"], "amount": r["amount"], "note": r["note"],
             "staff_name": r["staff_name"], "occurred_at": r["occurred_at"],
             # 取消の状態(2026-09-24)。画面はこれを見て「取消済み」の印と
             # 「取消」ボタンの出し分けをする
             "void_of": r["void_of"], "voided_by_id": r["voided_by_id"],
             "voided_by": r["voided_by"], "voided_reason": r["voided_reason"]}
            for r in con.execute(
                "SELECT id,category,amount,note,staff_name,occurred_at,"
                "void_of,voided_by_id,voided_by,voided_reason FROM cash_movements "
                "ORDER BY occurred_at DESC, id DESC LIMIT ?", (limit,))]


def checkout(con, payload):
    """会計を実DBに書き込む。伝票+明細+支払内訳+在庫引落+ポイント加算を1トランザクションで。

    支払は複数方法に分けられる(例: 現金5万+クレジット5万)。payments=[{method,amount},...]
    を渡すと、その内訳ごとに sale_payments へ記録し、method="掛売" の内訳は自動的に
    売掛(receivables/receivable_entries)を起票する(店外イベント等の一部後払いに対応)。
    payments を渡さない場合は pay_method 1本(従来どおり)として扱う。

    sold_at を渡すと当日以外の日付(過去)で登録できる(店外イベントの後日精算など)。
    未来日は不可。created_at(登録日時)は別途サーバー時刻で自動記録されるため、
    実際の入力日は後から追跡できる。

    ★write_lock で排他する: 在庫の確認から伝票作成までを1つのトランザクションに入れないと、
      店内共有で2台が同じ1点ものを同時に会計した時に二重販売が成立してしまう。
    """
    with write_lock(con):
        return _checkout_locked(con, payload)


def _checkout_locked(con, payload):
    """checkout の本体(呼び出し元が write_lock を保持している前提。自分ではcommitしない)。"""
    cur = con.cursor()
    today = datetime.date.today().isoformat()
    sold_at = payload.get("sold_at") or today
    try:
        sd = datetime.date.fromisoformat(sold_at)
    except (ValueError, TypeError):
        raise ValueError("売上日の形式が正しくありません(YYYY-MM-DD)")
    if sd > datetime.date.today():
        raise ValueError("売上日は本日より後の日付にはできません")

    cid = str(payload.get("customer_id"))
    lines = payload.get("lines", [])
    # 二重販売の防止(在庫品は1点もの)。同一商品キーの重複 / すでに売却済みの品を弾く。
    line_keys = [l.get("product_key") for l in lines if l.get("product_key")]
    dupes = sorted({k for k in line_keys if line_keys.count(k) > 1})
    if dupes:
        raise ValueError("同じ在庫品が明細に重複しています(在庫1点の品は1会計で1回だけ販売できます)")
    for pk in dict.fromkeys(line_keys):
        prow = con.execute("SELECT state, name FROM products WHERE product_key=?", (pk,)).fetchone()
        if prow and prow[0] == "売上":
            raise ValueError(f"「{prow[1] or pk}」はすでに販売済みです(在庫にありません)。返品してから再販売してください")
    total = sum(int(l.get("amount") or 0) for l in lines)

    payments = payload.get("payments") or [{"method": payload.get("pay_method", "現金"), "amount": total}]
    pay_total = sum(int(p.get("amount") or 0) for p in payments)
    if pay_total != total:
        raise ValueError(f"支払方法の内訳合計(¥{pay_total:,})が請求金額(¥{total:,})と一致しません")
    methods = [p.get("method") for p in payments if p.get("method") and int(p.get("amount") or 0) > 0]
    pay_label = "+".join(dict.fromkeys(methods)) if methods else "現金"

    # ── ポイント計算(ルールは設定マスタ。既定 100円=1pt) ──
    ps = point_settings(con)
    rate = max(1, int(ps["point_rate_yen"]))
    try:  # レジで会計ごとに倍率を変えられる(2倍デー等)。0=付与なし
        mult = float(payload.get("point_mult", 1))
    except (ValueError, TypeError):
        mult = 1.0
    mult = max(0.0, min(mult, 100.0))
    earned = int(total * mult / rate)
    # ポイント支払い(1pt=1円)。残高を確認し、使用した会計は付与なし(設定で変更可)
    points_used = sum(int(p.get("amount") or 0) for p in payments
                      if p.get("method") == "ポイント")
    bal_row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
    point_bal = int(bal_row[0] or 0) if bal_row else 0
    if points_used > point_bal:
        raise ValueError(f"ポイント残高が不足しています(残高 {point_bal:,} pt / 使用 {points_used:,} pt)")
    if points_used and ps["point_use_no_grant"]:
        earned = 0

    # レシートの一言(この会計だけ)。4行200文字まで・空行は捨てる(全体設定と同じ整形)
    note = "\n".join(ln.strip() for ln in str(payload.get("receipt_note") or "").splitlines()[:4]
                     if ln.strip())[:200]
    cur.execute("""INSERT INTO sales_slips(customer_id,staff_name,store_code,sold_at,pay_method,
                                           earned_points,used_points,receipt_note)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (cid, payload.get("staff_name"), "01", sold_at, pay_label, earned,
                 points_used or None, note or None))
    slip_id = cur.lastrowid

    lines_out = []
    for l in lines:
        pk = l.get("product_key")
        amt = int(l.get("amount") or 0)
        # ★2026-09-02: 商品情報(info)を保存するようにした。画面からは前から送っていたのに
        #   ここに入っておらず、**打った内容が黙って消えていた**。購入履歴・レシート・
        #   保証書は sale_lines.info を見て出すので(取込データも同じ列に入れている)、
        #   ここに入れないとその会計だけ空欄になる。
        info = (str(l.get("info")).strip() or None) if l.get("info") is not None else None
        # ★消費税率(2026-09-02)。明細で指定されていればそれを、無ければ商品の税率を使う。
        #   ★**会計した時点の税率をここで焼き付ける**のが肝。商品の税率を後で直しても
        #   過去の伝票の内訳は変わらない(税務の記録としてそうでなければならない)。
        if l.get("tax_rate") not in (None, ""):
            rate = taxes.normalize_rate(l.get("tax_rate"))
        elif pk:
            prow0 = con.execute("SELECT tax_rate FROM products WHERE product_key=?", (pk,)).fetchone()
            rate = taxes.normalize_rate(prow0[0] if prow0 else None)
        else:
            rate = taxes.DEFAULT_RATE
        cur.execute("""INSERT INTO sale_lines(slip_id,product_key,free_name,info,amount,
                                              tax,tax_rate,spec_pending)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (slip_id, pk, l.get("free_name"), info, amt,
                     taxes.tax_of(amt, rate), rate, 1 if l.get("spec_pending") else 0))
        line_id = cur.lastrowid
        name = l.get("free_name")
        cat = None
        is_glass = bool(GLASS_PAT.search(name or ""))
        if pk:
            prow = con.execute("SELECT name,is_glasses,category FROM products WHERE product_key=?", (pk,)).fetchone()
            if prow:
                name, cat = prow[0], prow[2]
                is_glass = is_glass or prow[1] == 1
            cur.execute("UPDATE products SET state='売上' WHERE product_key=?", (pk,))
            cur.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta,ref_slip_id)
                           VALUES (?,?,?,?)""", (pk, "売上引落", -1, slip_id))
        lines_out.append({"line_id": line_id, "name": name, "amount": amt,
                          "glasses": is_glass, "kind": glass_kind(cat, name)})

    item_names = [ln["name"] for ln in lines_out if ln["name"]]
    summary_name = "、".join(dict.fromkeys(item_names)) or None
    if summary_name and len(summary_name) > 60:
        summary_name = summary_name[:59] + "…"

    # 併用払いの内訳テキスト(2種類以上のときだけ)。売掛明細に「同時の支払」として出す
    _parts = [(p.get("method") or "現金", int(p.get("amount") or 0)) for p in payments]
    _parts = [(m, a) for m, a in _parts if a > 0]
    pay_text = " / ".join(f"{m} ¥{a:,}" for m, a in _parts) if len(_parts) > 1 else None

    receivables_out = []
    for p in payments:
        method = p.get("method") or "現金"
        amt = int(p.get("amount") or 0)
        if amt <= 0:
            continue
        cur.execute("INSERT INTO sale_payments(slip_id,method,amount) VALUES (?,?,?)", (slip_id, method, amt))
        if method == "掛売":
            # slip_id を持たせて、売掛明細から「同じ会計で現金/クレジットをいくら受け取ったか」を
            # 後から辿れるようにする(併用払いの内訳表示用)。
            cur.execute("""INSERT INTO receivables(customer_id,product_name,bought_at,down_payment,balance,last_paid_at,slip_id)
                           VALUES (?,?,?,?,?,?,?)""", (cid, summary_name, sold_at, 0, amt, None, slip_id))
            rid = cur.lastrowid  # 画面側でD.urikakeを即時更新できるよう新しい売掛行を返す
            cur.execute("""INSERT INTO receivable_entries
                             (customer_id,entry_type,entry_date,product_name,amount,paid,slip_id)
                           VALUES (?,?,?,?,?,?,?)""",
                        (cid, "掛売", sold_at, summary_name, amt, None, slip_id))
            receivables_out.append({"id": rid, "product_name": summary_name, "bought_at": sold_at,
                                    "down_payment": 0, "balance": amt, "last_paid_at": None,
                                    "pay_text": pay_text})

    # ポイントの使用→加算の順に記録し、残高は最後に1回で更新する
    newbal = point_bal
    if points_used:
        newbal -= points_used
        cur.execute("""INSERT INTO point_transactions(customer_id,tx_type,points,use_points,balance,ref_slip_id,occurred_at)
                       VALUES (?,?,?,?,?,?,?)""", (cid, "使用", points_used, points_used, newbal, slip_id, sold_at))
    if earned:
        newbal += earned
        cur.execute("""INSERT INTO point_transactions(customer_id,tx_type,points,add_points,balance,ref_slip_id,occurred_at)
                       VALUES (?,?,?,?,?,?,?)""", (cid, "加算", earned, earned, newbal, slip_id, sold_at))
    if points_used or earned:
        cur.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                       ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance, updated_at=excluded.updated_at""",
                    (cid, newbal, sold_at))

    # commit は write_lock が行う(ここで commit するとロックが切れて排他が壊れる)
    return {"slip_id": slip_id, "earned": earned, "total": total, "lines": lines_out,
            "sold_at": sold_at, "pay_method": pay_label, "receivables": receivables_out,
            "points_used": points_used, "point_balance": newbal}


def receipt_data(con, slip_id, deposit=None):
    """レシート印字用のデータを伝票から組み立てる(会計直後の印字・後からの再印字の両対応)。
    devices.build_receipt_bytes() に渡す dict を返す。"""
    con.row_factory = sqlite3.Row
    s = con.execute("""SELECT s.slip_id, s.sold_at, s.staff_name, s.customer_id,
                              s.earned_points, s.used_points, s.receipt_note, c.name cname
                       FROM sales_slips s LEFT JOIN customers c ON c.customer_id = s.customer_id
                       WHERE s.slip_id=?""", (int(slip_id),)).fetchone()
    if not s:
        raise ValueError("伝票が見つかりません")
    # (品名, 売価, 定価)。定価があり売価が下回る明細は、レシートに定価と割引率を印字する
    # ★2026-09-02: 税率(4つ目)も返す。8%が混ざる時はレシートを税率別に刷るため。
    rows_l = list(con.execute(
        """SELECT COALESCE(l.free_name, p.name) nm, l.amount, p.list_price lp, l.tax_rate
           FROM sale_lines l
           LEFT JOIN products p ON p.product_key = l.product_key
           WHERE l.slip_id=? AND COALESCE(l.voided,0)=0 ORDER BY l.line_id""", (s["slip_id"],)))
    lines = [(r["nm"], int(r["amount"] or 0), int(r["lp"]) if r["lp"] else None,
              taxes.normalize_rate(r["tax_rate"])) for r in rows_l]
    tax_lines = [{"amount": int(r["amount"] or 0), "tax_rate": r["tax_rate"]} for r in rows_l]
    payments = [(r["method"] or "現金", int(r["amount"] or 0)) for r in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (s["slip_id"],))]
    total = sum(a for _, a, _lp, _r in lines)
    bal_row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?",
                          (str(s["customer_id"]),)).fetchone()
    cash_due = sum(a for m, a in payments if m == "現金")
    try:
        deposit = int(deposit) if deposit else None
    except (ValueError, TypeError):
        deposit = None
    if deposit is not None and deposit < cash_due:
        deposit = None  # 不正な預り額は印字しない
    return {"slip_id": s["slip_id"], "sold_at": s["sold_at"], "staff": shorten_staff(s["staff_name"]),
            "customer": s["cname"], "lines": lines, "payments": payments, "total": total,
            "kanji_mode": point_settings(con)["device_kanji_mode"],
            # 税率ごとの内訳 {10: {"total":, "tax":}, 8: {...}}。レシートはこれを見て刷る
            "tax_breakdown": taxes.split_by_rate(tax_lines),
            "tax": taxes.total_tax(tax_lines),
            "has_reduced": taxes.has_reduced(tax_lines),
            "earned": int(s["earned_points"] or 0), "points_used": int(s["used_points"] or 0),
            "point_balance": int(bal_row[0] or 0) if bal_row else 0,
            "deposit": deposit, "cash_due": cash_due,
            "note": s["receipt_note"] or "",                          # この会計だけの一言
            "thanks": point_settings(con).get("receipt_thanks", ""),  # 感謝の一文(設定で変更可)
            "message": point_settings(con).get("receipt_message", "")}  # 全レシート共通


# 印紙税: 「金銭の受領」に当たる支払方法だけが課税対象。クレジット・分割(信販)・PayPay等の
# 電子マネー・掛売(その場で受領なし)・ポイントは信用取引/非受領のため対象外。
# 対象額が5万円以上のとき収入印紙が必要(記載金額5万円未満は非課税)。
STAMP_CASH_METHODS = ("現金", "銀行振込", "振込")
STAMP_THRESHOLD = 50000


def receipt_doc_data(con, slip_id, to_name=None, note=None, reissue=False, lines=None):
    """領収書用のデータを伝票から組み立てる(レシートプリンタ版・A4版で共用)。

    印紙の要否を支払方法から自動判定する(貼り忘れ・貼りすぎを防ぐ)。
    宛名は未指定なら顧客名、顧客が無ければ「上様」。但し書きは未指定なら「お品代として」。

    ★明細(2026-11-27 店の指定)。「項目が複数書かれた領収書がほしい」場面用。
      lines を渡すとその内容を印字する(画面で品名を書き換えられるようにするため)。
      渡さなければ、その会計の明細をそのまま入れて返す(画面はこれを初期値にする)。
      ★**合計は領収金額と1円も違ってはいけない**——領収書は「このお金を受け取りました」
        という証明なので、中の明細を足して金額が合わないと、もらった側の経理で必ず止まる。
        品名の書き方は自由、合計だけは動かせない、という線引きにしている。
    ★税率ごとの内訳も返す(2026-11-27)。それまで画面もレシートも「10%対象」の
      **決め打ち**で、8%の明細が混ざると内訳だけが嘘になっていた(税額の計算自体は
      税率ごとで正しかった)。適格請求書は「税率ごとに区分した合計額と適用税率」が要件。
    """
    con.row_factory = sqlite3.Row
    s = con.execute("""SELECT s.slip_id, s.sold_at, s.customer_id, s.voided, c.name cname
                       FROM sales_slips s LEFT JOIN customers c ON c.customer_id = s.customer_id
                       WHERE s.slip_id=?""", (int(slip_id),)).fetchone()
    if not s:
        raise ValueError("伝票が見つかりません")
    if s["voided"]:
        raise ValueError("取消済みの伝票の領収書は発行できません")
    total = con.execute("""SELECT COALESCE(SUM(amount),0) FROM sale_lines
                           WHERE slip_id=? AND COALESCE(voided,0)=0""", (s["slip_id"],)).fetchone()[0]
    total = int(total or 0)
    if total <= 0:
        raise ValueError("金額が0円のため領収書を発行できません")
    payments = [(r["method"] or "現金", int(r["amount"] or 0)) for r in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (s["slip_id"],))]
    # 印紙の判定: 現金・振込の合計だけを対象額とする
    cash_amount = sum(a for m, a in payments if m in STAMP_CASH_METHODS)
    credit_methods = [m for m, a in payments if m not in STAMP_CASH_METHODS and a > 0]
    stamp_required = cash_amount >= STAMP_THRESHOLD
    # ★2026-09-02: 領収書の税額も税率ごとに出す(まとめて割ると1円ずれる)
    tax_rows = [{"amount": int(r["amount"] or 0), "tax_rate": r["tax_rate"]} for r in con.execute(
        """SELECT amount, tax_rate FROM sale_lines
           WHERE slip_id=? AND COALESCE(voided,0)=0""", (s["slip_id"],))]
    tax = taxes.total_tax(tax_rows)
    by_rate = [{"rate": r, "total": v["total"], "tax": v["tax"]}
               for r, v in taxes.split_by_rate(tax_rows).items()]

    # 明細。渡されていればそれを使い(画面で書き換えられる)、無ければ会計の明細を入れる
    if lines is None:
        out_lines = [{"name": r["nm"] or "(品名なし)", "amount": int(r["amount"] or 0),
                      "tax_rate": taxes.normalize_rate(r["tax_rate"])}
                     for r in con.execute(
                         """SELECT COALESCE(l.free_name, p.name) nm, l.amount, l.tax_rate
                            FROM sale_lines l LEFT JOIN products p ON p.product_key = l.product_key
                            WHERE l.slip_id=? AND COALESCE(l.voided,0)=0 ORDER BY l.line_id""",
                         (s["slip_id"],))]
    else:
        out_lines = []
        for x in lines:
            nm = str(x.get("name") or "").strip()
            try:
                amt = int(str(x.get("amount") or 0).replace(",", "").strip())
            except (TypeError, ValueError):
                raise ValueError("明細の金額は数字で入力してください")
            if not nm:
                raise ValueError("明細の品名を入れてください")
            if amt < 0:
                raise ValueError("明細の金額は0以上で入れてください")
            out_lines.append({"name": nm, "amount": amt,
                              "tax_rate": taxes.normalize_rate(x.get("tax_rate"))})
        got = sum(x["amount"] for x in out_lines)
        if out_lines and got != total:
            raise ValueError(f"明細の合計が領収金額と合いません（明細 ¥{got:,} / 領収金額 ¥{total:,}）。"
                             "領収書は受け取った金額の証明なので、合計は変えられません")

    name = str(to_name or "").strip() or (s["cname"] or "").strip() or "上様"
    # ★何回目の発行かはDBで数える(画面の覚えだとブラウザを閉じた時・別のPCの時に分からない)
    past = receipt_doc_history(con, s["slip_id"])
    return {"slip_id": s["slip_id"], "issued_at": datetime.date.today().isoformat(),
            "past_issues": past,
            "kanji_mode": point_settings(con)["device_kanji_mode"],
            "sold_at": s["sold_at"], "to_name": name,
            "note": str(note or "").strip() or "お品代として",
            "total": total, "tax": tax, "by_rate": by_rate, "lines": out_lines,
            "payments": payments,
            "cash_amount": cash_amount, "stamp_required": stamp_required,
            "credit_methods": credit_methods, "reissue": bool(reissue) or bool(past)}


def void_receipt_data(con, line_id=None, slip_id=None):
    """返品レシート用のデータ(取消済みの明細/伝票から組み立てる)。

    返品は現金が出ていく取引なので、お客様控と店控(受領サイン用)を出せるようにする。
    元の支払方法も返す: 現金で受け取った分があればドロワーを開ける判断に使う
    (クレジットの返金はカード会社経由のため現金は動かない)。
    """
    con.row_factory = sqlite3.Row
    if line_id is not None:
        rows = con.execute("""SELECT l.line_id, l.slip_id, l.amount,
                                     COALESCE(l.free_name, p.name) nm,
                                     l.voided_at, l.voided_staff, l.voided_reason, l.voided_by, l.tax_rate
                              FROM sale_lines l LEFT JOIN products p ON p.product_key = l.product_key
                              WHERE l.line_id=? AND COALESCE(l.voided,0)=1""", (int(line_id),)).fetchall()
        if not rows:
            raise ValueError("取消済みの明細が見つかりません")
        slip_id = rows[0]["slip_id"]
        kind = "明細取消"
    else:
        rows = con.execute("""SELECT l.line_id, l.slip_id, l.amount,
                                     COALESCE(l.free_name, p.name) nm,
                                     l.voided_at, l.voided_staff, l.voided_reason, l.voided_by, l.tax_rate
                              FROM sale_lines l LEFT JOIN products p ON p.product_key = l.product_key
                              WHERE l.slip_id=? AND COALESCE(l.voided,0)=1
                              ORDER BY l.line_id""", (int(slip_id),)).fetchall()
        if not rows:
            raise ValueError("取消済みの明細が見つかりません")
        kind = "伝票取消(返品)"

    s = con.execute("""SELECT s.slip_id, s.sold_at, s.staff_name, s.customer_id, c.name cname
                       FROM sales_slips s LEFT JOIN customers c ON c.customer_id = s.customer_id
                       WHERE s.slip_id=?""", (int(slip_id),)).fetchone()
    payments = [(r["method"] or "現金", int(r["amount"] or 0)) for r in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (int(slip_id),))]
    total = sum(int(r["amount"] or 0) for r in rows)
    first = rows[0]
    # この取消で動いたポイント(返品調整)と現在の残高。レシートに出して行き違いを防ぐ
    pt = con.execute("""SELECT COALESCE(add_points,0), COALESCE(use_points,0), balance
                        FROM point_transactions
                        WHERE ref_slip_id=? AND tx_type='返品調整'
                        ORDER BY id DESC LIMIT 1""", (int(slip_id),)).fetchone()
    point_delta = (int(pt[0] or 0) - int(pt[1] or 0)) if pt else 0
    point_balance = int(pt[2] or 0) if pt else None
    if point_balance is None and s and s["customer_id"]:
        bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?",
                          (str(s["customer_id"]),)).fetchone()
        point_balance = int(bal[0] or 0) if bal else None
    return {"kind": kind, "slip_id": int(slip_id), "sold_at": s["sold_at"] if s else "",
            "kanji_mode": point_settings(con)["device_kanji_mode"],
            "customer": (s["cname"] if s else "") or "", "staff": shorten_staff(s["staff_name"] if s else ""),
            # ★2026-09-02: 返品も税率別に(元の売上と同じ税率で戻す)。3つ目が税率
            "lines": [(r["nm"] or "お品物", int(r["amount"] or 0),
                       taxes.normalize_rate(r["tax_rate"])) for r in rows],
            "total": total,
            "tax_breakdown": taxes.split_by_rate(
                [{"amount": int(r["amount"] or 0), "tax_rate": r["tax_rate"]} for r in rows]),
            "tax": taxes.total_tax(
                [{"amount": int(r["amount"] or 0), "tax_rate": r["tax_rate"]} for r in rows]),
            "has_reduced": taxes.has_reduced(
                [{"amount": int(r["amount"] or 0), "tax_rate": r["tax_rate"]} for r in rows]),
            "payments": payments,
            "cash_refund": any(m == "現金" and a > 0 for m, a in payments),
            "point_delta": point_delta, "point_balance": point_balance,
            "voided_at": first["voided_at"] or "", "voided_staff": first["voided_staff"] or "",
            "voided_reason": first["voided_reason"] or "", "voided_by": first["voided_by"] or ""}


def card_face_data(con, customer_id):
    """カード券面リライト印字用のデータ(devices.card_face_print に渡す dict)。
    名前・有効期限(最終購入日+N年)・ポイント残高・券面メッセージ。会計直後に呼ぶ想定
    (checkoutがコミット済みなので、残高・最終購入日は今回の会計を含む)。"""
    cid = str(customer_id or "").strip()
    row = con.execute("SELECT name FROM customers WHERE customer_id=?", (cid,)).fetchone()
    if not row:
        raise ValueError(f"顧客({cid})が見つかりません")
    ps = point_settings(con)
    bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
    last = con.execute("""SELECT MAX(sold_at) FROM sales_slips
                          WHERE customer_id=? AND COALESCE(voided,0)=0""", (cid,)).fetchone()
    base = str(last[0])[:10] if last and last[0] else datetime.date.today().isoformat()
    try:
        d = datetime.date.fromisoformat(base)
    except ValueError:
        d = datetime.date.today()
    years = max(1, int(ps.get("card_expiry_years") or 5))
    try:
        exp = d.replace(year=d.year + years)
    except ValueError:      # 2/29 起点で加算先が閏年でない場合
        exp = d.replace(year=d.year + years, day=28)
    return {"name": row[0] or "", "issued": None, "expiry": exp.strftime("%Y.%m.%d"),
            "points": int(bal[0] or 0) if bal else 0,
            "message": ps.get("card_message") or "",
            "kanji_mode": ps.get("device_kanji_mode") or "auto"}


def shorten_staff(name):
    """担当者名を姓だけに(レシートの幅節約)。"""
    return str(name or "").split()[0] if name else ""


def _restock_line(con, line_id):
    """取消する明細に在庫品が紐づいていれば在庫に戻す(売上→在庫)。返品の在庫戻し。"""
    row = con.execute("SELECT product_key, slip_id FROM sale_lines WHERE line_id=?", (line_id,)).fetchone()
    if not row:
        return
    pk = row[0]
    if pk:
        con.execute("UPDATE products SET state='在庫' WHERE product_key=? AND state='売上'", (pk,))
        con.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta,ref_slip_id)
                       VALUES (?,?,?,?)""", (pk, "返品", 1, row[1]))


def _reverse_points_for_void(con, slip_id, voided_amount, reason):
    """取消に伴うポイントの戻し。取り消した金額の割合で按分する。

      付与ポイント … 取り消す(マイナス。返した商品の分は付けない)
      使用ポイント … 戻す(プラス。お客様が払ったポイントを返す)

    一部だけ取り消した場合も金額按分で同じ考え方になる(全額取消なら100%戻る)。
    ★残高は0未満にしない: 付与分を既に使い切っている場合にマイナス残高が出ると、
      以後の「残高不足」判定が分かりにくくなるため。実際に適用した値を履歴に残す。
    戻り値: {earned_reversed, used_restored, delta, balance} / 対象なしなら None
    """
    s = con.execute("""SELECT customer_id, COALESCE(earned_points,0), COALESCE(used_points,0)
                       FROM sales_slips WHERE slip_id=?""", (int(slip_id),)).fetchone()
    if not s:
        return None
    cid, earned, used = str(s[0] or ""), int(s[1] or 0), int(s[2] or 0)
    if not cid or (earned == 0 and used == 0):
        return None
    # 元の会計金額(明細は会計時にしか作られないため、取消済みも含めた合計が元の金額)
    orig = con.execute("SELECT COALESCE(SUM(amount),0) FROM sale_lines WHERE slip_id=?",
                       (int(slip_id),)).fetchone()[0]
    orig = int(orig or 0)
    if orig <= 0:
        return None
    ratio = min(1.0, max(0.0, int(voided_amount or 0) / orig))
    earned_rev = int(round(earned * ratio))     # 取り消す付与pt
    used_res = int(round(used * ratio))         # 戻す使用pt
    if earned_rev == 0 and used_res == 0:
        return None

    bal_row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
    bal = int(bal_row[0] or 0) if bal_row else 0
    delta = used_res - earned_rev
    newbal = max(0, bal + delta)                # 0未満にしない
    applied = newbal - bal                      # 実際に動いた分(履歴と残高を食い違わせない)
    today = datetime.date.today().isoformat()
    con.execute("""INSERT INTO point_transactions
                     (customer_id,tx_type,points,add_points,use_points,balance,product_name,
                      ref_slip_id,occurred_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (cid, "返品調整", abs(applied),
                 applied if applied > 0 else None, -applied if applied < 0 else None,
                 newbal, f"返品調整: {reason}"[:100], int(slip_id), today))
    con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                   ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                     updated_at=excluded.updated_at""", (cid, newbal, today))
    return {"earned_reversed": earned_rev, "used_restored": used_res,
            "delta": applied, "balance": newbal, "clamped": (bal + delta) < 0}


# 返金方法の選択肢。取消時に選ぶ(基本は「現金は現金・カードはカード・ポイントはポイント」
# だが、カードの返金期限切れ等で現金返金になるケースがあるため固定にしない。2026-08-06)。
REFUND_METHODS = ("現金", "クレジット", "銀行振込", "ポイント", "その他")
# レジで選べる支払方法(画面の選択肢と同じ並び)。支払方法の訂正で受け取る値を縛る
PAY_METHODS = ("現金", "クレジット", "PayPay", "商品券", "掛売", "分割", "ポイント")


def _void_record(operator, staff, reason, refund_method=None):
    """取消の記録を検証して返す。担当者と理由は必須(監査で後から追えるようにするため)。
    返金方法は未指定なら現金(現金締めに関わるため、画面では必ず選ばせる)。"""
    staff = str(staff or "").strip()
    reason = str(reason or "").strip()[:200]
    rm = str(refund_method or "現金").strip()
    if not staff:
        raise ValueError("取消した担当者を選んでください")
    if not reason:
        raise ValueError("取消の理由を入力してください")
    if rm not in REFUND_METHODS:
        raise ValueError("返金方法の指定が正しくありません")
    return (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            str(operator or ""), staff, reason, rm)


def slip_reassign_preview(con, slip_id):
    """付け替えの確認材料。伝票の中身(明細・金額・支払・ポイント・売掛)を返す。
    ★伝票まるごとが動くので、同じ伝票に何が入っているかを必ず画面に出してから実行させる。"""
    con.row_factory = sqlite3.Row
    s = con.execute("""SELECT s.slip_id, s.slip_no, s.sold_at, s.customer_id, s.staff_name,
                              s.pay_method, s.credit_kind, s.earned_points, s.used_points,
                              COALESCE(s.voided,0) voided, c.name cname
                       FROM sales_slips s LEFT JOIN customers c ON c.customer_id = s.customer_id
                       WHERE s.slip_id = ?""", (slip_id,)).fetchone()
    if not s:
        raise ValueError("売上伝票が見つかりません")
    lines = [{"name": r["nm"], "amount": r["amount"] or 0, "voided": bool(r["v"])}
             for r in con.execute("""SELECT COALESCE(l.free_name, p.name) nm, l.amount,
                                            COALESCE(l.voided,0) v
                                     FROM sale_lines l LEFT JOIN products p ON l.product_key = p.product_key
                                     WHERE l.slip_id = ? ORDER BY l.line_id""", (slip_id,))]
    total = sum(x["amount"] for x in lines if not x["voided"])
    rec = con.execute("""SELECT COUNT(*) n, SUM(CASE WHEN COALESCE(last_paid_at,'')<>'' THEN 1 ELSE 0 END) paid
                         FROM receivables WHERE slip_id = ?""", (slip_id,)).fetchone()
    rx = con.execute("""SELECT COUNT(*) FROM prescriptions
                        WHERE sale_line_id IN (SELECT line_id FROM sale_lines WHERE slip_id = ?)""",
                     (slip_id,)).fetchone()[0]
    return {"slip_id": s["slip_id"], "slip_no": s["slip_no"], "sold_at": s["sold_at"],
            "customer_id": s["customer_id"], "customer_name": s["cname"],
            "staff_name": s["staff_name"], "voided": bool(s["voided"]),
            "pay": pay_fallback(s["pay_method"], s["credit_kind"]),
            "earned_points": int(s["earned_points"] or 0), "used_points": int(s["used_points"] or 0),
            "lines": lines, "total": total,
            "receivables": int(rec["n"] or 0), "receivables_paid": int(rec["paid"] or 0),
            "prescriptions": rx}


def reassign_slip(con, slip_id, new_customer_id, operator=None, staff=None, reason=None):
    """売上伝票を別のお客様に付け替える(2026-08-17)。

    レジで**別のお客様を選んだまま会計してしまった**時の訂正。「取消して打ち直す」と違い、
    金額・在庫・レシートには一切触らず、**伝票の持ち主だけ**を差し替える。打ち直しだと
    間違えた側のお客様の履歴に取消の記録が残ってしまうため、付け替えを別に用意した。

    伝票と一緒に動くもの(顧客に紐づいていて、この伝票が原因で発生したもの):
      ・ポイント履歴(ref_slip_id) と **ポイント残高**(付与分-使用分を両者で調整)
      ・売掛(slip_id)
      ・メガネ処方箋(この伝票の明細に紐づくもの)
    動かさないもの: 在庫の動き(商品側の話で顧客に無関係)・来店記録(伝票と無関係)。

    断るケース:
      ・取消済みの伝票(付け替える意味がない)
      ・**売掛に入金済みのもの**(入金記録は伝票に紐づいていないため一緒に動かせない。
        中途半端に持ち主だけ変えると入金履歴とねじれる。取消して打ち直す)
    記録は取消と同じ3点(operator/staff/reason)＋**両方のお客様のメモ**に残す。
    """
    prev = slip_reassign_preview(con, slip_id)
    old_cid = prev["customer_id"]
    new_cid = str(new_customer_id or "").strip()
    if not new_cid:
        raise ValueError("付け替え先のお客様を選んでください")
    if prev["voided"]:
        raise ValueError("取消済みの伝票は付け替えられません")
    if str(old_cid or "") == new_cid:
        raise ValueError("同じお客様です。付け替える必要はありません")
    if not staff:
        raise ValueError("付け替えた担当者を選んでください")
    if not reason:
        raise ValueError("付け替えの理由を入力してください")
    if prev["receivables_paid"]:
        raise ValueError("この売上の売掛には入金済みの記録があるため付け替えられません。"
                         "取消して正しいお客様で打ち直してください")
    new_row = con.execute("SELECT name FROM customers WHERE customer_id=?", (new_cid,)).fetchone()
    if not new_row:
        raise ValueError("付け替え先のお客様が見つかりません")
    new_name = new_row[0] if not isinstance(new_row, sqlite3.Row) else new_row["name"]
    today = datetime.date.today().isoformat()
    net = prev["earned_points"] - prev["used_points"]   # この伝票が残高に与えた増減
    moved = {}
    with write_lock(con):
        con.execute("UPDATE sales_slips SET customer_id=? WHERE slip_id=?", (new_cid, slip_id))
        for sql, key in (("UPDATE point_transactions SET customer_id=? WHERE ref_slip_id=?", "ポイント履歴"),
                         ("UPDATE receivables SET customer_id=? WHERE slip_id=?", "売掛"),
                         ("""UPDATE prescriptions SET customer_id=? WHERE sale_line_id IN
                             (SELECT line_id FROM sale_lines WHERE slip_id=?)""", "処方箋")):
            cur = con.execute(sql, (new_cid, slip_id))
            if cur.rowcount:
                moved[key] = cur.rowcount
        # ポイント残高: 元の顧客から net を引き、新しい顧客に net を足す。
        # 元の残高が足りない(既に使ってしまった)場合は0で止め、その旨をメモに残す。
        short = 0
        if net and old_cid:
            bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (old_cid,)).fetchone()
            cur_bal = int((bal[0] if bal else 0) or 0)
            newbal = cur_bal - net
            if newbal < 0:
                short = -newbal
                newbal = 0
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (old_cid, newbal, today))
            # ★間違えて選ばれた側にも履歴を残す(2026-09-06)。
            #   これまでは残高だけが減り、ポイントの画面には**理由が何も出なかった**。
            #   経緯は顧客メモに残るが、「ポイントが減っている」と言われた時に
            #   ポイント履歴で説明できないと店頭で困る。
            d = -net                       # 元のお客様から見た増減(付与を取り上げるので通常はマイナス)
            con.execute("""INSERT INTO point_transactions
                             (customer_id,tx_type,points,add_points,use_points,balance,
                              product_name,occurred_at)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (old_cid, "顧客変更", d, d if d > 0 else None, -d if d < 0 else None, newbal,
                         (f"顧客変更: {prev['sold_at']} の売上を {new_name} 様へ付け替え"
                          + (f" ※残高不足のため{short:,}ptは戻せませんでした" if short else ""))[:100],
                         today))
        if net:
            bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (new_cid,)).fetchone()
            newbal_to = int((bal[0] if bal else 0) or 0) + net
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (new_cid, newbal_to, today))
            # ★移した履歴行の「残高」列を、付け替え後のお客様の残高に付け直す(2026-09-06)。
            #   行をそのまま移すだけだと、残高の列が**間違えて選ばれたお客様の時点の値**の
            #   まま残り、履歴と残高が食い違って見える(実際に 15pt のお客様の履歴に
            #   「残高13」と出ていた)。
            rows = list(con.execute("""SELECT id, COALESCE(add_points,0), COALESCE(use_points,0)
                                       FROM point_transactions
                                       WHERE ref_slip_id=? AND customer_id=? ORDER BY id""",
                                    (slip_id, new_cid)))
            # 足し合わせが net と一致する時だけ書き直す(想定外の行が混ざっていたら触らない)
            if rows and sum(int(r[1]) - int(r[2]) for r in rows) == net:
                running = newbal_to - net       # この伝票を通す前の残高
                for rid, add_p, use_p in rows:
                    running += int(add_p) - int(use_p)
                    con.execute("UPDATE point_transactions SET balance=? WHERE id=?", (running, rid))
        # 両方のお客様にメモを残す(どちらの画面を見ても経緯が分かるように)
        detail = (f"{prev['sold_at']} の売上 ¥{prev['total']:,}"
                  + (f"(伝票 {prev['slip_no']})" if prev["slip_no"] else "")
                  + f"(担当: {staff} / 操作: {operator or '不明'} / 理由: {reason})")
        extra = f" ※元のお客様のポイント残高が{short:,}pt不足したため0で止めました。" if short else ""
        for cid, body in ((old_cid, f"[売上の付け替え {today}] {detail} を "
                                    f"{new_name}(ID {new_cid}) へ付け替えました。{extra}"),
                          (new_cid, f"[売上の付け替え {today}] {detail} を "
                                    f"{prev['customer_name'] or old_cid}(ID {old_cid}) から引き取りました。")):
            if not cid:
                continue
            try:
                con.execute("INSERT INTO customer_memos(customer_id, body, updated_at) VALUES (?,?,?)",
                            (cid, body, today))
            except sqlite3.Error:
                pass
    return {"ok": True, "slip_id": slip_id, "from_id": old_cid, "from_name": prev["customer_name"],
            "to_id": new_cid, "to_name": new_name, "total": prev["total"],
            "moved": moved, "points_moved": net, "points_short": short}


def _split_by_ratio(amounts, want, total):
    """amounts を「want / total」の比率で配り、**合計がちょうど want になる**ように返す。

    ★お金(支払の内訳)はここで端数を出してはいけない。伝票の支払合計は、その伝票の
      明細合計と必ず一致していなければならないため(1円でもずれると日報が合わなくなる)。
      切り捨てた余りは、比率の端数が大きいものから1円ずつ配る(最大剰余法)。
    ※ポイントは別。あちらは「切り捨てて、余りは元の伝票に残す」(店の指定・案ア)。
    """
    if total <= 0 or want <= 0:
        return [0] * len(amounts)
    base = [a * want // total for a in amounts]
    rest = want - sum(base)
    order = sorted(range(len(amounts)), key=lambda i: (-((amounts[i] * want) % total), i))
    for i in order[:rest]:
        base[i] += 1
    return base


def slip_split_preview(con, line_id):
    """伝票分割の画面用: その明細が入っている会計の中身と、分割の可否を返す。"""
    con.row_factory = sqlite3.Row
    r = con.execute("SELECT slip_id FROM sale_lines WHERE line_id=?", (int(line_id),)).fetchone()
    if not r:
        raise ValueError("対象の明細が見つかりません")
    slip_id = r["slip_id"]
    prev = slip_reassign_preview(con, slip_id)
    lines = []
    for x in con.execute("""SELECT l.line_id, COALESCE(l.amount,0) amount,
                                   COALESCE(l.free_name, p.name) name,
                                   (SELECT COUNT(*) FROM prescriptions rx WHERE rx.sale_line_id=l.line_id) rx
                            FROM sale_lines l LEFT JOIN products p ON p.product_key=l.product_key
                            WHERE l.slip_id=? AND COALESCE(l.voided,0)=0
                            ORDER BY l.line_id""", (slip_id,)):
        lines.append({"line_id": x["line_id"], "name": x["name"], "amount": x["amount"],
                      "has_rx": bool(x["rx"])})
    pays = [{"method": x["method"], "amount": x["amount"]} for x in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (slip_id,))]
    return {"slip_id": slip_id, "slip_no": prev["slip_no"], "sold_at": prev["sold_at"],
            "customer_id": prev["customer_id"], "customer_name": prev["customer_name"],
            "total": prev["total"], "lines": lines, "payments": pays,
            "earned_points": prev["earned_points"], "used_points": prev["used_points"],
            "receivables": prev["receivables"], "receivables_paid": prev["receivables_paid"],
            # 領収書を出した後に分けると金額が変わるので、押す前に知らせる
            "receipts": len(receipt_doc_history(con, slip_id))}


def split_slip(con, p):
    """★伝票分割(2026-11-23 店の指定)。選んだ明細を**別のお客様の新しい伝票**に移す。

    店の場面: ご主人が商品A・Bをまとめて会計し、あとからBだけ奥様に付け替えたい。
    これまでの「顧客変更」は**伝票まるごと**動く作りだったため、Bを動かすつもりで
    押すとAも一緒に動き、「ご主人なし・奥様にA,B」になっていた(店の報告)。
    ★「顧客変更」はそのまま(意味を変えない)。足りなかった「**会計をまたいで明細を渡す**」
      操作をこちらに持たせる。組み替え(会計の中で分ける)との役割分担も揃う。

    ★同一顧客のまま分ける使い方は店に無いとのことなので、**渡す先は必須**。
      分割と顧客変更を1回で済ませる(2段だと「分けたまま忘れる」が起きるため)。

    分け方:
      ・支払(sale_payments) … 金額の比率で分ける。**合計は1円もずらさない**(_split_by_ratio)
      ・ポイント … 比率で切り捨て、**余りは元の伝票に残す**(店の指定・案ア)
      ・売掛 … 掛売ぶんが動く時だけ分ける。**入金済みなら断る**(入金記録とねじれるため)
      ・メガネ処方箋・在庫の記録(stock_events) … その明細と一緒に動かす
    断るケース: 取消済み / 明細を全部選んだ(それは「顧客変更」) / 同じお客様 /
      入金済みの売掛 / 売掛が2件以上ある伝票(自動で分け方を決められない)
    """
    con.row_factory = sqlite3.Row
    ids = [int(x) for x in (p.get("line_ids") or []) if str(x).strip()]
    new_cid = str(p.get("new_customer_id") or "").strip()
    staff = str(p.get("staff") or "").strip()
    reason = str(p.get("reason") or "").strip()[:200]
    operator = str(p.get("operator") or "") or None
    if not ids:
        raise ValueError("新しい伝票に移す明細を選んでください")
    if not new_cid:
        raise ValueError("渡す先のお客様を選んでください")
    if not staff:
        raise ValueError("操作した担当者を選んでください")
    if not reason:
        raise ValueError("分割の理由を入力してください")

    src = list(con.execute(
        "SELECT line_id, slip_id, product_key, COALESCE(amount,0) amount, COALESCE(voided,0) v "
        "FROM sale_lines WHERE line_id IN (%s)" % ",".join("?" * len(ids)), ids))
    if len(src) != len(ids):
        raise ValueError("対象の明細が見つかりません")
    if any(x["v"] for x in src):
        raise ValueError("取消済みの明細は移せません")
    slips = {x["slip_id"] for x in src}
    if len(slips) != 1:
        raise ValueError("同じ会計の明細どうしでないと分けられません")
    slip_id = slips.pop()

    prev = slip_reassign_preview(con, slip_id)
    old_cid = prev["customer_id"]
    if prev["voided"]:
        raise ValueError("取消済みの伝票は分けられません")
    if str(old_cid or "") == new_cid:
        raise ValueError("同じお客様です。別のお客様を選んでください")
    if prev["receivables_paid"]:
        raise ValueError("この売上の売掛には入金済みの記録があるため分けられません。"
                         "取消して正しいお客様で打ち直してください")
    new_row = con.execute("SELECT name FROM customers WHERE customer_id=?", (new_cid,)).fetchone()
    if not new_row:
        raise ValueError("渡す先のお客様が見つかりません")
    new_name = new_row["name"]

    live = list(con.execute("SELECT line_id, COALESCE(amount,0) amount FROM sale_lines "
                            "WHERE slip_id=? AND COALESCE(voided,0)=0", (slip_id,)))
    if len(src) >= len(live):
        raise ValueError("この会計の明細をすべて選んでいます。"
                         "会計ごと渡す時は「顧客変更」を使ってください")
    slip_total = sum(int(x["amount"]) for x in live)
    moved_total = sum(int(x["amount"]) for x in src)
    if slip_total <= 0:
        raise ValueError("金額が0円の会計は分けられません")

    # 売掛は伝票ごとに1件。2件以上あると、どちらをいくら分けるか自動で決められない
    recs = list(con.execute("SELECT id, customer_id, balance, product_name, bought_at "
                            "FROM receivables WHERE slip_id=? ORDER BY id", (slip_id,)))
    if len(recs) > 1:
        raise ValueError("この売上には売掛が2件以上あるため自動で分けられません。"
                         "売掛管理から直してください")

    moved_ids = [x["line_id"] for x in src]
    moved_keys = [x["product_key"] for x in src if x["product_key"]]
    pays = list(con.execute("SELECT id, method, amount FROM sale_payments WHERE slip_id=? ORDER BY id",
                            (slip_id,)))
    pay_amts = [int(x["amount"] or 0) for x in pays]
    pay_moved = _split_by_ratio(pay_amts, moved_total, sum(pay_amts) or slip_total)
    # ポイントは切り捨て、余りは元の伝票に残す(店の指定・案ア)
    moved_earned = prev["earned_points"] * moved_total // slip_total
    moved_used = prev["used_points"] * moved_total // slip_total
    net = moved_earned - moved_used

    def names_of(line_ids):
        if not line_ids:
            return None
        got = [r[0] for r in con.execute(
            "SELECT COALESCE(l.free_name, p.name) FROM sale_lines l "
            "LEFT JOIN products p ON p.product_key=l.product_key "
            "WHERE l.line_id IN (%s) ORDER BY l.line_id" % ",".join("?" * len(line_ids)), line_ids)]
        nm = "、".join(dict.fromkeys([g for g in got if g]))
        return (nm[:59] + "…") if len(nm) > 60 else (nm or None)

    moved_names = names_of(moved_ids)
    stay_ids = [x["line_id"] for x in live if x["line_id"] not in set(moved_ids)]
    today = datetime.date.today().isoformat()
    short = 0
    with write_lock(con):
        cur = con.execute("""INSERT INTO sales_slips(customer_id,staff_code,staff_name,store_code,sold_at,
                                                     pay_method,credit_kind,motive,place,
                                                     earned_points,used_points,receipt_note)
                             SELECT ?,staff_code,staff_name,store_code,sold_at,
                                    pay_method,credit_kind,motive,place,?,?,receipt_note
                             FROM sales_slips WHERE slip_id=?""",
                          (new_cid, moved_earned or None, moved_used or None, slip_id))
        new_slip = cur.lastrowid
        con.execute("UPDATE sales_slips SET earned_points=?, used_points=? WHERE slip_id=?",
                    ((prev["earned_points"] - moved_earned) or None,
                     (prev["used_points"] - moved_used) or None, slip_id))
        con.execute("UPDATE sale_lines SET slip_id=? WHERE line_id IN (%s)" % ",".join("?" * len(moved_ids)),
                    [new_slip] + moved_ids)
        # 支払の内訳を分ける(動いたぶんを新しい伝票へ。元は残りに書き換える)
        pays_out = []
        for row, mv in zip(pays, pay_moved):
            keep = int(row["amount"] or 0) - mv
            if mv > 0:
                con.execute("INSERT INTO sale_payments(slip_id,method,amount) VALUES (?,?,?)",
                            (new_slip, row["method"], mv))
                pays_out.append({"method": row["method"], "amount": mv})
            if keep > 0:
                con.execute("UPDATE sale_payments SET amount=? WHERE id=?", (keep, row["id"]))
            else:
                con.execute("DELETE FROM sale_payments WHERE id=?", (row["id"],))
        # 掛売ぶんが動くなら売掛も分ける(入金済みは上で断っている)
        kake = sum(mv for row, mv in zip(pays, pay_moved) if (row["method"] or "") == "掛売")
        recv_moved = 0
        if kake > 0 and recs:
            r0 = recs[0]
            keep = int(r0["balance"] or 0) - kake
            con.execute("""INSERT INTO receivables(customer_id,product_name,bought_at,down_payment,
                                                   balance,last_paid_at,slip_id)
                           VALUES (?,?,?,?,?,?,?)""",
                        (new_cid, moved_names, r0["bought_at"], 0, kake, None, new_slip))
            con.execute("""INSERT INTO receivable_entries
                             (customer_id,entry_type,entry_date,product_name,amount,paid,slip_id)
                           VALUES (?,?,?,?,?,?,?)""",
                        (new_cid, "掛売", r0["bought_at"], moved_names, kake, None, new_slip))
            if keep > 0:
                con.execute("UPDATE receivables SET balance=?, product_name=? WHERE id=?",
                            (keep, names_of(stay_ids), r0["id"]))
                con.execute("""UPDATE receivable_entries SET amount=?, product_name=?
                               WHERE slip_id=? AND customer_id=? AND entry_type='掛売'""",
                            (keep, names_of(stay_ids), slip_id, old_cid))
            else:
                con.execute("DELETE FROM receivables WHERE id=?", (r0["id"],))
                con.execute("DELETE FROM receivable_entries WHERE slip_id=? AND customer_id=? "
                            "AND entry_type='掛売'", (slip_id, old_cid))
            recv_moved = kake
        # 処方箋と在庫の記録は、その明細と一緒に動かす(どの会計のものか辿れるように)
        con.execute("UPDATE prescriptions SET customer_id=? WHERE sale_line_id IN (%s)"
                    % ",".join("?" * len(moved_ids)), [new_cid] + moved_ids)
        if moved_keys:
            con.execute("UPDATE stock_events SET ref_slip_id=? WHERE ref_slip_id=? AND product_key IN (%s)"
                        % ",".join("?" * len(moved_keys)), [new_slip, slip_id] + moved_keys)
        # ポイントの残高と履歴。★元の履歴行は書き換えず、**動いたぶんの調整行**を足す
        #   (一部だけ動くので行を移せない。「なぜ減ったか」が履歴で説明できることが大事)
        if net and old_cid:
            bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (old_cid,)).fetchone()
            newbal = int((bal["balance"] if bal else 0) or 0) - net
            if newbal < 0:
                short = -newbal
                newbal = 0
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (old_cid, newbal, today))
            d = -net
            con.execute("""INSERT INTO point_transactions
                             (customer_id,tx_type,points,add_points,use_points,balance,
                              product_name,ref_slip_id,occurred_at)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (old_cid, "伝票分割", d, d if d > 0 else None, -d if d < 0 else None, newbal,
                         (f"伝票分割: {prev['sold_at']} の {moved_names or '明細'} を {new_name} 様へ"
                          + (f" ※残高不足のため{short:,}ptは戻せませんでした" if short else ""))[:100],
                         slip_id, today))
        if moved_earned or moved_used:
            bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (new_cid,)).fetchone()
            run = int((bal["balance"] if bal else 0) or 0)
            if moved_used:
                run -= moved_used
                con.execute("""INSERT INTO point_transactions(customer_id,tx_type,points,use_points,
                                                              balance,product_name,ref_slip_id,occurred_at)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (new_cid, "使用", moved_used, moved_used, run,
                             f"伝票分割: {prev['sold_at']} の {moved_names or '明細'}"[:100], new_slip, prev["sold_at"]))
            if moved_earned:
                run += moved_earned
                con.execute("""INSERT INTO point_transactions(customer_id,tx_type,points,add_points,
                                                              balance,product_name,ref_slip_id,occurred_at)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (new_cid, "加算", moved_earned, moved_earned, run,
                             f"伝票分割: {prev['sold_at']} の {moved_names or '明細'}"[:100], new_slip, prev["sold_at"]))
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (new_cid, run, today))
        # 両方のお客様にメモを残す(どちらの画面を見ても経緯が分かるように)
        detail = (f"{prev['sold_at']} の {moved_names or '明細'} ¥{moved_total:,}({len(moved_ids)}件)"
                  f"(担当: {staff} / 操作: {operator or '不明'} / 理由: {reason})")
        extra = f" ※元のお客様のポイント残高が{short:,}pt不足したため0で止めました。" if short else ""
        for cid, body in ((old_cid, f"[伝票分割 {today}] {detail} を {new_name}(ID {new_cid}) へ"
                                    f"分けて渡しました(伝票 {slip_id} → {new_slip})。{extra}"),
                          (new_cid, f"[伝票分割 {today}] {detail} を "
                                    f"{prev['customer_name'] or old_cid}(ID {old_cid}) から"
                                    f"受け取りました(伝票 {new_slip})。")):
            if not cid:
                continue
            try:
                con.execute("INSERT INTO customer_memos(customer_id, body, updated_at) VALUES (?,?,?)",
                            (cid, body, today))
            except sqlite3.Error:
                pass
    return {"ok": True, "slip_id": slip_id, "new_slip_id": new_slip,
            "from_id": old_cid, "from_name": prev["customer_name"],
            "to_id": new_cid, "to_name": new_name,
            "moved_total": moved_total, "stay_total": slip_total - moved_total,
            "moved_count": len(moved_ids), "stay_count": len(stay_ids),
            "moved_names": moved_names, "payments": pays_out,
            "points_moved": net, "points_short": short, "receivable_moved": recv_moved,
            "receipts": len(receipt_doc_history(con, slip_id))}


def void_sale_line(con, line_id, operator=None, staff=None, reason=None, refund_method=None):
    """明細1行を取消(訂正/一部返品)。集計・履歴から除外し、在庫品なら在庫に戻す。
    最終正データのみ表示する方針のため、取消済み行は各画面に出さない。

    記録する3点(電子帳簿保存法の訂正削除履歴・店舗の内部統制):
      operator … ログインユーザー(サーバーが認証情報から入れる。詐称できない)
      staff    … 取消操作をした担当者(レジと同じワンタップ選択。実務の記録)※必須
      reason   … 取消理由 ※必須
    """
    line_id = int(line_id)
    now, op, stf, rsn, rm = _void_record(operator, staff, reason, refund_method)  # 先に検証
    with write_lock(con):   # 二重取消・在庫戻しとポイント調整の競合を防ぐ
        row = con.execute("SELECT voided FROM sale_lines WHERE line_id=?", (line_id,)).fetchone()
        if not row:
            raise ValueError("対象の明細が見つかりません")
        if row[0]:
            return {"line_id": line_id, "already": True}
        lr = con.execute("SELECT slip_id, COALESCE(amount,0) FROM sale_lines WHERE line_id=?",
                         (line_id,)).fetchone()
        _restock_line(con, line_id)
        con.execute("""UPDATE sale_lines SET voided=1, voided_at=?, voided_by=?, voided_staff=?,
                              voided_reason=?, refund_method=? WHERE line_id=?""",
                    (now, op, stf, rsn, rm, line_id))
        # 付与ptを取り消し、使用ptを戻す(取り消した金額の割合で按分)
        pts = _reverse_points_for_void(con, lr[0], lr[1], rsn) if lr else None
        # ★売掛には触らない(3ルールの3番目)。売掛は伝票単位で起票しているので、
        #   1行だけ取り消した時にいくら減らすべきかを自動で決められない。
        #   ただし**残っていることは必ず知らせる**(黙っていると請求してしまう)。
        recv = slip_receivable_count(con, lr[0]) if lr else {"count": 0, "amount": 0}
    return {"line_id": line_id, "voided": True, "voided_at": now, "refund_method": rm,
            "voided_by": op, "voided_staff": stf, "voided_reason": rsn, "points": pts,
            "receivables": recv}


def correct_sale_line_amount(con, line_id, new_amount, operator=None, staff=None, reason=None):
    """★売上明細の金額を訂正する(2026-11-07 店の指定)。「売った金額が違っていた」用。

    それまでは**取消して打ち直す**しか手が無く、掛売だと入金の記録が2件並んで
    「二重に受け取ったのか」と分からなくなっていた(店の指摘)。

    やること:
      ・**明細の金額そのものを直す**(領収書・保証書・購入履歴がすべてそろう)
      ・差額を**売掛の残高から引く**。入金には**一切触らない**
      ・ポイント・買上累計を差額ぶん調整する
      ・**元の金額・担当者・理由を必ず記録に残す**(電子帳簿保存法。取消と同じ)

    ★差額の吸収は「売掛 → ポイント」の順(2026-11-29 店の指定で追加)。
      店の場面:「割引金額で入力すべきところを定価のまま決済した。支払いはお客様のポイント」。
      それまでは**現金を返す時と同じ扱いで断っていた**が、**ポイントで返すなら現金は
      1円も動かない**ので断る理由が無かった。使ったポイントを上限に差額を返す。
      これで取消の記録をお客様の購入履歴に残さずに直せる(この機能を作った狙いそのもの)。

    断る場合(どれも「取消して打ち直す」が正しい場面):
      ・取消済みの明細
      ・**売掛でもポイントでも吸収しきれない**(＝お客様に現金を返す必要がある)
        ★返金が絡む訂正は、返金方法・現金締め・ドロワーの扱いが取消と同じになるので、
          取消の仕組みをそのまま使う方が確実。中途半端に真似ると現金が合わなくなる。
      ・金額が変わらない / 負の金額

    ★「何を売ったかが違う」時はこれではなく取消を使うこと(商品そのものは変えない)。
    """
    line_id = int(line_id)
    staff = str(staff or "").strip()
    reason = str(reason or "").strip()[:200]
    if not staff:
        raise ValueError("訂正した担当者を選んでください")
    if not reason:
        raise ValueError("訂正の理由を入力してください")
    try:
        new_amount = int(str(new_amount).replace(",", "").strip())
    except (TypeError, ValueError):
        raise ValueError("金額を数字で入力してください")
    if new_amount < 0:
        raise ValueError("金額は0以上で入力してください")
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    con.row_factory = sqlite3.Row
    with write_lock(con):
        r = con.execute("""SELECT l.line_id, l.slip_id, COALESCE(l.amount,0) amount,
                                  COALESCE(l.voided,0) voided, s.sold_at
                           FROM sale_lines l JOIN sales_slips s ON s.slip_id=l.slip_id
                           WHERE l.line_id=?""", (line_id,)).fetchone()
        if not r:
            raise ValueError("対象の明細が見つかりません")
        if r["voided"]:
            raise ValueError("取消済みの明細は訂正できません")
        old = int(r["amount"] or 0)
        if new_amount == old:
            raise ValueError("金額が変わっていません")
        diff = old - new_amount          # 正=減額 / 負=増額
        slip_id = r["slip_id"]
        recv = con.execute("""SELECT id, COALESCE(balance,0) bal FROM receivables
                              WHERE slip_id=? ORDER BY id""", (slip_id,)).fetchall()
        recv_total = sum(int(x["bal"] or 0) for x in recv)
        # ★差額は「売掛 → ポイント」の順に吸収する(2026-11-29)
        used_pt = int(con.execute("SELECT COALESCE(used_points,0) FROM sales_slips WHERE slip_id=?",
                                  (slip_id,)).fetchone()[0] or 0)
        recv_apply = min(diff, recv_total) if diff > 0 else 0
        pt_apply = min(diff - recv_apply, used_pt) if diff > 0 else 0
        rest = diff - recv_apply - pt_apply if diff > 0 else 0
        if rest > 0:
            # ★売掛でもポイントでも吸収できない＝現金を返す必要がある。返金は取消の
            #   仕組みに任せる(現金締めの扱いが取消と同じでないと、その日の現金が合わない)
            raise ValueError(
                f"この訂正にはお客様への返金 ¥{rest:,} が必要です。"
                + (f"（売掛から ¥{recv_apply:,}、ポイントで ¥{pt_apply:,} は引けますが足りません）"
                   if (recv_apply or pt_apply) else "")
                + "返金がある場合は「取消」してから正しい金額で打ち直してください"
                "（返金方法を選べて、その日の現金締めにも正しく反映されます）")
        # ★ポイントは**金額を書き換える前**に調整する。按分の分母に元の会計金額を使うため
        pts = _points_for_amount_correction(con, slip_id, diff, pt_apply,
                                            "金額の訂正: " + reason) if diff > 0 else None
        applied = 0
        if diff > 0:                     # 減額: 古い売掛から順に引く
            left = recv_apply
            for x in recv:
                if left <= 0:
                    break
                take = min(left, int(x["bal"] or 0))
                if take <= 0:
                    continue
                con.execute("UPDATE receivables SET balance=balance-? WHERE id=?", (take, x["id"]))
                left -= take
                applied += take
        elif recv:                       # 増額: 売掛がある会計なら、その売掛を増やす
            con.execute("UPDATE receivables SET balance=balance+? WHERE id=?", (-diff, recv[0]["id"]))
            applied = diff               # マイナス(増えた分)
        else:
            # ★増額なのに売掛が無い＝増えたぶんをどう受け取ったかが決められない
            #   (2026-11-29 に気づいて止めた)。それまでは黙って通していたため、
            #   **明細は¥120,000・支払の内訳は¥100,000**という伝票ができ、
            #   日報の「売上」と「支払方法別の内訳」が合わなくなっていた。
            raise ValueError(
                f"増えたぶん ¥{-diff:,} をどう受け取ったかが決められません"
                "（この会計には売掛がありません）。"
                "「取消」してから正しい金額で打ち直してください")
        con.execute("UPDATE sale_lines SET amount=? WHERE line_id=?", (new_amount, line_id))
        # ★支払の内訳も合わせる(2026-11-29 動作確認で見つけた不具合)。
        #   それまで sale_payments を直しておらず、金額を訂正しても支払内訳は元の金額の
        #   ままだった。そのため**日報の「売上」と「支払方法別の内訳」が食い違っていた**
        #   (¥100,000の掛売を¥80,000に訂正しても、内訳は掛売¥100,000のまま)。
        #   伝票の支払合計は明細合計と必ず一致していなければならない。
        #   applied は減額なら正・増額なら負なので、掛売はそのぶん逆に動かす
        _apply_payment_delta(con, slip_id, {"掛売": -applied, "ポイント": -pt_apply})
        con.execute("""INSERT INTO sale_line_corrections
                         (line_id,slip_id,old_amount,new_amount,corrected_at,corrected_by,
                          corrected_staff,reason,recv_applied,point_applied)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (line_id, slip_id, old, new_amount, now,
                     str(operator or "") or None, staff, reason, applied, pt_apply))
    return {"line_id": line_id, "slip_id": slip_id, "old_amount": old, "new_amount": new_amount,
            "diff": diff, "receivable_applied": applied, "point_applied": pt_apply,
            "corrected_at": now,
            "corrected_staff": staff, "reason": reason, "points": pts,
            "same_day": str(now)[:10] == str(r["sold_at"] or "")[:10]}


def line_amend_preview(con, line_id):
    """★金額を訂正する画面の下調べ(2026-11-29 店の報告)。

    それまで画面は「→ ¥15,300 減ります(**売掛の残高から引きます**)」と**決め打ち**で出しており、
    ポイント払いの会計でも「売掛から引く」と書かれていた(実際はポイントで返る)。
    押す前に**実際の返し方**を出せるよう、その会計の売掛残高と使ったポイントを返す。
    """
    con.row_factory = sqlite3.Row
    r = con.execute("""SELECT l.line_id, l.slip_id, COALESCE(l.amount,0) amount,
                              COALESCE(l.voided,0) voided, s.sold_at,
                              COALESCE(s.used_points,0) used_points
                       FROM sale_lines l JOIN sales_slips s ON s.slip_id=l.slip_id
                       WHERE l.line_id=?""", (int(line_id),)).fetchone()
    if not r:
        raise ValueError("対象の明細が見つかりません")
    recv = int(con.execute("SELECT COALESCE(SUM(balance),0) FROM receivables WHERE slip_id=?",
                           (r["slip_id"],)).fetchone()[0] or 0)
    pays = [{"method": x["method"], "amount": int(x["amount"] or 0)} for x in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (r["slip_id"],))]
    return {"line_id": r["line_id"], "slip_id": r["slip_id"], "amount": r["amount"],
            "voided": bool(r["voided"]), "sold_at": r["sold_at"],
            "receivable_total": recv, "used_points": int(r["used_points"] or 0),
            "payments": pays}


def _apply_payment_delta(con, slip_id, deltas):
    """伝票の支払内訳を増減させる。deltas = {"掛売": -20000, "ポイント": -5000} 等。

    ★伝票の支払合計は、その伝票の明細合計と必ず一致していなければならない
      (1円でもずれると日報の「売上」と「支払方法別の内訳」が食い違う)。
      金額の訂正・支払方法の訂正から呼ぶ。
    """
    for method, d in (deltas or {}).items():
        d = int(d or 0)
        if not d:
            continue
        row = con.execute("SELECT id, amount FROM sale_payments WHERE slip_id=? AND method=? "
                          "ORDER BY id", (slip_id, method)).fetchone()
        if row:
            left = int(row["amount"] or 0) + d
            if left > 0:
                con.execute("UPDATE sale_payments SET amount=? WHERE id=?", (left, row["id"]))
            else:
                con.execute("DELETE FROM sale_payments WHERE id=?", (row["id"],))
        elif d > 0:
            con.execute("INSERT INTO sale_payments(slip_id,method,amount) VALUES (?,?,?)",
                        (slip_id, method, d))


def _points_for_amount_correction(con, slip_id, diff, refund_pt, reason):
    """★金額を訂正した時のポイント調整(2026-11-29)。取消の按分とは分けて考える。

      付与pt … **減った金額の割合で取り消す**(売った金額が減ったぶんは付けない)
      使用pt … **返金に充てた分だけ戻す**(按分ではない。払いすぎたぶんを返すため)

    ★取消(_reverse_points_for_void)は「商品の一部を返した」ので使用ptも按分で戻すが、
      金額の訂正は「値段が違っていた」なので、差額ぶんをそのまま返すのが正しい。
      ここを按分にすると、例えば2万pt使って10万円の会計を8万円に直した時に
      4千ptしか戻らず、お客様が1万6千円ぶん損をする。
    ★伝票の付与/使用ptも減らす(後からこの伝票を分割・取消した時に二重に動かさないため)。
    """
    s = con.execute("""SELECT customer_id, COALESCE(earned_points,0), COALESCE(used_points,0)
                       FROM sales_slips WHERE slip_id=?""", (int(slip_id),)).fetchone()
    if not s:
        return None
    cid, earned, used = str(s[0] or ""), int(s[1] or 0), int(s[2] or 0)
    if not cid:
        return None
    orig = int(con.execute("SELECT COALESCE(SUM(amount),0) FROM sale_lines WHERE slip_id=?",
                           (int(slip_id),)).fetchone()[0] or 0)
    ratio = min(1.0, max(0.0, int(diff or 0) / orig)) if orig > 0 else 0.0
    earned_rev = int(round(earned * ratio))
    used_res = min(int(refund_pt or 0), used)
    if earned_rev == 0 and used_res == 0:
        return None
    bal_row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?", (cid,)).fetchone()
    bal = int(bal_row[0] or 0) if bal_row else 0
    delta = used_res - earned_rev
    newbal = max(0, bal + delta)          # 0未満にしない(残高不足の判定が分かりにくくなる)
    applied = newbal - bal
    today = datetime.date.today().isoformat()
    con.execute("""INSERT INTO point_transactions
                     (customer_id,tx_type,points,add_points,use_points,balance,product_name,
                      ref_slip_id,occurred_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (cid, "金額訂正", abs(applied),
                 applied if applied > 0 else None, -applied if applied < 0 else None,
                 newbal, f"金額訂正: {reason}"[:100], int(slip_id), today))
    con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                   ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                     updated_at=excluded.updated_at""", (cid, newbal, today))
    con.execute("UPDATE sales_slips SET earned_points=?, used_points=? WHERE slip_id=?",
                ((earned - earned_rev) or None, (used - used_res) or None, int(slip_id)))
    return {"earned_reversed": earned_rev, "used_restored": used_res,
            "delta": applied, "balance": newbal, "clamped": applied != delta}


def slip_payments_preview(con, slip_id):
    """支払方法の訂正の画面用: その会計の支払内訳と、直せるかどうかを返す。"""
    con.row_factory = sqlite3.Row
    prev = slip_reassign_preview(con, slip_id)
    pays = [{"method": r["method"], "amount": int(r["amount"] or 0)} for r in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (int(slip_id),))]
    rec = con.execute("""SELECT COUNT(*) n, SUM(CASE WHEN COALESCE(last_paid_at,'')<>'' THEN 1 ELSE 0 END) paid
                         FROM receivables WHERE slip_id=?""", (int(slip_id),)).fetchone()
    bal = con.execute("SELECT balance FROM point_balances WHERE customer_id=?",
                      (prev["customer_id"],)).fetchone() if prev["customer_id"] else None
    return {"slip_id": prev["slip_id"], "sold_at": prev["sold_at"], "total": prev["total"],
            "customer_id": prev["customer_id"], "customer_name": prev["customer_name"],
            "voided": prev["voided"], "payments": pays, "methods": PAY_METHODS,
            "used_points": prev["used_points"], "point_balance": int((bal[0] if bal else 0) or 0),
            "receivables": int(rec["n"] or 0), "receivables_paid": int(rec["paid"] or 0)}


def correct_slip_payments(con, p):
    """★支払方法の訂正(2026-11-29 店の指定)。「現金で受け取ったのにクレジットで打った」等。

    それまで支払方法を後から直す手が無く、**取消して打ち直す**しかなかった。
    取消はお客様の購入履歴に記録が残り、レジも打ち直すので、打ち間違いには重すぎた。

    ★歯止めは金額の訂正・組み替え・伝票分割と同じ:**合計は1円も変えられない**。
      合計が動かないので**売上・日報の金額・ポイントの付与・買上累計は一切動かない**。
      変わるのは「どの方法で受け取ったか」の内訳だけ。金額そのものが違う時は
      「金額を訂正」、売った中身が違う時は「明細を組み替え」。役割を分けている。

    ★締めた日の扱いについて(ほかの訂正と考え方が違う点):
      金額の訂正は「あとで実際にお金が動いた」ので、売った日は変えず訂正した日に差額を出す。
      支払方法の訂正は**お金は動いていない**。その日に受け取った方法が最初から違って
      記録されていただけなので、**売った日の内訳をその場で直す**のが正しい姿になる。
      **その日の売上合計は変わらない**ので、税理士と決めた「締めた日の日報は後から
      変えない」(＝売上金額を変えない)には触れない。画面でもそう伝える。

    掛売・ポイントが絡む時だけ、残高が動くので追加の決まりを置く:
      ・掛売 … 増減に合わせて売掛を作る/消す/増減する。**入金済みなら断る**
        (入金の記録とねじれるため。取消して打ち直す)
      ・ポイント … 増減ぶんを残高から引く/戻す。**残高が足りなければ断る**
    """
    con.row_factory = sqlite3.Row
    slip_id = int(p.get("slip_id") or 0)
    staff = str(p.get("staff") or "").strip()
    reason = str(p.get("reason") or "").strip()[:200]
    if not slip_id:
        raise ValueError("対象の会計が指定されていません")
    if not staff:
        raise ValueError("訂正した担当者を選んでください")
    if not reason:
        raise ValueError("訂正の理由を入力してください")
    prev = slip_reassign_preview(con, slip_id)
    if prev["voided"]:
        raise ValueError("取消済みの伝票は訂正できません")
    total = int(prev["total"] or 0)
    if total <= 0:
        raise ValueError("金額が0円の会計は訂正できません")

    before = [{"method": r["method"], "amount": int(r["amount"] or 0)} for r in con.execute(
        "SELECT method, amount FROM sale_payments WHERE slip_id=? ORDER BY id", (slip_id,))]
    after = []
    for x in (p.get("payments") or []):
        m = str(x.get("method") or "").strip()
        try:
            a = int(str(x.get("amount") or 0).replace(",", "").strip())
        except (TypeError, ValueError):
            raise ValueError("金額は数字で入力してください")
        if a <= 0:
            continue
        if m not in PAY_METHODS:
            raise ValueError(f"支払方法「{m}」は選べません")
        after.append({"method": m, "amount": a})
    if not after:
        raise ValueError("支払方法を1つ以上入れてください")
    got = sum(x["amount"] for x in after)
    if got != total:
        raise ValueError(f"支払の合計が会計の金額と合いません（支払 ¥{got:,} / 会計 ¥{total:,}）。"
                         "金額そのものを直す時は「金額を訂正」を使ってください")
    def by_method(rows):
        d = {}
        for x in rows:
            d[x["method"]] = d.get(x["method"], 0) + int(x["amount"] or 0)
        return d
    b, a = by_method(before), by_method(after)
    if b == a:
        raise ValueError("支払方法が変わっていません")

    # 掛売の増減。入金済みなら触らせない(入金の記録とねじれるため)
    d_kake = a.get("掛売", 0) - b.get("掛売", 0)
    recs = list(con.execute("SELECT id, COALESCE(balance,0) bal, product_name, bought_at, last_paid_at "
                            "FROM receivables WHERE slip_id=? ORDER BY id", (slip_id,)))
    if d_kake and any((x["last_paid_at"] or "") for x in recs):
        raise ValueError("この売上の売掛には入金済みの記録があるため、掛売の金額は訂正できません。"
                         "取消して打ち直してください")
    if d_kake < 0 and sum(int(x["bal"] or 0) for x in recs) < -d_kake:
        raise ValueError("売掛の残高が足りないため掛売を減らせません（すでに消し込まれています）。"
                         "取消して打ち直してください")
    # ポイントの増減。足りなければ断る
    cid = prev["customer_id"]
    d_pt = a.get("ポイント", 0) - b.get("ポイント", 0)
    bal_row = con.execute("SELECT balance FROM point_balances WHERE customer_id=?",
                          (cid,)).fetchone() if cid else None
    bal = int((bal_row[0] if bal_row else 0) or 0)
    if d_pt > 0:
        if not cid:
            raise ValueError("お客様が紐づいていない会計では、ポイント払いに訂正できません")
        if bal < d_pt:
            raise ValueError(f"ポイントが足りません（必要 {d_pt:,}pt / 残高 {bal:,}pt）")

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    today = datetime.date.today().isoformat()
    with write_lock(con):
        con.execute("DELETE FROM sale_payments WHERE slip_id=?", (slip_id,))
        for x in after:
            con.execute("INSERT INTO sale_payments(slip_id,method,amount) VALUES (?,?,?)",
                        (slip_id, x["method"], x["amount"]))
        # 売掛を合わせる
        if d_kake > 0:
            if recs:
                con.execute("UPDATE receivables SET balance=balance+? WHERE id=?", (d_kake, recs[0]["id"]))
                con.execute("""UPDATE receivable_entries SET amount=COALESCE(amount,0)+?
                               WHERE slip_id=? AND entry_type='掛売'""", (d_kake, slip_id))
            else:
                nm = con.execute("""SELECT GROUP_CONCAT(COALESCE(l.free_name,pr.name),'、')
                                    FROM sale_lines l LEFT JOIN products pr ON pr.product_key=l.product_key
                                    WHERE l.slip_id=? AND COALESCE(l.voided,0)=0""",
                                 (slip_id,)).fetchone()[0]
                con.execute("""INSERT INTO receivables(customer_id,product_name,bought_at,down_payment,
                                                       balance,last_paid_at,slip_id)
                               VALUES (?,?,?,?,?,?,?)""",
                            (cid, nm, prev["sold_at"], 0, d_kake, None, slip_id))
                con.execute("""INSERT INTO receivable_entries
                                 (customer_id,entry_type,entry_date,product_name,amount,paid,slip_id)
                               VALUES (?,?,?,?,?,?,?)""",
                            (cid, "掛売", prev["sold_at"], nm, d_kake, None, slip_id))
        elif d_kake < 0:
            left = -d_kake
            for x in recs:
                if left <= 0:
                    break
                take = min(left, int(x["bal"] or 0))
                newbal = int(x["bal"] or 0) - take
                if newbal > 0:
                    con.execute("UPDATE receivables SET balance=? WHERE id=?", (newbal, x["id"]))
                else:
                    con.execute("DELETE FROM receivables WHERE id=?", (x["id"],))
                left -= take
            if not con.execute("SELECT 1 FROM receivables WHERE slip_id=?", (slip_id,)).fetchone():
                con.execute("DELETE FROM receivable_entries WHERE slip_id=? AND entry_type='掛売'",
                            (slip_id,))
        # ★ポイントを使う会計に変わったら、付与した分を取り消す(2026-11-29)。
        #   店の決まり(宝飾ナビと同じ運用・設定 point_use_no_grant)で
        #   「ポイントを使った会計には付与しない」ことになっているため、
        #   直したあとも付与が残っていると、もらえないはずのポイントが残ってしまう。
        #   ★逆(ポイントをやめた)は自動で付け直さない——会計時の倍率(2倍デー等)が
        #     残っていないので、勝手に計算すると違う数を付けかねない。画面で知らせる。
        earned_rev = 0
        if cid and point_settings(con)["point_use_no_grant"] \
                and a.get("ポイント", 0) > 0 and b.get("ポイント", 0) == 0:
            earned_rev = int(prev["earned_points"] or 0)
        grant_note = bool(cid and b.get("ポイント", 0) > 0 and a.get("ポイント", 0) == 0
                          and point_settings(con)["point_use_no_grant"])
        # ポイントを合わせる(増=使ったので引く / 減=使わなかったので戻す)。
        # 残高への増減は「使った分」＋「取り消す付与分」を1件にまとめて記録する
        if (d_pt or earned_rev) and cid:
            drop = d_pt + earned_rev          # 残高から引く合計(マイナスなら戻る)
            newbal = max(0, bal - drop)
            con.execute("""INSERT INTO point_balances(customer_id,balance,updated_at) VALUES (?,?,?)
                           ON CONFLICT(customer_id) DO UPDATE SET balance=excluded.balance,
                             updated_at=excluded.updated_at""", (cid, newbal, today))
            con.execute("""INSERT INTO point_transactions
                             (customer_id,tx_type,points,add_points,use_points,balance,
                              product_name,ref_slip_id,occurred_at)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (cid, "支払訂正", abs(drop),
                         -drop if drop < 0 else None, drop if drop > 0 else None, newbal,
                         (f"支払方法の訂正: {reason}"
                          + (f"（ポイントを使う会計になったため付与{earned_rev:,}ptを取消）"
                             if earned_rev else ""))[:100], slip_id, today))
            con.execute("UPDATE sales_slips SET used_points=?, earned_points=? WHERE slip_id=?",
                        ((int(prev["used_points"] or 0) + d_pt) or None,
                         (int(prev["earned_points"] or 0) - earned_rev) or None, slip_id))
        # 伝票の見出しの支払方法も合わせる(レシート・一覧の表示に使っている)
        con.execute("UPDATE sales_slips SET pay_method=? WHERE slip_id=?",
                    (after[0]["method"] if len(after) == 1 else "併用", slip_id))
        con.execute("""INSERT INTO slip_payment_corrections
                         (slip_id,corrected_at,corrected_by,corrected_staff,reason,
                          before_json,after_json,total)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (slip_id, now, str(p.get("operator") or "") or None, staff, reason,
                     json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                     total))
    return {"ok": True, "slip_id": slip_id, "total": total,
            "before": before, "after": after,
            "receivable_delta": d_kake, "point_delta": d_pt,
            "earned_reversed": earned_rev,
            # ポイントをやめた会計は、付与を自動で付け直さない(会計時の倍率が残っていないため)
            "grant_note": grant_note,
            "corrected_at": now, "corrected_staff": staff, "reason": reason,
            "same_day": str(now)[:10] == str(prev["sold_at"] or "")[:10]}


def slip_lines_for_regroup(con, line_id):
    """組み替えの画面用: その明細と、同じ会計の他の明細(取消済みを除く)を返す。
    まとめたい行を画面で選べるようにするため。"""
    con.row_factory = sqlite3.Row
    r = con.execute("SELECT slip_id FROM sale_lines WHERE line_id=?", (int(line_id),)).fetchone()
    if not r:
        raise ValueError("対象の明細が見つかりません")
    rows = []
    for x in con.execute("""SELECT l.line_id, l.product_key, COALESCE(l.amount,0) amount,
                                   COALESCE(l.free_name, p.name) name, p.product_no,
                                   COALESCE(p.is_consignment,0) consign,
                                   COALESCE(p.consign_settled,0) settled,
                                   p.supplier,
                                   (SELECT COUNT(*) FROM prescriptions rx WHERE rx.sale_line_id=l.line_id) rx
                            FROM sale_lines l LEFT JOIN products p ON p.product_key=l.product_key
                            WHERE l.slip_id=? AND COALESCE(l.voided,0)=0
                            ORDER BY l.line_id""", (r["slip_id"],)):
        rows.append({"line_id": x["line_id"], "name": x["name"], "amount": x["amount"],
                     "product_no": x["product_no"], "consign": bool(x["consign"]),
                     "settled": bool(x["settled"]), "supplier": x["supplier"],
                     "has_rx": bool(x["rx"])})
    return {"slip_id": r["slip_id"], "lines": rows}


def regroup_sale_lines(con, p):
    """★明細の組み替え(2026-11-18 店の指定)。1点を2点に分ける / 3点を2点にまとめる。

    店の場面: 440,000円のペンダントネックレスを、後日ペンダント30万・ネックレス14万に
    分けたい。逆に3点を2点にまとめたいこともある。**レジの打ち直しは手間**なので、
    購入履歴から組み替えられるようにする。

    ★歯止めは1つ:**合計が1円でも変わってはいけない**。
      合計が動かないので、売上・日報・売掛・ポイント・買上累計は**一切動かない**
      (金額そのものを変えたい時は correct_sale_line_amount を使う。役割を分けている)。

    受託品の扱い(店の場面はどちらも受託品):
      ・行が増える … 画面の「**商品を選ぶ**」で**既にある商品**(宝飾ナビから引き継いだ古い
        受託品も可)を割り当てる。空なら**新しい受託品を作る**(メーカーは元と同じ)
        ★割り当てた商品は「番号を紐づけ」と同じ守りを通す:**在庫から落とす**／
          **すでに売れている品・別の明細に付いている品は断る**(2026-11-18 店の報告で追加)
      ・行が減る   … 使われなくなった受託品は、**未精算なら消す**。
        **精算済み(原価が入っている)なら消さずに残す**——納品書と突き合わせた記録なので、
        勝手に消してはいけない。残した分は戻り値で知らせる
    ★消えた明細は voided=1 にするが void_kind='組み替え' を付ける。集計から外す仕組みは
      取消と同じものを使い(あちこちの合計を直さずに済む)、**日報の返品行には出さない**
      (合計は残った行で保たれているので、返品のマイナスを立てると二重に減る)。
    """
    con.row_factory = sqlite3.Row
    ids = [int(x) for x in (p.get("line_ids") or []) if str(x).strip()]
    rows_in = p.get("rows") or []
    staff = str(p.get("staff") or "").strip()
    reason = str(p.get("reason") or "").strip()[:200]
    if not ids:
        raise ValueError("組み替える明細が選ばれていません")
    if not rows_in:
        raise ValueError("組み替えたあとの内訳を入れてください")
    if not staff:
        raise ValueError("組み替えた担当者を選んでください")
    if not reason:
        raise ValueError("組み替えの理由を入力してください")

    src = list(con.execute(
        "SELECT l.line_id, l.slip_id, l.product_key, COALESCE(l.amount,0) amount, l.tax_rate, "
        "       COALESCE(l.free_name, pr.name) name, pr.supplier, "
        "       COALESCE(pr.is_consignment,0) consign, COALESCE(pr.consign_settled,0) settled, "
        "       (SELECT COUNT(*) FROM prescriptions rx WHERE rx.sale_line_id=l.line_id) rx "
        "FROM sale_lines l LEFT JOIN products pr ON pr.product_key=l.product_key "
        "WHERE l.line_id IN (%s)" % ",".join("?" * len(ids)), ids))
    if len(src) != len(ids):
        raise ValueError("対象の明細が見つかりません")
    if any(x["rx"] for x in src):
        raise ValueError("メガネの処方箋が紐づいた明細は組み替えられません"
                         "（紐付けが切れるため。取消して打ち直してください）")
    slips = {x["slip_id"] for x in src}
    if len(slips) != 1:
        raise ValueError("同じ会計の明細どうしでないと組み替えられません")
    slip_id = slips.pop()
    if con.execute("SELECT COALESCE(voided,0) FROM sale_lines WHERE line_id IN (%s) AND COALESCE(voided,0)=1"
                   % ",".join("?" * len(ids)), ids).fetchone():
        raise ValueError("取消済みの明細は組み替えられません")

    # 新しい内訳を読む
    out = []
    for r in rows_in:
        nm = str(r.get("name") or "").strip()
        try:
            amt = int(str(r.get("amount") or 0).replace(",", "").strip())
        except (TypeError, ValueError):
            raise ValueError("金額は数字で入力してください")
        if not nm:
            raise ValueError("品名を入力してください")
        if amt < 0:
            raise ValueError("金額は0以上で入力してください")
        out.append({"name": nm, "amount": amt,
                    # ★画面は「商品を選ぶ」で**商品キー**を渡す(同番号の別商品を取り違えないため)。
                    #   product_no は手入力・外部からの呼び出し向けの保険として残す
                    "key_in": str(r.get("product_key") or "").strip(),
                    "product_no": str(r.get("product_no") or "").strip()})
    before_total = sum(int(x["amount"] or 0) for x in src)
    after_total = sum(x["amount"] for x in out)
    if before_total != after_total:
        raise ValueError(f"合計が合いません（元 ¥{before_total:,} / 組み替え後 ¥{after_total:,}）。"
                         "金額そのものを変える時は「金額を訂正」を使ってください")

    # 指定された商品を解決(画面は商品キーを渡す。番号の手入力も受ける)
    for o in out:
        o["product_key"] = o.pop("key_in", "") or None
        o["attach"] = None
        if o["product_key"] or not o["product_no"]:
            continue
        where, wargs = _resolve_code_conditions(o["product_no"])
        hit = con.execute("SELECT product_key, name, COALESCE(is_consignment,0) c "
                          "FROM products WHERE " + where, wargs).fetchall()
        # ★照合は**完全一致**なので、5桁の品番だけ・途中まで・英字の大小違いは当たらない
        #   (在庫検索は部分一致なので「検索では出るのに無いと言われる」になる)。
        #   画面の「商品を選ぶ」で探して選ぶよう案内する。2026-11-18 店の報告
        if not hit:
            raise ValueError(f"商品番号「{o['product_no']}」が台帳にありません"
                             "（番号の一部だけでは当たりません）。"
                             "「商品を選ぶ」から探して選んでください")
        if len(hit) > 1:
            raise ValueError(f"商品番号「{o['product_no']}」の商品が {len(hit)} 件あります。"
                             "「商品を選ぶ」から選んでください")
        o["product_key"] = hit[0]["product_key"]

    # ★組み替え先に指定された商品の歯止め(2026-11-18 店の報告で足した)。
    #   「番号を紐づけ」(link_sale_line_product)と同じ守りを入れる。これが無いと
    #     ・店頭にある在庫品を指定すると、売ったのに**在庫のまま残る**(棚卸しが合わない)
    #     ・既に売れている品を指定できてしまい、**1点を二重に売った形**になる
    #   ※元の明細に付いていた商品(src_keys)は、すでに売れている状態が正なので対象外
    src_keys = {x["product_key"] for x in src if x["product_key"]}
    picked = set()
    for o in out:
        pk = o["product_key"]
        if not pk:
            continue
        if pk in picked:
            raise ValueError("同じ商品を2つの行に割り当てることはできません")
        picked.add(pk)
        if pk in src_keys:
            continue
        prod = con.execute("SELECT product_key, product_no, name, state, list_price, "
                           "COALESCE(is_consignment,0) c FROM products WHERE product_key=?",
                           (pk,)).fetchone()
        if not prod:
            raise ValueError("指定された商品が商品台帳に見つかりません")
        label = prod["name"] or prod["product_no"] or pk
        if prod["state"] == "売上":
            raise ValueError(f"「{label}」はすでに販売済みです（1点を二重に売った形になります）")
        if prod["state"] not in ("在庫", "受託"):
            raise ValueError(f"「{label}」は在庫状態ではありません（状態: {prod['state']}）")
        if con.execute("SELECT COUNT(*) FROM sale_lines "
                       "WHERE product_key=? AND COALESCE(voided,0)=0", (pk,)).fetchone()[0]:
            raise ValueError(f"「{label}」はすでに別の売上明細に紐づいています")
        o["attach"] = {"name": label, "list_price": prod["list_price"]}

    # 番号を書かなかった行に、元の明細の商品を順に割り当てる
    used = {o["product_key"] for o in out if o["product_key"]}
    spare = [x["product_key"] for x in src if x["product_key"] and x["product_key"] not in used]
    consign_src = next((x for x in src if x["consign"]), None)
    tax_rate = src[0]["tax_rate"]
    for o in out:
        if o["product_key"]:
            continue
        if spare:
            o["product_key"] = spare.pop(0)
            continue
        # 足りないぶんは新しい受託品を作る(メーカーは元と同じ)
        if not consign_src:
            raise ValueError("行を増やすには、各行に商品番号を入れてください"
                             "（元が受託品の場合だけ、空欄で新しく作れます）")
        made = add_consignment(con, {"supplier": consign_src["supplier"],
                                     "name": o["name"], "amount": o["amount"]})
        o["product_key"] = made["product_key"]
        o["created"] = True

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    kept_settled = []
    kept_other = []
    attached = []
    back_to_stock = []
    with write_lock(con):
        # 既にある明細を上から書き換え、足りなければ足し、余ったら「組み替え」で外す
        for i, o in enumerate(out):
            if i < len(src):
                con.execute("""UPDATE sale_lines SET product_key=?, free_name=?, amount=? WHERE line_id=?""",
                            (o["product_key"], o["name"], o["amount"], src[i]["line_id"]))
                o["line_id"] = src[i]["line_id"]
            else:
                cur = con.execute("""INSERT INTO sale_lines(slip_id,product_key,free_name,amount,tax_rate)
                                     VALUES (?,?,?,?,?)""",
                                  (slip_id, o["product_key"], o["name"], o["amount"], tax_rate))
                o["line_id"] = cur.lastrowid
        for x in src[len(out):]:
            # ★free_name を必ず残す。下で受託品を消すと product_key が外れるため、
            #   入れておかないと購入履歴に「何が組み替えられたか」が出なくなる
            con.execute("""UPDATE sale_lines SET voided=1, void_kind='組み替え', voided_at=?,
                                  voided_staff=?, voided_reason=?, free_name=COALESCE(free_name,?)
                           WHERE line_id=?""",
                        (now, staff, "組み替え: " + reason, x["name"], x["line_id"]))
        # 受託品の名前・金額を組み替え後に合わせる(納品書と突き合わせる一覧に出るため)
        for o in out:
            con.execute("""UPDATE products SET name=?, list_price=?,
                                  state=CASE WHEN ? THEN '売上' ELSE state END
                           WHERE product_key=? AND COALESCE(is_consignment,0)=1
                             AND COALESCE(consign_settled,0)=0 AND product_no LIKE '受託%'""",
                        (o["name"], o["amount"], 1 if o.get("created") else 0, o["product_key"]))
        # ★新しく紐づけた商品は**在庫から落とす**(「番号を紐づけ」と同じ扱い)。
        #   落とさないと、売れているのに在庫に残り続けて棚卸しが合わなくなる。
        #   定価・割引率も商品台帳のものを入れ直す(領収書・保証書の体裁をそろえるため)
        for o in out:
            if not o.get("attach"):
                continue
            lp = int(o["attach"]["list_price"] or 0) or None
            disc = (round((lp - o["amount"]) / lp * 1000) / 10.0
                    if lp and 0 < o["amount"] < lp else None)
            con.execute("UPDATE sale_lines SET list_price=?, discount_rate=? WHERE line_id=?",
                        (lp, disc, o["line_id"]))
            con.execute("UPDATE products SET state='売上' WHERE product_key=? AND state IN ('在庫','受託')",
                        (o["product_key"],))
            con.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta,ref_slip_id)
                           VALUES (?,?,?,?)""", (o["product_key"], "売上引落", -1, slip_id))
            attached.append(o["attach"]["name"])
        # 使われなくなった商品の後始末
        still = {o["product_key"] for o in out}
        for x in src:
            pk = x["product_key"]
            if not pk or pk in still:
                continue
            if not x["consign"]:
                # ★在庫品が使われなくなったら**在庫に戻す**(2026-11-18)。戻さないと
                #   「売ってもいない品が在庫から消えたまま」になり、やはり棚卸しが合わない
                if not con.execute("SELECT COUNT(*) FROM sale_lines "
                                   "WHERE product_key=? AND COALESCE(voided,0)=0", (pk,)).fetchone()[0]:
                    con.execute("UPDATE products SET state='在庫' WHERE product_key=? AND state='売上'", (pk,))
                    con.execute("""INSERT INTO stock_events(product_key,event_type,qty_delta,ref_slip_id)
                                   VALUES (?,?,?,?)""", (pk, "返品", 1, slip_id))
                    back_to_stock.append(x["name"])
                continue
            if x["settled"]:
                kept_settled.append(x["name"])      # 精算済みは消さない(納品書と合わせた記録)
                continue
            # ★消す前に、取消にした明細から参照を外す(外さないと外部キーで落ちる)
            con.execute("UPDATE sale_lines SET product_key=NULL "
                        "WHERE product_key=? AND COALESCE(voided,0)=1", (pk,))
            # まだどこかから参照が残っているなら消さない(台帳が壊れるため)
            busy = con.execute("SELECT (SELECT COUNT(*) FROM sale_lines WHERE product_key=?) "
                               "     + (SELECT COUNT(*) FROM stock_events WHERE product_key=?)",
                               (pk, pk)).fetchone()[0]
            if busy:
                kept_other.append(x["name"])
            else:
                con.execute("DELETE FROM products WHERE product_key=? AND COALESCE(is_consignment,0)=1", (pk,))
        con.execute("""INSERT INTO sale_line_regroups
                         (slip_id,done_at,done_by,done_staff,reason,before_json,after_json,total)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (slip_id, now, str(p.get("operator") or "") or None, staff, reason,
                     json.dumps([{"name": x["name"], "amount": x["amount"]} for x in src], ensure_ascii=False),
                     json.dumps([{"name": o["name"], "amount": o["amount"]} for o in out], ensure_ascii=False),
                     before_total))
    return {"ok": True, "slip_id": slip_id, "total": before_total,
            "before_count": len(src), "after_count": len(out),
            "created": [o["name"] for o in out if o.get("created")],
            "kept_settled": kept_settled, "kept_other": kept_other,
            "attached": attached, "back_to_stock": back_to_stock, "done_at": now}


def sale_line_corrections(con, line_id):
    """その明細の訂正の履歴(購入履歴で「訂正あり」を押すと出す)。"""
    con.row_factory = sqlite3.Row
    return [{"old_amount": x["old_amount"], "new_amount": x["new_amount"],
             "corrected_at": x["corrected_at"], "staff": x["corrected_staff"],
             "by": x["corrected_by"], "reason": x["reason"],
             "receivable_applied": x["recv_applied"]}
            for x in con.execute("""SELECT * FROM sale_line_corrections
                                    WHERE line_id=? ORDER BY id""", (int(line_id),))]


def void_sale_slip(con, slip_id, operator=None, staff=None, reason=None, refund_method=None):
    """伝票ごと取消(返品)。伝票の全明細を無効化し、在庫品は在庫に戻す。
    記録内容は void_sale_line と同じ(明細・伝票の両方に残す)。
    ※集計の扱いは日報のルールに従う: 当日中の取消=訂正として消える /
      日をまたいだ取消=売った日はそのまま・取消日にマイナス計上。"""
    slip_id = int(slip_id)
    now, op, stf, rsn, rm = _void_record(operator, staff, reason, refund_method)  # 先に検証
    with write_lock(con):
        row = con.execute("SELECT voided FROM sales_slips WHERE slip_id=?", (slip_id,)).fetchone()
        if not row:
            raise ValueError("対象の伝票が見つかりません")
        # まだ取り消していない明細だけが今回の対象(既に取消済みの分はポイントも戻し済み)
        live = con.execute("""SELECT line_id, COALESCE(amount,0) FROM sale_lines
                              WHERE slip_id=? AND COALESCE(voided,0)=0""", (slip_id,)).fetchall()
        for lr in live:
            _restock_line(con, lr[0])
        con.execute("""UPDATE sale_lines SET voided=1, voided_at=?, voided_by=?, voided_staff=?,
                              voided_reason=?, refund_method=? WHERE slip_id=? AND COALESCE(voided,0)=0""",
                    (now, op, stf, rsn, rm, slip_id))
        con.execute("""UPDATE sales_slips SET voided=1, voided_at=?, voided_by=?, voided_staff=?,
                              voided_reason=?, refund_method=? WHERE slip_id=?""",
                    (now, op, stf, rsn, rm, slip_id))
        pts = _reverse_points_for_void(con, slip_id, sum(int(r[1] or 0) for r in live), rsn)
        # ★この伝票から起票した売掛を落とす(3ルールの1・2番目)。
        #   入金がまだ無いものは消して「取消」の履歴を残す。入金済みのものは触らず件数を返す。
        recv = void_receivables_for_slip(con, slip_id, rsn)
    return {"slip_id": slip_id, "voided": True, "voided_at": now, "refund_method": rm,
            "voided_by": op, "voided_staff": stf, "voided_reason": rsn, "points": pts,
            "receivables": recv}


# ── ログイン認証・ロール制御(アクセス制御④。docs/access-control.md) ──
ROLE_LABELS = {"admin": "管理者", "staff": "社員", "part": "パート"}

# ログインの有効時間(ログインしてからの経過時間)。2026-08-01 に60日→12時間へ短縮。
# 理由: 店頭PCが常時ログインのままだと、権限(管理者/社員/パート)を分けても他人の
# ログインをそのまま使えてしまい、取消の操作者記録も全部同じ人になってしまうため。
# 開店から閉店までは持ち、翌日は必ずログインし直す長さとして12時間にしている。
SESSION_HOURS = 12
# 期限を延ばす間隔(分)。通信のたびに書き込むとレジが重くなるので、これだけ間が空いた時だけ。
SESSION_TOUCH_MINUTES = 30


def _hash_pw(password, salt=None):
    """パスワードをPBKDF2でハッシュ化して 'salt$hash' 形式で返す(標準ライブラリのみ)。"""
    salt = salt or secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return salt + "$" + h


def _check_pw(password, stored):
    """保存済みハッシュとパスワードを照合する。"""
    try:
        salt, h = (stored or "").split("$", 1)
    except ValueError:
        return False
    calc = hashlib.pbkdf2_hmac("sha256", (password or "").encode("utf-8"), salt.encode("utf-8"), 120000).hex()
    return secrets.compare_digest(calc, h)


def list_login_users(con):
    """ログイン画面のユーザー選択用(有効ユーザーのみ・ハッシュは返さない)。
    並びはユーザー管理で決めた順(sort_order)。毎朝ここから選ぶので、よく使う人を
    上に置けるようにしている(未設定の人は従来どおり管理者が先・あとはID順で末尾)。"""
    con.row_factory = sqlite3.Row
    return [{"id": r["user_id"], "name": r["display_name"] or r["user_id"],
             "has_pw": bool(r["pass_hash"])}
            for r in con.execute("""SELECT user_id, display_name, pass_hash FROM app_users
                                    WHERE active=1
                                    ORDER BY COALESCE(sort_order, 999999),
                                             role='admin' DESC, user_id""")]


def login_user(con, user_id, password):
    """ログイン。パスワード未設定(初回)なら入力されたものを設定して通す。
    成功時 {token, user:{id,name,role}, first_time} / 失敗は ValueError。"""
    row = con.execute("""SELECT user_id, display_name, role, pass_hash, active
                         FROM app_users WHERE user_id=?""", (str(user_id or ""),)).fetchone()
    if not row or not row[4]:
        raise ValueError("ユーザーが見つかりません")
    first = not row[3]
    if first:
        if len(password or "") < 4:
            raise ValueError("初回ログインです。パスワードを4文字以上で決めて入力してください")
        con.execute("UPDATE app_users SET pass_hash=? WHERE user_id=?", (_hash_pw(password), row[0]))
    elif not _check_pw(password, row[3]):
        raise ValueError("パスワードが違います")
    token = secrets.token_hex(32)
    con.execute("INSERT INTO app_sessions(token, user_id, created_at) VALUES (?,?,datetime('now','localtime'))",
                (token, row[0]))
    # 期限切れセッションの掃除(SESSION_HOURS でログインし直し)
    con.execute(f"DELETE FROM app_sessions WHERE created_at < datetime('now','-{SESSION_HOURS} hours','localtime')")
    con.commit()
    return {"token": token, "first_time": first,
            "user": {"id": row[0], "name": row[1] or row[0], "role": row[2] or "staff"}}


def session_user(con, token):
    """セッショントークンからログインユーザーを引く。無効・期限切れならNone。"""
    if not token:
        return None
    row = con.execute(f"""SELECT u.user_id, u.display_name, u.role,
                                 datetime(s.created_at, '+{SESSION_HOURS} hours') expires_at
                          FROM app_sessions s JOIN app_users u ON u.user_id = s.user_id
                          WHERE s.token=? AND u.active=1
                            AND s.created_at >= datetime('now','-{SESSION_HOURS} hours','localtime')""",
                      (token,)).fetchone()
    if not row:
        return None
    # expires_at は画面が「まもなく期限切れ」を予告するために使う(会計中の強制ログアウト防止)
    return {"id": row[0], "name": row[1] or row[0], "role": row[2] or "staff",
            "expires_at": row[3]}


def touch_session(con, token):
    """使っている間はログインの期限を延ばす(スライド式。2026-10-22 店の指定)。

    ★それまでは「ログインしてから12時間で必ず切れる」だったため、**営業中に切れて
      会計が止まる**ことがあった(実際に店で発生)。操作があるたびに起点を今にずらし、
      「**12時間まったく触っていない時だけ切れる**」に変える。閉店後に放置した端末は
      今までどおり切れるので、守りは弱くならない。
    ★毎回の通信で書き込むとレジが重くなる(1操作で何本も通信するため)。前回から
      SESSION_TOUCH_MINUTES 以上たった時だけ更新する。
    ★「期限を見に来ただけ」の問い合わせでは呼ばないこと(app.py の SESSION_PEEK_PATHS)。
      そこで延ばすと、誰も触っていなくても画面が自分で延命してしまう。
    戻り: 延ばしたら新しい期限(文字列)、延ばさなければ None
    """
    if not token:
        return None
    # ★「まだ切れていない」ことを必ず条件に入れる。これが無いと、**切れたログインが
    #   生き返る**(切れている＝30分以上たっている、なので条件に当たってしまう)。
    #   app.py は先に session_user で弾いてから呼ぶが、呼ぶ順番に守りを預けない。
    stale = con.execute(
        f"""SELECT 1 FROM app_sessions
            WHERE token=?
              AND created_at <  datetime('now','-{SESSION_TOUCH_MINUTES} minutes','localtime')
              AND created_at >= datetime('now','-{SESSION_HOURS} hours','localtime')""",
        (token,)).fetchone()
    if not stale:
        return None
    con.execute("UPDATE app_sessions SET created_at=datetime('now','localtime') WHERE token=?", (token,))
    con.commit()
    return con.execute(f"SELECT datetime('now','localtime','+{SESSION_HOURS} hours')").fetchone()[0]


def logout_user(con, token):
    """セッションを破棄する。"""
    if token:
        con.execute("DELETE FROM app_sessions WHERE token=?", (token,))
        con.commit()
    return {"ok": True}


def list_app_users(con):
    """ユーザー管理画面用の一覧(管理者のみ)。ハッシュ本体は返さない。"""
    con.row_factory = sqlite3.Row
    # 並び順は店が決めた順(sort_order)を優先し、未設定の人は従来どおり
    # 「管理者が先・あとはID順」で末尾に付く(新しく作った人は下に出る)。
    return [{"id": r["user_id"], "name": r["display_name"] or r["user_id"],
             "role": r["role"] or "staff", "active": bool(r["active"]),
             "has_pw": bool(r["pass_hash"])}
            for r in con.execute("""SELECT user_id, display_name, role, pass_hash, active
                                    FROM app_users
                                    ORDER BY COALESCE(sort_order, 999999),
                                             role='admin' DESC, user_id""")]


def save_app_user_order(con, ids):
    """ユーザーの並び順を保存する(管理者のみ)。渡された順に 1,2,3… を振る。

    画面から**全員ぶんの並び**を受け取って総入れ替えする(2つを入れ替えるだけの作りにすると、
    隠れている無効ユーザーを飛び越えた時に順番がずれるため)。一覧に無いユーザーが混ざって
    いても無視し、渡されなかった人は末尾(未設定)のまま。
    """
    ids = [str(i).strip() for i in (ids or []) if str(i).strip()]
    if not ids:
        raise ValueError("並び順が指定されていません")
    known = {r[0] for r in con.execute("SELECT user_id FROM app_users")}
    with write_lock(con):
        n = 0
        for uid in ids:
            if uid in known:
                n += 1
                con.execute("UPDATE app_users SET sort_order=? WHERE user_id=?", (n, uid))
    return {"users": list_app_users(con), "ordered": n}


def save_app_user(con, p):
    """ユーザーの追加・更新(管理者のみ)。reset_password=Trueでパスワードを未設定に戻す
    (次回そのユーザーがログインする時に新しいパスワードを設定する)。"""
    uid = str(p.get("id") or "").strip()
    if not uid or not re.fullmatch(r"[A-Za-z0-9_-]{1,20}", uid):
        raise ValueError("ログインIDは半角英数字(1〜20文字)で入力してください")
    role = str(p.get("role") or "staff")
    if role not in ROLE_LABELS:
        raise ValueError("役割は 管理者/社員/パート から選んでください")
    name = str(p.get("name") or "").strip() or uid
    active = 1 if p.get("active", True) else 0
    exists = con.execute("SELECT 1 FROM app_users WHERE user_id=?", (uid,)).fetchone()
    # 安全装置: 最後の有効な管理者を降格・無効化してロックアウトしない
    if exists and (role != "admin" or not active):
        others = con.execute("""SELECT COUNT(*) FROM app_users
                                WHERE role='admin' AND active=1 AND user_id != ?""", (uid,)).fetchone()[0]
        was_admin = con.execute("SELECT 1 FROM app_users WHERE user_id=? AND role='admin' AND active=1",
                                (uid,)).fetchone()
        if was_admin and others == 0:
            raise ValueError("最後の管理者は降格・無効化できません(先に別の管理者を作ってください)")
    if exists:
        con.execute("UPDATE app_users SET display_name=?, role=?, active=? WHERE user_id=?",
                    (name, role, active, uid))
    else:
        con.execute("INSERT INTO app_users(user_id, display_name, role, active) VALUES (?,?,?,?)",
                    (uid, name, role, active))
    if p.get("reset_password"):
        con.execute("UPDATE app_users SET pass_hash=NULL WHERE user_id=?", (uid,))
        con.execute("DELETE FROM app_sessions WHERE user_id=?", (uid,))  # 使い回し防止
    if not active:
        con.execute("DELETE FROM app_sessions WHERE user_id=?", (uid,))  # 無効化=即ログアウト
    con.commit()
    return {"users": list_app_users(con)}


def logout_user_all(con, uid):
    """指定ユーザーを全端末から強制ログアウト(セッションを全破棄)。
    パスワード・有効状態は変えないので、本人は同じパスワードで入り直せる。"""
    uid = str(uid or "").strip()
    if not uid:
        raise ValueError("ユーザーが指定されていません")
    con.execute("DELETE FROM app_sessions WHERE user_id=?", (uid,))
    con.commit()
    return {"users": list_app_users(con), "logged_out": uid}


# ── DMを出さない印(住所の先頭に付ける記号) ───────────────────────────────
# 店の運用では、DMが届かない/出さない顧客の住所の先頭に記号を3つ重ねて書いている
# (例「ＴＴＴ豊田市桜町1-18」)。住所を見ただけで理由が分かり、万一ラベルに印字されても
# 気付けるようにするための仕組み。ここではその記号を機械にも読ませ、宛名の書き出し・
# 印刷から自動で除外する。
# ★同じ判定を画面側(tokiwa-ui.html の DM_BLOCK_REASONS / dmBlockReason)にも持っている。
#   記号を増やす時は両方を直すこと(サーバー=B2書き出し / 画面=24面ラベル印刷)。
DM_BLOCK_REASONS = {
    "T": "転居", "S": "死去", "M": "店の都合", "K": "本人希望", "F": "福祉(生活保護)",
}


def dm_block_reason(address):
    """住所の先頭の記号からDMを出さない理由を返す。該当しなければ None。

    全角(ＴＴＴ)・半角(TTT)・小文字(ttt)のどれで書かれていても拾う。
    日本語の住所がこれらの並びで始まることはないため、誤検知の心配はない。
    """
    s = unicodedata.normalize("NFKC", str(address or "")).strip().upper()
    for letter, reason in DM_BLOCK_REASONS.items():
        if s.startswith(letter * 3):
            return reason
    return None


# ── DM区分(customers.dm_ok)の表記ゆれ ────────────────────────────────────
# 同じ列に取込元ごとの表記が混在している(CSV取込=送る/送らない、xlsx取込=元の列の値を
# そのまま、旧UI=可/不可)。表記を「送る/送らない」に寄せる過程でも古い値が残るため、
# 読み取り側で吸収する。
# ★ここに無い値は「送る」として扱う。実データに別の表記(有/無 等)があれば必ず足すこと。
#   空欄は「送る」= 店の運用で「出したくない意思がある時だけ値を入れている」ため。
DM_NO_VALUES = ("送らない", "送付しない", "送付不可", "不可", "無", "無し", "なし",
                "いいえ", "×", "x", "2")
_DM_NO_NORM = tuple(sorted({normjp(v) for v in DM_NO_VALUES}))


def dm_is_blocked(dm_ok):
    """DM区分が「送らない」を意味するかを返す(空欄・不明な値は「送る」扱い)。"""
    return normjp(str(dm_ok or "").strip()) in _DM_NO_NORM


def _count_reasons(reasons):
    """理由の一覧を「転居1件・死去2件」の形にまとめる(案内文用)。"""
    counts = {}
    for r in reasons:
        counts[r] = counts.get(r, 0) + 1
    return "・".join(f"{k}{v}件" for k, v in counts.items())


def kuroneko_b2_customers(con, ids):
    """クロネコB2(DM便)書き出し用に、選ばれた顧客の必須項目を集める。

    2種類の理由で書き出さない顧客がいる。取り違えると原因が分からなくなるため分けて返す。
      blocked … DMを出さない相手。住所の先頭の記号(転居・死去など)か、DM区分の「送らない」
      skipped … 電話番号・郵便番号・住所・名前のいずれかが無い(B2側の必須項目)
    ★とくに「死去」の顧客をヤマトへ送ってしまうと取り返しがつかないため、
      出さない判定は必須項目の確認より先に行う。
    """
    con.row_factory = sqlite3.Row
    rows, skipped, blocked = [], [], []
    for cid in ids or []:
        r = con.execute("SELECT name,tel,postal,address,address2,dm_ok FROM customers WHERE customer_id=?",
                         (cid,)).fetchone()
        if not r:
            continue
        # 住所の記号とDM区分のどちらか一方でも「出さない」なら出さない(安全側に倒す)
        reason = dm_block_reason(r["address"]) or ("送らない" if dm_is_blocked(r["dm_ok"]) else None)
        if reason:
            blocked.append(reason)
            continue
        if not (r["name"] and r["tel"] and r["postal"] and r["address"]):
            skipped.append(r["name"] if r["name"] else cid)
            continue
        rows.append({"name": r["name"], "tel": r["tel"], "postal": r["postal"],
                     "address": r["address"], "address2": r["address2"] or ""})
    return rows, skipped, _count_reasons(blocked)
