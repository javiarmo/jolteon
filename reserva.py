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

import csv
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

load_dotenv()

URL = "https://reservas.rcpineda.com/reservas/s/login/"
HOME = "https://reservas.rcpineda.com/reservas/s/"
HISTORIAL = "historial.csv"

# GitHub trabaja en UTC; esto lo corrige solo, cambio de hora incluido.
TZ = ZoneInfo("Europe/Madrid")

# Hora exacta de disparo (Madrid). Vacío = arrancar ya.
HORA_OBJETIVO = os.environ.get("HORA_OBJETIVO") or None

# Si al arrancar falta más de esto, se sale: no es su turno.
MAX_ESPERA_MIN = 100

# Aviso por WhatsApp (CallMeBot).
WA_PHONE = os.environ.get("WA_PHONE")
WA_APIKEY = os.environ.get("WA_APIKEY")

# Nombre que encabeza los avisos de WhatsApp, para distinguir cuentas.
JUGADOR = os.environ.get("JUGADOR", "Golf")

# Alias del jugador dentro de RCP_CUENTAS, p. ej. "carlos_lara".
ALIAS = os.environ.get("ALIAS", "")


def credenciales():
    """Devuelve (correo, contrasena). Admite dos formas:

    1. RCP_USER y RCP_PASS, un par suelto. Es lo que se usa en local.
    2. RCP_CUENTAS, un JSON con todas las cuentas, del que se coge la
       que corresponda a ALIAS:
           {"carlos_lara": ["correo@x.com", "clave"], ...}

    Nunca se escribe nada de esto en el log.
    """
    usuario = os.environ.get("RCP_USER", "").strip()
    clave = os.environ.get("RCP_PASS", "").strip()
    if usuario and clave:
        return usuario, clave

    bruto = os.environ.get("RCP_CUENTAS", "").strip()
    if not bruto:
        raise RuntimeError(
            "No hay credenciales: falta RCP_USER/RCP_PASS o el secret RCP_CUENTAS")
    try:
        cuentas = json.loads(bruto)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"RCP_CUENTAS no es un JSON valido ({e}). "
            "Revisa comas, comillas y llaves en el secret.") from None
    if not isinstance(cuentas, dict):
        raise RuntimeError("RCP_CUENTAS tiene que ser un objeto {alias: [correo, clave]}")

    buscado = ALIAS.strip().lower()
    if not buscado:
        raise RuntimeError("Falta ALIAS para saber que cuenta usar de RCP_CUENTAS")

    for nombre, par in cuentas.items():
        if str(nombre).strip().lower() != buscado:
            continue
        if isinstance(par, dict):
            par = [par.get("user", ""), par.get("pass", "")]
        if not isinstance(par, (list, tuple)) or len(par) < 2 or not all(par[:2]):
            raise RuntimeError(
                f"La ficha de '{ALIAS}' en RCP_CUENTAS esta mal: "
                "tiene que ser [\"correo\", \"clave\"]")
        return str(par[0]).strip(), str(par[1])

    disponibles = ", ".join(sorted(str(k) for k in cuentas)) or "ninguna"
    raise RuntimeError(
        f"'{ALIAS}' no aparece en RCP_CUENTAS. Las que hay: {disponibles}")

# Horas por orden de preferencia.
HORAS_PREFERIDAS = [h.strip() for h in os.environ.get(
    "HORAS", "09:40,09:20,09:00,10:00").split(",") if h.strip()]

# Tees por orden de preferencia. Si la hora está pillada en el primero,
# prueba el siguiente.
TEES = [t.strip() for t in os.environ.get(
    "TEES", "Tee 01 (Jugador 1)").split(",") if t.strip()]

# Cuántas veces reintenta la ronda completa si le ganan la salida.
MAX_INTENTOS = int(os.environ.get("MAX_INTENTOS", "3"))

# Segundos antes de la hora objetivo en los que se recarga el calendario,
# para llegar al instante exacto con los datos ya frescos en pantalla.
SEG_PRECARGA = int(os.environ.get("SEG_PRECARGA", "12"))

# Modo sondeo: en vez de mirar una sola vez, recarga en bucle desde la hora
# objetivo hasta que aparece el día esperado. Así se entra en cuanto abre.
SONDEO = os.environ.get("SONDEO", "false").lower() == "true"
SONDEO_MAX_SEG = int(os.environ.get("SONDEO_MAX_SEG", "120"))
SONDEO_PAUSA = float(os.environ.get("SONDEO_PAUSA", "0.5"))

# Cada cuántos minutos se refresca la página durante la espera larga, para
# que Salesforce no cierre la sesión por inactividad.
KEEPALIVE_MIN = int(os.environ.get("KEEPALIVE_MIN", "8"))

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

# Datos que se van recogiendo para el historial.
STATS = {
    "inicio": "", "resultado": "", "fecha_reservada": "",
    "hora_conseguida": "", "tee": "", "vueltas_sondeo": "",
    "seg_tras_apertura": "", "detalle": "",
}


def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


def registrar(resultado, detalle=""):
    """Añade una línea al historial.csv. Nunca rompe la ejecución."""
    STATS["resultado"] = resultado
    if detalle:
        STATS["detalle"] = detalle
    try:
        nuevo = not os.path.exists(HISTORIAL)
        with open(HISTORIAL, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(STATS.keys()))
            if nuevo:
                w.writeheader()
            w.writerow(STATS)
        log(f"Historial actualizado: {resultado}")
    except Exception as e:
        log(f"No se pudo escribir el historial: {e}")


def avisar(texto):
    """Manda un WhatsApp vía CallMeBot. Si falla, no rompe el script."""
    if not (WA_PHONE and WA_APIKEY):
        return
    texto = f"Salidas {JUGADOR}\n{texto}"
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


def momento(hhmmss, adelanto=0):
    """Devuelve el datetime de hoy a esa hora de Madrid, menos `adelanto` s."""
    h, m, s = map(int, hhmmss.split(":"))
    return (datetime.now(TZ).replace(hour=h, minute=m, second=s, microsecond=0)
            - timedelta(seconds=adelanto))


def es_mi_turno(hhmmss):
    """Comprueba si a este lanzamiento le toca actuar."""
    faltan = (momento(hhmmss) - datetime.now(TZ)).total_seconds()

    if faltan < -120:
        log(f"La hora objetivo pasó hace {-faltan:.0f}s. Salgo sin reservar.")
        return False
    if faltan > MAX_ESPERA_MIN * 60:
        log(f"Faltan {faltan/60:.0f} min, más del tope. No es mi turno.")
        return False

    log(f"Faltan {faltan:.0f}s para las {hhmmss}. Es mi turno.")
    return True


def dormir_hasta(objetivo, etiqueta=""):
    """Duerme hasta el instante exacto. Ni un microsegundo antes."""
    while True:
        faltan = (objetivo - datetime.now(TZ)).total_seconds()
        if faltan <= 0:
            log(f"{etiqueta}{datetime.now(TZ):%H:%M:%S.%f}"[:-3])
            return
        time.sleep(faltan - 2 if faltan > 5 else 0.02)


# --------------------------------------------------------------------------
# Pasos de la web
# --------------------------------------------------------------------------

def login(page):
    """Entra en el portal. Reintenta si la web va lenta."""
    usuario, clave = credenciales()
    for intento in (1, 2, 3):
        try:
            page.goto(URL, wait_until="domcontentloaded")
            page.fill("input[placeholder='Mail registrado']", usuario)
            page.fill("input[placeholder='Contraseña']", clave)
            page.click("button.loginButton")
            page.wait_for_selector("a.sports-item[data-deporte='Golf']",
                                   timeout=25000)
            log("Dentro")
            return
        except PWTimeout:
            log(f"Login lento, reintento {intento}/3")
    raise RuntimeError("No se pudo entrar tras 3 intentos")


def esperar_dias_completos(page, max_seg=6):
    """El LWC pinta los días de uno en uno. Si leemos demasiado pronto,
    el 'último día' que vemos no es el real. Esperamos a que la lista
    deje de crecer antes de fiarnos de ella."""
    sel = "div.days-container button.day-button"
    page.wait_for_selector(sel, timeout=20000)
    previo, estables, limite = -1, 0, datetime.now(TZ) + timedelta(seconds=max_seg)
    while datetime.now(TZ) < limite:
        actual = page.locator(sel).count()
        if actual == previo and actual > 0:
            estables += 1
            if estables >= 3:          # 3 lecturas seguidas iguales
                return actual
        else:
            estables = 0
        previo = actual
        time.sleep(0.15)
    return page.locator(sel).count()


def ir_a_golf(page):
    """Desde la portada, entra en la pantalla de calendario de golf."""
    page.wait_for_selector("a.sports-item[data-deporte='Golf']")
    page.click("a.sports-item[data-deporte='Golf']")
    esperar_dias_completos(page)


def sesion_viva(page):
    """True si seguimos autenticados (no nos han echado al login)."""
    if "/login" in page.url:
        return False
    return page.locator("div.days-container button.day-button").count() > 0 \
        or page.locator("a.sports-item[data-deporte='Golf']").count() > 0


def asegurar_sesion(page):
    """Si la sesión ha caducado, vuelve a entrar."""
    if sesion_viva(page):
        return
    log("Sesión caducada. Volviendo a entrar.")
    login(page)
    ir_a_golf(page)


def espera_larga(page, objetivo):
    """Espera hasta `objetivo` refrescando la página cada KEEPALIVE_MIN
    minutos, para que la sesión de Salesforce no caduque."""
    while True:
        faltan = (objetivo - datetime.now(TZ)).total_seconds()
        if faltan <= 0:
            return
        if faltan <= KEEPALIVE_MIN * 60:
            dormir_hasta(objetivo, "Fin de la espera a las ")
            return
        time.sleep(KEEPALIVE_MIN * 60)
        try:
            recargar_calendario(page)
            log(f"Sesión mantenida. Faltan {faltan/60:.0f} min.")
        except Exception as e:
            log(f"Keepalive falló ({e}), reintento login")
            try:
                asegurar_sesion(page)
            except Exception as e2:
                log(f"No pude recuperar la sesión: {e2}")


def recargar_calendario(page):
    """Vuelve a la portada y entra en golf con datos frescos.
    No sirve page.reload(): desde el calendario no existe la tarjeta GOLF."""
    page.goto(HOME, wait_until="domcontentloaded")
    ir_a_golf(page)


def firma_slots(page):
    """Huella del estado de los slots usando locators (no JS: la página
    bloquea evaluate y devolvía siempre vacío)."""
    total = page.locator("div.slots-container button[data-slot]").count()
    libres = page.locator("button.slds-button_success[data-slot]").count()
    return (total, libres)


def elegir_ultimo_dia(page, trazar=False):
    """Selecciona el último día del scroller. Devuelve (fecha, texto)."""
    n = esperar_dias_completos(page)
    if trazar:
        dias = page.locator("div.days-container button.day-button")
        vistos = [dias.nth(i).get_attribute("data-day") for i in range(n)]
        log(f"Días visibles ({n}): {', '.join(vistos)}")
    ultimo = page.locator("div.days-container button.day-button").last
    fecha = ultimo.get_attribute("data-day")
    texto = ultimo.inner_text().replace("\n", " ")

    # Huella de los slots ANTES de pulsar: son los del día que estuviera
    # seleccionado. Sabremos que el repintado terminó cuando cambie.
    antes = firma_slots(page)

    ultimo.click()

    # El botón del día pasa a slds-button_brand nada más pulsar, pero los
    # slots tardan más porque el componente pide los datos al servidor.
    try:
        page.wait_for_selector(
            f"button.day-button.slds-button_brand[data-day='{fecha}']",
            timeout=10000)
    except PWTimeout:
        log("Aviso: el día no se marcó como activo a tiempo")

    # Al cargar, la web muestra el día de HOY, que no tiene huecos libres.
    # El día recién abierto tiene muchos. Damos el repintado por bueno
    # cuando la huella cambia y además aparecen huecos libres.
    t0 = datetime.now(TZ)
    limite = t0 + timedelta(seconds=10)
    ahora = antes
    while datetime.now(TZ) < limite:
        ahora = firma_slots(page)
        if ahora != antes and ahora[1] > 0:
            break
        time.sleep(0.08)

    tardanza = (datetime.now(TZ) - t0).total_seconds()
    log(f"Slots del día listos en {tardanza:.2f}s "
        f"({ahora[0]} huecos, {ahora[1]} libres)")
    return fecha, texto


def volver_al_calendario(page):
    """Regresa a la pantalla de slots tras un intento fallido."""
    try:
        page.go_back(wait_until="domcontentloaded", timeout=10000)
        page.wait_for_selector("div.days-container button.day-button",
                               timeout=10000)
    except PWTimeout:
        recargar_calendario(page)
    elegir_ultimo_dia(page)


def sondear_dia(page, dia_esperado):
    """Recarga el calendario hasta que aparezca el día esperado.
    Devuelve (fecha, texto) o (None, ultimo_texto_visto) si se agota."""
    limite = datetime.now(TZ) + timedelta(seconds=SONDEO_MAX_SEG)
    vuelta = 0
    texto = ""
    while datetime.now(TZ) < limite:
        vuelta += 1
        fecha, texto = elegir_ultimo_dia(page, trazar=(vuelta == 1))
        if dia_esperado in texto.lower():
            STATS["vueltas_sondeo"] = vuelta
            log(f"¡Abierto! {texto} en la vuelta {vuelta} "
                f"({datetime.now(TZ):%H:%M:%S.%f})"[:-3] + ")")
            return fecha, texto
        log(f"Vuelta {vuelta}: aún {texto}. Recargo.")
        time.sleep(SONDEO_PAUSA)
        recargar_calendario(page)
    STATS["vueltas_sondeo"] = vuelta
    log(f"Sondeo agotado tras {SONDEO_MAX_SEG}s. Último visto: {texto}")
    return None, texto


def intentar_slot(page, tee, hora):
    """Intenta reservar una hora concreta en un tee concreto.
    Devuelve True si la reserva queda hecha (o simulada)."""
    bloque = page.locator("div.slds-box").filter(
        has=page.locator(f"h2:text-is('{tee}')"))
    if bloque.count() == 0:
        return False

    boton = bloque.locator(f"button.slds-button_success[data-slot='{hora}']")
    if boton.count() == 0:
        existe = bloque.locator(f"button[data-slot='{hora}']")
        if existe.count() == 0:
            log(f"{hora}: ese hueco no existe en {tee}")
        else:
            clases = existe.first.get_attribute("class") or ""
            estado = ("ocupado" if "destructive" in clases
                      else "no disponible" if "no-disponible" in clases
                      else clases)
            log(f"{hora} en {tee}: {estado}")
        return False

    log(f"Probando {hora} en {tee}")
    boton.first.click()

    # Si otro socio la cogió en este mismo segundo, la pantalla de detalles
    # no llega. En ese caso volvemos y seguimos con la siguiente opción.
    try:
        page.wait_for_selector("c-detalles-reserva select.picklist-selector",
                               timeout=15000)
    except PWTimeout:
        log("No abrió los detalles. Vuelvo atrás.")
        try:
            page.screenshot(path=f"fallo-{hora.replace(':','')}.png",
                            full_page=True)
        except Exception:
            pass
        volver_al_calendario(page)
        return False

    # A partir de aquí corre el contador de 5 minutos. Sin pausas.
    page.locator("select.picklist-selector").filter(
        has=page.locator("option[value='4']")).first.select_option("4")

    for i in (1, 2, 3):
        host = page.locator(f"lightning-input[data-id='Jugador adicional {i}']")
        casilla = host.locator("input[type='checkbox']")
        casilla.wait_for(state="attached", timeout=8000)
        if not casilla.is_checked():
            # El input va oculto bajo un span decorativo: se pulsa la etiqueta.
            host.locator("label.slds-checkbox__label").click(timeout=8000)
            if not casilla.is_checked():
                casilla.check(force=True, timeout=5000)

    page.locator("select.picklist-selector").filter(
        has=page.locator("option[value='Pago en Instalaciones deportivas']")
    ).first.select_option("Pago en Instalaciones deportivas")

    if MODO_PRUEBA:
        page.screenshot(path="captura.png", full_page=True)
        log("MODO PRUEBA: no se confirma. Revisa captura.png")
        return True

    page.click("button.reserve-btn")

    # El club puede rechazar la reserva DESPUES de pulsar (por ejemplo si otro
    # socio ocupa plazas mientras rellenamos el formulario). Hay que mirar el
    # desenlace en vez de dar por buena la pulsacion.
    aviso = page.get_by_text("Hubo un error")
    for _ in range(24):                      # hasta 12 s
        if aviso.count() > 0:
            try:
                motivo = " ".join((aviso.first.inner_text() or "").split())
            except Exception:
                motivo = "error sin texto"
            log(f"El club RECHAZO la reserva de las {hora}: {motivo}")
            try:
                page.screenshot(path=f"rechazo-{hora.replace(':','')}.png",
                                full_page=True)
            except Exception:
                pass
            volver_al_calendario(page)
            return False
        if page.locator("button.reserve-btn").count() == 0:
            break                            # la pantalla cambio: aceptada
        page.wait_for_timeout(500)

    page.wait_for_timeout(1000)
    page.screenshot(path="confirmacion.png", full_page=True)
    return True


# --------------------------------------------------------------------------
# Orquestación
# --------------------------------------------------------------------------

def main():
    with sync_playwright() as p:
        nav = p.chromium.launch(headless=not VER_NAVEGADOR)
        # CLAVE: el runner de GitHub va en UTC, y el componente del club
        # calcula qué días mostrar con la hora LOCAL del navegador. Sin esto,
        # a las 22:00 de Madrid el navegador cree que son las 20:00 y no ve
        # el día recién abierto.
        ctx = nav.new_context(
            viewport={"width": 1440, "height": 900},
            timezone_id="Europe/Madrid",
            locale="es-ES",
        )
        page = ctx.new_page()
        page.set_default_timeout(25000)

        page.goto("about:blank")
        hora_nav = page.evaluate("() => new Date().toString()")
        log(f"Hora que ve el navegador: {hora_nav}")

        # ---- FASE 1: preparación, ANTES de la hora objetivo ----
        # Login y navegación se hacen ya, para no gastar segundos después.
        login(page)
        ir_a_golf(page)
        log("Calendario abierto y sesión lista")

        if HORA_OBJETIVO:
            # Espera larga manteniendo viva la sesión.
            espera_larga(page, momento(HORA_OBJETIVO, SEG_PRECARGA + 60))

            # Última comprobación antes del momento crítico.
            asegurar_sesion(page)

            # Recarga final para que el día recién publicado esté en pantalla.
            dormir_hasta(momento(HORA_OBJETIVO, SEG_PRECARGA),
                         "Recarga final a las ")
            recargar_calendario(page)
            if not sesion_viva(page):
                log("¡Sesión perdida en la recarga final! Reentrando.")
                asegurar_sesion(page)
            log("Datos frescos. Listo para disparar.")
            dormir_hasta(momento(HORA_OBJETIVO), "DISPARO a las ")

        # ---- FASE 2: a partir de aquí cada décima cuenta ----
        dia_esperado = DIAS_SEMANA[datetime.now(TZ).weekday()]

        if SONDEO:
            fecha, texto_dia = sondear_dia(page, dia_esperado)
            if fecha is None:
                registrar("NO_ABRIO", f"último visto: {texto_dia}")
                avisar(f"⚠️ El día no llegó a abrirse en "
                       f"{SONDEO_MAX_SEG}s. Sin reserva.")
                nav.close()
                sys.exit(1)
        else:
            fecha, texto_dia = elegir_ultimo_dia(page)
            log(f"Último día disponible: {texto_dia} ({fecha})")

        if dia_esperado not in texto_dia.lower():
            if VERIFICAR_DIA:
                registrar("DIA_INCORRECTO",
                          f"vi {texto_dia}, esperaba {dia_esperado}")
                avisar(f"⚠️ No reservado. El último día abierto es "
                       f"{texto_dia}, esperaba {dia_esperado}.")
                nav.close()
                sys.exit(1)
            log(f"AVISO: esperaba {dia_esperado} pero sigo "
                f"(VERIFICAR_DIA desactivado)")

        for intento in range(1, MAX_INTENTOS + 1):
            libres = page.locator("button.slds-button_success[data-slot]")
            n = libres.count()
            if n:
                muestra = [libres.nth(i).get_attribute("data-slot")
                           for i in range(min(n, 12))]
                log(f"Huecos libres en pantalla: {n} ({', '.join(muestra)}...)")
            else:
                log("No veo ningún hueco libre en pantalla")

            for hora in HORAS_PREFERIDAS:
                for tee in TEES:
                    if intentar_slot(page, tee, hora):
                        estado = "Prueba OK" if MODO_PRUEBA else "Reserva hecha"
                        icono = "🧪" if MODO_PRUEBA else "⛳"
                        STATS["fecha_reservada"] = fecha
                        STATS["hora_conseguida"] = hora
                        STATS["tee"] = tee
                        if HORA_OBJETIVO:
                            t0 = momento(HORA_OBJETIVO)
                            STATS["seg_tras_apertura"] = round(
                                (datetime.now(TZ) - t0).total_seconds(), 1)
                        registrar("PRUEBA" if MODO_PRUEBA else "RESERVADA")
                        log(f"{estado}: {fecha} {hora} — {tee} "
                            f"({datetime.now(TZ):%H:%M:%S})")
                        avisar(f"{icono} {estado}: {fecha} a las {hora}. "
                               f"{tee}. 4 jugadores, pago en instalaciones.")
                        nav.close()
                        return

            if intento < MAX_INTENTOS:
                log(f"Ronda {intento} sin suerte, recargo y reintento")
                recargar_calendario(page)
                fecha, texto_dia = elegir_ultimo_dia(page)

        log("Sin reserva: todas las opciones ocupadas")
        STATS["fecha_reservada"] = fecha
        registrar("SIN_HUECO", f"probadas {', '.join(HORAS_PREFERIDAS)}")
        avisar(f"❌ {fecha}: sin reserva. Ocupadas "
               f"{', '.join(HORAS_PREFERIDAS)} en {', '.join(TEES)}.")
        nav.close()
        sys.exit(1)


if __name__ == "__main__":
    STATS["inicio"] = f"{datetime.now(TZ):%Y-%m-%d %H:%M:%S}"
    try:
        log(f"Reloj — Madrid: {datetime.now(TZ):%Y-%m-%d %H:%M:%S} | "
            f"UTC: {datetime.now(ZoneInfo('UTC')):%H:%M:%S} | "
            f"desfase: {datetime.now(TZ).utcoffset()}")
        if HORA_OBJETIVO and not es_mi_turno(HORA_OBJETIVO):
            sys.exit(0)
        main()
    except SystemExit:
        raise
    except PWTimeout as e:
        log(f"TIMEOUT: {e}")
        registrar("TIMEOUT", str(e)[:120].replace("\n", " "))
        avisar("⚠️ La web no respondió a tiempo. Sin reserva.")
        sys.exit(1)
    except Exception as e:
        log(f"ERROR: {e}")
        registrar("ERROR", str(e)[:120].replace("\n", " "))
        avisar(f"⚠️ Error en el script, sin reserva. {str(e)[:150]}")
        sys.exit(1)
