"""
Alerta por correo cuando los autodiagnósticos se disparan en una hora.

Revisa cada hora completa de datos que quede pendiente y, si alguna se salió de
lo normal, avisa al equipo con el desglose: cuántos fueron, qué falló, en qué
ciudad y por qué canal entraron. Avisa por Google Chat y/o por correo.

Usa la MISMA regla que el termómetro de la app (`analisis.py`), así que la
pantalla y el correo nunca dicen cosas distintas.

Cómo se usa
-----------
  python alertas.py                  revisa y envía si hay pico
  python alertas.py --prueba         no envía nada: escribe el correo en un
                                     archivo HTML para poder revisarlo
  python alertas.py --dia 2026-08-21 --hora 8 --prueba
                                     arma el correo de una hora concreta
                                     (útil para ver cómo queda con un caso real)
  python alertas.py --probar-envio --solo-a tu@correo.com
                                     manda un correo corto de prueba para
                                     comprobar que las credenciales funcionan
  python alertas.py --ignorar-estado vuelve a avisar de una hora ya avisada

  OJO: sin --prueba y sin --solo-a, el correo va a TODA la lista. Al configurar
  por primera vez conviene usar --solo-a con el correo propio.

Configuración (en .env local o en Secrets de GitHub / Streamlit)
---------------------------------------------------------------
  SMTP_HOST                 servidor de correo (por defecto smtp.gmail.com)
  SMTP_PORT                 puerto (por defecto 587)
  SMTP_USUARIO              cuenta desde la que se envía
  SMTP_CLAVE                contraseña de aplicación de esa cuenta
  ALERTA_REMITENTE          opcional; por defecto SMTP_USUARIO
  ALERTA_DESTINATARIOS      correos separados por coma
  ALERTA_URL_APP            enlace al termómetro, para el botón del correo
  ALERTA_MAX_ATRASO_HORAS   si el dato viene más viejo que esto, no avisa
  ALERTA_REFRESCAR_REDASH   "1" para forzar una corrida nueva de la consulta

NUNCA se ponen claves en el código. Si falta SMTP_CLAVE, el script no envía
nada: avisa por consola y termina.
"""

import argparse
import datetime as dt
import json
import os
import smtplib
import sys
from email.message import EmailMessage
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

import analisis
import redash

load_dotenv()

# A quién se le avisa. Deliberadamente VACÍA en el código: este repositorio es
# público, y una lista de correos corporativos a la vista es material para spam y
# phishing dirigido. La lista real vive en el secret ALERTA_DESTINATARIOS de
# GitHub (correos separados por coma), que GitHub nunca muestra.
# Si el secret falta, el programa NO envía a nadie en silencio: falla y lo dice.
DESTINATARIOS_POR_DEFECTO: list[str] = []

ARCHIVO_ESTADO = Path(__file__).with_name(".alerta_estado.json")
ARCHIVO_PRUEBA = Path(__file__).with_name("alerta_prueba.html")

# Columnas que se usan para explicar el pico.
COLUMNAS = {"causa": "failure_reason", "canal": "source", "ciudad": "nombre_ciudad"}
COL_FECHA = "started_at"

ETIQUETAS = {"causa": "Qué falló", "canal": "Por dónde entró", "ciudad": "Dónde"}


# --- Configuración -----------------------------------------------------------
def destinatarios() -> list[str]:
    crudo = os.environ.get("ALERTA_DESTINATARIOS", "").strip()
    if not crudo:
        return list(DESTINATARIOS_POR_DEFECTO)
    return [c.strip() for c in crudo.replace(";", ",").split(",") if c.strip()]


def hay_destinatarios(destinos: list[str]) -> bool:
    """Comprueba que haya a quién escribirle, y si no, explica cómo arreglarlo.

    Existe para que el peor caso posible no ocurra: que la alerta se crea enviada
    cuando en realidad no le llegó a nadie."""
    if destinos:
        return True
    print("NO HAY DESTINATARIOS, así que no envío nada.")
    print("La lista vive en el secret ALERTA_DESTINATARIOS de GitHub, con los")
    print("correos separados por coma. Revisa que exista y que el nombre esté")
    print("escrito exacto: ALERTA_DESTINATARIOS.")
    return False


def _texto(nombre: str, defecto: str = "") -> str:
    """Lee una variable de entorno tratando el texto vacío como "no está".

    Esto importa de verdad: en GitHub Actions, un secret que no existe NO llega
    ausente, llega como cadena vacía. Con os.environ.get(nombre, defecto) el
    valor por defecto nunca se aplicaba, y el envío fallaba con un servidor
    vacío y un error incomprensible."""
    return os.environ.get(nombre, "").strip() or defecto


def _entero(nombre: str, defecto: int) -> int:
    try:
        return int(_texto(nombre, str(defecto)))
    except ValueError:
        return defecto


def _si(nombre: str, defecto: bool = False) -> bool:
    """Lee un interruptor del entorno. Vacío o ausente = el valor por defecto.

    Igual que `_texto`: en GitHub, un secret que existe pero está sin llenar
    llega como cadena vacía, no como ausente. Sin este cuidado, un secret vacío
    apagaría un interruptor que viene encendido de fábrica."""
    valor = os.environ.get(nombre, "").strip().lower()
    if not valor:
        return defecto
    return valor in ("1", "true", "si", "sí")


def _tapado(valor: str, correo: bool = False) -> str:
    """Muestra que un valor llegó, sin revelarlo.

    Se imprime en el registro para poder diagnosticar sin exponer nada: la
    LONGITUD es el dato clave, porque el error más común es pegar la contraseña
    normal en vez de la de aplicación, que tiene exactamente 16 caracteres."""
    if not valor:
        return "FALTA"
    if correo and "@" in valor:
        usuario, dominio = valor.split("@", 1)
        return f"{usuario[:2]}{'*' * max(len(usuario) - 2, 1)}@{dominio}"
    return f"sí, {len(valor)} caracteres"


def diagnostico() -> None:
    """Imprime qué configuración llegó, para no adivinar cuando algo falla.

    Muestra el valor QUE SE VA A USAR, no el que llegó: si un secret viene vacío
    y se aplica el valor por defecto, hay que verlo, porque confundir esas dos
    cosas ya costó una falla difícil de leer."""
    # Lo primero: por dónde va a salir el aviso. Es lo que uno quiere saber al
    # abrir el registro, y antes no aparecía: se podía revisar una corrida
    # entera sin enterarse de si el canal de Chat estaba armado o no.
    print("Canales de aviso:")
    print(f"  {'Google Chat':18s}: "
          + ("configurado" if hay_chat() else "sin configurar (falta CHAT_WEBHOOK_URL)"))
    if puede_enviar():
        cuantos = len(destinatarios())
        print(f"  {'Correo':18s}: configurado, "
              + (f"{cuantos} destinatarios" if cuantos
                 else "PERO SIN DESTINATARIOS (falta ALERTA_DESTINATARIOS)"))
    else:
        print(f"  {'Correo':18s}: sin configurar")
    if not hay_chat() and not puede_enviar():
        print("  >>> No hay ningún canal: si aparece un pico, NO se podrá avisar.")
    print()

    print("Configuración detectada:")
    # El servidor y el puerto no son secretos: se muestran completos porque un
    # error de dedo ahí es casi imposible de ver de otro modo.
    print(f"  {'SMTP_HOST':18s}: {_texto('SMTP_HOST', 'smtp.gmail.com')}"
          f"{'' if _texto('SMTP_HOST') else '   (no configurado, se usa este)'}")
    print(f"  {'SMTP_PORT':18s}: {_entero('SMTP_PORT', 587)}"
          f"{'' if _texto('SMTP_PORT') else '   (no configurado, se usa este)'}")
    for nombre, correo in (("SMTP_USUARIO", True), ("SMTP_CLAVE", False),
                           ("REDASH_URL", False), ("REDASH_API_KEY", False)):
        print(f"  {nombre:18s}: {_tapado(_texto(nombre), correo)}")
    print(f"  {'REDASH_QUERY_ID':18s}: {_tapado(_texto('REDASH_QUERY_ID'))}")
    # Con qué dirección sale el correo. Se muestra completa (no es un secreto) y
    # es importante verla: en los servicios de correo transaccional el usuario de
    # conexión NO es la dirección del remitente, y si se deja igual el proveedor
    # rechaza el envío por remitente no verificado.
    remitente = _texto("ALERTA_REMITENTE")
    if remitente:
        print(f"  {'remitente (de:)':18s}: {remitente}")
    else:
        print(f"  {'remitente (de:)':18s}: {_tapado(_texto('SMTP_USUARIO'), True)}"
              f"   (ALERTA_REMITENTE no está, se usa SMTP_USUARIO)")
    print(f"  {'destinatarios':18s}: {len(destinatarios())}")
    print()


def puede_enviar() -> bool:
    """Si hay con qué enviar. Hay dos formas válidas:

    1. Usuario y clave (Gmail con contraseña de aplicación, Office 365, etc.).
    2. Un relay interno de la empresa que autoriza por IP y no pide clave; en ese
       caso basta el servidor y SMTP_SIN_LOGIN=1."""
    if _si("SMTP_SIN_LOGIN"):
        return bool(_texto("SMTP_HOST"))
    return bool(_texto("SMTP_USUARIO") and _texto("SMTP_CLAVE"))


# --- Qué hora revisar --------------------------------------------------------
def ultima_hora_completa(serie_fechas: pd.Series) -> pd.Timestamp | None:
    """La última hora que ya terminó y de la que hay datos completos.

    Si el último dato es de las 08:20, la última hora completa es la de las 07:00:
    la de las 08:00 todavía está a medias y avisaría con la mitad de los casos."""
    if serie_fechas.empty:
        return None
    return serie_fechas.max().floor("h") - pd.Timedelta(hours=1)


def horas_a_revisar(serie_fechas: pd.Series) -> list[pd.Timestamp]:
    """Todas las horas completas de la ventana reciente, de la más vieja a la más nueva.

    Se revisa SIEMPRE la ventana completa, sin depender de ninguna memoria. Esa
    decisión es deliberada y viene de dos fallas reales:

    1. Al principio se revisaba solo la última hora completa. Como el atraso con
       que llegan los datos de Redash varía entre corridas, una hora podía
       quedarse sin revisar: el pico del 28-ago-2026 a las 06:00 se perdió así.
    2. Después se avanzaba sobre un puntero guardado, que arregla lo anterior
       mientras el puntero sobreviva. Pero si se pierde —caché de GitHub que no
       restaura, corrida que falla, tarea que se salta— se volvía al caso 1 y la
       alerta fallaba CALLÁNDOSE. Esa noche se perdieron los picos de las 22:00
       y 23:00 del 28-ago.

    Repasar la ventana entera cuesta milisegundos y no puede perder una hora. Lo
    que evita repetir avisos es la lista de horas ya avisadas, no esta función:
    así, si la memoria se pierde, el peor caso es repetir un aviso reciente en
    vez de callar uno nuevo. Para una alerta, repetir es mucho menos grave."""
    fin = ultima_hora_completa(serie_fechas)
    if fin is None:
        return []
    ventana = max(1, _entero("ALERTA_MAX_ATRASO_HORAS", 6))
    horas = list(pd.date_range(fin - pd.Timedelta(hours=ventana - 1), fin, freq="h"))

    # Y ADEMÁS la hora en curso, que es la que llega a medias. Se incluye a
    # propósito para avisar de inmediato y no esperar a que la hora cierre: en
    # una falla masiva, esperar el cierre puede costar una hora entera de
    # reacción.
    #
    # Comparar una hora a medias contra la mediana de esa hora COMPLETA parece
    # injusto, y lo es: por eso es seguro. Si a los 20 minutos ya lleva el doble
    # de lo que suele haber en los 60, el pico es un hecho y solo puede crecer.
    # Nunca dispara de más por mirar datos parciales; a lo sumo dispara tarde,
    # que es lo que pasaba antes siempre.
    if _si("ALERTA_HORA_EN_CURSO", True):
        horas.append(serie_fechas.max().floor("h"))
    return horas


# --- De dónde salen los datos ------------------------------------------------
# La alerta lee las tablas EN VIVO, no la consulta guardada del chatbot. Esa
# consulta lee la vista materializada analytics.mv_auto_diagnostic_full, que se
# refresca cada cierto tiempo: se midió ~30 min de atraso, y con eso es imposible
# avisar a los 5 minutos de un pico. Las tablas sysbrazo.* son foráneas: leen la
# base de producción al instante.
#
# Para no cargar producción, va en dos pasos. En cada corrida, solo las fechas
# (~3 s): con eso se decide si hay pico. Solo si lo hay, el detalle para
# explicarlo (~14 s). Las columnas replican EXACTAMENTE cómo las arma la vista
# materializada (analytics.mv_auto_diagnostic_runs_base); se verificó registro a
# registro sobre 14 días: coinciden el 100% en canal, causa y ciudad.
DIAS_EN_VIVO = analisis.DIAS_BASE + 3   # la base de 14 días + hoy + margen

# Las corridas de prueba de carga (source = 'load_test') no son clientes: el
# 30-oct-2026 una de 500 corridas apareció como "pico" de las 09:00.
SIN_PRUEBAS = "COALESCE(source, '') <> 'load_test'"

CONSULTA_FECHAS = f"""
SELECT id, started_at
FROM sysbrazo.auto_diagnostic_runs
WHERE started_at >= NOW() - INTERVAL '{DIAS_EN_VIVO} days'
  AND {SIN_PRUEBAS}
"""

CONSULTA_DETALLE = f"""
WITH runs AS (
    SELECT r.id, r.client_id, r.source, r.status, r.started_at
    FROM sysbrazo.auto_diagnostic_runs r
    WHERE r.started_at >= NOW() - INTERVAL '{DIAS_EN_VIVO} days'
      AND {SIN_PRUEBAS}
),
fallas AS (
    -- Igual que la vista: la causa es la del primer paso que falló o se canceló.
    SELECT DISTINCT ON (s.run_id) s.run_id, s.details ->> 'reason' AS failure_reason
    FROM sysbrazo.auto_diagnostic_run_steps s
    WHERE s.run_id IN (SELECT id FROM runs)
      AND s.status::text IN ('failed', 'canceled')
    ORDER BY s.run_id, s.step_number
),
ciudad AS (
    SELECT DISTINCT ON (client_id) client_id, locality
    FROM analytics.client_address
    WHERE client_id IS NOT NULL
    ORDER BY client_id
)
SELECT r.id, r.started_at, r.status, r.source, f.failure_reason,
       c.locality AS nombre_ciudad
FROM runs r
LEFT JOIN fallas f ON f.run_id = r.id
LEFT JOIN ciudad c ON c.client_id = r.client_id
"""


def _en_vivo(sql: str) -> pd.DataFrame:
    return redash.consultar_sql(sql, _entero("REDASH_DATA_SOURCE_ID", 4), timeout_seg=180)


def _plan_b() -> pd.DataFrame:
    """Si la lectura en vivo falla, la alerta NO se queda ciega: usa la consulta
    guardada de siempre, refrescada. Avisa con más atraso, pero avisa."""
    print("  >>> No pude leer en vivo. Uso la consulta guardada (con más atraso).")
    return redash.obtener_datos(
        refrescar=_texto("ALERTA_REFRESCAR_REDASH", "1") == "1", timeout_seg=240,
        con_tickets=False)


def datos_para_vigilar() -> tuple[pd.DataFrame, bool]:
    """Paso rápido. Devuelve (datos, ya_tiene_el_detalle)."""
    print("Trayendo las fechas en vivo (paso rápido)…")
    try:
        return _en_vivo(CONSULTA_FECHAS), False
    except Exception as e:
        print(f"  ERROR leyendo en vivo: {type(e).__name__}: {e}")
        return _plan_b(), True


def datos_detallados() -> pd.DataFrame:
    """Paso completo: solo se pide cuando hay un pico que explicar."""
    try:
        return _en_vivo(CONSULTA_DETALLE)
    except Exception as e:
        print(f"  ERROR trayendo el detalle en vivo: {type(e).__name__}: {e}")
        return _plan_b()


def hay_pico(serie_fechas: pd.Series, momento: pd.Timestamp) -> bool:
    """La misma pregunta que hace armar_resumen, pero solo con las fechas."""
    dia, hora = momento.date(), int(momento.hour)
    a = analisis.analizar(serie_fechas, dia, serie_fechas.max().date())
    if not a["hay_base"]:
        return False
    return analisis.es_pico(int(a["conteo"][hora]), float(a["habitual"][hora]),
                            a["previos"][hora])


def atraso_del_dato(serie_fechas: pd.Series) -> dt.timedelta:
    """Cuánto tiempo pasó desde el último autodiagnóstico registrado."""
    ahora = (dt.datetime.now(dt.UTC).replace(tzinfo=None)
             + dt.timedelta(hours=analisis.horas_a_local()))
    return ahora - serie_fechas.max().to_pydatetime()


def posicion_en_racha(picos: set[int], hora: int) -> int:
    """Si el pico viene de horas seguidas, en qué número de hora vamos.

    Se usa solo para titular el aviso ("3ª hora seguida"), que le dice al que lo
    lee si esto acaba de empezar o si ya lleva rato escalando. NO sirve para
    silenciar nada: todas las horas en alerta se avisan."""
    pos = 1
    h = hora - 1
    while h >= 0 and h in picos:
        pos += 1
        h -= 1
    return pos


def clave_hora(momento: pd.Timestamp) -> str:
    """Cómo se identifica una hora en la lista de avisadas."""
    return momento.strftime("%Y-%m-%dT%H")


# NO hay regla que silencie picos seguidos, a propósito. Antes existía —el
# primer aviso y luego uno cada N horas— y fue justo lo que dejó sin avisar el
# pico de las 23:00 del 28-ago-2026: lo contó como "segunda hora seguida" y se
# calló, cuando el aviso de las 22:00 nunca había salido. Si dos horas seguidas
# se disparan, las dos se avisan: en una falla que escala, cada hora es
# información nueva. Lo único que evita repetir es la lista de horas ya
# avisadas, que es otra cosa: eso es no decir dos veces lo mismo.


# --- Estado (memoria de lo ya avisado) ---------------------------------------
# La memoria es "qué horas ya se avisaron", no "hasta dónde revisé". Con la
# segunda forma, perderla hacía que la alerta se callara; con esta, perderla
# solo puede hacer que repita un aviso reciente. Para una alerta, repetir es
# mucho menos grave que callar.
MAXIMO_RECORDADAS = 72  # tres días: de sobra, y el archivo queda diminuto


def estado_leer() -> dict:
    try:
        datos = json.loads(ARCHIVO_ESTADO.read_text(encoding="utf-8"))
        return datos if isinstance(datos, dict) else {}
    except Exception:
        return {}


def avisadas_de(estado: dict) -> set[str]:
    valores = estado.get("avisadas")
    return set(valores) if isinstance(valores, list) else set()


def estado_guardar(avisadas: set[str], cerradas: set[str]) -> None:
    """Guarda las horas ya avisadas y las ya resumidas al cierre."""
    try:
        datos = estado_leer()  # conserva lo demás (p. ej. la vigilancia de frescura)
        datos.update({"avisadas": sorted(avisadas)[-MAXIMO_RECORDADAS:],
                      "cerradas": sorted(cerradas)[-MAXIMO_RECORDADAS:]})
        ARCHIVO_ESTADO.write_text(json.dumps(datos), encoding="utf-8")
    except Exception as e:  # en el peor caso se repite un aviso, no se pierde
        print(f"  (no pude guardar el registro de avisos: {e})")


# --- Frescura de los datos ----------------------------------------------------
# Avisa cuando los datos dejan de llegar, una vez al empezar el problema y otra
# al normalizarse. Umbrales medidos sobre 60 días (dic-2026):
#  - Autodiagnósticos: entre 6 y 22 h el hueco p99 es 22 min (máximo 227). De
#    noche huecos de 2-5 h son normales, así que de noche no se vigila.
#  - Copia de Redmine (silver): entre 7 y 20 h el hueco p99 entre tickets es
#    32 min. Si se atrasa, los casos "en el limbo" se inflan con falsos.
FRESCURA_AUTODX = dt.timedelta(hours=2)
FRESCURA_REDMINE = dt.timedelta(hours=4)
CADA_CUANTO_REDMINE = dt.timedelta(minutes=15)  # la consulta a Redshift no va cada 2 min

PROBLEMAS = {
    "autodx": ("Ningún autodiagnóstico nuevo en {h}",
               "No ha llegado ningún autodiagnóstico desde las {ult} ({h}). En "
               "horario diurno eso no es normal: o el sistema de autodiagnóstico "
               "dejó de funcionar, o la base de datos dejó de recibir los registros. "
               "Mientras dure, la alerta de picos no puede ver nada."),
    "redmine": ("La copia de Redmine lleva {h} sin actualizarse",
                "La copia de los tickets de Redmine (Redshift, equipo de data) no "
                "recibe tickets nuevos desde las {ult} ({h}). Mientras dure, el "
                "chatbot no ve los tickets recientes y cuenta como 'Sin ticket en "
                "Redmine' casos que sí lo tienen."),
}


def _horas_txt(delta: dt.timedelta) -> str:
    m = int(delta.total_seconds() // 60)
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def _problemas_de_frescura(serie: pd.Series, estado: dict) -> dict:
    """Devuelve {problema: hora_del_último_dato} de lo que está atrasado ahora."""
    ahora = _ahora_local()
    encontrados = {}
    ult = serie.max()
    if 6 <= ahora.hour < 22 and ahora - ult.to_pydatetime() > FRESCURA_AUTODX:
        encontrados["autodx"] = ult.to_pydatetime()

    # Redmine: solo cada 15 min y solo de día. Entre revisiones se conserva lo
    # último que se vio, para no "curar" el problema por no haberlo mirado.
    previo = estado.get("frescura", {})
    revisado = previo.get("redmine_revisado")
    toca = (not revisado or ahora - dt.datetime.fromisoformat(revisado) >= CADA_CUANTO_REDMINE)
    if toca and 7 <= ahora.hour < 20:
        try:
            d = redash.consultar_sql(
                "SELECT MAX(issue_created_at) AS ult FROM silver_redmine_public.issues",
                _entero("REDASH_FUENTE_REDMINE", 21), timeout_seg=120)
            ult_tk = (pd.to_datetime(d["ult"].iloc[0], format="ISO8601")
                      + pd.Timedelta(hours=analisis.horas_a_local())).to_pydatetime()
            previo["redmine_ult"] = ult_tk.isoformat()
            previo["redmine_revisado"] = ahora.isoformat()
        except Exception as e:
            print(f"  (no pude revisar la frescura de Redmine: {type(e).__name__}: {e})")
    if previo.get("redmine_ult") and 7 <= ahora.hour < 20:
        ult_tk = dt.datetime.fromisoformat(previo["redmine_ult"])
        if ahora - ult_tk > FRESCURA_REDMINE:
            encontrados["redmine"] = ult_tk
    estado["frescura"] = previo
    return encontrados


def vigilar_frescura(serie: pd.Series, destinos: list[str], args) -> None:
    """Avisa (una vez) cuando un dato se atrasa y cuando se normaliza."""
    estado = estado_leer()
    activos = estado.get("frescura_avisados", {})
    ahora_mal = _problemas_de_frescura(serie, estado)
    ahora = _ahora_local()

    mensajes = []
    for clave, ult in ahora_mal.items():
        if clave in activos:
            continue
        titulo, cuerpo = PROBLEMAS[clave]
        h = _horas_txt(ahora - ult)
        mensajes.append((clave, True, f"⚠️ {titulo.format(h=h)}",
                         cuerpo.format(ult=f"{ult:%d/%m %H:%M}", h=h)))
    for clave in list(activos):
        if clave not in ahora_mal:
            que = {"autodx": "Volvieron a llegar autodiagnósticos",
                   "redmine": "La copia de Redmine volvió a actualizarse"}[clave]
            mensajes.append((clave, False, f"✅ {que}",
                             f"{que}. El problema se avisó el {activos[clave]} y "
                             f"quedó resuelto a las {ahora:%H:%M}."))

    for clave, empieza, asunto_txt, cuerpo in mensajes:
        print(f"\nFRESCURA: {asunto_txt}")
        entregado = args.prueba
        if not args.prueba:
            if hay_chat():
                try:
                    enviar_chat(f"*{asunto_txt}*\n\n{cuerpo}")
                    entregado = True
                except Exception as e:
                    print(f"  ERROR publicando en Chat: {type(e).__name__}: {e}")
            if puede_enviar() and destinos:
                try:
                    html = (f'<div style="font-family:Arial,sans-serif;font-size:14px">'
                            f'<p><b>{asunto_txt}</b></p><p>{cuerpo}</p></div>')
                    enviar(asunto_txt, html, cuerpo, destinos)
                    entregado = True
                except Exception as e:
                    print(f"  ERROR enviando el correo: {type(e).__name__}: {e}")
        if entregado:
            if empieza:
                activos[clave] = f"{ahora:%d/%m %H:%M}"
            else:
                activos.pop(clave, None)

    estado["frescura_avisados"] = activos
    if not args.prueba:
        try:
            ARCHIVO_ESTADO.write_text(json.dumps(estado), encoding="utf-8")
        except Exception as e:
            print(f"  (no pude guardar la vigilancia de frescura: {e})")


# --- Resumen de lo que está pasando ------------------------------------------
def armar_resumen(df: pd.DataFrame, dia: dt.date, hora: int) -> dict | None:
    """Junta todo lo que va en el correo. Devuelve None si esa hora no es un pico."""
    serie = analisis.fechas(df, COL_FECHA)
    con_fecha = serie.dropna()
    dia_max = con_fecha.max().date()

    # ¿Esta hora ya cerró, o es la que está transcurriendo ahora? Importa para
    # el aviso: "lleva 30 casos y va en curso" y "cerró con 30" son cosas muy
    # distintas para quien lo lee.
    ultimo = con_fecha.max()
    en_curso = (dia == ultimo.date() and hora == int(ultimo.hour))

    a = analisis.analizar(con_fecha, dia, dia_max)
    if not a["hay_base"]:
        return None
    base = float(a["habitual"][hora])
    casos = int(a["conteo"][hora])
    if not analisis.es_pico(casos, base, a["previos"][hora]):
        return None

    desde = dia - dt.timedelta(days=analisis.DIAS_BASE)
    perfil = analisis.perfil_de_la_hora(df, serie, dia, hora, desde, COLUMNAS)

    # Las últimas horas, para ver la forma del evento.
    ultimas = []
    for h in range(max(0, hora - 5), hora + 1):
        ultimas.append({
            "hora": h,
            "casos": int(a["conteo"][h]),
            "habitual": float(a["habitual"][h]),
            "pico": h in a["picos"],
        })

    # "El día hasta ahora" se corta en la hora que se está avisando: el correo no
    # puede hablar de horas que, en el momento del aviso, todavía no habían pasado.
    tramo = [h for h in analisis.HORAS if h <= hora]
    dia_total = int(a["conteo"][tramo].sum())
    dia_habitual = float(a["previos"][tramo].sum(axis=1).median())

    return {
        "dia": dia, "hora": hora, "casos": casos, "habitual": base,
        "en_curso": en_curso, "hasta": ultimo,
        "veces": casos / base if base else None,
        "perfil": perfil,
        "cambios": analisis.lo_que_cambio(perfil),
        "dia_total": dia_total, "dia_habitual": dia_habitual,
        "dia_nivel": analisis.nivel(dia_total, dia_habitual),
        "dia_picos": sorted(h for h in a["picos"] if h <= hora),
        "ultimas": ultimas,
        "posicion": posicion_en_racha(a["picos"], hora),
    }


def interpretacion(r: dict) -> str:
    """Una frase que ayude a leer el pico, sin afirmar más de lo que se sabe."""
    porc = {clave: item for clave, item in r["cambios"]}
    causa = porc.get("causa")
    ciudad = porc.get("ciudad")
    canal = porc.get("canal")

    if causa and ciudad:
        return (f"El {causa['pct']:.0f}% de los casos falló por "
                f"«{analisis.en_palabras(causa['valor'])}» y el "
                f"{ciudad['pct']:.0f}% viene de {analisis.bonito(ciudad['valor'])}. "
                f"Un patrón así apunta a un problema localizado en esa zona, no a "
                f"algo general del sistema.")
    if ciudad and not causa:
        return (f"El {ciudad['pct']:.0f}% de los casos viene de "
                f"{analisis.bonito(ciudad['valor'])} (lo habitual a esta hora es "
                f"{ciudad['pct_habitual']:.0f}%), pero los fallos están repartidos "
                f"entre varias causas.")
    if causa and not ciudad:
        return (f"El {causa['pct']:.0f}% de los casos falló por "
                f"«{analisis.en_palabras(causa['valor'])}», y está repartido entre "
                f"varias ciudades: apunta a algo transversal del sistema más que a "
                f"una zona.")
    if canal:
        return (f"El aumento entró sobre todo por "
                f"{analisis.bonito(canal['valor'])} ({canal['pct']:.0f}% de los "
                f"casos), sin una causa ni una ciudad que destaque.")
    return ("El aumento no se concentra en ninguna causa, ciudad ni canal en "
            "particular: parece más demanda que una falla puntual.")


# --- Redacción del correo ----------------------------------------------------
def asunto(r: dict) -> str:
    veces = f"{r['veces']:.0f}×" if r["veces"] and r["veces"] >= 2 else "por encima de"
    donde = ""
    for clave, item in r["cambios"]:
        if clave == "ciudad":
            donde = f" · {analisis.bonito(item['valor'])}"
            break
    # "va en" y no "casos" a secas: la hora todavía corre y la cifra va a subir.
    # Decirlo en el asunto evita que alguien lea el número como el total final.
    cuantos = f"va en {r['casos']}" if r.get("en_curso") else f"{r['casos']} casos"
    if r["posicion"] > 1:
        return (f"🔥 Sigue el pico de autodiagnósticos · {r['hora']:02d}:00 · "
                f"{cuantos} · {r['posicion']}ª hora seguida{donde}")
    return (f"🔥 Pico de autodiagnósticos · {r['hora']:02d}:00 · {cuantos} "
            f"({veces} lo habitual){donde}")


def _fila_cambio(clave: str, items: list[dict], total: int) -> str:
    """Una fila de la tabla 'qué está pasando', resaltando lo que creció."""
    if not items:
        return ""
    it = items[0]
    hab = it["pct_habitual"]
    pct_min = (analisis.PCT_DOMINANTE if clave == "causa" else analisis.PCT_CONCENTRADO)
    casos_min = (analisis.MINIMO_CASOS_CAUSA if clave == "causa"
                 else analisis.MINIMO_CASOS_DIM)
    subio = analisis.crecio(it, pct_min, casos_min)
    valor = (analisis.en_palabras(it["valor"]) if clave == "causa"
             else analisis.bonito(it["valor"]))
    ref = "no aparecía a esta hora" if hab is None else f"habitual {hab:.0f}%"
    color = "#b3261e" if subio else "#3c4043"
    peso = "700" if subio else "400"
    marca = (" &nbsp;<span style='background:#fce8e6;color:#b3261e;font-size:11px;"
             "padding:2px 6px;border-radius:10px'>esto cambió</span>") if subio else ""
    return (
        f"<tr>"
        f"<td style='padding:8px 12px 8px 0;color:#80868b;font-size:12px;"
        f"white-space:nowrap;vertical-align:top'>{ETIQUETAS[clave]}</td>"
        f"<td style='padding:8px 0;color:{color};font-weight:{peso};font-size:14px'>"
        f"{valor}{marca}"
        f"<div style='color:#80868b;font-weight:400;font-size:12px;padding-top:2px'>"
        f"{it['pct']:.0f}% de los casos · {it['casos']} de {total} · {ref}</div>"
        f"</td></tr>"
    )


def cuerpo_html(r: dict) -> str:
    nivel = r["dia_nivel"]
    url = os.environ.get("ALERTA_URL_APP", "").strip()
    veces_txt = veces_en_palabras(r["veces"])

    filas_cambio = "".join(
        _fila_cambio(clave, r["perfil"]["repartos"].get(clave, []), r["casos"])
        for clave in ("causa", "ciudad", "canal"))

    filas_horas = ""
    for u in r["ultimas"]:
        fondo = "#fce8e6" if u["pico"] else "#ffffff"
        marca = "🔥" if u["pico"] else ""
        filas_horas += (
            f"<tr style='background:{fondo}'>"
            f"<td style='padding:6px 10px;font-size:13px;color:#3c4043'>"
            f"{u['hora']:02d}:00</td>"
            f"<td style='padding:6px 10px;font-size:13px;text-align:right;"
            f"font-weight:600;color:#202124'>{u['casos']}</td>"
            f"<td style='padding:6px 10px;font-size:13px;text-align:right;"
            f"color:#80868b'>{u['habitual']:.0f}</td>"
            f"<td style='padding:6px 10px;font-size:13px'>{marca}</td></tr>"
        )

    picos_txt = ", ".join(f"{h:02d}:00" for h in r["dia_picos"])
    boton = ""
    if url:
        boton = (
            f"<tr><td style='padding:24px 0 0'>"
            f"<a href='{url}' style='background:#1a73e8;color:#ffffff;"
            f"text-decoration:none;padding:12px 20px;border-radius:6px;"
            f"font-size:14px;font-weight:600;display:inline-block'>"
            f"Ver el detalle en el termómetro</a></td></tr>")

    # Una hora a medias y una hora cerrada se cuentan distinto: si no se dice,
    # el que lo lee toma la cifra parcial por el total del pico.
    if r.get("en_curso"):
        cabecera_rango = f"{r['hora']:02d}:00, hora en curso"
        bajo_cifra = (f"autodiagnósticos en lo que va de la hora (corte "
                      f"{r['hasta']:%H:%M}) — <b>{veces_txt}</b>, comparado con "
                      f"la hora completa")
        corte_dia = f"{r['hasta']:%H:%M}"
        nota_curso = ("<div style=\"font-size:13px;color:#b06000;"
                      "background:#fef7e0;border-radius:6px;padding:10px 12px;"
                      "margin-top:14px\">⏱️ <b>La hora todavía corre.</b> "
                      "El aviso sale apenas se cruza el umbral, sin esperar a "
                      "que la hora cierre, así que la cifra final será mayor."
                      "</div>")
    else:
        cabecera_rango = f"{r['hora']:02d}:00 a {r['hora']:02d}:59"
        bajo_cifra = f"autodiagnósticos en esa hora — <b>{veces_txt}</b>"
        corte_dia = f"las {r['hora']:02d}:59"
        nota_curso = ""

    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f1f3f4;
             font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background:#f1f3f4;padding:24px 12px">
<tr><td align="center">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0"
         style="max-width:600px;background:#ffffff;border-radius:12px;
                overflow:hidden;box-shadow:0 1px 3px rgba(60,64,67,.2)">

    <tr><td style="background:{nivel['color']};padding:18px 24px">
      <div style="color:#ffffff;font-size:18px;font-weight:700">
        🔥 Pico de autodiagnósticos</div>
      <div style="color:#ffffff;opacity:.9;font-size:13px;padding-top:2px">
        {analisis.fecha_larga(r['dia'])} · {cabecera_rango}
        (hora de Colombia)</div>
    </td></tr>

    <tr><td style="padding:24px 24px 8px">
      <div style="font-size:40px;font-weight:700;color:#202124;line-height:1">
        {r['casos']}</div>
      <div style="font-size:14px;color:#3c4043;padding-top:4px">
        {bajo_cifra}
        <span style="color:#80868b">({r['habitual']:.0f} en un día normal a esa
        hora)</span></div>
      {nota_curso}
      <div style="font-size:14px;color:#3c4043;padding:16px 0 0;line-height:1.5">
        {interpretacion(r)}</div>
    </td></tr>

    <tr><td style="padding:16px 24px 0">
      <div style="font-size:11px;font-weight:700;color:#80868b;
                  letter-spacing:.08em;text-transform:uppercase;
                  border-bottom:1px solid #e8eaed;padding-bottom:8px">
        Qué está pasando</div>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="margin-top:4px">{filas_cambio}</table>
    </td></tr>

    <tr><td style="padding:20px 24px 0">
      <div style="font-size:11px;font-weight:700;color:#80868b;
                  letter-spacing:.08em;text-transform:uppercase;
                  border-bottom:1px solid #e8eaed;padding-bottom:8px">
        Las últimas horas</div>
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="margin-top:6px;border-collapse:collapse">
        <tr>
          <td style="padding:0 10px 6px;font-size:11px;color:#80868b">Hora</td>
          <td style="padding:0 10px 6px;font-size:11px;color:#80868b;
                     text-align:right">Casos</td>
          <td style="padding:0 10px 6px;font-size:11px;color:#80868b;
                     text-align:right">Habitual</td>
          <td style="padding:0 10px 6px"></td>
        </tr>
        {filas_horas}
      </table>
    </td></tr>

    <tr><td style="padding:20px 24px 0">
      <div style="background:#f8f9fa;border-radius:8px;padding:14px 16px">
        <div style="font-size:13px;color:#3c4043">
          <b>El día hasta ahora:</b> {r['dia_total']} autodiagnósticos hasta
          {corte_dia}, cuando un día normal llevaría
          {r['dia_habitual']:.0f}.
          {nivel['icono']} {nivel['etiqueta']}
          ({r['dia_nivel']['desvio'] * 100:+.0f}%).</div>
        <div style="font-size:13px;color:#3c4043;padding-top:6px">
          <b>Horas en alerta hoy:</b> {picos_txt}.</div>
      </div>
    </td></tr>

    {boton}

    <tr><td style="padding:24px 24px 24px">
      <div style="border-top:1px solid #e8eaed;padding-top:14px;font-size:12px;
                  color:#80868b;line-height:1.6">
        Este aviso es automático y <b>solo se envía cuando pasa algo</b>: no hay
        correos periódicos. Se dispara cuando una hora tiene <b>el doble o más</b>
        de los autodiagnósticos que suele tener <i>esa misma hora</i> (mediana de
        los últimos {analisis.DIAS_BASE} días) y además se sale de su rango
        normal. En los últimos 90 días eso habría ocurrido 57 veces, y en 6 de
        cada 10 días no habría llegado ningún correo.
        <br><br>
        Si un evento se alarga, cada hora en alerta se avisa por separado: en una
        falla que escala, cómo va creciendo es parte de la información.
      </div>
    </td></tr>
  </table>
</td></tr></table>
</body></html>"""


def cuerpo_texto(r: dict) -> str:
    """Versión en texto plano, para clientes de correo que no muestran HTML."""
    if r.get("en_curso"):
        rango_txt = f"{r['hora']:02d}:00, hora en curso"
        cifra_txt = (f"{r['casos']} autodiagnosticos en lo que va de la hora "
                     f"(corte {r['hasta']:%H:%M}), cuando en la hora COMPLETA "
                     f"suele haber {r['habitual']:.0f}. La hora todavia corre: "
                     f"la cifra final sera mayor.")
        corte_txt = f"{r['hasta']:%H:%M}"
    else:
        rango_txt = f"{r['hora']:02d}:00 a {r['hora']:02d}:59"
        cifra_txt = (f"{r['casos']} autodiagnosticos en esa hora "
                     f"({r['habitual']:.0f} en un dia normal a esa hora).")
        corte_txt = f"las {r['hora']:02d}:59"

    lineas = [
        f"PICO DE AUTODIAGNOSTICOS",
        f"{analisis.fecha_larga(r['dia'])}, {rango_txt} (hora de Colombia)",
        "",
        cifra_txt,
        "",
        interpretacion(r),
        "",
        "QUE ESTA PASANDO",
    ]
    for clave in ("causa", "ciudad", "canal"):
        items = r["perfil"]["repartos"].get(clave, [])
        if not items:
            continue
        it = items[0]
        valor = (analisis.en_palabras(it["valor"]) if clave == "causa"
                 else analisis.bonito(it["valor"]))
        hab = ("no aparecia a esta hora" if it["pct_habitual"] is None
               else f"habitual {it['pct_habitual']:.0f}%")
        lineas.append(f"  {ETIQUETAS[clave]}: {valor} — {it['pct']:.0f}% "
                      f"de los casos ({hab})")

    lineas += ["", "LAS ULTIMAS HORAS"]
    for u in r["ultimas"]:
        caso_txt = "caso " if u["casos"] == 1 else "casos"
        lineas.append(f"  {u['hora']:02d}:00  {u['casos']:>4} {caso_txt} "
                      f"(habitual {u['habitual']:.0f})"
                      + ("   <-- en alerta" if u["pico"] else ""))

    lineas += [
        "",
        f"El dia hasta ahora: {r['dia_total']} autodiagnosticos hasta "
        f"{corte_txt}, cuando un dia normal llevaria "
        f"{r['dia_habitual']:.0f} ({r['dia_nivel']['desvio'] * 100:+.0f}%).",
        f"Horas en alerta hoy: "
        f"{', '.join(f'{h:02d}:00' for h in r['dia_picos'])}.",
    ]
    url = os.environ.get("ALERTA_URL_APP", "").strip()
    if url:
        lineas += ["", f"Ver el detalle: {url}"]
    lineas += [
        "",
        "-- ",
        "Aviso automatico. Se envia cuando una hora tiene el doble o mas de los "
        "autodiagnosticos que suele tener esa misma hora.",
    ]
    return "\n".join(lineas)


# --- Envío por Google Chat ---------------------------------------------------
# Se agregó después de que Google bloqueara tres veces el envío por Gmail: una
# cuenta personal no se puede usar para envío automático, y no hay configuración
# que lo arregle. Un webhook de Chat es lo contrario: es la vía que Google
# provee justamente para que un programa publique mensajes. No necesita
# credenciales de correo, ni remitente verificado, ni DNS, no puede caer en
# spam, y todo queda dentro del Workspace de la empresa.
def hay_chat() -> bool:
    """Si hay un espacio de Chat configurado. Los webhooks reales de Google son
    https; se acepta http para poder probar contra un servidor local."""
    return _texto("CHAT_WEBHOOK_URL").startswith("http")


def veces_en_palabras(veces: float | None) -> str:
    """«3,8 veces lo habitual». Con coma decimal, y sin el ,0 cuando es redondo."""
    if not veces:
        return "por encima de lo habitual"
    numero = f"{veces:.1f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{numero} veces lo habitual"


def _umbrales(clave: str) -> tuple[float, int]:
    """Cuánto tiene que pesar algo para señalarlo, según la dimensión.
    A una causa se le exige mayoría; a una ciudad o un canal, concentración."""
    if clave == "causa":
        return analisis.PCT_DOMINANTE, analisis.MINIMO_CASOS_CAUSA
    return analisis.PCT_CONCENTRADO, analisis.MINIMO_CASOS_DIM


def mensaje_chat(r: dict) -> str:
    """El aviso en el formato de Google Chat (*negrita*, viñetas, enlaces)."""
    veces = veces_en_palabras(r["veces"])
    cabeza = (f"🔥 *Sigue el pico · {r['posicion']}ª hora seguida*"
              if r["posicion"] > 1 else "🔥 *Pico de autodiagnósticos*")

    if r.get("en_curso"):
        cuando = (f"*{r['hora']:02d}:00, hora en curso* · "
                  f"{analisis.fecha_larga(r['dia'])}")
        cuerpo = (f"*{r['casos']} autodiagnósticos* en lo que va de la hora "
                  f"(corte {r['hasta']:%H:%M}) — {veces}, y eso comparado con "
                  f"la hora COMPLETA ({r['habitual']:.0f} en un día normal). "
                  f"La hora todavía corre, así que la cifra va a subir.")
    else:
        cuando = (f"*{r['hora']:02d}:00 a {r['hora']:02d}:59* · "
                  f"{analisis.fecha_larga(r['dia'])}")
        cuerpo = (f"*{r['casos']} autodiagnósticos* en esa hora — {veces} "
                  f"({r['habitual']:.0f} en un día normal a esa hora).")

    lineas = [
        cabeza,
        cuando,
        "",
        cuerpo,
        "",
        interpretacion(r),
        "",
        "*Qué está pasando*",
    ]
    for clave in ("causa", "ciudad", "canal"):
        items = r["perfil"]["repartos"].get(clave, [])
        if not items:
            continue
        it = items[0]
        valor = (analisis.en_palabras(it["valor"]) if clave == "causa"
                 else analisis.bonito(it["valor"]))
        hab = ("no aparecía a esta hora" if it["pct_habitual"] is None
               else f"habitual {it['pct_habitual']:.0f}%")
        marca = " ⬆️" if analisis.crecio(it, *_umbrales(clave)) else ""
        lineas.append(f"• {ETIQUETAS[clave]}: *{valor}* — {it['pct']:.0f}% "
                      f"de los casos ({hab}){marca}")

    corte = (f"{r['hasta']:%H:%M}" if r.get("en_curso")
             else f"las {r['hora']:02d}:59")
    lineas += [
        "",
        "*El día hasta ahora*",
        f"{r['dia_total']} autodiagnósticos hasta {corte}, cuando "
        f"un día normal llevaría {r['dia_habitual']:.0f} "
        f"({r['dia_nivel']['desvio'] * 100:+.0f}%).",
        f"Horas en alerta hoy: "
        f"{', '.join(f'{h:02d}:00' for h in r['dia_picos'])}.",
    ]
    url = _texto("ALERTA_URL_APP")
    if url:
        lineas += ["", f"<{url}|Ver el detalle en el termómetro>"]
    return "\n".join(lineas)


def enviar_chat(texto: str) -> None:
    """Publica un mensaje en el espacio de Chat. Lanza excepción si falla."""
    r = requests.post(_texto("CHAT_WEBHOOK_URL"), json={"text": texto}, timeout=30)
    r.raise_for_status()


# --- Envío -------------------------------------------------------------------
def enviar(asunto_txt: str, html: str, texto: str, destinos: list[str]) -> None:
    """Manda el correo. Aguanta las tres formas que suele haber en una empresa:
    Gmail/Office con usuario y clave, un relay interno sin clave (SMTP_SIN_LOGIN),
    y un relay interno sin cifrado en el puerto 25 (SMTP_SIN_TLS)."""
    host = _texto("SMTP_HOST", "smtp.gmail.com")
    puerto = _entero("SMTP_PORT", 587)
    usuario = _texto("SMTP_USUARIO")
    clave = _texto("SMTP_CLAVE")
    remitente = _texto("ALERTA_REMITENTE", usuario)
    sin_login = _si("SMTP_SIN_LOGIN")

    msg = EmailMessage()
    msg["Subject"] = asunto_txt
    msg["From"] = f"Termómetro de Autodiagnóstico <{remitente}>"
    msg["To"] = ", ".join(destinos)
    msg.set_content(texto)
    msg.add_alternative(html, subtype="html")

    if puerto == 465:
        with smtplib.SMTP_SSL(host, puerto, timeout=60) as s:
            if not sin_login:
                s.login(usuario, clave)
            s.send_message(msg)
        return

    with smtplib.SMTP(host, puerto, timeout=60) as s:
        if not _si("SMTP_SIN_TLS"):
            s.starttls()
        if not sin_login:
            s.login(usuario, clave)
        s.send_message(msg)


def mensaje_chat_de_prueba() -> str:
    """La versión corta, para comprobar que el webhook del espacio funciona."""
    return "\n".join([
        "✅ *La alerta quedó configurada*",
        "",
        "Si ves este mensaje, el aviso por Chat funciona.",
        "",
        "*Este es el único mensaje que llega sin que esté pasando nada.* De aquí "
        "en adelante solo se publica cuando hay algo que mirar: cuando en una "
        "hora se ejecuten el doble o más de los autodiagnósticos que suele haber "
        f"a esa misma hora (mediana de los últimos {analisis.DIAS_BASE} días) y "
        "además se salga de su rango normal.",
        "",
        "Para dar una idea de cada cuánto: mirando los últimos 90 días habrían "
        "salido 57 avisos, y en 6 de cada 10 días no habría llegado ninguno.",
        "",
        "Cada aviso trae cuántos fueron, qué falla predominó, *en qué ciudad* se "
        "concentró y por qué canal entraron.",
        "",
        "Si un evento se alarga, cada hora en alerta se avisa por separado: en "
        "una falla que escala, cómo va creciendo es parte de la información.",
    ])


def correo_de_prueba() -> tuple[str, str, str]:
    """Un correo corto para comprobar que las credenciales quedaron bien.

    Existe porque, si no, la única forma de saber si el envío funciona es esperar
    a que haya un pico de verdad, y eso puede tardar días."""
    asunto_txt = "✅ Prueba de la alerta de autodiagnósticos"
    texto = (
        "Prueba de configuracion\n\n"
        "Si estas leyendo esto, el envio de la alerta quedo funcionando.\n\n"
        "ESTE ES EL UNICO CORREO QUE LLEGA SIN QUE ESTE PASANDO NADA. No hay "
        "envios periodicos ni resumenes diarios: de aqui en adelante solo llega "
        "correo cuando hay algo que mirar.\n\n"
        "Que lo dispara: que en una hora se ejecuten el doble o mas de los "
        "autodiagnosticos que suele haber a esa misma hora (mediana de los "
        f"ultimos {analisis.DIAS_BASE} dias) y que ademas se salga de su rango "
        "normal.\n\n"
        "Para dar una idea de cada cuanto: mirando los ultimos 90 dias, habrian "
        "salido 57 avisos, y en 6 de cada 10 dias no habria llegado ninguno.\n\n"
        "Cada aviso trae cuantos fueron, que falla predomino, en que ciudad se "
        "concentro y por que canal entraron.\n\n"
        "Si un pico se alarga varias horas, cada hora en alerta se avisa por "
        "separado: en una falla que escala, como crece hora a hora es parte "
        "de la informacion.\n\n"
        "-- \nEste es un correo de prueba: no hay ningun pico en curso."
    )
    html = f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px 12px;background:#f1f3f4;
             font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr><td align="center">
  <table role="presentation" width="600" cellpadding="0" cellspacing="0"
         style="max-width:600px;background:#ffffff;border-radius:12px;overflow:hidden">
    <tr><td style="background:#0ca30c;padding:18px 24px;color:#ffffff;
                   font-size:18px;font-weight:700">
      ✅ La alerta quedó configurada</td></tr>
    <tr><td style="padding:24px;font-size:14px;color:#3c4043;line-height:1.6">
      <p style="margin:0 0 14px">Si estás leyendo esto, el envío funciona.</p>
      <p style="margin:0 0 16px;background:#e6f4ea;border-radius:8px;
                padding:12px 14px"><b>Este es el único correo que llega sin que
      esté pasando nada.</b> No hay envíos periódicos ni resúmenes diarios: de
      aquí en adelante solo llega correo cuando hay algo que mirar.</p>
      <p style="margin:0 0 14px"><b>Qué lo dispara:</b> que en una hora se
      ejecuten <b>el doble o más</b> de los autodiagnósticos que suele haber a esa
      misma hora (mediana de los últimos {analisis.DIAS_BASE} días) y que además
      se salga de su rango normal.</p>
      <p style="margin:0 0 14px"><b>Cada cuánto, en la práctica:</b> mirando los
      últimos 90 días, habrían salido 57 avisos — y en <b>6 de cada 10 días no
      habría llegado ninguno</b>.</p>
      <p style="margin:0 0 14px">Cada aviso trae cuántos fueron, qué falla
      predominó, <b>en qué ciudad</b> se concentró y por qué canal entraron.</p>
      <p style="margin:0">Si un evento se alarga, cada hora en alerta se avisa
      por separado: en una falla que escala, cómo va creciendo es parte de la
      información.</p>
    </td></tr>
    <tr><td style="padding:0 24px 24px">
      <div style="border-top:1px solid #e8eaed;padding-top:14px;font-size:12px;
                  color:#80868b">
        Este es un correo de prueba: no hay ningún pico en curso.</div>
    </td></tr>
  </table>
</td></tr></table></body></html>"""
    return asunto_txt, html, texto


# --- Programa ----------------------------------------------------------------
# --- Cierre de una hora que tuvo pico ---------------------------------------
# Regla de mensajes: una hora con pico se avisa UNA vez, cuando se detecta. Al
# terminar esa hora sale UN resumen de cómo cerró. Nada más sobre esa hora.
MARGEN_CIERRE = dt.timedelta(minutes=3)   # los últimos registros llegan tarde


def _ahora_local() -> dt.datetime:
    return (dt.datetime.now(dt.UTC).replace(tzinfo=None)
            + dt.timedelta(hours=analisis.horas_a_local()))


def cerradas_de(estado: dict) -> set[str]:
    valores = estado.get("cerradas")
    return set(valores) if isinstance(valores, list) else set()


def horas_por_cerrar(avisadas: set[str], cerradas: set[str]) -> list[pd.Timestamp]:
    """Horas avisadas que ya terminaron y aún no tienen su resumen (últimas 24 h)."""
    ahora = _ahora_local()
    salida = []
    for clave in sorted(avisadas - cerradas):
        try:
            momento = pd.Timestamp(dt.datetime.strptime(clave, "%Y-%m-%dT%H"))
        except ValueError:
            continue
        fin = momento + pd.Timedelta(hours=1)
        if fin + MARGEN_CIERRE <= ahora and ahora - fin <= dt.timedelta(hours=24):
            salida.append(momento)
    return salida


def avisar_cierre(serie_fechas: pd.Series, momento: pd.Timestamp,
                  destinos: list[str], args) -> bool:
    """Resume cómo terminó una hora con pico. True si salió (o modo prueba)."""
    dia, hora = momento.date(), int(momento.hour)
    a = analisis.analizar(serie_fechas, dia, serie_fechas.max().date())
    casos = int(a["conteo"][hora])
    hab = float(a["habitual"][hora]) if a["hay_base"] else None
    veces = veces_en_palabras(casos / hab if hab else None)
    hab_txt = (f"{hab:.0f} en un día normal a esa hora" if hab is not None
               else "sin referencia")
    rango = f"{hora:02d}:00 a {hora:02d}:59"
    fecha = analisis.fecha_larga(dia)
    print(f"Cierre de {dia} {hora:02d}:00 -> {casos} casos ({veces})")

    asunto_txt = (f"📊 Cierre del pico · {hora:02d}:00 · {casos} autodiagnósticos "
                  f"en la hora")
    url = _texto("ALERTA_URL_APP")
    lineas = [
        f"📊 *Cierre de la hora · {rango}* · {fecha}",
        "",
        f"La hora terminó con *{casos} autodiagnósticos* — {veces} ({hab_txt}).",
        "",
        "El pico se avisó cuando ocurrió; este es el total final de esa hora.",
    ]
    if url:
        lineas += ["", f"<{url}|Ver el detalle en el termómetro>"]
    chat = "\n".join(lineas)
    texto = (f"CIERRE DE LA HORA {rango} ({fecha}, hora de Colombia)\n\n"
             f"La hora termino con {casos} autodiagnosticos: {veces} ({hab_txt}).\n"
             "El pico se aviso cuando ocurrio; este es el total final de esa hora.\n"
             + (f"\nDetalle: {url}\n" if url else ""))
    boton = (f'<p style="margin:20px 0 0"><a href="{url}" style="background:#1a73e8;'
             'color:#fff;text-decoration:none;padding:10px 18px;border-radius:6px;'
             'font-weight:600">Ver el detalle en el termómetro</a></p>') if url else ""
    html = (
        '<!doctype html><html lang="es"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;padding:24px 12px;background:#f1f3f4;'
        "font-family:-apple-system,'Segoe UI',Roboto,Arial,sans-serif\">"
        '<div style="max-width:560px;margin:0 auto;background:#fff;'
        'border-radius:12px;padding:24px">'
        f'<div style="font-size:13px;color:#5f6368">Cierre de la hora · {rango} · {fecha}</div>'
        f'<div style="font-size:36px;font-weight:700;color:#202124;margin-top:8px">{casos}</div>'
        f'<div style="font-size:14px;color:#3c4043">autodiagnósticos en la hora — <b>{veces}</b> '
        f'<span style="color:#80868b">({hab_txt})</span></div>'
        '<p style="font-size:13px;color:#5f6368;margin:16px 0 0">El pico se avisó cuando '
        'ocurrió; este es el total final de esa hora.</p>'
        f'{boton}</div></body></html>')

    if args.prueba:
        print("  (modo prueba: no se envía)\n" + chat)
        return True
    entregado = False
    if hay_chat():
        try:
            enviar_chat(chat)
            entregado = True
            print("  Cierre publicado en Google Chat.")
        except Exception as e:
            print(f"  ERROR publicando el cierre en Chat: {type(e).__name__}: {e}")
    if puede_enviar() and destinos:
        try:
            enviar(asunto_txt, html, texto, destinos)
            entregado = True
            print(f"  Cierre enviado por correo a {len(destinos)} personas.")
        except Exception as e:
            print(f"  ERROR enviando el cierre por correo: {type(e).__name__}: {e}")
    return entregado


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="Avisa por correo si los autodiagnósticos se disparan en una hora.")
    p.add_argument("--prueba", action="store_true",
                   help="no envía nada; escribe el correo en un archivo HTML")
    p.add_argument("--dia", help="revisar un día concreto (AAAA-MM-DD)")
    p.add_argument("--hora", type=int, help="revisar una hora concreta (0-23)")
    p.add_argument("--ignorar-estado", action="store_true",
                   help="avisar aunque esa hora ya se hubiera avisado")
    p.add_argument("--solo-a", metavar="CORREOS",
                   help="enviar solo a estos correos (separados por coma), en vez "
                        "de a toda la lista. Para probar sin molestar al equipo.")
    p.add_argument("--probar-envio", action="store_true",
                   help="manda un correo corto de prueba para comprobar que las "
                        "credenciales funcionan, sin revisar si hay pico")
    args = p.parse_args(argv)

    diagnostico()

    destinos = ([c.strip() for c in args.solo_a.replace(";", ",").split(",")
                 if c.strip()] if args.solo_a else destinatarios())

    if args.probar_envio:
        # Prueba TODOS los canales configurados, no solo el correo: si no, no
        # habría forma de comprobar el webhook de Chat sin esperar un pico real.
        resultados: dict[str, bool] = {}

        if hay_chat():
            try:
                enviar_chat(mensaje_chat_de_prueba())
                resultados["Chat"] = True
                print("Mensaje de prueba publicado en el espacio de Google Chat.")
            except Exception as e:
                resultados["Chat"] = False
                print(f"ERROR publicando en Google Chat: {type(e).__name__}: {e}")
                print("Revisa que CHAT_WEBHOOK_URL sea la URL completa que dio "
                      "Google, sin recortar.")

        if puede_enviar() and hay_destinatarios(destinos):
            asunto_txt, html, texto = correo_de_prueba()
            try:
                enviar(asunto_txt, html, texto, destinos)
                resultados["correo"] = True
                print(f"Correo de prueba enviado a: {', '.join(destinos)}")
            except Exception as e:
                resultados["correo"] = False
                print(f"ERROR enviando el correo de prueba: "
                      f"{type(e).__name__}: {e}")
                print("Las causas más comunes, en orden:")
                print("  1. La cuenta no permite envío automático. Una cuenta "
                      "personal de Gmail NO sirve para esto.")
                print("  2. La clave no es una contraseña de aplicación.")
                print("  3. El servidor y el puerto no son los del proveedor.")
                print("  4. SMTP_USUARIO no es el usuario que dio el proveedor.")
        elif puede_enviar():
            resultados["correo"] = False

        if not resultados:
            print("No hay ningún canal configurado: ni Chat (CHAT_WEBHOOK_URL) "
                  "ni correo (SMTP_USUARIO y SMTP_CLAVE).")
            return 1
        return 0 if any(resultados.values()) else 1

    forzado = bool(args.dia or args.hora is not None)
    if forzado:
        # Reproducir una hora concreta puede ser de hace meses, y eso solo lo
        # tiene la consulta guardada (todo el histórico). Basta su caché.
        print("Trayendo el histórico de Redash (resultado en caché)…")
        df, completo = redash.obtener_datos(refrescar=False, timeout_seg=240, con_tickets=False), True
    else:
        df, completo = datos_para_vigilar()
    serie = analisis.fechas_validas(df, COL_FECHA)
    if serie.empty:
        print("No hay datos con fecha. No hay nada que revisar.")
        return 0

    atraso = atraso_del_dato(serie)
    print(f"Último autodiagnóstico registrado: {serie.max():%Y-%m-%d %H:%M} "
          f"(hace {atraso})")

    if not forzado and completo is False:
        # Solo con la lectura en vivo: con el plan B el atraso sería del propio
        # plan B, no de los datos.
        vigilar_frescura(serie, destinos, args)

    estado = {} if args.ignorar_estado else estado_leer()
    avisadas = avisadas_de(estado)
    cerradas = cerradas_de(estado)
    guardar = not forzado and not args.prueba

    if forzado:
        dia = (dt.date.fromisoformat(args.dia) if args.dia else serie.max().date())
        hora = args.hora if args.hora is not None else int(serie.max().hour)
        aRevisar = [pd.Timestamp(dia) + pd.Timedelta(hours=hora)]
    else:
        tope = _entero("ALERTA_MAX_ATRASO_HORAS", 6)
        if atraso > dt.timedelta(hours=tope):
            print(f"El dato viene con más de {tope} horas de atraso: no aviso, "
                  f"porque sería una alerta sobre algo ya pasado.")
            return 0
        aRevisar = horas_a_revisar(serie)

    if not aRevisar:
        print("No hay horas completas por revisar.")
        return 0

    print("Horas por revisar: "
          + ", ".join(t.strftime("%d/%m %H:00") for t in aRevisar))
    if avisadas:
        print(f"Ya avisadas antes: {len(avisadas)} horas en memoria")

    if not forzado:
        for momento in horas_por_cerrar(avisadas, cerradas):
            print()
            if avisar_cierre(serie, momento, destinos, args):
                cerradas.add(clave_hora(momento))

    if not completo:
        # El paso rápido solo trae fechas: alcanza para saber si hay pico, no
        # para explicarlo. El detalle (causa, ciudad, canal) se pide únicamente
        # cuando hace falta, para no cargar la base de producción en cada corrida.
        pendientes = [m for m in aRevisar
                      if (args.ignorar_estado or clave_hora(m) not in avisadas)
                      and hay_pico(serie, m)]
        if not pendientes:
            print("\nNingún pico nuevo en la ventana. No hay nada que avisar.")
            if guardar:
                estado_guardar(avisadas, cerradas)
            return 0
        print("\nPico en: " + ", ".join(m.strftime("%d/%m %H:00") for m in pendientes)
              + ". Trayendo el detalle para explicarlo…")
        df = datos_detallados()
        aRevisar = pendientes

    hubo_fallo = False
    for momento in aRevisar:
        print()
        resultado = revisar_hora(df, momento, destinos, args, avisadas)
        if resultado == "avisado":
            avisadas.add(clave_hora(momento))
        elif resultado == "fallo":
            # No se marca como avisada: la próxima corrida lo reintenta, porque
            # la hora sigue dentro de la ventana que se repasa completa.
            hubo_fallo = True

    if guardar:
        estado_guardar(avisadas, cerradas)

    return 1 if hubo_fallo else 0


def revisar_hora(df: pd.DataFrame, momento: pd.Timestamp,
                 destinos: list[str], args, avisadas: set[str]) -> str:
    """Revisa UNA hora y avisa si hace falta.

    Devuelve "normal" si no había nada que avisar o no tocaba, "avisado" si el
    aviso salió por algún canal, y "fallo" si había que avisar y ningún canal
    pudo entregarlo."""
    dia, hora = momento.date(), int(momento.hour)
    print(f"Revisando {dia} a las {hora:02d}:00…")

    if clave_hora(momento) in avisadas and not args.ignorar_estado:
        print("  Ya se avisó esta hora antes. No repito.")
        return "normal"

    r = armar_resumen(df, dia, hora)
    if r is None:
        print("  Dentro de lo normal. No hay nada que avisar.")
        return "normal"

    curso = (f" [hora EN CURSO, corte {r['hasta']:%H:%M}]"
             if r.get("en_curso") else "")
    print(f"  PICO: {r['casos']} casos vs {r['habitual']:.0f} habituales "
          f"({r['veces']:.1f}×){curso}")

    asunto_txt = asunto(r)
    html = cuerpo_html(r)
    texto = cuerpo_texto(r)

    if args.prueba:
        ARCHIVO_PRUEBA.write_text(html, encoding="utf-8")
        print("\n--- MODO PRUEBA: no se envió ni publicó nada ---")
        print(f"Asunto: {asunto_txt}")
        print(f"Iría a: {', '.join(destinos) or '(sin destinatarios)'}")
        print(f"Vista previa del correo: {ARCHIVO_PRUEBA}")
        print("\n" + texto)
        print("\n--- Y así se vería en Google Chat ---\n")
        print(mensaje_chat(r))
        return "normal"

    # --- Avisar por todos los canales configurados ---
    # Los canales son independientes a propósito: si uno se cae, el otro sigue
    # avisando. Basta con que UNO entregue para que el equipo se haya enterado,
    # que es lo único que de verdad importa.
    resultados: dict[str, bool] = {}

    if hay_chat():
        try:
            enviar_chat(mensaje_chat(r))
            resultados["Chat"] = True
            print("Publicado en el espacio de Google Chat.")
        except Exception as e:
            resultados["Chat"] = False
            print(f"ERROR publicando en Google Chat: {type(e).__name__}: {e}")

    if puede_enviar():
        if not hay_destinatarios(destinos):
            resultados["correo"] = False
        else:
            try:
                enviar(asunto_txt, html, texto, destinos)
                resultados["correo"] = True
                print(f"Correo enviado a {len(destinos)} personas: "
                      f"{', '.join(destinos)}")
            except Exception as e:
                resultados["correo"] = False
                print(f"ERROR enviando el correo: {type(e).__name__}: {e}")
                print("Causas más comunes: la clave no es una contraseña de "
                      "aplicación, la cuenta no permite envío automático, o el "
                      "servidor y el puerto no corresponden al proveedor.")

    if not resultados:
        print("\nHay un pico, pero NO hay ningún canal configurado: ni Chat "
              "(CHAT_WEBHOOK_URL) ni correo (SMTP_USUARIO y SMTP_CLAVE).")
        print(f"Asunto que se habría enviado: {asunto_txt}")
        return "fallo"

    entregaron = [c for c, ok in resultados.items() if ok]
    fallaron = [c for c, ok in resultados.items() if not ok]

    if entregaron:
        if fallaron:
            # El aviso llegó, así que la corrida NO falla: fallarla cada hora
            # convertiría la notificación de GitHub en ruido. Pero el canal roto
            # queda dicho en el registro.
            print(f"\nAVISO: el pico se avisó por {', '.join(entregaron)}, pero "
                  f"{', '.join(fallaron)} falló. Conviene revisar ese canal.")
        # "avisado" y no 0: con 0 la hora nunca quedaba marcada, y con el
        # disparador cada 2 minutos el mismo pico se avisaba en cada corrida
        # (5-nov-2026: decenas de mensajes repetidos en Chat y correo).
        return "avisado"

    # Ningún canal entregó: se grita con todas las letras, porque la corrida
    # falla y GitHub le escribe al dueño del repositorio. Quien lea ese aviso
    # tiene que entender de inmediato que se perdió una alerta real.
    print()
    print("=" * 70)
    print(f"OJO: EL PICO DE LAS {hora:02d}:00 NO SE AVISÓ A NADIE.")
    print(f"     {r['casos']} autodiagnósticos contra {r['habitual']:.0f} "
          f"habituales. Nadie del equipo lo sabe.")
    print(f"     Canales que fallaron: {', '.join(fallaron)}.")
    print("     Revísalos y, si hace falta, avisa a mano mientras se arregla.")
    print("=" * 70)
    return "fallo"


if __name__ == "__main__":
    sys.exit(main())
