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
import json
import os
import re
import subprocess
import time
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
    do_przypisania = [p for p in pozycje() if p["status"] != "zaplacone"]
    # sumy miesięczne (za który miesiąc), opłaty bez podatku; podatek osobno
    miesiace = {}
    for p in pozycje(rok):
        if not _pasuje(p["budynek_id"], fb):
            continue
        m = miesiace.setdefault(p["okres"], {"okres": p["okres"], "woda": 0, "cieplo": 0, "smieci": 0, "inne": 0,
                                             "podatek": 0, "oplaty": 0, "zaplacone": 0})
        m[p["rodzaj"]] += p["kwota"]
        if p["rodzaj"] != "podatek":
            m["oplaty"] += p["kwota"]
            m["zaplacone"] += p["kwota"] if p["status"] == "zaplacone" else 0
    sumy = sorted(miesiace.values(), key=lambda m: m["okres"])
    razem = {k: sum(m[k] for m in sumy) for k in ("woda", "cieplo", "smieci", "inne", "podatek", "oplaty", "zaplacone")}
    przelewy = [z for z in get_db().execute("SELECT * FROM przelewy_poczta WHERE odbiorca IS NOT NULL "
                                            "ORDER BY data DESC, id DESC LIMIT 60").fetchall()
                if _pasuje(z["budynek_id"], fb)][:30]
    f = Form({"rodzaj": "smieci", "okres": date.today().strftime("%Y-%m")})
    lata = list(range(date.today().year, int(OD[:4]) - 1, -1))
    return render_template("admin/oplaty.html", active="oplaty", do_zaplaty=do_zaplaty, zaplacone=zaplacone,
                           przelewy=przelewy, f=f, rok=rok, lata=lata, rodzaje=RODZAJE_OPLAT, nazwy=NAZWY,
                           gmail_ok=bool(gmail.dane()), drive_ok=drive_ok(), skan=stan_skanu(),
                           pokaz_skan=bool(request.args.get("skan")) or stan_skanu().get("trwa", False), dzis=date.today().isoformat(), od=OD, fb=fb,
                           do_przypisania=do_przypisania, sumy=sumy, razem=razem,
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


def _nazwa_folderu(s):
    """Nazwa folderu IMAP (zmodyfikowane UTF-7, np. „Za&AUIBBQ-cznik”) → „Załącznik”."""
    import base64

    def dek(m):
        if not m.group(1):
            return "&"
        b = m.group(1).replace(",", "/")
        return base64.b64decode(b + "=" * (-len(b) % 4)).decode("utf-16-be", errors="replace")
    try:
        return re.sub(r"&([^-]*)-", dek, s)
    except Exception:
        return s


def skanuj(dni=None, postep=None):
    """Przegląda potwierdzenia przelewów. Bez dni: od ostatniego skanu (−7 dni zapasu), za pierwszym razem 400 dni.
    postep(tekst, zrobione, wszystkie) — opcjonalnie, do paska postępu. Zwraca (nowe, dopasowane)."""
    d = gmail.dane()
    if not d:
        raise gmail.BladGmail("Skrzynka Gmail nie jest skonfigurowana (Ustawienia).")
    db = get_db()
    znane = {r[0] for r in db.execute("SELECT msgid FROM przelewy_poczta")}
    if dni is None:
        r = db.execute("SELECT wartosc FROM ustawienia WHERE klucz='skan_poczty'").fetchone()
        try:
            dni = max(14, (date.today() - date.fromisoformat(r[0])).days + 7) if r else 400
        except ValueError:
            dni = 400
    od_dnia = date.today() - timedelta(days=dni)
    mies = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    od = f"{od_dnia.day:02d}-{mies[od_dnia.month - 1]}-{od_dnia.year}"
    if postep:
        postep("Poczta: łączenie z Gmailem…", 0, 1)
    imap = gmail.polacz(d["login"], d["haslo"])
    nowe = dop = 0
    try:
        foldery = _foldery(imap)
        for nr, folder in enumerate(foldery):
            if postep:
                postep(f"Poczta: {_nazwa_folderu(folder)} ({nr + 1} z {len(foldery)})", nr, len(foldery))
            if imap.select('"' + folder + '"', readonly=True)[0] != "OK":
                continue
            kryteria = []                                  # jedno wyszukiwanie: OR FROM a FROM b … SINCE
            for nadawca, _t, _b in BANKI:
                kryteria = ["FROM", f'"{nadawca}"'] if not kryteria else ["OR", *kryteria, "FROM", f'"{nadawca}"']
            typ, ids = imap.search(None, *kryteria, "SINCE", od)
            for i in (ids[0].split() if ids and ids[0] else [])[-200:]:
                typ, nagl = imap.fetch(i, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT FROM)])")
                h = email.message_from_bytes(next((c[1] for c in nagl if isinstance(c, tuple)), b""),
                                             policy=POLITYKA)
                od_kogo = str(h["From"] or "").lower()
                bank_ = next(((n, t, b) for n, t, b in BANKI if n in od_kogo), None)
                if bank_ is None:
                    continue
                nadawca, temat, bank = bank_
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
                # to samo dopasowanie co dla wyciągów CSV (numer faktury w tytule, tolerancja, mObywatel, odpady)
                t = {"data": p["data"], "kwota": -(p["kwota"] or 0), "kontrahent": p["odbiorca"] or "",
                     "tytul": (p["tytul"] or "") + (f" {p['okres'][2:4]}M{p['okres'][5:7]}" if p.get("okres") else ""),
                     "opis": p.get("symbol") or ""}
                rodzaj = _rodzaj_przelewu(t) or klasyfikuj(p["odbiorca"], p["tytul"], p["symbol"])
                wynik = _dopasuj_wyciag(p["bank"], t, rodzaj) if p["kwota"] and rodzaj else None
                p["rodzaj"] = "smieci" if rodzaj == "mobywatel" and wynik else (None if rodzaj == "mobywatel" else rodzaj)
                if p["rodzaj"] != "podatek":
                    p["okres"] = None
                db.execute("INSERT INTO przelewy_poczta (msgid, bank, data, odbiorca, tytul, kwota, rodzaj, okres, "
                           "dopasowano, budynek_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (msgid, bank, p["data"], p["odbiorca"], p["tytul"], p["kwota"], p["rodzaj"],
                            p["okres"], wynik, _budynek_przelewu(db, p["rodzaj"], wynik)))
                nowe += 1
                dop += bool(wynik)
        db.execute("INSERT OR REPLACE INTO ustawienia (klucz, wartosc) VALUES ('skan_poczty', ?)",
                   (date.today().isoformat(),))
        db.commit()
    except imaplib.IMAP4.error as e:
        raise gmail.BladGmail(f"Błąd odczytu skrzynki: {e}")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return nowe, dop


# ---------- wyciągi CSV z Google Drive (folder Wyciagi) ----------
# Dostęp przez rclone: zdalny dysk NAJEM_WYCIAGI (domyślnie „wyciagi:”) wskazujący folder Wyciagi —
# najlepiej konto usługi Google z dostępem tylko do odczytu tego jednego folderu (docs/WYCIAGI-DRIVE.md).
RCLONE = os.environ.get("RCLONE", "/workspace/bin/rclone")
WYCIAGI = os.environ.get("NAJEM_WYCIAGI", "wyciagi:")


def _rclone(*arg, timeout=60, tekst=True):
    return subprocess.run([RCLONE, *arg], capture_output=True, timeout=timeout, text=tekst)


def drive_ok():
    if not os.path.exists(RCLONE):
        return False
    try:
        r = _rclone("listremotes", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return WYCIAGI.split(":")[0] + ":" in r.stdout.split()


def skanuj_drive(postep=None):
    """Wczytuje nowe lub zmienione pliki CSV z folderu Wyciagi. Zwraca listę (nazwa, wynik|błąd)."""
    if postep:
        postep("Drive: lista plików w folderze Wyciagi…", 0, 1)
    r = _rclone("lsjson", WYCIAGI, "--files-only", "--no-mimetype", "--fast-list")
    if r.returncode != 0:
        raise BladWyciagu("Nie mogę odczytać folderu Wyciagi na Google Drive: "
                          + (r.stderr.strip().splitlines() or ["?"])[-1][-200:])
    db = get_db()
    raport = []
    pliki = [f for f in sorted(json.loads(r.stdout or "[]"), key=lambda f: f.get("ModTime", ""))
             if (f.get("Path") or f.get("Name") or "").lower().endswith(".csv")]     # PDF-y są zaszyfrowane
    for nr, f in enumerate(pliki):
        nazwa, fid, mod = f.get("Path") or f.get("Name"), f.get("ID") or f.get("Path"), f.get("ModTime", "")
        if postep:
            postep(f"Drive: {nazwa[:60]} ({nr + 1} z {len(pliki)})", nr, len(pliki))
        stary = db.execute("SELECT zmieniony FROM wyciagi_pliki WHERE id=?", (fid,)).fetchone()
        if stary and stary["zmieniony"] == mod:
            continue
        c = _rclone("cat", WYCIAGI.rstrip("/") + ("" if WYCIAGI.endswith(":") else "/") + nazwa, timeout=120, tekst=False)
        if c.returncode != 0:
            raport.append((nazwa, "nie udało się pobrać"))
            continue
        try:
            w = importuj_wyciag(c.stdout, nazwa)
            opis = f"{w['bank']}: przelewy za opłaty {w['oplat']}, dopasowane {w['dopasowane']}"
        except BladWyciagu as e:
            opis = str(e)
        db.execute("INSERT OR REPLACE INTO wyciagi_pliki (id, nazwa, zmieniony, wynik) VALUES (?,?,?,?)",
                   (fid, nazwa, mod, opis))
        db.commit()
        raport.append((nazwa, opis))
    return raport


def _plik_stanu():
    from app import INSTANCE
    return os.path.join(str(INSTANCE), "skan-przelewow.json")


def stan_skanu():
    try:
        with open(_plik_stanu(), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return {}
    if st.get("trwa") and time.time() - st.get("czas", 0) > 900:      # przerwany (np. restart serwera)
        st.update(trwa=False, etap="Przerwano — spróbuj ponownie.", blad=True)
    return st


def _zapisz_stan(**k):
    p = _plik_stanu()
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(k, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)


def _skan_w_tle(aplikacja, z_gmaila, z_drive):
    """Sprawdzanie w osobnym wątku (bez limitu czasu żądania); postęp w pliku stanu, strona go odpytuje."""
    wyniki, start = [], time.time()
    # udział etapów w pasku: poczta 0–80%, Drive 80–100% (albo całość, gdy jest tylko jedno źródło)
    zakres = {"g": (0, 80 if z_drive else 100), "d": (80 if z_gmaila else 0, 100)}

    def postep_(etap):
        lo, hi = zakres[etap]

        def f(tekst, zrobione, wszystkie):
            _zapisz_stan(trwa=True, etap=tekst, proc=int(lo + (hi - lo) * zrobione / max(wszystkie, 1)),
                         wyniki=wyniki, czas=start)
        return f
    with aplikacja.app_context():
        try:
            if z_gmaila:
                try:
                    nowe, dop = skanuj(postep=postep_("g"))
                    wyniki.append(["ok", f"Poczta: nowe potwierdzenia przelewów {nowe}, dopasowane do opłat {dop}."
                                   if nowe else "Poczta: brak nowych potwierdzeń przelewów."])
                except gmail.BladGmail as e:
                    wyniki.append(["err", f"Poczta: {e}"])
            if z_drive:
                try:
                    raport = skanuj_drive(postep=postep_("d"))
                    wyniki += [["ok", f"Drive / Wyciagi — {n}: {o}."] for n, o in raport] or [
                        ["ok", "Drive / Wyciagi: brak nowych wyciągów."]]
                except (BladWyciagu, subprocess.TimeoutExpired) as e:
                    wyniki.append(["err", f"Drive / Wyciagi: {e}"])
        except Exception as e:                                       # noqa: BLE001 — pokaż zamiast wisieć
            wyniki.append(["err", f"Nieoczekiwany błąd: {e}"])
        _zapisz_stan(trwa=False, etap=f"Gotowe ({int(time.time() - start)} s)", proc=100, wyniki=wyniki,
                     czas=start, koniec=time.time())


@bp.post("/oplaty/poczta")
def oplaty_poczta():
    """Uruchamia w tle sprawdzanie potwierdzeń w Gmailu i wyciągów CSV w folderze Wyciagi na Google Drive."""
    import threading
    from flask import current_app
    z_gmaila, z_drive = bool(gmail.dane()), drive_ok()
    if not (z_gmaila or z_drive):
        flash("Nie skonfigurowano ani Gmaila, ani folderu Wyciagi na Google Drive.", "err")
        return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
    if not stan_skanu().get("trwa"):
        _zapisz_stan(trwa=True, etap="Start…", proc=0, wyniki=[], czas=time.time())
        threading.Thread(target=_skan_w_tle, args=(current_app._get_current_object(), z_gmaila, z_drive),
                         daemon=True).start()
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None, skan=1))


@bp.get("/oplaty/poczta/stan")
def oplaty_poczta_stan():
    from flask import jsonify
    return jsonify(stan_skanu())


@bp.post("/oplaty/przelew/<int:pid>/budynek")
def oplaty_przelew_budynek(pid):
    _get_or_404("przelewy_poczta", pid)
    b = request.form.get("budynek_id", "")
    bid = int(b) if b.isdigit() and get_db().execute("SELECT 1 FROM budynki WHERE id=?", (int(b),)).fetchone() else None
    get_db().execute("UPDATE przelewy_poczta SET budynek_id=? WHERE id=?", (bid, pid))
    get_db().commit()
    flash("Zapisano budynek przelewu.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


# ---------- wyciągi CSV (VeloBank, mBank) ----------
# Z wyciągu zapisywane są tylko przelewy dotyczące opłat (OPEC, MWiO, PIT-28, odpady, mObywatel);
# reszta historii rachunku nie jest nigdzie zapamiętywana. Plik nie jest przechowywany.
TOLERANCJA = 1000                  # gr — przelew „na konto” dopasowany do faktury, gdy różnica ≤ 10 zł …
TOLERANCJA_PROC = 0.10             # … albo ≤ 10% kwoty faktury


class BladWyciagu(Exception):
    pass


def _bez_ogonkow(s):
    tr = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ", "acelnoszzACELNOSZZ")
    return (s or "").translate(tr).lower()


def _kwota_csv(s):
    s = re.sub(r"[\s\xa0']", "", s or "").replace("PLN", "")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return int(round(float(s) * 100))
    except ValueError:
        return None


def czytaj_wyciag(dane):
    """bytes pliku CSV → (bank, [ {data, kwota, kontrahent, tytul, opis} ]) — VeloBank (,) i mBank (;)."""
    for kod in ("utf-8-sig", "cp1250"):
        try:
            txt = dane.decode(kod)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise BladWyciagu("Nie umiem odczytać kodowania pliku.")
    linie = [l.rstrip() for l in txt.splitlines()]
    nr = next((i for i, l in enumerate(linie)
               if "data ksi" in _bez_ogonkow(l) and "kwota" in _bez_ogonkow(l)), None)
    if nr is None:
        raise BladWyciagu("To nie wygląda na historię rachunku (brak kolumn „Data księgowania” i „Kwota”).")
    sep = ";" if linie[nr].count(";") > linie[nr].count(",") else ","
    bank = "mBank" if sep == ";" or "mbank" in _bez_ogonkow(txt[:600]) else "VeloBank"
    import csv as _csv
    wiersze = list(_csv.reader(io.StringIO("\n".join(linie[nr:])), delimiter=sep))
    nag = [re.sub(r"[^a-z/ ]", "", _bez_ogonkow(h)).strip() for h in wiersze[0]]

    def kol(*nazwy):
        for n in nazwy:
            if n in nag:
                return nag.index(n)
        return None
    def kol(*nazwy):                               # nazwa kolumny albo jej początek (np. uszkodzone ogonki)
        for n in nazwy:
            for i, h in enumerate(nag):
                if h == n or (len(n) >= 4 and h.startswith(n)):
                    return i
        return None
    k_data, k_kw = kol("data operacji", "data ksi"), kol("kwota")
    k_kon = kol("dane kontrahenta", "nadawca/odbiorca", "odbiorca", "kontrahent")
    k_tyt, k_opis = kol("tytul operacji", "tytu"), kol("rodzaj operacji", "opis operacji")
    if k_data is None or k_kw is None:
        raise BladWyciagu("Brak kolumny z datą albo kwotą.")
    wynik = []
    for w in wiersze[1:]:
        if len(w) <= max(k_data, k_kw) or not re.match(r"\d{4}-\d{2}-\d{2}", w[k_data].strip()):
            continue
        g = lambda k: (w[k].strip().strip('"') if k is not None and k < len(w) else "")  # noqa: E731
        wynik.append({"data": w[k_data].strip()[:10], "kwota": _kwota_csv(w[k_kw]),
                      "kontrahent": g(k_kon), "tytul": g(k_tyt), "opis": g(k_opis)})
    return bank, wynik


def _rodzaj_przelewu(t):
    s = _bez_ogonkow(f"{t['kontrahent']} {t['tytul']} {t['opis']}")
    if "pit-28" in s or "pit28" in s:
        return "podatek"
    if "opec" in s:
        return "cieplo"
    if "mwio" in s or "wodoci" in s:
        return "woda"
    if "odpad" in s or "smieci" in s:
        return "smieci"
    if "mobywatel" in s:
        return "mobywatel"            # śmieci albo podatek od nieruchomości — rozstrzyga kwota
    return None


def _norm_nr(s):
    return re.sub(r"[^0-9a-z]", "", _bez_ogonkow(s))


def _zl(gr):
    return f"{gr / 100:,.2f}".replace(",", " ").replace(".", ",") + " zł"


def _opis_zaplaty(bank, data, kwota, nalezne):
    o = f"wyciąg {bank} {data}: {_zl(kwota)}"
    if nalezne is not None and kwota != nalezne:
        o += f" — {'niedopłata' if kwota < nalezne else 'nadpłata'} {_zl(abs(nalezne - kwota))}"
    return o


def _przesun(okres, n):
    r, m = int(okres[:4]), int(okres[5:7]) - 1 + n
    return f"{r + m // 12}-{m % 12 + 1:02d}"


def _dopasuj_wyciag(bank, t, rodzaj):
    """Oznacza zapłatę pozycji pasującej do przelewu z wyciągu. Zwraca 'tabela:id' (także gdy już była oznaczona)."""
    db = get_db()
    kw, data, mies = -t["kwota"], t["data"], t["data"][:7]
    tekst = f"{t['kontrahent']} {t['tytul']}"
    if rodzaj == "podatek":
        m = re.search(r"(\d{2})M(\d{2})", tekst)
        if not m:
            return None
        okres = f"20{m.group(1)}-{m.group(2)}"
        r = db.execute("SELECT id FROM podatek_wplaty WHERE okres=? AND kwota=?", (okres, kw)).fetchone()
        rid = r["id"] if r else _insert("podatek_wplaty", {"okres": okres, "data": data, "kwota": kw,
                                                            "uwagi": f"wyciąg {bank}"})
        return f"podatek_wplaty:{rid}"
    if rodzaj in ("woda", "cieplo"):
        faktury = db.execute("SELECT * FROM faktury WHERE rodzaj=? ORDER BY okres", (rodzaj,)).fetchall()
        tn = _norm_nr(t["tytul"])
        f = next((f for f in faktury if len(_norm_nr(f["numer"])) >= 8 and _norm_nr(f["numer"]) in tn), None)
        if f is None:                                      # przelew już oznaczony wcześniej (ponowny import)
            f = next((f for f in faktury if f["zaplacono"] == data
                      and (f["kwota"] == kw or _zl(kw) in (f["zaplata_zrodlo"] or ""))), None)
        if f is None:                                      # przelew „na konto”: faktury z ostatnich 4 miesięcy
            od_mies = _przesun(mies, -4)
            wolne = [f for f in faktury if f["zaplacono"] is None and od_mies <= f["okres"] <= mies]
            mt = re.search(r"(\d{2})[/_.-](20\d{2})", t["tytul"])           # np. „RS//08/2026”
            if mt:
                wolne.sort(key=lambda f: f["okres"] != f"{mt.group(2)}-{mt.group(1)}")
            f = next((f for f in wolne if f["kwota"] == kw), None) or next(
                (f for f in wolne if abs(f["kwota"] - kw) <= max(TOLERANCJA, f["kwota"] * TOLERANCJA_PROC)), None)
        if f is None:
            return None
        if f["zaplacono"] is None:
            db.execute("UPDATE faktury SET zaplacono=?, zaplata_zrodlo=? WHERE id=?",
                       (data, _opis_zaplaty(bank, data, kw, f["kwota"]), f["id"]))
        return f"faktury:{f['id']}"
    if rodzaj in ("smieci", "mobywatel"):
        r = db.execute("SELECT id FROM oplaty WHERE rodzaj='smieci' AND kwota=? AND zaplacono=?", (kw, data)).fetchone()
        if r is None:
            r = db.execute("SELECT id FROM oplaty WHERE rodzaj='smieci' AND kwota=? AND zaplacono IS NULL "
                           "AND okres<=? ORDER BY okres LIMIT 1", (kw, mies)).fetchone()
            if r is None:
                return None
            db.execute("UPDATE oplaty SET zaplacono=?, zaplata_zrodlo=? WHERE id=?",
                       (data, _opis_zaplaty(bank, data, kw, kw), r["id"]))
        return f"oplaty:{r['id']}"
    return None


def importuj_wyciag(dane, nazwa=""):
    """Wczytuje wyciąg CSV i oznacza zapłaty. Zwraca słownik z liczbami. Można wywołać także spoza strony."""
    bank, transakcje = czytaj_wyciag(dane)
    db = get_db()
    licz = {"bank": bank, "operacji": len(transakcje), "oplat": 0, "dopasowane": 0, "nowe": 0}
    powt = {}
    for t in sorted(transakcje, key=lambda t: t["data"]):     # od najstarszej — kolejność zapłat
        if not t["kwota"] or t["kwota"] >= 0:
            continue
        rodzaj = _rodzaj_przelewu(t)
        if rodzaj is None:
            continue                                         # zwykły wydatek — nie zapisujemy
        licz["oplat"] += 1
        klucz = f"csv:{bank}:{t['data']}:{t['kwota']}:{_norm_nr(t['kontrahent'] + t['tytul'])[:60]}"
        powt[klucz] = powt.get(klucz, 0) + 1
        klucz += f":{powt[klucz]}"
        stary = db.execute("SELECT id, dopasowano FROM przelewy_poczta WHERE msgid=?", (klucz,)).fetchone()
        if stary and stary["dopasowano"]:
            licz["dopasowane"] += 1
            continue
        wynik = _dopasuj_wyciag(bank, t, rodzaj)
        r_zapis = "smieci" if rodzaj == "mobywatel" and wynik else (None if rodzaj == "mobywatel" else rodzaj)
        okres = None
        if rodzaj == "podatek":
            m = re.search(r"(\d{2})M(\d{2})", t["tytul"])
            okres = f"20{m.group(1)}-{m.group(2)}" if m else None
        if stary:
            db.execute("UPDATE przelewy_poczta SET dopasowano=?, rodzaj=? WHERE id=?", (wynik, r_zapis, stary["id"]))
        else:
            db.execute("INSERT INTO przelewy_poczta (msgid, bank, data, odbiorca, tytul, kwota, rodzaj, okres, "
                       "dopasowano, budynek_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (klucz, bank, t["data"], (t["kontrahent"] or t["opis"] or t["tytul"])[:200], t["tytul"][:200],
                        -t["kwota"], r_zapis, okres, wynik, _budynek_przelewu(db, r_zapis, wynik)))
            licz["nowe"] += 1
        licz["dopasowane"] += bool(wynik)
    db.commit()
    return licz


@bp.post("/oplaty/wyciag")
def oplaty_wyciag():
    pliki = [p for p in request.files.getlist("pliki") if p and p.filename]
    if not pliki:
        flash("Wybierz plik CSV z historią rachunku.", "err")
        return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
    for p in pliki:
        try:
            w = importuj_wyciag(p.read(), p.filename)
        except BladWyciagu as e:
            flash(f"{p.filename}: {e}", "err")
            continue
        flash(f"{p.filename} ({w['bank']}, {w['operacji']} operacji): przelewy za opłaty {w['oplat']}, "
              f"dopasowane {w['dopasowane']}, do przypisania {w['oplat'] - w['dopasowane']}.", "ok")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))


@bp.post("/oplaty/przelew/<int:pid>/przypisz")
def oplaty_przelew_przypisz(pid):
    """Ręczne przypisanie przelewu (np. 900 zł „na konto” OPEC) do pozycji do zapłaty."""
    z = _get_or_404("przelewy_poczta", pid)
    typ, _, id_ = request.form.get("pozycja", "").partition(":")
    db = get_db()
    wynik = None
    if typ in ("faktura", "oplata") and id_.isdigit():
        tab = "faktury" if typ == "faktura" else "oplaty"
        r = db.execute(f"SELECT * FROM {tab} WHERE id=? AND zaplacono IS NULL", (int(id_),)).fetchone()
        if r:
            db.execute(f"UPDATE {tab} SET zaplacono=?, zaplata_zrodlo=? WHERE id=?",
                       (z["data"], _opis_zaplaty(z["bank"], z["data"], z["kwota"], r["kwota"]), r["id"]))
            wynik = f"{tab}:{r['id']}"
    elif typ == "podatek" and OKRES_RE.fullmatch(id_):
        wynik = "podatek_wplaty:" + str(_insert("podatek_wplaty", {"okres": id_, "data": z["data"], "kwota": z["kwota"],
                                                                 "uwagi": f"przelew {z['bank']} {z['data']}"}))
    if wynik:
        db.execute("UPDATE przelewy_poczta SET dopasowano=? WHERE id=?", (wynik, pid))
        db.commit()
        flash("Przypisano przelew.", "ok")
    else:
        flash("Wybierz pozycję do zapłaty.", "err")
    return redirect(url_for(".oplaty", budynek=_filtr_budynku() or None))
