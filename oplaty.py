"""Opłaty zarządcy do zapłaty: faktury mediów (woda, ciepło), śmieci i inne opłaty oraz zaliczki na podatek.

Zapłatę oznacza się ręcznie (przycisk „Zapłacono” z datą) albo z potwierdzeń przelewów w Gmailu:
  VeloBank  „Potwierdzenie wykonania transakcji” — odbiorca, tytuł i kwota w treści e-maila,
  mBank     „Potwierdzenie wykonania przelewu”  — PDF w załączniku (przelew do US: okres i symbol PIT-28).
Przelew jest dopasowywany po odbiorcy (OPEC → ciepło, MWiO → woda, US/PIT-28 → podatek, odpady → śmieci)
i kwocie do najstarszej niezapłaconej pozycji z tą samą kwotą. Każdy e-mail jest przetwarzany raz
(tabela przelewy_poczta); z PDF-a zapisywane są tylko odczytane pola, nie cała treść.

Podatek: zapłata to wpis w podatek_wplaty (ta sama tabela co na stronie Podatek).
"""
import email
import imaplib
import io
import re
from datetime import date, timedelta
from email.policy import default as POLITYKA
from email.utils import parsedate_to_datetime

from flask import flash, redirect, render_template, request, url_for

import gmail
from admin import Form, _get_or_404, _insert, bp
from app import get_db
from rozliczenia import OKRES_RE, budynki_lista, fmt_okres

OD = "2026-01"          # wcześniejsze faktury i podatek nie są pokazywane jako „do zapłaty”
DNI_NA_ZAPLATE = 14     # termin faktury bez wpisanego terminu: data wystawienia + 14 dni
NAZWY = {"woda": "Woda i ścieki", "cieplo": "Ciepło", "smieci": "Śmieci", "inne": "Inna opłata",
         "podatek": "Podatek PIT-28"}
RODZAJE_OPLAT = [("smieci", "Śmieci (opłata za odpady)"), ("inne", "Inna opłata")]

BANKI = [  # nadawca, początek tematu, nazwa banku
    ("bankowosc@velobank.pl", "Potwierdzenie wykonania transakcji", "VeloBank"),
    ("kontakt@mbank.pl", "Potwierdzenie wykonania przelewu", "mBank"),
]


# ---------- pozycje do zapłaty ----------
def _status(zaplacono, termin, dzis):
    if zaplacono:
        return "zaplacone"
    if termin and termin < dzis:
        return "po_terminie"
    return "do_zaplaty"


def _termin_faktury(f):
    if f["termin"]:
        return f["termin"]
    if f["data"]:
        try:
            return (date.fromisoformat(f["data"]) + timedelta(days=DNI_NA_ZAPLATE)).isoformat()
        except ValueError:
            return None
    return None


def pozycje(rok=None):
    """Wszystkie pozycje od OD (faktury, opłaty, podatek). rok: tylko pozycje z okresu w tym roku."""
    db = get_db()
    dzis = date.today().isoformat()
    nazwy_b = {b["id"]: b["nazwa"] for b in budynki_lista()}
    wynik = []
    for f in db.execute("SELECT * FROM faktury WHERE okres>=? ORDER BY okres, rodzaj", (OD,)):
        termin = _termin_faktury(f)
        wynik.append({"typ": "faktura", "id": f["id"], "rodzaj": f["rodzaj"], "okres": f["okres"],
                      "opis": f["numer"], "budynek": nazwy_b.get(f["budynek_id"]), "budynek_id": f["budynek_id"], "kwota": f["kwota"],
                      "termin": termin, "termin_wpisany": bool(f["termin"]), "zaplacono": f["zaplacono"],
                      "zrodlo": f["zaplata_zrodlo"], "status": _status(f["zaplacono"], termin, dzis)})
    for o in db.execute("SELECT * FROM oplaty WHERE okres>=? ORDER BY okres, rodzaj", (OD,)):
        wynik.append({"typ": "oplata", "id": o["id"], "rodzaj": o["rodzaj"], "okres": o["okres"],
                      "opis": o["opis"] or "", "budynek": nazwy_b.get(o["budynek_id"]), "budynek_id": o["budynek_id"], "kwota": o["kwota"],
                      "termin": o["termin"], "termin_wpisany": True, "zaplacono": o["zaplacono"],
                      "zrodlo": o["zaplata_zrodlo"], "status": _status(o["zaplacono"], o["termin"], dzis)})
    import podatek
    lata = sorted({int(OD[:4]), date.today().year} | ({rok} if rok else set()))
    for r in range(lata[0], lata[-1] + 1):
        for m in podatek.zestawienie(r)["miesiace"]:
            if m["okres"] < OD or m["stan"] == "brak" or (not m["podatek"] and not m["wplaty"]):
                continue
            zapl = max((w["data"] for w in m["wplaty"]), default=None) if m["stan"] == "zaplacony" else None
            wynik.append({"typ": "podatek", "id": m["okres"], "rodzaj": "podatek", "okres": m["okres"],
                          "opis": "zaliczka za " + fmt_okres(m["okres"]), "budynek": None, "budynek_id": None,
                          "kwota": m["podatek"], "wplacono": m["wplacono"], "termin": m["termin"],
                          "termin_wpisany": True, "zaplacono": zapl,
                          "zrodlo": "; ".join(w["uwagi"] for w in m["wplaty"] if w["uwagi"]) or None,
                          "status": _status(zapl, m["termin"], dzis)})
    if rok:
        wynik = [p for p in wynik if p["okres"][:4] == str(rok)]
    return sorted(wynik, key=lambda p: (p["termin"] or p["okres"] + "-28", p["rodzaj"]))


def _rok():
    r = request.values.get("rok", type=int)
    return r if r and 2000 <= r <= 2100 else date.today().year


def _budynek_przelewu(db, rodzaj, dopasowano):
    """Budynek przelewu: z dopasowanej faktury/opłaty, a dla wody i ciepła — z ostatniej faktury tego rodzaju."""
    if dopasowano and dopasowano.split(":")[0] in ("faktury", "oplaty"):
        t, i = dopasowano.split(":")
        r = db.execute(f"SELECT budynek_id FROM {t} WHERE id=?", (int(i),)).fetchone()
        if r and r[0]:
            return r[0]
    if rodzaj in ("woda", "cieplo"):
        r = db.execute("SELECT budynek_id FROM faktury WHERE rodzaj=? AND budynek_id IS NOT NULL "
                       "ORDER BY okres DESC LIMIT 1", (rodzaj,)).fetchone()
        return r[0] if r else None
    return None


def _uzupelnij_budynki():
    db = get_db()
    rows = db.execute("SELECT id, rodzaj, dopasowano FROM przelewy_poczta WHERE budynek_id IS NULL "
                      "AND odbiorca IS NOT NULL AND (rodzaj IN ('woda','cieplo','smieci') OR dopasowano IS NOT NULL)").fetchall()
    for r in rows:
        b = _budynek_przelewu(db, r["rodzaj"], r["dopasowano"])
        if b:
            db.execute("UPDATE przelewy_poczta SET budynek_id=? WHERE id=?", (b, r["id"]))
    if rows:
        db.commit()


def _filtr_budynku():
    """'' = wszystkie, '0' = bez budynku (podatek), '<id>' = budynek."""
    b = request.values.get("budynek", "")
    return b if b == "0" or b.isdigit() else ""


def _pasuje(bid, filtr):
    if not filtr:
        return True
    if filtr == "0":
        return not bid
    return bid == int(filtr)


@bp.get("/oplaty")
def oplaty():
    rok = _rok()
    fb = _filtr_budynku()
    _uzupelnij_budynki()
    wszystkie = [p for p in pozycje() if _pasuje(p["budynek_id"], fb)]
    do_zaplaty = [p for p in wszystkie if p["status"] != "zaplacone"]
    zaplacone = sorted((p for p in pozycje(rok) if p["status"] == "zaplacone" and _pasuje(p["budynek_id"], fb)),
                       key=lambda p: p["zaplacono"], reverse=True)
    przelewy = [z for z in get_db().execute("SELECT * FROM przelewy_poczta WHERE odbiorca IS NOT NULL "
                                            "ORDER BY data DESC, id DESC LIMIT 60").fetchall()
                if _pasuje(z["budynek_id"], fb)][:30]
    f = Form({"rodzaj": "smieci", "okres": date.today().strftime("%Y-%m")})
    lata = list(range(date.today().year, int(OD[:4]) - 1, -1))
    return render_template("admin/oplaty.html", active="oplaty", do_zaplaty=do_zaplaty, zaplacone=zaplacone,
                           przelewy=przelewy, f=f, rok=rok, lata=lata, rodzaje=RODZAJE_OPLAT, nazwy=NAZWY,
                           gmail_ok=bool(gmail.dane()), dzis=date.today().isoformat(), od=OD, fb=fb,
                           budynki=budynki_lista(),
                           suma_do=sum(p["kwota"] - p.get("wplacono", 0) for p in do_zaplaty),
                           po_terminie=sum(1 for p in do_zaplaty if p["status"] == "po_terminie"))


def _oznacz(typ, id_, data, zrodlo):
    """Oznacza pozycję jako zapłaconą. Zwraca opis albo None (nie znaleziono / już zapłacona)."""
    db = get_db()
    if typ == "faktura":
        r = db.execute("SELECT * FROM faktury WHERE id=? AND zaplacono IS NULL", (id_,)).fetchone()
        if r:
            db.execute("UPDATE faktury SET zaplacono=?, zaplata_zrodlo=? WHERE id=?", (data, zrodlo, id_))
            return f"faktura {r['numer']}"
    elif typ == "oplata":
        r = db.execute("SELECT * FROM oplaty WHERE id=? AND zaplacono IS NULL", (id_,)).fetchone()
        if r:
            db.execute("UPDATE oplaty SET zaplacono=?, zaplata_zrodlo=? WHERE id=?", (data, zrodlo, id_))
            return f"{NAZWY[r['rodzaj']].lower()} za {fmt_okres(r['okres'])}"
    elif typ == "podatek" and OKRES_RE.fullmatch(str(id_)):
        p = next((p for p in pozycje(int(str(id_)[:4])) if p["typ"] == "podatek" and p["id"] == id_), None)
        if p and p["status"] != "zaplacone":
            brak = p["kwota"] - p["wplacono"]
            if brak > 0:
                _insert("podatek_wplaty", {"okres": id_, "data": data, "kwota": brak, "uwagi": zrodlo})
                return f"podatek za {fmt_okres(id_)}"
    return None


@bp.post("/oplaty/zaplac")
def oplaty_zaplac():
    f = Form(request.form)
    data = f.date("data", "Data zapłaty")
    typ = request.form.get("typ", "")
    id_ = request.form.get("id", "")
    if typ in ("faktura", "oplata"):
        id_ = int(id_) if id_.isdigit() else 0
    if not f.ok:
        flash("Podaj datę zapłaty.", "err")
    elif opis := _oznacz(typ, id_, data, "oznaczono ręcznie"):
        get_db().commit()
        flash(f"Zapłacono: {opis} ({data}).", "ok")
    else:
        flash("Nie znaleziono pozycji do zapłaty (może jest już zapłacona).", "err")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/cofnij")
def oplaty_cofnij():
    typ, id_ = request.form.get("typ", ""), request.form.get("id", "")
    tabela = {"faktura": "faktury", "oplata": "oplaty"}.get(typ)
    if tabela and id_.isdigit():
        get_db().execute(f"UPDATE {tabela} SET zaplacono=NULL, zaplata_zrodlo=NULL WHERE id=?", (int(id_),))
        get_db().commit()
        flash("Cofnięto oznaczenie zapłaty.", "ok")
    elif typ == "podatek":
        flash("Wpłaty podatku usuwa się na stronie Podatek.", "err")
        return redirect(url_for(".podatek", rok=id_[:4]))
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/zaplac-do")
def oplaty_zaplac_do():
    """Hurtem: wszystkie niezapłacone faktury i opłaty do miesiąca włącznie (np. rozliczone przed programem)."""
    f = Form(request.form)
    do = f.text("do", "Do miesiąca", required=True, max_len=7)
    data = f.date("data", "Data zapłaty")
    if not f.ok or not OKRES_RE.fullmatch(do or ""):
        flash("Podaj miesiąc (RRRR-MM) i datę.", "err")
        return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
    db = get_db()
    n = 0
    for tabela in ("faktury", "oplaty"):
        n += db.execute(f"UPDATE {tabela} SET zaplacono=?, zaplata_zrodlo='oznaczono hurtem' "
                        "WHERE zaplacono IS NULL AND okres<=?", (data, do)).rowcount
    db.commit()
    flash(f"Oznaczono jako zapłacone: {n} faktur i opłat do {fmt_okres(do)} (podatek — osobno).", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/dodaj")
def oplaty_dodaj():
    f = Form(request.form)
    rodzaj = f.choice("rodzaj", "Rodzaj", [k for k, _ in RODZAJE_OPLAT])
    okres = f.text("okres", "Miesiąc", required=True, max_len=7)
    if okres and not OKRES_RE.fullmatch(okres):
        f.error("okres", "Miesiąc w formacie RRRR-MM.")
    f.text("opis", "Opis", max_len=200)
    f.money("kwota", "Kwota", positive=True)
    f.date("termin", "Termin płatności", required=False)
    bid = f.number("budynek_id", "Budynek", 1, 10**9)
    if bid and not get_db().execute("SELECT 1 FROM budynki WHERE id=?", (bid,)).fetchone():
        f.error("budynek_id", "Wybierz budynek.")
    if not f.ok:
        flash("Opłata nie została dodana: " + " ".join(f.errors.values()), "err")
        return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
    dane = dict(f.clean)
    n = 0
    miesiace = [okres]
    if request.form.get("co_miesiac"):              # ta sama opłata w kolejnych miesiącach do grudnia
        r, m = int(okres[:4]), int(okres[5:7])
        miesiace = [f"{r}-{x:02d}" for x in range(m, 13)]
    for o in miesiace:
        d = dict(dane, okres=o)
        if dane.get("termin") and o != okres:       # termin przesuwany o tyle samo miesięcy
            t = date.fromisoformat(dane["termin"])
            k = (int(o[:4]) - int(okres[:4])) * 12 + int(o[5:7]) - int(okres[5:7])
            mm = t.month - 1 + k
            d["termin"] = date(t.year + mm // 12, mm % 12 + 1, min(t.day, 28)).isoformat()
        _insert("oplaty", d)
        n += 1
    get_db().commit()
    flash(f"Dodano: {NAZWY[rodzaj].lower()} — {n} {'pozycja' if n == 1 else 'pozycji'}.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/<int:oid>/usun")
def oplaty_usun(oid):
    o = _get_or_404("oplaty", oid)
    get_db().execute("DELETE FROM oplaty WHERE id=?", (oid,))
    get_db().commit()
    flash(f"Usunięto: {NAZWY[o['rodzaj']].lower()} za {fmt_okres(o['okres'])}.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


# ---------- potwierdzenia przelewów z Gmaila ----------
def kwota_gr(txt):
    """'256.75', '1 234,56', '376,00' → grosze."""
    s = re.sub(r"\s", "", txt or "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return int(round(float(s) * 100))
    except ValueError:
        return None


def klasyfikuj(odbiorca, tytul, symbol=None):
    t = f"{odbiorca or ''} {tytul or ''}".lower()
    if (symbol or "").upper() == "PIT-28" or "pit-28" in t or "pit28" in t:
        return "podatek"
    if "opec" in t:
        return "cieplo"
    if "mwio" in t or "wodoci" in t:
        return "woda"
    if any(s in t for s in ("odpad", "śmieci", "smieci", "gospodarowani")):
        return "smieci"
    return None


def _data_maila(msg):
    try:
        return parsedate_to_datetime(msg["Date"]).astimezone().date().isoformat()
    except (TypeError, ValueError):
        return date.today().isoformat()


VELO_RE = re.compile(r"operacji z dnia (\d{2})\.(\d{2})\.(\d{4})\s*Odbiorca:\s*(.*?)\s*Tytułem:\s*(.*?)\s*"
                     r"Kwota:\s*([\d\s.,]+?)\s*PLN", re.I | re.S)


def parsuj_velo(msg):
    m = VELO_RE.search(gmail.tekst(msg))
    if not m:
        return None
    return {"bank": "VeloBank", "data": f"{m.group(3)}-{m.group(2)}-{m.group(1)}", "odbiorca": m.group(4)[:200],
            "tytul": m.group(5)[:200], "kwota": kwota_gr(m.group(6)), "symbol": None, "okres": None}


def _pole(t, nazwa):
    m = re.search(nazwa + r":\s*(.+)", t)
    return m.group(1).strip() if m else None


def parsuj_mbank(msg):
    pdf = next((c for c in msg.walk() if not c.is_multipart() and c.get_content_type() == "application/pdf"
                or (c.get_filename() or "").lower().endswith(".pdf")), None)
    if pdf is None:
        return None
    try:
        from pypdf import PdfReader
        czytnik = PdfReader(io.BytesIO(pdf.get_content()))
        if czytnik.is_encrypted:
            return None
        t = "\n".join(s.extract_text() or "" for s in czytnik.pages)
    except Exception:
        return None
    kw = _pole(t, "Kwota w PLN") or _pole(t, "Kwota")
    data = _pole(t, "Data operacji") or _pole(t, "Data księgowania")
    okres = None
    mo = re.search(r"Okres rozliczenia:\s*(\d{2})M(\d{2})", t)
    if mo:
        okres = f"20{mo.group(1)}-{mo.group(2)}"
    tytul = _pole(t, "Tytuł") or _pole(t, "Tytułem") or _pole(t, "Identyfikacja zobowiązania")
    return {"bank": "mBank", "data": (data or "")[:10] or _data_maila(msg), "odbiorca": (_pole(t, "Odbiorca") or "")[:200],
            "tytul": (tytul or "")[:200], "kwota": kwota_gr((kw or "").split()[0] if kw else ""),
            "symbol": _pole(t, "Symbol"), "okres": okres}


def dopasuj(p):
    """Oznacza zapłatę pozycji pasującej do przelewu p. Zwraca 'tabela:id' albo None."""
    db = get_db()
    zrodlo = f"potwierdzenie {p['bank']} z {p['data']}"
    if not p["kwota"]:
        return None
    if p["rodzaj"] in ("woda", "cieplo"):
        r = db.execute("SELECT id FROM faktury WHERE rodzaj=? AND kwota=? AND zaplacono IS NULL "
                       "AND (data IS NULL OR data<=?) ORDER BY okres LIMIT 1",
                       (p["rodzaj"], p["kwota"], p["data"])).fetchone()
        if r and _oznacz("faktura", r["id"], p["data"], zrodlo):
            return f"faktury:{r['id']}"
    elif p["rodzaj"] == "smieci":
        r = db.execute("SELECT id FROM oplaty WHERE rodzaj='smieci' AND kwota=? AND zaplacono IS NULL "
                       "ORDER BY okres LIMIT 1", (p["kwota"],)).fetchone()
        if r and _oznacz("oplata", r["id"], p["data"], zrodlo):
            return f"oplaty:{r['id']}"
    elif p["rodzaj"] == "podatek" and p.get("okres"):
        r = db.execute("SELECT id FROM podatek_wplaty WHERE okres=? AND kwota=?", (p["okres"], p["kwota"])).fetchone()
        if r is None:
            r = {"id": _insert("podatek_wplaty", {"okres": p["okres"], "data": p["data"], "kwota": p["kwota"],
                                                    "uwagi": zrodlo})}
        return f"podatek_wplaty:{r['id']}"
    return None


def _foldery(imap):
    """Folder „Wszystkie”, a gdy ukryty w IMAP — Odebrane i wszystkie etykiety."""
    w = gmail._wszystkie(imap)
    if w != "INBOX":
        return [w]
    typ, lista = imap.list()
    wynik = []
    for linia in lista or []:
        s = linia.decode(errors="replace")
        m = re.search(r'"([^"]+)"\s*$', s)
        if m and "\\Noselect" not in s and "\\Trash" not in s and "\\Junk" not in s:
            wynik.append(m.group(1))
    return wynik or ["INBOX"]


def skanuj(dni=400):
    """Przegląda potwierdzenia przelewów z ostatnich dni. Zwraca (nowe, dopasowane)."""
    d = gmail.dane()
    if not d:
        raise gmail.BladGmail("Skrzynka Gmail nie jest skonfigurowana (Ustawienia).")
    db = get_db()
    znane = {r[0] for r in db.execute("SELECT msgid FROM przelewy_poczta")}
    od_dnia = date.today() - timedelta(days=dni)
    mies = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    od = f"{od_dnia.day:02d}-{mies[od_dnia.month - 1]}-{od_dnia.year}"
    imap = gmail.polacz(d["login"], d["haslo"])
    nowe = dop = 0
    try:
        for folder, (nadawca, temat, bank) in ((f, b) for f in _foldery(imap) for b in BANKI):
            if imap.select('"' + folder + '"', readonly=True)[0] != "OK":
                continue
            typ, ids = imap.search(None, "FROM", f'"{nadawca}"', "SINCE", od)
            for i in (ids[0].split() if ids and ids[0] else [])[-200:]:
                typ, nagl = imap.fetch(i, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT)])")
                h = email.message_from_bytes(next((c[1] for c in nagl if isinstance(c, tuple)), b""),
                                             policy=POLITYKA)
                msgid = (h["Message-ID"] or f"{bank}:{i.decode()}").strip()
                if msgid in znane or not str(h["Subject"] or "").startswith(temat):
                    continue
                typ, dane_ = imap.fetch(i, "(BODY.PEEK[])")
                surowe = next((c[1] for c in dane_ if isinstance(c, tuple)), None)
                if not surowe:
                    continue
                msg = email.message_from_bytes(surowe, policy=POLITYKA)
                p = parsuj_velo(msg) if bank == "VeloBank" else parsuj_mbank(msg)
                znane.add(msgid)
                if p is None:          # nieczytelne — zapamiętaj, żeby nie pobierać ponownie
                    db.execute("INSERT INTO przelewy_poczta (msgid, bank, data) VALUES (?,?,?)",
                               (msgid, bank, _data_maila(msg)))
                    continue
                p["rodzaj"] = klasyfikuj(p["odbiorca"], p["tytul"], p["symbol"])
                if p["rodzaj"] != "podatek":
                    p["okres"] = None
                wynik = dopasuj(p)
                db.execute("INSERT INTO przelewy_poczta (msgid, bank, data, odbiorca, tytul, kwota, rodzaj, okres, "
                           "dopasowano, budynek_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (msgid, bank, p["data"], p["odbiorca"], p["tytul"], p["kwota"], p["rodzaj"],
                            p["okres"], wynik, _budynek_przelewu(db, p["rodzaj"], wynik)))
                nowe += 1
                dop += bool(wynik)
        db.commit()
    except imaplib.IMAP4.error as e:
        raise gmail.BladGmail(f"Błąd odczytu skrzynki: {e}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return nowe, dop


@bp.post("/oplaty/poczta")
def oplaty_poczta():
    try:
        nowe, dop = skanuj()
    except gmail.BladGmail as e:
        flash(str(e), "err")
        return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
    if nowe:
        flash(f"Nowe potwierdzenia przelewów: {nowe}, w tym dopasowane do opłat: {dop}.", "ok")
    else:
        flash("Brak nowych potwierdzeń przelewów w poczcie.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/przelew/<int:pid>/budynek")
def oplaty_przelew_budynek(pid):
    _get_or_404("przelewy_poczta", pid)
    b = request.form.get("budynek_id", "")
    bid = int(b) if b.isdigit() and get_db().execute("SELECT 1 FROM budynki WHERE id=?", (int(b),)).fetchone() else None
    get_db().execute("UPDATE przelewy_poczta SET budynek_id=? WHERE id=?", (bid, pid))
    get_db().commit()
    flash("Zapisano budynek przelewu.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
