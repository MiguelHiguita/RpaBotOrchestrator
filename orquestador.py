import os
import sys
import json
import time
import shutil
import getpass
import logging
import platform
import subprocess
from pathlib import Path
from datetime import datetime, timedelta

# ---CONFIGURACIONES---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

LOGGER_NAME = "Orquestador bots"
ORDER_MIN_AGE_SECONDS = 10          # espera a que la orden termine de escribirse antes de leerla
INVALID_ORDER_GRACE_SECONDS = 120   # una orden que siga sin poder leerse pasado este tiempo se rechaza
ORDER_MAX_AGE_HOURS = 12            # una orden más vieja que esto (o de un día anterior) se rechaza como vencida
DUPLICATE_WINDOW_HOURS = 12         # una orden idéntica a otra ya ejecutada en este lapso se rechaza (salvo "repetir": true)
STALE_LOCK_MARGIN_MINUTES = 30      # margen sobre el timeout más largo antes de considerar abandonado un lock de otro equipo
FILE_RETRIES = 5                    # reintentos al mover o escribir archivos en la carpeta de red

# ---RUTAS-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

BASE_FOLDER_PATH = Path(__file__).resolve().parent
CONFIG_FILE_PATH = BASE_FOLDER_PATH / "orquestador_config.json"
ORDERS_FOLDER_PATH = BASE_FOLDER_PATH / "ordenes"
RUNNING_FOLDER_PATH = ORDERS_FOLDER_PATH / "en_curso"
PROCESSED_FOLDER_PATH = ORDERS_FOLDER_PATH / "procesadas"
LOGS_FOLDER_PATH = BASE_FOLDER_PATH / "logs"
LOCK_FILE_PATH = BASE_FOLDER_PATH / "orquestador.lock"
PAUSE_FILE_PATH = BASE_FOLDER_PATH / "PAUSADO"
LOCAL_DATA_PATH = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "BotOrchestrator" / "orquestador"

# ---CLASES/FUNCIONES--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

class OrderError(Exception):
    '''
    Orden inválida: acción o parámetro no permitido, formato incorrecto, vencida, duplicada, etc. La orden se rechaza
    sin ejecutar nada.
    '''

def init_logger():
    '''
    Log mensual del orquestador en la carpeta logs (una línea por evento, formato similar al de los bots). Si la carpeta
    de red no está disponible, escribe en un log local de respaldo.
    '''
    log = logging.getLogger(LOGGER_NAME)
    log.setLevel(logging.INFO)
    if log.handlers:
        return log
    file_name = f"orquestador_{datetime.now().strftime('%Y_%m')}.log"
    try:
        LOGS_FOLDER_PATH.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOGS_FOLDER_PATH / file_name, encoding="utf-8")
    except OSError:
        LOCAL_DATA_PATH.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(LOCAL_DATA_PATH / file_name, encoding="utf-8")
    handler.setFormatter(logging.Formatter(f"%(asctime)s | %(levelname)-8s | USER = {getpass.getuser()} | EQUIPO = {platform.node()} | FUNC = %(funcName)s | MSG = %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    return log

def validate_config(data):
    '''
    Valida la estructura de orquestador_config.json para que un error de escritura no se descubra a mitad de una orden.
    '''
    def is_str_list(value):
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    if not isinstance(data, dict):
        raise ValueError("La configuración debe ser un objeto JSON.")
    if not is_str_list(data.get("equipos_autorizados", [])):
        raise ValueError("'equipos_autorizados' debe ser una lista de nombres de equipo.")
    if not isinstance(data.get("python", ""), str):
        raise ValueError("'python' debe ser un texto (vacío para usar el Python del orquestador).")
    if not isinstance(data.get("acciones"), dict) or not data["acciones"]:
        raise ValueError("La configuración no tiene acciones definidas.")
    for action_name, action in data["acciones"].items():
        if not isinstance(action, dict) or not isinstance(action.get("pasos"), list) or not action["pasos"]:
            raise ValueError(f"La acción '{action_name}' debe tener una lista 'pasos' con al menos un paso.")
        for step in action["pasos"]:
            if not isinstance(step, dict) or not isinstance(step.get("script"), str) or not step["script"]:
                raise ValueError(f"La acción '{action_name}' tiene un paso sin 'script'.")
            timeout = step.get("timeout_minutos", 60)
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
                raise ValueError(f"La acción '{action_name}' tiene un 'timeout_minutos' inválido: {timeout!r}.")
            for key in ("argumentos_fijos", "parametros_permitidos", "parametros_fecha"):
                if not is_str_list(step.get(key, [])):
                    raise ValueError(f"En la acción '{action_name}', '{key}' debe ser una lista de textos.")
            defaults = step.get("fechas_por_defecto", {})
            if not isinstance(defaults, dict) or any(rule not in ("creacion", "inicio_mes_creacion") for rule in defaults.values()):
                raise ValueError(f"En la acción '{action_name}', 'fechas_por_defecto' solo admite 'creacion' o 'inicio_mes_creacion'.")
            if any(name not in step.get("parametros_fecha", []) for name in defaults):
                raise ValueError(f"En la acción '{action_name}', cada fecha de 'fechas_por_defecto' debe estar en 'parametros_fecha'.")

def load_config():
    '''
    Lee y valida orquestador_config.json: equipos autorizados, intérprete de Python y acciones permitidas con sus pasos.
    '''
    with open(CONFIG_FILE_PATH, encoding="utf-8-sig") as file:
        data = json.load(file)
    validate_config(data)
    return data

def max_timeout_minutes(config):
    return max(step.get("timeout_minutos", 60) for action in config["acciones"].values() for step in action["pasos"])

def process_alive(pid, started_at=None):
    '''
    True si el proceso `pid` de este PC sigue vivo (y no es otro proceso que reutilizó el mismo PID después de
    `started_at`). Ante cualquier duda retorna True, para no liberar un lock que sí está en uso.
    '''
    import ctypes
    from ctypes import wintypes
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != 259:
                return False
            times = [wintypes.FILETIME() for _ in range(4)]
            if started_at and kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
                created = ((times[0].dwHighDateTime << 32) + times[0].dwLowDateTime) / 1e7 - 11644473600
                if created > float(started_at) + 5:
                    return False
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True

def system_boot_time():
    '''
    Hora (epoch) en que arrancó Windows. Un lock creado antes del último arranque está abandonado con seguridad.
    '''
    try:
        import ctypes
        ctypes.windll.kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        return time.time() - ctypes.windll.kernel32.GetTickCount64() / 1000
    except Exception:
        return None

def read_lock():
    try:
        return LOCK_FILE_PATH.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None

def lock_is_stale(text, config):
    '''
    Un lock de este equipo está abandonado si se creó antes del último arranque de Windows o su proceso ya no existe
    (apagón, reinicio, cierre forzado). Uno de otro equipo, si es más viejo que el timeout más largo + margen.
    '''
    try:
        holder = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        holder = {}
    if holder.get("equipo") == platform.node():
        boot_time = system_boot_time()
        started_at = holder.get("inicio_ts")
        if boot_time and (not isinstance(started_at, (int, float)) or started_at < boot_time):
            return True
        if holder.get("pid"):
            return not process_alive(holder["pid"], started_at)
    try:
        age_minutes = (time.time() - LOCK_FILE_PATH.stat().st_mtime) / 60
    except FileNotFoundError:
        return False
    return age_minutes >= max_timeout_minutes(config) + STALE_LOCK_MARGIN_MINUTES

def acquire_lock(config):
    '''
    Crea el lock de forma atómica para que nunca corran dos ejecuciones a la vez (orquestador o bots lanzados a mano, en
    este u otro equipo). Un lock abandonado se aparta (renombrándolo) y solo se descarta si sigue siendo el mismo que se
    evaluó, para no borrar el de otra ejecución que lo haya tomado justo en ese momento.
    '''
    info = {"equipo": platform.node(), "usuario": getpass.getuser(), "pid": os.getpid(), "inicio": datetime.now().isoformat(timespec="seconds"), "inicio_ts": time.time(), "origen": "orquestador"}
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(info, file)
            return True
        except FileExistsError:
            text = read_lock()
            if text is None:
                continue
            if not lock_is_stale(text, config):
                return False
            aside_path = LOCK_FILE_PATH.with_name(f"orquestador.lock.abandonado_{os.getpid()}")
            try:
                os.replace(LOCK_FILE_PATH, aside_path)
            except FileNotFoundError:
                continue
            if aside_path.read_text(encoding="utf-8-sig") != text:
                try:
                    os.rename(aside_path, LOCK_FILE_PATH)
                except OSError:
                    logger.error(f"Se apartó por error un lock activo y no fue posible restaurarlo: {aside_path}")
                return False
            logger.warning(f"Lock abandonado descartado: {text}")
            aside_path.unlink(missing_ok=True)
    return False

def release_lock():
    '''
    Elimina el lock solo si es el de esta ejecución.
    '''
    try:
        text = read_lock()
        if text is not None and json.loads(text).get("pid") == os.getpid():
            LOCK_FILE_PATH.unlink(missing_ok=True)
    except Exception as e:
        logger.error(f"No fue posible eliminar el lock {LOCK_FILE_PATH}: {e}")

def with_retries(action, description):
    '''
    Ejecuta una operación de archivos sobre la carpeta de red reintentando ante fallas momentáneas (archivo abierto por
    otro proceso, microcorte de red). Lanza el último error si no lo logra.
    '''
    for attempt in range(1, FILE_RETRIES + 1):
        try:
            return action()
        except OSError as e:
            if attempt == FILE_RETRIES:
                raise
            logger.warning(f"No fue posible {description} (intento {attempt} de {FILE_RETRIES}): {e}")
            time.sleep(2 ** (attempt - 1))

def write_json(path, data):
    '''
    Escribe el JSON en un archivo temporal y luego lo reemplaza, para no dejar nunca un archivo a medio escribir.
    '''
    temp_path = path.with_name(path.name + ".tmp")
    def write():
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        os.replace(temp_path, path)
    with_retries(write, f"escribir {path.name}")

def prevent_sleep(active):
    '''
    Evita que el equipo se suspenda mientras corre una orden (y lo vuelve a permitir al terminar).
    '''
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x00000001 if active else 0))
    except Exception:
        pass

def pending_orders():
    '''
    Órdenes pendientes (*.json en la carpeta ordenes), de la más antigua a la más reciente.
    '''
    orders = []
    for path in ORDERS_FOLDER_PATH.glob("*.json"):
        try:
            if path.is_file():
                orders.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return [path for _, path in sorted(orders)]

def read_order(path):
    '''
    Lee la orden (UTF-8 con o sin BOM, o UTF-16). Retorna None si aún se está escribiendo (muy reciente o JSON incompleto
    dentro del tiempo de gracia).
    '''
    age = time.time() - path.stat().st_mtime
    if age < ORDER_MIN_AGE_SECONDS:
        return None
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
        return json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        if age < INVALID_ORDER_GRACE_SECONDS:
            return None
        raise OrderError(f"El archivo no es un JSON válido: {e}")

def order_created_at(order, path_mtime):
    '''
    Fecha de creación de la orden: el campo "creada" (AAAA-MM-DDTHH:MM:SS) o, si no viene, la fecha del archivo.
    '''
    created = order.get("creada")
    if created is None:
        return datetime.fromtimestamp(path_mtime)
    try:
        if not isinstance(created, str):
            raise ValueError
        value = datetime.fromisoformat(created)
    except ValueError:
        raise OrderError("'creada' debe tener formato AAAA-MM-DDTHH:MM:SS.")
    if value.tzinfo is not None:
        value = value.astimezone().replace(tzinfo=None)
    if value > datetime.now() + timedelta(minutes=5):
        raise OrderError(f"'creada' está en el futuro ({value.strftime('%d/%m/%Y %I:%M %p')}).")
    return value

def order_key(order):
    return json.dumps({"accion": order.get("accion"), "parametros": order.get("parametros") or {}}, sort_keys=True, ensure_ascii=False)

def check_expired_or_duplicate(order, created):
    '''
    Rechaza órdenes vencidas (más viejas que ORDER_MAX_AGE_HOURS o que no alcanzaron a correr el mismo día en que se
    crearon, para que todos los pasos usen el mismo día) y órdenes idénticas (misma acción y parámetros) a otra ya
    ejecutada en las últimas DUPLICATE_WINDOW_HOURS horas, salvo que la orden traiga "repetir": true.
    '''
    age_hours = (datetime.now() - created).total_seconds() / 3600
    if age_hours > ORDER_MAX_AGE_HOURS or datetime.now().date() != created.date():
        raise OrderError(f"Orden vencida: se creó el {created.strftime('%d/%m/%Y %I:%M %p')} (hace {age_hours:.1f} h); las órdenes deben ejecutarse el mismo día en que se crean y dentro de {ORDER_MAX_AGE_HOURS} h.")
    if order.get("repetir") is True:
        return
    key = order_key(order)
    limit = time.time() - DUPLICATE_WINDOW_HOURS * 3600
    for result_path in PROCESSED_FOLDER_PATH.glob("*.resultado.json"):
        try:
            if result_path.stat().st_mtime < limit:
                continue
            previous = json.loads(result_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if previous.get("resultado") in ("EXITOSA", "FALLIDA", "INTERRUMPIDA") and isinstance(previous.get("contenido"), dict) and order_key(previous["contenido"]) == key:
            raise OrderError(f"Orden duplicada: una idéntica ya se ejecutó ({previous.get('orden')}, {previous['resultado']}, inicio {previous.get('inicio')}). Para ejecutarla de nuevo, enviarla con \"repetir\": true.")

def build_commands(order, config, created):
    '''
    Valida la orden contra la configuración y arma los comandos de cada paso. Nunca usa rutas ni texto libre de la
    orden: solo el nombre de la acción, parámetros booleanos declarados en "parametros_permitidos" y fechas
    (dd/mm/aaaa) declaradas en "parametros_fecha". Si la orden no trae ninguna fecha, se fijan las de "fechas_por_defecto"
    a partir de la fecha de creación de la orden (no la de ejecución).
    '''
    if not isinstance(order, dict):
        raise OrderError("La orden debe ser un objeto JSON.")
    unknown_keys = set(order) - {"accion", "parametros", "solicitado_por", "comentario", "creada", "repetir"}
    if unknown_keys:
        raise OrderError(f"Campos no permitidos en la orden: {', '.join(sorted(unknown_keys))}")
    if "repetir" in order and not isinstance(order["repetir"], bool):
        raise OrderError("'repetir' debe ser true o false.")
    action_name = order.get("accion")
    action = config["acciones"].get(action_name) if isinstance(action_name, str) else None
    if action is None:
        raise OrderError(f"Acción no permitida: {action_name!r}. Permitidas: {', '.join(config['acciones'])}")
    params = order.get("parametros") or {}
    if not isinstance(params, dict):
        raise OrderError("'parametros' debe ser un objeto JSON.")
    python_path = config.get("python") or sys.executable
    commands = []
    used_params = set()
    for step in action["pasos"]:
        allowed = step.get("parametros_permitidos", [])
        allowed_dates = step.get("parametros_fecha", [])
        args = []
        for name, value in params.items():
            if name in allowed:
                if not isinstance(value, bool):
                    raise OrderError(f"El parámetro '{name}' debe ser true o false.")
                args.append(f"--{'' if value else 'no-'}{name.replace('_', '-')}")
            elif name in allowed_dates:
                try:
                    if not isinstance(value, str) or len(value) != 10:
                        raise ValueError
                    datetime.strptime(value, "%d/%m/%Y")
                except ValueError:
                    raise OrderError(f"El parámetro '{name}' debe ser una fecha con formato dd/mm/aaaa.")
                args.extend([f"--{name.replace('_', '-')}", value])
            else:
                continue
            used_params.add(name)
        if not any(name in params for name in allowed_dates):
            for name, rule in step.get("fechas_por_defecto", {}).items():
                value = created.replace(day=1) if rule == "inicio_mes_creacion" else created
                args.extend([f"--{name.replace('_', '-')}", value.strftime("%d/%m/%Y")])
        script = Path(step["script"])
        commands.append({"nombre": step.get("nombre", script.name), "script": str(script), "comando": [python_path, str(script), *step.get("argumentos_fijos", []), *args], "timeout_minutos": step.get("timeout_minutos", 60)})
    not_allowed = set(params) - used_params
    if not_allowed:
        raise OrderError(f"Parámetros no permitidos para '{action_name}': {', '.join(sorted(not_allowed))}")
    return action_name, commands

def kill_process_tree(pid):
    '''
    Termina el bot y los procesos que abrió (Chrome, chromedriver, etc.) cuando un paso supera su tiempo máximo. No toca
    SAP Logon ni Outlook aunque los haya abierto el bot, porque pueden tener sesiones o correo de otras personas o del
    usuario; la sesión de SAP que el bot dejó abierta se puede cerrar a mano.
    '''
    keep = {"saplogon.exe", "outlook.exe"}
    try:
        import psutil
        root = psutil.Process(pid)
        processes = [proc for proc in root.children(recursive=True) if (proc.name() or "").lower() not in keep] + [root]
        for proc in processes:
            try:
                proc.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(processes, timeout=30)
    except ImportError:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F", "/FI", "IMAGENAME ne saplogon.exe", "/FI", "IMAGENAME ne outlook.exe"], capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except Exception as e:
            logger.error(f"No fue posible terminar el árbol de procesos {pid}: {e}")
    except Exception as e:
        logger.error(f"No fue posible terminar el árbol de procesos {pid}: {e}")

def run_step(step, output_path):
    '''
    Ejecuta un paso como proceso aparte (el orquestador no importa los bots). La salida de consola queda en output_path
    (local). Marca el proceso con ORQUESTADOR_EN_EJECUCION para que el bot no intente tomar el lock que ya tiene el
    orquestador. Si supera su tiempo máximo, termina el bot y todos sus procesos hijos.
    '''
    start = datetime.now()
    try:
        LOCK_FILE_PATH.touch(exist_ok=True)  # renueva el lock para que no se considere abandonado en cadenas largas
    except OSError as e:
        logger.warning(f"No fue posible renovar el lock: {e}")
    logger.info(f"Iniciando paso '{step['nombre']}': {' '.join(step['comando'][1:])}")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    env = {**os.environ, "ORQUESTADOR_EN_EJECUCION": "1", "PYTHONIOENCODING": "utf-8"}
    exit_code, error = None, None
    with open(output_path, "a", encoding="utf-8", errors="replace") as output:
        output.write(f"\n===== {step['nombre']} | {start.strftime('%d/%m/%Y %I:%M:%S %p')} =====\n")
        output.flush()
        try:
            process = subprocess.Popen(step["comando"], cwd=str(Path(step["script"]).parent), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, env=env, creationflags=flags)
            try:
                exit_code = process.wait(timeout=step["timeout_minutos"] * 60)
            except subprocess.TimeoutExpired:
                kill_process_tree(process.pid)
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
                error = f"Superó el tiempo máximo de {step['timeout_minutos']} min; se detuvo el bot y sus procesos."
        except Exception as e:
            error = f"No fue posible ejecutar el paso: {e}"
    elapsed = str(datetime.now() - start).split(".")[0]
    ok = exit_code == 0 and error is None
    log_fn = logger.info if ok else logger.error
    log_fn(f"Fin paso '{step['nombre']}' | {'OK' if ok else 'FALLÓ'} | exit code {exit_code} | {elapsed}" + (f" | {error}" if error else ""))
    return {"nombre": step["nombre"], "script": step["script"], "argumentos": step["comando"][2:], "exit_code": exit_code, "resultado": "OK" if ok else "FALLÓ", "duracion": elapsed, "error": error}

def finish_order(running_path, result):
    '''
    Deja el resultado en procesadas (primero el .resultado.json, luego la orden). Nunca lanza errores: si algo falla
    queda en el log y la orden se recupera en la siguiente ejecución como INTERRUMPIDA.
    '''
    result["fin"] = datetime.now().isoformat(timespec="seconds")
    try:
        write_json(PROCESSED_FOLDER_PATH / f"{running_path.stem}.resultado.json", result)
        with_retries(lambda: os.replace(running_path, PROCESSED_FOLDER_PATH / running_path.name), f"mover {running_path.name} a procesadas")
        logger.info(f"Orden '{result['orden']}' finalizada: {result['resultado']}")
    except Exception as e:
        logger.error(f"No fue posible registrar el resultado de la orden '{result['orden']}' ({result.get('resultado')}): {e}", exc_info=True)

def recover_interrupted():
    '''
    Órdenes que quedaron en en_curso (apagón, reinicio, cierre forzado): se registran como INTERRUMPIDA en procesadas.
    Nunca se reintentan solas, porque pudieron haber hecho causaciones o enviado correos antes de detenerse.
    '''
    for running_path in sorted(RUNNING_FOLDER_PATH.glob("*.json")):
        if (PROCESSED_FOLDER_PATH / f"{running_path.stem}.resultado.json").exists():
            logger.warning(f"La orden '{running_path.name}' ya tiene resultado registrado; solo se mueve a procesadas.")
            try:
                with_retries(lambda: os.replace(running_path, PROCESSED_FOLDER_PATH / running_path.name), f"mover {running_path.name} a procesadas")
            except Exception as e:
                logger.error(f"No fue posible mover '{running_path.name}' a procesadas: {e}")
            continue
        try:
            content = json.loads(running_path.read_text(encoding="utf-8-sig"))
        except Exception:
            content = None
        result = {"orden": running_path.name, "contenido": content, "equipo": platform.node(), "usuario": getpass.getuser(), "inicio": None, "pasos": [], "resultado": "INTERRUMPIDA",
                  "error": "La ejecución se detuvo antes de terminar (apagón, reinicio, cierre de sesión o proceso terminado). No se reintenta automáticamente: revisar el log del bot antes de volver a lanzarla."}
        logger.error(f"Orden '{running_path.name}' encontrada en en_curso sin ejecución activa; se registra como INTERRUMPIDA.")
        finish_order(running_path, result)

def process_order(path, config):
    '''
    Toma la orden (la mueve a en_curso), la valida, ejecuta sus pasos deteniéndose en el primer fallo y deja el
    resultado en procesadas. Retorna False si la orden no se pudo tomar (aún se está escribiendo o el archivo está
    bloqueado), para intentar con la siguiente. Nunca lanza errores.
    '''
    try:
        mtime = path.stat().st_mtime
        try:
            order = read_order(path)
        except OrderError as e:
            order = e
        if order is None:
            return False
        running_path = RUNNING_FOLDER_PATH / f"{datetime.now().strftime('%Y_%m_%d_%H_%M_%S')}_{path.name}"
        with_retries(lambda: os.replace(path, running_path), f"tomar la orden {path.name}")
    except Exception as e:
        logger.error(f"No fue posible tomar la orden '{path.name}': {e}")
        return False
    stamp = running_path.stem
    local_output = LOCAL_DATA_PATH / f"salida_{stamp}.txt"
    result = {"orden": path.name, "contenido": None if isinstance(order, OrderError) else order, "equipo": platform.node(), "usuario": getpass.getuser(), "inicio": datetime.now().isoformat(timespec="seconds"), "pasos": []}
    try:
        if isinstance(order, OrderError):
            raise order
        created = order_created_at(order, mtime)
        check_expired_or_duplicate(order, created)
        action_name, steps = build_commands(order, config, created)
        result["accion"] = action_name
        result["creada"] = created.isoformat(timespec="seconds")
        logger.info(f"Orden '{path.name}' aceptada: acción '{action_name}' con {len(steps)} paso(s).")
        LOCAL_DATA_PATH.mkdir(parents=True, exist_ok=True)
        prevent_sleep(True)
        try:
            for step in steps:
                step_result = run_step(step, local_output)
                result["pasos"].append(step_result)
                if step_result["resultado"] != "OK":
                    break
        finally:
            prevent_sleep(False)
        result["resultado"] = "EXITOSA" if len(result["pasos"]) == len(steps) and all(step["resultado"] == "OK" for step in result["pasos"]) else "FALLIDA"
    except OrderError as e:
        result["resultado"] = "RECHAZADA"
        result["error"] = str(e)
        logger.error(f"Orden '{path.name}' rechazada: {e}")
    except Exception as e:
        result["resultado"] = "FALLIDA"
        result["error"] = str(e)
        logger.error(f"Error procesando la orden '{path.name}': {e}", exc_info=True)
    if local_output.exists():
        shared_output = LOGS_FOLDER_PATH / local_output.name
        try:
            with_retries(lambda: shutil.copyfile(local_output, shared_output), f"copiar la salida de consola a {LOGS_FOLDER_PATH}")
            result["salida_consola"] = str(shared_output)
            local_output.unlink(missing_ok=True)
        except Exception as e:
            result["salida_consola"] = str(local_output)
            logger.error(f"La salida de consola quedó solo en el equipo: {local_output} ({e})")
    finish_order(running_path, result)
    return True

def note_unauthorized_machine(allowed_machines):
    '''
    Deja una nota (sin llenar el log) cuando hay órdenes pendientes pero este equipo no está autorizado a ejecutarlas.
    '''
    try:
        note = LOGS_FOLDER_PATH / f"equipo_no_autorizado_{platform.node()}.txt"
        note.write_text(f"{datetime.now().strftime('%d/%m/%Y %I:%M %p')} | El equipo {platform.node()} ({getpass.getuser()}) encontró órdenes pendientes pero no está en 'equipos_autorizados' ({', '.join(allowed_machines)}). No ejecutó nada.\n", encoding="utf-8")
    except Exception:
        pass

# ---LOGGER--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

logger = logging.getLogger(LOGGER_NAME)

# ---FLUJO PRINCIPAL---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------

def main():
    '''
    Revisa la carpeta de órdenes y ejecuta UNA orden pendiente (la más antigua) por ejecución. Pensado para correr cada
    pocos minutos desde el Programador de tareas: si no hay órdenes ni órdenes interrumpidas, termina sin escribir nada.
    '''
    try:
        for folder in (ORDERS_FOLDER_PATH, RUNNING_FOLDER_PATH, PROCESSED_FOLDER_PATH, LOGS_FOLDER_PATH):
            folder.mkdir(parents=True, exist_ok=True)
        pending = pending_orders()
        interrupted = any(RUNNING_FOLDER_PATH.glob("*.json"))
    except OSError:
        return 1
    if PAUSE_FILE_PATH.exists() or not (pending or interrupted):
        return 0
    init_logger()
    try:
        config = load_config()
    except Exception as e:
        logger.critical(f"No fue posible leer la configuración '{CONFIG_FILE_PATH}': {e}")
        return 1
    allowed_machines = config.get("equipos_autorizados", [])
    if allowed_machines and platform.node().upper() not in [name.upper() for name in allowed_machines]:
        note_unauthorized_machine(allowed_machines)
        return 0
    try:
        if not acquire_lock(config):
            logger.info(f"Hay otra ejecución en curso (lock activo: {read_lock()}); se revisará en la próxima ejecución.")
            return 0
    except Exception as e:
        logger.error(f"No fue posible tomar el lock: {e}", exc_info=True)
        return 1
    try:
        recover_interrupted()
        for path in pending_orders():
            if process_order(path, config):
                break
    except Exception as e:
        logger.error(f"Ocurrió un error en el flujo principal: {e}", exc_info=True)
        return 1
    finally:
        release_lock()
    return 0

if __name__ == "__main__":
    sys.exit(main())
