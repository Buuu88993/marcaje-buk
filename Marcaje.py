import os
import sys
import time
import base64
import socket
from urllib.parse import urlparse
from datetime import datetime
from zoneinfo import ZoneInfo
import holidays
from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC

ZONA_CHILE = ZoneInfo("America/Santiago")
MAX_SEGUNDOS_ESPERA_POR_JOB = 19800
SEGUNDOS_TRAMO_RELEVO = 12600
SONDEO = 0.25
_DEFAULT_PORTAL_B64 = "aHR0cHM6Ly9tb3JhdGVjaG5vbG9neS5idWsuY2wvdXNlcnMvc2lnbl9pbg=="

SELECTOR_BOTONES = "button[ic-post-to*='sentido=']"
SELECTOR_PASSWORD = "input[type='password'], #user_password"
RUTAS_LOGIN = ("/users/login", "/users/sign_in")

# Único JavaScript del bot: notifica los cambios del campo (si se entrega) y envía el formulario.
JS_ENVIAR_FORMULARIO = """
var campo = arguments[0];
if (campo) {
  ['input', 'change', 'blur'].forEach(function (t) {
    campo.dispatchEvent(new Event(t, {bubbles: true}));
  });
}
var form = (campo && campo.form) || document.querySelector('form');
var raiz = form || document;
var btn = raiz.querySelector("input[type='submit'][name='commit'], input[type='submit'], button[type='submit']");
if (btn) { btn.removeAttribute('disabled'); btn.click(); return true; }
if (form) { form.submit(); return true; }
return false;
"""


def ahora_chile():
    return datetime.now(ZONA_CHILE)


def log(mensaje):
    marca = ahora_chile().strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{marca}] {mensaje}", flush=True)


def obtener_url_portal():
    url_env = os.environ.get("BUK_URL", "").strip()
    if url_env:
        return url_env
    return base64.b64decode(_DEFAULT_PORTAL_B64).decode("utf-8")


def enmascarar_en_github(valores):
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    for val in valores:
        if val and len(val.strip()) > 3:
            print(f"::add-mask::{val.strip()}", flush=True)


def escribir_archivo_marca(nombre, contenido, descripcion):
    try:
        with open(nombre, "w", encoding="utf-8") as f:
            f.write(f"{contenido}\n")
        log(f"{descripcion} ({nombre}: {contenido}).")
    except Exception as e:
        log(f"Advertencia al escribir {nombre}: {e}")


def marcar_exito_diario(tipo_accion):
    fecha_str = ahora_chile().strftime("%Y-%m-%d")
    escribir_archivo_marca("marcaje_exitoso.txt", f"{tipo_accion}:{fecha_str}", "Marcador diario generado")


def solicitar_relevo_workflow(tipo_accion):
    escribir_archivo_marca("reencolar_workflow.txt", tipo_accion, "Relevo solicitado")


# Horario unificado todos los días hábiles (lunes a viernes): 09:00 a 18:00
CONFIGURACION_HORARIO = {
    "ENTRADA": {"objetivo": (8, 58), "inicio_espera": (7, 30), "limite": (13, 0)},
    "SALIDA": {"objetivo": (18, 1), "inicio_espera": (16, 30), "limite": (23, 30)},
}


def validar_y_esperar_horario(tipo_accion, modo_prueba=False, forzar_hora=False):
    if modo_prueba or forzar_hora:
        log(f"Validación horaria omitida (modo_prueba={modo_prueba}, forzar_hora={forzar_hora}).")
        return "EJECUTAR"

    ahora = ahora_chile()
    cfg = CONFIGURACION_HORARIO[tipo_accion]

    def a_hora(hm, segundo=0):
        return ahora.replace(hour=hm[0], minute=hm[1], second=segundo, microsecond=0)

    inicio_espera = a_hora(cfg["inicio_espera"])
    hora_objetivo = a_hora(cfg["objetivo"])
    hora_limite = a_hora(cfg["limite"], 59)

    if ahora < inicio_espera or ahora > hora_limite:
        log(
            f"Fuera de ventana para {tipo_accion} "
            f"({inicio_espera.strftime('%H:%M')} - {hora_limite.strftime('%H:%M')}). Omitiendo."
        )
        return "OMITIR"

    if ahora < hora_objetivo:
        segundos_restantes = (hora_objetivo - ahora).total_seconds()
        log(
            f"Dentro de la ventana anticipada para {tipo_accion}. "
            f"Hora objetivo: {hora_objetivo.strftime('%H:%M:%S')} "
            f"(faltan {int(segundos_restantes)} s)."
        )
        if segundos_restantes > MAX_SEGUNDOS_ESPERA_POR_JOB:
            log(f"La espera supera {MAX_SEGUNDOS_ESPERA_POR_JOB} s; se retiene un tramo de {SEGUNDOS_TRAMO_RELEVO} s antes del relevo.")
            time.sleep(SEGUNDOS_TRAMO_RELEVO)
            solicitar_relevo_workflow(tipo_accion)
            return "RELEVO"

        restante = (hora_objetivo - ahora_chile()).total_seconds()
        if restante > 0:
            time.sleep(restante)

    log(f"Hora objetivo alcanzada para {tipo_accion}. Iniciando marcaje.")
    return "EJECUTAR"


def buscar_boton_activo(driver, sentido):
    selector = f"button[ic-post-to*='sentido={sentido}']"
    for b in driver.find_elements(By.CSS_SELECTOR, selector):
        try:
            deshabilitado = b.get_attribute("disabled") is not None or "disabled" in (b.get_attribute("class") or "")
            if b.is_displayed() and b.is_enabled() and not deshabilitado:
                return b
        except Exception:
            continue
    return None


def buscar_visible(driver, selector):
    for c in driver.find_elements(By.CSS_SELECTOR, selector):
        try:
            if c.is_displayed() and c.is_enabled():
                return c
        except Exception:
            continue
    return None


def en_pagina_login(driver):
    url = driver.current_url
    return any(r in url for r in RUTAS_LOGIN)


def portal_listo(driver):
    return "static_pages/portal" in driver.current_url or bool(driver.find_elements(By.CSS_SELECTOR, SELECTOR_BOTONES))


def enviar_formulario(driver, campo=None):
    try:
        return bool(driver.execute_script(JS_ENVIAR_FORMULARIO, campo))
    except Exception:
        if campo is not None:
            campo.send_keys(Keys.RETURN)
            return True
        return False


def esperar(driver, condicion, segundos, reintento=None, cada=None):
    """Sondea `condicion` cada SONDEO s; si se entrega `reintento`, lo ejecuta cada `cada` s sin éxito."""
    fin = time.monotonic() + segundos
    proximo_reintento = time.monotonic() + cada if reintento and cada else None
    while True:
        try:
            resultado = condicion(driver)
            if resultado:
                return resultado
        except WebDriverException:
            pass
        ahora = time.monotonic()
        if ahora >= fin:
            return None
        if proximo_reintento and ahora >= proximo_reintento:
            try:
                reintento()
            except Exception:
                pass
            proximo_reintento = ahora + cada
        time.sleep(SONDEO)


def esperar_host(host, intentos=30):
    for _ in range(intentos):
        try:
            socket.create_connection((host, 443), timeout=3).close()
            return
        except Exception:
            time.sleep(2)


def crear_driver():
    opts = Options()
    opts.page_load_strategy = "eager"
    for arg in (
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-extensions",
        "--no-first-run",
        "--window-size=1366,768",
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    ):
        opts.add_argument(arg)
    opts.add_experimental_option("prefs", {
        "profile.default_content_setting_values.geolocation": 1,
        "profile.default_content_setting_values.notifications": 2,
        "profile.managed_default_content_settings.images": 2,
    })

    # En GitHub Actions el chromedriver ya viene instalado; usarlo evita la descarga de Selenium Manager.
    ruta_driver = os.environ.get("CHROMEWEBDRIVER", "")
    ejecutable = os.path.join(ruta_driver, "chromedriver") if ruta_driver else ""
    servicio = Service(executable_path=ejecutable) if ejecutable and os.path.isfile(ejecutable) else Service()

    driver = webdriver.Chrome(options=opts, service=servicio)
    driver.set_page_load_timeout(45)
    driver.execute_cdp_cmd("Emulation.setGeolocationOverride", {
        "latitude": -33.4489,
        "longitude": -70.6693,
        "accuracy": 50,
    })
    return driver


class SesionBuk:
    """Mantiene un único navegador y una única sesión de Buk, reutilizados en todos los intentos."""

    def __init__(self, url_buk, usuario, clave):
        self.url_buk = url_buk
        self.usuario = usuario
        self.clave = clave
        parsed = urlparse(url_buk)
        self.host = parsed.hostname or ""
        self.base_url = f"{parsed.scheme}://{parsed.netloc}" if self.host else ""
        self.url_portal = f"{self.base_url}/static_pages/portal" if self.base_url else ""
        self.driver = None
        self.sesion_iniciada = False

    def obtener_driver(self):
        if self.driver is not None:
            try:
                _ = self.driver.current_url
                return self.driver
            except WebDriverException:
                log("El navegador anterior dejó de responder; se creará uno nuevo.")
                self.cerrar()
        if self.host:
            esperar_host(self.host)
        self.driver = crear_driver()
        self.sesion_iniciada = False
        return self.driver

    def cerrar(self):
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception:
                pass
        self.driver = None
        self.sesion_iniciada = False

    def abrir_portal(self):
        driver = self.obtener_driver()

        if self.sesion_iniciada and self.url_portal:
            log("Reutilizando la sesión abierta; recargando el portal...")
            try:
                driver.get(self.url_portal)
                if not en_pagina_login(driver) and esperar(driver, portal_listo, 20):
                    return driver
            except WebDriverException as e:
                log(f"No se pudo recargar el portal: {e.msg}")
            log("La sesión expiró; se iniciará sesión nuevamente.")
            self.sesion_iniciada = False

        self.iniciar_sesion(driver)
        return driver

    def iniciar_sesion(self, driver):
        log("Abriendo el portal de asistencia...")
        driver.get(self.url_buk)

        email_clickable = EC.element_to_be_clickable((By.ID, "user_email"))
        email_input = esperar(driver, lambda d: (not en_pagina_login(d) and portal_listo(d)) or email_clickable(d), 35)
        if email_input is True:
            self.sesion_iniciada = True
            log("La sesión seguía activa; portal cargado sin volver a iniciar sesión.")
            return
        if not email_input:
            raise RuntimeError("No apareció el campo de usuario en la página de inicio de sesión.")
        email_input.clear()
        email_input.send_keys(self.usuario)
        enviar_formulario(driver, email_input)

        def reintentar_usuario():
            log("Reintentando el envío del paso de usuario...")
            enviar_formulario(driver)

        pwd_input = esperar(
            driver, lambda d: buscar_visible(d, SELECTOR_PASSWORD), 35,
            reintento=reintentar_usuario, cada=8,
        )
        if not pwd_input:
            raise RuntimeError("No apareció el campo de contraseña tras enviar el usuario.")

        pwd_input.clear()
        pwd_input.send_keys(self.clave)
        enviar_formulario(driver, pwd_input)

        def reintentar_clave():
            if en_pagina_login(driver):
                log("Reintentando el envío del formulario de contraseña...")
                enviar_formulario(driver)
            elif self.url_portal:
                driver.get(self.url_portal)

        if not esperar(driver, portal_listo, 40, reintento=reintentar_clave, cada=10):
            raise RuntimeError("No se logró cargar el portal de asistencia tras iniciar sesión.")

        self.sesion_iniciada = True
        log("Sesión iniciada correctamente.")


def ejecutar_intento_buk(sesion, tipo_accion, modo_prueba):
    driver = sesion.abrir_portal()
    sentido_opuesto = "SALIDA" if tipo_accion == "ENTRADA" else "ENTRADA"

    # Espera a que alguno de los dos botones esté activo, en lugar de una pausa fija.
    esperar(
        driver,
        lambda d: buscar_boton_activo(d, tipo_accion) or buscar_boton_activo(d, sentido_opuesto),
        20,
    )

    boton_objetivo = buscar_boton_activo(driver, tipo_accion)
    if not boton_objetivo:
        if buscar_boton_activo(driver, sentido_opuesto):
            log(f"El botón {tipo_accion} ya está deshabilitado y {sentido_opuesto} está activo (marcaje ya realizado).")
            return True, not modo_prueba
        raise RuntimeError(f"No se encontró un botón activo para {tipo_accion}.")

    log(f"Botón activo encontrado para {tipo_accion}.")
    if modo_prueba:
        log(f"Modo prueba (--test) activo: se verificó el botón {tipo_accion} sin hacer clic.")
        return True, False

    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", boton_objetivo)
    try:
        boton_objetivo.click()
        log(f"Clic enviado al botón {tipo_accion}.")
    except WebDriverException:
        driver.execute_script("arguments[0].click();", boton_objetivo)
        log(f"Clic JS enviado al botón {tipo_accion}.")

    def estado_cambiado(d):
        return not buscar_boton_activo(d, tipo_accion) or buscar_boton_activo(d, sentido_opuesto)

    inicio = time.monotonic()
    confirmado = esperar(driver, estado_cambiado, 8)
    if not confirmado:
        boton = buscar_boton_activo(driver, tipo_accion)
        if boton:
            try:
                driver.execute_script("arguments[0].click();", boton)
                log(f"Reintento de clic JS enviado al botón {tipo_accion}.")
            except WebDriverException:
                pass
        confirmado = esperar(driver, estado_cambiado, 12)

    if not confirmado:
        raise RuntimeError(f"El botón {tipo_accion} permaneció activo tras el clic; reintentando marcaje.")

    log(f"Cambio de estado confirmado en el DOM tras {time.monotonic() - inicio:.1f} s.")
    log(f"Marcaje de {tipo_accion} completado exitosamente.")
    return True, True


def leer_argumentos(accion_forzada, modo_prueba, ignorar_feriados, forzar_hora):
    for arg in sys.argv[1:]:
        arg_lower = arg.lower()
        if arg_lower in ("--dry-run", "--test", "-t"):
            modo_prueba = True
        elif arg.upper() in ("ENTRADA", "--ENTRADA"):
            accion_forzada = "ENTRADA"
        elif arg.upper() in ("SALIDA", "--SALIDA"):
            accion_forzada = "SALIDA"
        elif arg_lower in ("--ignorar-feriados", "-i"):
            ignorar_feriados = True
        elif arg_lower in ("--forzar-hora", "--ahora", "-f"):
            forzar_hora = True
    return accion_forzada, modo_prueba, ignorar_feriados, forzar_hora


def ejecutar_automatizacion_marcaje(accion_forzada=None, modo_prueba=False, ignorar_feriados=False, forzar_hora=False):
    url_buk = obtener_url_portal()
    usuario_buk = os.environ.get("BUK_USER")
    clave_buk = os.environ.get("BUK_PASS")

    if not usuario_buk or not clave_buk:
        log("Error: las variables BUK_USER o BUK_PASS no están configuradas en GitHub Secrets.")
        return False

    enmascarar_en_github([usuario_buk, clave_buk, url_buk, urlparse(url_buk).hostname or ""])

    accion_forzada, modo_prueba, ignorar_feriados, forzar_hora = leer_argumentos(
        accion_forzada, modo_prueba, ignorar_feriados, forzar_hora
    )

    ahora = ahora_chile()
    hoy = ahora.date()

    if not ignorar_feriados and not modo_prueba:
        if hoy.weekday() in (5, 6) or hoy in holidays.Chile(years=hoy.year):
            log(f"Día inhábil o feriado en Chile ({hoy}). Omitiendo marcaje.")
            return True

    if accion_forzada:
        tipo_accion = accion_forzada.upper()
    else:
        tipo_accion = "SALIDA" if ahora.hour >= 12 else "ENTRADA"

    estado_ventana = validar_y_esperar_horario(tipo_accion, modo_prueba=modo_prueba, forzar_hora=forzar_hora)
    if estado_ventana in ("OMITIR", "RELEVO"):
        return True

    max_intentos = 1 if modo_prueba else 3
    exito = False
    marcaje_confirmado = False
    sesion = SesionBuk(url_buk, usuario_buk, clave_buk)

    try:
        for intento in range(1, max_intentos + 1):
            try:
                log(f"Intento {intento}/{max_intentos} para {tipo_accion} (modo_prueba={modo_prueba})...")
                exito, marcaje_confirmado = ejecutar_intento_buk(sesion, tipo_accion, modo_prueba)
                break
            except Exception as e:
                log(f"Error en el intento {intento}/{max_intentos}: {e}")
                exito = False
                if intento < max_intentos:
                    time.sleep(5)
    finally:
        sesion.cerrar()

    if exito and marcaje_confirmado and not modo_prueba:
        marcar_exito_diario(tipo_accion)

    return exito


if __name__ == "__main__":
    if not ejecutar_automatizacion_marcaje():
        sys.exit(1)
