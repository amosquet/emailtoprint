import os
import email
from email.policy import default
import email.utils
import subprocess
import shutil
import tempfile
import time
import logging
import argparse
import ssl
import imaplib
import re
import signal
from pathlib import Path
from datetime import datetime, timezone

import urllib.parse
import urllib.request
import threading

from dotenv import load_dotenv
from imapclient import IMAPClient
import sentry_sdk

shutdown_event = threading.Event()

def handle_shutdown_signal(signum, frame):
    sig_name = signal.Signals(signum).name if hasattr(signal, 'Signals') else str(signum)
    logging.info(f"Received shutdown signal ({sig_name}). Shutting down gracefully...")
    shutdown_event.set()

signal.signal(signal.SIGINT, handle_shutdown_signal)
signal.signal(signal.SIGTERM, handle_shutdown_signal)

try:
    from pocketbase import PocketBase
    import httpx
    HAS_POCKETBASE = True
except ImportError:
    HAS_POCKETBASE = False

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

load_dotenv()

SENTRY_DSN = os.getenv('SENTRY_DSN')
try:
    SENTRY_TRACES_SAMPLE_RATE = float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0.1'))
except ValueError:
    SENTRY_TRACES_SAMPLE_RATE = 0.1

if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
    )
    logging.info(f"Sentry integration initialized (traces_sample_rate={SENTRY_TRACES_SAMPLE_RATE}).")

UPTIME_KUMA_PUSH_URL = os.getenv('UPTIME_KUMA_PUSH_URL')
try:
    HEARTBEAT_INTERVAL = int(os.getenv('HEARTBEAT_INTERVAL', '60'))
except ValueError:
    HEARTBEAT_INTERVAL = 60

HOST = os.getenv('IMAP_HOST')
USERNAME = os.getenv('IMAP_USERNAME')
PASSWORD = os.getenv('IMAP_PASSWORD')
try:
    PAGE_LIMIT = max(1, int(os.getenv('PAGE_LIMIT', '5')))
except ValueError:
    PAGE_LIMIT = 5
PRINTER_NAME = os.getenv('PRINTER_NAME', '')

VALID_PRINT_SIDES = {'two-sided-long-edge', 'two-sided-short-edge', 'one-sided', 'none'}
_raw_print_sides = os.getenv('PRINT_SIDES', 'two-sided-long-edge').strip().lower()
if not _raw_print_sides:
    PRINT_SIDES = 'two-sided-long-edge'
elif _raw_print_sides == 'auto':
    PRINT_SIDES = 'none'
elif _raw_print_sides in VALID_PRINT_SIDES:
    PRINT_SIDES = _raw_print_sides
else:
    logging.warning(f"Invalid PRINT_SIDES '{_raw_print_sides}'; defaulting to 'two-sided-long-edge'.")
    PRINT_SIDES = 'two-sided-long-edge'

REJECT_OFFLINE_PRINTER = os.getenv('REJECT_OFFLINE_PRINTER', 'true').strip().lower() not in (
    '0', 'false', 'no', 'off', 'disabled'
)

DEFAULT_MAX_ATTACHMENT_SIZE = 6 * 1024 * 1024
try:
    _max_att = int(os.getenv('MAX_ATTACHMENT_SIZE', str(DEFAULT_MAX_ATTACHMENT_SIZE)))
    MAX_ATTACHMENT_SIZE = _max_att if _max_att > 0 else DEFAULT_MAX_ATTACHMENT_SIZE
except ValueError:
    MAX_ATTACHMENT_SIZE = DEFAULT_MAX_ATTACHMENT_SIZE

DEFAULT_MAX_EMAIL_SIZE = max(MAX_ATTACHMENT_SIZE * 4, 25 * 1024 * 1024)
try:
    _max_email = int(os.getenv('MAX_EMAIL_SIZE', str(DEFAULT_MAX_EMAIL_SIZE)))
    MAX_EMAIL_SIZE = _max_email if _max_email > 0 else DEFAULT_MAX_EMAIL_SIZE
except ValueError:
    MAX_EMAIL_SIZE = DEFAULT_MAX_EMAIL_SIZE

ALLOWED_EXTENSIONS_RAW = os.getenv('ALLOWED_EXTENSIONS', '.pdf,.jpg,.jpeg,.png,.txt,.doc,.docx')
ALLOWED_EXTENSIONS = {
    ext.strip().lower() if ext.strip().startswith('.') else f".{ext.strip().lower()}"
    for ext in ALLOWED_EXTENSIONS_RAW.split(',')
    if ext.strip()
}

ALLOWED_SENDERS_RAW = os.getenv('ALLOWED_SENDERS', '')
ALLOWED_SENDERS = [s.strip().lower() for s in ALLOWED_SENDERS_RAW.split(',') if s.strip()]

PB_URL = os.getenv('POCKETBASE_URL')
PB_USER = os.getenv('POCKETBASE_USER')
PB_PASSWORD = os.getenv('POCKETBASE_PASSWORD')
try:
    PB_POLL_INTERVAL = max(0, int(os.getenv('POCKETBASE_POLL_INTERVAL', '30')))
except ValueError:
    PB_POLL_INTERVAL = 30

try:
    PB_STALE_JOB_TIMEOUT = max(60, int(os.getenv('POCKETBASE_STALE_JOB_TIMEOUT', '300')))
except ValueError:
    PB_STALE_JOB_TIMEOUT = 300

PB_DOWNLOAD_TIMEOUT = 60.0

_print_lock = threading.Lock()
_office_convert_semaphore = threading.Semaphore(2)
_active_pb_jobs = set()
_active_pb_jobs_lock = threading.Lock()

service_state_lock = threading.Lock()
service_state = {
    'status': 'starting',
    'msg': 'Service starting',
}

def set_service_state(status: str, msg: str):
    with service_state_lock:
        service_state['status'] = status
        service_state['msg'] = msg

def get_service_state():
    with service_state_lock:
        return service_state.get('status', 'up'), service_state.get('msg', 'OK')

def sanitize_filename(filename: str) -> str:
    base = os.path.basename(filename or 'document.pdf')
    safe = re.sub(r'[^\w.\-]', '_', base)
    return safe if safe else 'document.pdf'

def is_allowed_file(filename: str) -> bool:
    if not filename:
        return False
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_EXTENSIONS

def is_sender_allowed(sender_header: str) -> bool:
    if not ALLOWED_SENDERS:
        return True
    _, sender_email = email.utils.parseaddr(sender_header)
    sender_email = sender_email.lower().strip()
    if not sender_email:
        return False
    for allowed in ALLOWED_SENDERS:
        if allowed.startswith('@'):
            if sender_email.endswith(allowed):
                return True
        elif '@' not in allowed:
            if sender_email.endswith(f"@{allowed}") or sender_email == allowed:
                return True
        else:
            if sender_email == allowed:
                return True
    return False

def send_heartbeat(push_url, status='up', msg='OK'):
    try:
        parsed = urllib.parse.urlparse(push_url)
        if parsed.scheme.lower() != 'https':
            logging.warning(f"Heartbeat URL must use HTTPS (got '{parsed.scheme}://'). Skipping heartbeat.")
            return

        # Uptime Kuma push monitors only recognize 'up' or 'down'
        kuma_status = 'down' if status == 'down' else 'up'

        query_params = urllib.parse.parse_qs(parsed.query)
        query_params['status'] = [kuma_status]
        query_params['msg'] = [msg]

        new_query = urllib.parse.urlencode(query_params, doseq=True)
        target_url = urllib.parse.urlunparse(parsed._replace(query=new_query))

        req = urllib.request.Request(
            target_url,
            headers={'User-Agent': 'emailtoprint-heartbeat/1.0'}
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            pass
        logging.debug(f"Heartbeat sent successfully (status={kuma_status}, msg={msg})")
    except Exception as e:
        logging.warning(f"Failed to send heartbeat to Uptime Kuma: {e}")

def start_heartbeat_worker(push_url, interval):
    def _worker():
        logging.info(f"Uptime Kuma heartbeat worker started (interval: {interval}s).")
        while not shutdown_event.is_set():
            start_ts = time.time()
            status, msg = get_service_state()
            send_heartbeat(push_url, status=status, msg=msg)
            elapsed = time.time() - start_ts
            sleep_time = max(1.0, float(interval) - elapsed)
            shutdown_event.wait(timeout=sleep_time)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

def validate_file_content(filepath: str, filename: str) -> tuple[bool, str]:
    """
    Validates that a file is readable, not empty, and matches expected magic bytes
    for its file extension (e.g. valid %PDF- header for .pdf files).
    """
    if not os.path.isfile(filepath):
        return False, f"File '{filename}' does not exist or is not a regular file."

    try:
        size = os.path.getsize(filepath)
    except OSError as e:
        return False, f"Could not read size of file '{filename}': {e}"

    if size == 0:
        return False, f"File '{filename}' is empty (0 bytes)."

    ext = os.path.splitext(filename)[1].lower()

    try:
        with open(filepath, 'rb') as f:
            header = f.read(1024)
    except OSError as e:
        return False, f"Could not open file '{filename}' for reading: {e}"

    if ext == '.pdf':
        if b'%PDF-' not in header:
            return False, f"File '{filename}' has a .pdf extension but lacks a valid '%PDF-' header."
    elif ext in ('.jpg', '.jpeg'):
        if len(header) < 3 or header[:3] != b'\xff\xd8\xff':
            return False, f"File '{filename}' has a JPEG extension but lacks valid JPEG magic bytes."
    elif ext == '.png':
        if len(header) < 8 or header[:8] != b'\x89PNG\r\n\x1a\n':
            return False, f"File '{filename}' has a .png extension but lacks valid PNG magic bytes."
    elif ext == '.txt':
        if b'\x00' in header:
            return False, f"File '{filename}' has a .txt extension but contains null bytes (binary content)."
    elif ext == '.docx':
        if len(header) < 4 or header[:4] != b'PK\x03\x04':
            return False, f"File '{filename}' has a .docx extension but lacks valid ZIP magic bytes."
    elif ext == '.doc':
        if len(header) < 8 or header[:8] != b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
            return False, f"File '{filename}' has a .doc extension but lacks valid OLE compound magic bytes."

    return True, ""

def find_libreoffice_binary() -> str | None:
    for candidate in ("soffice", "libreoffice"):
        found = shutil.which(candidate)
        if found:
            return found
    macos_fallback = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    if os.path.isfile(macos_fallback) and os.access(macos_fallback, os.X_OK):
        return macos_fallback
    return None

def convert_office_to_pdf(filepath: str, filename: str) -> tuple[bool, str, str | None]:
    """
    Converts a .doc/.docx file to PDF using LibreOffice in headless mode.
    Returns: (success, pdf_path_or_error_msg, temp_dir_to_cleanup)
    """
    soffice_bin = find_libreoffice_binary()
    if soffice_bin is None:
        return False, f"Cannot print Office document '{filename}': LibreOffice (soffice) is not installed.", None

    temp_dir = tempfile.mkdtemp(prefix="emailtoprint_office_")
    try:
        profile_dir = os.path.join(temp_dir, "profile")
        out_dir = os.path.join(temp_dir, "out")
        os.makedirs(profile_dir, exist_ok=True)
        os.makedirs(out_dir, exist_ok=True)

        with _office_convert_semaphore:
            res = subprocess.run(
                [
                    soffice_bin,
                    "--headless",
                    "--norestore",
                    "--nolockcheck",
                    f"-env:UserInstallation={Path(profile_dir).as_uri()}",
                    "--convert-to", "pdf",
                    "--outdir", out_dir,
                    filepath,
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
        if res.stderr and res.stderr.strip():
            logging.debug(f"LibreOffice stderr for '{filename}': {res.stderr.strip()}")

        expected_pdf = os.path.join(out_dir, f"{os.path.splitext(os.path.basename(filepath))[0]}.pdf")
        pdf_path = expected_pdf if os.path.isfile(expected_pdf) else None
        if pdf_path is None:
            for entry in sorted(os.listdir(out_dir)):
                candidate_path = os.path.join(out_dir, entry)
                if entry.lower().endswith('.pdf') and os.path.isfile(candidate_path):
                    pdf_path = candidate_path
                    break

        if pdf_path is None:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return False, f"LibreOffice conversion for '{filename}' did not produce a PDF file.", None

        valid, err_msg = validate_file_content(pdf_path, f"{os.path.splitext(filename)[0]}.pdf")
        if not valid:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return False, f"Converted PDF for '{filename}' failed validation: {err_msg}", None

        return True, pdf_path, temp_dir
    except subprocess.TimeoutExpired:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False, f"LibreOffice conversion timed out for '{filename}'.", None
    except subprocess.CalledProcessError as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        detail = (e.stderr or e.stdout or str(e)).strip()
        return False, f"LibreOffice conversion failed for '{filename}': {detail}", None
    except OSError as e:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return False, f"LibreOffice conversion error for '{filename}': {e}", None
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

def _parse_cups_printer_statuses(output: str) -> dict[str, tuple[bool, str, str]]:
    """
    Parses `lpstat -p` output into a dict mapping printer name -> (is_enabled, status_line, alert_msg).
    """
    statuses: dict[str, tuple[bool, str, str]] = {}
    current_name = ""
    current_status = ""
    current_alerts: list[str] = []

    def _flush():
        if current_name and current_status:
            alert_msg = " | ".join(current_alerts)
            is_disabled = bool(re.search(r'\b(disabled|désactivée|deaktiviert)\b', current_status, re.IGNORECASE))
            statuses[current_name] = (not is_disabled, current_status, alert_msg)

    for raw_line in output.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        lower = stripped.lower()
        is_printer_header = (
            not raw_line[0].isspace()
            and (lower.startswith("printer ") or lower.startswith("imprimante "))
        )
        if is_printer_header:
            _flush()
            parts = stripped.split()
            current_name = parts[1] if len(parts) >= 2 else stripped
            current_status = stripped
            current_alerts = []
        elif current_status:
            current_alerts.append(stripped)

    _flush()
    return statuses

def get_cups_printer_statuses(printer_name: str = '') -> dict[str, tuple[bool, str, str]]:
    """
    Queries lpstat -p and returns a mapping of printer_name -> (is_enabled, status_line, alert_message).
    """
    cmd = ['lpstat', '-p']
    if printer_name:
        cmd.append(printer_name)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
        return _parse_cups_printer_statuses(res.stdout)
    except Exception as e:
        logging.warning(f"Could not query printer status: {e}")
        return {}

def get_cups_printer_status(printer_name: str = '') -> tuple[bool, str, str]:
    """
    Queries lpstat -p for printer state.
    Returns: (is_enabled, status_line, alert_message)
    """
    cmd = ['lpstat', '-p']
    if printer_name:
        cmd.append(printer_name)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
        statuses = _parse_cups_printer_statuses(res.stdout)
        if not statuses:
            return True, "", ""
        if printer_name:
            if printer_name in statuses:
                return statuses[printer_name]
            return True, "", f"Printer '{printer_name}' not found in lpstat output"
        return next(iter(statuses.values()))
    except Exception as e:
        return True, "", f"Could not query printer status: {e}"

def is_printer_offline_alert(alert_msg: str) -> bool:
    """
    Returns True if a CUPS status alert indicates the printer is offline,
    unplugged (common with USB printers), turned off, or unreachable.
    """
    if not alert_msg:
        return False
    lower = alert_msg.lower()
    offline_keywords = (
        "waiting for printer",
        "unplugged",
        "turned off",
        "offline",
        "not connected",
        "printer is not responding",
        "unable to locate printer",
        "imprimante déconnectée",
        "hors ligne",
        "éteinte",
    )
    return any(kw in lower for kw in offline_keywords)

def get_default_cups_printer() -> str:
    """
    Queries `lpstat -d` and returns the system default CUPS destination name, or ''.
    """
    try:
        res_d = subprocess.run(['lpstat', '-d'], capture_output=True, text=True, check=False, timeout=15)
        m = re.search(
            r'(?:default destination|destination par défaut(?:\s+du système)?|systemstandardziel)\s*:\s*(\S+)',
            res_d.stdout.strip(),
            re.IGNORECASE,
        )
        return m.group(1) if m else ""
    except Exception as e:
        logging.warning(f"Could not query default printer: {e}")
        return ""

def list_cups_printers() -> str:
    """
    Queries CUPS (`lpstat -p`, `lpstat -d`, `lpstat -v`) and formats a
    human-readable summary of configured printers, including USB device URIs.
    """
    if shutil.which('lpstat') is None:
        return "CUPS 'lpstat' command not found. Is CUPS installed?"

    statuses = get_cups_printer_statuses('')
    default_printer = get_default_cups_printer()

    device_uris: dict[str, str] = {}
    try:
        res_v = subprocess.run(['lpstat', '-v'], capture_output=True, text=True, check=False, timeout=15)
        for line in res_v.stdout.splitlines():
            m = re.match(
                r'^(?:device for|matériel pour|périphérique pour|gerät für)\s+([^:]+?)\s*:\s*(.+)$',
                line.strip(),
                re.IGNORECASE,
            )
            if m:
                device_uris[m.group(1).strip()] = m.group(2).strip()
    except Exception as e:
        logging.warning(f"Could not query printer device URIs: {e}")

    all_names = sorted(set(statuses.keys()) | set(device_uris.keys()))
    if not all_names:
        return "No CUPS printers found."

    lines = []
    for name in all_names:
        is_enabled, status_line, alert_msg = statuses.get(name, (True, "", ""))
        state = "enabled" if is_enabled else "disabled"
        marker = " (default)" if name == default_printer else ""
        uri = device_uris.get(name, "unknown URI")
        entry = f"- {name}{marker} [{state}] -> {uri}"
        if alert_msg:
            entry += f"\n  Alert: {alert_msg}"
        elif not is_enabled and status_line:
            entry += f"\n  Status: {status_line}"
        lines.append(entry)
    return "\n".join(lines)

def print_file(filepath, filename, paper_size='letter'):
    # Pre-flight: Validate file content and magic bytes
    valid, err_msg = validate_file_content(filepath, filename)
    if not valid:
        logging.error(f"Pre-print validation failed for {filename}: {err_msg}")
        return False, err_msg

    print_path = filepath
    converted_temp_dir = None
    try:
        if os.path.splitext(filename)[1].lower() in ('.doc', '.docx'):
            ok, conv_result, converted_temp_dir = convert_office_to_pdf(filepath, filename)
            if not ok:
                logging.error(conv_result)
                return False, conv_result
            print_path = conv_result

        media_name = 'Legal' if str(paper_size).strip().lower() == 'legal' else 'Letter'
        cmd = ['lp']
        if PRINTER_NAME:
            cmd.extend(['-d', PRINTER_NAME])
        cmd.extend(['-o', f'media={media_name}'])
        if PRINT_SIDES != 'none':
            cmd.extend(['-o', f'sides={PRINT_SIDES}'])
        cmd.extend([
            '-o', f'page-ranges=1-{PAGE_LIMIT}',
            print_path
        ])

        with _print_lock:
            # Pre-flight: Check printer status
            pre_status_map = None
            target_printer = PRINTER_NAME
            status_known = False
            is_enabled, status_line, pre_alert = True, "", ""
            if PRINTER_NAME:
                is_enabled, status_line, pre_alert = get_cups_printer_status(PRINTER_NAME)
                status_known = True
            else:
                pre_status_map = get_cups_printer_statuses('')
                if len(pre_status_map) == 1:
                    target_printer, (is_enabled, status_line, pre_alert) = next(iter(pre_status_map.items()))
                    status_known = True
                elif len(pre_status_map) > 1:
                    default_dest = get_default_cups_printer()
                    if default_dest and default_dest in pre_status_map:
                        target_printer = default_dest
                        is_enabled, status_line, pre_alert = pre_status_map[default_dest]
                        status_known = True
            target_label = target_printer or 'default'
            if status_known and (not is_enabled or is_printer_offline_alert(pre_alert)):
                detail = pre_alert or status_line
                if REJECT_OFFLINE_PRINTER:
                    err_offline = f"Printer '{target_label}' is disabled or offline: {detail}"
                    logging.error(err_offline)
                    return False, err_offline
            if status_known and not is_enabled:
                logging.warning(f"Printer '{target_label}' is currently disabled in CUPS: {status_line}")
            if status_known and pre_alert:
                logging.warning(f"Printer '{target_label}' status alert before printing: {pre_alert}")

            try:
                logging.info(f"Printing {filename} on {media_name} (up to {PAGE_LIMIT} pages)...")
                result = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
                out = result.stdout.strip()
                logging.info(f"Print job queued successfully: {out}")

                # Extract CUPS Job ID (e.g. "request id is HP_LaserJet_Flow_MFP_M630-38 (1 file(s))")
                job_id = ""
                m = re.search(r'request id is\s+([^\s]+)', out, re.IGNORECASE)
                if m:
                    job_id = m.group(1)
                else:
                    m = re.search(r'([A-Za-z0-9_.-]+-\d+)', out)
                    if m:
                        job_id = m.group(1)

                if job_id:
                    dest = PRINTER_NAME or job_id.rsplit('-', 1)[0]
                    if pre_status_map is not None:
                        pre_alert = pre_status_map.get(dest, (True, "", ""))[2]
                    # Give CUPS filter pipeline a brief window (2s) to attempt rendering
                    shutdown_event.wait(timeout=2.0)

                    _, _, post_alert = get_cups_printer_status(dest)
                    filter_error_keywords = [
                        "can’t open the file", "can't open the file",
                        "filter failed", "stopped with status",
                        "does not contain any pages", "unable to open",
                        "échec du filtre", "impossible d'ouvrir",
                        "impossible d’ouvrir", "ne contient aucune page",
                        "arrêté avec le statut",
                    ]
                    has_filter_error = any(kw in post_alert.lower() for kw in filter_error_keywords)

                    if has_filter_error:
                        post_lower = post_alert.strip().lower()
                        pre_lower = pre_alert.strip().lower()
                        m_num = re.search(r'-(\d+)$', job_id)
                        spool_prefix = f"d{int(m_num.group(1)):05d}" if m_num else ""
                        matches_job_id = bool(
                            re.search(rf'(?<![A-Za-z0-9_.-]){re.escape(job_id.lower())}(?![0-9])', post_lower)
                        )
                        matches_spool = bool(
                            spool_prefix and re.search(rf'\b{re.escape(spool_prefix)}(?:-|\b)', post_lower)
                        )
                        is_matching_alert = (post_lower != pre_lower) or matches_job_id or matches_spool
                        if is_matching_alert:
                            err_detail = f"CUPS filter failure detected for {filename} ({job_id}): {post_alert}"
                            logging.error(err_detail)
                            # Attempt to cancel the stalled failed job so it doesn't block the queue
                            try:
                                subprocess.run(['cancel', job_id], capture_output=True, check=False, timeout=15)
                                logging.info(f"Cancelled stalled failed job {job_id} from queue.")
                            except Exception as cancel_err:
                                logging.warning(f"Failed to cancel job {job_id}: {cancel_err}")
                            return False, err_detail
                        else:
                            logging.warning(
                                f"Ignoring pre-existing CUPS alert unrelated to {filename} ({job_id}): {post_alert}"
                            )

                    if (
                        REJECT_OFFLINE_PRINTER
                        and is_printer_offline_alert(post_alert)
                        and (not status_known or post_alert.strip().lower() != pre_alert.strip().lower())
                    ):
                        err_offline = f"Printer '{dest}' is offline/unplugged ({job_id}): {post_alert}"
                        logging.error(err_offline)
                        try:
                            subprocess.run(['cancel', job_id], capture_output=True, check=False, timeout=15)
                            logging.info(f"Cancelled offline/unplugged job {job_id} from queue.")
                        except Exception as cancel_err:
                            logging.warning(f"Failed to cancel job {job_id}: {cancel_err}")
                        return False, err_offline

                    if "media-empty" in post_alert.lower():
                        logging.warning(f"Printer '{dest}' reports paper tray empty ({post_alert}). Job {job_id} is waiting for paper.")
                    elif post_alert and not has_filter_error:
                        logging.warning(f"Printer '{dest}' reported status alert for job {job_id}: {post_alert}")

                return True, out
            except subprocess.TimeoutExpired:
                err = f"Timed out submitting print job for {filename} to CUPS."
                logging.error(err)
                return False, err
            except subprocess.CalledProcessError as e:
                err = e.stderr.strip() if e.stderr else str(e)
                logging.error(f"Failed to print {filename}. Error: {err}")
                return False, err
            except FileNotFoundError:
                err = "The 'lp' command was not found. Is CUPS installed?"
                logging.error(err)
                return False, err
    finally:
        if converted_temp_dir:
            shutil.rmtree(converted_temp_dir, ignore_errors=True)

def process_pocketbase_record(pb: "PocketBase", record):
    rec_id = getattr(record, 'id', '') or (record.get('id') if isinstance(record, dict) else '')
    status = getattr(record, 'status', '') or (record.get('status') if isinstance(record, dict) else '')
    raw_filename = getattr(record, 'filename', '') or (record.get('filename') if isinstance(record, dict) else '')
    file_field = getattr(record, 'file', '') or (record.get('file') if isinstance(record, dict) else '')
    raw_paper_size = getattr(record, 'paper_size', '') or (record.get('paper_size') if isinstance(record, dict) else '')
    paper_size = str(raw_paper_size).strip().lower() if raw_paper_size else 'letter'
    if paper_size not in ('letter', 'legal'):
        paper_size = 'letter'

    if status != 'queued' or not file_field:
        return

    if rec_id:
        with _active_pb_jobs_lock:
            if rec_id in _active_pb_jobs:
                logging.debug(f"PocketBase print job {rec_id} is already in progress, skipping duplicate.")
                return
            _active_pb_jobs.add(rec_id)

    temp_filepath = None
    try:
        # Resolve filename accurately from record.filename and/or file_field
        if not raw_filename:
            filename = file_field or 'document.txt'
        else:
            # If raw_filename has no extension, inherit extension from file_field if present
            _, raw_ext = os.path.splitext(raw_filename)
            _, field_ext = os.path.splitext(file_field)
            if not raw_ext and field_ext:
                filename = f"{raw_filename}{field_ext}"
            else:
                filename = raw_filename

        if not is_allowed_file(filename):
            err_msg = f"Rejected PocketBase print job {rec_id}: file extension for '{filename}' is not allowed."
            logging.warning(err_msg)
            try:
                pb.collection('print_jobs').update(rec_id, {'status': 'failed', 'error_message': err_msg})
            except Exception as e:
                logging.warning(f"Failed to update status to 'failed' for {rec_id}: {e}")
            return

        logging.info(f"Processing PocketBase print job {rec_id} ({filename}, paper_size={paper_size})...")
        try:
            pb.collection('print_jobs').update(rec_id, {'status': 'printing'})
        except Exception as e:
            logging.warning(f"Failed to update status to 'printing' for {rec_id}: {e}")

        headers = {}
        query_params = {}
        if getattr(pb.auth_store, 'token', None):
            headers['Authorization'] = pb.auth_store.token
            try:
                file_token = pb.files.get_token()
                if file_token:
                    query_params['token'] = file_token
            except Exception:
                pass

        file_url = pb.files.get_url(record, file_field, query_params=query_params)

        reject_msg = None
        download_deadline = time.monotonic() + PB_DOWNLOAD_TIMEOUT
        with httpx.Client(timeout=30.0) as client:
            with client.stream("GET", file_url, headers=headers) as resp:
                resp.raise_for_status()
                content_length = resp.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                        if declared_size > MAX_ATTACHMENT_SIZE:
                            reject_msg = (
                                f"Rejected PocketBase print job {rec_id}: file size ({declared_size} bytes) "
                                f"exceeds limit of {MAX_ATTACHMENT_SIZE} bytes."
                            )
                    except ValueError:
                        pass
                if reject_msg is None:
                    buf = bytearray()
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if time.monotonic() > download_deadline:
                            reject_msg = (
                                f"Rejected PocketBase print job {rec_id}: download exceeded "
                                f"{int(PB_DOWNLOAD_TIMEOUT)}s deadline."
                            )
                            break
                        if len(buf) + len(chunk) > MAX_ATTACHMENT_SIZE:
                            reject_msg = (
                                f"Rejected PocketBase print job {rec_id}: file size "
                                f"exceeds limit of {MAX_ATTACHMENT_SIZE} bytes."
                            )
                            break
                        buf.extend(chunk)
                    if reject_msg is None:
                        file_bytes = bytes(buf)

        if reject_msg is not None:
            logging.warning(reject_msg)
            try:
                pb.collection('print_jobs').update(rec_id, {'status': 'failed', 'error_message': reject_msg})
            except Exception:
                pass
            return

        # If file has .pdf extension but lacks %PDF- header, check if it is plain text
        if filename.lower().endswith('.pdf') and b'%PDF-' not in file_bytes[:1024]:
            try:
                file_bytes.decode('utf-8')
                new_filename = os.path.splitext(filename)[0] + '.txt'
                logging.warning(
                    f"Job {rec_id}: '{filename}' has .pdf extension but lacks %PDF- header. "
                    f"Content is valid text; auto-renaming to '{new_filename}' to prevent CUPS filter crash."
                )
                filename = new_filename
            except UnicodeDecodeError:
                pass

        safe_filename = sanitize_filename(filename)
        with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{safe_filename}") as temp_file:
            temp_file.write(file_bytes)
            temp_filepath = temp_file.name

        success, msg = print_file(temp_filepath, filename, paper_size=paper_size)

        if success:
            pb.collection('print_jobs').update(rec_id, {'status': 'completed'})
            logging.info(f"PocketBase print job {rec_id} completed successfully.")
        else:
            pb.collection('print_jobs').update(rec_id, {'status': 'failed', 'error_message': str(msg)})
            logging.error(f"PocketBase print job {rec_id} failed: {msg}")

    except Exception as e:
        logging.error(f"Error processing PocketBase job {rec_id}: {e}")
        sentry_sdk.capture_exception(e)
        try:
            pb.collection('print_jobs').update(rec_id, {'status': 'failed', 'error_message': str(e)})
        except Exception:
            pass
    finally:
        if rec_id:
            with _active_pb_jobs_lock:
                _active_pb_jobs.discard(rec_id)
        if temp_filepath:
            try:
                os.remove(temp_filepath)
            except OSError as e:
                logging.warning(f"Failed to remove temp file {temp_filepath}: {e}")

def _is_pb_auth_error(exc: Exception) -> bool:
    if getattr(exc, 'status', None) in (401, 403):
        return True
    resp = getattr(exc, 'response', None)
    return getattr(resp, 'status_code', None) in (401, 403)

def recover_stale_printing_jobs(pb, stale_timeout: int = PB_STALE_JOB_TIMEOUT, on_startup: bool = False) -> bool:
    """
    Finds PocketBase jobs stuck in 'printing' status that are not actively running
    in this process and marks them as 'failed' so they don't stay orphaned.
    Assumes a single service instance per PocketBase queue.
    Returns True if the query completed successfully, False otherwise.
    """
    try:
        printing_jobs = pb.collection("print_jobs").get_full_list(
            query_params={"filter": 'status = "printing"'}
        )
        now = datetime.now(timezone.utc)
        for record in printing_jobs:
            rec_id = getattr(record, 'id', '') or (record.get('id') if isinstance(record, dict) else '')
            if not rec_id:
                continue

            with _active_pb_jobs_lock:
                if rec_id in _active_pb_jobs:
                    continue

            updated_raw = getattr(record, 'updated', '') or (record.get('updated') if isinstance(record, dict) else '')
            is_stale = on_startup
            if not is_stale and updated_raw:
                try:
                    if isinstance(updated_raw, datetime):
                        updated_dt = updated_raw
                    else:
                        updated_dt = datetime.fromisoformat(
                            str(updated_raw).strip().replace(' ', 'T').replace('Z', '+00:00')
                        )
                    if updated_dt.tzinfo is None:
                        updated_dt = updated_dt.replace(tzinfo=timezone.utc)
                    if (now - updated_dt).total_seconds() >= stale_timeout:
                        is_stale = True
                except ValueError as parse_err:
                    logging.warning(f"Could not parse 'updated' timestamp '{updated_raw}' for job {rec_id}: {parse_err}")

            if is_stale:
                logging.warning(f"Recovering stale PocketBase print job {rec_id} stuck in 'printing' status.")
                try:
                    pb.collection("print_jobs").update(
                        rec_id,
                        {
                            'status': 'failed',
                            'error_message': 'Job interrupted: service restarted or timed out while printing. Please resubmit if it did not print.',
                        },
                    )
                except Exception as upd_err:
                    logging.warning(f"Failed to mark stale PocketBase job {rec_id} as failed: {upd_err}")
        return True
    except Exception as e:
        logging.warning(f"Could not check for stale PocketBase printing jobs: {e}")
        if _is_pb_auth_error(e):
            try:
                pb.auth_store.clear()
            except Exception:
                pass
        return False

def start_pocketbase_worker(url: str, user: str, password: str, poll_interval: int = 30):
    if not HAS_POCKETBASE:
        logging.warning("pocketbase / httpx packages are not installed. Skipping PocketBase realtime worker.")
        return

    def _worker():
        logging.info("Starting PocketBase Realtime print worker...")
        base_url = url if "://" in url else f"https://{url}"
        parsed_pb = urllib.parse.urlparse(base_url)
        if parsed_pb.scheme.lower() != 'https':
            logging.error(f"Insecure POCKETBASE_URL scheme '{parsed_pb.scheme}://'. HTTPS is required.")
            return

        pb = None
        consecutive_errors = 0
        startup_recovery_done = False

        while not shutdown_event.is_set():
            try:
                # 1. Initialize PocketBase client with resilient timeouts (30s read/write, 10s connect)
                if pb is None:
                    pb = PocketBase(
                        base_url,
                        timeout=httpx.Timeout(30.0, connect=10.0)
                    )

                # 2. Authenticate only when token is missing or invalid
                if not getattr(pb.auth_store, 'is_valid', False):
                    logging.info(f"Authenticating to PocketBase at {base_url}...")
                    pb.collection("users").auth_with_password(user, password)
                    logging.info("PocketBase authentication successful.")

                if not startup_recovery_done:
                    if recover_stale_printing_jobs(pb, PB_STALE_JOB_TIMEOUT, on_startup=True):
                        startup_recovery_done = True
                    elif not getattr(pb.auth_store, 'is_valid', False):
                        logging.warning("PocketBase auth invalidated during startup recovery, re-authenticating...")
                        continue

                def _process_pending_jobs():
                    try:
                        queued_jobs = pb.collection("print_jobs").get_full_list(
                            query_params={"filter": 'status = "queued"'}
                        )
                        if queued_jobs:
                            logging.info(f"Found {len(queued_jobs)} pending print job(s) in PocketBase.")
                            for job in queued_jobs:
                                if shutdown_event.is_set():
                                    break
                                process_pocketbase_record(pb, job)
                    except Exception as e:
                        logging.warning(f"Could not fetch queued PocketBase jobs: {e}")
                        if _is_pb_auth_error(e):
                            try:
                                pb.auth_store.clear()
                            except Exception:
                                pass

                # Process any pending queued jobs on startup / reconnect
                _process_pending_jobs()

                def _on_event(event):
                    try:
                        action = getattr(event, 'action', '')
                        record = getattr(event, 'record', None)
                        if record and action in ('create', 'update'):
                            rec_status = getattr(record, 'status', '') or (record.get('status') if isinstance(record, dict) else '')
                            if rec_status == 'queued':
                                process_pocketbase_record(pb, record)
                    except Exception as ev_err:
                        logging.error(f"Error handling PocketBase event: {ev_err}")
                        sentry_sdk.capture_exception(ev_err)

                # Clean up local SSE state before (re-)subscribing without sending invalid client_id POSTs
                if getattr(pb.realtime, 'event_source', None):
                    try:
                        pb.realtime._disconnect()
                    except Exception:
                        pass
                if hasattr(pb.realtime, 'subscriptions'):
                    pb.realtime.subscriptions.clear()

                pb.collection("print_jobs").subscribe(_on_event)
                logging.info("Subscribed to PocketBase 'print_jobs' realtime events.")
                consecutive_errors = 0
                last_poll_time = time.time()

                # Liveness check loop (check every 2 seconds for responsive reconnect)
                while not shutdown_event.is_set():
                    shutdown_event.wait(timeout=2.0)

                    if shutdown_event.is_set():
                        break

                    # 1. Check auth token validity
                    if not getattr(pb.auth_store, 'is_valid', False):
                        logging.warning("PocketBase auth token expired or invalid, re-authenticating...")
                        break

                    # 2. Check if SSE realtime stream thread is still alive
                    es = getattr(pb.realtime, 'event_source', None)
                    loop_thread = getattr(es, '_loop_thread', None) if es else None
                    if not es or not loop_thread or not loop_thread.is_alive():
                        logging.info("PocketBase realtime SSE stream closed (proxy timeout). Reconnecting...")
                        break

                    # 3. Fallback poll to catch any missed queued jobs
                    if poll_interval > 0 and (time.time() - last_poll_time >= poll_interval):
                        recover_stale_printing_jobs(pb, PB_STALE_JOB_TIMEOUT, on_startup=False)
                        _process_pending_jobs()
                        last_poll_time = time.time()

            except Exception as e:
                if shutdown_event.is_set():
                    break

                consecutive_errors += 1
                is_auth_error = _is_pb_auth_error(e)

                # Reset auth store on auth errors so next loop attempts fresh auth_with_password
                if is_auth_error and pb:
                    try:
                        pb.auth_store.clear()
                    except Exception:
                        pass

                # Clean up local SSE state
                if pb:
                    try:
                        pb.realtime._disconnect()
                    except Exception:
                        pass

                # Alert to Sentry only on repeated failures (>=3) or non-transient auth errors (>=2)
                if consecutive_errors >= 3 or (is_auth_error and consecutive_errors >= 2):
                    logging.error(f"PocketBase realtime worker repeated error ({consecutive_errors}x): {e}. Reconnecting in 10s...")
                    sentry_sdk.capture_exception(e)
                else:
                    logging.warning(f"PocketBase realtime worker error: {e}. Reconnecting in 10s (attempt {consecutive_errors})...")

                shutdown_event.wait(timeout=10.0)

        # Service shutdown cleanup
        if pb and getattr(pb.realtime, 'event_source', None):
            try:
                es = getattr(pb.realtime, 'event_source', None)
                loop_thread = getattr(es, '_loop_thread', None) if es else None
                if loop_thread and loop_thread.is_alive() and getattr(pb.realtime, 'client_id', ''):
                    pb.realtime.unsubscribe()
                else:
                    pb.realtime._disconnect()
            except Exception:
                pass

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

def process_messages(server, uids):
    if not uids:
        return

    logging.info(f"Processing {len(uids)} new message(s).")
    size_data = server.fetch(uids, ['RFC822.SIZE'])

    for uid in uids:
        if shutdown_event.is_set():
            break

        raw_msg = None
        try:
            msg_size = size_data.get(uid, {}).get(b'RFC822.SIZE')
            if isinstance(msg_size, int) and msg_size > MAX_EMAIL_SIZE:
                logging.warning(
                    f"Skipping email UID {uid}: size ({msg_size} bytes) exceeds limit of {MAX_EMAIL_SIZE} bytes."
                )
                server.add_flags([uid], [b'\\Seen'])
                continue

            fetch_data = server.fetch([uid], ['BODY.PEEK[]'])
            data = fetch_data.get(uid, {})
            raw_msg = data.get(b'BODY[]') if b'BODY[]' in data else data.get(b'RFC822')
            if raw_msg is None:
                logging.warning(f"IMAP fetch returned no body for UID {uid}; skipping.")
                continue
            if not raw_msg:
                logging.warning(f"Skipping empty email UID {uid} (0 bytes).")
                server.add_flags([uid], [b'\\Seen'])
                continue
            if len(raw_msg) > MAX_EMAIL_SIZE:
                logging.warning(
                    f"Skipping email UID {uid}: fetched size ({len(raw_msg)} bytes) exceeds limit of {MAX_EMAIL_SIZE} bytes."
                )
                server.add_flags([uid], [b'\\Seen'])
                continue

            msg = email.message_from_bytes(raw_msg, policy=default)
            subject = msg.get('Subject', '<No Subject>')
            sender = msg.get('From', '<Unknown Sender>')
            logging.info(f"Reading message from '{sender}': {subject}")

            if not is_sender_allowed(sender):
                logging.warning(f"Ignoring email from unauthorized sender: {sender} (Subject: {subject})")
                server.add_flags([uid], [b'\\Seen'])
                continue

            has_attachments = False
            interrupted = False
            for part in msg.iter_attachments():
                if shutdown_event.is_set():
                    interrupted = True
                    break
                filename = part.get_filename()
                if filename:
                    if not is_allowed_file(filename):
                        logging.warning(f"Skipping attachment '{filename}': file extension not allowed.")
                        continue

                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue

                    if len(payload) > MAX_ATTACHMENT_SIZE:
                        logging.warning(f"Skipping attachment '{filename}': size ({len(payload)} bytes) exceeds limit of {MAX_ATTACHMENT_SIZE} bytes.")
                        continue

                    has_attachments = True
                    logging.info(f"Found attachment: {filename} ({len(payload)} bytes)")

                    safe_filename = sanitize_filename(filename)
                    temp_filepath = None
                    try:
                        with tempfile.NamedTemporaryFile(delete=False, suffix=f"_{safe_filename}") as temp_file:
                            temp_file.write(payload)
                            temp_filepath = temp_file.name

                        print_file(temp_filepath, filename)
                    finally:
                        if temp_filepath:
                            try:
                                os.remove(temp_filepath)
                            except OSError as e:
                                logging.warning(f"Failed to remove temp file {temp_filepath}: {e}")

            if not interrupted:
                if not has_attachments:
                    logging.info(f"No valid printable attachments found in message: {subject}")
                server.add_flags([uid], [b'\\Seen'])
        except (OSError, ssl.SSLError, EOFError, TimeoutError, imaplib.IMAP4.error):
            raise
        except Exception as e:
            logging.error(f"Error processing email UID {uid}: {e}")
            sentry_sdk.capture_exception(e)
            if raw_msg is not None:
                try:
                    server.add_flags([uid], [b'\\Seen'])
                except Exception:
                    pass

def main():
    if not all([HOST, USERNAME, PASSWORD]):
        logging.error("IMAP credentials are not fully set in the environment.")
        return

    if ALLOWED_SENDERS:
        logging.info(f"Sender allowlist active ({len(ALLOWED_SENDERS)} rule(s)): {', '.join(ALLOWED_SENDERS)}")
    else:
        logging.info("ALLOWED_SENDERS not set; public access enabled for incoming emails.")

    logging.info(f"Allowed file extensions: {', '.join(sorted(ALLOWED_EXTENSIONS))}")
    logging.info(f"Max attachment size: {MAX_ATTACHMENT_SIZE / (1024 * 1024):.1f} MB (page limit: {PAGE_LIMIT})")

    if UPTIME_KUMA_PUSH_URL:
        start_heartbeat_worker(UPTIME_KUMA_PUSH_URL, HEARTBEAT_INTERVAL)

    if all([PB_URL, PB_USER, PB_PASSWORD]):
        start_pocketbase_worker(PB_URL, PB_USER, PB_PASSWORD, poll_interval=PB_POLL_INTERVAL)
    else:
        logging.info("PocketBase credentials not configured. Running in IMAP-only mode.")

    ssl_context = ssl.create_default_context()

    while not shutdown_event.is_set():
        try:
            set_service_state('starting', f'Connecting to {HOST}')
            logging.info(f"Connecting to IMAP server: {HOST}")
            with IMAPClient(HOST, ssl_context=ssl_context) as server:
                server.login(USERNAME, PASSWORD)
                logging.info(f"Logged in as {USERNAME}")
                server.select_folder('INBOX')
                
                # Fetch any unread messages before entering IDLE
                uids = server.search(['UNSEEN'])
                if uids:
                    set_service_state('up', f'Processing {len(uids)} unread message(s)')
                    process_messages(server, uids)

                if shutdown_event.is_set():
                    break

                set_service_state('up', 'Connected (IDLE mode)')
                logging.info("Entering IDLE mode. Waiting for new emails...")
                server.idle()
                
                idle_start_time = time.time()
                while not shutdown_event.is_set():
                    # Check IDLE with a short timeout to be responsive to shutdown_event
                    responses = server.idle_check(timeout=10.0)
                    if responses or (time.time() - idle_start_time > 10.0 * 60):
                        server.idle_done()
                        if responses:
                            new_uids = server.search(['UNSEEN'])
                            if new_uids:
                                set_service_state('up', f'Processing {len(new_uids)} new message(s)')
                                process_messages(server, new_uids)
                                
                        if shutdown_event.is_set():
                            break

                        set_service_state('up', 'Connected (IDLE mode)')
                        server.idle()
                        idle_start_time = time.time()

                try:
                    server.idle_done()
                except Exception:
                    pass
                try:
                    server.logout()
                except Exception:
                    pass

        except Exception as e:
            if shutdown_event.is_set():
                break
            set_service_state('down', f'Error: {str(e)[:50]}')
            logging.error(f"Connection lost or error occurred: {e}")
            logging.info("Reconnecting in 10 seconds...")
            shutdown_event.wait(timeout=10.0)

    logging.info("Email to Print service stopped gracefully.")

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Email to Print Server")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument('--test-print', type=str, help="Path to a file to test printing directly")
    mode_group.add_argument('--list-printers', action='store_true', help="List configured CUPS printers and exit")
    args = parser.parse_args()

    if args.list_printers:
        print(list_cups_printers())
    elif args.test_print:
        if os.path.exists(args.test_print):
            filename = os.path.basename(args.test_print)
            if not is_allowed_file(filename):
                logging.error(f"Cannot print '{filename}': file extension not in allowed extensions ({', '.join(sorted(ALLOWED_EXTENSIONS))})")
            else:
                logging.info(f"Running in test mode. Printing {filename}...")
                print_file(args.test_print, filename)
        else:
            logging.error(f"Test file not found: {args.test_print}")
    else:
        main()

