#!/usr/bin/env python3
"""トキワ ローカルAPIサーバー(Python標準ライブラリのみ・追加インストール不要)。

  python3 server/app.py         # http://localhost:8760 で起動
  python3 server/app.py 9000    # ポート指定

  GET  /                → UIを配信。DBから組み立てたデータを埋め込む
  GET  /api/data        → 画面用データ(JSON)
  POST /api/checkout    → 会計を実DBに書き込む(永続化)
  POST /api/receivable_payment → 売掛入金を記録(残高を減らし入金履歴に1行追加)
  POST /api/family      → 家族を追加(A自由入力 / B登録済み顧客と双方向リンク)
  GET  /api/health      → 稼働確認

正式運用(Windows単機)ではこのサーバーをローカルで起動し、ブラウザで開く構成。
将来デスクトップアプリ(Electron等)に載せ替える場合もAPIはそのまま流用できる。
"""
import base64, datetime, json, mimetypes, os, re, socket, sqlite3, sys, threading, time, uuid, urllib.request, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.join(os.path.dirname(__file__), "..")
DB = os.path.join(BASE, "db", "tokiwa.db")
UI = os.path.join(BASE, "tokiwa-ui.html")

# 機器モード(起動引数 "kiki" でON)。OFFの間はレシート印字・ドロワー・カード書込などの
# 機器制御を一切行わない。宝飾ナビがCOMポートを使っている間も、OFFなら全機能を安全にテスト
# できる。切替は起動バッチ(トキワ起動.bat=OFF / 機器ありで起動.bat=ON)で行い、画面にも表示する。
HW_ENABLED = False

# ロゴなしモード(起動引数 "nologo")。ロゴ画像の配信だけを止め、帳票ヘッダ・ログイン画面が
# 正式店名の文字にフォールバックする表示を事前確認するためのテストモード。ファイルは触らない。
NO_LOGO = False
ASSETS = os.path.join(BASE, "assets")
IMAGES = os.path.join(BASE, "data", "real", "images")   # 商品写真(B-7)

_img_index = None  # 大文字小文字違いに対応するための {小文字ファイル名: 実パス} キャッシュ


def reset_img_index():
    """画像索引を無効化(次回リクエストで作り直す)。写真を新規保存した後に呼ぶ。"""
    global _img_index
    _img_index = None


def image_path(fname):
    """商品写真のパスを返す(無ければNone)。まず完全一致、ダメなら大文字小文字を無視して照合。"""
    global _img_index
    fname = os.path.basename(fname or "")
    if not fname:
        return None
    p = os.path.join(IMAGES, fname)
    if os.path.isfile(p):
        return p
    if _img_index is None:
        # サブフォルダも含めて索引化(大文字小文字も無視)。check_images.py と同じ探し方。
        _img_index = {}
        if os.path.isdir(IMAGES):
            for root, _dirs, fnames in os.walk(IMAGES):
                for fn in fnames:
                    _img_index.setdefault(fn.lower(), os.path.join(root, fn))
    return _img_index.get(fname.lower())


def _decode_image_b64(data):
    """dataURL(または素のbase64)をJPEGバイト列に変換(8MB上限)。不正ならValueError。"""
    data = data or ""
    if "," in data and data[:5].lower() == "data:":
        data = data.split(",", 1)[1]
    try:
        raw = base64.b64decode(data)
    except (ValueError, TypeError):
        raise ValueError("画像データが不正です")
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("画像が大きすぎます(8MBまで)")
    return raw


sys.path.insert(0, os.path.dirname(__file__))
import db_query  # noqa: E402
import devices  # noqa: E402  機器制御層(フェーズ2)。機器OFFモードでは何も送信しない
import backup  # noqa: E402  DBバックアップ(世代管理・店外複製・件数の急減検知)
import integrity  # noqa: E402  データ点検(破損・参照切れ・残高と履歴の矛盾)
import store_info  # noqa: E402  店舗の固定情報(唯一の正)。画面へ注入して帳票にも使う
import applog       # noqa: E402  動作ログ(logs/エラー_今日.txt)
import kuroneko_b2  # noqa: E402  クロネコB2(DM便)のxlsx書き出し
import sheet_read   # noqa: E402  Excel(.xlsx/.xls)の読み取り。DM宛名をCSVに直さず読むため


def _extra_dirs(settings):
    """設定の backup_dirs(改行区切り)を保存先リストに変換する。"""
    return [d.strip() for d in str(settings.get("backup_dirs") or "").splitlines() if d.strip()]


def run_backup_and_record(reason=""):
    """バックアップを実行し、結果をDBに記録してコンソールにも出す。
    自動(起動時・日次)と手動(設定画面のボタン)で共通に使う。"""
    con = connect()
    try:
        result = backup.run_with_history(DB, con, reason)
    finally:
        con.close()
    print(f"[バックアップ{('・' + reason) if reason else ''}] {result['message']}")
    for w in result.get("count_warnings", []):
        print(f"  ⚠ {w} ← 誤削除・取り込み事故の可能性。設定→バックアップ で控えを確認してください")
    return result


def run_integrity_and_record(reason=""):
    """データ点検を実行し、結果をDBに記録してコンソールにも出す。"""
    con = connect()
    try:
        result = integrity.run_and_record(DB, con)
    finally:
        con.close()
    print(f"[データ点検{('・' + reason) if reason else ''}] {result['summary']}")
    return result


def backup_daemon():
    """自動バックアップ。起動から少し待って1回取り、以後は日付が変わったら取る。
    サーバーが動いている間だけ動作する(=店が開いている時間帯に必ず1回は取れる)。
    閉店後にも確実に取りたい場合は「バックアップ.bat」をタスクスケジューラに登録する。"""
    time.sleep(30)    # 起動直後の重い処理(データ読み込み)と重ならないよう少し待つ
    last_date = None
    while True:
        try:
            con = connect()
            try:
                st = db_query.backup_settings(con)
            finally:
                con.close()
            if st.get("backup_enabled"):
                today = time.strftime("%Y-%m-%d")
                # 起動後の初回、または日付が変わったら取る。
                # 既に今日のバックアップがある場合(前回起動で取得済み)は取らない
                done_today = str(st.get("backup_last_at") or "").startswith(today)
                if last_date != today and not done_today:
                    run_backup_and_record("自動")
                    run_integrity_and_record("自動")   # バックアップ直後に点検(1日1回)
                    last_date = today
                elif done_today:
                    last_date = today
        except Exception as e:  # noqa: BLE001 バックアップの失敗でサーバーを落とさない
            print(f"[バックアップ・自動] 失敗: {e}")
        # ★決算期末の在庫の控えを自動で取る(2026-11-16 店の指定)。押し忘れを無くすため。
        #   期末の**翌日以降**に初めて起動した時に取れるので、大晦日に店のPCを落として
        #   いても大丈夫(翌朝の起動時はまだ1件も売れていないので、期末の在庫と同じ)。
        #   ★取るだけで、数えている途中の棚卸しには**触らない**。
        try:
            con = connect()
            try:
                snap = db_query.auto_fiscal_snapshot(con)
            finally:
                con.close()
            if snap:
                msg = (f"[在庫の控え・自動] {snap['note']} を取りました"
                       f"（{snap['total_count']:,}点 / 下代 ¥{snap['total_cost']:,}）")
                print(msg)
                applog.write("在庫の控え", msg)
        except Exception as e:  # noqa: BLE001 控えの失敗でサーバーを落とさない
            print(f"[在庫の控え・自動] 失敗: {e}")
        time.sleep(600)   # 10分ごとに日付が変わったかを確認


def connect():
    if not os.path.exists(DB):
        raise SystemExit(f"DBがありません: {DB}\n先に `python3 scripts/import_to_sqlite.py` を実行してください。")
    con = sqlite3.connect(DB, timeout=10)
    # 店内共有(複数PC同時アクセス)でも読み書きが衝突しにくいようWALモード
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.create_function("normjp", 1, db_query.normjp)  # 検索の正規化(半角全角・大小文字)をSQLで使えるように
    # 住所の並べ替え用。「1-8」と「1丁目8番地」を同じ場所として隣に並べ、番地を数の順にする
    con.create_function("addrkey", 1, db_query.addr_sort_key)
    db_query.ensure_schema(con)  # pull後にmigrate忘れでも動くよう不足列を自動補完
    return con


def lan_ip():
    """このPCの店内LAN上のIPアドレスを推測する(外部送信はしない)。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.255.255", 1))  # 実際には送信されない(UDPのconnectは経路決定のみ)
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:  # noqa: BLE001
            return None


# ── 機器を動かせるのはレジPC(サーバーを動かしているPC)だけ(2026-09-18 案1)────────
# 作った理由(店の指摘):
#   機器(レシートプリンタ・ドロワー・カード読取機)は**サーバーを動かしているレジPC**に
#   繋がっている。「本番運用で起動.bat」(機器ON＋店内共有)では、別のPCのブラウザも同じ
#   サーバーを見るため、**別端末でボタンを押すとレジPCの機器が動いてしまう**。
#   とくに危ないのがカードの排出で、「保持中です」の確認は**その端末のブラウザが覚えて
#   いる値**で出しているので、別端末はレジがカードを保持していることを知らない。
#   → レジで会計中のカードが、確認も出ずに吐き出される事故が起こり得た。
# 決め方:
#   要求元が**サーバーと同じPC**(ループバック、またはこのPC自身のIP)なら許す。
#   ★レジPCのブラウザが LAN のIP(http://192.168.x.x:8760/)で開いている場合もあるので、
#     ループバックだけで判定せず、このPC自身のIPも許す一覧に入れる。
#   ★判定できない時は**許す**。機器が使えなくなって店が止まる方が困るため
#     (その場合も今までと同じ挙動で、悪くはならない)。
LOCAL_IPS = {"127.0.0.1", "::1", "localhost", ""}

# 機器を実際に動かす入口。ここへの要求はレジPC以外から来たら断る。
# ★/api/receipt_doc は「A4のデータだけ返す」用途も兼ねているので一覧に入れない
#   (mode=print の時だけ下で個別に断る)。画面で組むだけの操作は別端末でも使える。
DEVICE_PATHS = (
    "/api/receipt_print", "/api/void_receipt_print", "/api/drawer_open",
    "/api/card_read", "/api/card_link", "/api/card_issue", "/api/card_face",
    "/api/card_read_cancel",
)
DEVICE_DENY_MSG = ("この端末からは機器を動かせません(レシートプリンタ・ドロワー・"
                   "カード読取機はレジPCに繋がっています)。レジPCで操作してください。")


def device_here(client_ip):
    """機器を動かしてよい要求元か(=サーバーを動かしているレジPC自身か)。"""
    ip = str(client_ip or "")
    if ip.startswith("::ffff:"):      # IPv6でくるまれたIPv4
        ip = ip[7:]
    return ip in LOCAL_IPS


def already_running(port):
    """同じポートで既にトキワが動いていないか調べる(二重起動の防止)。

    ★ポートを bind してみる方法では防げない。Windows の SO_REUSEADDR は Linux/Mac と挙動が
      違い、**使用中のポートにも割り込んで開けてしまう**ため、2つのサーバーが同時に立ち得る。
      そうなるとブラウザがどちらに繋がるか不定になり、片方が機器OFFだと「レシートが出たり
      出なかったり」する。そこで bind ではなく **実際に繋いで応答があるか** で判定する。
      これなら起動のしかた(バッチ/手打ち)にもOSにも左右されない。

    判定は控えめにする: 繋がった上で /api/health がトキワだと答えた時だけ「動いている」とみなす。
    他のソフトがたまたま同じポートを使っていた場合に、トキワの起動を止めてしまわないため。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6) as c:
            c.sendall(b"GET /api/health HTTP/1.0\r\nHost: localhost\r\n\r\n")
            head = c.recv(400) or b""
    except OSError:
        return False        # 誰も居ない = 起動してよい
    return b"tokiwa" in head.lower()


def apply_role_filter(blob, role):
    """パート権限には原価情報を送らない(画面で隠すだけでなく"そもそも送らない")。
    products行の[9]=cost_price(下代)と、在庫サマリの下代合計・粗利率を落とす。"""
    if role != "part":
        return blob
    for p in blob.get("products") or []:
        if len(p) > 9:
            p[9] = None
    ss = blob.get("stockStats")
    if isinstance(ss, dict):
        ss.pop("costTotal", None)
        ss.pop("marginRate", None)
    return blob


def render_index(user, here=True):
    """UIのHTMLに、DBから組み立てたデータとログインユーザー情報を埋め込んで返す。"""
    con = connect()
    blob = apply_role_filter(db_query.build_blob_light(con), user.get("role"))  # 起動時は軽量データのみ
    blob["hardwareMode"] = HW_ENABLED  # 機器モード(起動方法で決まる。画面のモード表示用)
    # ★この端末から機器を動かせるか(レジPC自身だけ true)。画面はこれでボタンを出し分ける
    blob["hardwareHere"] = bool(HW_ENABLED and here)
    sample = db_query.sample_in_stock_key(con)
    con.close()
    html = open(UI, encoding="utf-8").read()
    inject = (
        "window.TOKIWA_DATA=" + json.dumps(blob, ensure_ascii=False, separators=(",", ":")) + ";"
        "window.TOKIWA_API='/api';"
        "window.TOKIWA_SAMPLE_STOCK=" + json.dumps(sample) + ";"
        "window.TOKIWA_USER=" + json.dumps(user, ensure_ascii=False) + ";"
        "window.TOKIWA_STORE=" + json.dumps(store_info.as_dict(), ensure_ascii=False) + ";"
    )
    marker_start = '<script id="tokiwa-data">'
    marker_end = "</script>"
    i = html.index(marker_start) + len(marker_start)
    j = html.index(marker_end, i)
    return (html[:i] + inject + html[j:]).encode("utf-8")


def render_login():
    """ログイン画面(未ログイン時に配信)。ユーザーを選び、パスワードを入力する。
    パスワード未設定のユーザーは、初回に入力したものがそのままパスワードとして設定される。"""
    con = connect()
    users = db_query.list_login_users(con)
    con.close()
    options = "".join(
        f'<option value="{u["id"]}" data-haspw="{1 if u["has_pw"] else 0}">{u["name"]}</option>'
        for u in users)
    return f"""<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>トキワ ログイン</title>
<style>
  body {{ font-family: "Hiragino Sans", "Yu Gothic UI", sans-serif; background: #f4f2ee;
         display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
  .box {{ background: #fff; border: 1px solid #ddd6cc; border-radius: 12px; padding: 2rem;
          width: min(360px, 90vw); box-shadow: 0 6px 24px rgba(60,50,30,0.08); }}
  h1 {{ font-size: 1.1rem; margin: 0 0 1.2rem; color: #4a4237; text-align: center; }}
  label {{ display: block; font-size: 0.8rem; color: #7a7264; margin: 0.8rem 0 0.25rem; }}
  select, input {{ width: 100%; box-sizing: border-box; font-size: 1rem; padding: 0.55em 0.7em;
                   border: 1px solid #ccc4b8; border-radius: 8px; background: #fff; }}
  button {{ width: 100%; margin-top: 1.2rem; font-size: 1rem; padding: 0.65em; border: 0;
            border-radius: 8px; background: #8a6d3b; color: #fff; cursor: pointer; }}
  button:disabled {{ opacity: 0.6; }}
  .err {{ color: #b3261e; font-size: 0.85rem; margin: 0.8rem 0 0; display: none; }}
  .hint {{ color: #7a7264; font-size: 0.78rem; margin: 0.4rem 0 0; }}
  .logo {{ display: block; margin: 0 auto 0.8rem; max-height: 64px; }}
</style></head><body>
<form class="box" onsubmit="return doLogin(event)">
  <img class="logo" src="/assets/logo.png" alt="" onerror="this.remove()">
  <h1>トキワ にログイン</h1>
  <label>ユーザー</label>
  <select id="uid" onchange="updateHint()">{options}</select>
  <label>パスワード</label>
  <input id="pw" type="password" autocomplete="current-password" required minlength="1" autofocus>
  <p class="hint" id="hint"></p>
  <p class="err" id="err"></p>
  <button id="btn" type="submit">ログイン</button>
</form>
<script>
  function updateHint() {{
    var o = document.getElementById("uid").selectedOptions[0];
    document.getElementById("hint").textContent = (o && o.dataset.haspw === "0")
      ? "このユーザーはパスワード未設定です。ここで決めたパスワード(4文字以上)がそのまま設定されます。" : "";
  }}
  updateHint();
  function doLogin(e) {{
    e.preventDefault();
    var btn = document.getElementById("btn"), err = document.getElementById("err");
    btn.disabled = true; err.style.display = "none";
    fetch("/api/login", {{ method: "POST", headers: {{ "Content-Type": "application/json" }},
      body: JSON.stringify({{ user_id: document.getElementById("uid").value,
                              password: document.getElementById("pw").value }}) }})
      .then(function (r) {{ return r.json(); }})
      .then(function (res) {{
        if (res.error) throw new Error(res.error);
        location.reload();
      }})
      .catch(function (ex) {{
        btn.disabled = false;
        err.textContent = ex.message || "ログインに失敗しました";
        err.style.display = "block";
      }});
    return false;
  }}
</script></body></html>""".encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        # ★ブラウザに画面を保存させない(2026-08-03)。
        #   これが無いと、ログアウト後でも「戻る/進む」ボタンでブラウザ内の保存画面が
        #   復元され、顧客名や売上がそのまま見えてしまう(データは401で守られるが、
        #   表示の残像が残る)。no-store で保存自体を禁止する。
        #   画像などの大きい静的ファイルは _send を通さないので、この指定の対象外。
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")   # 古いブラウザ・プロキシ向け
        self.send_header("Expires", "0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass  # 静かに

    # ── ログインセッション(アクセス制御④) ──
    def _session_token(self):
        """Cookieからセッショントークンを取り出す。"""
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "tokiwa_session":
                return v
        return None

    # 「ログインの期限を見に来ただけ」の経路。ここでは期限を延ばさない(2026-10-22)。
    # ★延ばしてしまうと、誰も触っていなくても画面が1分ごとに自分を延命し、
    #   「12時間まったく触っていなければ切れる」が永久に効かなくなる。
    SESSION_PEEK_PATHS = {"/api/session", "/api/health"}

    def _current_user(self):
        """ログイン中のユーザー {id,name,role,expires_at} を返す(未ログインはNone)。
        ★使っている間は期限を延ばす(スライド式)。営業中に切れて会計が止まらないため。"""
        token = self._session_token()
        if not token:
            return None
        con = connect()
        try:
            user = db_query.session_user(con, token)
            if user and self.path.split("?", 1)[0] not in self.SESSION_PEEK_PATHS:
                new_exp = db_query.touch_session(con, token)
                if new_exp:
                    user["expires_at"] = new_exp
            return user
        finally:
            con.close()

    def _deny(self, msg="この操作を行う権限がありません", code=403):
        return self._send(code, json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        try:
            path = self.path.split("?", 1)[0]  # クエリを除いた経路で判定
            if path == "/api/health":
                # app:"tokiwa" は二重起動の判定にも使う(already_running)。消さないこと
                return self._send(200, json.dumps({"ok": True, "app": "tokiwa"}).encode())
            if path.startswith("/assets/"):
                # ロゴはログイン画面でも使うため認証不要(静的ファイルのみ)
                pass
            else:
                user = self._current_user()
                if path == "/":
                    if not user:
                        return self._send(200, render_login(), "text/html; charset=utf-8")
                    return self._send(200, render_index(user, device_here(self.client_address[0])),
                                      "text/html; charset=utf-8")
                if not user:
                    return self._deny("ログインしてください(ページを再読み込みするとログイン画面が出ます)", 401)
                role = user.get("role")
                if path == "/api/session":
                    # ★画面が「本当の期限」を聞きに来るための経路(2026-10-22)。
                    #   使っている間は期限が延びるので、ページを開いた時の値のままだと
                    #   延びたことに気づけず、切れていないのに警告が出てしまう。
                    #   ここでは期限を延ばさない(SESSION_PEEK_PATHS)。切れていれば上の401になる。
                    return self._send(200, json.dumps(
                        {"user": {"id": user.get("id"), "name": user.get("name"), "role": role},
                         "expires_at": user.get("expires_at")}, ensure_ascii=False).encode("utf-8"))
                if path == "/api/app_users":
                    if role != "admin":
                        return self._deny()
                    con = connect()
                    result = {"users": db_query.list_app_users(con)}
                    con.close()
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
                if path == "/api/customer_duplicates":
                    # 重複の疑いがある顧客の一覧(自動統合はしない。画面で見比べる材料)
                    con = connect()
                    result = db_query.find_duplicate_customers(con)
                    con.close()
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
                if path == "/api/slip_reassign_preview":
                    # 付け替えの確認材料(伝票まるごとが動くので中身を先に見せる)
                    qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                    con = connect()
                    try:
                        result = db_query.slip_reassign_preview(con, (qs.get("slip_id") or [""])[0])
                    except ValueError as e:
                        return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                    finally:
                        con.close()
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
                if path == "/api/app_log":
                    # 直近の動作ログ(設定→レシート・機器 に出す)。個人情報は書いていない
                    return self._send(200, json.dumps({"lines": applog.tail(30)},
                                                      ensure_ascii=False).encode("utf-8"))
                if path == "/api/customer_merge_preview":
                    qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                    con = connect()
                    try:
                        result = db_query.customer_merge_preview(
                            con, (qs.get("keep") or [""])[0], (qs.get("merge") or [""])[0])
                    except ValueError as e:
                        return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                    finally:
                        con.close()
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
                if path == "/api/backup_status":
                    if role != "admin":
                        return self._deny()
                    con = connect()
                    st = db_query.backup_settings(con)
                    st["integrity"] = db_query.integrity_status(con)   # 最終点検の結果も一緒に返す
                    st["counts"] = db_query.backup_counts(con)         # 前回の件数(急減検知の基準)
                    con.close()
                    st["local_dir"] = os.path.abspath(backup.LOCAL_DIR)
                    st["dirs"] = backup.list_backups([backup.LOCAL_DIR] + _extra_dirs(st))
                    return self._send(200, json.dumps(st, ensure_ascii=False).encode("utf-8"))
            if path.startswith("/assets/"):
                # ロゴ等の静的ファイル配信(帳票ヘッダ表示用)。フォルダ外は不可
                fname = os.path.basename(path)
                fpath = os.path.join(ASSETS, fname)
                if NO_LOGO and fname == "logo.png":   # ロゴなしモード: 店名文字への切替を確認する
                    return self._send(404, json.dumps({"error": "nologo mode"}).encode())
                if fname != path[len("/assets/"):] or not os.path.isfile(fpath):
                    return self._send(404, json.dumps({"error": "not found"}).encode())
                ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
                with open(fpath, "rb") as f:
                    return self._send(200, f.read(), ctype)
            if path == "/product_image":
                # 商品写真の配信(data/real/images/ 内のみ。ファイル名のみ受け付けフォルダ外は不可)
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                fpath = image_path((qs.get("file") or [""])[0])
                if not fpath or not os.path.isfile(fpath):
                    return self._send(404, json.dumps({"error": "not found"}).encode())
                ctype = mimetypes.guess_type(fpath)[0] or "application/octet-stream"
                with open(fpath, "rb") as f:
                    return self._send(200, f.read(), ctype)
            if path == "/api/data":
                con = connect()
                blob = apply_role_filter(db_query.build_blob(con), role)
                blob["hardwareMode"] = HW_ENABLED
                blob["hardwareHere"] = bool(HW_ENABLED and device_here(self.client_address[0]))
                con.close()
                return self._send(200, json.dumps(blob, ensure_ascii=False).encode("utf-8"))
            if path in ("/api/customer_detail", "/api/products", "/api/product_categories",
                        "/api/product_suppliers", "/api/product_brands", "/api/supplier_master", "/api/staff",
                        "/api/staff_junk", "/api/masters", "/api/master", "/api/photo_pool",
                        "/api/product", "/api/daily_sales", "/api/slip_lines", "/api/documents",
                        "/api/customer_ranking", "/api/prescription_search", "/api/rank_preview",
                        "/api/rank_rules", "/api/receivables_summary", "/api/stock_stats",
                        "/api/search_options", "/api/detailed_search", "/api/stocktake_summary",
                        "/api/stocktake_batches", "/api/stocktake_stock_report", "/api/fiscal_month",
                        "/api/regroup_lines", "/api/split_slip", "/api/slip_payments",
                        "/api/amend_preview",
                        "/api/receipt_doc_history", "/api/receipt_doc_lines",
                        "/api/name_print",   # お名前が機器で刷れるか(2026-12-16)
                        "/api/multi_search_fields"):
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")

                def q1(name, default=""):
                    v = qs.get(name)
                    return v[0] if v else default

                con = connect()
                try:
                    if path == "/api/customer_detail":
                        result = db_query.customer_detail(con, q1("id"))
                    elif path == "/api/products":
                        result = db_query.search_products(
                            con, q1("q"), q1("cat"), q1("state"), q1("supplier"), q1("genre"),
                            q1("sort", "no"), q1("order", "desc"),
                            q1("limit", "50"), q1("offset", "0"),
                            # 商品キー(完全一致)。購入履歴→商品情報のジャンプで使う
                            key=q1("key"))
                    elif path == "/api/product_categories":
                        result = {"categories": db_query.product_categories(con)}
                    elif path == "/api/product_suppliers":
                        result = {"suppliers": db_query.product_suppliers(con)}
                    elif path == "/api/product_brands":
                        result = {"brands": db_query.product_brands(con)}
                    elif path == "/api/supplier_master":
                        result = {"suppliers": db_query.list_supplier_master(con)}
                    elif path == "/api/consignment_list":
                        if role == "part":  # 原価を含むためパートには出さない
                            result = {"rows": []}
                        else:
                            result = db_query.consignment_list(con)
                    elif path == "/api/staff":
                        result = {"staff": db_query.list_staff(con)}
                    elif path == "/api/staff_junk":
                        result = {"junk": db_query.list_junk_staff(con)}
                    elif path == "/api/photo_pool":
                        result = {"pool": db_query.list_photo_pool(con)}
                    elif path == "/api/product":
                        result = db_query.get_product(con, q1("key"))
                    elif path == "/api/customer_ranking":
                        result = {"rows": db_query.customer_ranking(
                            con, q1("from"), q1("to"), q1("kind"), q1("limit", "100"),
                            q1("exclude", "1") != "0")}
                    elif path == "/api/prescription_search":
                        result = {"rows": db_query.prescription_search(
                            con, q1("from"), q1("to"), q1("purpose"), q1("misassign") == "1")}
                    elif path == "/api/rank_preview":
                        result = db_query.compute_rank_updates(
                            con, q1("kind"), q1("from"), q1("to"), q1("bottom") == "1")
                    elif path == "/api/rank_rules":
                        result = {"rules": db_query.get_rank_rules(con)}
                    elif path == "/api/receivables_summary":
                        result = db_query.receivable_summary(con)
                    elif path == "/api/stock_stats":
                        # 在庫サマリの取り直し(会計確定・返品後にタイルを最新化)。パートには原価を送らない
                        ss = db_query.stock_stats(con)
                        if role == "part":
                            ss.pop("costTotal", None)
                            ss.pop("marginRate", None)
                        result = {"stockStats": ss}
                    elif path == "/api/stocktake_summary":
                        result = db_query.stocktake_summary(con)
                    elif path == "/api/regroup_lines":
                        # 組み替えの画面用: その会計の明細を返す(まとめたい行を選べるように)
                        result = db_query.slip_lines_for_regroup(con, q1("line_id"))
                    elif path == "/api/amend_preview":
                        # 金額を訂正する画面の下調べ(売掛残高・使ったポイント)。2026-11-29
                        result = db_query.line_amend_preview(con, q1("line_id"))
                    elif path == "/api/slip_payments":
                        # 支払方法の訂正の画面用: その会計の支払内訳と、選べる支払方法。2026-11-29
                        result = db_query.slip_payments_preview(con, q1("slip_id"))
                    elif path == "/api/split_slip":
                        # 伝票分割の画面用: その会計の中身・支払の内訳・分割の可否。2026-11-23
                        result = db_query.slip_split_preview(con, q1("line_id"))
                    elif path == "/api/fiscal_month":
                        result = {"fiscal_month": db_query.fiscal_month(con)}
                    elif path == "/api/stocktake_batches":
                        # 控えの一覧(年度末在庫の帳票で選ぶため)。2026-11-05
                        result = {"batches": db_query.stocktake_batches(con)}
                    elif path == "/api/stocktake_stock_report":
                        # 控えを取った時点の在庫(その時点の上代・下代で出す)。2026-11-05
                        result = db_query.stocktake_stock_report(con, q1("batch_id"))
                    elif path == "/api/search_options":
                        result = db_query.search_options(con)
                    elif path == "/api/receipt_doc_lines":
                        # 領収書の明細の初期値(2026-11-27)。発行はせず、会計の明細を見るだけ。
                        # ★発行履歴に残さないので、ダイアログを開いただけでは記録されない。
                        _d = db_query.receipt_doc_data(con, q1("slip_id"))
                        result = {"total": _d["total"], "lines": _d["lines"],
                                  "by_rate": _d["by_rate"]}
                    elif path == "/api/receipt_doc_history":
                        # その伝票の領収書の発行履歴(二重発行の確認用)
                        result = {"history": db_query.receipt_doc_history(con, q1("slip_id"))}
                    elif path == "/api/multi_search_fields":
                        # 複合検索で選べる項目と選択肢(定義は db_query.MULTI_FIELDS が唯一の正)
                        result = db_query.multi_search_fields(con)
                    elif path == "/api/detailed_search":
                        # 詳細検索(顧客属性＋購入商品＋処方箋のAND)。全パラメータをそのまま渡す
                        result = db_query.detailed_customer_search(
                            con, {k: v[0] for k, v in qs.items()})
                    elif path == "/api/masters":
                        result = {"masters": db_query.master_types()}
                    elif path == "/api/master":
                        result = db_query.list_master_items(con, q1("type"))
                    elif path == "/api/daily_sales":
                        # payMethods=支払方法別の内訳(現金がいくら/クレジットがいくら)
                        result = {"lines": db_query.daily_sales(con, q1("date")),
                                  "payMethods": db_query.payment_totals(con, q1("date")),
                                  # CSVの「支払方法ごとの列」。定義は db_query が持ち、
                                  # 画面はこれを受け取って列を作る(対で持たないため)
                                  "payColumns": db_query.PAY_COLUMNS,
                                  "payColumnOf": db_query.PAY_COLUMN_OF}
                    elif path == "/api/name_print":
                        # ★お名前が機器(カード券面・レシート)でどう刷られるか。
                        #   判定は**機器に送るのと同じ関数**(devices)で行う。
                        #   name で聞く(領収書の宛名は手入力なので、顧客IDでは足りない)
                        result = db_query.name_print_check(con, q1("name"))
                    elif path == "/api/documents":
                        result = {"documents": db_query.list_documents(con, q1("limit", "100"))}
                    else:  # /api/slip_lines
                        result = {"lines": db_query.slip_lines(con, q1("from"), q1("to"),
                                                              q1("staff"), q1("supplier"), q1("store"))}
                finally:
                    con.close()
                if role == "part":
                    # パートには原価(下代)を送らない(サーバー側で強制。UI非表示は補助)
                    if path == "/api/products":
                        for row in result.get("rows") or []:
                            if len(row) > 9:
                                row[9] = None
                    elif path == "/api/product" and isinstance(result, dict):
                        result.pop("cost_price", None)
                        result.pop("fucho", None)  # 符丁は下代そのものなのでパートには送らない
                    elif path == "/api/slip_lines":
                        # 売上伝票明細表のCSVに下代を出すようにしたので(2026-09-28)、
                        # パートには**そもそも送らない**(画面で隠すだけでは通信を見れば分かる)
                        for ln in result.get("lines") or []:
                            ln.pop("cost", None)
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/postal":
                # 郵便番号→住所検索(zipcloudへの中継)。オフライン時はエラーを返すだけ
                zipc = re.sub(r"[^0-9]", "", self.path.split("zip=")[-1])
                if len(zipc) != 7:
                    return self._send(400, json.dumps({"error": "郵便番号は7桁で入力してください"}, ensure_ascii=False).encode("utf-8"))
                try:
                    with urllib.request.urlopen(
                            "https://zipcloud.ibsnet.co.jp/api/search?zipcode=" + zipc, timeout=5) as r:
                        data = json.load(r)
                    res = (data.get("results") or [None])[0]
                    if not res:
                        return self._send(404, json.dumps({"error": "該当する住所が見つかりません"}, ensure_ascii=False).encode("utf-8"))
                    addr = (res.get("address1") or "") + (res.get("address2") or "") + (res.get("address3") or "")
                    return self._send(200, json.dumps({"address": addr}, ensure_ascii=False).encode("utf-8"))
                except Exception:  # noqa: BLE001
                    return self._send(502, json.dumps({"error": "住所検索に接続できません(オフライン?)。手入力してください"}, ensure_ascii=False).encode("utf-8"))
            self._send(404, json.dumps({"error": "not found"}).encode())
        except Exception as e:  # noqa: BLE001
            # 画面のお知らせは数秒で消えてしまうので、原因を追えるようログにも残す
            applog.write("エラー", f"{self.path.split('?', 1)[0]} : {e}")
            self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))

    # パート権限では使えない操作(原価に触れる・商品/マスタを書き換える系)。
    # サーバー側で強制する(UIのボタン非表示は補助にすぎない)。docs/access-control.md 参照。
    PART_DENIED_POSTS = {
        "/api/product", "/api/product_update", "/api/product_delete",
        "/api/product_image", "/api/product_image_clear",
        "/api/photo_pool", "/api/photo_pool_assign", "/api/photo_pool_delete",
        "/api/supplier_genre", "/api/supplier_fucho", "/api/supplier_code",
        "/api/supplier_save",   # 仕入先の追加・改名・削除(商品台帳の仕入先名を動かす)。2026-10-12
        "/api/master_item", "/api/rank_apply", "/api/rank_rules",
        "/api/correct_line_amount",   # 売上金額の訂正(金額と売掛を動かす)。2026-11-07
        "/api/regroup_lines",        # 明細の組み替え(分ける/まとめる)。2026-11-18
        "/api/split_slip",           # 伝票分割(別のお客様へ分けて渡す)。2026-11-23
        "/api/slip_payments",        # 支払方法の訂正(売掛・ポイントを動かす)。2026-11-29
        "/api/stocktake_scan", "/api/stocktake_reset",
        "/api/stocktake_start", "/api/stocktake_close",   # 棚卸しの控え(2026-11-05)
        "/api/stocktake_snapshot", "/api/stocktake_rename", "/api/fiscal_month",  # 2026-11-16
        "/api/settle_consignment",
        "/api/consign_to_stock",   # 受託品の買取(在庫と原価を動かす)。2026-10-01
        "/api/point_settings", "/api/tag_settings", "/api/warranty_settings",
    }
    # ★「ポイントを修正」はパートにも開く(2026-09-10 店の指定)。
    #   レジで気づいた食い違いをその場で直せないと、社員待ちでお客様を待たせる。
    #   代わりに**理由を必須にし、操作したログインユーザーを履歴に残す**ことで追える
    #   ようにしてある(adjust_points の operator)。
    # 管理者のみの操作(担当者マスタ・ログインユーザー管理)
    ADMIN_ONLY_POSTS = {"/api/staff", "/api/app_user", "/api/app_user_logout", "/api/app_user_order",
                        "/api/backup_now", "/api/backup_settings", "/api/integrity_check",
                        "/api/customer_merge"}

    def do_POST(self):
        try:
            path = self.path.split("?", 1)[0]  # クエリを除いた経路で判定
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            # ── 認証不要: ログイン/ログアウト ──
            if path == "/api/login":
                con = connect()
                try:
                    result = db_query.login_user(con, payload.get("user_id"), payload.get("password"))
                except ValueError as e:
                    return self._send(401, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                body = json.dumps({"ok": True, "first_time": result["first_time"],
                                   "user": result["user"]}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                # Cookieを配る応答は _send を通らないので、保存禁止をここでも明示する
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Set-Cookie",
                                 f"tokiwa_session={result['token']}; Path=/; HttpOnly; SameSite=Lax; "
                                 f"Max-Age={db_query.SESSION_HOURS * 3600}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/logout":
                con = connect()
                db_query.logout_user(con, self._session_token())
                con.close()
                body = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                # 同上。ログアウト応答が保存されると「戻る」で古い状態が戻りかねない
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Set-Cookie", "tokiwa_session=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            # ── ここから先はログイン必須 ──
            user = self._current_user()
            if not user:
                return self._deny("ログインしてください(ページを再読み込みするとログイン画面が出ます)", 401)
            role = user.get("role")
            if role == "part" and path in self.PART_DENIED_POSTS:
                return self._deny("この操作はパート権限では行えません")
            if path in self.ADMIN_ONLY_POSTS and role != "admin":
                return self._deny("この操作は管理者のみ行えます")
            if path == "/api/app_user":
                con = connect()
                result = db_query.save_app_user(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/app_user_logout":
                con = connect()
                result = db_query.logout_user_all(con, payload.get("id"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/app_user_order":
                # ユーザーの並び替え。画面から全員ぶんの並びを受け取って総入れ替えする
                con = connect()
                try:
                    result = db_query.save_app_user_order(con, payload.get("ids"))
                except ValueError as e:
                    con.close()
                    return self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/checkout":
                con = connect()
                result = db_query.checkout(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            # ── 機器(フェーズ2)。機器OFFモードでは devices 側が何も送信せず skipped を返す ──
            # ★レジPC以外から機器を動かす要求は断る(2026-09-18 案1)。画面でもボタンを
            #   隠しているが、別端末のブラウザが古いままの時もあるので**サーバーで止める**。
            if (path in DEVICE_PATHS or (path == "/api/receipt_doc" and payload.get("mode") == "print")) \
                    and not device_here(self.client_address[0]):
                applog.write("機器", f"{path} を別端末から呼ばれたので断りました"
                                     f"(要求元={self.client_address[0]})")
                return self._send(200, json.dumps({"error": DEVICE_DENY_MSG},
                                                  ensure_ascii=False).encode("utf-8"))
            if path == "/api/receipt_print":
                con = connect()
                try:
                    receipt = db_query.receipt_data(con, payload.get("slip_id"), payload.get("deposit"))
                finally:
                    con.close()
                # ポイントの行を刷るかどうか(レジ画面の指定。既定は刷らない。2026-09-02)
                receipt["show_points"] = bool(payload.get("show_points"))
                result = devices.print_receipt(receipt, drawer=payload.get("drawer", True))
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/multi_search":
                # 複合検索(条件を行で足していく)。条件が多く入れ子になるのでPOSTで受ける
                con = connect()
                try:
                    result = db_query.multi_customer_search(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/customer_dup_check":
                # 登録前の重複警告(登録は止めない。同じ電話番号のご家族もあるため)
                con = connect()
                result = db_query.check_customer_duplicate(
                    con, payload.get("tel"), payload.get("name"),
                    payload.get("kana"), payload.get("customer_id"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/customer_merge":
                # 顧客統合(取り消せない)。管理者のみ
                con = connect()
                try:
                    result = db_query.merge_customers(con, payload.get("keep_id"),
                                                      payload.get("merge_id"), user.get("name"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/warranty":
                # 保証書に刷る値(台紙へ重ね刷りするので値と写真だけ)
                con = connect()
                try:
                    result = db_query.warranty_data(con, payload.get("line_id"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps({"ok": True, "doc": result}, ensure_ascii=False).encode("utf-8"))
            if path == "/api/care_done":
                # ホームの「お声がけ」の✓(アプローチ履歴に記録して一覧から消す)
                con = connect()
                try:
                    result = db_query.record_care_done(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/sheet_to_csv":
                # Excelのファイル(.xlsx / 古い .xls)を読んでCSVの文字にして返す。
                # ★画面側は今までどおりCSVとして扱えるので、顧客IDの拾い方と
                #   DM送付不可の判定が2つに分かれない(片方だけ直して差が出るのを防ぐ)。
                # ★パートも使える(DMの作業は全員に開いている)。
                try:
                    raw = base64.b64decode(payload.get("data") or "")
                except (ValueError, TypeError):
                    raw = b""
                try:
                    text = sheet_read.read_to_csv(payload.get("filename") or "", raw)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                return self._send(200, json.dumps({"csv": text}, ensure_ascii=False).encode("utf-8"))
            if path == "/api/kuroneko_b2_export":
                # DM便の宛名をクロネコB2の取込テンプレート形式(xlsx)で書き出す
                con = connect()
                try:
                    rows, skipped, blocked = db_query.kuroneko_b2_customers(con, payload.get("ids") or [])
                finally:
                    con.close()
                if not rows:
                    msg = "書き出せる顧客がいません"
                    if blocked:
                        msg += "(DM送付不可: " + blocked + ")"
                    else:
                        msg += "(電話番号・郵便番号・住所・名前が必要です)"
                    return self._send(200, json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8"))
                try:
                    xbytes = kuroneko_b2.export_bytes(rows)
                except ValueError as e:
                    # openpyxl 未導入など。画面にそのまま出せる日本語の案内が入っている
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                result = {
                    "ok": True,
                    "filename": "kuroneko_b2_" + datetime.date.today().strftime("%Y%m%d") + ".xlsx",
                    "data_base64": base64.b64encode(xbytes).decode("ascii"),
                    "count": len(rows),
                    "skipped": skipped,
                    "blocked": blocked,
                }
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/void_receipt_print":
                # 返品レシート(お客様控+店控)。現金売上の返品ならドロワーも開ける
                con = connect()
                try:
                    doc = db_query.void_receipt_data(con, payload.get("line_id"), payload.get("slip_id"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                result = devices.print_void_receipt(doc)
                result["doc"] = doc
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receipt_doc":
                # 領収書: data=データだけ返す(A4版を画面で組む) / print=レシートプリンタで印字
                con = connect()
                try:
                    doc = db_query.receipt_doc_data(con, payload.get("slip_id"),
                                                    payload.get("to_name"), payload.get("note"),
                                                    payload.get("reissue"),
                                                    payload.get("lines"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                doc["store"] = store_info.as_dict()
                # 明細を載せるかは画面の選択(2026-11-27)。印字側(A4・レシート)が見る
                doc["show_lines"] = bool(payload.get("show_lines"))
                # ★発行ボタンを押した時点で履歴に残す(店の指定 2026-09-05)。
                #   「出していないのに出したことになる」より「出したのに残らない」方が
                #   危険なため、A4のプレビューで取りやめた場合も残す。
                #   レシートプリンタは機器OFFだと印字しないので、その時は残さない。
                mode = "レシート" if payload.get("mode") == "print" else "A4"
                if payload.get("mode") == "print":
                    result = devices.print_receipt_doc(doc)
                    if not result.get("skipped"):
                        con = connect()
                        try:
                            doc["issued"] = db_query.save_receipt_doc(con, doc, mode)
                        finally:
                            con.close()
                    result["doc"] = doc
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
                con = connect()
                try:
                    doc["issued"] = db_query.save_receipt_doc(con, doc, mode)
                finally:
                    con.close()
                return self._send(200, json.dumps({"ok": True, "doc": doc}, ensure_ascii=False).encode("utf-8"))
            if path == "/api/drawer_open":
                result = devices.open_drawer()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/client_log":
                # 画面に出た赤い帯(⚠のお知らせ)と、画面側のエラーをログに残す(2026-09-18)。
                # ★理由: 「エラーは出ていたが内容を覚えていない」が続いたため。赤帯は
                #   押すまで消えない作りだが、次のお知らせが出れば消えるので後から読めない。
                # ★個人情報は書かない。画面側で「◯◯様」を伏せてから送っている。
                applog.write(str(payload.get("where") or "画面")[:20],
                             str(payload.get("message") or "")[:300])
                return self._send(200, b'{"ok":true}')
            if path == "/api/card_read":
                result = devices.card_read()
                # トキワ形式なら顧客名も返す(画面がそのまま選択できるように)
                if result.get("customer_id"):
                    con = connect()
                    row = con.execute("SELECT name FROM customers WHERE customer_id=?",
                                      (result["customer_id"],)).fetchone()
                    con.close()
                    if row:
                        result["name"] = row[0]
                    else:
                        result = {"error": f"カードの顧客ID({result['customer_id']})が台帳にありません"}
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_link":
                # keep=1 … 書いたあと排出せず装置内に保持する(レジでそのまま会計に進む時)
                result = devices.card_link(payload.get("customer_id"),
                                           keep=bool(payload.get("keep")))
                # ★磁気が書けたら「カードを持っている」と記録する(重複発行の防止)
                if result.get("ok"):
                    con = connect()
                    try:
                        result["card_written_at"] = db_query.mark_card_written(
                            con, payload.get("customer_id"))
                    finally:
                        con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_declined":
                # 「ポイントカードは要らない」の記録。on=0 で解除(やっぱり作る時)
                con = connect()
                try:
                    result = db_query.set_card_declined(
                        con, payload.get("customer_id"),
                        on=bool(payload.get("on", True)), staff=user.get("name") or "")
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_written_clear":
                # 「カードを書いた」記録の取り消し(他のお客様のカードを入れて書いた時)
                con = connect()
                try:
                    result = db_query.clear_card_written(con, payload.get("customer_id"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_read_cancel":
                result = devices.card_eject()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_issue":
                # カードに書き込む: 1回の挿入で 磁気書込(TKW+顧客ID)→券面印字→排出。
                # 新品(磁気が空)のカードでも使える。★挿入カードの磁気を上書きする
                cid = payload.get("customer_id")
                con = connect()
                try:
                    face = db_query.card_face_data(con, cid)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                result = devices.card_issue(cid, face)
                # ★券面の印字に失敗しても磁気は書けているので「持っている」として記録する
                if result.get("ok"):
                    con = connect()
                    try:
                        result["card_written_at"] = db_query.mark_card_written(con, cid)
                    finally:
                        con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/card_face":
                # 会計確定後の券面リライト(保持中カードのポイント等を書き換えて排出)。
                # 失敗しても会計・ポイント残高(DB)は成立済み。券面は次回来店時に書き直せる
                con = connect()
                try:
                    face = db_query.card_face_data(con, payload.get("customer_id"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                result = devices.card_face_print(face)
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/point_settings":
                con = connect()
                result = db_query.save_point_settings(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/tag_settings":
                # 値札の印字位置の補正(mm)。端末ではなくDBに置くので全PCで同じ値になる
                con = connect()
                result = db_query.save_tag_settings(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/warranty_settings":
                # 保証書の印字位置の微調整(mm)。値札と同じくDBに置く(全PCで同じ位置になる)
                con = connect()
                result = db_query.save_warranty_settings(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/tag_data":
                # 値札に刷る項目を、選んだ商品キーの順に返す(値札印刷)。
                # ★読み取りだけ。パート権限でも使える(値札を刷るのは主に売場のため)
                con = connect()
                result = {"rows": db_query.tag_print_data(con, payload.get("keys"))}
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/backup_now":
                result = run_backup_and_record("手動")
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/integrity_check":
                result = run_integrity_and_record("手動")
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/backup_settings":
                con = connect()
                result = db_query.save_backup_settings(con, payload)
                con.close()
                result["local_dir"] = os.path.abspath(backup.LOCAL_DIR)
                result["dirs"] = backup.list_backups([backup.LOCAL_DIR] + _extra_dirs(result))
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/point_adjust":
                con = connect()
                # 誰が直したかを履歴に残す(パートも使えるようにしたため。2026-09-10)
                result = db_query.adjust_points(con, payload, operator=user.get("name") or "")
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/point_transfer":
                # ★ポイントを別のお客様に移す(2026-11-29 店の指定)。引く・足すを必ずセットで。
                #   手動修正と同じくパートも使える。誰が操作したかを履歴に残す。
                con = connect()
                try:
                    result = db_query.transfer_points(con, payload,
                                                      operator=user.get("name") or "")
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/sale_line_update":
                con = connect()
                result = db_query.update_sale_line(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/sale_line_link":
                # 番号なしで売った明細に、後日登録した商品の番号を紐づける(在庫も落とす)
                con = connect()
                try:
                    result = db_query.link_sale_line_product(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                applog.write("売上", "明細 #%s に商品 %s を紐づけました(在庫から落とし・操作 %s)"
                             % (result.get("line_id"), result.get("product_key"),
                                user.get("name") or "-"))
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/slip_reassign":
                # 売上伝票を別のお客様へ付け替える。operator(ログインユーザー)はサーバーが
                # 入れる=詐称できない。staff(担当者)と reason(理由)は画面からの必須入力。
                con = connect()
                try:
                    result = db_query.reassign_slip(con, payload.get("slip_id"),
                                                    payload.get("customer_id"), user.get("name"),
                                                    payload.get("staff"), payload.get("reason"))
                except ValueError as e:
                    con.close()
                    return self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/void_line":
                # operator(ログインユーザー)はサーバーが入れる=詐称できない。
                # staff(取消した担当者)と reason(理由)は画面からの必須入力
                con = connect()
                result = db_query.void_sale_line(con, payload.get("line_id"), user.get("name"),
                                                 payload.get("staff"), payload.get("reason"),
                                                 payload.get("refund_method"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/void_slip":
                con = connect()
                result = db_query.void_sale_slip(con, payload.get("slip_id"), user.get("name"),
                                                 payload.get("staff"), payload.get("reason"),
                                                 payload.get("refund_method"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/rank_apply":
                con = connect()
                result = db_query.apply_rank_updates(con, payload.get("kind") or "",
                                                     payload.get("from") or "", payload.get("to") or "",
                                                     bool(payload.get("include_bottom")))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/cash_movement":
                con = connect()
                result = db_query.add_cash_movement(con, payload, user.get("name"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/consign_to_stock":
                # 受託品を買い取って在庫にする(2026-10-01)。在庫と原価を動かすのでパートは不可
                # (PART_DENIED_POSTS に入れてある)。operator は記録用
                con = connect()
                try:
                    result = db_query.consignment_to_stock(con, payload, user.get("name"))
                except ValueError as e:
                    con.close()
                    return self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/cash_movement_void":
                # レジ入出金の取消(2026-09-24 案1)。記録は消さず打ち消しの行を足す。
                # operator(ログインユーザー)はサーバーが入れる=詐称できない。理由は必須
                con = connect()
                try:
                    result = db_query.void_cash_movement(con, payload.get("id"),
                                                         user.get("name"), payload.get("reason"))
                except ValueError as e:
                    con.close()
                    return self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receivable_add":
                con = connect()
                result = db_query.add_receivable(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receivable_update":
                con = connect()
                result = db_query.update_receivable(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receivable_delete":
                con = connect()
                result = db_query.delete_receivable(con, payload.get("id"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/rank_rules":
                con = connect()
                result = db_query.set_rank_rules(con, payload.get("rules") or [])
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/customer":
                con = connect()
                result = db_query.upsert_customer(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/family":
                con = connect()
                result = db_query.add_family(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/family_update":
                con = connect()
                result = db_query.update_family(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/family_delete":
                con = connect()
                result = db_query.delete_family(con, payload.get("id"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/stocktake_scan":
                con = connect()
                result = db_query.stocktake_scan(con, payload.get("product_no"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/stocktake_reset":
                con = connect()
                result = db_query.stocktake_reset(con)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/slip_payments":
                # ★支払方法の訂正(2026-11-29 店の指定)。「現金で受け取ったのにクレジットで
                #   打った」等。合計は変えないので売上・日報の金額は動かず、内訳だけが直る。
                con = connect()
                try:
                    payload["operator"] = user.get("id")
                    result = db_query.correct_slip_payments(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/split_slip":
                # ★伝票分割(2026-11-23 店の指定)。選んだ明細を別のお客様の新しい伝票へ移す。
                #   支払・ポイント・売掛も金額の比率で分ける。「顧客変更」は伝票まるごとのまま。
                con = connect()
                try:
                    payload["operator"] = user.get("id")
                    result = db_query.split_slip(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/regroup_lines":
                # ★明細の組み替え(2026-11-18 店の指定)。1点を2点に分ける/3点を2点にまとめる。
                #   合計が変わらないことが条件なので、売上・日報・売掛・ポイントは動かない。
                con = connect()
                try:
                    payload["operator"] = user.get("id")
                    result = db_query.regroup_sale_lines(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/correct_line_amount":
                # ★売上明細の金額を訂正する(2026-11-07 店の指定)。取消して打ち直さずに直す。
                #   返金が要る場合はサーバーが断り、「取消」を案内する。
                con = connect()
                try:
                    result = db_query.correct_sale_line_amount(
                        con, payload.get("line_id"), payload.get("amount"),
                        operator=user.get("id"), staff=payload.get("staff"),
                        reason=payload.get("reason"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/stocktake_start":
                # ★棚卸しを始める = その瞬間の在庫を丸ごと控える(2026-11-05 店の指定)
                con = connect()
                try:
                    result = db_query.stocktake_start(con, payload.get("batch_id"), payload.get("note"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path in ("/api/stocktake_snapshot", "/api/stocktake_rename", "/api/fiscal_month"):
                # 在庫の控えを取るだけ / 控えに名前を付ける / 決算月を決める(2026-11-16)
                con = connect()
                try:
                    if path == "/api/stocktake_snapshot":
                        result = db_query.take_stock_snapshot(con, payload.get("note"))
                    elif path == "/api/stocktake_rename":
                        result = db_query.rename_stocktake_batch(con, payload.get("batch_id"),
                                                                 payload.get("note"))
                    else:
                        result = db_query.set_fiscal_month(con, payload.get("fiscal_month"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/stocktake_close":
                con = connect()
                try:
                    result = db_query.stocktake_close(con)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/document":
                con = connect()
                result = db_query.save_document(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/supplier_genre":
                con = connect()
                result = db_query.set_supplier_genre(con, payload.get("name"), payload.get("genre"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/supplier_fucho":
                con = connect()
                result = db_query.set_supplier_fucho(con, payload.get("name"), payload.get("head"))
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/supplier_code":
                # 仕入先コード(宝飾ナビの仕入先コード)。同じコードの重複は断る
                con = connect()
                try:
                    result = db_query.set_supplier_code(con, payload.get("name"), payload.get("code"))
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/supplier_save":
                # 仕入先の追加・改名・削除。改名は商品台帳の仕入先名も一緒に直す(2026-10-12)
                con = connect()
                try:
                    result = db_query.save_supplier(con, payload)
                except ValueError as e:
                    return self._send(200, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/consignment_add":
                # 受託品をレジに通すための商品作成(催事)。原価は出さないためパートも可(会計操作の一部)
                con = connect()
                result = db_query.add_consignment(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/settle_consignment":
                con = connect()
                result = db_query.settle_consignment(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/staff":
                con = connect()
                result = db_query.save_staff(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/master_item":
                con = connect()
                result = db_query.save_master_item(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/product_image":
                # 商品写真の登録: ブラウザでリサイズ済みのJPEG(dataURL)を受け取り保存する
                pk = str(payload.get("product_key") or "").strip()
                data = payload.get("image") or ""
                if not pk or not data:
                    raise ValueError("商品と画像を指定してください")
                raw = _decode_image_b64(data)
                safe = re.sub(r"[^A-Za-z0-9_-]", "_", pk)
                fname = f"{safe}_{int(time.time())}.jpg"
                os.makedirs(IMAGES, exist_ok=True)
                with open(os.path.join(IMAGES, fname), "wb") as f:
                    f.write(raw)
                reset_img_index()  # 新ファイルを索引に載せ直す
                con = connect()
                result = db_query.set_product_image(con, pk, fname)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/product_image_clear":
                # 商品写真の取り消し(間違って登録した写真を外す)。実ファイルも削除する。
                pk = str(payload.get("product_key") or "").strip()
                if not pk:
                    raise ValueError("商品が指定されていません")
                con = connect()
                result = db_query.clear_product_image(con, pk)
                con.close()
                old_file = result.get("removed_file")
                if old_file:
                    fpath = image_path(old_file)
                    if fpath and os.path.isfile(fpath):
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
                    reset_img_index()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/photo_pool":
                # 写真プールへの一括アップロード: まとめて撮った複数枚を、商品登録前に
                # 先に保存しておく(商品登録・修正の時にここから選んで紐づける)。
                images = payload.get("images") or []
                if not isinstance(images, list) or not images:
                    raise ValueError("画像を指定してください")
                if len(images) > 40:
                    raise ValueError("一度にアップロードできるのは40枚までです")
                os.makedirs(IMAGES, exist_ok=True)
                con = connect()
                added = []
                for data in images:
                    raw = _decode_image_b64(data)
                    fname = f"pool_{uuid.uuid4().hex}.jpg"
                    with open(os.path.join(IMAGES, fname), "wb") as f:
                        f.write(raw)
                    pid = db_query.add_photo_pool_entry(con, fname)
                    added.append({"id": pid, "filename": fname})
                con.close()
                reset_img_index()
                return self._send(200, json.dumps({"added": added}, ensure_ascii=False).encode("utf-8"))
            if path == "/api/photo_pool_assign":
                # プールの1枚を商品に割り当て(image_fileに設定してプールから外す)
                pool_id = payload.get("pool_id")
                pk = str(payload.get("product_key") or "").strip()
                if not pool_id or not pk:
                    raise ValueError("写真と商品を指定してください")
                con = connect()
                result = db_query.assign_photo_pool(con, pool_id, pk)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/photo_pool_delete":
                # プールから1枚を除外(使わない写真の整理。実ファイルも削除)
                pool_id = payload.get("pool_id")
                if not pool_id:
                    raise ValueError("写真を指定してください")
                con = connect()
                fname = db_query.delete_photo_pool_row(con, pool_id)
                con.close()
                fpath = image_path(fname)
                if fpath and os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
                reset_img_index()
                return self._send(200, json.dumps({"deleted": pool_id}, ensure_ascii=False).encode("utf-8"))
            if path == "/api/prescription":
                con = connect()
                result = db_query.add_prescription(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/product":
                con = connect()
                # ★2026-09-02: 個数(qty)に対応。同じ商品を10個仕入れる時に1回で登録できる
                #   (トキワは1商品=1点なので、行を10本作る。数量の列は持たせない)。
                try:
                    result = db_query.add_products(con, payload)
                finally:
                    con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/product_update":
                con = connect()
                result = db_query.update_product(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/product_delete":
                # 商品の削除(誤登録の訂正。B-7)。販売履歴があれば db_query 側で拒否される。
                pk = str(payload.get("product_key") or "").strip()
                if not pk:
                    raise ValueError("商品が指定されていません")
                con = connect()
                result = db_query.delete_product(con, pk)
                con.close()
                image_file = result.get("image_file")
                if image_file:
                    fpath = image_path(image_file)
                    if fpath and os.path.isfile(fpath):
                        try:
                            os.remove(fpath)
                        except OSError:
                            pass
                    reset_img_index()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/repair":
                con = connect()
                result = db_query.add_repair(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/repair_photo":
                # 修理お預かり品の写真登録(ブラウザでリサイズ済みJPEGのdataURLを複数受け取り保存)。B-6
                rid = payload.get("repair_id")
                images = payload.get("images") or []
                if not rid or not isinstance(images, list) or not images:
                    raise ValueError("修理伝票と画像を指定してください")
                if len(images) > 20:
                    raise ValueError("一度にアップロードできるのは20枚までです")
                os.makedirs(IMAGES, exist_ok=True)
                saved = []
                for data in images:
                    raw = _decode_image_b64(data)
                    fname = f"repair_{int(rid)}_{uuid.uuid4().hex}.jpg"
                    with open(os.path.join(IMAGES, fname), "wb") as f:
                        f.write(raw)
                    saved.append(fname)
                reset_img_index()
                con = connect()
                result = db_query.add_repair_photos(con, rid, saved)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/repair_status":
                con = connect()
                result = db_query.update_repair_status(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receivable_payment":
                con = connect()
                result = db_query.add_receivable_payment(con, payload)
                con.close()
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            if path == "/api/receivable_payment_bulk":
                # 金額だけでまとめて入金(古い売掛から順に充当)。1件ずつの入金も残してある
                con = connect()
                try:
                    result = db_query.add_receivable_payment_bulk(con, payload)
                finally:
                    con.close()
                applog.write("売掛", "まとめて入金 %s円(顧客 %s / 充当 %s件 / 預り %s円 / 操作 %s)"
                             % (format(result["amount"], ","), result["customer_id"],
                                len(result["allocations"]), format(result["over"], ","),
                                user.get("name") or "-"))
                return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
            self._send(404, json.dumps({"error": "not found"}).encode())
        except ValueError as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))
        except Exception as e:  # noqa: BLE001
            # 画面のお知らせは数秒で消えてしまうので、原因を追えるようログにも残す
            applog.write("エラー", f"{self.path.split('?', 1)[0]} : {e}")
            self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"))


def main():
    # 引数: 数字=ポート / "lan"=店内共有 / "kiki"=機器モード / "nologo"=ロゴなし表示テスト。順不同
    global HW_ENABLED, NO_LOGO
    port = 8760
    lan = False
    for a in sys.argv[1:]:
        if a.isdigit():
            port = int(a)
        elif a.lower() in ("lan", "share", "kyoyu"):
            lan = True
        elif a.lower() in ("kiki", "hw", "hardware"):
            HW_ENABLED = True
        elif a.lower() == "nologo":
            NO_LOGO = True
    devices.ENABLED = HW_ENABLED  # 機器制御層に伝える(OFFなら一切送信しない)
    # ★このPC自身のIPも「機器を動かしてよい要求元」に入れる(2026-09-18)。
    #   レジPCのブラウザが http://localhost:8760/ ではなく LAN のIPで開いていることも
    #   あるので、ループバックだけで判定するとレジPCで機器が使えなくなってしまう。
    try:
        own = lan_ip()
        if own:
            LOCAL_IPS.add(own)
        LOCAL_IPS.update(socket.gethostbyname_ex(socket.gethostname())[2] or [])
    except Exception:  # noqa: BLE001 判定できなくても起動は止めない
        pass
    if already_running(port):
        print("=" * 60)
        print(f"【中止】トキワは既に起動しています(ポート {port})。")
        print("  二重に起動すると、ブラウザがどちらに繋がるか分からなくなります。")
        print("  片方が機器OFFだと『レシートが出たり出なかったり』という状態になります。")
        print()
        print("  対処: 「トキワ サーバー」の黒いウィンドウを全部閉じてから、もう一度起動してください。")
        print(f"        今動いているトキワを使うだけなら http://localhost:{port}/ を開いてください。")
        print("=" * 60)
        applog.write("起動", f"二重起動を止めました(ポート{port}は使用中)")
        try:
            input("Enterキーで閉じます...")
        except EOFError:
            pass
        return
    host = "0.0.0.0" if lan else "127.0.0.1"
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"トキワ起動: http://localhost:{port}/")
    if HW_ENABLED:
        print("【機器モード ON】レシート印字・ドロワー・カード書込を行います(COMポート使用)。")
        print("  ※宝飾ナビが機器を使用中だと通信できません。宝飾ナビを終了してから使ってください。")
    else:
        print("【機器モード OFF】レシート・ドロワー・カードには一切送信しません(安全なテストモード)。")
        print("  → 機器を使う時は「機器ありで起動.bat」から起動してください。")
    if NO_LOGO:
        print("【ロゴなしモード】ロゴ画像を配信しません(帳票・ログイン画面が正式店名の文字になる確認用)。")
        print("  ※表示テスト専用です。通常運用ではこのモードを使わないでください。")
    if lan:
        ip = lan_ip()
        print("【店内共有モード】他のPC・スマホ・iPadから下のURLで開けます(同じLAN内):")
        print(f"  http://{ip or 'このPCのIPアドレス'}:{port}/")
        print("  ※各端末でログインが必要です。使える範囲はログインした人の権限(管理者/社員/パート)で決まります")
        print("  ※初回はWindowsファイアウォールの許可画面が出たら「アクセスを許可」してください")
    else:
        print("  → このPC専用です。他のPCから使う場合は「店内共有で起動.bat」を使ってください。")
    # 自動バックアップ(サーバー起動中に1日1回)。設定でOFFにできる
    con = connect()
    try:
        bset = db_query.backup_settings(con)
    finally:
        con.close()
    if bset.get("backup_enabled"):
        threading.Thread(target=backup_daemon, daemon=True).start()
        extra = _extra_dirs(bset)
        print(f"【自動バックアップ ON】1日1回 db/backups へ保存(世代 {bset.get('backup_keep')})。" +
              (f"店外保管先 {len(extra)}か所へも複製。" if extra else
               "★店外保管先が未設定です。設定→バックアップ で外付けHDD等を指定してください。"))
    else:
        print("【自動バックアップ OFF】設定→バックアップ でONにしてください。")
    print("  → 停止は Ctrl+C。")
    # その日どう起動したかを残す。「機器ONのはずなのに出ない」を後から切り分けるため
    applog.write("起動", f"機器モード{'ON' if HW_ENABLED else 'OFF'} / "
                         f"{'店内共有' if lan else 'このPCのみ'} / ポート{port} / "
                         f"プリンタ名={devices.PRINTER_NAME}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止しました")


if __name__ == "__main__":
    main()
