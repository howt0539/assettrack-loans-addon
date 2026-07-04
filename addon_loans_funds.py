# -*- coding: utf-8 -*-
"""貸款＋基金追蹤外掛（AssetTrack）

不修改主程式「資產追蹤.py」：由「啟動含貸款.py」載入主程式後呼叫 install(mod)，
以包裝 Handler 與注入頁面的方式加功能。朋友更新主程式後外掛仍可用。
資料存於 loans.json / funds.json（獨立檔案，更新不會被覆蓋）。
"""
import json
import os
import datetime
import threading
import urllib.parse

_LOCK = threading.Lock()
LOANS_FILE = None
FUNDS_FILE = None


# ---------- 檔案讀寫（原子寫入，與主程式同策略） ----------
def _load(path, default):
    if path and os.path.exists(path):
        try:
            return json.load(open(path, encoding="utf-8"))
        except Exception:
            return default
    return default


def _save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------- 日期／房貸數學 ----------
def _parse_date(s):
    try:
        return datetime.date.fromisoformat(str(s).strip())
    except (TypeError, ValueError):
        return None


def _add_month(d, pay_day):
    """下一期繳款日：月份 +1，日期對齊 pay_day（超過月底則取月底）。"""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    last = [31, 29 if y % 4 == 0 and (y % 100 != 0 or y % 400 == 0) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return datetime.date(y, m, min(int(pay_day or d.day), last))


def _months_left(next_due, end):
    """從下次繳款日到結束日還有幾期（含下次這期）。"""
    nd, ed = _parse_date(next_due), _parse_date(end)
    if not nd or not ed or ed < nd:
        return None
    return (ed.year - nd.year) * 12 + (ed.month - nd.month) + 1


def _annuity(balance, rate, n):
    """本息平均攤還月付金。rate 為年利率 %。"""
    if not n or n <= 0:
        return None
    r = rate / 1200.0
    if r <= 0:
        return balance / n
    return balance * r / (1 - (1 + r) ** (-n))


# ---------- 貸款 ----------
def _loan_calc(l):
    """回傳含衍生欄位的貸款 dict（利息、月付、期數進度、倒數天數、寬限期）。

    寬限期（grace_until）：下次繳款日還在寬限期內時只繳利息、不還本金；
    期滿後月付自動改為「餘額／剩餘期數」的本息平均攤還試算。
    """
    bal = float(l.get("balance", 0))
    rate = float(l.get("rate", 0))
    interest = round(bal * rate / 1200.0)
    n = _months_left(l.get("next_due"), l.get("end"))
    nd = _parse_date(l.get("next_due"))
    grace = _parse_date(l.get("grace_until"))
    in_grace = bool(grace and nd and nd <= grace)
    monthly = float(l.get("monthly") or 0)
    auto = False
    monthly_after = None
    if in_grace:
        monthly, auto = interest, True          # 寬限期：只繳息
        n_after = _months_left(_add_month(grace, l.get("pay_day")).isoformat(), l.get("end"))
        est = _annuity(bal, rate, n_after)
        if est:
            monthly_after = round(est)          # 期滿後的攤還月付（試算）
    elif monthly <= 0:
        est = _annuity(bal, rate, n)
        if est:
            monthly, auto = round(est), True
    principal = 0 if in_grace else (max(0, round(monthly - interest)) if monthly else 0)
    days = (nd - datetime.date.today()).days if nd else None
    total_p = int(l.get("total_periods") or 0)
    paid_p = max(0, total_p - n) if (total_p and n is not None) else None
    return {**l, "interest": interest, "monthly_calc": round(monthly),
            "monthly_auto": auto, "principal": principal,
            "in_grace": in_grace, "monthly_after_grace": monthly_after,
            "months_left": n, "days": days,
            "paid_periods": paid_p,
            "progress_pct": round(paid_p / total_p * 100, 1) if (paid_p is not None and total_p) else None,
            "year_interest": interest * 12}


def loans_payload():
    loans = [_loan_calc(l) for l in _load(LOANS_FILE, [])]
    loans.sort(key=lambda x: x["days"] if x["days"] is not None else 9999)
    return {"loans": loans,
            "total_debt": round(sum(l["balance"] for l in loans)),
            "monthly_total": round(sum(l["monthly_calc"] for l in loans)),
            "due_30d": round(sum(l["monthly_calc"] for l in loans
                                 if l["days"] is not None and l["days"] <= 30)),
            "year_interest_total": round(sum(l["year_interest"] for l in loans))}


def handle_loans(b):
    act = (b.get("action") or "").strip()
    with _LOCK:
        loans = _load(LOANS_FILE, [])
        if act in ("add", "edit"):
            try:
                item = {"name": str(b.get("name", "")).strip()[:40],
                        "balance": round(float(b.get("balance"))),
                        "rate": round(float(b.get("rate", 0)), 4),
                        "monthly": round(float(b.get("monthly") or 0)),
                        "pay_day": min(31, max(1, int(b.get("pay_day") or 1))),
                        "next_due": str(b.get("next_due", "")).strip(),
                        "end": str(b.get("end", "")).strip(),
                        "start": str(b.get("start", "")).strip(),
                        "grace_until": str(b.get("grace_until", "")).strip(),
                        "total_periods": max(0, int(b.get("total_periods") or 0)),
                        "account": str(b.get("account", "")).strip()[:60],
                        "note": str(b.get("note", "")).strip()[:200]}
            except (TypeError, ValueError):
                return {"ok": False, "error": "金額／利率／期數格式錯誤"}
            if not item["name"] or item["balance"] < 0:
                return {"ok": False, "error": "請填名稱與正確餘額"}
            if not _parse_date(item["next_due"]):
                return {"ok": False, "error": "下次繳款日格式須為 YYYY-MM-DD"}
            for k in ("end", "start", "grace_until"):
                if item[k] and not _parse_date(item[k]):
                    return {"ok": False, "error": f"日期格式須為 YYYY-MM-DD（{k}）"}
            if act == "add":
                item["id"] = max([l.get("id", 0) for l in loans] + [0]) + 1
                item["history"] = []
                loans.append(item)
            else:
                old = next((l for l in loans if l.get("id") == b.get("id")), None)
                if not old:
                    return {"ok": False, "error": "找不到此貸款"}
                old.update(item)
            _save(LOANS_FILE, loans)
            return {"ok": True, "msg": f"已儲存 {item['name']}"}
        if act == "delete":
            n0 = len(loans)
            loans = [l for l in loans if l.get("id") != b.get("id")]
            if len(loans) == n0:
                return {"ok": False, "error": "找不到此貸款"}
            _save(LOANS_FILE, loans)
            return {"ok": True, "msg": "已刪除"}
        if act == "pay":
            l = next((x for x in loans if x.get("id") == b.get("id")), None)
            if not l:
                return {"ok": False, "error": "找不到此貸款"}
            c = _loan_calc(l)
            nd = _parse_date(l.get("next_due")) or datetime.date.today()
            l["balance"] = max(0, round(l["balance"] - c["principal"]))
            l["next_due"] = _add_month(nd, l.get("pay_day")).isoformat()
            l.setdefault("history", []).insert(0, {
                "date": datetime.date.today().isoformat(),
                "due": nd.isoformat(),
                "paid": c["monthly_calc"], "principal": c["principal"],
                "interest": c["interest"], "balance_after": l["balance"]})
            l["history"] = l["history"][:60]
            _save(LOANS_FILE, loans)
            return {"ok": True, "msg": f"{l['name']} 已記一期：本金 -{c['principal']:,}，下次 {l['next_due']}"}
    return {"ok": False, "error": "未知動作"}


# ---------- 基金（手動市值；平台不提供基金報價） ----------
def _fund_calc(f):
    inv = float(f.get("invested", 0))
    val = float(f.get("value", 0))
    units = float(f.get("units") or 0)
    return {**f,
            "pnl": round(val - inv),
            "pnl_pct": round((val - inv) / inv * 100, 2) if inv else 0,
            "avg_nav": round(inv / units, 4) if units else None}


def funds_payload():
    funds = [_fund_calc(f) for f in _load(FUNDS_FILE, [])]
    return {"funds": funds,
            "total_value": round(sum(float(f.get("value", 0)) for f in funds)),
            "total_invested": round(sum(float(f.get("invested", 0)) for f in funds))}


def handle_funds(b):
    act = (b.get("action") or "").strip()
    today = datetime.date.today().isoformat()
    with _LOCK:
        funds = _load(FUNDS_FILE, [])
        if act in ("add", "edit"):
            try:
                units = float(b.get("units") or 0)
                nav = float(b.get("nav") or 0)
                value = float(b.get("value") or 0)
                if units > 0 and nav > 0:
                    value = units * nav          # 有單位數＋淨值就以其為準
                item = {"name": str(b.get("name", "")).strip()[:60],
                        "invested": round(float(b.get("invested"))),
                        "units": round(units, 4), "nav": round(nav, 4),
                        "value": round(value),
                        "note": str(b.get("note", "")).strip()[:200],
                        "updated": today}
            except (TypeError, ValueError):
                return {"ok": False, "error": "金額格式錯誤"}
            if not item["name"] or item["invested"] < 0 or item["value"] < 0:
                return {"ok": False, "error": "請填名稱與正確金額"}
            if act == "add":
                item["id"] = max([f.get("id", 0) for f in funds] + [0]) + 1
                funds.append(item)
            else:
                old = next((f for f in funds if f.get("id") == b.get("id")), None)
                if not old:
                    return {"ok": False, "error": "找不到此基金"}
                old.update(item)
            _save(FUNDS_FILE, funds)
            return {"ok": True, "msg": f"已儲存 {item['name']}"}
        if act in ("value", "nav"):
            f = next((x for x in funds if x.get("id") == b.get("id")), None)
            if not f:
                return {"ok": False, "error": "找不到此基金"}
            try:
                v = float(b.get("value") if act == "value" else b.get("nav"))
            except (TypeError, ValueError):
                return {"ok": False, "error": "數字格式錯誤"}
            units = float(f.get("units") or 0)
            if act == "nav":
                if units <= 0:
                    return {"ok": False, "error": "此基金未填單位數，請改用「更新市值」"}
                f["nav"] = round(v, 4)
                f["value"] = round(units * v)
            else:
                f["value"] = round(v)
                if units > 0:
                    f["nav"] = round(v / units, 4)
            f["updated"] = today
            _save(FUNDS_FILE, funds)
            return {"ok": True, "msg": f"{f['name']} 已更新，市值 {f['value']:,}"}
        if act == "delete":
            n0 = len(funds)
            funds = [f for f in funds if f.get("id") != b.get("id")]
            if len(funds) == n0:
                return {"ok": False, "error": "找不到此基金"}
            _save(FUNDS_FILE, funds)
            return {"ok": True, "msg": "已刪除"}
    return {"ok": False, "error": "未知動作"}


# ---------- 掛載 ----------
def install(mod):
    """把外掛掛上主程式模組：新增 /api/loans、/api/funds，並注入前端分頁。"""
    global LOANS_FILE, FUNDS_FILE
    LOANS_FILE = os.path.join(mod.BASE, "loans.json")
    FUNDS_FILE = os.path.join(mod.BASE, "funds.json")

    H = mod.Handler
    orig_get, orig_post = H.do_GET, H.do_POST

    def do_GET(self):
        p = urllib.parse.urlparse(self.path).path
        if p == "/api/loans":
            return self._json(loans_payload())
        if p == "/api/funds":
            return self._json(funds_payload())
        return orig_get(self)

    def do_POST(self):
        p = urllib.parse.urlparse(self.path).path
        if p in ("/api/loans", "/api/funds"):
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
            except Exception:
                return self._json({"ok": False, "error": "請求格式錯誤"})
            return self._json(handle_loans(body) if p == "/api/loans" else handle_funds(body))
        return orig_post(self)

    H.do_GET, H.do_POST = do_GET, do_POST
    if "</body>" in mod.PAGE:
        mod.PAGE = mod.PAGE.replace("</body>", _INJECT + "\n</body>", 1)


# ---------- 注入的前端（沿用主程式 .card/.num/.big/.grid 設計元件；找不到分頁列時退化成浮動按鈕） ----------
_INJECT = r"""
<style>
/* 沿用主程式設計語言：金色 mono 小標、tabular 數字、深墨綠卡片 */
#pane-loans .lf-item{background:var(--card2,#18221C);border:1px solid var(--line,#26332B);border-radius:11px;
 padding:15px 17px;margin-bottom:11px;transition:border-color .25s}
#pane-loans .lf-item:hover{border-color:rgba(176,141,79,.3)}
#pane-loans .lf-lhd{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 12px;margin-bottom:11px}
#pane-loans .lf-lhd .nm{font-size:16.5px;font-weight:700;letter-spacing:.3px}
#pane-loans .lf-lhd .bal{margin-left:auto;font-size:21px;font-weight:800}
#pane-loans .lf-lhd .bal small{font-size:10px;color:var(--sub);font-weight:400;letter-spacing:1.5px;margin-right:7px;font-family:var(--mono)}
#pane-loans .lf-badge{font-family:var(--mono);font-size:10px;letter-spacing:1px;color:var(--cy);
 border:1px solid rgba(176,141,79,.4);border-radius:99px;padding:1.5px 9px;white-space:nowrap}
#pane-loans .lf-badge.warn{color:var(--up);border-color:rgba(212,87,74,.45)}
#pane-loans .lf-badge.ok{color:var(--dn);border-color:rgba(67,179,126,.4)}
#pane-loans .lf-dgrid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px 16px}
#pane-loans .lf-dgrid.c6{grid-template-columns:repeat(6,minmax(0,1fr))}
@media(max-width:980px){#pane-loans .lf-dgrid,#pane-loans .lf-dgrid.c6{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:560px){#pane-loans .lf-dgrid,#pane-loans .lf-dgrid.c6{grid-template-columns:repeat(2,minmax(0,1fr))}}
#pane-loans .lf-dgrid .k{font-family:var(--mono);font-size:10px;letter-spacing:1.2px;color:var(--sub);
 text-transform:uppercase;display:block;margin-bottom:2px}
#pane-loans .lf-dgrid .w{font-size:14.5px}
#pane-loans .lf-dgrid .w .nw{white-space:nowrap}
#pane-loans .lf-dgrid .w.acct{font-size:12.5px;overflow-wrap:anywhere}
#pane-loans .lf-bar{display:block;height:4px;border-radius:99px;background:rgba(176,141,79,.14);margin-top:6px;overflow:hidden}
#pane-loans .lf-bar i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,var(--vi),var(--cy))}
#pane-loans .lf-due-soon{color:var(--up);font-weight:700}
#pane-loans .lf-due-near{color:var(--cy);font-weight:700}
#pane-loans .lf-actrow{display:flex;flex-wrap:wrap;gap:8px;margin-top:13px;padding-top:11px;border-top:1px dashed var(--line,#26332B)}
#pane-loans button.lf-act{width:auto;margin:0;padding:6px 13px;font-size:12.5px;border-radius:8px;
 background:transparent;border:1px solid var(--line,#26332B);color:var(--sub);box-shadow:none;font-weight:500}
#pane-loans button.lf-act:hover{transform:none;background:rgba(176,141,79,.08);border-color:rgba(176,141,79,.4);color:var(--cy)}
#pane-loans button.lf-act.pri{border-color:rgba(176,141,79,.5);color:var(--cy);font-weight:700}
#pane-loans button.lf-add{width:auto;margin:0;padding:7px 15px;font-size:12.5px;border-radius:9px;font-weight:700}
#pane-loans table.lf{width:100%;border-collapse:collapse;font-size:13.5px}
#pane-loans table.lf th{text-align:right;color:var(--sub);font-weight:500;font-family:var(--mono);font-size:10px;
 letter-spacing:1.2px;text-transform:uppercase;padding:6px 10px;border-bottom:1px solid var(--line,#26332B)}
#pane-loans table.lf td{text-align:right;padding:9px 10px;border-bottom:1px solid rgba(38,51,43,.6);white-space:nowrap}
#pane-loans table.lf th:first-child,#pane-loans table.lf td:first-child,
#pane-loans table.lf th:nth-child(2),#pane-loans table.lf td:nth-child(2){text-align:left}
#pane-loans table.lf tr:last-child td{border-bottom:none}
#pane-loans table.lf tr.sum td{border-top:1px solid var(--line,#26332B);font-weight:700}
#pane-loans .lf-form{display:none;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:10px;margin-top:14px;
 padding-top:14px;border-top:1px dashed var(--line,#26332B)}
#pane-loans .lf-form label{font-family:var(--mono);font-size:10px;letter-spacing:1px;color:var(--sub);display:block;margin-bottom:3px}
#pane-loans .lf-form button{margin-top:0}
#pane-loans .lf-msg{font-size:12.5px;color:var(--cy);margin-left:8px}
#pane-loans .lf-note{font-size:12px;color:var(--sub)}
#pane-loans .lf-hist{display:none;width:100%;margin-top:9px}
#pane-loans .lf-empty{color:var(--sub);font-size:13.5px;padding:6px 2px}
#lf-fab{position:fixed;right:18px;bottom:18px;z-index:9999;display:none;width:auto;padding:10px 16px;border-radius:99px}
@media(max-width:640px){#pane-loans .lf-lhd .bal{font-size:18px}}
</style>
<script>
(function(){
const P=document.createElement('section');P.className='tabpane';P.id='pane-loans';P.hidden=true;
P.innerHTML=`
<div class="grid">
 <div class="card"><h2>總負債</h2><div class="big num up" id="lfDebt">—</div><div class="sub" id="lfDebtSub"></div></div>
 <div class="card"><h2>淨資產</h2><div class="big num glow" id="lfNet">—</div><div class="sub">股票＋現金＋基金 − 負債</div></div>
 <div class="card"><h2>每月還款</h2><div class="big num" id="lfMon">—</div><div class="sub" id="lfMonSub"></div></div>
 <div class="card"><h2>最近繳款</h2><div class="big num" id="lfNextD" style="font-size:22px">—</div><div class="sub" id="lfNextSub"></div></div>
</div>
<div class="card" style="margin-bottom:var(--gap,14px)"><h2>繳款時程 SCHEDULE</h2>
 <div style="overflow-x:auto"><table class="lf"><thead>
  <tr><th>繳款日</th><th>項目</th><th>倒數</th><th>金額</th><th>本金</th><th>利息</th></tr></thead>
  <tbody id="lfCal"></tbody></table></div></div>
<div class="card" style="margin-bottom:var(--gap,14px)">
 <h2>貸款明細 LOANS<button class="lf-add" style="margin-left:auto" onclick="lfLoanForm()">＋ 新增</button></h2>
 <div id="lfLoanList"></div>
 <form class="lf-form" id="lfLF" onsubmit="return lfLoanSave(event)">
  <input type="hidden" id="lf_id">
  <span><label>名稱</label><input id="lf_name" required></span>
  <span><label>目前餘額</label><input id="lf_bal" type="number" step="1" required class="num"></span>
  <span><label>年利率 %</label><input id="lf_rate" type="number" step="0.001" value="0" class="num"></span>
  <span><label>月付金（0＝自動試算）</label><input id="lf_mon" type="number" step="1" value="0" class="num"></span>
  <span><label>下次繳款日</label><input id="lf_due" type="date" required></span>
  <span><label>結束日</label><input id="lf_end" type="date"></span>
  <span><label>起貸日</label><input id="lf_start" type="date"></span>
  <span><label>寬限期至（只繳息）</label><input id="lf_grace" type="date"></span>
  <span><label>總期數</label><input id="lf_total" type="number" step="1" value="0" class="num"></span>
  <span><label>扣款帳號</label><input id="lf_acct"></span>
  <span style="grid-column:1/-1"><label>備註</label><input id="lf_note"></span>
  <span style="grid-column:1/-1;display:flex;gap:10px;align-items:center">
   <button type="submit" class="lf-add">儲存</button>
   <button type="button" class="lf-act" onclick="lfHide('lfLF')">取消</button><span class="lf-msg" id="lfLMsg"></span></span>
 </form></div>
<div class="card">
 <h2>基金明細 FUNDS<button class="lf-add" style="margin-left:auto" onclick="lfFundForm()">＋ 新增</button></h2>
 <div id="lfFundList"></div>
 <form class="lf-form" id="lfFF" onsubmit="return lfFundSave(event)">
  <input type="hidden" id="lff_id">
  <span><label>基金名稱</label><input id="lff_name" required></span>
  <span><label>投入本金</label><input id="lff_inv" type="number" step="1" required class="num"></span>
  <span><label>單位數（可空）</label><input id="lff_units" type="number" step="0.0001" value="0" class="num"></span>
  <span><label>最新淨值（可空）</label><input id="lff_nav" type="number" step="0.0001" value="0" class="num"></span>
  <span><label>市值（有單位數＋淨值可空）</label><input id="lff_val" type="number" step="1" value="0" class="num"></span>
  <span><label>備註（平台等）</label><input id="lff_note"></span>
  <span style="grid-column:1/-1;display:flex;gap:10px;align-items:center">
   <button type="submit" class="lf-add">儲存</button>
   <button type="button" class="lf-act" onclick="lfHide('lfFF')">取消</button><span class="lf-msg" id="lfFMsg"></span></span>
 </form></div>`;
const panes=document.querySelectorAll('.tabpane');
if(panes.length){panes[panes.length-1].insertAdjacentElement('afterend',P);}else{document.body.appendChild(P);}
const nav=document.querySelector('.nav-i')?document.querySelector('.nav-i').parentElement:null;
function openLF(){if(typeof showTab==='function'&&nav){showTab('loans');}else{document.querySelectorAll('.tabpane').forEach(p=>p.hidden=(p.id!=='pane-loans'));}
 const tt=document.getElementById('tbTitle');if(tt)tt.textContent='貸款與基金';lfLoad();}
if(nav){const b=document.createElement('button');b.className='nav-i';b.dataset.t='loans';b.textContent='貸款/基金';b.onclick=openLF;nav.appendChild(b);}
else{const f=document.createElement('button');f.id='lf-fab';f.textContent='貸款/基金';f.style.display='block';f.onclick=openLF;document.body.appendChild(f);}
const fmt=n=>(n==null||isNaN(n)?'—':Math.round(n).toLocaleString('en-US'));
const cd=d=>d==null?'':(d<0?'逾期'+(-d)+'天':(d===0?'今天':d+'天後'));
const cdCls=d=>d!=null&&d<=3?'lf-due-soon':(d!=null&&d<=7?'lf-due-near':'');
async function jget(u){return (await fetch(u,{cache:'no-store'})).json();}
async function jpost(u,b){return (await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)})).json();}
window.lfHide=id=>{document.getElementById(id).style.display='none';};
let _loans=[],_funds=[];
const D=(k,w,extra)=>`<span><span class="k">${k}</span><span class="w num">${w}</span>${extra||''}</span>`;
const Da=(k,w)=>`<span><span class="k">${k}</span><span class="w num acct">${w}</span></span>`;
function loanCard(l){
 const badges=[l.in_grace?'<span class="lf-badge warn">寬限期 · 只繳息</span>':'',
   l.monthly_auto&&!l.in_grace?'<span class="lf-badge">月付試算</span>':'',
   l.rate<=0?'<span class="lf-badge ok">0 利率</span>':''].join('');
 const hist=(l.history||[]).slice(0,12).map(h=>`<tr><td>${h.due||h.date}</td><td></td><td>${fmt(h.paid)}</td><td>${fmt(h.principal)}</td><td>${fmt(h.interest)}</td><td>${fmt(h.balance_after)}</td></tr>`).join('');
 return `<div class="lf-item">
  <div class="lf-lhd"><span class="nm">${l.name}</span>${badges}
   <span class="lf-note">${l.note||''}</span>
   <span class="bal num"><small>餘額</small>${fmt(l.balance)}</span></div>
  <div class="lf-dgrid">
   ${D('年利率',l.rate+'%')}
   ${D('本期應繳'+(l.in_grace?'（利息）':''),fmt(l.monthly_calc))}
   ${D('本金／利息',fmt(l.principal)+' / '+fmt(l.interest))}
   ${D('還款日','每月 '+l.pay_day+' 號')}
   ${D('下次繳款',`<span class="${cdCls(l.days)}">${l.next_due||'—'}（${cd(l.days)}）</span>`)}
   ${D('期數進度',l.paid_periods!=null?l.paid_periods+' / '+l.total_periods+' 期':(l.months_left!=null?'剩 '+l.months_left+' 期':'—'),
      l.progress_pct!=null?'<span class="lf-bar"><i style="width:'+l.progress_pct+'%"></i></span>':'')}
   ${D('貸款期間','<span class="nw">'+(l.start||'?')+'</span> ～ <span class="nw">'+(l.end||'?')+'</span>')}
   ${Da('扣款帳號',l.account||'—')}
   ${D('寬限期滿',l.in_grace?'<span class="nw">'+(l.grace_until||'—')+'</span><div class="lf-note">期滿月付 '+fmt(l.monthly_after_grace)+'（試算）</div>':'—')}
   ${D('一年利息成本',fmt(l.year_interest))}
  </div>
  <div class="lf-actrow">
   <button class="lf-act pri" onclick="lfPay(${l.id})">✓ 已繳本期</button>
   <button class="lf-act" onclick="lfHist(${l.id})">繳款紀錄（${(l.history||[]).length}）</button>
   <button class="lf-act" onclick="lfLoanForm(${l.id})">編輯</button>
   <button class="lf-act" onclick="lfLoanDel(${l.id})">刪除</button>
   <div class="lf-hist" id="lfH${l.id}">${hist?'<table class="lf"><thead><tr><th>期別繳款日</th><th></th><th>繳款</th><th>本金</th><th>利息</th><th>繳後餘額</th></tr></thead><tbody>'+hist+'</tbody></table>':'<div class="lf-note">尚無紀錄，按「已繳本期」開始記。</div>'}</div>
  </div></div>`;}
function fundCard(f){
 const up=f.pnl>=0,c=up?'var(--up)':'var(--dn)';
 return `<div class="lf-item">
  <div class="lf-lhd"><span class="nm">${f.name}</span>
   <span class="lf-badge" style="color:${c};border-color:${c}">${(f.pnl>=0?'＋':'−')}${Math.abs(f.pnl_pct)}%</span>
   <span class="lf-note">${f.note||''}</span>
   <span class="bal num"><small>市值</small>${fmt(f.value)}</span></div>
  <div class="lf-dgrid c6">
   ${D('投入本金',fmt(f.invested))}
   ${D('損益',`<span style="color:${c}">${(f.pnl>=0?'+':'')+fmt(f.pnl)}</span>`)}
   ${D('單位數',f.units?f.units.toLocaleString('en-US'):'—')}
   ${D('平均申購淨值',f.avg_nav!=null?f.avg_nav:'—')}
   ${D('最新淨值',f.nav||'—')}
   ${D('更新日',f.updated||'—')}
  </div>
  <div class="lf-actrow">
   <button class="lf-act pri" onclick="lfFundNav(${f.id})">↻ 更新淨值</button>
   <button class="lf-act" onclick="lfFundVal(${f.id})">更新市值</button>
   <button class="lf-act" onclick="lfFundForm(${f.id})">編輯</button>
   <button class="lf-act" onclick="lfFundDel(${f.id})">刪除</button>
  </div></div>`;}
window.lfLoad=async function(){
 let ld={loans:[],total_debt:0,monthly_total:0,due_30d:0,year_interest_total:0},fd={funds:[],total_value:0},ad=null;
 try{[ld,fd]=await Promise.all([jget('/api/loans'),jget('/api/funds')]);}catch(e){}
 try{ad=await jget('/api/data');}catch(e){}
 _loans=ld.loans;_funds=fd.funds;
 document.getElementById('lfDebt').textContent=fmt(ld.total_debt);
 document.getElementById('lfDebtSub').textContent='一年利息成本約 '+fmt(ld.year_interest_total);
 document.getElementById('lfMon').textContent=fmt(ld.monthly_total);
 document.getElementById('lfMonSub').textContent='30 天內應繳 '+fmt(ld.due_30d);
 document.getElementById('lfNet').textContent=ad?fmt(ad.total+fd.total_value-ld.total_debt):'—';
 const up=ld.loans.filter(l=>l.days!=null)[0];
 document.getElementById('lfNextD').innerHTML=up?`<span class="${cdCls(up.days)}">${up.next_due.slice(5).replace('-','/')}</span>`:'—';
 document.getElementById('lfNextSub').textContent=up?up.name+'　'+fmt(up.monthly_calc)+'（'+cd(up.days)+'）':'';
 document.getElementById('lfCal').innerHTML=ld.loans.filter(l=>l.days!=null).map(l=>
  `<tr><td class="num">${l.next_due}</td><td>${l.name}${l.in_grace?' <span class="lf-badge warn">寬限</span>':''}</td>
   <td class="${cdCls(l.days)}">${cd(l.days)}</td>
   <td class="num">${fmt(l.monthly_calc)}</td><td class="num">${fmt(l.principal)}</td><td class="num">${fmt(l.interest)}</td></tr>`).join('')
  +(ld.loans.length?`<tr class="sum"><td></td><td>合計</td><td></td><td class="num">${fmt(ld.monthly_total)}</td><td class="num">${fmt(ld.loans.reduce((s,l)=>s+l.principal,0))}</td><td class="num">${fmt(ld.loans.reduce((s,l)=>s+l.interest,0))}</td></tr>`:'<tr><td colspan="6" class="lf-empty">尚無貸款。</td></tr>');
 document.getElementById('lfLoanList').innerHTML=ld.loans.map(loanCard).join('')||'<div class="lf-empty">尚無貸款，按右上「＋ 新增」。</div>';
 document.getElementById('lfFundList').innerHTML=fd.funds.map(fundCard).join('')||'<div class="lf-empty">尚無基金。</div>';
};
window.lfHist=id=>{const e=document.getElementById('lfH'+id);if(e)e.style.display=e.style.display==='block'?'none':'block';};
window.lfLoanForm=function(id){const l=_loans.find(x=>x.id===id)||{};
 document.getElementById('lfLF').style.display='grid';
 lf_id.value=l.id||'';lf_name.value=l.name||'';lf_bal.value=l.balance!=null?l.balance:'';
 lf_rate.value=l.rate!=null?l.rate:0;lf_mon.value=l.monthly||0;lf_due.value=l.next_due||'';lf_end.value=l.end||'';
 lf_start.value=l.start||'';lf_grace.value=l.grace_until||'';lf_total.value=l.total_periods||0;lf_acct.value=l.account||'';lf_note.value=l.note||'';};
window.lfLoanSave=async function(e){e.preventDefault();
 const b={action:lf_id.value?'edit':'add',id:lf_id.value?+lf_id.value:undefined,name:lf_name.value,balance:lf_bal.value,rate:lf_rate.value,monthly:lf_mon.value,pay_day:lf_due.value?+lf_due.value.slice(8,10):1,next_due:lf_due.value,end:lf_end.value,start:lf_start.value,grace_until:lf_grace.value,total_periods:lf_total.value,account:lf_acct.value,note:lf_note.value};
 const r=await jpost('/api/loans',b);document.getElementById('lfLMsg').textContent=r.msg||r.error||'';
 if(r.ok){lfHide('lfLF');lfLoad();}return false;};
window.lfPay=async function(id){const l=_loans.find(x=>x.id===id);if(!l)return;
 if(!confirm('確認「'+l.name+'」已繳本期？\n'+(l.in_grace?'寬限期：利息 '+fmt(l.interest)+'，本金不動':'本金 '+fmt(l.principal)+'＋利息 '+fmt(l.interest))+'，繳款日推進一個月。'))return;
 const r=await jpost('/api/loans',{action:'pay',id:id});if(!r.ok)alert(r.error);lfLoad();};
window.lfLoanDel=async function(id){const l=_loans.find(x=>x.id===id);if(!l)return;
 if(!confirm('刪除「'+l.name+'」？'))return;await jpost('/api/loans',{action:'delete',id:id});lfLoad();};
window.lfFundForm=function(id){const f=_funds.find(x=>x.id===id)||{};
 document.getElementById('lfFF').style.display='grid';
 lff_id.value=f.id||'';lff_name.value=f.name||'';lff_inv.value=f.invested!=null?f.invested:'';
 lff_units.value=f.units||0;lff_nav.value=f.nav||0;lff_val.value=f.value!=null?f.value:0;lff_note.value=f.note||'';};
window.lfFundSave=async function(e){e.preventDefault();
 const b={action:lff_id.value?'edit':'add',id:lff_id.value?+lff_id.value:undefined,name:lff_name.value,invested:lff_inv.value,units:lff_units.value,nav:lff_nav.value,value:lff_val.value,note:lff_note.value};
 const r=await jpost('/api/funds',b);document.getElementById('lfFMsg').textContent=r.msg||r.error||'';
 if(r.ok){lfHide('lfFF');lfLoad();}return false;};
window.lfFundNav=async function(id){const f=_funds.find(x=>x.id===id);if(!f)return;
 const v=prompt('「'+f.name+'」最新淨值：',f.nav||'');if(v===null)return;
 const r=await jpost('/api/funds',{action:'nav',id:id,nav:v});if(!r.ok)alert(r.error);lfLoad();};
window.lfFundVal=async function(id){const f=_funds.find(x=>x.id===id);if(!f)return;
 const v=prompt('「'+f.name+'」最新市值：',f.value);if(v===null)return;
 const r=await jpost('/api/funds',{action:'value',id:id,value:v});if(!r.ok)alert(r.error);lfLoad();};
window.lfFundDel=async function(id){const f=_funds.find(x=>x.id===id);if(!f)return;
 if(!confirm('刪除「'+f.name+'」？'))return;await jpost('/api/funds',{action:'delete',id:id});lfLoad();};
setInterval(()=>{if(!document.getElementById('pane-loans').hidden)lfLoad();},600000);
})();
</script>
"""
