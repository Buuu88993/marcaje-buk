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
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

ZONA_CHILE = ZoneInfo("America/Santiago")
MAX_SEGUNDOS_ESPERA_POR_JOB = 19800
SEGUNDOS_TRAMO_RELEVO = 12600
_DEFAULT_PORTAL_B64 = "aHR0cHM6Ly9tb3JhdGVjaG5vbG9neS5idWsuY2wvdXNlcnMvc2lnbl9pbg=="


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


def marcar_exito_diario(tipo_accion):
    try:
        fecha_str = ahora_chile().strftime("%Y-%m-%d")
        with open("marcaje_exitoso.txt", "w", encoding="utf-8") as f:
            f.write(f"{tipo_accion}:{fecha_str}\n")
        log(f"Archivo marcaje_exitoso.txt generado ({tipo_accion}:{fecha_str}).")
    except Exception as e:
        log(f"Advertencia al escribir marcaje_exitoso.txt: {e}")


def solicitar_relevo_workflow(tipo_accion):
    try:
        with open("reencolar_workflow.txt", "w", encoding="utf-8") as f:
            f.write(f"{tipo_accion}\n")
        log(f"Relevo solicitado en reencolar_workflow.txt para {tipo_accion}.")
    except Exception as e:
        log(f"Advertencia al escribir reencolar_workflow.txt: {e}")


def obtener_configuracion_horario(dia_semana, tipo_accion):
    # Horario unificado todos los días hábiles (Lunes a Viernes): 09:00 a 18:00
    if tipo_accion == "ENTRADA":
        return {
            "objetivo_h": 8, "objetivo_m": 58,
            "inicio_espera_h": 7, "inicio_espera_m": 30,
            "limite_h": 13, "limite_m": 0,
        }
    else:
        return {
            "objetivo_h": 18, "objetivo_m": 1,
            "inicio_espera_h": 16, "inicio_espera_m": 30,
            "limite_h": 23, "limite_m": 30,
        }


def validar_y_esperar_horario(tipo_accion, modo_prueba=False, forzar_hora=False):
    if modo_prueba or forzar_hora:
        log(f"Validación horaria omitida (modo_prueba={modo_prueba}, forzar_hora={forzar_hora}).")
        return "EJECUTAR"

    ahora = ahora_chile()
    cfg = obtener_configuracion_horario(ahora.weekday(), tipo_accion)

    inicio_espera = ahora.replace(
        hour=cfg["inicio_espera_h"], minute=cfg["inicio_espera_m"], second=0, microsecond=0
    )
    hora_objetivo = ahora.replace(
        hour=cfg["objetivo_h"], minute=cfg["objetivo_m"], second=0, microsecond=0
    )
    hora_limite = ahora.replace(
        hour=cfg["limite_h"], minute=cfg["limite_m"], second=59, microsecond=0
    )

    if ahora < inicio_espera or ahora > hora_limite:
        log(
            f"Fuera de ventana para {tipo_accion} "
            f"({inicio_espera.strftime('%H:%M')} - {hora_limite.strftime('%H:%M')}). Omitiendo."
        )
        return "OMITIR"

    if ahora < hora_objetivo:
        segundos_restantes = (hora_objetivo - ahora).total_seconds()
        log(
            f"Dentro de ventana anticipada para {tipo_accion}. "
            f"Hora objetivo: {hora_objetivo.strftime('%H:%M:%S')} "
            f"(faltan {int(segundos_restantes)}s)."
        )
        if segundos_restantes > MAX_SEGUNDOS_ESPERA_POR_JOB:
            log(f"Espera supera {MAX_SEGUNDOS_ESPERA_POR_JOB}s; reteniendo tramo de {SEGUNDOS_TRAMO_RELEVO}s para relevo.")
            fin_tramo = time.time() + SEGUNDOS_TRAMO_RELEVO
            while time.time() < fin_tramo:
                time.sleep(min(30, max(1, fin_tramo - time.time())))
            solicitar_relevo_workflow(tipo_accion)
            return "RELEVO"

        while True:
            actual = ahora_chile()
            restante = (hora_objetivo - actual).total_seconds()
            if restante <= 0:
                break
            time.sleep(min(5, max(0.5, restante)))

    log(f"Hora objetivo alcanzada para {tipo_accion}. Iniciando marcaje.")
    return "EJECUTAR"


def buscar_boton_activo(driver, sentido):
    selector = f"button[ic-post-to*='sentido={sentido}']"
    botones = driver.find_elements(By.CSS_SELECTOR, selector)
    for b in botones:
        try:
            deshabilitado = b.get_attribute("disabled") is not None or "disabled" in (b.get_attribute("class") or "")
            if b.is_displayed() and b.is_enabled() and not deshabilitado:
                return b
        except Exception:
            continue
    return None


def enviar_formulario_step(driver, input_element):
    try:
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('input', {bubbles: true}));"
            "arguments[0].dispatchEvent(new Event('change', {bubbles: true}));"
            "arguments[0].dispatchEvent(new Event('blur', {bubbles: true}));",
            input_element,
        )
    except Exception:
        pass
    time.sleep(0.4)
    botones_submit = driver.find_elements(
        By.CSS_SELECTOR, "input[type='submit'][name='commit'], input[type='submit'], button[type='submit']"
    )
    for btn in botones_submit:
        try:
            if btn.is_displayed() and btn.is_enabled():
                btn.click()
                return
        except Exception:
            try:
                driver.execute_script("arguments[0].click();", btn)
                return
            except Exception:
                continue
    input_element.send_keys(Keys.RETURN)


def ejecutar_intento_buk(url_buk, usuario_buk, clave_buk, tipo_accion, modo_prueba):
    parsed = urlparse(url_buk)
    host_buk = parsed.hostname or ""
    base_url = f"{parsed.scheme}://{host_buk}" if host_buk else ""

    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1366,768")
    opts.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    opts.add_experimental_option("prefs", {
        "profile.default_content_setting_values.geolocation": 1,
        "profile.default_content_setting_values.notifications": 2
    })

    if host_buk:
        for _ in range(30):
            try:
                socket.create_connection((host_buk, 443), timeout=3)
                break
            except Exception:
                time.sleep(2)

    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(45)
    driver.execute_cdp_cmd("Emulation.setGeolocationOverride", {
        "latitude": -33.4489,
        "longitude": -70.6693,
        "accuracy": 50
    })

    try:
        log("Abriendo portal de asistencia...")
        driver.get(url_buk)
        wait = WebDriverWait(driver, 35)

        email_input = wait.until(EC.element_to_be_clickable((By.ID, "user_email")))
        email_input.clear()
        email_input.send_keys(usuario_buk)
        enviar_formulario_step(driver, email_input)

        pwd_input = None
        for seg in range(35):
            time.sleep(1)
            campos_pwd = driver.find_elements(By.CSS_SELECTOR, "input[type='password'], #user_password")
            for c in campos_pwd:
                try:
                    if c.is_displayed() and c.is_enabled():
                        pwd_input = c
                        break
                except Exception:
                    continue
            if pwd_input:
                break
            if seg in (6, 15):
                try:
                    log("Reintentando envío del paso de usuario...")
                    driver.execute_script(
                        "var b = document.querySelector(\"input[type='submit'][name='commit'], input[type='submit']\");"
                        "if (b) { b.removeAttribute('disabled'); b.click(); } else { var f = document.querySelector('form'); if (f) f.submit(); }"
                    )
                except Exception:
                    pass

        if not pwd_input:
            raise RuntimeError("No apareció el campo de contraseña tras enviar el usuario.")

        pwd_input.clear()
        pwd_input.send_keys(clave_buk)
        enviar_formulario_step(driver, pwd_input)

        portal_cargado = False
        for seg in range(40):
            time.sleep(1)
            url_actual = driver.current_url
            if "static_pages/portal" in url_actual or driver.find_elements(By.CSS_SELECTOR, "button[ic-post-to*='sentido=']"):
                portal_cargado = True
                break
            if seg == 10 and ("/users/login" in url_actual or "/users/sign_in" in url_actual):
                try:
                    log("Reintentando envío de formulario de contraseña...")
                    driver.execute_script(
                        "var b = document.querySelector(\"input[type='submit'][name='commit'], input[type='submit']\");"
                        "if (b) { b.removeAttribute('disabled'); b.click(); } else { var f = document.querySelector('form'); if (f) f.submit(); }"
                    )
                except Exception:
                    pass
            elif seg == 15 and "/users/login" not in url_actual and "/users/sign_in" not in url_actual and base_url:
                driver.get(f"{base_url}/static_pages/portal")

        if not portal_cargado:
            raise RuntimeError("No se logró cargar el portal de asistencia tras iniciar sesión.")

        log("Sesión iniciada correctamente.")

        try:
            WebDriverWait(driver, 20).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "button[ic-post-to*='sentido=']"))
            )
        except Exception:
            pass
        time.sleep(5)

        boton_objetivo = buscar_boton_activo(driver, tipo_accion)
        sentido_opuesto = "SALIDA" if tipo_accion == "ENTRADA" else "ENTRADA"
        boton_opuesto = buscar_boton_activo(driver, sentido_opuesto)

        if not boton_objetivo:
            if boton_opuesto:
                log(f"El botón {tipo_accion} ya está deshabilitado y {sentido_opuesto} está activo (marcaje ya realizado).")
                if modo_prueba:
                    return True, False
                return True, True
            raise RuntimeError(f"No se encontró botón activo para {tipo_accion}.")

        log(f"Botón activo encontrado para {tipo_accion}.")
        if modo_prueba:
            log(f"Modo prueba (--test) activo: se verificó botón {tipo_accion} sin hacer clic.")
            return True, False

        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", boton_objetivo)
        time.sleep(1)
        try:
            boton_objetivo.click()
            log(f"Clic enviado al botón {tipo_accion}.")
        except Exception:
            driver.execute_script("arguments[0].click();", boton_objetivo)
            log(f"Clic JS enviado al botón {tipo_accion}.")

        confirmado = False
        for seg in range(15):
            time.sleep(1)
            sigue_activo = buscar_boton_activo(driver, tipo_accion)
            opuesto_activo = buscar_boton_activo(driver, sentido_opuesto)
            if not sigue_activo or opuesto_activo:
                confirmado = True
                log(f"Cambio de estado confirmado en DOM tras {seg + 1}s.")
                break
            if seg == 7 and sigue_activo:
                try:
                    driver.execute_script("arguments[0].click();", sigue_activo)
                    log(f"Reintento de clic JS enviado al botón {tipo_accion}.")
                except Exception:
                    pass

        time.sleep(5)
        if not confirmado and buscar_boton_activo(driver, tipo_accion) and not buscar_boton_activo(driver, sentido_opuesto):
            raise RuntimeError(f"El botón {tipo_accion} permaneció activo tras el clic; reintentando marcaje.")

        log(f"Marcaje de {tipo_accion} completado exitosamente.")
        return True, True

    finally:
        driver.quit()


def ejecutar_automatizacion_marcaje(accion_forzada=None, modo_prueba=False, ignorar_feriados=False, forzar_hora=False):
    url_buk = obtener_url_portal()
    usuario_buk = os.environ.get("BUK_USER")
    clave_buk = os.environ.get("BUK_PASS")

    if not usuario_buk or not clave_buk:
        log("Error: Variables BUK_USER o BUK_PASS no configuradas en GitHub Secrets.")
        return False

    parsed = urlparse(url_buk)
    enmascarar_en_github([
        usuario_buk,
        clave_buk,
        url_buk,
        parsed.hostname or "",
    ])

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

    ahora = ahora_chile()
    hoy = ahora.date()

    if not ignorar_feriados and not modo_prueba:
        if hoy.weekday() in (5, 6) or hoy in holidays.Chile(years=hoy.year):
            log(f"Día inhábil o feriado en Chile ({hoy}). Omitiendo marcaje.")
            return True

    if accion_forzada:
        tipo_accion = accion_forzada.upper()
    else:
        hora = ahora.hour
        if 2 <= hora < 12:
            tipo_accion = "ENTRADA"
        elif 12 <= hora < 23:
            tipo_accion = "SALIDA"
        else:
            tipo_accion = "SALIDA" if hora >= 12 else "ENTRADA"

    estado_ventana = validar_y_esperar_horario(tipo_accion, modo_prueba=modo_prueba, forzar_hora=forzar_hora)
    if estado_ventana in ("OMITIR", "RELEVO"):
        return True

    max_intentos = 3 if not modo_prueba else 1
    exito = False
    marcaje_confirmado = False

    for intento in range(1, max_intentos + 1):
        try:
            log(f"Intento {intento}/{max_intentos} para {tipo_accion} (modo_prueba={modo_prueba})...")
            exito, marcaje_confirmado = ejecutar_intento_buk(
                url_buk, usuario_buk, clave_buk, tipo_accion, modo_prueba
            )
            break
        except Exception as e:
            log(f"Error en intento {intento}/{max_intentos}: {e}")
            exito = False
            if intento < max_intentos:
                time.sleep(10)

    if exito and marcaje_confirmado and not modo_prueba:
        marcar_exito_diario(tipo_accion)

    return exito


if __name__ == "__main__":
    resultado = ejecutar_automatizacion_marcaje()
    if not resultado:
        sys.exit(1)
