import gzip
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime
from administration_api import AdministrationAPI, LOCK as ADMINISTRATION_LOCK
from burak_auth import Auth
from cloud_connection import CloudConnectionError


ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "gs_burak_data.json"
BACKUP_DIR = ROOT / "backups"
COLLECTIONS = ("clientes", "productos", "tiposServicio", "servicios", "programaciones", "pendientes", "compras", "gastos", "equipos")
COLLECTION_TABLES = {
    "clientes": "app_clientes",
    "productos": "app_productos",
    "tiposServicio": "app_tipos_servicio",
    "servicios": "app_servicios",
    "programaciones": "app_programaciones",
    "compras": "app_compras",
    "gastos": "app_gastos",
    "equipos": "app_equipos",
}
SUPABASE_URL = "https://xuswzuxtccpwlyizbrcj.supabase.co"
SUPABASE_KEY = os.environ.get("GS_SUPABASE_SECRET_KEY", "").strip()
SUPABASE_STATE_ID = "main"
CALENDAR_BRIDGE_URL = "https://script.google.com/macros/s/AKfycbyERZACWl4G7T_Xvxl5tsKV9bZi0jn53Q1LqHkWPXQ6YClVFfAAGlVuXhJIsGXyPQiw/exec"
CALENDAR_BRIDGE_SECRET = "p5X8ZCgabVdkJRDGPItQunM4iY7NyjfS"


def backup_current_state():
    if not DATA_FILE.exists():
        return
    BACKUP_DIR.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(DATA_FILE, BACKUP_DIR / f"gs_burak_data_{stamp}.json")


def merge_without_losing_existing(existing, incoming):
    if not isinstance(existing, dict) or not isinstance(incoming, dict):
        return incoming
    merged = dict(incoming)
    for collection in COLLECTIONS:
        old_rows = existing.get(collection) or []
        new_rows = incoming.get(collection) or []
        if not isinstance(old_rows, list) or not isinstance(new_rows, list):
            continue
        if len(new_rows) >= len(old_rows):
            continue
        seen_ids = {str(row.get("id")) for row in new_rows if isinstance(row, dict) and row.get("id")}
        recovered = [
            row for row in old_rows
            if isinstance(row, dict) and row.get("id") and str(row.get("id")) not in seen_ids
        ]
        if recovered:
            merged[collection] = new_rows + recovered
    return merged


def supabase_request(method, path, payload=None, prefer=None):
    if not SUPABASE_KEY.startswith("sb_secret_"):
        raise CloudConnectionError('CLAVE_AUSENTE_O_FORMATO_INVALIDO')
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Prefer"] = prefer or "resolution=merge-duplicates,return=representation"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
            if response.headers.get('Content-Encoding', '').lower() == 'gzip':
                body = gzip.decompress(body)
            body = body.decode("utf-8")
            return json.loads(body) if body else None
    except urllib.error.HTTPError as error:
        raise CloudConnectionError('HTTP_' + str(error.code)) from None
    except (urllib.error.URLError, TimeoutError):
        raise CloudConnectionError('RED_O_TIEMPO_DE_ESPERA') from None
    except (ValueError, gzip.BadGzipFile, EOFError):
        raise CloudConnectionError('RESPUESTA_INVALIDA') from None


def load_cloud_state():
    rows = supabase_request("GET", f"app_state?id=eq.{SUPABASE_STATE_ID}&select=data")
    if rows:
        return rows[0].get("data") or {}
    return {}


def load_table_state():
    data = {"schemaVersion": 2}
    total_rows = 0
    for collection, table in COLLECTION_TABLES.items():
        rows = supabase_request("GET", f"{table}?select=data")
        items = [row.get("data") for row in (rows or []) if isinstance(row, dict) and row.get("data")]
        data[collection] = items
        total_rows += len(items)
    cloud_state = load_cloud_state()
    data["pendientes"] = cloud_state.get("pendientes") or []
    return data if total_rows else {}


def save_cloud_state(data):
    payload = {
        "id": SUPABASE_STATE_ID,
        "data": data,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    return supabase_request(
        "POST",
        "app_state?on_conflict=id",
        [payload],
    )


def restore_cloud_state(data):
    save_cloud_state(data)
    for collection, table in COLLECTION_TABLES.items():
        supabase_request("DELETE", f"{table}?id=not.is.null")
        rows = data.get(collection) or []
        payload = [
            {
                "id": str(row.get("id")),
                "data": row,
                "updated_at": datetime.utcnow().isoformat() + "Z",
            }
            for row in rows
            if isinstance(row, dict) and row.get("id")
        ]
        if payload:
            supabase_request("POST", f"{table}?on_conflict=id", payload)
    return {"ok": True}


def save_cloud_record(collection, record):
    table = COLLECTION_TABLES.get(collection)
    record_id = record.get("id") if isinstance(record, dict) else None
    if not table or not record_id:
        raise ValueError("Invalid collection or record id")
    payload = {
        "id": str(record_id),
        "data": record,
        "updated_at": datetime.utcnow().isoformat() + "Z",
    }
    return supabase_request("POST", f"{table}?on_conflict=id", [payload])


def delete_cloud_record(collection, record_id):
    table = COLLECTION_TABLES.get(collection)
    if not table or not record_id:
        raise ValueError("Invalid collection or record id")
    safe_id = urllib.parse.quote(str(record_id), safe="")
    return supabase_request("DELETE", f"{table}?id=eq.{safe_id}")


def create_calendar_event(payload):
    data = dict(payload)
    data["secret"] = CALENDAR_BRIDGE_SECRET
    request = urllib.request.Request(
        CALENDAR_BRIDGE_URL,
        data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = response.read().decode("utf-8")
        return json.loads(body) if body else {"ok": True}


def load_local_state():
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return {}


class Handler(SimpleHTTPRequestHandler):
    def auth(self):
        return Auth(supabase_request)

    def auth_json(self, data, status=200, cookie=None):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode())

    def guard(self, method):
        path = urllib.parse.urlsplit(self.path).path
        if not path.startswith('/api/'):
            return False
        try:
            auth = self.auth()
            if method not in ('GET', 'HEAD') and not auth.same_origin(self.headers):
                self.auth_json({'error': 'Origen no autorizado.'}, 403)
                return True
            from certificate_access import permitted, link_token
            if path == '/api/certificate-link' and method == 'GET':
                user = auth.user(self.headers)
                if not user or user['role'] != 'admin':
                    self.auth_json({'error': 'Solo el administrador puede obtener el enlace.'}, 403)
                else:
                    stage = self.headers.get('X-Burak-Administracion', 'nueva')
                    token = link_token(auth, stage)
                    if not token:
                        self.auth_json({'error': 'Administración inválida.'}, 400)
                    else:
                        self.auth_json({'url': auth.origin.rstrip('/') + '/netlify-sites/certificado/index.html?administracion=' + stage + '#acceso=' + token})
                return True
            self.certificate_access = permitted(auth, self.headers)
            if self.certificate_access:
                if (path == '/api/state' and method == 'GET') or (path == '/api/formats' and method in ('GET', 'POST')) or (path == '/api/record' and method == 'POST'):
                    return False
                self.auth_json({'error': 'Este enlace solo permite trabajar con certificados.'}, 403)
                return True
            if path == '/api/auth/session' and method == 'GET':
                self.auth_json({'configured': bool(auth.users), 'user': auth.user(self.headers)})
                return True
            if path == '/api/auth/login' and method == 'POST':
                if not auth.users:
                    self.auth_json({'error': 'El acceso seguro debe configurarse en el alojamiento.'}, 503)
                    return True
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 4096:
                    self.auth_json({'error': 'Solicitud inválida.'}, 400)
                    return True
                data = json.loads(self.rfile.read(size))
                token, status = auth.login(data.get('username'), data.get('password'))
                if token:
                    self.auth_json({'ok': True}, cookie=auth.cookie(token))
                else:
                    self.auth_json({'error': 'Espera cinco minutos.' if status == 429 else 'Usuario o contraseña incorrectos.'}, status)
                return True
            if path == '/api/auth/logout' and method == 'POST':
                auth.logout(self.headers)
                self.auth_json({'ok': True}, cookie=auth.cookie('', clear=True))
                return True
            # Non-sensitive context metadata lets the login screen choose a stage.
            if path == '/api/administraciones' and method == 'GET':
                return False
            user = auth.user(self.headers)
            if not user:
                self.auth_json({'error': 'Inicia sesión para consultar o guardar información.'}, 401)
                return True
            admin_only = path in ('/api/backup', '/api/restore', '/api/formats/import') or path.startswith('/api/administraciones/')
            readonly_write = user['role'] == 'consulta' and method != 'GET' and not path.startswith('/api/formats')
            if (admin_only and user['role'] != 'admin') or readonly_write:
                self.auth_json({'error': 'Tu usuario no tiene permiso para esta operación.'}, 403)
                return True
            return False
        except Exception:
            self.auth_json({'error': 'No se pudo verificar el acceso. Intenta nuevamente.'}, 503)
            return True

    def static_allowed(self):
        path = Path(self.translate_path(self.path)).resolve()
        try:
            relative = path.relative_to(ROOT.resolve())
        except ValueError:
            return False
        if path.is_dir():
            path = path / 'index.html'
            if not path.is_file():
                return False
        if any(part.startswith('.') for part in relative.parts):
            return False
        if relative.parts and relative.parts[0] in ('backups', 'tmp', 'output', 'docs', 'scripts', 'supabase'):
            return False
        return path.suffix.lower() in ('.html', '.js', '.css', '.png', '.jpg', '.jpeg', '.svg', '.ico', '.webp', '.woff', '.woff2', '.ttf')

    def do_HEAD(self):
        # Never serve filesystem files through HEAD outside the public allowlist.
        if self.path.startswith('/api/') or not self.static_allowed():
            self.send_error(404)
            return
        super().do_HEAD()

    def administration_api(self, method):
        return AdministrationAPI(self, lambda: load_table_state() or load_cloud_state(), supabase_request).handle(method)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def do_GET(self):
        if self.guard('GET'):
            return
        if self.administration_api("GET"):
            return
        if self.path == "/api/state":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            try:
                data = load_table_state() or load_cloud_state()
                if not data:
                    data = load_local_state()
                    if data:
                        save_cloud_state(data)
                self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            except Exception:
                if DATA_FILE.exists():
                    self.wfile.write(DATA_FILE.read_bytes())
                else:
                    self.wfile.write(b"{}")
            return
        if not self.static_allowed():
            self.send_error(404)
            return
        return super().do_GET()

    def do_POST(self):
        if self.guard('POST'):
            return
        with ADMINISTRATION_LOCK:
            if self.administration_api("POST"):
                return
            self.legacy_POST()

    def legacy_POST(self):
        if self.path == "/api/pendientes":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode("utf-8"))
                pendientes = payload.get("pendientes")
                if not isinstance(pendientes, list):
                    raise ValueError("pendientes must be a list")
            except (json.JSONDecodeError, ValueError) as error:
                self.send_error(400, f"Invalid pending records: {error}")
                return

            existing = load_local_state()
            existing["pendientes"] = pendientes
            backup_current_state()
            DATA_FILE.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                cloud = load_cloud_state()
                cloud["pendientes"] = pendientes
                save_cloud_state(cloud)
            except Exception as error:
                self.send_error(500, f"Pending sync failed: {error}")
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        if self.path == "/api/state":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                self.send_error(400, "Invalid JSON")
                return
            existing = {}
            if DATA_FILE.exists():
                try:
                    existing = json.loads(DATA_FILE.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    existing = {}
            backup_current_state()
            data = merge_without_losing_existing(existing, data)
            DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                cloud = load_cloud_state()
                data = merge_without_losing_existing(cloud, data)
                save_cloud_state(data)
            except Exception as error:
                print(f"No se pudo guardar en Supabase: {error}")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        if self.path == "/api/restore":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                data = json.loads(body.decode("utf-8"))
            except json.JSONDecodeError:
                self.send_error(400, "Invalid JSON")
                return
            format_backup=data.pop('formatDocuments',None)
            if format_backup is not None:
                try:
                    from format_api import FormatAPI
                    FormatAPI(self,supabase_request,'actual',data.get('servicios',[])).commit(format_backup,True)
                except Exception:
                    self.send_error(409,'No se recuperaron los formatos. Conserva el respaldo e intenta nuevamente.')
                    return
            backup_current_state()
            DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                restore_cloud_state(data)
            except Exception as error:
                self.send_error(500, f"Restore failed: {error}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        if self.path == "/api/record":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode("utf-8"))
                collection = payload.get("collection")
                record = payload.get("record")
                save_cloud_record(collection, record)
            except Exception as error:
                self.send_error(400, f"Invalid record: {error}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        if self.path == "/api/calendar-event":
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            try:
                payload = json.loads(body.decode("utf-8"))
                result = create_calendar_event(payload)
            except Exception as error:
                self.send_error(400, f"Calendar error: {error}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
            return
        self.send_error(404)

    def do_DELETE(self):
        if self.guard('DELETE'):
            return
        with ADMINISTRATION_LOCK:
            if self.administration_api("DELETE"):
                return
            self.legacy_DELETE()

    def legacy_DELETE(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/record":
            params = urllib.parse.parse_qs(parsed.query)
            collection = (params.get("collection") or [""])[0]
            record_id = (params.get("id") or [""])[0]
            try:
                delete_cloud_record(collection, record_id)
            except Exception as error:
                self.send_error(400, f"Invalid delete: {error}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
            return
        self.send_error(404)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "4173"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"GS Burak disponible en http://0.0.0.0:{port}")
    server.serve_forever()
