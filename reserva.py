"""
Reserva automática de golf — Real Club Pineda
Selectores extraídos del HTML real del portal.

Flujo:
  login -> GOLF -> último día del scroller
  -> primer slot libre según HORAS x TEES
  -> 4 jugadores, los 3 adicionales como invitado/menor
  -> Pago en Instalaciones deportivas -> Reservar Pista

Redes de seguridad:
  - Reintenta el login si la web tarda.
  - Si la hora está pillada en un tee, prueba el siguiente tee.
  - Si alguien gana la salida en ese mismo segundo, vuelve atrás y reintenta.
  - Nunca dispara antes de la hora objetivo.

Deja MODO_PRUEBA = True hasta verlo funcionar.
"""

import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

load_dotenv()

URL = "https://reservas.rcpineda.com/reservas/s/login/"

# GitHub trabaja en UTC; esto lo corrige solo, cambio de hora incluido.
TZ = ZoneInfo("Europe/Madrid")

# Hora exacta de disparo (Madrid). Vacío = arrancar ya.
HORA_OBJETIVO = os.environ.get("HORA_OBJETIVO") or None

# Si al arrancar falta más de esto, se sale: no es su turno.
MAX_ESPERA_MIN = 100

# Aviso por WhatsApp (CallMeBot).
WA_PHONE = os.environ.get("WA_PHONE")
WA_APIKEY = os.environ.get("WA_APIKEY")

# Horas por orden de preferencia.
HORAS_PREFERIDAS = [h.strip() for h in os.environ.get(
    "HORAS", "09:40,09:20,09:00,10:00").split(",") if h.strip()]

# Tees por orden de preferencia. Si la hora está pillada en el primero,
# prueba el siguiente.
TEES = [t.strip() for t in os.environ.get(
    "TEES", "Tee 01 (Jugador 1)").split(",") if t.strip()]

# Cuántas veces reintenta la ronda completa si le ganan la salida.
MAX_INTENTOS = int(os.environ.get("MAX_INTENTOS", "3"))

DIAS_SEMANA = ["lunes", "martes", "miércoles", "jueves",
               "viernes", "sábado", "domingo"]

MODO_PRUEBA = os.environ.get("MODO_PRUEBA", "true").lower() == "true"
VER_NAVEGADOR = os.environ.get("VER_NAVEGADOR", "true").lower() == "true"

# Comprobar que el último día abierto coincide con el día en que se ejecuta.
# Ponlo a 'false' solo para probar entre semana.
VERIFICAR_DIA = os.environ.get("VERIFICAR_DIA", "true").lower() == "true"


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def avisar(texto):
    """Manda un WhatsApp vía CallMeBot. Si falla, no rompe el script."""
    if not (WA_PHONE and WA_APIKEY):
        return
    for intento in (1, 2):
        try:
            params = urllib.parse.urlencode({
                "phone": WA_PHONE, "text": texto, "apikey": WA_APIKEY})
            urllib.request.urlopen(
                f"https://api.callmebot.com/whatsapp.php?{params}", timeout=20
            ).read()
            log("Aviso enviado")
            return
        except Exception as e:
            log(f"Aviso falló (intento {intento}): {e}")
            time.sleep(3)


def esperar_hasta(hhmmss):
    """Duerme hasta la hora exacta de Madrid, ni un segundo antes.
    Devuelve False si no le toca ejecutarse."""
    h, m, s = map(int, hhmmss.split(":"))
    objetivo = datetime.now(TZ).replace(
        hour=h, minute=m, second=s, microsecond=0)
    faltan = (objetivo - datetime.now(TZ)).total_seconds()

    if faltan < -120:
        log(f"La hora objetivo pasó hace {-faltan:.0f}s. Salgo sin reservar.")
        return False
    if faltan > MAX_ESPERA_MIN * 60:
        log(f"Faltan {faltan/60:.0f} min, más del tope. No es mi turno.")
        return False

    log(f"Esperando {faltan:.0f}s hasta las {hhmmss} (Madrid)...")
    while True:
        faltan = (objetivo - datetime.now(TZ)).total_seconds()
        if faltan <= 0:
            log(f"Disparo a las {datetime.now(TZ):%H:%M:%S.%f}"[:-3])
            return True
        time.sleep(faltan - 2 if faltan > 5 else 0.02)


# --------------------------------------------------------------------------
# Pasos de la web
# --------------------------------------------------------------------------

def login(page):
    """Entra en el portal. Reintenta si la web va lenta."""
    for intento in (1, 2, 3):
        try:
            page.goto(URL, wait_until="domcontentloaded")
            page.fill("input[placeholder='Mail registrado']",
                      os.environ["RCP_USER"])
            page.fill("input[placeholder='Contraseña']",
                      os.environ["RCP_PASS"])
            page.click("button.loginButton")
            page.wait_for_selector("a.sports-item[data-deporte='Golf']",
                                   timeout=25000)
            log("Dentro")
            return
        except PWTimeout:
            log(f"Login lento, reintento {intento}/3")
    raise RuntimeError("No se pudo entrar tras 3 intentos")


def abrir_calendario(page):
    """Desde la portada, entra en GOLF y selecciona el último día.
    Devuelve (fecha, texto_del_dia)."""
    page.wait_for_selector("a.sports-item[data-deporte='Golf']")
    page.click("a.sports-item[data-deporte='Golf']")
    page.wait_for_selector("div.days-container button.day-button")

    ultimo = page.locator("div.days-container button.day-button").last
    fecha = ultimo.get_attribute("data-day")
    texto = ultimo.inner_text().replace("\n", " ")
    ultimo.click()
    page.wait_for_timeout(1200)   # el LWC repinta los slots
    return fecha, texto


def intentar_slot(page, tee, hora):
    """Intenta reservar una hora concreta en un tee concreto.
    Devuelve True si la reserva queda hecha (o simulada)."""
    bloque = page.locator("div.slds-box").filter(
        has=page.locator(f"h2:text-is('{tee}')"))
    if bloque.count() == 0:
        return False

    boton = bloque.locator(f"button.slds-button_success[data-slot='{hora}']")
    if boton.count() == 0:
        return False

    log(f"Probando {hora} en {tee}")
    boton.first.click()

    # Si otro socio la cogió en este mismo segundo, la pantalla de detalles
    # no llega. En ese caso volvemos y seguimos con la siguiente opción.
    try:
        page.wait_for_selector("c-detalles-reserva select.picklist-selector",
                               timeout=10000)
    except PWTimeout:
        log("No abrió los detalles: se la han llevado. Sigo.")
        return False

    # A partir de aquí corre el contador de 5 minutos. Sin pausas.
    page.locator("select.picklist-selector").filter(
        has=page.locator("option[value='4']")).first.select_option("4")

    for i in (1, 2, 3):
        check = page.locator(
            f"lightning-input[data-id='Jugador adicional {i}'] "
            f"input[type='checkbox']")
        check.wait_for(state="attached", timeout=8000)
        if not check.is_checked():
            check.check()

    page.locator("select.picklist-selector").filter(
        has=page.locator("option[value='Pago en Instalaciones deportivas']")
    ).first.select_option("Pago en Instalaciones deportivas")

    if MODO_PRUEBA:
        page.screenshot(path="captura.png", full_page=True)
        log("MODO PRUEBA: no se confirma. Revisa captura.png")
        return True

    page.click("button.reserve-btn")
    page.wait_for_timeout(4000)
    page.screenshot(path="confirmacion.png", full_page=True)
    return True


# --------------------------------------------------------------------------
# Orquestación
# --------------------------------------------------------------------------

def main():
    with sync_playwright() as p:
        nav = p.chromium.launch(headless=not VER_NAVEGADOR)
        page = nav.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(25000)

        login(page)
        fecha, texto_dia = abrir_calendario(page)
        log(f"Último día disponible: {texto_dia} ({fecha})")

        dia_esperado = DIAS_SEMANA[datetime.now(TZ).weekday()]
        if dia_esperado not in texto_dia.lower():
            if VERIFICAR_DIA:
                avisar(f"⚠️ Golf: no reservado. El último día abierto es "
                       f"{texto_dia}, esperaba {dia_esperado}.")
                nav.close()
                sys.exit(1)
            log(f"AVISO: esperaba {dia_esperado} pero sigo "
                f"(VERIFICAR_DIA desactivado)")

        for intento in range(1, MAX_INTENTOS + 1):
            for hora in HORAS_PREFERIDAS:
                for tee in TEES:
                    if intentar_slot(page, tee, hora):
                        estado = "Prueba OK" if MODO_PRUEBA else "Reserva hecha"
                        icono = "🧪" if MODO_PRUEBA else "⛳"
                        log(f"{estado}: {fecha} {hora} — {tee}")
                        avisar(f"{icono} {estado}: {fecha} a las {hora}. "
                               f"{tee}. 4 jugadores, pago en instalaciones.")
                        nav.close()
                        return

            if intento < MAX_INTENTOS:
                log(f"Ronda {intento} sin suerte, recargo y reintento")
                page.goto("https://reservas.rcpineda.com/reservas/s/",
                          wait_until="domcontentloaded")
                fecha, texto_dia = abrir_calendario(page)

        log("Sin reserva: todas las opciones ocupadas")
        avisar(f"❌ Golf {fecha}: sin reserva. Ocupadas "
               f"{', '.join(HORAS_PREFERIDAS)} en {', '.join(TEES)}.")
        nav.close()
        sys.exit(1)


if __name__ == "__main__":
    try:
        log(f"Reloj — Madrid: {datetime.now(TZ):%Y-%m-%d %H:%M:%S} | "
            f"UTC: {datetime.now(ZoneInfo('UTC')):%H:%M:%S} | "
            f"desfase: {datetime.now(TZ).utcoffset()}")
        if HORA_OBJETIVO and not esperar_hasta(HORA_OBJETIVO):
            sys.exit(0)
        main()
    except SystemExit:
        raise
    except PWTimeout as e:
        log(f"TIMEOUT: {e}")
        avisar("⚠️ Golf: la web no respondió a tiempo. Sin reserva.")
        sys.exit(1)
    except Exception as e:
        log(f"ERROR: {e}")
        avisar(f"⚠️ Golf: error en el script, sin reserva. {str(e)[:150]}")
        sys.exit(1)
