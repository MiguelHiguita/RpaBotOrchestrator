# RpaBotOrchestrator

A small order-file orchestrator that launches a whitelist of automation scripts on a Windows machine. Orders are JSON files dropped into a folder; a Windows Task Scheduler job picks them up every few minutes and runs the matching bot as a separate process.

> This is a sanitized portfolio version of an internal automation I built at work. Company names, endpoints, credentials and data were replaced with placeholders, so it will not run against the original systems as-is.

## What it does

- Reads order files (`ordenes/*.json`) and runs the actions declared in a config file, one order per run, oldest first.
- Never executes paths or free text coming from an order: only action names, boolean flags declared in `parametros_permitidos` and dates (`dd/mm/yyyy`) declared in `parametros_fecha`.
- Rejects invalid, expired (older than 12 h or from a previous day) and duplicated orders, unless the order carries `"repetir": true`.
- Chains several steps per action and stops at the first failure; each step has its own timeout and the whole process tree is killed when it is exceeded.
- Writes a `.resultado.json` per order (steps, exit codes, durations) and a monthly log.

## How it works

- **Task Scheduler**: `instalar_tarea.ps1` registers a task that runs `orquestador.py` every 5 minutes. With no pending orders the script exits immediately.
- **Order lifecycle**: `ordenes/` -> `ordenes/en_curso/` -> `ordenes/procesadas/`. Orders left in `en_curso` after a crash or reboot are recorded as `INTERRUMPIDA` and never retried automatically.
- **Single-run lock**: an atomic lock file (`os.O_CREAT | os.O_EXCL`) holding machine, PID and start time prevents two runs at once; abandoned locks are detected through the Windows boot time and the process creation time.
- **Safe execution**: each step is launched with `subprocess.Popen` using an argument list (no shell), and the machine is kept awake with `SetThreadExecutionState` while an order runs.
- **Machine allow-list**: only machines listed in `equipos_autorizados` execute orders. A `PAUSADO` file acts as an off switch.

## Tech stack

Python 3 (standard library, `ctypes` for Windows APIs, optional `psutil`), PowerShell, Windows Task Scheduler.

## Project structure

```
RpaBotOrchestrator/
  orquestador.py
  instalar_tarea.ps1
  config.example.json
  requirements.txt
```

## Setup

1. `python -m venv .venv` and `pip install -r requirements.txt`.
2. Copy `config.example.json` to `orquestador_config.json` and edit it: set `equipos_autorizados` to your machine name and point each `script` to your own bot.
3. Register the scheduled task (regular PowerShell, not administrator):

```powershell
powershell -ExecutionPolicy Bypass -File .\instalar_tarea.ps1
```

The folders `ordenes`, `logs` and the order subfolders are created on the first run.

## Usage

Drop an order file into `ordenes/`:

```json
{
  "accion": "vat_report",
  "parametros": {"fecha_inicial": "01/09/2026", "fecha_final": "30/09/2026"},
  "creada": "2026-10-07T16:07:44",
  "comentario": "September report"
}
```

Fixed arguments (`argumentos_fijos`) go first and then the ones derived from the order, for example `--fecha-inicial 01/09/2026`. Without dates, actions with `fechas_por_defecto` use the order creation date. The result is written to `ordenes/procesadas/<order>.resultado.json`. Create a file named `PAUSADO` next to `orquestador.py` to pause everything.

Author: Miguel Angel Gonzalez Higuita
