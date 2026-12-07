"""Zawiadomienia o wysokości opłat jako PDF (do e-maila dla zarządców).

Jeden PDF na miesiąc, jak wydruk z arkusza KWITY: oryginał obok kopii, lokale jeden pod drugim, kilka na kartce A4
(makro pasek z _kwit.html, ten sam układ co druk w aplikacji). Drukuje Chromium w trybie headless;
gdy go nie ma na serwerze, funkcje zgłaszają BladPdf.
"""
import shutil
import subprocess
import tempfile
from pathlib import Path

from flask import current_app, render_template_string

PRZEGLADARKI = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable")

SZABLON = """<!doctype html>
<html lang="pl"><head><meta charset="utf-8"><title>Zawiadomienia {{ okres }}</title>
<style>{{ css|safe }}</style></head>
<body><main class="content">{% from "_kwit.html" import kartka %}
{% for k in kwity %}{{ kartka(k.u, k.n, k.pozycje, k.rachunek) }}{% endfor %}</main></body></html>"""


class BladPdf(Exception):
    pass


def przegladarka():
    for p in PRZEGLADARKI:
        if shutil.which(p):
            return shutil.which(p)
    return None


def html_do_pdf(html):
    exe = przegladarka()
    if not exe:
        raise BladPdf("Brak Chromium na serwerze — nie da się utworzyć PDF.")
    with tempfile.TemporaryDirectory(prefix="najem-pdf-") as tmp:
        tmp = Path(tmp)
        we, wy = tmp / "kwit.html", tmp / "kwit.pdf"
        we.write_text(html, encoding="utf-8")
        cmd = [exe, "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
               f"--user-data-dir={tmp / 'profil'}", "--no-pdf-header-footer", "--print-to-pdf-no-header",
               f"--print-to-pdf={wy}", we.as_uri()]
        try:
            subprocess.run(cmd, capture_output=True, timeout=90, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise BladPdf(f"Chromium nie utworzył PDF ({e.__class__.__name__}).")
        if not wy.exists() or wy.stat().st_size == 0:
            raise BladPdf("Chromium nie utworzył PDF.")
        return wy.read_bytes()


def zawiadomienia_pdf(ids):
    """(nazwa pliku, bajty PDF) — wszystkie podane zawiadomienia w jednym pliku, w kolejności ids."""
    from rozliczenia import rachunek_umowy, zawiadomienie_dane
    kwity = []
    for nid in ids:
        n, u, poz = zawiadomienie_dane(nid)
        kwity.append({"n": n, "u": u, "pozycje": poz, "rachunek": rachunek_umowy(u)})
    if not kwity:
        raise BladPdf("Brak zawiadomień.")
    okres = kwity[0]["n"]["okres_czynsz"]
    css = (Path(current_app.static_folder) / "style.css").read_text(encoding="utf-8")
    html = render_template_string(SZABLON, css=css, kwity=kwity, okres=okres)
    return f"zawiadomienia-{okres}.pdf", html_do_pdf(html)
